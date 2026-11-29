"""Read-only advisory core: SQL in, estimate + warning out, rewrite verifier optional.

Framework-free so the FastAPI endpoint (api.py) and tests share it.

  * The estimate uses a PLAIN EXPLAIN (never ANALYZE) fetched from the connected database, or a plan you supply; with neither
    it falls back to the SQL-text-only model and says so.
  * Nothing is executed for the estimate. Only when ``verify_rewrite`` is true (default false) does the gated rewrite pipeline run
    the original and its candidate, read-only, on the connected database; a rewrite is returned only if every gate passed.
"""
from __future__ import annotations

import json
from typing import Any

from . import hints as hints_mod, paths, rewrite as rewrite_mod  # noqa: F401
from .live import LiveBusy, LiveError
from query_cost_predictor.safety import SqlSafetyError, validate_read_only_sql

DISCLAIMER = ("Advisory estimate for TPC-H-style queries on PostgreSQL 16 (scale factors 0.1 and 1). It is a typical (median-like) runtime with an "
              "error band, not a guarantee. Nothing was executed to produce it. A 10-second flag is not offered.")
_OUT_OF_SCOPE = {"unknown_tables", "scale_factor", "work_mem", "range", "cost_out_of_range"}


class AdviceError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status, self.message = status, message


def advise(app, sql: str, *, work_mem_kb: int = 4096, scale_factor: float = 1.0, threshold_ms: float = 1000.0,
           verify_rewrite: bool = False, plan: Any = None) -> dict[str, Any]:
    try:
        norm = validate_read_only_sql(sql).sql
    except SqlSafetyError as exc:
        raise AdviceError(422, f"Rejected ({exc.reason_code}): {exc.detail}. Only a single read-only SELECT/WITH is accepted.")

    plan_obj, plan_source = None, "none"
    if plan:
        try:
            plan_obj = json.loads(plan) if isinstance(plan, (str, bytes)) else plan
        except ValueError:
            raise AdviceError(422, "plan is not valid JSON; supply the output of EXPLAIN (FORMAT JSON), not ANALYZE")
        try:
            from .features import parse_plan_json
            parse_plan_json(plan_obj)  # shape and size bounds
        except ValueError as exc:
            raise AdviceError(422, f"plan is not usable: {exc}")
        plan_source = "provided"
    elif app.live is not None:
        try:
            with app.live.session(work_mem_kb) as s:
                plan_obj = s.plan(norm)  # plain EXPLAIN (FORMAT JSON): plans, never executes
        except LiveBusy as exc:
            raise AdviceError(409, str(exc))
        except LiveError as exc:
            raise AdviceError(422, f"The database could not plan this query: {exc}")
        plan_source = "database"

    pred = app.predict_for(norm, plan_obj, scale_factor, work_mem_kb)
    if not pred.get("ok"):
        raise AdviceError(422, pred.get("error", "no estimate"))
    ms = pred.get("predicted_ms")
    slow = ms is not None and ms >= threshold_ms
    flags = pred.get("flags", [])
    out_of_scope = ms is None or any(f["level"] == "warn" and f["code"] in _OUT_OF_SCOPE for f in flags)
    messages: list[str] = []
    if ms is None:
        messages.append(pred.get("withheld_reason") or "No estimate: the query is outside the model's scope.")
    elif slow:
        messages.append(f"Estimated {ms:.0f} ms, at or above your {threshold_ms:g} ms threshold: likely time-consuming.")
    messages += [f["message"] for f in flags if f["level"] == "warn"]
    if pred.get("mode") != "v1":
        messages.append("Estimate from the small SQL-text fallback model" + (" (plan supplied)" if plan_obj is not None else "; supply a plan or connect a database for the full v1 model") + ".")
    level = "NO_ESTIMATE" if ms is None else ("SLOW" if slow else "OK")

    result: dict[str, Any] = {
        "ok": True,
        "estimate": None if ms is None else {
            "runtime_ms": ms, "kind": "typical (median-like) runtime", "mode": pred.get("mode"),
            "model": "reg_hgb_all" if pred.get("mode") == "v1" else "pilot fallback",
            "band_50_ms": pred.get("band_50"), "band_90_ms": pred.get("band_90"), "band_scheme": pred.get("band_scheme"),
            "prob_ge_1s": pred.get("prob_ge_1s"), "plan_source": plan_source,
        },
        "warning": {"level": level, "slow": bool(slow), "out_of_scope": bool(out_of_scope), "threshold_ms": threshold_ms, "messages": messages},
        "hints": hints_mod.hints_for(norm, plan_obj),
        "rewrite": None,
        "disclaimer": DISCLAIMER,
    }
    if verify_rewrite:
        result["rewrite"] = _rewrite(app, norm, work_mem_kb, scale_factor, threshold_ms)
    return result


def _rewrite(app, sql: str, work_mem_kb: int, scale_factor: float, threshold_ms: float) -> dict[str, Any]:
    if app.live is None:
        return {"status": "UNAVAILABLE", "reason": "No database is connected; a rewrite cannot be verified, so none is offered."}
    if not rewrite_mod.provider_status()["available"]:
        return {"status": "UNAVAILABLE", "reason": "No LLM key is configured (GROQ_API_KEY)."}
    from . import pipeline
    kw = {"opener": app.llm_opener} if app.llm_opener else {}
    out = pipeline.run(
        sql, live=app.live, hints_for=hints_mod.hints_for, log=app.attempts,
        suggest=lambda q, h, pl, ms: rewrite_mod.suggest(q, h, pl, ms, **kw),
        predict=lambda q, pl: app.predict_for(q, pl, scale_factor, work_mem_kb),
        threshold_ms=threshold_ms, force=False, work_mem_kb=work_mem_kb,
        model_label="RQ1 v1 reg_hgb_all" if app.v1 is not None else "small fallback model", provenance=app.provenance())
    if not out.get("ok"):
        raise AdviceError(422, out.get("error", "rewrite pipeline failed"))
    if out["status"] == "BUSY":
        raise AdviceError(409, out["reason"])
    res = {"status": out["status"], "reason": out["reason"], "steps": out["steps"], "funnel": out["stats"].get("funnel"),
           "success_rate": out["stats"].get("success_rate"), "limits": out["limits"]}
    if out["status"] == "RECOMMENDED":  # a rewrite is exposed only when every gate passed
        t = out["timing"]
        res.update({"rewritten_sql": out["candidate_sql"], "explanation": out["explanation"], "risks": out["risks"], "banner": out["banner"],
                    "timing": {k: t[k] for k in ("median_ratio", "primary_wins", "aa_wins", "aa_reverse_wins", "median_reduction_percent")}})
    return res
