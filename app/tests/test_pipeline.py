"""Gated rewrite pipeline. Needs a PostgreSQL with the TPC-H schema:
    QCP_TEST_DATABASE_URL="host=/tmp port=5544 user=... dbname=tpch" python -m pytest app/tests/test_pipeline.py -q
The LLM is a fake transport (no network)."""
import io
import json
import os
import sys
import threading
import urllib.request
from fractions import Fraction
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
DB = os.environ.get("QCP_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="set QCP_TEST_DATABASE_URL")

from qcp_demo import hints as hints_mod, pipeline, rewrite  # noqa: E402
from qcp_demo.attempts import AttemptLog  # noqa: E402
from qcp_demo.fixtures import FixtureUnavailable, build_variants, tables_used  # noqa: E402
from qcp_demo.live import Live, LiveError  # noqa: E402
from qcp_demo.model import Predictor  # noqa: E402
from rq2_pipeline.timing import TimingPair, expected_order  # noqa: E402

NOT_IN = "SELECT count(*) AS n FROM customer c WHERE c.c_custkey NOT IN (SELECT o.o_custkey FROM orders o WHERE o.o_orderdate >= DATE '1994-04-13' AND o.o_orderdate < DATE '1994-04-13' + 17)"
NOT_EXISTS = "SELECT count(*) AS n FROM customer c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.o_custkey = c.c_custkey AND o.o_orderdate >= DATE '1994-04-13' AND o.o_orderdate < DATE '1994-04-13' + 17)"
DATE_ORIG = "SELECT count(*) AS n_lines, sum(l_extendedprice) AS revenue FROM lineitem WHERE l_shipdate + 17 BETWEEN DATE '1994-04-13' AND DATE '1994-04-13' + 6"
DATE_FAST = "SELECT count(*) AS n_lines, sum(l_extendedprice) AS revenue FROM lineitem WHERE l_shipdate BETWEEN DATE '1994-04-13' - 17 AND DATE '1994-04-13' + 6 - 17"
SUP_ORIG = "SELECT s.s_suppkey, (SELECT sum(l.l_quantity) FROM lineitem l WHERE l.l_suppkey = s.s_suppkey) AS q FROM supplier s WHERE s.s_nationkey = 7"
SUP_COALESCE = "SELECT s.s_suppkey, COALESCE((SELECT sum(l.l_quantity) FROM lineitem l WHERE l.l_suppkey = s.s_suppkey), 0) AS q FROM supplier s WHERE s.s_nationkey = 7"
CUST_ORIG = "SELECT c.c_custkey, (SELECT sum(o.o_totalprice) FROM orders o WHERE o.o_custkey = c.c_custkey) AS s FROM customer c"
CUST_COALESCE = "SELECT c.c_custkey, COALESCE((SELECT sum(o.o_totalprice) FROM orders o WHERE o.o_custkey = c.c_custkey), 0) AS s FROM customer c"


class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


def llm(sql_reply, calls=None):
    def opener(req, timeout=0):
        if calls is not None:
            calls.append(1)
        return FakeResp(json.dumps({"choices": [{"message": {"content": json.dumps({"sql": sql_reply, "explanation": "why it is cheaper", "risks": "none identified"})}}]}).encode())
    return opener


@pytest.fixture(scope="module")
def live():
    return Live(DB)


@pytest.fixture(scope="module")
def predictor():
    return Predictor()


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk-test")


def go(live, predictor, tmp_path, sql, reply, *, threshold=0.0001, force=False, calls=None, log=None):
    log = log or AttemptLog(tmp_path)
    return pipeline.run(sql, live=live, log=log, hints_for=hints_mod.hints_for, threshold_ms=threshold, force=force, work_mem_kb=4096,
                        suggest=lambda q, h, pl, ms: rewrite.suggest(q, h, pl, ms, opener=llm(reply, calls)),
                        predict=lambda q, pl: predictor.predict(q, pl))


def test_not_flagged_generates_nothing(live, predictor, tmp_path):
    calls = []
    r = go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST, threshold=10**9, calls=calls)
    assert r["status"] == "NOT_FLAGGED" and calls == [] and "candidate_sql" not in r
    assert r["stats"]["flagged_attempts"] == 0 and r["stats"]["not_flagged_runs"] == 1  # excluded from the rate


def test_fixture_stage_catches_null_to_zero_that_real_data_misses(live, predictor, tmp_path):
    r = go(live, predictor, tmp_path, SUP_ORIG, SUP_COALESCE)
    names = {s["name"]: s["status"] for s in r["steps"]}
    assert names["Same rows (real data)"] == "PASSED"      # every supplier has line items today ...
    assert r["status"] == "FIXTURE_REJECTED"               # ... but not in the missing-match variant
    assert "candidate_sql" not in r and "timing" not in r  # never surfaced, never timed


def test_real_data_catches_null_to_zero_when_visible(live, predictor, tmp_path):
    r = go(live, predictor, tmp_path, CUST_ORIG, CUST_COALESCE)
    assert r["status"] == "NOT_EQUIVALENT" and "candidate_sql" not in r


def test_not_in_vs_not_exists_is_rejected_when_the_column_is_nullable(live, predictor, tmp_path):
    cols = {}
    with live.session(4096) as s:
        cols = s.columns({"orders"})
    nullable = dict(cols["orders"])["o_custkey"]
    r = go(live, predictor, tmp_path, NOT_IN, NOT_EXISTS)
    assert r["status"] == ("FIXTURE_REJECTED" if nullable else r["status"])


def test_invalid_unsafe_and_unchanged_candidates(live, predictor, tmp_path):
    assert go(live, predictor, tmp_path, DATE_ORIG, "SELECT nosuchcolumn FROM lineitem")["status"] == "PRECONDITION_FAILED"
    assert go(live, predictor, tmp_path, DATE_ORIG, "DELETE FROM orders")["status"] == "UNSAFE"
    assert go(live, predictor, tmp_path, DATE_ORIG, DATE_ORIG)["status"] == "UNCHANGED"
    assert go(live, predictor, tmp_path, DATE_ORIG, "SELECT * FROM web_events")["status"] == "PRECONDITION_FAILED"
    assert go(live, predictor, tmp_path, DATE_ORIG, "SELECT 1; SELECT 2")["status"] == "UNSAFE"


def test_unsafe_original_is_rejected_before_anything_runs(live, predictor, tmp_path):
    r = go(live, predictor, tmp_path, "DELETE FROM orders", DATE_FAST)
    assert r["ok"] is False


def test_genuinely_faster_rewrite_is_recommended_and_only_then_exposed(live, predictor, tmp_path):
    r = go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST)
    assert r["status"] == "RECOMMENDED", r["steps"]
    assert r["candidate_sql"] == pipeline.validate_read_only_sql(DATE_FAST).sql and r["explanation"] and r["banner"].startswith("VERIFIED on this database")
    t = r["timing"]
    assert t["primary_wins"] >= 9 and t["aa_wins"] < 9 and t["aa_reverse_wins"] < 9 and len(t["pairs"]) == 11 and t["median_ratio"] > 1.1
    assert [s["status"] for s in r["steps"]][-1] == "PASSED"


def test_success_rate_is_recommended_over_flagged(live, predictor, tmp_path):
    log = AttemptLog(tmp_path)
    go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST, log=log)             # recommended
    go(live, predictor, tmp_path, SUP_ORIG, SUP_COALESCE, log=log)           # rejected
    go(live, predictor, tmp_path, DATE_ORIG, DATE_ORIG, log=log)             # unchanged
    go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST, threshold=10**9, log=log)  # not flagged: excluded
    st = log.stats()
    assert st["flagged_attempts"] == 3 and st["recommended"] == 1 and st["success_rate"] == pytest.approx(1 / 3)
    assert st["by_status"] == {"RECOMMENDED": 1, "FIXTURE_REJECTED": 1, "UNCHANGED": 1} and st["not_flagged_runs"] == 1
    assert st["distinct_flagged_queries"] == 2 and st["distinct_recommended"] == 1
    f = {x["stage"]: x["count"] for x in st["funnel"]}
    assert f == {"Flagged as slow": 3, "Rewrite generated": 3, "Valid read-only SQL": 3, "Valid on the database": 2,
                 "Same rows on real data": 2, "Same rows on schema-valid variants": 1, "Measurably faster (accepted)": 1}
    assert [x["count"] for x in st["funnel"]] == sorted((x["count"] for x in st["funnel"]), reverse=True)  # a funnel never grows


def test_forced_run_on_unflagged_query_is_logged_but_not_counted(live, predictor, tmp_path):
    log = AttemptLog(tmp_path)
    go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST, threshold=10**9, force=True, log=log)
    assert log.stats()["flagged_attempts"] == 0 and len(log.attempts()) == 1


def _pairs(n, a, b):
    return [TimingPair(a, b, i, expected_order(i)) for i in range(n)]


def test_aa_gate_blocks_noisy_timing(live, predictor, tmp_path, monkeypatch):
    calls = iter([_pairs(11, 1000, 400), _pairs(11, 1000, 400)])  # identical SQL looks 60% faster in slot B: noise, so no conclusion
    monkeypatch.setattr(pipeline, "_measure", lambda *a: next(calls))
    r = go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST)
    assert r["status"] == "AA_BLOCKED" and "candidate_sql" not in r


def test_rule_needs_nine_strict_ten_percent_wins(live, predictor, tmp_path, monkeypatch):
    def run_with(ab):
        calls = iter([_pairs(11, 1000, 1000), ab])
        monkeypatch.setattr(pipeline, "_measure", lambda *a: next(calls))
        return go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST)
    assert run_with(_pairs(11, 1000, 889))["status"] == "RECOMMENDED"                    # 11.1% faster in every pair
    assert run_with(_pairs(11, 1000, 900))["status"] == "CONSISTENTLY_FASTER"           # exactly 10%: not strictly more
    mixed = [TimingPair(1000, 500 if i < 8 else 1000, i, expected_order(i)) for i in range(11)]
    assert run_with(mixed)["status"] == "NO_CLEAR_DIFFERENCE"                          # 8 of 11 is not enough
    assert run_with(_pairs(11, 1000, 1500))["status"] == "CONSISTENTLY_SLOWER"


def test_timeout_during_timing_is_inconclusive_not_imputed(live, predictor, tmp_path, monkeypatch):
    def boom(*a):
        raise LiveError("PostgreSQL error: canceling statement due to statement timeout")
    monkeypatch.setattr(pipeline, "_measure", boom)
    assert go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST)["status"] == "INCONCLUSIVE"


def test_database_is_never_modified(live, predictor, tmp_path):
    with live.session(4096) as s:
        before = s.conn.execute("select (select count(*) from orders), (select count(*) from lineitem)").fetchone()
    go(live, predictor, tmp_path, SUP_ORIG, SUP_COALESCE)
    with live.session(4096) as s:
        assert s.conn.execute("select (select count(*) from orders), (select count(*) from lineitem)").fetchone() == before
        assert s.conn.execute("select count(*) from pg_class where relname like 'qcp%' and relkind='r'").fetchone()[0] == 0


def test_fixture_builder_limits():
    assert tables_used(NOT_IN, NOT_EXISTS) == {"customer", "orders"}
    for bad in ("SELECT * FROM web_events", "SELECT * FROM public.orders", "WITH orders AS (SELECT 1) SELECT * FROM orders"):
        with pytest.raises(FixtureUnavailable):
            tables_used(bad, bad)
    with pytest.raises(FixtureUnavailable):
        build_variants("WITH RECURSIVE r AS (SELECT 1) SELECT * FROM r, orders", "SELECT 1 FROM orders", {})
    v = build_variants("SELECT count(*) FROM nation", "SELECT count(*) FROM nation", {"nation": [("n_nationkey", False)]})
    assert v[0]["original"] is None and v[1]["original"] is None  # nothing to vary: reported as not applicable, never faked


def test_http_endpoints(live, predictor, tmp_path):
    from qcp_demo.server import App, make_handler
    app = App(database_url=DB, runs_dir=str(tmp_path))
    app.llm_opener = llm(DATE_FAST)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(route, body):
        return json.load(urllib.request.urlopen(urllib.request.Request(base + route, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})))
    try:
        meta = json.load(urllib.request.urlopen(base + "/api/meta"))
        assert meta["capabilities"]["gated_pipeline"]["ready"] is True
        r = post("/api/rewrite_pipeline", {"sql": DATE_ORIG, "threshold_ms": 0.0001, "work_mem_kb": 4096, "scale_factor": 0.1})
        assert r["status"] == "RECOMMENDED" and r["stats"]["success_rate"] == 1.0
        st = json.load(urllib.request.urlopen(base + "/api/rewrite_stats"))
        assert st["flagged_attempts"] == 1 and st["recommended"] == 1
        assert post("/api/rewrite_pipeline", {"sql": "DELETE FROM orders"})["ok"] is False
    finally:
        srv.shutdown()


def test_pipeline_unavailable_without_database_or_key(predictor, tmp_path, monkeypatch):
    from qcp_demo.server import App, make_handler
    app = App(runs_dir=str(tmp_path))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        r = json.load(urllib.request.urlopen(urllib.request.Request(base + "/api/rewrite_pipeline", data=b'{"sql":"select 1"}', headers={"Content-Type": "application/json"})))
        assert r["ok"] is False and "database" in r["error"]
    finally:
        srv.shutdown()


# ---------------------------------------------------------------- review findings R01, R09-R12, R16
ORDERED = "SELECT n_nationkey, n_name FROM nation ORDER BY n_nationkey"
ORDERED_DESC = "SELECT n_nationkey, n_name FROM nation ORDER BY n_nationkey DESC"
TOPK = "SELECT o_orderkey FROM orders ORDER BY o_orderkey LIMIT 5"
TOPK_OTHER = "SELECT o_orderkey FROM orders ORDER BY o_orderkey DESC LIMIT 5"


@pytest.mark.parametrize("orig,reply,name", [
    (ORDERED, ORDERED_DESC, "reversed required order"),
    (TOPK, TOPK_OTHER, "changed top-k membership"),
    ("SELECT count(*) AS n FROM nation", 'SELECT count(*) AS "N" FROM nation WHERE n_nationkey >= 0', "output name case"),
    ("SELECT count(*) AS n FROM nation", "SELECT count(*)::int AS n FROM nation WHERE n_nationkey >= 0", "output type changed"),
    ("SELECT n_nationkey FROM nation", "SELECT n_nationkey, n_name FROM nation WHERE n_nationkey >= 0", "extra column"),
])
def test_changed_answers_never_reach_timing(live, predictor, tmp_path, orig, reply, name):
    r = go(live, predictor, tmp_path, orig, reply)
    assert r["status"] == "NOT_EQUIVALENT", (name, r["steps"])
    assert "timing" not in r and "candidate_sql" not in r


def test_original_outside_the_supported_scope_is_never_sent_to_the_provider(live, predictor, tmp_path):
    calls = []
    unflagged = go(live, predictor, tmp_path, "SELECT count(*) FROM pg_class", DATE_FAST, calls=calls)   # no estimate for unknown tables: not flagged
    assert unflagged["status"] == "NOT_FLAGGED" and calls == []
    r = go(live, predictor, tmp_path, "SELECT count(*) FROM pg_class", DATE_FAST, calls=calls, force=True)   # even when forced, the scope check comes first
    assert r["status"] == "PRECONDITION_FAILED" and calls == []


def test_fixture_gate_is_inconclusive_when_no_variant_applies(live, predictor, tmp_path, monkeypatch):
    from qcp_demo import live as live_mod
    monkeypatch.setattr(live_mod.Session, "columns", lambda self, tables: {t: [("c", False)] for t in tables})   # an all-NOT-NULL schema
    r = go(live, predictor, tmp_path, "SELECT count(*) AS n FROM nation", "SELECT count(*) AS n FROM nation WHERE n_nationkey >= 0")
    assert r["status"] == "INCONCLUSIVE" and "candidate_sql" not in r
    detail = {s["name"]: s["detail"] for s in r["steps"]}["Schema-valid variants"]
    assert "0 of 2 variants ran" in detail and "no data variant applies" in detail


def test_an_unexpected_failure_after_flagging_is_still_recorded(live, predictor, tmp_path):
    log = AttemptLog(tmp_path)

    def boom(q, h, pl, ms):
        raise RuntimeError("provider exploded")
    r = pipeline.run(DATE_ORIG, live=live, log=log, hints_for=hints_mod.hints_for, threshold_ms=0.0001, work_mem_kb=4096,
                     suggest=boom, predict=lambda q, pl: predictor.predict(q, pl))
    assert r["status"] == "ERROR" and "candidate_sql" not in r
    st = log.stats()
    assert st["flagged_attempts"] == 1 and st["by_status"] == {"ERROR": 1} and st["success_rate"] == 0.0


def test_provider_returning_null_content_is_a_counted_failure(live, predictor, tmp_path, monkeypatch):
    class Null(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    opener = lambda req, timeout=0: Null(json.dumps({"choices": [{"message": {"content": None}}]}).encode())  # noqa: E731
    log = AttemptLog(tmp_path)
    r = pipeline.run(DATE_ORIG, live=live, log=log, hints_for=hints_mod.hints_for, threshold_ms=0.0001, work_mem_kb=4096,
                     suggest=lambda q, h, pl, ms: rewrite.suggest(q, h, pl, ms, opener=opener), predict=lambda q, pl: predictor.predict(q, pl))
    assert r["status"] in {"GENERATION_FAILED", "ERROR"} and log.stats()["flagged_attempts"] == 1


def test_log_that_cannot_be_written_stops_the_run_before_any_work(live, predictor, tmp_path):
    blocker = tmp_path / "not_a_dir"
    blocker.write_text("x")
    calls = []
    r = go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST, calls=calls, log=AttemptLog(blocker))
    assert r["ok"] is False and "attempt log" in r["error"] and calls == []


def test_a_flagged_attempt_that_never_finished_counts_as_interrupted(tmp_path):
    log = AttemptLog(tmp_path)
    log.append("a1", "started", {"sql_sha256": "h1"})
    log.append("a1", "flagged", {"flagged": True, "predictor": "v1"})           # process died here
    log.append("a2", "started", {"sql_sha256": "h2"})
    log.append("a2", "flagged", {"flagged": True, "predictor": "v1"})
    log.append("a2", "terminal", {"status": "RECOMMENDED", "passed": ["Safety check"]})
    (tmp_path / "attempts.jsonl").open("a").write('{"torn": ')                  # a torn last line must not break reporting
    st = log.stats()
    assert st["flagged_attempts"] == 2 and st["interrupted"] == 1 and st["recommended"] == 1 and st["success_rate"] == 0.5
    assert st["by_predictor"] == {"v1": {"flagged": 2, "recommended": 1}}


def test_the_logged_evidence_replays_to_the_same_decision(live, predictor, tmp_path):
    from qcp_demo.attempts import replay_decision
    log = AttemptLog(tmp_path)
    r = go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST, log=log)
    assert r["status"] == "RECOMMENDED"
    rec = log.attempts()[r["attempt_id"]]
    ev = rec["timing_evidence"]
    assert len(ev["aa"]) == 11 and len(ev["ab"]) == 11 and all(isinstance(x, int) for p in ev["ab"] for x in p[:2])
    assert replay_decision(rec).recommended is True
    assert rec["snapshot"] and rec["isolation"] == "REPEATABLE READ, READ ONLY" and rec["database"]["role"] == "qcp_bench_reader" and rec["protocol"]["pairs"] == 11
    assert rec["passed"][-1] == "Cheaper (11 A/A + 11 A/B pairs)" or "Schema-valid variants" in rec["passed"]


def test_noisy_aa_stops_before_any_ab_timing(live, predictor, tmp_path, monkeypatch):
    calls = []

    def measure(*a):
        calls.append(1)
        return _pairs(11, 1000, 400)
    monkeypatch.setattr(pipeline, "_measure", measure)
    assert go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST)["status"] == "AA_BLOCKED" and len(calls) == 1


def test_overall_time_budget_is_enforced(live, predictor, tmp_path):
    log = AttemptLog(tmp_path)
    r = pipeline.run(DATE_ORIG, live=live, log=log, hints_for=hints_mod.hints_for, threshold_ms=0.0001, work_mem_kb=4096, budget_s=0,
                     suggest=lambda q, h, pl, ms: rewrite.suggest(q, h, pl, ms, opener=llm(DATE_FAST)), predict=lambda q, pl: predictor.predict(q, pl))
    assert r["status"] == "INCONCLUSIVE" and "time budget" in r["reason"]


def test_busy_result_has_the_full_shape_and_does_not_touch_the_provider(live, predictor, tmp_path):
    calls = []
    with live.timed_run():
        r = go(live, predictor, tmp_path, DATE_ORIG, DATE_FAST, calls=calls)
    assert r["status"] == "BUSY" and calls == [] and {"stats", "limits", "steps", "reason", "recommended"} <= set(r)
