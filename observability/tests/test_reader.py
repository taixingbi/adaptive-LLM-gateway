"""CloudWatch reader with synthetic fakes: pagination, range queries, incremental caching, revisions, 5-min retention."""

import pytest

from cloudwatch_reader import CloudWatchReader, SourceError
from fakes import CLAUDE, MODEL, Clock, FakeCloudWatch, FakeSession, series

NOW = 1797800400 + 7200


def reader(cw, clock, account="751605536513"):
    return CloudWatchReader(["us-east-1"], account="751605536513", session_factory=lambda r: FakeSession(cw, account), clock=clock)


def test_identity_refuses_other_account():
    r = reader(FakeCloudWatch({}), Clock(NOW), account="111111111111")
    with pytest.raises(SourceError, match="not the research account"):
        r.identity()


def test_models_use_modelid_only_dimension_and_active_flag():
    r = reader(FakeCloudWatch({}), Clock(NOW))
    ms = r.models("us-east-1")
    assert ms == [{"model": MODEL, "active_3h": True}, {"model": CLAUDE, "active_3h": False}]


def test_range_query_with_pagination_returns_every_minute():
    cw = FakeCloudWatch(series(NOW - 3600, 60), page=7)
    r = reader(cw, Clock(NOW))
    ms = r.minutes("us-east-1", MODEL, NOW - 3600, NOW)
    assert len(ms) == 60 and [m.ts for m in ms] == list(range(NOW - 3600, NOW, 60))
    assert all(m.state == "data" and m.invocations == 10 for m in ms)
    assert r.calls["get_metric_data"] > 2                                       # NextToken was followed


def test_incremental_polling_only_rereads_recent_window():
    clock = Clock(NOW)
    cw = FakeCloudWatch(series(NOW - 7200, 120))
    r = reader(cw, clock)
    r.minutes("us-east-1", MODEL, NOW - 3600, NOW)
    first = list(cw.requests)
    clock.t += 30                                                                # next poll after the micro-cache
    r.minutes("us-east-1", MODEL, NOW - 3600, int(clock.t))
    new = cw.requests[len(first):]
    assert new and all(s >= NOW - 900 - 60 for s, e, p in new)                   # no history re-read
    clock.t += 5
    n = len(cw.requests)
    r.minutes("us-east-1", MODEL, NOW - 3600, int(clock.t))
    assert len(cw.requests) == n                                                 # micro-cache: no extra call


def test_revised_record_replaces_previous_value_without_duplicates():
    clock = Clock(NOW)
    data = series(NOW - 600, 10)
    cw = FakeCloudWatch(data)
    r = reader(cw, clock)
    a = r.minutes("us-east-1", MODEL, NOW - 600, NOW)
    data[(MODEL, "InputTokenCount")][NOW - 120] = 9999.0                         # late correction from CloudWatch
    clock.t += 30
    b = r.minutes("us-east-1", MODEL, NOW - 600, NOW)
    assert len(b) == len(a) == len({m.key() for m in b})
    assert [m for m in b if m.ts == NOW - 120][0].input_tokens == 9999.0


def test_late_arriving_minute_turns_pending_into_data():
    clock = Clock(NOW)
    data = series(NOW - 600, 8)                                                  # last 2 minutes not yet published
    r = reader(FakeCloudWatch(data), clock)
    a = {m.ts: m.state for m in r.minutes("us-east-1", MODEL, NOW - 600, NOW)}
    assert a[NOW - 60] == "pending"
    for k, v in series(NOW - 120, 2).items():
        data[k].update(v)
    clock.t += 30
    b = {m.ts: m.state for m in r.minutes("us-east-1", MODEL, NOW - 600, NOW)}
    assert b[NOW - 60] == "data"


def test_old_range_uses_five_minute_periods():
    cw = FakeCloudWatch(series(NOW - 20 * 86400, 30))
    r = reader(cw, Clock(NOW))
    ms = r.minutes("us-east-1", MODEL, NOW - 20 * 86400, NOW - 19 * 86400)
    assert {m.granularity_s for m in ms} == {300}
    assert sum(m.invocations for m in ms if m.state == "data") == 300            # 30 minutes x 10, re-binned
    assert all(p == 300 for s, e, p in cw.requests)


def test_source_failure_raises_source_error():
    r = reader(FakeCloudWatch({}, fail=True), Clock(NOW))
    with pytest.raises(SourceError, match="synthetic network failure"):
        r.minutes("us-east-1", MODEL, NOW - 600, NOW)


def test_latest_returns_last_data_and_last_settled_minute():
    r = reader(FakeCloudWatch(series(NOW - 3600, 30)), Clock(NOW))
    lt = r.latest("us-east-1", MODEL)
    assert lt["latest_data"].ts == NOW - 3600 + 29 * 60
    assert lt["current"].state == "zero"                                         # idle now, settled: zero, not missing
