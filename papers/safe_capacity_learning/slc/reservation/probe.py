"""E1-L: paired-burst reservation probe (design + offline validation).

Why a burst design: with a 400-RPM cap, a steady-rate run cannot hold
enough requests in flight for H1 to matter (lambda x L x (R - C) is about 1%
of an 8M quota). A burst puts many reservations in place at once.

One trial, in a minute that starts with an idle quota (cooldown first):

  conditioner  n1 requests, input I, max_tokens M  (M_lo = 128 or M_hi = 10,000)
  probe        n2 requests, input I, max_tokens 128, sent at offset delta:
               "concurrent" = immediately after the conditioners are dispatched
               "after"      = once every conditioner has completed
               "next"       = 65 s after the conditioner burst

Actual output (~100 tokens) and input are identical in both M arms, so final
consumption is matched. The measured outcome is the probe throttle fraction,
M_hi minus M_lo, paired by repetition.

Predicted pattern (difference between arms):
  H0  no reservation effect                    0 / 0 / 0
  H1  held in flight, replenished on completion  + / 0 / 0
  H2  persists after completion (alternative)    + / + / 0 (tau < 65 s) or + / + / + (tau >= 65 s)

All of this assumes a token bucket of capacity Q refilling at Q per minute.
If Bedrock's effective burst capacity is larger than Q, the predicted
effects shrink; a null result is then reported against that assumption,
not as proof of H0.
"""

from __future__ import annotations

import heapq
import math
import random
from dataclasses import asdict, dataclass

DELTAS = ("concurrent", "after", "next")
# E0.1 timing sweep. Each delay is its own matched trial (one probe per trial),
# so probes never interfere. Numbers are seconds after the LAST conditioner
# completed (observed completion, not assumed latency).
SWEEP = ("during", 0.0, 1.0, 5.0, 15.0, 30.0, 60.0)


@dataclass
class ProbeDesign:
    q_tpm: float
    q_rpm: float
    input_tokens: int
    n_conditioner: int
    n_probe: int
    m_hi: int = 10_000
    m_lo: int = 128
    probe_max_tokens: int = 128
    output_tokens: float = 100.0

    @property
    def consumption_per_request(self) -> float:
        return self.input_tokens + self.output_tokens

    def per_trial(self, m: int) -> dict:
        n1, n2, i = self.n_conditioner, self.n_probe, self.input_tokens
        cond_res = n1 * (i + m)
        probe_res = n2 * (i + self.probe_max_tokens)
        consumed = (n1 + n2) * self.consumption_per_request
        cond_consumed = n1 * self.consumption_per_request
        return {
            "requests": n1 + n2,
            "cumulative_reserved": cond_res + probe_res,          # reservations started this minute
            "outstanding_reserved_concurrent": cond_res + probe_res,  # all in flight at once
            "consumed": consumed,                                  # final consumption this minute
            "conditioner_consumed": cond_consumed,
            "probe_reserved": probe_res,
        }

    def predicted_probe_throttle(self, m: int, delta: str, hypothesis: str, tau_s: float = 60.0) -> float:
        """Fraction of probes expected to throttle under a full-at-start bucket of size Q."""
        t = self.per_trial(m)
        q = self.q_tpm
        if hypothesis == "H0":
            held = t["conditioner_consumed"] if delta != "next" else 0.0
            demand = held + self.n_probe * self.consumption_per_request
        elif hypothesis == "H1":
            held = t["outstanding_reserved_concurrent"] - t["probe_reserved"] if delta == "concurrent" else (
                t["conditioner_consumed"] if delta == "after" else 0.0)
            demand = held + t["probe_reserved"]
        elif hypothesis == "H2":
            persists = delta in ("concurrent", "after") or (delta == "next" and tau_s >= 65.0)
            held = (t["outstanding_reserved_concurrent"] - t["probe_reserved"]) if persists else 0.0
            demand = held + t["probe_reserved"]
        else:
            raise ValueError(hypothesis)
        excess = max(0.0, demand - q)
        return min(1.0, excess / t["probe_reserved"])

    def checks(self, *, context: int = 128_000, max_output: int = 10_000, rpm_util: float = 0.8,
               consume_cap: float = 0.8, hold_margin: float = 1.1) -> dict:
        hi, lo = self.per_trial(self.m_hi), self.per_trial(self.m_lo)
        return {
            "context_ok": self.input_tokens + self.m_hi <= context,
            "max_output_ok": self.m_hi <= max_output,
            "rpm_ok": self.n_conditioner + self.n_probe <= rpm_util * self.q_rpm,
            "consumption_below_quota": hi["consumed"] <= consume_cap * self.q_tpm,
            "hold_exceeds_quota": hi["outstanding_reserved_concurrent"] >= hold_margin * self.q_tpm,
            "control_below_quota": lo["outstanding_reserved_concurrent"] <= consume_cap * self.q_tpm * 1.05,
        }

    def feasible(self, **kw) -> bool:
        return all(self.checks(**kw).values())

    def to_dict(self) -> dict:
        d = asdict(self)
        d["per_trial_hi"] = self.per_trial(self.m_hi)
        d["per_trial_lo"] = self.per_trial(self.m_lo)
        d["checks"] = self.checks()
        d["predictions"] = {
            h: {f"{dl}": round(self.predicted_probe_throttle(self.m_hi, dl, h) - self.predicted_probe_throttle(self.m_lo, dl, h), 3)
                for dl in DELTAS}
            for h in ("H0", "H1", "H2")
        }
        return d


def solve_design(*, q_tpm: float, q_rpm: float, min_probe: int = 40, context: int = 128_000,
                 max_output: int = 10_000, rpm_util: float = 0.8, output_tokens: float = 100.0) -> ProbeDesign | None:
    """Smallest per-trial token use that satisfies every check (grid search)."""
    if q_tpm <= 0 or q_rpm <= 0:
        return None
    max_req = int(rpm_util * q_rpm)
    best = None
    for n_total in range(min_probe + 10, max_req + 1, 10):
        for n2 in range(min_probe, n_total - 9, 10):
            n1 = n_total - n2
            for i in range(500, context - max_output + 1, 250):
                d = ProbeDesign(q_tpm, q_rpm, i, n1, n2, m_hi=max_output, output_tokens=output_tokens)
                if not d.checks(context=context, max_output=max_output, rpm_util=rpm_util)["hold_exceeds_quota"]:
                    continue
                if d.feasible(context=context, max_output=max_output, rpm_util=rpm_util):
                    tokens = d.per_trial(d.m_hi)["consumed"]
                    if best is None or tokens < best[0]:
                        best = (tokens, d)
                break  # larger inputs only raise consumption
    return best[1] if best else None


def trial_budget(design: ProbeDesign, *, reps: int, daily_tokens: float, daily_fraction: float = 0.5,
                 input_price: float = 0.035, output_price: float = 0.14) -> dict:
    cells = len(DELTAS) * 2
    trials = cells * reps
    tok_trial = design.per_trial(design.m_hi)["consumed"]
    out_trial = (design.n_conditioner + design.n_probe) * design.output_tokens
    in_trial = tok_trial - out_trial
    per_day = max(1, int(daily_fraction * daily_tokens // tok_trial)) if daily_tokens > 0 else 0
    return {
        "trials": trials,
        "tokens_per_trial": tok_trial,
        "total_tokens": trials * tok_trial,
        "cost_usd": trials * (in_trial / 1e6 * input_price + out_trial / 1e6 * output_price),
        "trials_per_day_within_budget": per_day,
        "days_needed": math.ceil(trials / per_day) if per_day else None,
    }


# ---------------------------------------------------------------------------
# Offline validation: discrete-event quota models
# ---------------------------------------------------------------------------
HYPOTHESES = ("H0", "H1", "H2_bucket", "H2_window")
# H0         bucket (capacity Q, refill Q/60 per s) charged final consumption only
# H1         bucket charged the full reservation at start; unused part returned at completion
# H2_bucket  as H1 but the unused part returns tau seconds after completion (alternative)
# H2_window  reservations count against a fixed wall-clock minute; nothing returns
#            within the minute (alternative)


def simulate_trial(design: ProbeDesign, *, m: int, delta: str, hypothesis: str, tau_s: float = 60.0,
                   seed: int = 0, latency_s: float = 2.0, dispatch_spread_s: float = 0.5,
                   minute_offset_s: float = 1.0, capacity_multiple: float = 1.0) -> dict:
    """Probe throttle fraction for one trial. Conditioners start minute_offset_s into a minute.

    capacity_multiple > 1 models a provider burst allowance larger than one
    minute of TPM (refill rate stays TPM per minute)."""
    if hypothesis not in HYPOTHESES:
        raise ValueError(hypothesis)
    rng = random.Random(seed)
    q = design.q_tpm
    cap = q * capacity_multiple
    level, last = cap, 0.0
    pending: list[tuple[float, float]] = []
    window_used: dict[int, float] = {}
    ends: list[float] = []

    def advance(t: float) -> None:
        nonlocal level, last
        while pending and pending[0][0] <= t:
            tt, tok = heapq.heappop(pending)
            level = min(cap, level + (tt - last) * q / 60.0 + tok)
            last = tt
        level = min(cap, level + (t - last) * q / 60.0)
        last = t

    def send(t: float, mt: int) -> bool:
        nonlocal level
        out = max(1, round(rng.gauss(design.output_tokens, 8)))
        res = design.input_tokens + mt
        cons = design.input_tokens + min(out, mt)
        dur = latency_s * math.exp(rng.gauss(0, 0.15))
        if hypothesis == "H2_window":
            minute = int((t + minute_offset_s) // 60)
            if window_used.get(minute, 0.0) + res > cap:
                return False
            window_used[minute] = window_used.get(minute, 0.0) + res
            ends.append(t + dur)
            return True
        advance(t)
        need = cons if hypothesis == "H0" else res
        if level < need:
            return False
        level -= need
        ends.append(t + dur)
        if hypothesis in ("H1", "H2_bucket"):
            hold = tau_s if hypothesis == "H2_bucket" else 0.0
            heapq.heappush(pending, (t + dur + hold, res - cons))
        return True

    for k in range(design.n_conditioner):
        send(dispatch_spread_s * k / max(design.n_conditioner, 1), m)
    last_end = max(ends) if ends else dispatch_spread_s
    if delta in ("concurrent", "during"):
        t_probe = dispatch_spread_s + 0.01
    elif delta == "after":
        t_probe = last_end + 0.5
    elif delta == "next":
        t_probe = 65.0
    else:
        t_probe = last_end + float(delta)
    ok = sum(send(t_probe + 0.001 * k, design.probe_max_tokens) for k in range(design.n_probe))
    return {"probe_throttle": 1 - ok / design.n_probe}


def predicted_pattern(design: ProbeDesign, *, seeds: int = 3, latency_s: float = 2.0, tau_s: float = 60.0) -> dict:
    """Simulated (M_hi - M_lo) probe-throttle difference per hypothesis and delta."""
    out = {}
    for h in HYPOTHESES:
        out[h] = {}
        for dl in DELTAS:
            diffs = [
                simulate_trial(design, m=design.m_hi, delta=dl, hypothesis=h, seed=s, latency_s=latency_s, tau_s=tau_s)["probe_throttle"]
                - simulate_trial(design, m=design.m_lo, delta=dl, hypothesis=h, seed=s, latency_s=latency_s, tau_s=tau_s)["probe_throttle"]
                for s in range(seeds)
            ]
            out[h][dl] = sum(diffs) / len(diffs)
    return out


def separation(pattern: dict) -> float:
    """Smallest max-abs gap between any two hypotheses' patterns (0 = indistinguishable)."""
    hs = list(pattern)
    gaps = []
    for i in range(len(hs)):
        for j in range(i + 1, len(hs)):
            gaps.append(max(abs(pattern[hs[i]][d] - pattern[hs[j]][d]) for d in DELTAS))
    return min(gaps)


def solve_by_simulation(*, q_tpm: float, q_rpm: float, daily_tokens: float, reps: int = 5, latency_s: float = 2.0,
                        min_probe: int = 40, context: int = 128_000, max_output: int = 10_000,
                        rpm_util: float = 0.8, daily_fraction: float = 0.5) -> tuple[ProbeDesign, dict] | None:
    """Pick the design with the best hypothesis separation, then fewest tokens."""
    if q_tpm <= 0 or q_rpm <= 0:
        return None
    max_req = int(rpm_util * q_rpm)
    step = max(10, max_req // 16)
    best = None
    for n_total in range(min_probe + step, max_req + 1, step):
        for n2 in range(min_probe, n_total - step + 1, step):
            n1 = n_total - n2
            for i in range(500, context - max_output + 1, 500):
                d = ProbeDesign(q_tpm, q_rpm, i, n1, n2, m_hi=max_output)
                c = d.checks(context=context, max_output=max_output, rpm_util=rpm_util)
                if not c["consumption_below_quota"]:
                    break
                if not all(c.values()):
                    continue
                pat = predicted_pattern(d, seeds=2, latency_s=latency_s)
                sep = separation(pat)
                tok = d.per_trial(d.m_hi)["consumed"]
                key = (round(sep, 2), -tok)
                if best is None or key > best[0]:
                    best = (key, d, pat)
    if best is None:
        return None
    return best[1], best[2]


def sweep_pattern(design: ProbeDesign, *, seeds: int = 3, latency_s: float = 2.0, tau_s: float = 60.0,
                  dispatch_spread_s: float = 0.5, sweep=SWEEP, capacity_multiple: float = 1.0) -> dict:
    """(M_hi - M_lo) probe-throttle difference for every hypothesis and sweep delay."""
    out = {}
    for h in HYPOTHESES:
        out[h] = {}
        for dl in sweep:
            diffs = []
            for sd in range(seeds):
                kw = dict(delta=dl, hypothesis=h, seed=sd, latency_s=latency_s, tau_s=tau_s, dispatch_spread_s=dispatch_spread_s,
                          capacity_multiple=capacity_multiple)
                diffs.append(simulate_trial(design, m=design.m_hi, **kw)["probe_throttle"]
                             - simulate_trial(design, m=design.m_lo, **kw)["probe_throttle"])
            out[h][str(dl)] = sum(diffs) / len(diffs)
    return out


def pairwise_discriminability(pattern: dict, *, mde: float = 0.19) -> dict:
    """For each hypothesis pair: largest predicted gap across the sweep, the delay
    where it occurs, and whether it exceeds the minimum detectable difference."""
    hs = list(pattern)
    out = {}
    for i in range(len(hs)):
        for j in range(i + 1, len(hs)):
            a, b = pattern[hs[i]], pattern[hs[j]]
            gap, where = max((abs(a[k] - b[k]), k) for k in a)
            out[f"{hs[i]} vs {hs[j]}"] = {"max_gap": round(gap, 3), "at_delay": where, "detectable": gap >= mde}
    return out


def sweep_budget(design: ProbeDesign, *, reps: int, daily_tokens: float, daily_fraction: float = 0.5,
                 n_delays: int = len(SWEEP), input_price: float = 0.035, output_price: float = 0.14,
                 cooldown_s: float = 150.0, trial_s: float = 75.0) -> dict:
    trials = n_delays * 2 * reps
    tok = design.per_trial(design.m_hi)["consumed"]
    out_tok = (design.n_conditioner + design.n_probe) * design.output_tokens
    per_day = max(1, int(daily_fraction * daily_tokens // tok))
    return {"trials": trials, "tokens_per_trial": tok, "total_tokens": trials * tok,
            "cost_usd": trials * ((tok - out_tok) / 1e6 * input_price + out_tok / 1e6 * output_price),
            "trials_per_day_within_budget": per_day, "days_needed": -(-trials // per_day),
            "wall_clock_h": trials * (cooldown_s + trial_s) / 3600}
