"""Optional live PostgreSQL access (psycopg), enabled with --database-url / QCP_DATABASE_URL.

Everything is read-only and guarded in three layers (same idea as the repo's safety.py):
  1. validate_read_only_sql (single SELECT/WITH statement),
  2. a READ ONLY transaction that is always rolled back,
  3. statement_timeout (default 15 s, as in the team's study) and jit off.
`explain_plain` never executes the query (plain EXPLAIN, never ANALYZE). `verify_pair` does execute both queries.
"""
from __future__ import annotations

import re
import statistics
import time
from collections import Counter
from decimal import Decimal
from typing import Any

from . import paths  # noqa: F401
from query_cost_predictor.safety import SqlSafetyError, validate_read_only_sql

MAX_ROWS = 200_000
TIMEOUT_MS = 15_000


class LiveError(RuntimeError):
    pass


class Session:
    """One READ ONLY transaction on one connection for a whole pipeline run; always rolled back."""

    def __init__(self, live: "Live", work_mem_kb: int | None) -> None:
        self.live, self.work_mem_kb = live, work_mem_kb

    def __enter__(self) -> "Session":
        self.conn = self.live._conn()
        self.live._prepare(self.conn, self.work_mem_kb)
        return self

    def __exit__(self, *exc) -> None:
        try:
            self.conn.rollback()
        finally:
            self.conn.close()

    def _guarded(self, fn):
        import psycopg
        self.conn.execute("SAVEPOINT qcp_step")
        try:
            return fn()
        except psycopg.Error as exc:
            self.conn.execute("ROLLBACK TO SAVEPOINT qcp_step")
            raise LiveError(f"PostgreSQL error: {exc.diag.message_primary or exc}") from None

    def plan(self, sql: str) -> Any:
        """Plain EXPLAIN (FORMAT JSON): plans only, never executes."""
        return self._guarded(lambda: self.conn.execute("EXPLAIN (FORMAT JSON) " + validate_read_only_sql(sql).sql).fetchone()[0])

    def rows(self, sql: str):
        def go():
            cur = self.conn.execute(sql)
            return [d.name for d in cur.description], cur.fetchmany(MAX_ROWS + 1)
        return self._guarded(go)

    def exec_ms(self, sql: str) -> Decimal:
        """Server-side execution time from EXPLAIN (ANALYZE, TIMING OFF), as the team's study measured. Executes the query (read-only)."""
        def go():
            lines = [r[0] for r in self.conn.execute("EXPLAIN (ANALYZE, TIMING OFF, SUMMARY ON) " + sql).fetchall()]
            for line in lines:
                m = re.search(r"Execution Time:\s*([0-9.]+)\s*ms", line)
                if m:
                    return Decimal(m.group(1))
            raise LiveError("no Execution Time in EXPLAIN ANALYZE output")
        return self._guarded(go)

    def columns(self, tables: set[str]) -> dict[str, list[tuple[str, bool]]]:
        def go():
            cur = self.conn.execute("select table_name, column_name, is_nullable from information_schema.columns "
                                    "where table_schema = 'public' and table_name = any(%s) order by table_name, ordinal_position", (sorted(tables),))
            out: dict[str, list[tuple[str, bool]]] = {}
            for t, c, n in cur.fetchall():
                out.setdefault(t, []).append((c, n == "YES"))
            return out
        return self._guarded(go)

    @staticmethod
    def multiset(rows) -> Counter:
        return Counter(tuple(Live._norm(v) for v in r) for r in rows)


class Live:
    def __init__(self, dsn: str) -> None:
        try:
            import psycopg  # noqa: F401
        except ImportError as exc:  # optional dependency
            raise LiveError("psycopg is not installed: pip install 'psycopg[binary]'") from exc
        self.dsn = dsn
        with self._conn() as conn:  # fail fast at start-up
            conn.execute("select 1")
            self.server_version = conn.execute("show server_version").fetchone()[0]
            self.tables = {r[0] for r in conn.execute("select table_name from information_schema.tables where table_schema = 'public'")}
            conn.rollback()

    def session(self, work_mem_kb: int | None = None) -> Session:
        return Session(self, work_mem_kb)

    def _conn(self):
        import psycopg
        return psycopg.connect(self.dsn, connect_timeout=8)

    def _prepare(self, conn, work_mem_kb: int | None) -> None:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute(f"SET LOCAL statement_timeout = {TIMEOUT_MS}")
        conn.execute("SET LOCAL jit = off")
        if work_mem_kb:
            conn.execute(f"SET LOCAL work_mem = '{int(work_mem_kb)}kB'")

    def explain_plain(self, sql: str, work_mem_kb: int | None = None) -> Any:
        try:
            safe = validate_read_only_sql(sql)
        except SqlSafetyError as exc:
            raise LiveError(f"Rejected ({exc.reason_code}): {exc.detail}") from None
        import psycopg
        with self._conn() as conn:
            try:
                self._prepare(conn, work_mem_kb)
                row = conn.execute("EXPLAIN (FORMAT JSON) " + safe.sql).fetchone()
            except psycopg.Error as exc:
                raise LiveError(f"PostgreSQL error: {exc.diag.message_primary or exc}") from None
            finally:
                conn.rollback()
        return row[0]

    @staticmethod
    def _norm(v: Any) -> Any:
        if isinstance(v, Decimal):
            return ("d", v.normalize().to_eng_string())
        if isinstance(v, float):
            return ("f", round(v, 9))
        return v

    def _run(self, conn, sql: str):
        t = time.perf_counter()
        cur = conn.execute(sql)
        rows = cur.fetchmany(MAX_ROWS + 1)
        ms = (time.perf_counter() - t) * 1000
        return [d.name for d in cur.description], rows, ms

    def verify_pair(self, original: str, rewrite: str, work_mem_kb: int | None = None, repeats: int = 3) -> dict[str, Any]:
        try:
            a, b = validate_read_only_sql(original).sql, validate_read_only_sql(rewrite).sql
        except SqlSafetyError as exc:
            raise LiveError(f"Rejected ({exc.reason_code}): {exc.detail}") from None
        import psycopg
        res: dict[str, Any] = {"ok": True, "repeats": repeats, "work_mem_kb": work_mem_kb}
        with self._conn() as conn:
            try:
                self._prepare(conn, work_mem_kb)
                cols_a, rows_a, _ = self._run(conn, a)   # first run doubles as warm-up
                cols_b, rows_b, _ = self._run(conn, b)
                res["columns_equal"] = [c.lower() for c in cols_a] == [c.lower() for c in cols_b]
                res["row_counts"] = [len(rows_a), len(rows_b)]
                if len(rows_a) > MAX_ROWS or len(rows_b) > MAX_ROWS:
                    res["same_result"] = None
                    res["verdict"] = "INCONCLUSIVE: result larger than the comparison cap; compare on a smaller slice"
                else:
                    ca = Counter(tuple(self._norm(v) for v in r) for r in rows_a)
                    cb = Counter(tuple(self._norm(v) for v in r) for r in rows_b)
                    res["same_result"] = bool(res["columns_equal"] and ca == cb)
                    res["order_equal"] = [tuple(self._norm(v) for v in r) for r in rows_a] == [tuple(self._norm(v) for v in r) for r in rows_b]
                    if res["same_result"]:
                        res["verdict"] = "SAME ROWS on this data" + ("" if res["order_equal"] else " (row order differs)")
                    else:
                        res["verdict"] = "DIFFERENT RESULT: do not use this rewrite"
                ta, tb = [], []
                for i in range(repeats):  # alternate order to reduce position bias
                    first, second = (a, b) if i % 2 == 0 else (b, a)
                    _, _, t1 = self._run(conn, first)
                    _, _, t2 = self._run(conn, second)
                    (ta if first is a else tb).append(t1)
                    (tb if first is a else ta).append(t2)
                res["original_ms"], res["rewrite_ms"] = statistics.median(ta), statistics.median(tb)
                res["speedup"] = res["original_ms"] / res["rewrite_ms"] if res["rewrite_ms"] > 0 else None
                res["note"] = (f"Median of {repeats} alternating runs after one warm-up, wall time incl. fetching rows, on this database only. "
                               "Not the team's 11-pair A/A-gated protocol and not a statistical test; tiny differences are noise.")
            except psycopg.Error as exc:
                raise LiveError(f"PostgreSQL error: {exc.diag.message_primary or exc}") from None
            finally:
                conn.rollback()
        return res
