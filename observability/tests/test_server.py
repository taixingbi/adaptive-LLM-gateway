"""HTTP API over a real localhost socket with a synthetic reader: endpoints, validation, errors, host guard."""

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

from cloudwatch_reader import CloudWatchReader
from fakes import MODEL, Clock, FakeCloudWatch, FakeSession, series
from server import Api, make_handler

NOW = 1797800400 + 7200


@pytest.fixture
def srv():
    cw = FakeCloudWatch(series(NOW - 3 * 3600, 170))
    clock = Clock(NOW)
    r = CloudWatchReader(["us-east-1"], account="751605536513", session_factory=lambda reg: FakeSession(cw), clock=clock)
    s = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = s.server_address[1]
    s.RequestHandlerClass = make_handler(Api(r, regions=["us-east-1"], clock=clock), port)
    t = threading.Thread(target=s.serve_forever, daemon=True)
    t.start()
    yield {"port": port, "cw": cw, "clock": clock}
    s.shutdown()


def get(srv, path, host=None):
    req = urllib.request.Request(f"http://127.0.0.1:{srv['port']}{path}", headers={"Host": host or f"127.0.0.1:{srv['port']}"})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, r.headers, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def j(srv, path, **kw):
    code, _, body = get(srv, path, **kw)
    return code, json.loads(body)


def test_dashboard_served_with_security_headers(srv):
    code, h, body = get(srv, "/")
    assert code == 200 and b"<title>Bedrock Observability</title>" in body
    assert "connect-src 'self'" in h["Content-Security-Policy"] and h["Cache-Control"] == "no-store"


def test_models_endpoint(srv):
    code, b = j(srv, "/api/models")
    assert code == 200
    m = b["regions"][0]["models"]
    assert m[0]["model"] == MODEL and m[0]["active_3h"] and m[0]["burndown_rate"] == 1
    assert [x for x in m if "claude" in x["model"]][0]["burndown_rate"] == 5


@pytest.mark.parametrize("rk,res,n", [("15m", 60, 15), ("1h", 60, 60), ("1d", 300, 288), ("1w", 1800, 336), ("1m", 3600, 720)])
def test_metrics_all_ranges(srv, rk, res, n):
    from metrics import RANGES
    span = RANGES[rk][0]
    code, b = j(srv, f"/api/metrics?model={MODEL}&region=us-east-1&start={NOW - span}&end={NOW}&resolution={rk}")
    assert code == 200 and b["resolution_s"] == res
    assert len(b["buckets"]) == n
    assert b["quotas"]["tpm"]["value"] == 8e6
    data = [x for x in b["buckets"] if x["state"] == "data"]
    assert data and all(x["tpm_avg"] <= x["tpm_max"] for x in data)


def test_metrics_iso_timestamps_and_raw_minutes(srv):
    from server import iso
    s0 = NOW - 2 * 3600
    code, b = j(srv, f"/api/metrics?model={MODEL}&region=us-east-1&start={iso(s0)}&end={iso(s0 + 600)}&resolution=60&raw=1")
    assert code == 200 and len(b["minutes"]) == 10 and b["start"] == iso(s0)
    m = b["minutes"][0]
    assert m["tpm_usage"] == 600 and m["rpm"] == 10 and m["tpm_util"] == pytest.approx(600 / 8e6)


@pytest.mark.parametrize("q,msg", [
    ("region=us-east-1", "model is required"), (f"model=nope&region=us-east-1", "unknown model"),
    (f"model={MODEL}&region=eu-west-9", "unknown region"), (f"model={MODEL}&resolution=7", "resolution must be"),
    (f"model={MODEL}&start=2026-12-20T12:00:00", "UTC offset"), (f"model={MODEL}&start=garbage", "bad timestamp"),
    (f"model={MODEL}&start={NOW}&end={NOW - 60}", "start must be before end"),
    (f"model={MODEL}&start={NOW - 40 * 86400}&end={NOW}&resolution=3600", "longer than 31 days"),
    (f"model={MODEL}&start={NOW - 30 * 86400}&end={NOW}&resolution=60", "too many buckets")])
def test_metrics_validation_errors(srv, q, msg):
    code, b = j(srv, "/api/metrics?" + q)
    assert code == 400 and msg in b["error"]


def test_latest_and_health(srv):
    code, b = j(srv, f"/api/latest?model={MODEL}&region=us-east-1")
    assert code == 200 and b["latest_data"]["state"] == "data" and b["current"] is not None
    code, h = j(srv, f"/api/health?model={MODEL}&region=us-east-1")
    assert code == 200 and h["ok"] and h["account"] == "751605536513" and h["freshness"] in ("live", "idle")


def test_health_reports_stale_when_latest_data_is_old(srv):
    srv["clock"].t += 2 * 3600
    code, h = j(srv, f"/api/health?model={MODEL}&region=us-east-1")
    assert h["freshness"] == "idle" and h["latest_data_age_s"] > 3600


def test_source_failure_maps_to_502_and_health_error(srv):
    j(srv, "/api/models")                                           # warm the model cache
    srv["cw"].fail = True
    srv["clock"].t += 60
    code, b = j(srv, f"/api/metrics?model={MODEL}&region=us-east-1&resolution=60")
    assert code == 502 and "metrics source unavailable" in b["error"]
    code, h = j(srv, f"/api/health?model={MODEL}&region=us-east-1")
    assert h["ok"] is False and h["freshness"] == "error"


def test_unknown_path_and_foreign_host(srv):
    assert j(srv, "/api/nope")[0] == 404
    code, b = j(srv, "/api/models", host="evil.example:8080")
    assert code == 403
