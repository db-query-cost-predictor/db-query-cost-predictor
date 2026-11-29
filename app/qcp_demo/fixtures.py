"""Schema-valid data variants for the equivalence check ("fixtures"), built without writing to the database.

Equal results on today's data are only evidence of equivalence: the team's RQ2 study found two LLM rewrites that agreed on the
snapshot but turned NULL into 0 when a parent row had no matching child. These variants re-run BOTH queries on views of the
data that exercise exactly those edge cases. Each variant is a set of CTEs that shadow the real tables (a CTE named like a
table hides that table for the rest of the query), so the database is never modified and a READ ONLY transaction suffices.

  missing_matches : some customers have no orders, some suppliers have no line items. Only *child* rows are removed and the
                    remaining rows keep foreign-key integrity, so the variant is schema-valid.
  nulls           : NULLs injected into columns the schema declares nullable (never into NOT NULL columns, so the variant
                    stays schema-valid). If no referenced column is nullable the variant is reported as not applicable.

Scope: the eight TPC-H tables only. Anything else (other tables, schema-qualified names, user CTEs named like a table) makes
the variant impossible, and the pipeline then reports INCONCLUSIVE rather than guessing.
"""
from __future__ import annotations

import re

from . import paths  # noqa: F401
from .features import TPCH_TABLES, referenced_relations

_QUALIFIED = re.compile(r"\bpublic\s*\.|\.\s*(?:" + "|".join(TPCH_TABLES) + r")\b", re.I)
_WITH = re.compile(r"^\s*with\s+(recursive\s+)?", re.I)


class FixtureUnavailable(RuntimeError):
    pass


def tables_used(*queries: str) -> set[str]:
    used: set[str] = set()
    for q in queries:
        rels, ctes = referenced_relations(q)
        for r in rels:
            if r in ctes:
                continue
            if r not in TPCH_TABLES:
                raise FixtureUnavailable(f"table '{r}' is outside the TPC-H schema")
            used.add(r)
        if ctes & set(TPCH_TABLES):
            raise FixtureUnavailable("a CTE has the same name as a TPC-H table")
        if _QUALIFIED.search(q):
            raise FixtureUnavailable("schema-qualified table names cannot be shadowed")
    return used


def _wrap(sql: str, shadows: list[str]) -> str:
    if not shadows:
        return sql
    m = _WITH.match(sql)
    body = ", ".join(shadows)
    if m and m.group(1):
        raise FixtureUnavailable("WITH RECURSIVE cannot be combined with table shadowing")
    if m:
        return f"WITH {m.group(1) or ''}{body}, " + sql[m.end():]
    return f"WITH {body} " + sql


def missing_matches_shadows(used: set[str]) -> list[str]:
    sh: list[str] = []
    if "orders" in used:
        sh.append("orders AS (SELECT * FROM orders WHERE o_custkey % 5 <> 0)")
    if "lineitem" in used:
        cond = "l.l_suppkey % 7 <> 0"
        if "orders" in used:
            cond += " AND l.l_orderkey IN (SELECT o_orderkey FROM orders)"
        sh.append(f"lineitem AS (SELECT l.* FROM lineitem l WHERE {cond})")
    return sh


def null_shadows(used: set[str], columns: dict[str, list[tuple[str, bool]]]) -> list[str]:
    """columns[table] = [(column, is_nullable)] in ordinal order."""
    sh: list[str] = []
    for t in sorted(used):
        cols = columns.get(t, [])
        if not any(nullable for _, nullable in cols):
            continue
        select = ", ".join(
            f"CASE WHEN abs(hashtext({c}::text)) % 11 = 0 THEN NULL ELSE {c} END AS {c}" if nullable else c
            for c, nullable in cols)
        sh.append(f"{t} AS (SELECT {select} FROM {t})")
    return sh


def build_variants(original: str, candidate: str, columns: dict[str, list[tuple[str, bool]]]) -> list[dict[str, str | None]]:
    """Return [{name, original, candidate, note}] (sql None when the variant does not change anything)."""
    used = tables_used(original, candidate)
    out: list[dict[str, str | None]] = []
    mm = missing_matches_shadows(used)
    out.append({"name": "missing_matches", "original": _wrap(original, mm) if mm else None, "candidate": _wrap(candidate, mm) if mm else None,
                "note": "customers without orders, suppliers without line items" if mm else "not applicable: no orders/lineitem in the query"})
    nl = null_shadows(used, columns)
    out.append({"name": "nulls", "original": _wrap(original, nl) if nl else None, "candidate": _wrap(candidate, nl) if nl else None,
                "note": "NULLs in nullable columns" if nl else "not applicable: every referenced column is declared NOT NULL"})
    return out
