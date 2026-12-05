from __future__ import annotations

import pytest

from slc.paths import WORKLOAD_DIR
from slc.workloads import generate_arrivals, load_workload

ALL = sorted(p.stem for p in WORKLOAD_DIR.glob("*.yaml"))


def _sig(arrivals):
    return [(round(a.t, 9), a.tenant_id, a.input_tokens, a.max_tokens, a.segment) for a in arrivals]


@pytest.mark.parametrize("name", ALL)
def test_workload_generation_is_deterministic(name) -> None:
    a = load_workload(name, seed=3)
    b = load_workload(name, seed=3)
    assert a.fingerprint() == b.fingerprint()
    assert _sig(generate_arrivals(a)) == _sig(generate_arrivals(b))


@pytest.mark.parametrize("name", ["token_burst", "stochastic_nonstationary"])
def test_different_seed_changes_arrivals(name) -> None:
    a, b = load_workload(name, seed=1), load_workload(name, seed=2)
    assert _sig(generate_arrivals(a)) != _sig(generate_arrivals(b))


def test_stochastic_schedule_depends_only_on_workload_seed() -> None:
    a = load_workload("stochastic_nonstationary", seed=4)
    b = load_workload("stochastic_nonstationary", seed=4)
    c = load_workload("stochastic_nonstationary", seed=5)
    assert [vars(s) for s in a.segments] == [vars(s) for s in b.segments]
    assert [vars(s) for s in a.segments] != [vars(s) for s in c.segments]
    assert [vars(x) for x in a.background] == [vars(x) for x in b.background]


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5, 101])
def test_stochastic_regimes_are_contiguous_and_bounded(seed) -> None:
    wl = load_workload("stochastic_nonstationary", seed=seed)
    segs = wl.segments
    assert segs[0].start_s == 0 and segs[-1].end_s == wl.duration_s
    for prev, cur in zip(segs, segs[1:]):
        assert cur.start_s == pytest.approx(prev.end_s)
    for s in segs[:-1]:
        assert 30 - 1e-6 <= s.end_s - s.start_s <= 60 + 1e-6
    for s in segs:
        assert 100 <= s.rpm <= 900
        assert sum(wl.tenant_rpm(s).values()) == pytest.approx(s.rpm)  # renormalised mix


def test_phase_transitions_token_burst() -> None:
    wl = load_workload("token_burst", seed=1)
    assert wl.segment_at(0).name == "normal"
    assert wl.segment_at(119.999).name == "normal"
    assert wl.segment_at(120).name == "burst"
    assert wl.segment_at(300).name == "recovery"
    assert wl.segment_at(480) is None
    b = wl.segment_at(150)
    assert (b.input_tokens, b.max_tokens) == (5000, 256)
    assert sum(wl.tenant_rpm(b).values()) == pytest.approx(500)


def test_paper_tenant_mix_preserved() -> None:
    wl = load_workload("token_burst", seed=1)
    tiers = [p["tier"] for p in wl.profiles]
    assert len(tiers) == 100
    assert (tiers.count("P1"), tiers.count("P2"), tiers.count("P3")) == (10, 60, 30)
    slo = {p["tier"]: p["ttft_slo_ms"] for p in wl.profiles}
    assert slo == {"P1": 1000, "P2": 2000, "P3": 5000}


def test_noisy_neighbor_only_victim_bursts() -> None:
    wl = load_workload("noisy_neighbor", seed=1)
    before, burst = wl.segments[0], wl.segments[1]
    rb, rr = wl.tenant_rpm(before), wl.tenant_rpm(burst)
    assert rr["tenant-007"] == pytest.approx(10 * rb["tenant-007"])
    assert all(rr[t] == pytest.approx(rb[t]) for t in rb if t != "tenant-007")
    # Offered TPM ~ 100% of C0 outside the burst.
    assert wl.segment_offered_tpm(before) == pytest.approx(100_000)


def test_provider_contraction_background_window() -> None:
    wl = load_workload("provider_contraction", seed=1)
    assert wl.pressure_window == (360, 600)
    assert wl.background_tpm(359) == 0 and wl.background_tpm(360) > 0 and wl.background_tpm(600) == 0


def test_multi_phase_has_both_token_and_rpm_shocks() -> None:
    wl = load_workload("multi_phase_nonstationary", seed=1)
    names = [s.name for s in wl.segments]
    assert names == ["low", "medium", "token_burst", "recovery1", "rpm_burst", "recovery2", "moderate"]
    by = {s.name: s for s in wl.segments}
    assert by["token_burst"].rpm == by["medium"].rpm and by["token_burst"].input_tokens == 5000
    assert by["rpm_burst"].rpm > by["medium"].rpm and by["rpm_burst"].input_tokens == 500


def test_locust_scenario_segments_match_schedule() -> None:
    wl = load_workload("noisy_neighbor", seed=2)
    exp = wl.to_locust_scenario("run-x")
    assert exp["run_id"] == "run-x" and exp["workload_seed"] == 2 and len(exp["profiles"]) == 100
    assert [s["name"] for s in exp["segments"]] == [s.name for s in wl.segments]
    assert exp["segments"][1]["tenant_rpm"]["tenant-007"] == pytest.approx(wl.tenant_rpm(wl.segments[1])["tenant-007"])
    assert exp["segments"][0]["prompt_class"] == "medium"


def test_overlapping_segments_rejected(tmp_path) -> None:
    p = tmp_path / "bad.yaml"
    p.write_text(
        "name: bad\nduration_s: 60\nsegments:\n"
        "  - {name: a, start_s: 0, end_s: 40, rpm: 1, input_tokens: 1, max_tokens: 1}\n"
        "  - {name: b, start_s: 30, end_s: 60, rpm: 1, input_tokens: 1, max_tokens: 1}\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        load_workload(p, seed=1)
