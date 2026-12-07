"""P3.0 regression tests: schedule, gate, budget, dispatcher, aggregates and the pre-registered statistics."""

from __future__ import annotations

import copy
import json

import numpy as np
import pytest

from p3 import analysis as A
from p3 import budget as B
from p3 import runner as R
from p3 import synth
from p3.window import Dispatcher, tpot_ms
from p3.workload import corpus, first_start_after, load_config, window_schedule, window_starts

CFG = load_config()


# --- configuration / gate -------------------------------------------------------------------------
def test_config_frozen_values():
    assert CFG["approval"]["approved"] in (True, False)
    assert CFG["model_id"] == "us.amazon.nova-micro-v1:0" and CFG["source_region"] == "us-east-1"
    assert CFG["workload"]["max_tokens"] == 1000 and CFG["workload"]["temperature"] == 0.0
    assert CFG["workload"]["sdk_retries"] == 0 and CFG["workload"]["streaming"] is True
    assert CFG["window"]["count"] == 48 and CFG["window"]["period_s"] == 1800


def test_gate_refuses_until_approved():
    no = copy.deepcopy(CFG)
    no["approval"].update(approved=False, approved_by=None, approved_utc=None)
    with pytest.raises(R.Blocked):
        R.require(no, "campaign")
    ok = copy.deepcopy(CFG)
    ok["approval"].update(approved=True, approved_by="x", approved_utc="2026-12-06T00:00:00Z")
    R.require(ok, "campaign")
    with pytest.raises(R.Blocked):
        R.require(ok, "something-else")


def test_frozen_hash_detects_workload_change():
    c = copy.deepcopy(CFG)
    h = R.frozen_hash(c)
    c["window"]["fixed"]["rate_rps"] = 0.9
    assert R.frozen_hash(c) != h
    c2 = copy.deepcopy(CFG)
    c2["approval"]["approved"] = True                     # approval is not part of the frozen protocol
    assert R.frozen_hash(c2) == h


# --- schedule ---------------------------------------------------------------------------------------
def test_window_schedule_identical_and_counts():
    s = window_schedule(CFG)
    assert sum(r["phase"] == "baseline" for r in s) == 60
    assert sum(r["phase"] == "fixed" for r in s) == 240
    assert s == window_schedule(CFG)
    assert all(0 <= r["t"] < 300 for r in s if r["phase"] == "baseline")
    assert all(300 <= r["t"] < 600 for r in s if r["phase"] == "fixed")
    assert [r["prompt_index"] for r in s if r["phase"] == "fixed"][:17] == list(range(16)) + [0]


def test_window_starts_on_half_hours():
    first = first_start_after(1796572805.0, CFG)
    assert first % 1800 == 0 and first >= 1796572805.0 + 600
    st = window_starts(first, CFG)
    assert len(st) == 48 and all(b - a == 1800 for a, b in zip(st, st[1:]))


def test_missed_windows_recorded_not_shifted():
    first = 1796572800.0
    plan = R.window_plan(first, CFG, {0: "completed"}, now=first + 1800 * 3 + 10)
    acts = {i: a for i, _, a in plan}
    assert acts[1] == "missed" and acts[2] == "missed" and acts[3] == "missed"   # start passed by > 5 s
    assert acts[4] == "run" and 0 not in acts
    starts = {i: s for i, s, _ in plan}
    assert starts[4] == first + 4 * 1800                                       # schedule never shifts


def test_corpus_size_and_tokens():
    from slc.reservation.prompts import estimate_tokens

    ps = corpus(CFG)
    assert len(ps) == 16 and len(set(ps)) == 16
    est = [estimate_tokens(p) * 0.75 for p in ps]                              # ~1.33 chars-estimate bias (phase-1 measured)
    assert all(900 < x < 1100 for x in est)


# --- budget -------------------------------------------------------------------------------------------
def test_budget_worst_case_fits_and_rate_limit():
    e = B.campaign_estimate(CFG)
    assert e["campaign"]["requests"] == 48 * 300
    assert all(e["fits"].values())
    assert e["max_fixed_rps_within_token_cap_worst_case"] >= CFG["window"]["fixed"]["rate_rps"]
    c = copy.deepcopy(CFG)
    c["window"]["fixed"]["rate_rps"] = 2.0
    assert not B.campaign_estimate(c)["fits"]["tokens_24h_worst"]


def test_ledger_guard(tmp_path):
    led = B.Ledger(tmp_path / "l.json", CFG)
    wc = R.worst_case_window(CFG, 1000)
    assert wc["tokens"] == 300 * 2000
    assert led.check(requests=wc["requests"], worst_tokens=wc["tokens"], worst_usd=wc["usd"], day="2026-12-06", now=0) == []
    led.s["by_utc_day"]["2026-12-06"] = 29_500_000
    assert "per-UTC-day token cap" in led.check(requests=300, worst_tokens=wc["tokens"], worst_usd=0.05, day="2026-12-06", now=0)
    assert "cross-model daily quota headroom" in led.check(requests=1, worst_tokens=1e6, worst_usd=0, day="2026-12-07", now=0,
                                                           account_24h_tokens=129.5e6)
    led.record([{"input_tokens": 1000, "output_tokens": 400}, {"cap_skipped": True}], day="2026-12-07")
    assert led.s["requests"] == 1 and led.tokens_day("2026-12-07") == 1400


# --- dispatcher -------------------------------------------------------------------------------------
class _Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, d):
        self.t += max(d, 0.0005)


class _Exec:
    def __init__(self):
        self.calls = []

    def submit(self, fn, *a):
        self.calls.append(a)


def test_dispatcher_cap_skips_and_records():
    clk = _Clock()
    D = Dispatcher(lambda *a: None, max_in_flight=2, abort_share=0.2, clock=clk)
    rows = [{"phase": "fixed", "seq": k, "t": k * 0.1} for k in range(5)]
    ex = _Exec()
    sent = D.run(rows, 0.0, ex, sleep=clk.sleep)                 # nothing ever finishes -> cap reached after 2
    assert sent == 2 and len(ex.calls) == 2
    sk = [e for e in D.events if e.get("cap_skipped")]
    assert len(sk) == 3 and all(e["success"] is False for e in sk)


def test_dispatcher_phase_abort_and_hard_stop():
    D = Dispatcher(lambda *a: None, max_in_flight=100, abort_share=0.2, clock=lambda: 100.0)
    for k in range(10):
        D.try_start()
        D.finish({"phase": "fixed", "http_status": 429 if k < 3 else 200})
    assert "fixed" in D.phase_abort
    D.try_start()
    D.finish({"phase": "fixed", "daily_quota_exhausted": True})
    assert D.stop_reason == "daily token quota exhausted"


def test_tpot():
    assert tpot_ms({"ttft_ms": 300, "e2e_ms": 1300, "output_tokens": 101}) == pytest.approx(10.0)
    assert tpot_ms({"ttft_ms": 300, "e2e_ms": 1300, "output_tokens": 1}) is None


# --- aggregates ---------------------------------------------------------------------------------------
def test_quantile_ci_contains_true_median():
    rng = np.random.default_rng(0)
    hits = 0
    for _ in range(300):
        x = rng.lognormal(0, 1, 60)
        c = A.quantile_ci(x, 0.5)
        hits += c["lo"] <= 1.0 <= c["hi"]
    assert 0.92 <= hits / 300 <= 0.995
    assert not A.quantile_ci(rng.normal(size=20), 0.99)["reliable"]   # small-n tail CI is flagged


def test_window_summary_on_synthetic():
    rows, ev = synth.campaign(CFG, seed=0)
    s = rows[0]["summary"]
    assert s["baseline"]["n_sent"] == 60 and s["fixed"]["n_sent"] == 240
    assert s["fixed"]["ttft_ms"]["p99_descriptive_only"] is True
    assert 0.9 < s["fixed"]["slo_attainment"] <= 1.0
    assert all(e["synthetic"] for e in ev[0])


# --- temporal statistics -------------------------------------------------------------------------------
def test_homogeneity_and_icc_null_vs_effect():
    rng = np.random.default_rng(1)
    null = [list(rng.lognormal(5.6, 0.2, 240)) for _ in range(24)]
    eff = [list(rng.lognormal(5.6 + (0.15 if i % 2 else 0), 0.2, 240)) for i in range(24)]
    assert A.homogeneity_test(null, n_resamples=500)["p"] > 0.05
    assert A.homogeneity_test(eff, n_resamples=500)["p"] < 0.01
    assert abs(A.icc_oneway([list(np.log(x)) for x in null])) < 0.02
    assert A.icc_oneway([list(np.log(x)) for x in eff]) > 0.08          # true ICC = 0.075^2 / (0.075^2 + 0.2^2) = 0.12


def test_acf_and_chi2():
    rng = np.random.default_rng(2)
    white = A.acf(rng.normal(size=48))
    ar = np.zeros(48)
    for t in range(1, 48):
        ar[t] = 0.8 * ar[t - 1] + rng.normal()
    assert A.acf(ar)["ljung_box_p"] < 0.01 and white["ljung_box_p"] > 0.01
    assert A.chi2_sf(3.84, 1) == pytest.approx(0.05, abs=0.002)
    assert A.chi2_sf(21.03, 12) == pytest.approx(0.05, abs=0.003)


def test_circular_shift_and_day_night():
    hrs = [(11 + 0.5 * i) % 24 for i in range(48)]
    dn = A.day_night(hrs)
    assert sum(dn) == 24
    y = [300 + 40 * d for d in dn]
    f = lambda x, lab: np.mean([a for a, l in zip(x, lab) if l]) - np.mean([a for a, l in zip(x, lab) if not l])  # noqa: E731
    r = A.circular_shift_p(dn, y, f)
    # one 24 h period split 12 h / 12 h: the 12 h shift mirrors the labels, so the smallest two-sided p is 2/48
    assert r["stat"] == pytest.approx(40) and r["p"] == pytest.approx(2 / 48)


def test_mann_whitney_null_rate():
    rng = np.random.default_rng(3)
    ps = [A.mann_whitney_p(rng.normal(size=100), rng.normal(size=100)) for _ in range(400)]
    assert 0.02 < np.mean(np.array(ps) < 0.05) < 0.09


def test_aa_detectors_flat_vs_drift():
    flat_rows, flat_ev = synth.campaign(CFG, seed=5)
    drift_rows, drift_ev = synth.campaign(CFG, seed=5, drift=lambda h: 1.25 if 9 <= h < 21 else 1.0)
    def series(ev):
        idx = range(0, 48, 3)                                        # 16 windows spread over the 24 h
        fx = [[e["ttft_ms"] for e in ev[i] if e["phase"] == "fixed" and e["success"]] for i in idx]
        bs = [[e["ttft_ms"] for e in ev[i] if e["phase"] == "baseline" and e["success"]] for i in idx]
        return fx, bs
    f = A.aa_regressions(*series(flat_ev), n_boot=300)["rate"]
    d = A.aa_regressions(*series(drift_ev), n_boot=300)["rate"]
    assert f["N3"] < 0.12 and f["C2"] < 0.15                       # near nominal without temporal variation
    assert d["N3"] > 0.3                                            # naive detector fooled by drift
    assert d["C2"] < 0.2                                            # calibrated detector robust to common drift
    p = A.aa_regressions(*series(flat_ev), inject=0.2, n_boot=300)
    assert p["injected_is_synthetic"] and p["rate"]["N3"] > 0.9


def test_reversal_probability():
    assert A.reversal_probability([100, 100, 100], 0.05) == 0.0
    assert A.reversal_probability([100, 120], 0.05) == pytest.approx(0.5)


def test_calibration_freeze_rule():
    rows, ev = synth.campaign(CFG, seed=0)
    good = A.calibration_summary(ev[0], {}, CFG)
    assert good["frozen"], good["problems"]
    bad = [dict(e, stop_reason="max_tokens") if k == 0 else e for k, e in enumerate(ev[0])]
    assert not A.calibration_summary(bad, {}, CFG)["frozen"]


def test_analyze_end_to_end_synthetic():
    rows, ev = synth.campaign(CFG, seed=7, drift=lambda h: 1.2 if 9 <= h < 21 else 1.0)
    rows[3] = {"window": 3, "start_ts": rows[3]["start_ts"], "status": "missed"}
    ev.pop(3)
    r = A.analyze(rows, ev, CFG)
    assert r["windows"]["completed"] == 47 and r["windows"]["missed"] == 1
    assert r["RQ1"]["fixed"]["homogeneity_median_ttft"]["p"] < 0.01
    assert json.dumps(r, default=str)


def test_figures_render_synthetic(tmp_path):
    from p3.figures import all_figures

    rows, ev = synth.campaign(CFG, seed=1)
    ps = all_figures(rows, ev, CFG, tmp_path, syn=True)
    assert len(ps) == 8 and all(p.exists() and p.stat().st_size > 10_000 for p in ps)


def test_spearman_ties_and_constant():
    assert A.spearman([1, 1, 1, 1], [1, 2, 3, 4]) is None
    assert A.spearman([1, 2, 2, 3], [1, 2, 2, 3]) == pytest.approx(1.0)
    assert A.spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
