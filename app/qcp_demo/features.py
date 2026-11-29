"""Feature construction for the demo predictor.

SQL-only features reuse the repository's own ``sql_structure_features`` (the 23
class-A ``sql_*`` columns) and add table-usage counts. Plan features are
computed from a plain ``EXPLAIN (FORMAT JSON)`` document with exactly the same
definitions as ``reference_pilot/scripts/collect.py`` so training and serving
agree (checked by tests/test_demo.py).
"""
from __future__ import annotations

import json
import math
from typing import Any

from . import paths  # noqa: F401  (sets sys.path)
from query_cost_predictor.sqltext import SqlLexError, significant_tokens, sql_structure_features

TPCH_TABLES = ("lineitem", "orders", "customer", "part", "partsupp", "supplier", "nation", "region")

SQL_FEATURES = tuple(sql_structure_features("select 1").keys())
TABLE_FEATURES = tuple(f"tbl_{t}_refs" for t in TPCH_TABLES) + ("tbl_distinct_known", "tbl_total_refs")
SQL_ONLY_COLUMNS = SQL_FEATURES + TABLE_FEATURES
PLAN_COLUMNS = (
    "est_total_cost_ln", "est_startup_cost_ln", "est_plan_rows_ln", "plan_node_count", "join_count",
    "scan_count", "index_scan_count", "sort_count", "aggregate_count", "max_plan_depth",
)
SQL_PLAN_COLUMNS = SQL_ONLY_COLUMNS + PLAN_COLUMNS

_CLAUSE_END = {"where", "group", "order", "having", "limit", "union", "intersect", "except", "window", "offset", "fetch", "on", "using"}
_NOT_TABLE = {"select", "lateral", "only", "values", "unnest", "generate_series", "extract"}


def referenced_relations(sql: str) -> tuple[list[str], set[str]]:
    """Return (relation names referenced after FROM/JOIN/comma-in-FROM, CTE names). Approximate lexical scan."""
    toks = significant_tokens(sql)
    ctes: set[str] = set()
    for i, t in enumerate(toks):
        if t.kind == "word" and t.value == "as":
            j = i + 1
            while j < len(toks) and toks[j].kind == "word" and toks[j].value in ("not", "materialized"):
                j += 1
            if j < len(toks) and toks[j].text == "(" and i > 0:
                prev = toks[i - 1]
                if prev.kind in ("word", "qident"):
                    ctes.add(prev.value.lower())
                elif prev.text == ")":  # name(col, col) AS (...): find the matching "(" and take the word before it
                    depth, k = 0, i - 1
                    while k >= 0:
                        depth += 1 if toks[k].text == ")" else -1 if toks[k].text == "(" else 0
                        if depth == 0:
                            break
                        k -= 1
                    if k > 0 and toks[k - 1].kind in ("word", "qident"):
                        ctes.add(toks[k - 1].value.lower())
    rels: list[str] = []
    depth_in_from: list[int] = []  # paren depths where a FROM list is active
    depth = 0
    prev_kw = ""
    for i, t in enumerate(toks):
        if t.kind == "punct" and t.text == "(":
            depth += 1
        elif t.kind == "punct" and t.text == ")":
            depth_in_from = [d for d in depth_in_from if d < depth]
            depth -= 1
        if t.kind == "word":
            if t.value == "from":
                depth_in_from.append(depth)
                prev_kw = "from"
            elif t.value == "join":
                prev_kw = "from"
            elif t.value in _CLAUSE_END and depth_in_from and depth_in_from[-1] == depth:
                depth_in_from.pop()
                prev_kw = ""
            elif prev_kw == "from" and t.value not in _NOT_TABLE:
                # a word right after FROM/JOIN/comma that is followed by '(' is a function, not a table
                nxt = toks[i + 1] if i + 1 < len(toks) else None
                if not (nxt is not None and nxt.text == "("):
                    rels.append(t.value.lower())
                prev_kw = ""
            else:
                if prev_kw == "from":
                    prev_kw = ""
        elif t.kind == "qident" and prev_kw == "from":
            rels.append(t.value.lower())
            prev_kw = ""
        elif t.kind == "punct" and t.text == "," and depth_in_from and depth_in_from[-1] == depth:
            prev_kw = "from"
        elif t.kind == "punct" and t.text == "(" and prev_kw == "from":
            prev_kw = ""
    return rels, ctes


def sql_only_features(sql: str) -> dict[str, float]:
    feats = dict(sql_structure_features(sql))
    rels, ctes = referenced_relations(sql)
    rels = [r for r in rels if r not in ctes]
    for t in TPCH_TABLES:
        feats[f"tbl_{t}_refs"] = float(sum(1 for r in rels if r == t))
    feats["tbl_distinct_known"] = float(len({r for r in rels if r in TPCH_TABLES}))
    feats["tbl_total_refs"] = float(len(rels))
    return feats


def unknown_relations(sql: str) -> list[str]:
    rels, ctes = referenced_relations(sql)
    return sorted({r for r in rels if r not in TPCH_TABLES and r not in ctes})


# ------------------------------------------------------------------ plan features
def _walk(node: dict[str, Any]) -> list[dict[str, Any]]:
    return [node] + [n for child in node.get("Plans", []) for n in _walk(child)]


def _depth(node: dict[str, Any]) -> int:
    kids = node.get("Plans", [])
    return 1 + (max(_depth(k) for k in kids) if kids else 0)


MAX_PLAN_NODES, MAX_PLAN_DEPTH = 5000, 100


def _check_plan_shape(root: Any) -> None:
    """Bound the work and refuse malformed trees before any recursive feature code sees them."""
    stack, nodes = [(root, 1)], 0
    while stack:
        node, depth = stack.pop()
        if not isinstance(node, dict):
            raise ValueError("a plan node is not an object")
        nodes += 1
        if nodes > MAX_PLAN_NODES or depth > MAX_PLAN_DEPTH:
            raise ValueError(f"plan is too large or too deep (limit {MAX_PLAN_NODES} nodes, depth {MAX_PLAN_DEPTH})")
        kids = node.get("Plans", [])
        if kids is not None and not isinstance(kids, list):
            raise ValueError("a plan node's Plans is not a list")
        for k in kids or []:
            stack.append((k, depth + 1))


def parse_plan_json(text_or_obj: Any) -> dict[str, Any]:
    try:
        obj = json.loads(text_or_obj) if isinstance(text_or_obj, (str, bytes)) else text_or_obj
        doc = obj[0] if isinstance(obj, list) else obj
    except IndexError:
        raise ValueError("the EXPLAIN result is an empty list") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("Plan"), dict):
        raise ValueError("expected EXPLAIN (FORMAT JSON) output containing a top-level 'Plan' object")
    _check_plan_shape(doc["Plan"])
    return doc


def plan_structure(doc: dict[str, Any]) -> dict[str, float]:
    root = doc["Plan"]
    nodes = _walk(root)
    types = [str(n.get("Node Type", "")) for n in nodes]
    return {
        "optimizer_total_cost": float(root["Total Cost"]),
        "optimizer_startup_cost": float(root.get("Startup Cost", 0.0)),
        "plan_rows": float(root.get("Plan Rows", 0.0)),
        "plan_node_count": float(len(nodes)),
        "join_count": float(sum("Join" in t or t == "Nested Loop" for t in types)),
        "scan_count": float(sum("Scan" in t for t in types)),
        "index_scan_count": float(sum("Index" in t and "Scan" in t for t in types)),
        "sort_count": float(types.count("Sort")),
        "aggregate_count": float(sum("Aggregate" in t for t in types)),
        "max_plan_depth": float(_depth(root)),
    }


def plan_features(doc: dict[str, Any]) -> dict[str, float]:
    s = plan_structure(doc)
    if not (s["optimizer_total_cost"] > 0 and math.isfinite(s["optimizer_total_cost"])):
        raise ValueError("plan Total Cost must be a finite number > 0")
    return {
        "est_total_cost_ln": math.log(s["optimizer_total_cost"]),
        "est_startup_cost_ln": math.log1p(max(s["optimizer_startup_cost"], 0.0)),
        "est_plan_rows_ln": math.log1p(max(s["plan_rows"], 0.0)),
        **{k: s[k] for k in PLAN_COLUMNS[3:]},
    }


def to_vector(feats: dict[str, float], columns: tuple[str, ...]) -> list[float]:
    return [float(feats[c]) for c in columns]


__all__ = [
    "SqlLexError", "SQL_ONLY_COLUMNS", "SQL_PLAN_COLUMNS", "TPCH_TABLES", "sql_only_features",
    "unknown_relations", "parse_plan_json", "plan_features", "plan_structure", "to_vector",
]
