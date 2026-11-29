"""Schema-valid data variants for the equivalence check ("fixtures"), built without writing to the database.

Equal results on today's data are only evidence of equivalence: the team's RQ2 study found two LLM rewrites that agreed on the
snapshot but turned NULL into 0 when a parent row had no matching child. These variants re-run BOTH queries on views of the
data that exercise exactly those edge cases. Each variant is a set of CTEs that shadow the real tables (a CTE named like a
table hides that table for the rest of the query), so the database is never modified and a READ ONLY transaction suffices.

  missing_matches : some customers have no orders, some suppliers have no line items. Only *child* rows are removed and the
                    remaining rows keep foreign-key integrity, so the variant is schema-valid.
  nulls           : NULLs injected into columns the schema declares nullable (never into NOT NULL columns, so the variant
                    stays schema-valid). If no referenced column is nullable the variant is NOT_APPLICABLE.

Supported grammar (anything else raises FixtureUnavailable and the pipeline reports INCONCLUSIVE; nothing is guessed):
  one SELECT/WITH statement over the eight TPC-H tables referenced by their bare names. Not supported: other tables, schema-qualified
  names, a user CTE named like a TPC-H table, WITH RECURSIVE. CTE column lists and leading comments are handled.
Each variant reports whether it was APPLICABLE or NOT_APPLICABLE; "no variant applicable" is reported, never counted as a pass.
"""
from __future__ import annotations

from . import paths  # noqa: F401
from .features import TPCH_TABLES, referenced_relations
from query_cost_predictor.sqltext import SqlLexError, tokenize


class FixtureUnavailable(RuntimeError):
    pass


def _significant(sql: str):
    try:
        return [t for t in tokenize(sql) if t.kind not in ("ws", "comment")]
    except SqlLexError as exc:
        raise FixtureUnavailable(f"cannot tokenize the SQL: {exc}") from exc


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
        toks = _significant(q)
        for i, t in enumerate(toks):  # schema-qualified names, found on tokens so literals and comments cannot confuse it
            if t.kind == "word" and t.value == "public" and i + 1 < len(toks) and toks[i + 1].text == ".":
                raise FixtureUnavailable("schema-qualified table names cannot be shadowed")
            if t.kind == "word" and t.value in TPCH_TABLES and i > 0 and toks[i - 1].text == "." and i >= 2 and toks[i - 2].kind in ("word", "qident"):
                # "schema.table" is qualified; "alias.column" never has a table name after the dot unless a column is named like a table
                raise FixtureUnavailable("schema-qualified table names cannot be shadowed")
    return used


def _wrap(sql: str, shadows: list[str]) -> str:
    """Insert the shadowing CTEs at the right place, skipping leading whitespace and comments."""
    if not shadows:
        return sql
    toks = tokenize(sql)
    offset, first = 0, None
    for t in toks:
        if t.kind not in ("ws", "comment"):
            first = t
            break
        offset += len(t.text)
    body = ", ".join(shadows)
    if first is not None and first.kind == "word" and first.value == "with":
        after = offset + len(first.text)
        rest = [t for t in toks if t.kind not in ("ws", "comment")]
        if len(rest) > 1 and rest[1].kind == "word" and rest[1].value == "recursive":
            raise FixtureUnavailable("WITH RECURSIVE cannot be combined with table shadowing")
        return sql[:after] + f" {body}," + sql[after:]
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
            f"CASE WHEN abs(hashtext({c}::text)::bigint) % 11 = 0 THEN NULL ELSE {c} END AS {c}" if nullable else c
            for c, nullable in cols)
        sh.append(f"{t} AS (SELECT {select} FROM {t})")
    return sh


def build_variants(original: str, candidate: str, columns: dict[str, list[tuple[str, bool]]]) -> list[dict[str, str | None]]:
    """[{name, status APPLICABLE|NOT_APPLICABLE, original, candidate, note}] (sql None when the variant changes nothing)."""
    used = tables_used(original, candidate)
    out: list[dict[str, str | None]] = []
    mm = missing_matches_shadows(used)
    out.append({"name": "missing_matches", "status": "APPLICABLE" if mm else "NOT_APPLICABLE",
                "original": _wrap(original, mm) if mm else None, "candidate": _wrap(candidate, mm) if mm else None,
                "note": "customers without orders, suppliers without line items" if mm else "no orders/lineitem in the query"})
    nl = null_shadows(used, columns)
    out.append({"name": "nulls", "status": "APPLICABLE" if nl else "NOT_APPLICABLE",
                "original": _wrap(original, nl) if nl else None, "candidate": _wrap(candidate, nl) if nl else None,
                "note": "NULLs in nullable columns" if nl else "every referenced column is declared NOT NULL"})
    return out
