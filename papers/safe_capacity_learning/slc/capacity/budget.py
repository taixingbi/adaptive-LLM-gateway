"""Token / request / cost / runtime estimates for the capacity phase, from the seeded schedules.

    python -m slc.capacity.budget            # table for E1-R, E2 pilot, E1-D, E1-S + campaign check
    python -m slc.capacity.budget --json

Per-request token figures are window-2 measurements (formal E1-L, 113k requests):
384 input tokens and ~101 output tokens per successful 384-token-prompt request,
whatever max_tokens was. Zero-token warm-ups (maxTokens 10,001 -> ValidationException)
count as requests. Requests that fail (503, transport) are counted as if they
consumed tokens (upper bound).
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass

from slc.capacity import designs

OUTPUT_TOKENS = 101
SECONDS_PER_BURST_TRIAL = 150     # E1-R/E2: fire on a minute slot every 2 min + slack (window-2 "during" trials ~2 min)


@dataclass
class Estimate:
    experiment: str
    units: int
    inference_requests: int
    warmup_requests: int
    input_tokens: int
    output_tokens: int
    cost_usd: float
    runtime_h: float
    peak_requests_per_minute: int
    max_nominal_x_tpm: float

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def requests(self) -> int:
        return self.inference_requests + self.warmup_requests


def _cost(tin: float, tout: float, pricing: dict) -> float:
    return tin / 1e6 * pricing["input"] + tout / 1e6 * pricing["output"]


def e1r(camp: dict, cfg: dict | None = None, *, include_replacements: bool = False) -> Estimate:
    cfg = cfg or designs.load("capacity_e1r.yaml")
    rows = [r for r in designs.e1r_schedule(cfg) if include_replacements or not r["replacement"]]
    n_inf = sum(r["n_treatment"] + r["n_sentinel"] for r in rows)
    warm = n_inf if cfg["workload"]["warm"] else 0
    tin, tout = n_inf * designs.INPUT_TOKENS, n_inf * OUTPUT_TOKENS
    per = rows[0]["n_treatment"] + rows[0]["n_sentinel"]
    return Estimate("E1R", len(rows), n_inf, warm, tin, tout, _cost(tin, tout, camp["pricing_usd_per_million"]),
                    len(rows) * SECONDS_PER_BURST_TRIAL / 3600, 2 * per,
                    max(designs.nominal(r["n_treatment"], r["max_tokens"]) for r in rows) / camp["applied_quotas"]["tpm"])


def e2_pilot(camp: dict, cfg: dict | None = None) -> Estimate:
    cfg = cfg or designs.load("capacity_e2_pilot.yaml")
    rows = designs.e2_schedule(cfg)
    a = sum(int(r["a_rate_per_s"] * r["a_window_s"]) for r in rows)
    b = sum(r["b_n"] for r in rows)
    tin, tout = (a + b) * designs.INPUT_TOKENS, (a + b) * OUTPUT_TOKENS
    peak = cfg["background"]["n"] * 2 + int(cfg["foreground"]["rate_per_s"] * 60)
    return Estimate("E2P", len(rows), a + b, b, tin, tout, _cost(tin, tout, camp["pricing_usd_per_million"]),
                    len(rows) * (cfg["foreground"]["before_s"] + cfg["foreground"]["after_s"] + cfg["cooldown_s"]) / 3600, peak,
                    max((designs.nominal(r["b_n"], r["b_max_tokens"]) for r in rows if r["b_max_tokens"]), default=0)
                    / camp["applied_quotas"]["tpm"])


def e1d(camp: dict, cfg: dict | None = None) -> Estimate:
    rows = designs.e1d_schedule(cfg)
    n = sum(r["n"] for r in rows)
    tin, tout = n * designs.INPUT_TOKENS, n * OUTPUT_TOKENS
    return Estimate("E1D", len(rows), n, n, tin, tout, _cost(tin, tout, camp["pricing_usd_per_million"]),
                    len(rows) * SECONDS_PER_BURST_TRIAL / 3600, 2 * max(r["n"] for r in rows),
                    max(r["nominal"] for r in rows) / camp["applied_quotas"]["tpm"])


def e1s(camp: dict, cfg: dict | None = None) -> Estimate:
    cfg = cfg or designs.load("capacity_e1s.yaml")
    rows = designs.e1s_schedule(cfg)
    rec = int(cfg["recovery_observation_s"] * 2)  # 2/s sentinel stream after each run
    n = sum(r["n"] + rec for r in rows)
    tin, tout = n * designs.INPUT_TOKENS, n * OUTPUT_TOKENS
    rt = sum(r["duration_s"] + cfg["recovery_observation_s"] + 60 for r in rows) / 3600
    return Estimate("E1S", len(rows), n, 0, tin, tout, _cost(tin, tout, camp["pricing_usd_per_million"]), rt,
                    int(cfg["rate_per_s"] * 60), 0.0)


def campaign_check(camp: dict, ests: list[Estimate], *, used_today_tokens: float = 0.0) -> dict:
    caps = camp["proposed_caps"]
    q = camp["applied_quotas"]
    tot = {"tokens": sum(e.tokens for e in ests), "requests": sum(e.requests for e in ests),
           "cost_usd": sum(e.cost_usd for e in ests), "runtime_h": sum(e.runtime_h for e in ests)}
    per_session_tokens = tot["tokens"] / caps["sessions"]
    checks = {
        "cost_within_cap": tot["cost_usd"] <= caps["cost_usd"],
        "tokens_within_cap": tot["tokens"] <= caps["tokens_total"],
        "requests_within_cap": tot["requests"] <= caps["requests_total"],
        "session_tokens_within_daily_cap": per_session_tokens <= caps["tokens_per_utc_day"],
        "session_fits_cross_model_quota_with_headroom":
            used_today_tokens + per_session_tokens <= q["cross_model_tokens_per_day"] - camp["safety"]["min_cross_model_headroom_tokens"],
        "peak_rpm_below_quota": all(e.peak_requests_per_minute < q["rpm"] for e in ests),
        "runtime_per_session_within_cap": tot["runtime_h"] / caps["sessions"] <= caps["runtime_h_per_session"],
    }
    return {"totals": tot, "per_session_tokens": per_session_tokens, "used_today_tokens": used_today_tokens,
            "checks": checks, "ok": all(checks.values())}


def main(argv: list[str]) -> int:  # pragma: no cover - CLI
    camp = designs.load("capacity_campaign.yaml")
    proposed = [e1r(camp), e2_pilot(camp)]
    offline = [e1d(camp), e1s(camp)]
    used = float(argv[argv.index("--used-today") + 1]) if "--used-today" in argv else 0.0
    out = {"proposed": [asdict(e) | {"tokens": e.tokens, "requests": e.requests} for e in proposed],
           "e1r_with_all_replacements": asdict(e1r(camp, include_replacements=True)),
           "offline_only_not_requested": [asdict(e) | {"tokens": e.tokens, "requests": e.requests} for e in offline],
           "campaign_check": campaign_check(camp, proposed, used_today_tokens=used)}
    if "--json" in argv:
        print(json.dumps(out, indent=1))
        return 0
    print(f"{'exp':5} {'units':>5} {'requests':>9} {'tokens(M)':>9} {'cost$':>7} {'hours':>6} {'peakRPM':>7} {'nominal/TPM':>11}")
    for e in proposed + offline:
        print(f"{e.experiment:5} {e.units:5d} {e.requests:9d} {e.tokens / 1e6:9.1f} {e.cost_usd:7.2f} {e.runtime_h:6.2f} "
              f"{e.peak_requests_per_minute:7d} {e.max_nominal_x_tpm:11.2f}")
    print(json.dumps(out["campaign_check"], indent=1))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
