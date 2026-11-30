"""Database boundary: role policy, snapshot isolation, run exclusivity, work_mem bounds. Needs QCP_TEST_DATABASE_URL (the restricted reader);
the snapshot test also needs QCP_TEST_ADMIN_DATABASE_URL (a role that may write, used only to simulate a concurrent writer)."""
import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
DB, ADMIN = os.environ.get("QCP_TEST_DATABASE_URL"), os.environ.get("QCP_TEST_ADMIN_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="set QCP_TEST_DATABASE_URL")

from qcp_demo.live import ISOLATION, Live, LiveBusy, LiveError  # noqa: E402


@pytest.fixture(scope="module")
def live():
    return Live(DB)


@pytest.mark.skipif(not ADMIN, reason="set QCP_TEST_ADMIN_DATABASE_URL")
def test_administrator_and_writer_roles_are_refused():
    with pytest.raises(LiveError, match="superuser|administrative"):
        Live(ADMIN)


def test_reader_is_accepted_and_identity_recorded(live):
    assert live.identity["role"] == "qcp_bench_reader" and live.identity["database"] == "tpch" and live.identity["isolation"] == ISOLATION


def test_other_role_names_need_an_explicit_override(monkeypatch):
    monkeypatch.setenv("QCP_DB_ROLE", "somebody_else")
    with pytest.raises(LiveError, match="expected the restricted reader"):
        Live(DB)


def test_sessions_are_read_only_repeatable_read_with_a_recorded_snapshot(live):
    with live.session(4096) as s:
        assert s.snapshot
        cur = s.conn
        assert cur.execute("show transaction_isolation").fetchone()[0] == "repeatable read"
        assert cur.execute("show transaction_read_only").fetchone()[0] == "on"
        assert cur.execute("show jit").fetchone()[0] == "off" and cur.execute("show work_mem").fetchone()[0] == "4MB"
        assert cur.execute("show search_path").fetchone()[0].startswith("public")
        with pytest.raises(Exception):
            cur.execute("delete from nation")


@pytest.mark.skipif(not ADMIN, reason="set QCP_TEST_ADMIN_DATABASE_URL")
def test_a_concurrent_writer_cannot_split_the_comparison(live):
    import psycopg
    with live.session(4096) as s:
        before = s.conn.execute("select count(*) from nation").fetchone()[0]
        with psycopg.connect(ADMIN, autocommit=True) as w:  # a committed write from another session, mid-comparison
            w.execute("insert into nation values (9999, 'TMP', 0, 'x')")
        try:
            assert s.conn.execute("select count(*) from nation").fetchone()[0] == before   # same snapshot: the write is invisible
        finally:
            with psycopg.connect(ADMIN, autocommit=True) as w:
                w.execute("delete from nation where n_nationkey = 9999")


@pytest.mark.parametrize("bad", [0, 63, 1_048_577, -4, 4.5, "4096"])
def test_work_mem_is_bounded_for_execution(live, bad):
    with pytest.raises(LiveError, match="work_mem"):
        live.session(bad).__enter__()


def test_a_timed_run_excludes_every_other_database_operation(live):
    with live.timed_run():
        with pytest.raises(LiveBusy):
            live.explain_plain("select 1 from nation")
        with pytest.raises(LiveBusy):
            live.verify_pair("select 1 from nation", "select 1 from nation")
        with pytest.raises(LiveBusy):
            live.session(4096).__enter__()
        with pytest.raises(LiveBusy):
            with live.timed_run():
                pass
        with live.session(4096, holder=True) as s:       # the holder itself may work
            assert s.conn.execute("select 1").fetchone() == (1,)
    assert live.explain_plain("select 1 from nation")    # released afterwards


def test_connection_is_closed_when_setup_fails(live, monkeypatch):
    closed = []
    real = live._conn

    def tracking():
        c = real()
        orig = c.close
        c.close = lambda: (closed.append(1), orig())[1]
        return c
    monkeypatch.setattr(live, "_conn", tracking)
    monkeypatch.setattr(live, "_prepare", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
    with pytest.raises(RuntimeError):
        live.session(4096).__enter__()
    assert closed == [1]


def test_quick_verify_uses_exact_comparison_and_reports_no_speedup_for_a_changed_answer(live):
    ok = live.verify_pair("select count(*) as n from nation", "select count(*) as n from nation where n_nationkey >= 0", 4096, repeats=1)
    assert ok["same_result"] is True and ok["speedup"] is not None and ok["isolation"] == ISOLATION and ok["snapshot"]
    bad = live.verify_pair("select n_nationkey from nation order by n_nationkey", "select n_nationkey from nation order by n_nationkey desc", 4096, repeats=1)
    assert bad["same_result"] is False and "speedup" not in bad and "original_ms" not in bad
    undec = live.verify_pair("select n_nationkey from nation limit 3", "select n_nationkey from nation limit 3", 4096, repeats=1)
    assert undec["same_result"] is None and "INCONCLUSIVE" in undec["verdict"] and "speedup" not in undec


def test_concurrent_gated_attempts_do_not_overlap(live):
    started, release, results = threading.Event(), threading.Event(), []

    def holder():
        with live.timed_run():
            started.set()
            release.wait(5)
    t = threading.Thread(target=holder)
    t.start()
    started.wait(5)
    try:
        with pytest.raises(LiveBusy):
            with live.timed_run():
                results.append("overlap")
    finally:
        release.set()
        t.join()
    assert results == []
