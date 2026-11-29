"""Optional live PostgreSQL access (psycopg), enabled with --database-url / QCP_DATABASE_URL.

Guards (the same ideas as the team's RQ2 connection policy, rq2_pipeline.database, and safety.py):
  1. role policy at start-up: the connection must be the restricted reader (default ``qcp_bench_reader``, override with QCP_DB_ROLE),
     not a superuser / role-creator / replication / bypass-RLS role, with read-only defaults and no write privilege on any public table;
  2. validate_read_only_sql: one SELECT/WITH statement only;
  3. every session is ONE read-only REPEATABLE READ transaction that is always rolled back, so original and candidate are compared
     on the same snapshot; statement_timeout 15 s, lock_timeout 5 s, jit off, search_path public, bounded work_mem;
  4. a timed run (the gated pipeline or the quick verify) holds an exclusive lock: other database operations of this app are refused
     with LiveBusy until it finishes, so they cannot disturb the measurement. This protects against this app only; other database
     clients are outside its control and the measurement assumes the benchmark database is otherwise idle.
`plan` is plain EXPLAIN (never executes). `exec_ms` uses EXPLAIN (ANALYZE, TIMING OFF) and is used only inside verification.
"""
from __future__ import annotations

import os
import re
import statistics
import threading
from contextlib import contextmanager
from decimal import Decimal
from typing import Any

from . import paths  # noqa: F401
from . import compare as cmp
from query_cost_predictor.safety import SqlSafetyError, validate_read_only_sql
from rq2_pipeline.comparison import EQUIVALENT, INCONCLUSIVE, NOT_EQUIVALENT
from rq2_pipeline.verification import OutputSignature

MAX_ROWS = 200_000
TIMEOUT_MS = 15_000
LOCK_TIMEOUT_MS = 5_000
WORK_MEM_RANGE_KB = (64, 1_048_576)
EXPECTED_TABLES = {"lineitem", "orders", "customer", "part", "partsupp", "supplier", "nation", "region"}
ISOLATION = "REPEATABLE READ, READ ONLY"


class LiveError(RuntimeError):
    pass


class LiveBusy(LiveError):
    pass


def _work_mem(value: int | None) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not WORK_MEM_RANGE_KB[0] <= value <= WORK_MEM_RANGE_KB[1]:
        raise LiveError(f"work_mem must be an integer between {WORK_MEM_RANGE_KB[0]} and {WORK_MEM_RANGE_KB[1]} kB")
    return value


class Session:
    """One READ ONLY REPEATABLE READ transaction on one connection; always rolled back."""

    def __init__(self, live: "Live", work_mem_kb: int | None, holder: bool = False) -> None:
        self.live, self.work_mem_kb, self.holder = live, _work_mem(work_mem_kb), holder
        self.conn = None
        self.snapshot: str | None = None

    def __enter__(self) -> "Session":
        if not self.holder and self.live.run_lock.locked():
            raise LiveBusy("A timed verification is running; database operations are paused until it finishes.")
        import psycopg
        try:
            self.conn = self.live._conn()
            self.live._prepare(self.conn, self.work_mem_kb)
            self.snapshot = self.conn.execute("SELECT pg_current_snapshot()::text").fetchone()[0]
        except psycopg.Error as exc:
            self._close()
            raise LiveError(f"PostgreSQL error: {exc.diag.message_primary or exc}") from None
        except BaseException:
            self._close()
            raise
        return self

    def _close(self) -> None:
        if self.conn is not None:
            try:
                self.conn.rollback()
            except Exception:
                pass
            finally:
                try:
                    self.conn.close()
                except Exception:
                    pass
                self.conn = None

    def __exit__(self, *exc) -> None:
        self._close()

    def _guarded(self, fn):
        import psycopg
        try:
            self.conn.execute("SAVEPOINT qcp_step")
            try:
                out = fn()
            except psycopg.Error:
                self.conn.execute("ROLLBACK TO SAVEPOINT qcp_step")
                raise
            self.conn.execute("RELEASE SAVEPOINT qcp_step")
            return out
        except psycopg.Error as exc:
            raise LiveError(f"PostgreSQL error: {exc.diag.message_primary or exc}") from None

    def plan(self, sql: str) -> Any:
        """Plain EXPLAIN (FORMAT JSON): plans only, never executes."""
        stmt = validate_read_only_sql(sql).sql
        return self._guarded(lambda: self.conn.execute("EXPLAIN (FORMAT JSON) " + stmt).fetchone()[0])

    def rows(self, sql: str):
        """(OutputSignature, rows, truncated). Column names are exactly as the server returns them; type OIDs are kept."""
        def go():
            cur = self.conn.execute(sql)
            sig = OutputSignature(tuple(d.name for d in cur.description), tuple(int(d.type_code) for d in cur.description))
            got = cur.fetchmany(MAX_ROWS + 1)
            return sig, got[:MAX_ROWS], len(got) > MAX_ROWS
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


class Live:
    def __init__(self, dsn: str) -> None:
        try:
            import psycopg  # noqa: F401
        except ImportError as exc:
            raise LiveError("psycopg is not installed: pip install -r requirements.txt") from exc
        self.dsn = dsn
        self.run_lock = threading.Lock()
        with self._conn() as conn:  # fail fast, and enforce the role policy, at start-up
            self.identity = self._check_policy(conn)
            conn.rollback()
        self.server_version = self.identity["server_version"]

    # ------------------------------------------------------------------ policy
    def _check_policy(self, conn) -> dict[str, Any]:
        expected = os.environ.get("QCP_DB_ROLE", "qcp_bench_reader")
        row = conn.execute("select current_user, r.rolsuper, r.rolcreaterole, r.rolcreatedb, r.rolreplication, r.rolbypassrls, "
                           "current_setting('default_transaction_read_only'), current_database(), current_setting('server_version') "
                           "from pg_roles r where r.rolname = current_user").fetchone()
        user, sup, crole, cdb, repl, bypass, ro_default, dbname, version = row
        if sup or crole or cdb or repl or bypass:
            raise LiveError(f"Refusing role '{user}': it is a superuser or holds administrative privileges. Connect as the restricted reader '{expected}'.")
        if user != expected and os.environ.get("QCP_ALLOW_OTHER_ROLE") != "1":
            raise LiveError(f"Connected as '{user}', expected the restricted reader '{expected}' (set QCP_DB_ROLE, or QCP_ALLOW_OTHER_ROLE=1 for a non-administrative role).")
        if ro_default != "on":
            raise LiveError(f"Role '{user}' must have default_transaction_read_only = on.")
        writable = conn.execute("select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace where n.nspname = 'public' "
                                "and c.relkind in ('r', 'p') and (has_table_privilege(current_user, c.oid, 'INSERT') or has_table_privilege(current_user, c.oid, 'UPDATE') "
                                "or has_table_privilege(current_user, c.oid, 'DELETE') or has_table_privilege(current_user, c.oid, 'TRUNCATE'))").fetchone()[0]
        if writable:
            raise LiveError(f"Role '{user}' can write to {writable} public table(s); the demo requires SELECT-only access.")
        tables = {r[0] for r in conn.execute("select table_name from information_schema.tables where table_schema = 'public'")}
        missing = EXPECTED_TABLES - tables
        if missing:
            raise LiveError("Not a TPC-H database: missing table(s) " + ", ".join(sorted(missing)))
        return {"role": user, "database": dbname, "server_version": version, "schema": "public", "isolation": ISOLATION}

    def session(self, work_mem_kb: int | None = None, *, holder: bool = False) -> Session:
        return Session(self, work_mem_kb, holder)

    @contextmanager
    def timed_run(self):
        """Exclusive right to run timed queries; every other database operation of this app is refused meanwhile."""
        if not self.run_lock.acquire(blocking=False):
            raise LiveBusy("Another timed verification is already running.")
        try:
            yield
        finally:
            self.run_lock.release()

    def _conn(self):
        import psycopg
        return psycopg.connect(self.dsn, connect_timeout=8, application_name="qcp_demo")

    def _prepare(self, conn, work_mem_kb: int | None) -> None:
        conn.execute(f"SET TRANSACTION ISOLATION LEVEL {ISOLATION}")  # must be the first statement of the transaction
        conn.execute(f"SET LOCAL statement_timeout = {TIMEOUT_MS}")
        conn.execute(f"SET LOCAL lock_timeout = {LOCK_TIMEOUT_MS}")
        conn.execute("SET LOCAL jit = off")
        conn.execute("SET LOCAL search_path = public, pg_catalog")
        if work_mem_kb:
            conn.execute(f"SET LOCAL work_mem = '{int(work_mem_kb)}kB'")

    # ------------------------------------------------------------------ operations
    def explain_plain(self, sql: str, work_mem_kb: int | None = None) -> Any:
        try:
            validate_read_only_sql(sql)
        except SqlSafetyError as exc:
            raise LiveError(f"Rejected ({exc.reason_code}): {exc.detail}") from None
        with self.session(work_mem_kb) as s:
            return s.plan(sql)

    def verify_pair(self, original: str, rewrite: str, work_mem_kb: int | None = None, repeats: int = 3) -> dict[str, Any]:
        """Quick check: same snapshot, exact comparison, then the median of alternating server-side timings (only if the results agree)."""
        try:
            a, b = validate_read_only_sql(original).sql, validate_read_only_sql(rewrite).sql
        except SqlSafetyError as exc:
            raise LiveError(f"Rejected ({exc.reason_code}): {exc.detail}") from None
        res: dict[str, Any] = {"ok": True, "repeats": repeats, "work_mem_kb": work_mem_kb, "isolation": ISOLATION}
        with self.timed_run(), self.session(work_mem_kb, holder=True) as s:
            res["snapshot"] = s.snapshot
            sig_a, rows_a, tr_a = s.rows(a)
            sig_b, rows_b, tr_b = s.rows(b)
            c = cmp.compare(a, sig_a, rows_a, sig_b, rows_b, truncated=tr_a or tr_b)
            res["row_counts"] = c["rows"]
            res["ordering"] = c["ordering"]
            res["columns_equal"] = sig_a == sig_b
            res["same_result"] = True if c["status"] == EQUIVALENT else False if c["status"] == NOT_EQUIVALENT else None
            res["verdict"] = {EQUIVALENT: "SAME ROWS on this snapshot (exact comparison)", NOT_EQUIVALENT: "DIFFERENT RESULT: do not use this rewrite",
                              INCONCLUSIVE: "INCONCLUSIVE: " + c["detail"]}[c["status"]]
            if c["status"] != EQUIVALENT:
                res["detail"] = c["detail"]
                res["note"] = "No timing is reported for a rewrite whose result is different or could not be compared."
                return res
            for sql in (a, b):  # warm-up
                s.exec_ms(sql)
            ta, tb = [], []
            for i in range(repeats):
                first, second = (a, b) if i % 2 == 0 else (b, a)
                t1, t2 = s.exec_ms(first), s.exec_ms(second)
                (ta if first is a else tb).append(float(t1))
                (tb if first is a else ta).append(float(t2))
            res["original_ms"], res["rewrite_ms"] = statistics.median(ta), statistics.median(tb)
            res["speedup"] = res["original_ms"] / res["rewrite_ms"] if res["rewrite_ms"] > 0 else None
            res["note"] = (f"Median of {repeats} alternating server-side execution times after one warm-up, on this database only. "
                           "Not the team's 11-pair A/A-gated protocol and not a statistical test; tiny differences are noise.")
        return res
