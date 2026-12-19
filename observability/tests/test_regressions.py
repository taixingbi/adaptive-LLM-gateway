"""Regression tests for defects found in the 2026-12-19 architecture review (one test per defect; synthetic data)."""

import json
import re
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

import cloudwatch_reader as cr
from cloudwatch_reader import CloudWatchReader, SourceError
from fakes import MODEL, REQUESTED_SERVICES, Clock, FakeCloudWatch, FakeSession, FakeSTS, series
from metrics import Minute, aggregate, burndown_rate, summary, tpm_usage
from server import Api, csp_for, make_handler

NOW = 1797800400 + 7200
HTML = (Path(__file__).resolve().parents[1] / "dashboard.html").read_text()


def reader(cw, clock, sts=None):
    return CloudWatchReader(["us-east-1"], account="751605536513", session_factory=lambda r: FakeSession(cw, sts=sts), clock=clock)


# --- D1 burndown: only documented rates; undocumented Claude -> unknown (no guessing) ------------------------------
@pytest.mark.parametrize("model,rate", [
    ("openai.gpt-5-6-sol", 10.0), ("us.anthropic.claude-sonnet-4-20250514-v1:0", 5.0), ("us.anthropic.claude-opus-4-1-20250805-v1:0", 5.0),
    ("us.anthropic.claude-sonnet-4-6", 5.0), ("anthropic.claude-3-haiku-20240307-v1:0", 1.0), ("us.amazon.nova-micro-v1:0", 1.0),
    ("us.anthropic.claude-opus-4-8", None), ("us.anthropic.claude-sonnet-5", None)])
def test_d1_burndown_table(model, rate):
    assert burndown_rate(model)[0] == rate


# --- D2 unknown burndown uses AWS's EstimatedTPMQuotaUsage and reports the implied rate -----------------------------
def test_d2_unknown_burndown_uses_cloudwatch_estimate():
    ms = [Minute(ts=NOW + i * 60, model="m", region="r", state="data", invocations=1, input_tokens=100, cache_write_tokens=0,
                 output_tokens=10, tpm_usage_cw=100 + 10 * 15, throttles_429=0, server_errors_5xx=0, client_errors_4xx=0) for i in range(5)]
    assert tpm_usage(ms[0], None) == 250
    sm = summary(ms, None, {}, NOW, NOW + 300)
    assert sm["tpm_source"] == "cloudwatch_estimate" and sm["implied_burndown"] == pytest.approx(15)
    b = aggregate(ms, 300, None, {}, NOW, NOW + 300)[0]
    assert b["tpm_avg"] == 250 and b["output_burndown_pm"] is None
    no_est = Minute(ts=NOW, model="m", region="r", state="data", output_tokens=5, input_tokens=5)
    assert tpm_usage(no_est, None) is None                                      # not published -> unavailable, not 0


# --- D3 partial / failed CloudWatch results are not shown as zero, and are re-requested ------------------------------
@pytest.mark.parametrize("status", ["PartialData", "InternalError"])
def test_d3_partial_response_is_incomplete_not_zero(status):
    clock = Clock(NOW)
    cw = FakeCloudWatch(series(NOW - 3600, 10), status=status)
    r = reader(cw, clock)
    ms = r.minutes("us-east-1", MODEL, NOW - 3600, NOW - 1800)
    assert {m.state for m in ms if m.ts >= NOW - 3600 + 600} == {"incomplete"}
    assert all(m.state == "data" for m in ms if m.ts < NOW - 3600 + 600)
    b = aggregate(ms, 1800, 1, {}, NOW - 3600, NOW - 1800)[0]
    assert b["partial"] and b["n_incomplete"] == 20
    n = len(cw.requests)
    cw.status = None
    clock.t += 1
    ms2 = r.minutes("us-east-1", MODEL, NOW - 3600, NOW - 1800)
    assert len(cw.requests) > n and {m.state for m in ms2 if m.ts >= NOW - 3600 + 600} == {"zero"}
    assert r.status()["last_error"]["kind"] == "partial"


# --- D4 thread safety: concurrent tabs share one fetch per range and get identical results ---------------------------
def test_d4_concurrent_reads_are_consistent_and_fetch_once():
    cw = FakeCloudWatch(series(NOW - 7200, 120), delay=0.02)
    r = reader(cw, Clock(NOW))
    with ThreadPoolExecutor(16) as ex:
        res = list(ex.map(lambda _: [(m.ts, m.state, m.invocations) for m in r.minutes("us-east-1", MODEL, NOW - 7200, NOW)], range(32)))
    assert all(x == res[0] for x in res) and len(res[0]) == 120
    final = [q for q in cw.requests if q[0] == NOW - 7200]
    assert len(final) == 1                                                      # history fetched exactly once
    assert len(cw.requests) <= 3


# --- D5 5-minute (older than 15 days) data: contiguous cache, no re-fetch on the next poll, bounded memory -----------
def test_d5_old_data_cached_contiguously_and_pruned(monkeypatch):
    clock = Clock(NOW)
    cw = FakeCloudWatch(series(NOW - 20 * 86400, 60))
    r = reader(cw, clock)
    r.minutes("us-east-1", MODEL, NOW - 30 * 86400, NOW)
    p300 = sum(1 for q in cw.requests if q[2] == 300)
    clock.t += 600
    r.minutes("us-east-1", MODEL, int(clock.t) - 30 * 86400, int(clock.t))
    assert sum(1 for q in cw.requests if q[2] == 300) - p300 <= 1             # at most the newly uncovered slice
    monkeypatch.setattr(cr, "CACHE_MAX_AGE_S", 86400)
    clock.t += 60
    r.minutes("us-east-1", MODEL, int(clock.t) - 3600, int(clock.t))
    oldest = min(min(c["rows"]) for c in r._final.values() if c["rows"])
    assert oldest >= clock.t - 86400 - 300


# --- D6 the reader can never create an inference client -----------------------------------------------------------------
def test_d6_no_inference_client_possible():
    r = reader(FakeCloudWatch({}), Clock(NOW))
    for svc in ("bedrock-runtime", "bedrock-agent-runtime", "sagemaker-runtime"):
        with pytest.raises(PermissionError):
            r.client("us-east-1", svc)
    REQUESTED_SERVICES.clear()
    api = Api(reader(FakeCloudWatch(series(NOW - 3600, 30)), Clock(NOW)), regions=["us-east-1"], clock=Clock(NOW))
    api.models({}); api.metrics({"model": MODEL, "region": "us-east-1", "window_start": str(NOW - 3600), "start": str(NOW - 600)})
    api.latest({"model": MODEL}); api.health({"model": MODEL})
    assert set(REQUESTED_SERVICES) <= {"cloudwatch", "sts", "service-quotas", "bedrock"}


# --- D7 classified errors: expired credentials, throttling, root identity --------------------------------------------
@pytest.fixture
def http():
    servers = []

    def start(cw, clock, sts=None):
        r = reader(cw, clock, sts)
        s = ThreadingHTTPServer(("127.0.0.1", 0), None)
        s.RequestHandlerClass = make_handler(Api(r, regions=["us-east-1"], clock=clock), s.server_address[1])
        threading.Thread(target=s.serve_forever, daemon=True).start()
        servers.append(s)
        return s.server_address[1], r
    yield start
    for s in servers:
        s.shutdown()


def call(port, path):
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers={"Host": f"127.0.0.1:{port}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, dict(r.headers), json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), json.loads(e.read() or b"null")


def test_d7_expired_credentials_and_throttling_are_classified(http):
    clock = Clock(NOW)
    cw = FakeCloudWatch(series(NOW - 600, 5))
    port, r = http(cw, clock)
    call(port, "/api/models")
    cw.error_code = "ExpiredTokenException"
    code, _, b = call(port, f"/api/metrics?model={MODEL}&region=us-east-1&resolution=60")
    assert code == 502 and b["kind"] == "credentials" and "refresh the research-admin session" in b["error"]
    cw.error_code = "ThrottlingException"
    clock.t += 60
    code, h, b = call(port, f"/api/metrics?model={MODEL}&region=us-east-1&resolution=60")
    assert code == 503 and b["kind"] == "throttled" and h["Retry-After"] == "30"


def test_d7_health_detects_expired_credentials_within_a_minute(http):
    clock = Clock(NOW)
    sts = FakeSTS()
    port, r = http(FakeCloudWatch({}), clock, sts)
    assert call(port, "/api/health")[2]["ok"]
    sts.error_code = "ExpiredToken"
    clock.t += 61
    h = call(port, "/api/health")[2]
    assert h["ok"] is False and "expired" in h["error"]


def test_d7_root_identity_refused():
    r = reader(FakeCloudWatch({}), Clock(NOW), sts=FakeSTS(arn="arn:aws:iam::751605536513:root"))
    with pytest.raises(SourceError, match="root"):
        r.identity()


# --- D8 whole-window summary, account-wide errors and quota history come from the backend ----------------------------
def test_d8_summary_account_errors_and_quota_history():
    data = series(NOW - 3600, 30)
    data[(MODEL, "InvocationThrottles")] = {NOW - 3000: 4.0}
    data[("__account__", "InvocationThrottles")] = {NOW - 3000: 4.0, NOW - 2000: 3.0}   # 3 unattributed to a model
    api = Api(reader(FakeCloudWatch(data), Clock(NOW)), regions=["us-east-1"], clock=Clock(NOW))
    b = api.metrics({"model": MODEL, "region": "us-east-1", "resolution": "60", "start": str(NOW - 900), "window_start": str(NOW - 3600)})
    assert len(b["buckets"]) == 15                                              # incremental slice ...
    sm = b["summary"]
    assert sm["n_data"] == 30 and sm["throttles_429"] == 4 and sm["tpm_max"] == 600   # ... but the summary covers the window
    assert b["account_errors"]["throttles_429"] == 7
    assert b["quota_history"]["tpm"]["requests"][0]["status"] == "APPROVED"
    # unaligned window_start equal to an unaligned start is accepted (both are aligned to the resolution)
    ok = api.metrics({"model": MODEL, "region": "us-east-1", "resolution": "1800", "start": str(NOW - 3599), "window_start": str(NOW - 3599)})
    assert ok["summary"]["start_ts"] == ok["start_ts"]
    from server import BadRequest
    with pytest.raises(BadRequest, match="window_start"):
        api.metrics({"model": MODEL, "region": "us-east-1", "start": str(NOW - 900), "window_start": str(NOW - 600)})


# --- D9 CSP without 'unsafe-inline': exact hashes of the inline blocks ---------------------------------------------------
def test_d9_hash_based_csp(http):
    import base64
    import hashlib
    csp = csp_for(HTML)
    assert "unsafe-inline" not in csp and "frame-ancestors 'none'" in csp and "base-uri 'none'" in csp
    for body in re.findall(r"<script>(.*?)</script>", HTML, re.S) + re.findall(r"<style>(.*?)</style>", HTML, re.S):
        assert "sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() in csp
    assert not re.search(r"<script[^>]*\son\w+=|\son(click|load|error)=", HTML)        # no inline event handlers
    port, _ = http(FakeCloudWatch({}), Clock(NOW))
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", headers={"Host": f"127.0.0.1:{port}"})
    with urllib.request.urlopen(req) as r:
        assert r.headers["Content-Security-Policy"] == csp and r.headers["X-Frame-Options"] == "DENY"


# --- D10 many concurrent requests (several tabs) stay bounded in CloudWatch calls -------------------------------------
def test_d10_concurrent_tabs_bounded_cloudwatch_calls(http):
    clock = Clock(NOW)
    cw = FakeCloudWatch(series(NOW - 3600, 60))
    port, r = http(cw, clock)
    call(port, "/api/models")
    paths = [f"/api/metrics?model={MODEL}&region=us-east-1&resolution=60&start={NOW - 3600}&window_start={NOW - 3600}",
             f"/api/latest?model={MODEL}&region=us-east-1", f"/api/health?model={MODEL}&region=us-east-1"] * 10
    with ThreadPoolExecutor(12) as ex:
        codes = [c for c, _, _ in ex.map(lambda p: call(port, p), paths)]
    assert codes == [200] * 30
    assert len(cw.requests) <= 4          # logical reads: window history, recent, account errors, 24 h extension
    per_min = sorted((s, e) for s, e, p in cw.requests if p == 60)
    assert all(a[1] <= b[0] for a, b in zip(per_min, per_min[1:]))              # no minute read twice, in any order


# --- D11 empty model catalog: the page says so instead of crashing --------------------------------------------------------
def test_d11_empty_catalog_renders_message(http, tmp_path):
    import subprocess
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if not Path(chrome).exists():
        pytest.skip("Chrome not installed")
    import time
    port, _ = http(FakeCloudWatch({}, models=(), active=()), time.time)
    out = subprocess.run([chrome, "--headless=new", "--disable-gpu", f"--user-data-dir={tmp_path}", "--virtual-time-budget=5000",
                          "--dump-dom", f"http://127.0.0.1:{port}/"], capture_output=True, text=True, timeout=90).stdout
    assert re.search(r'id="banner"[^>]*class="banner show"|class="banner show"[^>]*id="banner"', out)
    assert "No Bedrock CloudWatch metrics found" in re.search(r'id="banner".*?</div>', out, re.S).group(0)


# --- D12 cost: steady-state polling reads CloudWatch at most twice a minute per selection --------------------------------
def test_d12_steady_state_cloudwatch_cost():
    clock = Clock(NOW)
    cw = FakeCloudWatch(series(NOW - 7200, 180))
    r = reader(cw, clock)
    api = Api(r, regions=["us-east-1"], clock=clock)
    api.models({})
    def poll(full):
        ws = int(clock.t) - 3600
        api.metrics({"model": MODEL, "region": "us-east-1", "resolution": "60", "window_start": str(ws),
                     "start": str(ws if full else int(clock.t) - 960)})
        api.latest({"model": MODEL, "region": "us-east-1"})
    poll(True)
    base = r.calls["metrics_requested"]
    for _ in range(60):                       # 10 minutes of 10-s polls (visible tab)
        clock.t += 10
        poll(False)
    per_min = (r.calls["metrics_requested"] - base) / 10
    assert per_min <= 2 * 8 + 3 * 0.5 + 0.5    # recent window <= 2 reads/min x 8 metrics; account errors every 2 min
