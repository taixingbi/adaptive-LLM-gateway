"""Worst-case budget arithmetic and the campaign ledger (pure parts tested).

    python -m p3.budget            # prints the pre-approval estimate (docs/BUDGET.md)

Worst case = every request generates max_tokens output tokens. The ledger guard refuses a window
unless the window's worst case still fits every cap (most restrictive limit wins).
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from p3.workload import load_config, window_schedule


@dataclass
class Estimate:
    requests: int
    input_tokens: float
    output_tokens_expected: float
    output_tokens_worst: float
    bedrock_usd_expected: float
    bedrock_usd_worst: float

    @property
    def tokens_worst(self) -> float:
        return self.input_tokens + self.output_tokens_worst

    @property
    def tokens_expected(self) -> float:
        return self.input_tokens + self.output_tokens_expected


def per_request(cfg: dict, *, input_tokens: float, output_tokens: float, n: int) -> Estimate:
    pr = cfg["pricing_usd_per_million"]
    mt = cfg["workload"]["max_tokens"]
    tin = n * input_tokens
    return Estimate(n, tin, n * output_tokens, n * mt,
                    tin / 1e6 * pr["input"] + n * output_tokens / 1e6 * pr["output"],
                    tin / 1e6 * pr["input"] + n * mt / 1e6 * pr["output"])


def campaign_estimate(cfg: dict, *, input_tokens: float = 1000, output_tokens: float = 380,
                      calibration_requests: int = 176) -> dict:
    n_win = len(window_schedule(cfg))
    windows = cfg["window"]["count"]
    camp = per_request(cfg, input_tokens=input_tokens, output_tokens=output_tokens, n=n_win * windows)
    cal = per_request(cfg, input_tokens=input_tokens, output_tokens=output_tokens, n=calibration_requests)
    e = cfg["ec2"]
    hours = e["dead_man_hours"]
    ec2 = hours * (e["usd_per_hour"] + e["ipv4_usd_per_hour"]) + e["ebs_gb"] * e["ebs_usd_per_gb_month"] * hours / 730
    cw_metrics = windows * 2 * 10 + 200          # per-window fetch: 10 metrics x 2 dimension sets; preflights
    cw = cw_metrics * cfg["cloudwatch_usd_per_metric"]
    worst_tokens = camp.tokens_worst + cal.tokens_worst
    total_worst = camp.bedrock_usd_worst + cal.bedrock_usd_worst + ec2 + cw
    caps = cfg["caps"]
    return {
        "requests_per_window": n_win, "windows": windows,
        "campaign": asdict(camp) | {"tokens_worst": camp.tokens_worst, "tokens_expected": camp.tokens_expected},
        "calibration": asdict(cal) | {"tokens_worst": cal.tokens_worst},
        "ec2_usd_worst": ec2, "ec2_hours_worst": hours, "cloudwatch_usd": cw,
        "total_usd_expected": camp.bedrock_usd_expected + cal.bedrock_usd_expected + ec2 + cw,
        "total_usd_worst": total_worst,
        "fits": {"requests": camp.requests + cal.requests <= caps["requests_total"],
                 "tokens_24h_worst": worst_tokens <= caps["tokens_per_utc_day"],
                 "cost_worst": total_worst <= caps["cost_usd_total"]},
        "max_fixed_rps_within_token_cap_worst_case": max_fixed_rps(cfg, input_tokens=input_tokens,
                                                                   reserve_tokens=cal.tokens_worst),
    }


def max_fixed_rps(cfg: dict, *, input_tokens: float, reserve_tokens: float = 0.0) -> float:
    """Largest fixed-phase rate whose worst case (all outputs = max_tokens) fits the per-UTC-day token cap
    even if all 48 windows fell in one UTC day."""
    w = cfg["window"]
    per_req = input_tokens + cfg["workload"]["max_tokens"]
    budget = cfg["caps"]["tokens_per_utc_day"] - reserve_tokens
    base = w["baseline"]["rate_rps"] * w["baseline"]["duration_s"]
    return max(0.0, (budget / (w["count"] * per_req) - base) / w["fixed"]["duration_s"])


# ---------------------------------------------------------------------------
# Ledger
# ---------------------------------------------------------------------------
class Ledger:
    """Measured usage (Bedrock usage metadata), per UTC day, plus accrued EC2 time. Atomic JSON file."""

    def __init__(self, path: Path, cfg: dict) -> None:
        self.path, self.cfg = path, cfg
        if path.exists():
            self.s = json.loads(path.read_text())
        else:
            self.s = {"requests": 0, "input_tokens": 0, "output_tokens": 0, "bedrock_usd": 0.0, "cloudwatch_usd": 0.0,
                      "by_utc_day": {}, "ec2_started_utc": None, "events": []}

    def tokens_day(self, day: str) -> int:
        return self.s["by_utc_day"].get(day, 0)

    def ec2_usd(self, now: float) -> float:
        st = self.s.get("ec2_started_utc")
        if not st:
            return 0.0
        h = (now - datetime.fromisoformat(st).timestamp()) / 3600
        e = self.cfg["ec2"]
        return h * (e["usd_per_hour"] + e["ipv4_usd_per_hour"] + e["ebs_gb"] * e["ebs_usd_per_gb_month"] / 730)

    def total_usd(self, now: float) -> float:
        return self.s["bedrock_usd"] + self.s["cloudwatch_usd"] + self.ec2_usd(now)

    def check(self, *, requests: int, worst_tokens: float, worst_usd: float, day: str, now: float,
              account_24h_tokens: float | None = None) -> list[str]:
        c, out = self.cfg["caps"], []
        if self.s["requests"] + requests > c["requests_total"]:
            out.append("requests cap")
        if self.tokens_day(day) + worst_tokens > c["tokens_per_utc_day"]:
            out.append("per-UTC-day token cap")
        if self.total_usd(now) + worst_usd > c["cost_usd_total"]:
            out.append("cost cap")
        if account_24h_tokens is not None:
            lim = self.cfg["applied_quotas"]["cross_model_tokens_per_day"] - self.cfg["safety"]["cross_model_headroom_tokens"]
            if account_24h_tokens + worst_tokens > lim:
                out.append("cross-model daily quota headroom")
        return out

    def record(self, events: list[dict], *, day: str) -> None:
        pr = self.cfg["pricing_usd_per_million"]
        sent = [e for e in events if not e.get("cap_skipped")]
        tin = sum(int(e.get("input_tokens") or 0) for e in sent)
        tout = sum(int(e.get("output_tokens") or 0) for e in sent)
        self.s["requests"] += len(sent)
        self.s["input_tokens"] += tin
        self.s["output_tokens"] += tout
        self.s["bedrock_usd"] += tin / 1e6 * pr["input"] + tout / 1e6 * pr["output"]
        self.s["by_utc_day"][day] = self.s["by_utc_day"].get(day, 0) + tin + tout
        self.save()

    def note(self, **kw) -> None:
        self.s["events"].append({"utc": datetime.now(timezone.utc).isoformat(), **kw})
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.s, indent=1, default=str))
        tmp.replace(self.path)


def main(argv: list[str] | None = None) -> int:  # pragma: no cover - CLI
    cfg = load_config()
    print(json.dumps(campaign_estimate(cfg), indent=1, default=float))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
