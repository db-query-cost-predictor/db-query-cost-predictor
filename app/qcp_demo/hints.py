"""Deterministic optimisation hints for any SELECT, from SQL text and (optionally) a plain-EXPLAIN plan.

These are *advice*, not rewrites and not verified speed-ups: each hint names a pattern that commonly costs time and
what to look at. No key and no database are needed.
"""
from __future__ import annotations

import re
from typing import Any

from . import paths  # noqa: F401
from query_cost_predictor.sqltext import SqlLexError, significant_tokens

BIG_TABLES = {"lineitem", "orders", "partsupp", "customer", "part"}
_FUNC_ON_COL = re.compile(r"\b(extract|date_trunc|substring|substr|lower|upper|cast|to_char|to_date|coalesce|abs|round)\s*\(\s*[a-z_]+\.?[a-z_]*", re.I)
_COL_ARITH = re.compile(r"\b(?:[a-z]\.)?[a-z]_[a-z0-9_]+\s*[+\-]\s*(?:\d+|interval)\b[^,;]{0,40}?(?:=|<|>|between|<=|>=)", re.I)


def _walk(node: dict[str, Any]):
    yield node
    for ch in node.get("Plans", []) or []:
        yield from _walk(ch)


def _where_text(sql: str) -> str:
    m = re.search(r"\bwhere\b(.*?)(\bgroup\s+by\b|\border\s+by\b|\bhaving\b|\blimit\b|$)", sql, re.I | re.S)
    return m.group(1) if m else ""


def hints_for(sql: str, plan_doc: Any = None) -> list[dict[str, str]]:
    out: list[dict[str, str]] = []

    def add(sev: str, code: str, title: str, detail: str) -> None:
        out.append({"severity": sev, "code": code, "title": title, "detail": detail})

    try:
        toks = significant_tokens(sql)
    except SqlLexError:
        return out
    words = [t.value for t in toks if t.kind == "word"]
    low = " ".join(words)
    where = _where_text(sql)

    if re.search(r"\bnot\s+in\s*\(\s*select\b", sql, re.I):
        add("high", "not_in_subquery", "NOT IN (subquery)",
            "NOT IN against a subquery often plans as a slow per-row hashed check. NOT EXISTS or an anti-join (LEFT JOIN ... IS NULL) can be faster, "
            "but NOT IN and NOT EXISTS differ when the subquery column contains NULLs, so verify the results match.")
    if _FUNC_ON_COL.search(where) or _COL_ARITH.search(where):
        add("high", "non_sargable", "Function or arithmetic on a column in WHERE",
            "Expressions such as col + N, EXTRACT(col), CAST(col) or LOWER(col) usually stop the planner from using an index on that column. "
            "Move the arithmetic to the constant side (e.g. col BETWEEN a - N AND b - N).")
    if re.search(r"\blike\s+'%", where, re.I):
        add("medium", "leading_wildcard", "LIKE with a leading wildcard", "LIKE '%x' cannot use a normal B-tree index and scans every row.")
    if re.search(r"\bselect\s+(distinct\s+)?\*", sql, re.I) or re.search(r",\s*\*\s+from\b", sql, re.I):
        add("medium", "select_star", "SELECT *", "Selecting every column moves more data than needed; list only the columns you use.")
    # scalar / correlated subquery in the select list: a '(' 'select' occurring before the first top-level FROM
    depth, first_from, sub_in_select = 0, None, False
    for i, t in enumerate(toks):
        if t.text == "(":
            depth += 1
        elif t.text == ")":
            depth -= 1
        elif t.kind == "word" and t.value == "from" and depth == 0 and first_from is None:
            first_from = i
        if first_from is None and t.text == "(" and i + 1 < len(toks) and toks[i + 1].value in ("select",):
            sub_in_select = True
    if sub_in_select:
        add("high", "select_list_subquery", "Subquery in the SELECT list",
            "A correlated subquery in the SELECT list can run once per output row. Rewriting it as a join to a pre-aggregated derived table is often faster "
            "(keep a LEFT JOIN and do not COALESCE NULL to 0 unless the original did: the team's study found that exact change altered answers).")
    if re.search(r"(?<!not)\s+in\s*\(\s*select\b", re.sub(r"\bnot\s+in\b", "NOTIN", sql, flags=re.I), re.I):
        add("low", "in_subquery", "IN (subquery)", "IN with a subquery can sometimes be expressed as a join or EXISTS; check the plan before changing it.")
    if re.search(r"\bor\b", where, re.I) and len(set(re.findall(r"\b[a-z]_[a-z0-9_]+", where.lower()))) >= 2:
        add("low", "or_columns", "OR across different columns", "OR conditions on different columns often defeat index use; UNION ALL of two selective queries can be faster (watch for duplicates).")
    if "order" in words and "limit" not in words and "group" not in words:
        add("low", "order_no_limit", "ORDER BY without LIMIT", "Sorting a large result is expensive; if you only need the top rows add LIMIT.")
    referenced = {w for w in words if w in BIG_TABLES}
    if referenced and not where and "join" not in words and "group" not in words:
        add("medium", "no_where", "No WHERE on a large table", f"Reads all of {', '.join(sorted(referenced))}; add a selective filter if you do not need every row.")

    if plan_doc is not None:
        try:
            root = (plan_doc[0] if isinstance(plan_doc, list) else plan_doc)["Plan"]
            for n in _walk(root):
                nt, rows, rel = n.get("Node Type", ""), float(n.get("Plan Rows") or 0), n.get("Relation Name")
                if nt == "Seq Scan" and rel in BIG_TABLES and (n.get("Filter")) and rows > 1e5:
                    add("high", "seq_scan_filter", f"Sequential scan with a filter on {rel}",
                        f"The planner expects to read ~{rows:,.0f} rows after filtering. An index on the filtered column(s) may help, if the filter is selective.")
                    break
            for n in _walk(root):
                if n.get("Node Type") == "Nested Loop" and float(n.get("Plan Rows") or 0) > 1e6:
                    add("high", "big_nested_loop", "Large nested-loop join", "A nested loop expected to produce >1M rows is a classic slow-plan sign; check join conditions and statistics.")
                    break
            for n in _walk(root):
                if n.get("Node Type") == "Sort" and float(n.get("Plan Rows") or 0) > 1e6:
                    add("medium", "big_sort", "Large sort", "Sorting >1M estimated rows; consider LIMIT, an index that provides the order, or removing the ORDER BY.")
                    break
        except (KeyError, TypeError, ValueError):
            pass
    order = {"high": 0, "medium": 1, "low": 2}
    return sorted(out, key=lambda h: order[h["severity"]])
