"""dashboard.html: single self-contained file, client polling logic (node), and a real render in headless Chrome."""

import json
import re
import shutil
import subprocess
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from cloudwatch_reader import CloudWatchReader
from fakes import Clock, FakeCloudWatch, FakeSession, series
from server import Api, make_handler

HTML = (Path(__file__).resolve().parents[1] / "dashboard.html").read_text()
CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"


def test_single_self_contained_file():
    assert not re.search(r"""(src|href)\s*=\s*["']?https?://""", HTML)            # no CDN or external asset
    assert "@import" not in HTML and "<link" not in HTML
    assert not re.search(r"<script[^>]+src=", HTML)
    for banned in ("react", "AKIA", "aws_secret", "aws_access_key"):
        assert banned.lower() not in HTML.lower()
    assert "innerHTML" not in HTML                                                   # untrusted labels via textContent


NODE_TEST = r"""
const L = require(process.argv[2]);
const assert = require("assert");
const win = L.windowFor("1h", 1797807600);
assert.strictEqual(win.res, 60); assert.strictEqual(win.start, 1797807600 - 3600);
const m = new Map();
// first load: everything
assert.strictEqual(L.incrementalStart(m, win), win.start);
const bs = []; for (let t = win.start; t < win.end; t += 60) bs.push({ ts: t, tpm_avg: 1, state: "data" });
let r = L.mergeBuckets(m, "M", "R", bs, win);
assert.strictEqual(r.added, 60); assert.strictEqual(m.size, 60);
// incremental: newest bucket minus 15 min lookback
assert.strictEqual(L.incrementalStart(m, win), win.end - 60 - 900);
// duplicates are deduplicated, a revised bucket replaces the old one
r = L.mergeBuckets(m, "M", "R", [{ ts: win.end - 60, tpm_avg: 7, state: "data" }, { ts: win.end - 120, tpm_avg: 1, state: "data" }], win);
assert.strictEqual(m.size, 60); assert.strictEqual(r.revised, 1); assert.strictEqual(r.added, 0);
assert.strictEqual(m.get(L.bucketKey("M", "R", win.end - 60)).tpm_avg, 7);
// window slides: buckets older than the window are dropped
const win2 = L.windowFor("1h", 1797807600 + 300);
L.mergeBuckets(m, "M", "R", [{ ts: win2.end - 60, tpm_avg: 2, state: "data" }], win2);
assert.ok([...m.values()].every((b) => b.ts >= win2.start));
assert.deepStrictEqual(L.sortedBuckets(m).map((b) => b.ts), [...m.values()].map((b) => b.ts).sort((a, b) => a - b));
// backoff: 10 s normal, doubling to 60 s on failures
assert.deepStrictEqual([0, 1, 2, 3, 4, 9].map(L.backoffMs), [10000, 10000, 20000, 40000, 60000, 60000]);
// hidden tab polls at most once a minute; a server Retry-After is honoured
assert.strictEqual(L.pollDelayMs(0, false, 0), 10000);
assert.strictEqual(L.pollDelayMs(0, true, 0), 60000);
assert.strictEqual(L.pollDelayMs(1, false, 30), 30000);
assert.strictEqual(L.pollDelayMs(4, true, 0), 60000);
// all five ranges
assert.deepStrictEqual(Object.fromEntries(Object.entries(L.RANGES).map(([k, v]) => [k, v[1]])), { "15m": 60, "1h": 60, "1d": 300, "1w": 1800, "1m": 3600 });
// formatting distinguishes zero from missing
assert.strictEqual(L.fmtNum(0), "0"); assert.strictEqual(L.fmtNum(null), "—"); assert.strictEqual(L.fmtNum(8000000), "8.00M");
assert.strictEqual(L.fmtPct(0.155), "16%"); assert.strictEqual(L.fmtPct(0.00004), "<0.01%"); assert.strictEqual(L.fmtPct(null), "—");
console.log("ok");
"""


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_client_logic_in_node(tmp_path):
    logic = re.search(r"<script>\s*\"use strict\";\s*// =+\s*// Section 1 - pure helpers.*?</script>", HTML, re.S).group(0)
    (tmp_path / "logic.js").write_text(logic.replace("<script>", "").replace("</script>", ""))
    (tmp_path / "t.js").write_text(NODE_TEST)
    out = subprocess.run(["node", str(tmp_path / "t.js"), str(tmp_path / "logic.js")], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "ok"


@pytest.mark.skipif(not Path(CHROME).exists(), reason="Chrome not installed")
def test_renders_in_headless_chrome(tmp_path):
    import time
    now = time.time() // 60 * 60
    cw = FakeCloudWatch(series(int(now - 3600), 50))
    r = CloudWatchReader(["us-east-1"], account="751605536513", session_factory=lambda reg: FakeSession(cw), clock=time.time)
    s = ThreadingHTTPServer(("127.0.0.1", 0), None)
    port = s.server_address[1]
    s.RequestHandlerClass = make_handler(Api(r, regions=["us-east-1"]), port)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        out = subprocess.run([CHROME, "--headless=new", "--disable-gpu", f"--user-data-dir={tmp_path}", "--virtual-time-budget=8000",
                              "--window-size=1400,1800", "--dump-dom", f"http://127.0.0.1:{port}/"],
                             capture_output=True, text=True, timeout=90)
    finally:
        s.shutdown()
    dom = out.stdout
    assert "Current TPM quota usage" in dom and "Applied TPM quota" in dom and "8.00M" in dom
    assert dom.count("<path") >= 8                                     # line series drawn in the five charts
    assert "Average TPM" in dom and "429 throttles" in dom
    assert "us.amazon.nova-micro-v1:0" in dom
    pill = re.search(r'id="fresh".*?class="txt">([^<]*)<', dom, re.S).group(1)
    assert pill.startswith(("Live", "Idle")), pill                     # connected, not stale or unreachable
