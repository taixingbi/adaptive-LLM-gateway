import math
import time

from slc.reservation import mpdispatch as mpd
from slc.reservation import overnight_mp


def test_split_round_robin_balances_roles():
    jobs = [mpd.Job("conditioner" if k < 9 else "probe", k, 10, "p", {}) for k in range(12)]
    parts = mpd.split(jobs, 4)
    assert sorted(len(p) for p in parts) == [3, 3, 3, 3]
    assert sum(len(p) for p in parts) == 12
    assert mpd.split(jobs[:2], 8) == [[jobs[0]], [jobs[1]]]


def test_next_fire_is_one_second_after_a_minute_with_warmup_lead():
    t = overnight_mp._next_fire(lead_s=25.0)
    assert t % 60 == 1.0
    assert t - time.time() >= 30.0 - 1e-6
    assert math.isfinite(t)


def test_warmup_request_exceeds_documented_max_output():
    assert mpd.WARM_MAX_TOKENS == 10_001
