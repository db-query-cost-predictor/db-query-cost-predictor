"""Tiny dependency-free HTTP server: `python -m qcp_demo.server [--port 8000]`."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import secrets
import threading
from collections import OrderedDict
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import hints as hints_mod, paths, reports, rewrite as rewrite_mod, security
from query_cost_predictor.safety import SqlSafetyError, validate_read_only_sql
from .model import IntegrityError, Predictor, load_pilot_rows

MAX_BODY = security.MAX_BODY
MAX_CONCURRENT_REQUESTS = 16
REQUEST_TIMEOUT_S = 30


class App:
    """Pilot demo model always; the RQ1 v1 models and dataset examples when their folders are supplied."""

    def __init__(self, v1_dir: str | None = None, dataset_dir: str | None = None, database_url: str | None = None, runs_dir: str | None = None) -> None:
        self.predictor = Predictor()
        self.v1 = None
        self.live = None
        self.token = secrets.token_urlsafe(24)          # handed only to pages this server serves; required on every privileged request
        self.allowed_hosts = set(security.LOOPBACK)
        self._preds: "OrderedDict[str, dict]" = OrderedDict()
        self._pred_lock = threading.Lock()
        self.llm_opener = None  # tests inject a fake transport here
        from .attempts import AttemptLog
        self.attempts = AttemptLog(Path(runs_dir or os.environ.get("QCP_RUNS_DIR") or paths.APP_DIR / "runs"))
        if database_url:
            from .live import Live
            self.live = Live(database_url)
        self.examples: list[dict] = []
        if v1_dir:
            from .v1 import V1Predictor
            self.v1 = V1Predictor(Path(v1_dir))
        if dataset_dir:
            from .dataset import build_examples, find_dataset_root
            for e in build_examples(find_dataset_root(Path(dataset_dir))):
                self.examples.append({**e, "kind": "v1"})
        self.examples += [{**e, "kind": "pilot"} for e in reports.examples(load_pilot_rows())]

    def predict_for(self, sql: str, plan, scale_factor: float, work_mem_kb: float) -> dict:
        """Same routing as /api/predict: the v1 model when a plan is available, else the small fallback."""
        if self.v1 is not None and plan:
            return self.v1.predict(sql, plan, scale_factor, work_mem_kb)
        return self.predictor.predict(sql, plan)

    # ---- server-owned prediction records: the only basis for an RQ1 selection in the RQ2 export
    def remember(self, out: dict, sql: str, plan, scale_factor: float, work_mem_kb: float) -> dict:
        """Attach a prediction_id to a successful estimate and keep the record on the server (bounded)."""
        if not out.get("ok") or out.get("predicted_ms") is None:
            return out
        try:
            norm = validate_read_only_sql(sql).sql
        except SqlSafetyError:
            return out
        plan_sha = hashlib.sha256(json.dumps(plan, sort_keys=True, default=str).encode()).hexdigest() if plan else None
        rec = {"id": "pred-" + secrets.token_hex(10), "sql_sha256": hashlib.sha256(norm.encode()).hexdigest(), "mode": out.get("mode"),
               "model": "reg_hgb_all" if out.get("mode") == "v1" else "pilot fallback", "run_id": self.v1.manifest["run_id"] if (self.v1 and out.get("mode") == "v1") else None,
               "plan_sha256": plan_sha, "scale_factor": scale_factor, "work_mem_kb": work_mem_kb, "predicted_ms": out["predicted_ms"]}
        with self._pred_lock:
            self._preds[rec["id"]] = rec
            while len(self._preds) > 2000:
                self._preds.popitem(last=False)
        out["prediction_id"] = rec["id"]
        return out

    def selection_from_record(self, sql: str, prediction_id, threshold_ms) -> dict | None:
        """RQ1 provenance for the export, or None (= manual). Needs a server-side v1 prediction for exactly this SQL at or above the threshold."""
        if not isinstance(prediction_id, str) or self.v1 is None:
            return None
        try:
            thr = float(threshold_ms)
            norm = validate_read_only_sql(sql).sql
        except (TypeError, ValueError, SqlSafetyError):
            return None
        if not (math.isfinite(thr) and thr > 0):
            return None
        with self._pred_lock:
            rec = self._preds.get(prediction_id)
        if (rec is None or rec["mode"] != "v1" or rec["sql_sha256"] != hashlib.sha256(norm.encode()).hexdigest() or rec["predicted_ms"] < thr
                or rec["run_id"] != self.v1.manifest["run_id"]):
            return None
        try:  # keep the backing record so another teammate can verify the selection
            path = self.attempts.path.parent / "predictions.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({**rec, "threshold_ms": thr, "used_for": "rq2_export"}, sort_keys=True) + "\n")
        except OSError:
            return None  # cannot preserve the evidence, so do not claim an RQ1 selection
        return {"model_id": rec["model"], "run_id": rec["run_id"], "predicted_ms": rec["predicted_ms"], "prediction_id": rec["id"]}

    def provenance(self) -> dict:
        """Identity of the prediction model, recorded with every rewrite attempt."""
        if self.v1 is not None:
            return {"predictor": "v1", "model": "reg_hgb_all", "run_id": self.v1.manifest["run_id"]}
        return {"predictor": "pilot fallback", "model": "pilot_models", "model_sha256": self.predictor.meta.get("model_sha256")}

    def example_list(self) -> list[dict]:
        return [{"i": i, "label": ("[v1] " if e["kind"] == "v1" else "") + e["label"], "kind": e["kind"]} for i, e in enumerate(self.examples)]

    def rq1(self) -> dict:
        q = reports.rq1_headline()
        if self.v1 and self.v1.metrics:
            rows = []
            for mid, role in (("reg_train_median", "baseline"), ("reg_cost_ols", "baseline (planner cost only)"),
                              ("reg_ridge_all", "learned"), ("reg_hgb_all", "learned (best)")):
                m = self.v1.metrics.get(mid)
                if m:
                    rows.append({"model": mid, "role": role, "median_q": m["median_qerror"]["value"], "p90_q": m["p90_qerror"]["value"], "p95_q": m["p95_qerror"]["value"]})
            q = {**q, "regression": rows, "source": "metrics_regression.csv from the results ZIP (run " + self.v1.manifest["run_id"] + "): pooled out-of-fold, fold_group, 4,784 development cases. Read from the saved file, not recomputed."}
        return q


class BoundedServer(ThreadingHTTPServer):
    """ThreadingHTTPServer with a cap on concurrent requests (extra connections get an immediate 503) and daemon threads."""
    daemon_threads = True

    def __init__(self, addr, handler, max_requests: int = MAX_CONCURRENT_REQUESTS) -> None:
        super().__init__(addr, handler)
        self._slots = threading.BoundedSemaphore(max_requests)

    def process_request(self, request, client_address) -> None:
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nRetry-After: 2\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
}


def make_handler(app: App):
    from .live import LiveError
    from .rewrite import RewriteError
    sec = security

    class Handler(BaseHTTPRequestHandler):
        server_version = "QCPDemo/1.0"
        timeout = REQUEST_TIMEOUT_S   # a client that stalls mid-request cannot hold a thread forever

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in SECURITY_HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

        def log_message(self, fmt, *args):  # quiet default logging
            pass

        # ------------------------------------------------------------------ GET
        def do_GET(self) -> None:  # noqa: N802
            try:
                sec.check_host(self.headers.get("Host"), app.allowed_hosts)   # blocks DNS rebinding; GET answers cannot be read cross-origin
            except sec.RequestRejected as exc:
                return self._json(exc.status, {"error": exc.message})
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                page = (paths.STATIC_DIR / "index.html").read_text(encoding="utf-8").replace("__QCP_TOKEN__", app.token)
                self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/meta":
                m = app.predictor.meta
                self._json(200, {"model": m, "rq1": app.rq1(), "examples": app.example_list(),
                                 "capabilities": {"llm": rewrite_mod.provider_status(),
                                                  "database": {"connected": app.live is not None, "server_version": app.live.server_version if app.live else None},
                                                  "gated_pipeline": {"ready": bool(app.live is not None and rewrite_mod.provider_status()["available"])}},
                                 "v1": app.v1.info() if app.v1 else {"loaded": False}})
            elif path == "/api/example":
                try:
                    e = app.examples[int(parse_qs(urlparse(self.path).query)["i"][0])]
                except (KeyError, ValueError, IndexError):
                    return self._json(404, {"error": "no such example"})
                self._json(200, e)
            elif path == "/api/rewrite_stats":
                self._json(200, app.attempts.stats())
            elif path == "/api/rq2":
                self._json(200, reports.rq2_summary())
            else:
                self._json(404, {"error": "not found"})

        # ------------------------------------------------------------------ POST
        def do_POST(self) -> None:  # noqa: N802
            route = self.path.split("?", 1)[0]
            try:
                if route not in ("/api/predict", "/api/hints", "/api/rewrite", "/api/explain", "/api/verify", "/api/rq2_export", "/api/rewrite_pipeline"):
                    return self._json(404, {"error": "not found"})
                # admission first: nothing below (provider, database, models) runs for a request that fails any of these
                sec.check_privileged(self.headers.get("Host"), self.headers.get("Origin"), self.headers.get("Content-Type"),
                                     self.headers.get("X-QCP-Token"), app.token, app.allowed_hosts)
                body = sec.read_json_object(self.headers.get("Content-Length"), self.rfile.read)
                if route == "/api/predict":
                    return self._predict(body)
                return self._aux(route, body)
            except sec.RequestRejected as exc:
                return self._json(exc.status, {"ok": False, "error": exc.message})

        def _predict(self, body: dict) -> None:
            sql = sec.text(body, "sql", required=False)
            plan = sec.plan_field(body)
            sf = sec.number(body, "scale_factor", 1.0, 1e-6, 1000.0)
            wm = sec.number(body, "work_mem_kb", 4096, 1e-3, 1e7)
            if app.v1 is not None and plan is not None:
                return self._json(200, app.remember(app.v1.predict(sql, plan, sf, wm), sql, plan, sf, wm))
            out = app.predictor.predict(sql, plan)
            if out.get("ok") and app.v1 is not None:
                out["flags"].insert(0, {"level": "info", "code": "v1_needs_plan", "message": "Showing the small pilot-data fallback model. Paste a plain EXPLAIN (FORMAT JSON) plan to use the RQ1 v1 model."})
            self._json(200, app.remember(out, sql, plan, sf, wm))

        def _aux(self, route: str, body: dict) -> None:
            sql = sec.text(body, "original" if route == "/api/verify" else "sql")
            plan = sec.plan_field(body)
            try:
                if route == "/api/hints":
                    return self._json(200, {"ok": True, "hints": hints_mod.hints_for(sql, plan)})
                if route == "/api/rq2_export":
                    from . import rq2_handoff
                    flagged = app.selection_from_record(sql, body.get("prediction_id"), body.get("threshold_ms"))   # the browser's claims are ignored
                    return self._json(200, {"ok": True, **rq2_handoff.build_manifest(sql, flagged_by=flagged)})
                if route == "/api/rewrite":
                    try:  # the original must itself be admissible BEFORE anything is sent to the provider
                        validate_read_only_sql(sql)
                    except SqlSafetyError as exc:
                        return self._json(200, {"ok": False, "error": f"Rejected ({exc.reason_code}): {exc.detail}. Nothing was sent to the provider."})
                    hs = hints_mod.hints_for(sql, plan)
                    kw = {"opener": app.llm_opener} if app.llm_opener else {}
                    ms = body.get("predicted_ms")
                    ms = float(ms) if isinstance(ms, (int, float)) and not isinstance(ms, bool) and math.isfinite(ms) else None
                    out = rewrite_mod.suggest(sql, hs, plan, ms, **kw)
                    out["hints"] = hs
                    return self._json(200, out)
                if app.live is None:
                    need = "The gated pipeline needs a database: start the server with --database-url (TPC-H schema)." if route == "/api/rewrite_pipeline" \
                        else "No database connected. Start the server with --database-url (or QCP_DATABASE_URL)."
                    return self._json(200, {"ok": False, "error": need})
                wm = sec.exec_work_mem(body)   # execution routes only accept a safe work_mem
                if route == "/api/explain":
                    return self._json(200, {"ok": True, "plan": app.live.explain_plain(sql, wm)})
                if route == "/api/rewrite_pipeline":
                    if not rewrite_mod.provider_status()["available"]:
                        return self._json(200, {"ok": False, "error": "The gated pipeline needs an LLM key: set GROQ_API_KEY before starting."})
                    from . import pipeline
                    sf = sec.number(body, "scale_factor", 1.0, 1e-6, 1000.0)
                    thr = sec.number(body, "threshold_ms", 1000.0, 1e-9, 1e9)
                    kw = {"opener": app.llm_opener} if app.llm_opener else {}
                    out = pipeline.run(
                        sql, live=app.live, hints_for=hints_mod.hints_for, log=app.attempts,
                        suggest=lambda q, h, pl, ms: rewrite_mod.suggest(q, h, pl, ms, **kw),
                        predict=lambda q, pl: app.predict_for(q, pl, sf, wm),
                        threshold_ms=thr, force=sec.flag(body, "force"), work_mem_kb=wm,
                        model_label="RQ1 v1 reg_hgb_all" if app.v1 is not None else "small fallback model", provenance=app.provenance())
                    return self._json(200, out)
                rw = sec.text(body, "rewrite")
                return self._json(200, app.live.verify_pair(sql, rw, wm))
            except (RewriteError, LiveError) as exc:
                return self._json(200, {"ok": False, "error": str(exc)})

    return Handler


def make_parser(description: str | None = None, default_port: int = 8000) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=description or __doc__)
    ap.add_argument("--host", default="127.0.0.1", help="address to bind (loopback only unless --allow-remote)")
    ap.add_argument("--allow-remote", action="store_true", help="allow binding a non-loopback address (the service can read your database and call your LLM provider)")
    ap.add_argument("--port", type=int, default=default_port)
    ap.add_argument("--v1-results", default=os.environ.get("QCP_V1_RESULTS"), help="extracted results ZIP / run folder containing handoff/ (or set QCP_V1_RESULTS)")
    ap.add_argument("--database-url", default=os.environ.get("QCP_DATABASE_URL"), help="optional PostgreSQL connection string (TPC-H schema, restricted reader role) for live EXPLAIN and rewrite verification (or QCP_DATABASE_URL)")
    ap.add_argument("--dataset", default=os.environ.get("QCP_DATASET"), help="extracted expanded_release ZIP folder, for real-case examples (or set QCP_DATASET)")
    return ap


def build_app(a: argparse.Namespace) -> App:
    """Shared start-up for the browser server and the FastAPI advisory endpoint."""
    security.check_bind(a.host, a.allow_remote)
    if not (paths.MODEL_FILE.exists() and paths.MODEL_META.exists()):  # generated files are not committed to git
        print("Training the small fallback model from the pilot data (first start only, about a minute)...")
        from .model import train
        train()
    try:
        app = App(a.v1_results, a.dataset, a.database_url)
    except (FileNotFoundError, IntegrityError) as exc:
        raise SystemExit(str(exc))
    except Exception as exc:  # V1IntegrityError, LiveError (role policy) and friends: refuse to start rather than silently fall back
        raise SystemExit(f"{type(exc).__name__}: {exc}")
    if a.allow_remote and security.hostname(a.host) not in security.LOOPBACK:
        app.allowed_hosts.add(security.hostname(a.host))
    st = rewrite_mod.provider_status()
    print("LLM rewrite: " + (f"{st['provider']} / {st['model']}" if st["available"] else "no key (set GROQ_API_KEY); hints still work"))
    print("Database: " + (f"connected as {app.live.identity['role']}, PostgreSQL {app.live.server_version}" if app.live else "not connected (optional: --database-url)"))
    print("RQ1 v1 models: " + (f"loaded, {app.v1.hash_checked} files hash-verified" if app.v1 else "not loaded (pass --v1-results to enable)"))
    return app


def main() -> None:
    a = make_parser().parse_args()
    app = build_app(a)
    srv = BoundedServer((a.host, a.port), make_handler(app))
    print(f"Query Cost Predictor demo: http://{a.host}:{a.port}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
