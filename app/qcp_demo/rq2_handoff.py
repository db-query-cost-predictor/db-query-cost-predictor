"""RQ1 -> RQ2 hand-off (docs/rq2/CONTRACT.md).

The backend supplies *selected original queries* to the RQ2 pipeline as an ``rq2-input-v1`` manifest, with provenance
(``selection``: method rq1 + model_id + prediction_id when the v1 model flagged the query, otherwise manual).
It also looks up the team's *recorded* RQ2 decisions for the query's family. Nothing is generated, executed or
deployed here, and the pipeline's own validator is the final judge of the manifest.
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

from . import paths, reports  # noqa: F401  (paths sets sys.path)
from query_cost_predictor.safety import SqlSafetyError, validate_read_only_sql
from rq2_pipeline.contract import FAMILIES, NAMES, load_queries, original_template, token_identity

_DATE = re.compile(r"date\s*'(\d{4}-\d{2}-\d{2})'", re.I)


def _extract(family: str, sql: str) -> dict[str, Any] | None:
    """Pull the parameters a registered template needs; the exact-template check below decides whether they fit."""
    flat = " ".join(sql.split())
    try:
        if family == "correlated_sum":
            m = re.search(r"s_nationkey\s*=\s*(\d+)", flat, re.I)
            return {"nation_key": int(m.group(1))} if m else None
        if family == "date_arithmetic":
            m = re.search(r"l_shipdate\s*\+\s*(\d+)\s+between\s+date\s*'(\d{4}-\d{2}-\d{2})'", flat, re.I)
            return {"days": int(m.group(1)), "start_date": m.group(2)} if m else None
        d = _DATE.search(flat)
        n = re.search(r"date\s*'\d{4}-\d{2}-\d{2}'\s*\+\s*(\d+)\s*\)?\s*$", flat, re.I) or \
            re.search(r"date\s*'\d{4}-\d{2}-\d{2}'\s*\+\s*(\d+)\s*\)", flat, re.I)
        if not (d and n):
            return None
        params: dict[str, Any] = {"days": int(n.group(1)), "start_date": d.group(1)}
        if family == "materialized_cte":
            q = re.search(r"l_quantity\s*>=\s*(\d+)", flat, re.I)
            if not q:
                return None
            params["quantity"] = int(q.group(1))
        return params
    except ValueError:
        return None


def detect_family(sql: str) -> tuple[str, dict[str, Any]] | None:
    try:
        norm = validate_read_only_sql(sql).sql
    except SqlSafetyError:
        return None
    for family in FAMILIES:
        params = _extract(family, norm)
        if params is None:
            continue
        try:
            if token_identity(norm) == token_identity(original_template(family, params)):
                return family, params
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
    return None


def recorded_evidence(family: str) -> dict[str, Any]:
    """The team's recorded RQ2 outcomes for this family (docs/rq2/results.csv); display only."""
    summary = reports.rq2_summary()
    rows = [q for q in summary["queries"] if q["family"] == NAMES[family]]
    return {"family_name": NAMES[family], "source": summary["source"], "queries": rows,
            "recommended": sum(q["decision"] == "RECOMMENDED" for q in rows),
            "rejected": sum(q["decision"].startswith("REJECTED") for q in rows), "total": len(rows)}


def build_manifest(sql: str, *, flagged_by: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return {supported, ...}. flagged_by = {"model_id", "prediction_id", ...} comes from a server-held prediction record when the v1 model selected this query."""
    hit = detect_family(sql)
    if hit is None:
        return {"supported": False, "registered_families": list(NAMES.values()),
                "reason": "The query is not one of the five registered RQ2 shapes (or its parameters do not fit the template). "
                          "The RQ2 pipeline would mark it REVIEW_REQUIRED without calling the LLM, so it is not exported."}
    family, params = hit
    norm = validate_read_only_sql(sql).sql
    digest = hashlib.sha256(norm.encode("utf-8")).hexdigest()
    item: dict[str, Any] = {"id": f"qcp-{family.replace('_', '-')}-{digest[:8]}", "family": family, "parameters": params, "sql": norm}
    if flagged_by:
        # the prediction_id must name a record the caller holds (the server issues it); it is never derived from client-supplied numbers
        if not flagged_by.get("prediction_id") or not flagged_by.get("model_id"):
            raise ValueError("an RQ1 selection needs the model_id and prediction_id of a recorded prediction")
        item["selection"] = {"method": "rq1", "model_id": flagged_by["model_id"], "prediction_id": flagged_by["prediction_id"]}
    else:
        item["selection"] = {"method": "manual"}
    manifest = {"version": "rq2-input-v1", "queries": [item]}
    checked = load_queries(manifest)  # the pipeline's own validator: raises on any contract violation
    status = checked[0]["input_status"]
    return {"supported": status == "SUPPORTED", "family": family, "family_name": NAMES[family], "parameters": params,
            "manifest": manifest, "input_status": status, "selection": item["selection"], "evidence": recorded_evidence(family),
            "note": "Review the original and its parameters before running. The pipeline generates and verifies a rewrite; "
                    "nothing is deployed automatically."}
