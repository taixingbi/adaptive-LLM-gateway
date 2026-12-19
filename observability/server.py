"""Local Bedrock observability API + dashboard. Binds 127.0.0.1 only; AWS credentials never leave this process.

    python observability/server.py [--port 8080] [--profile research-admin]

GET /                 dashboard.html (single self-contained file)
GET /api/models       regions, models (ModelId dimension), burndown rate and matched applied quotas
GET /api/metrics      ?model=&region=&start=&end=&resolution=   (start/end: ISO-8601 or epoch s, UTC; resolution s or a
                      range key 15m|1h|1d|1w|1m). Aggregated buckets; ?raw=1 also returns the one-minute records.
GET /api/latest       ?model=&region=   latest minute with data, and the latest settled minute (may be zero traffic)
GET /api/health       ?model=&region=   source connectivity, identity check, data freshness
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import os
import re
import sys
import time
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
from cloudwatch_reader import CloudWatchReader, SourceError  # noqa: E402
from metrics import RANGES, SETTLE_S, aggregate, burndown_rate, minute_dict, summary  # noqa: E402

HERE = Path(__file__).resolve().parent
ACCOUNT = "751605536513"
REGIONS = ["us-east-1", "us-east-2", "us-west-2"]
RESOLUTIONS = {60, 300, 1800, 3600}
MAX_RANGE_S = 31 * 86400
MAX_BUCKETS = 2000


class BadRequest(ValueError):
    pass


def _ts(v: str | None, default: float) -> float:
    if v in (None, ""):
        return default
    try:
        return float(v)
    except ValueError:
        pass
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError as exc:
        raise BadRequest(f"bad timestamp {v!r}") from exc
    if d.tzinfo is None:
        raise BadRequest(f"timestamp {v!r} needs a UTC offset")
    return d.timestamp()


def _clean(o):
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [_clean(v) for v in o]
    return o


def iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


class Api:
    """Request logic, independent of the HTTP layer (tested directly)."""

    def __init__(self, reader, regions=REGIONS, clock=time.time) -> None:
        self.r, self.regions, self.clock = reader, regions, clock

    def _sel(self, q: dict) -> tuple[str, str]:
        region = q.get("region") or self.regions[0]
        if region not in self.regions:
            raise BadRequest(f"unknown region {region!r}")
        model = q.get("model")
        if not model:
            raise BadRequest("model is required")
        if model not in {m["model"] for m in self.r.models(region)}:
            raise BadRequest(f"unknown model {model!r} in {region}")
        return region, model

    def models(self, q: dict) -> dict:
        self.r.identity()
        out = []
        for region in self.regions:
            try:
                ms = self.r.models(region)
            except SourceError as exc:
                out.append({"region": region, "error": str(exc), "models": []})
                continue
            rows = []
            for m in ms:
                bd, why = burndown_rate(m["model"])
                rows.append({**m, "burndown_rate": bd, "burndown_source": why})
            out.append({"region": region, "models": rows})
        return {"regions": out, "default_region": self.regions[0]}

    def metrics(self, q: dict) -> dict:
        region, model = self._sel(q)
        now = self.clock()
        rk = q.get("range")
        span, res_default = RANGES.get(rk, RANGES["1h"])
        end = min(_ts(q.get("end"), now), now)
        start = _ts(q.get("start"), end - span)
        res = q.get("resolution") or str(res_default)
        res = RANGES[res][1] if res in RANGES else res
        try:
            res = int(res)
        except ValueError as exc:
            raise BadRequest(f"bad resolution {q.get('resolution')!r}") from exc
        if res not in RESOLUTIONS:
            raise BadRequest(f"resolution must be one of {sorted(RESOLUTIONS)} s")
        if not start < end:
            raise BadRequest("start must be before end")
        if end - start > MAX_RANGE_S:
            raise BadRequest("range longer than 31 days")
        start = int(start) - int(start) % res
        end = int(math.ceil(end))
        if (end - start) / res > MAX_BUCKETS:
            raise BadRequest("too many buckets for this resolution")
        # optional whole-window summary (the browser polls incrementally but the cards describe the whole window)
        ws = q.get("window_start")
        wstart = None
        if ws not in (None, ""):
            wstart = int(_ts(ws, start))
            wstart -= wstart % res                                    # aligned like start
            if not wstart <= start or end - wstart > MAX_RANGE_S:
                raise BadRequest("window_start must be <= start and within 31 days of end")
        bd, why = burndown_rate(model)
        quotas = self.r.quotas(region, model)
        mins = self.r.minutes(region, model, wstart if wstart is not None else start, end)
        out = {"model": model, "region": region, "start": iso(start), "end": iso(end), "start_ts": start, "end_ts": end,
               "resolution_s": res, "burndown_rate": bd, "burndown_source": why, "quotas": quotas,
               "buckets": aggregate(mins, res, bd, quotas, start, end), "server_now": iso(now), "server_now_ts": now,
               "source": "cloudwatch AWS/Bedrock (ModelId dimension, account-wide)",
               "notes": {"settle_s": SETTLE_S, "server_errors": "InvocationServerErrors: all 5xx combined (503 not separable)",
                         "throttles": "InvocationThrottles (429); not counted in Invocations or the error metrics",
                         "tpm": "quota consumption = input + cache-write + output x burndown; not the in-flight reservation "
                                "(input + max_tokens) that drives throttling, and not the limit"}}
        if wstart is not None:
            out["summary"] = summary(mins, bd, quotas, wstart, end)
            try:
                out["account_errors"] = self.r.account_errors(region, wstart, end)
            except SourceError as exc:
                out["account_errors"] = {"error": str(exc)}
            out["quota_history"] = {k: self.r.quota_history(region, v["code"]) for k, v in quotas.items()
                                    if k in ("tpm", "rpm") and v}
        if q.get("raw") == "1":
            out["minutes"] = [minute_dict(m, bd, quotas) for m in mins]
        return out

    def latest(self, q: dict) -> dict:
        region, model = self._sel(q)
        bd, _ = burndown_rate(model)
        quotas = self.r.quotas(region, model)
        lt = self.r.latest(region, model)
        f = lambda m: minute_dict(m, bd, quotas) if m else None  # noqa: E731
        return {"model": model, "region": region, "latest_data": f(lt["latest_data"]), "current": f(lt["current"]),
                "quotas": quotas, "burndown_rate": bd, "server_now": iso(self.clock())}

    def health(self, q: dict) -> dict:
        t0 = time.perf_counter()
        out = {"server_now": iso(self.clock()), "source": "cloudwatch"}
        try:
            ident = self.r.identity()
            out.update({"ok": True, "account": ident["account"], "identity_arn": ident["arn"]})
        except SourceError as exc:
            return {**out, "ok": False, "error": str(exc), "freshness": "error"}
        if q.get("model"):
            try:
                region, model = self._sel(q)
                lt = self.r.latest(region, model)
                ld = lt["latest_data"]
                age = None if ld is None else self.clock() - (ld.ts + ld.granularity_s)
                out.update({"model": model, "region": region, "latest_data": iso(ld.ts) if ld else None, "latest_data_age_s": age,
                            "freshness": "live" if age is not None and age <= SETTLE_S + 60 else "idle"})
            except SourceError as exc:
                out.update({"ok": False, "error": str(exc), "freshness": "error"})
        st = self.r.status() if hasattr(self.r, "status") else {}
        out["last_source_error"] = st.get("last_error")
        out["calls"] = st.get("calls")
        out["latency_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        return out


def csp_for(html: str) -> str:
    """Hash-based CSP: only the exact inline <script>/<style> blocks of dashboard.html may run (no 'unsafe-inline')."""
    h = lambda body: "'sha256-" + base64.b64encode(hashlib.sha256(body.encode()).digest()).decode() + "'"  # noqa: E731
    scripts = " ".join(h(b) for b in re.findall(r"<script>(.*?)</script>", html, re.S))
    styles = " ".join(h(b) for b in re.findall(r"<style>(.*?)</style>", html, re.S))
    return (f"default-src 'none'; script-src {scripts}; style-src {styles}; connect-src 'self'; img-src data:; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def make_handler(api: Api, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    html_path = HERE / "dashboard.html"
    api_csp = "default-src 'none'; frame-ancestors 'none'"

    class H(BaseHTTPRequestHandler):
        server_version = "bedrock-observability"

        def log_message(self, fmt, *args):  # quieter: one line per API call
            sys.stderr.write("%s %s\n" % (datetime.now().strftime("%H:%M:%S"), fmt % args))

        def _send(self, code: int, body: bytes, ctype: str, csp: str = api_csp, extra: dict | None = None) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", csp)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj, extra: dict | None = None) -> None:
            self._send(code, json.dumps(_clean(obj), default=str).encode(), "application/json", extra=extra)

        def do_GET(self):  # noqa: N802
            if self.headers.get("Host") not in allowed_hosts:          # DNS-rebinding guard
                return self._json(403, {"error": "forbidden host"})
            u = urlparse(self.path)
            q = {k: v[-1] for k, v in parse_qs(u.query).items()}
            routes = {"/api/models": api.models, "/api/metrics": api.metrics, "/api/latest": api.latest, "/api/health": api.health}
            try:
                if u.path in ("/", "/dashboard.html"):
                    html = html_path.read_text()
                    return self._send(200, html.encode(), "text/html; charset=utf-8", csp=csp_for(html))
                if u.path in routes:
                    return self._json(200, routes[u.path](q))
                return self._json(404, {"error": "not found"})
            except BadRequest as exc:
                return self._json(400, {"error": str(exc)})
            except SourceError as exc:
                kind = getattr(exc, "kind", "source")
                if kind == "throttled":                                  # tell the browser to back off
                    return self._json(503, {"error": f"metrics source throttled: {exc}", "kind": kind}, {"Retry-After": "30"})
                return self._json(502, {"error": f"metrics source unavailable: {exc}", "kind": kind})
            except Exception as exc:  # noqa: BLE001
                traceback.print_exc()
                return self._json(500, {"error": f"internal error: {type(exc).__name__}"})

    return H


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    ap.add_argument("--profile", default=os.environ.get("AWS_PROFILE", "research-admin"))
    a = ap.parse_args(argv)
    reader = CloudWatchReader(REGIONS, account=ACCOUNT, profile=a.profile)
    try:
        ident = reader.identity()
    except SourceError as exc:
        print(f"refusing to start: {exc}", file=sys.stderr)
        return 2
    if ":root" in ident["arn"]:
        print("refusing to start: root credentials", file=sys.stderr)
        return 2
    reader.warm(REGIONS[0])
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), make_handler(Api(reader), a.port))
    print(f"Bedrock observability on http://localhost:{a.port}  (identity {ident['arn']})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
