"""Exact result comparison for the equivalence gate.

Reuses the RQ2 pipeline's own comparison (`rq2_pipeline.comparison.compare_results`: exact multiset with duplicates and NULLs,
declared ordering) and output-signature check (`rq2_pipeline.verification.signature_mismatch`: column names, case-sensitive, and
PostgreSQL type OIDs). Nothing here rounds, tolerates or lowercases.

Policy (declared, fail closed):
  * values are compared with ==, never with a numeric tolerance; NaN is made comparable (NaN == NaN here) and arrays/JSON are made hashable;
  * a value type that cannot be compared exactly makes the check INCONCLUSIVE, never equivalent;
  * if the original has a top-level ORDER BY, the row SEQUENCE must be identical (rows that tie on the sort key may legitimately come back
    in another order, so such a rewrite is rejected: the conservative side);
  * LIMIT/OFFSET/FETCH without a top-level ORDER BY is not deterministic, so equivalence cannot be decided (INCONCLUSIVE).
"""
from __future__ import annotations

import json
import math
from decimal import Decimal
from typing import Any, Sequence

from . import paths  # noqa: F401
from query_cost_predictor.sqltext import SqlLexError, significant_tokens
from rq2_pipeline.comparison import EQUIVALENT, INCONCLUSIVE, NOT_EQUIVALENT, compare_results
from rq2_pipeline.verification import OutputSignature, signature_mismatch


class UnsupportedValue(ValueError):
    pass


def exact_value(v: Any) -> Any:
    """A hashable stand-in for a result value that is equal exactly when the values are equal."""
    if v is None or isinstance(v, (bool, int, str, bytes, Decimal)):
        if isinstance(v, Decimal) and not v.is_finite():
            return ("decimal-special", str(v))
        return v
    if isinstance(v, float):
        return ("nan",) if math.isnan(v) else v
    if isinstance(v, memoryview):
        return bytes(v)
    if isinstance(v, (list, tuple)):
        return ("array",) + tuple(exact_value(x) for x in v)
    if isinstance(v, dict):
        try:
            return ("json", json.dumps(v, sort_keys=True, default=str))
        except (TypeError, ValueError) as exc:
            raise UnsupportedValue(f"cannot compare value of type {type(v).__name__} exactly") from exc
    if hasattr(v, "isoformat"):  # date / time / datetime / interval-like with a stable exact form
        return (type(v).__name__, v.isoformat()) if not hasattr(v, "total_seconds") else (type(v).__name__, v.total_seconds())
    raise UnsupportedValue(f"cannot compare value of type {type(v).__name__} exactly")


def order_info(sql: str) -> tuple[bool, bool]:
    """(has top-level ORDER BY, has top-level LIMIT/OFFSET/FETCH). Top level = outside every parenthesis."""
    try:
        toks = significant_tokens(sql)
    except SqlLexError:
        return False, False
    depth, order, limit = 0, False, False
    for i, t in enumerate(toks):
        if t.text == "(":
            depth += 1
        elif t.text == ")":
            depth -= 1
        elif depth == 0 and t.kind == "word":
            if t.value == "order" and i + 1 < len(toks) and toks[i + 1].value == "by":
                order = True
            elif t.value in ("limit", "offset", "fetch"):
                limit = True
    return order, limit


def compare(original_sql: str, o_sig: OutputSignature, o_rows: Sequence[tuple], rewrite_sig: OutputSignature, r_rows: Sequence[tuple],
            *, truncated: bool = False) -> dict[str, Any]:
    """Return {status: EQUIVALENT_ON_SNAPSHOT | NOT_EQUIVALENT | INCONCLUSIVE, detail, ordering, rows}."""
    base = {"rows": [len(o_rows), len(r_rows)]}
    has_order, has_limit = order_info(original_sql)
    if has_limit and not has_order:
        return {**base, "status": INCONCLUSIVE, "ordering": "NOT_CHECKED",
                "detail": "LIMIT/OFFSET/FETCH without a top-level ORDER BY is not deterministic; equivalence cannot be decided"}
    mismatch = signature_mismatch(o_sig, rewrite_sig)
    if mismatch:
        return {**base, "status": NOT_EQUIVALENT, "ordering": "NOT_CHECKED", "detail": mismatch}
    try:
        a = [tuple(exact_value(v) for v in row) for row in o_rows]
        b = [tuple(exact_value(v) for v in row) for row in r_rows]
    except UnsupportedValue as exc:
        return {**base, "status": INCONCLUSIVE, "ordering": "NOT_CHECKED", "detail": str(exc)}
    res = compare_results(a, b, original_columns=len(o_sig.names), rewrite_columns=len(rewrite_sig.names),
                          ordering_required=has_order, truncated=truncated)
    return {**base, "status": res.status, "ordering": res.ordering_status, "detail": res.detail}
