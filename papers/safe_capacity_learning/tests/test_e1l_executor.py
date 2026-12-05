"""E1-L executor end-to-end against a real-time synthetic quota model."""

from __future__ import annotations

import json

import pytest

from slc.reservation.e1l import cell_effects, pilot_gate, plan_trials, regime_ok, run_campaign, run_trial, trial_validity, verdict
from slc.reservation.fake import FakeQuotaClient
from slc.reservation.probe import ProbeDesign

# Scaled design: Q = 10k tokens; 20 conditioners x (100 + 1000) = 22k reserved at M_hi.
D = ProbeDesign(q_tpm=10_000, q_rpm=1000, input_tokens=100, n_conditioner=20, n_probe=10, m_hi=1000, m_lo=10,
                probe_max_tokens=10, output_tokens=5)


def _trial(h, arm, delay, tmp_path, rep=1):
    from slc.reservation.e1l import TrialSpec

    c = FakeQuotaClient(q=10_000, hypothesis=h, latency_s=0.15, tau_s=0.6, minute_s=6.0)
    spec = TrialSpec(f"t-{h}-{arm}-{delay}-{rep}", arm, delay, rep, 0)
    return run_trial(c, D, spec, model_id="m", conditioner_prompt="c", probe_prompt="p",
                     out_path=tmp_path / "r.jsonl", align_to_minute=False)


@pytest.mark.parametrize("h,during_effect,after_effect", [("H0", False, False), ("H1", True, False), ("H2_bucket", True, True)])
def test_trial_signatures(h, during_effect, after_effect, tmp_path) -> None:
    d_hi = _trial(h, "M_hi", "during", tmp_path)["probe_throttle"]
    d_lo = _trial(h, "M_lo", "during", tmp_path)["probe_throttle"]
    a_hi = _trial(h, "M_hi", 0.0, tmp_path)["probe_throttle"]
    a_lo = _trial(h, "M_lo", 0.0, tmp_path)["probe_throttle"]
    assert (d_hi - d_lo > 0.5) == during_effect
    assert (a_hi - a_lo > 0.5) == after_effect
    assert d_lo == 0 and a_lo == 0


def test_trial_metrics_and_causes(tmp_path) -> None:
    m = _trial("H1", "M_hi", "during", tmp_path)
    assert m["requests"] == 30 and m["conditioner_throttle"] > 0
    assert set(m["throttle_causes"]) == {"tpm"} and m["unknown_cause_share"] == 0
    assert m["mean_output_conditioner"] == 5
    assert len((tmp_path / "r.jsonl").read_text().splitlines()) == 30


def test_plan_is_randomized_and_balanced() -> None:
    tr = plan_trials(["during", 0.0, 5.0], 3, seed=1, prefix="p")
    assert len(tr) == 18
    assert sum(1 for t in tr if t.arm == "M_hi") == 9
    firsts = {(t.rep, t.delay): t.arm for t in tr if t.order_index % 2 == 0}
    assert len(set(firsts.values())) == 2  # arm order varies
    assert plan_trials(["during", 0.0, 5.0], 3, seed=1, prefix="p") == tr


def _fake_trials(pattern: dict, reps=5, noise=0.03):
    import random

    rng = random.Random(0)
    out = []
    for dl, eff in pattern.items():
        for r in range(1, reps + 1):
            out.append({"delay": dl, "rep": r, "arm": "M_lo", "probe_throttle": 0.0, "excluded": False})
            out.append({"delay": dl, "rep": r, "arm": "M_hi", "probe_throttle": max(0, eff + rng.uniform(-noise, noise)), "excluded": False})
    return out


DELAYS = ["during", "0.0", "1.0", "5.0", "15.0", "30.0", "60.0"]
REGIME_OK = {"ok": True}


@pytest.mark.parametrize("pattern,expected", [
    ([0, 0, 0, 0, 0, 0, 0], "H0 supported"),
    ([0.9, 0, 0, 0, 0, 0, 0], "H1 supported"),
    ([0.9, 0.5, 0.4, 0, 0, 0, 0], "H2_bucket supported"),
    ([1, 1, 1, 1, 1, 1, 0], "H2_window supported"),
    ([0, 0.9, 0, 0, 0, 0, 0], "pattern not matching"),
])
def test_verdict_rules(pattern, expected) -> None:
    eff = cell_effects(_fake_trials(dict(zip(DELAYS, pattern))))
    assert verdict(eff, REGIME_OK)["verdict"].startswith(expected)


def test_verdict_requires_regime() -> None:
    eff = cell_effects(_fake_trials(dict(zip(DELAYS, [0] * 7))))
    assert verdict(eff, {"ok": False})["verdict"] == "NOT INTERPRETABLE"


def test_inconclusive_with_high_noise_or_one_rep() -> None:
    eff = cell_effects(_fake_trials({"during": 0.2}, reps=1))
    assert eff["during"]["status"] == "inconclusive"


def test_regime_check_uses_planned_reservations() -> None:
    assert regime_ok([{"arm": "M_hi"}], D)["ok"]
    small = ProbeDesign(q_tpm=10_000, q_rpm=1000, input_tokens=100, n_conditioner=5, n_probe=10, m_hi=1000)
    assert not regime_ok([{"arm": "M_hi"}], small)["ok"]


def test_validity_flags() -> None:
    base = {"delay": "during", "arm": "M_lo", "dispatch_spread_s": 1.0, "conditioner_duration_p50_s": 2.0,
            "unknown_cause_share": 0.5, "conditioner_throttle": 0.2, "throttle_causes": {"rpm": 1}, "daily_quota": False}
    f = " ".join(trial_validity(base))
    assert "dispatch spread" in f and "unknown" in f and "control-arm" in f and "rpm-cause" in f


def test_pilot_gate() -> None:
    eff = cell_effects(_fake_trials({"during": 0.9, "0.0": 0.0}, reps=2))
    assert pilot_gate(eff, REGIME_OK, [])["proceed"]
    assert not pilot_gate(eff, REGIME_OK, ["x"])["proceed"]
    assert not pilot_gate(eff, {"ok": False}, [])["proceed"]


def test_campaign_resumes_without_repeating(tmp_path) -> None:
    c = FakeQuotaClient(q=10_000, hypothesis="H1", latency_s=0.05, minute_s=6.0)
    trials = plan_trials(["during", 0.0], 1, seed=3, prefix="pilot")
    calls = []
    r1 = run_campaign(c, D, trials[:2], out_dir=tmp_path, model_id="m", conditioner_prompt="c", probe_prompt="p",
                      cooldown_s=0, align_to_minute=False, before_trial=lambda s: calls.append(s.trial_id))
    r2 = run_campaign(c, D, trials, out_dir=tmp_path, model_id="m", conditioner_prompt="c", probe_prompt="p",
                      cooldown_s=0, align_to_minute=False, before_trial=lambda s: calls.append(s.trial_id))
    assert len(r1) == 2 and len(r2) == 4
    assert len(calls) == 4 and len(set(calls)) == 4  # nothing run twice
    lines = (tmp_path / "trials.jsonl").read_text().splitlines()
    assert len(lines) == 4 and all("validity_flags" in json.loads(l) for l in lines)


def test_campaign_stops_on_budget(tmp_path) -> None:
    class L:
        def __init__(self):
            self.marked = None

        def check(self, **kw):
            return False, "budget"

        def mark(self, exp, status, **kw):
            self.marked = status

    led = L()
    c = FakeQuotaClient(q=10_000, hypothesis="H1", latency_s=0.05)
    res = run_campaign(c, D, plan_trials(["during"], 1, seed=1, prefix="b"), out_dir=tmp_path, model_id="m",
                       conditioner_prompt="c", probe_prompt="p", cooldown_s=0, align_to_minute=False, ledger=led)
    assert res == [] and led.marked == "stopped-budget"


def test_ladder_designs_respect_capability_and_rpm() -> None:
    from slc.reservation.e1l import ladder_designs

    base = ProbeDesign(q_tpm=8e6, q_rpm=4000, input_tokens=520, n_conditioner=1, n_probe=1)
    rungs = dict(ladder_designs(base, n_max=1700))
    assert rungs[1.2] is not None and rungs[1.2].n_conditioner * (520 + 10000) >= 1.2 * 8e6
    assert rungs[2.0] is not None  # 1,521 conditioners + 100 probes
    assert rungs[3.0] is None      # needs ~2,282 conditioners > measured capability
    assert all(d.n_conditioner + d.n_probe <= 1700 for d in rungs.values() if d)
    assert dict(ladder_designs(base, n_max=1500))[2.0] is None


def test_ladder_onset_from_synthetic_runs(tmp_path) -> None:
    from slc.reservation.e1l import TrialSpec, ladder_onset

    out = {}
    for k, n1 in ((0.5, 4), (1.5, 14), (3.0, 28)):  # Q = 10k; reservation per M_hi conditioner = 1,100
        d = ProbeDesign(q_tpm=10_000, q_rpm=1000, input_tokens=100, n_conditioner=n1, n_probe=8, m_hi=1000, m_lo=10,
                        probe_max_tokens=10, output_tokens=5)
        trials = []
        for rep in (1, 2):
            for arm in ("M_lo", "M_hi"):
                c = FakeQuotaClient(q=10_000, hypothesis="H1", latency_s=0.15, minute_s=6.0)
                trials.append({**run_trial(c, d, TrialSpec(f"{k}-{rep}-{arm}", arm, "during", rep, 0), model_id="m",
                                           conditioner_prompt="c", probe_prompt="p", out_path=tmp_path / "x.jsonl",
                                           align_to_minute=False), "excluded": False})
        out[k] = trials
    r = ladder_onset(out)
    assert r["onset_multiple"] == 1.5
