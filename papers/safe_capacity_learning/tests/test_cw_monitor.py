from slc.reservation import cw_monitor


def _r(label, start, fetched, v):
    return {"label": label, "period_start": start, "fetched_at": fetched, "value": v}


def test_first_seen_and_settled_delay():
    s = "2026-12-05T12:00:00+00:00"
    rows = [_r("profile_Invocations", s, "2026-12-05T12:01:40+00:00", 5.0),
            _r("profile_Invocations", s, "2026-12-05T12:02:00+00:00", 9.0),
            _r("profile_Invocations", s, "2026-12-05T12:02:20+00:00", 9.0)]
    (d,) = cw_monitor.delays(rows)
    assert d["first_seen_s"] == 40.0 and d["settled_s"] == 60.0
    assert d["revised"] and d["final_value"] == 9.0 and d["n_fetches"] == 3


def test_queries_use_profile_dimension():
    q = cw_monitor.queries("us.amazon.nova-micro-v1:0")
    assert len(q) == len(cw_monitor.METRICS)
    assert all(x["MetricStat"]["Metric"]["Dimensions"][0]["Value"] == "us.amazon.nova-micro-v1:0" for x in q)


def test_sign_test_exact():
    from slc.reservation.report_window2 import sign_test

    assert sign_test(0, 0) is None
    assert abs(sign_test(5, 0) - 0.0625) < 1e-12
    assert sign_test(3, 3) == 1.0
