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

from . import hints as hints_mod, paths, reports, rewrite as rewrite_mod
from query_cost_predictor.safety import SqlSafetyError, validate_read_only_sql
from .model import IntegrityError, Predictor, load_pilot_rows

MAX_BODY = 256 * 1024


class App:
    """Pilot demo model always; the RQ1 v1 models and dataset examples when their folders are supplied."""

    def __init__(self, v1_dir: str | None = None, dataset_dir: str | None = None, database_url: str | None = None, runs_dir: str | None = None) -> None:
        self.predictor = Predictor()
        self.v1 = None
        self.live = None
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


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "QCPDemo/1.0"

        def _send(self, code: int, body: bytes, ctype: str) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8")

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path in ("/", "/index.html"):
                self._send(200, (paths.STATIC_DIR / "index.html").read_bytes(), "text/html; charset=utf-8")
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

        def do_POST(self) -> None:  # noqa: N802
            route = self.path.split("?", 1)[0]
            if route in ("/api/hints", "/api/rewrite", "/api/explain", "/api/verify", "/api/rq2_export", "/api/rewrite_pipeline"):
                return self._aux(route)
            if route != "/api/predict":
                return self._json(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n > MAX_BODY:
                    return self._json(413, {"ok": False, "error": "request too large"})
                body = json.loads(self.rfile.read(n) or b"{}")
                sql = body.get("sql", "")
                plan = body.get("plan") or None
                sf = float(body.get("scale_factor", 1.0))
                wm = float(body.get("work_mem_kb", 4096))
                if not isinstance(sql, str):
                    raise ValueError("sql must be a string")
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json(400, {"ok": False, "error": f"bad request: {exc}"})
            if app.v1 is not None and plan is not None and str(plan).strip():
                try:
                    plan_obj = plan if not isinstance(plan, str) else json.loads(plan)
                except json.JSONDecodeError as exc:
                    return self._json(200, {"ok": False, "error": f"EXPLAIN plan is not valid JSON: {exc}"})
                return self._json(200, app.remember(app.v1.predict(sql, plan_obj, sf, wm), sql, plan_obj, sf, wm))
            out = app.predictor.predict(sql, plan)
            if out.get("ok") and app.v1 is not None:
                out["flags"].insert(0, {"level": "info", "code": "v1_needs_plan", "message": "Showing the small pilot-data fallback model. Paste a plain EXPLAIN (FORMAT JSON) plan to use the RQ1 v1 model."})
            self._json(200, app.remember(out, sql, plan, sf, wm))

        def _aux(self, route: str) -> None:
            from .live import LiveError
            from .rewrite import RewriteError
            try:
                n = int(self.headers.get("Content-Length", "0"))
                if n > MAX_BODY:
                    return self._json(413, {"ok": False, "error": "request too large"})
                body = json.loads(self.rfile.read(n) or b"{}")
                sql = body.get("sql", body.get("original", ""))
                if not isinstance(sql, str):
                    raise ValueError("sql must be a string")
                plan = body.get("plan") or None
                plan_obj = json.loads(plan) if isinstance(plan, str) and plan.strip() else (plan if isinstance(plan, (list, dict)) else None)
                wm = body.get("work_mem_kb")
                wm = int(float(wm)) if wm else None
            except (ValueError, json.JSONDecodeError) as exc:
                return self._json(400, {"ok": False, "error": f"bad request: {exc}"})
            try:
                if route == "/api/hints":
                    return self._json(200, {"ok": True, "hints": hints_mod.hints_for(sql, plan_obj)})
                if route == "/api/rq2_export":
                    from . import rq2_handoff
                    flagged = app.selection_from_record(sql, body.get("prediction_id"), body.get("threshold_ms"))   # the browser's claims are ignored
                    return self._json(200, {"ok": True, **rq2_handoff.build_manifest(sql, flagged_by=flagged)})
                if route == "/api/rewrite_pipeline":
                    if app.live is None:
                        return self._json(200, {"ok": False, "error": "The gated pipeline needs a database: start the server with --database-url (TPC-H schema)."})
                    if not rewrite_mod.provider_status()["available"]:
                        return self._json(200, {"ok": False, "error": "The gated pipeline needs an LLM key: set GROQ_API_KEY before starting."})
                    from . import pipeline
                    sf = float(body.get("scale_factor", 1.0))
                    wmk = wm or 4096
                    kw = {"opener": app.llm_opener} if app.llm_opener else {}
                    out = pipeline.run(
                        sql, live=app.live, hints_for=hints_mod.hints_for, log=app.attempts,
                        suggest=lambda q, h, pl, ms: rewrite_mod.suggest(q, h, pl, ms, **kw),
                        predict=lambda q, pl: app.predict_for(q, pl, sf, wmk),
                        threshold_ms=float(body.get("threshold_ms") or 1000), force=bool(body.get("force")),
                        work_mem_kb=wmk, model_label="RQ1 v1 reg_hgb_all" if app.v1 is not None else "small fallback model", provenance=app.provenance())
                    return self._json(200, out)
                if route == "/api/rewrite":
                    hs = hints_mod.hints_for(sql, plan_obj)
                    kw = {"opener": app.llm_opener} if app.llm_opener else {}
                    out = rewrite_mod.suggest(sql, hs, plan_obj, body.get("predicted_ms"), **kw)
                    out["hints"] = hs
                    return self._json(200, out)
                if app.live is None:
                    return self._json(200, {"ok": False, "error": "No database connected. Start the server with --database-url (or QCP_DATABASE_URL)."})
                if route == "/api/explain":
                    return self._json(200, {"ok": True, "plan": app.live.explain_plain(sql, wm)})
                rw = body.get("rewrite", "")
                if not isinstance(rw, str) or not rw.strip():
                    return self._json(200, {"ok": False, "error": "rewrite SQL is missing"})
                return self._json(200, app.live.verify_pair(sql, rw, wm))
            except (RewriteError, LiveError) as exc:
                return self._json(200, {"ok": False, "error": str(exc)})

        def log_message(self, fmt, *args):  # quiet default logging
            pass

    return Handler


def make_parser(description: str | None = None, default_port: int = 8000) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=description or __doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=default_port)
    ap.add_argument("--v1-results", default=os.environ.get("QCP_V1_RESULTS"), help="extracted results ZIP / run folder containing handoff/ (or set QCP_V1_RESULTS)")
    ap.add_argument("--database-url", default=os.environ.get("QCP_DATABASE_URL"), help="optional PostgreSQL connection string (TPC-H schema) for live EXPLAIN and rewrite verification (or QCP_DATABASE_URL)")
    ap.add_argument("--dataset", default=os.environ.get("QCP_DATASET"), help="extracted expanded_release ZIP folder, for real-case examples (or set QCP_DATASET)")
    return ap


def build_app(a: argparse.Namespace) -> App:
    """Shared start-up for the browser server and the FastAPI advisory endpoint."""
    if not (paths.MODEL_FILE.exists() and paths.MODEL_META.exists()):  # generated files are not committed to git
        print("Training the small fallback model from the pilot data (first start only, about a minute)...")
        from .model import train
        train()
    try:
        app = App(a.v1_results, a.dataset, a.database_url)
    except (FileNotFoundError, IntegrityError) as exc:
        raise SystemExit(str(exc))
    except Exception as exc:  # V1IntegrityError and friends: refuse to start rather than silently fall back
        raise SystemExit(f"{type(exc).__name__}: {exc}")
    st = rewrite_mod.provider_status()
    print("LLM rewrite: " + (f"{st['provider']} / {st['model']}" if st["available"] else "no key (set GROQ_API_KEY); hints still work"))
    print("Database: " + (f"connected, PostgreSQL {app.live.server_version}" if app.live else "not connected (optional: --database-url)"))
    print("RQ1 v1 models: " + (f"loaded, {app.v1.hash_checked} files hash-verified" if app.v1 else "not loaded (pass --v1-results to enable)"))
    return app


def main() -> None:
    a = make_parser().parse_args()
    app = build_app(a)
    srv = ThreadingHTTPServer((a.host, a.port), make_handler(app))
    print(f"Query Cost Predictor demo: http://{a.host}:{a.port}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
