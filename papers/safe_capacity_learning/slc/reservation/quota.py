"""Bedrock token-quota arithmetic and E1 feasibility.

AWS (docs.aws.amazon.com/bedrock/latest/userguide/quotas-token-burndown.html):
  * at request start, "Total input tokens + max_tokens" is deducted;
  * during processing the deduction is "periodically adjusted";
  * at the end, consumption = InputTokenCount + CacheWriteInputTokenCount
    + OutputTokenCount x burndown rate, and "any unused tokens are replenished";
  * CacheReadInputTokenCount does not count toward the quota.

AWS does not document whether TPM is enforced as a fixed one-minute window
or a refilling bucket. Two bracketing models are therefore computed:

  window model   reservations made in a minute count against that minute's
                 quota, i.e. offered_reserved_tpm = RPM x reservation.
  in-flight      only reservations of in-flight requests are outstanding:
  model          outstanding = arrival_rate x latency x (reservation - consumption)
                 (Little's law), on top of the consumption rate.

E1 is designed so that the two models predict different outcomes.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass


def initial_reservation(input_tokens: int, max_tokens: int) -> int:
    return int(input_tokens) + int(max_tokens)


def final_consumption(
    input_tokens: int,
    output_tokens: int,
    *,
    cache_write_tokens: int = 0,
    burndown_rate: float = 1.0,
) -> float:
    """Cache reads are excluded by definition (AWS: not counted toward quota)."""
    return float(input_tokens) + float(cache_write_tokens) + float(output_tokens) * float(burndown_rate)


def billed_tokens(input_tokens: int, output_tokens: int) -> tuple[int, int]:
    """Billing is not multiplied by burndown (AWS example: depleted 1,500, billed 1,100)."""
    return int(input_tokens), int(output_tokens)


@dataclass
class LoadPoint:
    label: str
    rpm: float
    input_tokens: int
    max_tokens: int
    output_tokens: float
    latency_s: float
    quota_tpm: float
    burndown_rate: float = 1.0

    @property
    def reservation(self) -> int:
        return initial_reservation(self.input_tokens, self.max_tokens)

    @property
    def consumption(self) -> float:
        return final_consumption(self.input_tokens, self.output_tokens, burndown_rate=self.burndown_rate)

    @property
    def offered_reserved_tpm(self) -> float:
        return self.rpm * self.reservation

    @property
    def consumed_tpm(self) -> float:
        return self.rpm * self.consumption

    @property
    def in_flight(self) -> float:
        return self.rpm / 60.0 * self.latency_s

    @property
    def outstanding_gap_tokens(self) -> float:
        """Reserved-but-not-yet-replenished tokens under the in-flight model."""
        return self.in_flight * max(self.reservation - self.consumption, 0.0)

    def ratios(self) -> dict:
        q = self.quota_tpm
        return {
            "reserved_to_quota": self.offered_reserved_tpm / q,
            "consumed_to_quota": self.consumed_tpm / q,
            "outstanding_gap_to_quota": self.outstanding_gap_tokens / q,
            "inflight_model_to_quota": (self.consumed_tpm + self.outstanding_gap_tokens) / q,
            "reservation_to_consumption_ratio": self.reservation / self.consumption,
        }

    def regime(self, sensitivity: dict) -> str:
        r = self.ratios()
        w, b = sensitivity["window_test"], sensitivity["bucket_test"]
        if r["reserved_to_quota"] >= w["min_reserved_to_quota"] and r["consumed_to_quota"] <= w["max_consumed_to_quota"]:
            return "window-discriminating"
        if r["consumed_to_quota"] >= b["min_consumed_to_quota"] and r["outstanding_gap_to_quota"] >= b["min_outstanding_gap_to_quota"]:
            return "bucket-discriminating"
        return "not-sensitive"

    def to_dict(self, sensitivity: dict | None = None) -> dict:
        out = {**asdict(self), "reservation": self.reservation, "consumption": self.consumption, **self.ratios()}
        if sensitivity:
            out["regime"] = self.regime(sensitivity)
        return out


def run_cost_usd(rpm: float, duration_s: float, input_tokens: int, output_tokens: float, pricing: dict) -> dict:
    n = rpm * duration_s / 60.0
    tin, tout = n * input_tokens, n * output_tokens
    cost = tin / 1e6 * pricing["input_per_million"] + tout / 1e6 * pricing["output_per_million"]
    return {"requests": n, "input_tokens": tin, "output_tokens": tout, "cost_usd": cost}


def feasibility_table(cfg: dict, *, quota_tpm: float, quota_rpm: float, latency_s: float = 1.2) -> list[dict]:
    """Every (rate level, treatment) under both quota models, plus cost."""
    p = cfg["prompt"]
    rows = []
    for frac in cfg["design"]["rate_sweep"]["rpm_fraction_of_quota"]:
        rpm = frac * quota_rpm
        for name, t in cfg["treatments"].items():
            lp = LoadPoint(
                label=f"{name}@{frac:g}xRPM",
                rpm=rpm,
                input_tokens=p["target_input_tokens"],
                max_tokens=t["max_tokens"],
                output_tokens=p["target_output_tokens"],
                latency_s=latency_s,
                quota_tpm=quota_tpm,
                burndown_rate=cfg["target"]["burndown_rate"],
            )
            row = lp.to_dict(cfg["validity"]["sensitivity"])
            row.update(
                {
                    "rpm_fraction": frac,
                    "treatment": name,
                    **{
                        f"run_{k}": v
                        for k, v in run_cost_usd(
                            rpm, cfg["design"]["run_duration_s"], p["target_input_tokens"], p["target_output_tokens"], cfg["pricing_assumptions"]
                        ).items()
                    },
                }
            )
            rows.append(row)
    return rows


def rpm_needed(quota_tpm: float, per_request_tokens: float, fraction: float = 1.0) -> float:
    return fraction * quota_tpm / per_request_tokens


# ---------------------------------------------------------------------------
# Three distinct quantities, and H0 / H1 / H2 predictions
# ---------------------------------------------------------------------------
# cumulative_reserved_per_min   sum of initial reservations started in a minute
#                               (RPM x R). A flow, not a balance.
# outstanding_reserved          reservation held at an instant by requests that
#                               have started but not finished. Little's law:
#                               lambda x L x R (gross), lambda x L x (R - C) beyond
#                               what final consumption will charge anyway.
# consumed_per_min              final consumption charged per minute (RPM x C).
#
# H0  reservation has no measurable effect: pressure = consumed_per_min
# H1  reservation is held while in flight, unused part replenished at
#     completion: pressure = consumed_per_min + lambda x L x (R - C)
# H2  (alternative, NOT documented by AWS) reservation pressure persists
#     tau seconds beyond completion: pressure = consumed_per_min
#     + lambda x (L + tau) x (R - C); tau = 60 s approximates per-minute
#     window accounting of reservations.

def h_pressure(*, rpm: float, reservation: float, consumption: float, latency_s: float,
               hypothesis: str, tau_s: float = 60.0) -> float:
    lam = rpm / 60.0
    gap = max(reservation - consumption, 0.0)
    base = rpm * consumption
    if hypothesis == "H0":
        return base
    if hypothesis == "H1":
        return base + lam * latency_s * gap
    if hypothesis == "H2":
        return base + lam * (latency_s + tau_s) * gap
    raise ValueError(hypothesis)


def quantities(*, rpm: float, reservation: float, consumption: float, latency_s: float) -> dict:
    lam = rpm / 60.0
    return {
        "cumulative_reserved_per_min": rpm * reservation,
        "outstanding_reserved_gross": lam * latency_s * reservation,
        "outstanding_reserved_beyond_consumption": lam * latency_s * max(reservation - consumption, 0.0),
        "consumed_per_min": rpm * consumption,
        "in_flight_requests": lam * latency_s,
    }


def littles_law_check(events: list[dict], *, window: tuple[float, float] | None = None,
                      planned_latency_s: float | None = None, sample_step_s: float = 0.25) -> dict:
    """Validate the Little's-law approximation with independent measurements.

    observed   time-average of the number of requests in flight, sampled every
               sample_step_s inside a steady-state window (edges excluded)
    predicted  lambda x L, with lambda = starts in the window / window length
               and L = mean duration of those requests
    planning   planned_latency_s (the value used in feasibility tables) vs the
               observed mean and p95 duration
    Timestamps: start_ts / end_ts (seconds, any common origin).
    """
    spans = sorted((e["start_ts"], e["end_ts"]) for e in events
                   if e.get("start_ts") is not None and e.get("end_ts") is not None)
    if len(spans) < 10:
        return {"n": len(spans), "ok": False, "reason": "too few requests"}
    lo = window[0] if window else spans[0][0] + 0.2 * (spans[-1][0] - spans[0][0])
    hi = window[1] if window else spans[0][0] + 0.8 * (spans[-1][0] - spans[0][0])
    inside = [(a, b) for a, b in spans if lo <= a < hi]
    if len(inside) < 5 or hi <= lo:
        return {"n": len(inside), "ok": False, "reason": "window too small"}
    lam = len(inside) / (hi - lo)
    durs = sorted(b - a for a, b in inside)
    mean_l = sum(durs) / len(durs)
    samples, t = [], lo
    while t < hi:
        samples.append(sum(1 for a, b in spans if a <= t < b))
        t += sample_step_s
    observed = sum(samples) / len(samples)
    predicted = lam * mean_l
    out = {"n": len(inside), "ok": True, "window": (lo, hi), "arrival_rate_per_s": lam,
           "mean_duration_s": mean_l, "p95_duration_s": durs[min(len(durs) - 1, int(0.95 * len(durs)))],
           "observed_mean_in_flight": observed, "littles_law_in_flight": predicted,
           "ratio_observed_to_predicted": observed / predicted if predicted else None}
    if planned_latency_s:
        out["planned_latency_s"] = planned_latency_s
        out["planned_to_observed_latency"] = planned_latency_s / mean_l
    return out
