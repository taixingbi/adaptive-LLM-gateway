"""Workload schedules: deterministic from (workload YAML, workload seed).

A workload is a list of time segments. Each segment fixes the total base
request rate, token sizes, and optional tier / tenant multipliers. Per-tenant
rates come from the platform's shared tenant model (loadgen.traffic): 100
tenants, 10 P1 / 60 P2 / 30 P3, the busiest 10 carrying about 45% of traffic.

The same (workload, seed) always yields the same segments and the same
arrival list, independent of which controller is being evaluated.
"""

from __future__ import annotations

import hashlib
import json
import random
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import yaml

from slc.paths import WORKLOAD_DIR

from generate_tenants import tenants as all_tenants  # noqa: E402  (shared loadgen)
from traffic import assign_traffic  # noqa: E402

TRAFFIC_SEED = 7  # loadgen default; fixes per-tenant base shares
DEFAULT_C0 = 100_000


def prompt_class_for(input_tokens: int) -> str:
    """Prompt text used by Locust. Declared token counts are sent separately."""
    if input_tokens <= 1000:
        return "short"
    if input_tokens <= 3000:
        return "medium"
    return "long"


@dataclass
class Segment:
    name: str
    start_s: float
    end_s: float
    input_tokens: int
    max_tokens: int
    rpm: float | None = None
    load_pct_of_c0: float | None = None
    tier_multipliers: dict[str, float] = field(default_factory=dict)
    tenant_multipliers: dict[str, float] = field(default_factory=dict)
    renormalize: bool = False

    @property
    def tokens_per_request(self) -> int:
        return int(self.input_tokens) + int(self.max_tokens)

    @property
    def prompt_class(self) -> str:
        return prompt_class_for(self.input_tokens)

    def base_rpm(self, c0: float) -> float:
        if self.rpm is not None:
            return float(self.rpm)
        if self.load_pct_of_c0 is not None:
            return float(self.load_pct_of_c0) / 100.0 * c0 / self.tokens_per_request
        raise ValueError(f"segment {self.name} needs rpm or load_pct_of_c0")


@dataclass
class Background:
    """Provider pressure that bypasses the gateway (same Bedrock backend)."""

    start_s: float
    end_s: float
    sim_tpm: float = 0.0  # simulator: tokens/minute consumed from provider headroom
    concurrency: int = 8  # AWS: loadgen/bedrock_background.py workers
    prompt_class: str = "long"
    max_tokens: int = 256


@dataclass
class Workload:
    name: str
    family: str
    duration_s: float
    segments: list[Segment]
    workload_seed: int
    c0: float = DEFAULT_C0
    victim: str | None = None
    background: list[Background] = field(default_factory=list)
    pressure_window: tuple[float, float] | None = None
    provider: dict[str, Any] = field(default_factory=dict)
    description: str = ""
    source_path: str = ""
    profiles: list[dict] = field(default_factory=list, repr=False)

    # -- tenants -----------------------------------------------------------
    def __post_init__(self) -> None:
        if not self.profiles:
            self.profiles = base_profiles()
        self._validate()

    def _validate(self) -> None:
        prev_end = 0.0
        for seg in sorted(self.segments, key=lambda s: s.start_s):
            if seg.start_s < prev_end - 1e-9:
                raise ValueError(f"{self.name}: segment {seg.name} overlaps the previous one")
            if seg.end_s <= seg.start_s:
                raise ValueError(f"{self.name}: segment {seg.name} has end <= start")
            prev_end = seg.end_s
        if self.segments and max(s.end_s for s in self.segments) > self.duration_s + 1e-9:
            raise ValueError(f"{self.name}: a segment ends after duration_s")

    @property
    def tenant_ids(self) -> list[str]:
        return [p["tenant_id"] for p in self.profiles]

    def tier_of(self, tenant_id: str) -> str:
        return self._tiers()[tenant_id]

    def _tiers(self) -> dict[str, str]:
        return {p["tenant_id"]: p["tier"] for p in self.profiles}

    def segment_at(self, t: float) -> Segment | None:
        for seg in self.segments:
            if seg.start_s <= t < seg.end_s:
                return seg
        return None

    def tenant_rpm(self, seg: Segment) -> dict[str, float]:
        total = seg.base_rpm(self.c0)
        rates: dict[str, float] = {}
        for p in self.profiles:
            mult = float(seg.tier_multipliers.get(p["tier"], 1.0)) * float(
                seg.tenant_multipliers.get(p["tenant_id"], 1.0)
            )
            rates[p["tenant_id"]] = total * p["share"] * mult
        if seg.renormalize:
            s = sum(rates.values())
            if s > 0:
                rates = {k: v * total / s for k, v in rates.items()}
        return rates

    def segment_offered_tpm(self, seg: Segment) -> float:
        return sum(self.tenant_rpm(seg).values()) * seg.tokens_per_request

    def estimated_gateway_tokens(self) -> float:
        return sum(
            self.segment_offered_tpm(seg) * (seg.end_s - seg.start_s) / 60.0 for seg in self.segments
        )

    def phase_trace(self, step_s: float = 1.0) -> list[dict]:
        out = []
        t = 0.0
        while t < self.duration_s:
            seg = self.segment_at(t)
            out.append(
                {
                    "t": t,
                    "phase": seg.name if seg else None,
                    "offered_rpm": sum(self.tenant_rpm(seg).values()) if seg else 0.0,
                    "offered_tpm": self.segment_offered_tpm(seg) if seg else 0.0,
                    "input_tokens": seg.input_tokens if seg else 0,
                    "max_tokens": seg.max_tokens if seg else 0,
                    "background_tpm": self.background_tpm(t),
                }
            )
            t += step_s
        return out

    def background_tpm(self, t: float) -> float:
        return sum(b.sim_tpm for b in self.background if b.start_s <= t < b.end_s)

    def fingerprint(self) -> str:
        payload = {
            "name": self.name,
            "seed": self.workload_seed,
            "segments": [asdict(s) for s in self.segments],
            "background": [asdict(b) for b in self.background],
            "victim": self.victim,
            "provider": self.provider,
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]

    def to_locust_scenario(self, run_id: str) -> dict:
        """Experiment file for loadgen/locustfile.py (segment mode)."""
        profiles = [{k: v for k, v in p.items() if k != "share"} for p in self.profiles]
        return {
            "name": self.name,
            "scenario": self.family,
            "run_id": run_id,
            "workload_seed": self.workload_seed,
            "victim": self.victim,
            "exclude_victim": bool(self.victim),
            "profiles": profiles,
            "phases": [],
            "token_phases": [],
            "duration_s": int(self.duration_s),
            "segments": [
                {
                    "name": seg.name,
                    "start_s": seg.start_s,
                    "end_s": seg.end_s,
                    "input_tokens": seg.input_tokens,
                    "max_tokens": seg.max_tokens,
                    "prompt_class": seg.prompt_class,
                    "tenant_rpm": self.tenant_rpm(seg),
                }
                for seg in self.segments
            ],
            "background": [asdict(b) for b in self.background],
        }


@dataclass(frozen=True)
class Arrival:
    t: float
    tenant_id: str
    tier: str
    input_tokens: int
    max_tokens: int
    segment: str


def base_profiles(n: int = 100) -> list[dict]:
    """Shared tenant model with per-tenant share of total base RPM."""
    profiles = assign_traffic(all_tenants()[:n], seed=TRAFFIC_SEED)
    total = sum(p["rpm"] for p in profiles) or 1.0
    return [{**p, "share": p["rpm"] / total} for p in profiles]


def generate_arrivals(workload: Workload) -> list[Arrival]:
    """Poisson arrivals per tenant per segment, seeded only by the workload."""
    tiers = workload._tiers()
    out: list[Arrival] = []
    for idx, seg in enumerate(workload.segments):
        for tenant_id, rpm in workload.tenant_rpm(seg).items():
            if rpm <= 0:
                continue
            rng = random.Random(f"arrivals:{workload.name}:{workload.workload_seed}:{idx}:{tenant_id}")
            rate_per_s = rpm / 60.0
            t = seg.start_s + rng.expovariate(rate_per_s)
            while t < seg.end_s:
                out.append(Arrival(t, tenant_id, tiers[tenant_id], seg.input_tokens, seg.max_tokens, seg.name))
                t += rng.expovariate(rate_per_s)
    out.sort(key=lambda a: (a.t, a.tenant_id))
    return out


# ---------------------------------------------------------------------------
# YAML loading
# ---------------------------------------------------------------------------
def workload_path(name_or_path: str | Path) -> Path:
    p = Path(name_or_path)
    if p.suffix in {".yaml", ".yml"} and p.exists():
        return p
    candidate = WORKLOAD_DIR / f"{name_or_path}.yaml"
    if candidate.exists():
        return candidate
    raise FileNotFoundError(f"workload {name_or_path!r} not found in {WORKLOAD_DIR}")


def load_workload(name_or_path: str | Path, *, seed: int) -> Workload:
    path = workload_path(name_or_path)
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    family = spec.get("family", spec["name"])
    if family == "stochastic_nonstationary" or spec.get("stochastic"):
        segments = stochastic_segments(spec, seed)
    else:
        segments = [_segment(s) for s in spec["segments"]]
    if family == "stochastic_nonstationary" or spec.get("stochastic"):
        background = stochastic_background(spec, segments, seed)
    else:
        raw_bg = spec.get("background") or []
        background = [Background(**b) for b in (raw_bg if isinstance(raw_bg, list) else [raw_bg])]
    pressure = spec.get("pressure_window")
    if pressure is None and background:
        pressure = [min(b.start_s for b in background), max(b.end_s for b in background)]
    return Workload(
        name=spec["name"],
        family=family,
        duration_s=float(spec["duration_s"]),
        segments=segments,
        workload_seed=int(seed),
        c0=float(spec.get("c0", DEFAULT_C0)),
        victim=spec.get("victim"),
        background=background,
        pressure_window=tuple(pressure) if pressure else None,
        provider=dict(spec.get("provider") or {}),
        description=str(spec.get("description", "")).strip(),
        source_path=str(path),
    )


def _segment(raw: dict) -> Segment:
    return Segment(
        name=str(raw["name"]),
        start_s=float(raw["start_s"]),
        end_s=float(raw["end_s"]),
        input_tokens=int(raw["input_tokens"]),
        max_tokens=int(raw["max_tokens"]),
        rpm=None if raw.get("rpm") is None else float(raw["rpm"]),
        load_pct_of_c0=None if raw.get("load_pct_of_c0") is None else float(raw["load_pct_of_c0"]),
        tier_multipliers=dict(raw.get("tier_multipliers") or {}),
        tenant_multipliers=dict(raw.get("tenant_multipliers") or {}),
        renormalize=bool(raw.get("renormalize", False)),
    )


def stochastic_segments(spec: dict, seed: int) -> list[Segment]:
    """Sample a regime every U(lo, hi) seconds. Depends only on (name, seed)."""
    cfg = spec["stochastic"]
    rng = random.Random(f"regimes:{spec['name']}:{seed}")
    duration = float(spec["duration_s"])
    lo, hi = cfg["regime_length_s"]
    classes = cfg["token_classes"]
    weights = [float(c["p"]) for c in classes]
    tier_lo, tier_hi = cfg.get("tier_multiplier", [1.0, 1.0])
    tenant_ids = [p["tenant_id"] for p in base_profiles()]
    segments: list[Segment] = []
    t = 0.0
    idx = 0
    while t < duration - 1e-9:
        length = min(rng.uniform(float(lo), float(hi)), duration - t)
        rpm = rng.uniform(*map(float, cfg["rpm"]))
        tok = rng.choices(classes, weights=weights, k=1)[0]
        tiers = {tier: rng.uniform(float(tier_lo), float(tier_hi)) for tier in ("P1", "P2", "P3")}
        hot: dict[str, float] = {}
        if rng.random() < float(cfg.get("hot_tenant_prob", 0.0)):
            k = rng.randint(*map(int, cfg.get("hot_tenants", [1, 1])))
            mlo, mhi = map(float, cfg.get("hot_multiplier", [1.0, 1.0]))
            for tid in rng.sample(tenant_ids, k):
                hot[tid] = rng.uniform(mlo, mhi)
        segments.append(
            Segment(
                name=f"regime-{idx:02d}",
                start_s=round(t, 3),
                end_s=round(t + length, 3),
                input_tokens=int(tok["input_tokens"]),
                max_tokens=int(tok["max_tokens"]),
                rpm=round(rpm, 3),
                tier_multipliers=tiers,
                tenant_multipliers=hot,
                renormalize=True,
            )
        )
        t += length
        idx += 1
    segments[-1].end_s = duration
    return segments


def stochastic_background(spec: dict, segments: list[Segment], seed: int) -> list[Background]:
    """Provider pressure windows aligned to regimes; own RNG stream."""
    cfg = spec["stochastic"].get("background") or {}
    prob = float(cfg.get("prob", 0.0))
    if prob <= 0:
        return []
    rng = random.Random(f"background:{spec['name']}:{seed}")
    lo, hi = map(float, cfg["sim_tpm"])
    tpm_per_worker = float(cfg.get("tpm_per_worker", 200_000))
    out: list[Background] = []
    for seg in segments:
        if rng.random() < prob:
            tpm = rng.uniform(lo, hi)
            out.append(
                Background(
                    start_s=seg.start_s,
                    end_s=seg.end_s,
                    sim_tpm=round(tpm, 1),
                    concurrency=max(1, round(tpm / tpm_per_worker)),
                )
            )
    return out
