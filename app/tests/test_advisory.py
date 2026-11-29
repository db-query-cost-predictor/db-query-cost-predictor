"""FastAPI advisory endpoint. DB-backed tests need QCP_TEST_DATABASE_URL (see test_pipeline.py); the rest run anywhere."""
import io
import json
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qcp_demo import live as live_mod  # noqa: E402
from qcp_demo.api import create_api  # noqa: E402
from qcp_demo.server import App  # noqa: E402

DB = os.environ.get("QCP_TEST_DATABASE_URL")
DATE_ORIG = "SELECT count(*) AS n_lines, sum(l_extendedprice) AS revenue FROM lineitem WHERE l_shipdate + 17 BETWEEN DATE '1994-04-13' AND DATE '1994-04-13' + 6"
DATE_FAST = "SELECT count(*) AS n_lines, sum(l_extendedprice) AS revenue FROM lineitem WHERE l_shipdate BETWEEN DATE '1994-04-13' - 17 AND DATE '1994-04-13' + 6 - 17"
SIMPLE = "SELECT o_orderpriority, count(*) FROM orders WHERE o_orderdate >= DATE '1995-01-01' GROUP BY o_orderpriority"


class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


def fake_llm(reply):
    def opener(req, timeout=0):
        return FakeResp(json.dumps({"choices": [{"message": {"content": json.dumps({"sql": reply, "explanation": "moves arithmetic off the column", "risks": "none identified"})}}]}).encode())
    return opener


def make_client(app):
    return TestClient(create_api(app), base_url="http://127.0.0.1", headers={"X-QCP-Token": app.token})


@pytest.fixture()
def client_nodb(tmp_path):
    return make_client(App(runs_dir=str(tmp_path)))


def test_health_and_docs(client_nodb):
    r = client_nodb.get("/health").json()
    assert r == {"status": "ok", "v1_models": False, "database": False, "llm": r["llm"]}
    assert client_nodb.get("/openapi.json").json()["paths"].keys() >= {"/advise", "/health", "/rewrite/stats"}


def test_advise_without_database_uses_the_text_model_and_says_so(client_nodb):
    r = client_nodb.post("/advise", json={"sql": SIMPLE})
    assert r.status_code == 200
    b = r.json()
    e = b["estimate"]
    assert e["runtime_ms"] > 0 and e["plan_source"] == "none" and e["mode"] == "sql_only" and e["band_90_ms"][0] < e["runtime_ms"] < e["band_90_ms"][1]
    assert b["warning"]["level"] in {"OK", "SLOW"} and any("fallback" in m for m in b["warning"]["messages"])
    assert b["rewrite"] is None and "10-second" in b["disclaimer"]


def test_slow_threshold_sets_the_warning(client_nodb):
    b = client_nodb.post("/advise", json={"sql": SIMPLE, "threshold_ms": 0.001}).json()
    assert b["warning"]["level"] == "SLOW" and b["warning"]["slow"] is True and any("time-consuming" in m for m in b["warning"]["messages"])


def test_only_read_only_sql_is_accepted(client_nodb):
    for bad in ("DELETE FROM orders", "SELECT 1; SELECT 2", "UPDATE orders SET o_totalprice = 0", "SELECT pg_sleep(5)"):
        r = client_nodb.post("/advise", json={"sql": bad})
        assert r.status_code == 422 and "Rejected" in r.json()["detail"], bad


def test_request_validation(client_nodb):
    assert client_nodb.post("/advise", json={"sql": ""}).status_code == 422
    assert client_nodb.post("/advise", json={"sql": SIMPLE, "scale_factor": -1}).status_code == 422
    assert client_nodb.post("/advise", json={"sql": SIMPLE, "write": True}).status_code == 422   # unknown fields are refused
    assert client_nodb.post("/advise", json={"sql": SIMPLE, "plan": "{not json"}).status_code == 422


def test_unknown_table_gets_no_estimate(client_nodb):
    b = client_nodb.post("/advise", json={"sql": "SELECT * FROM web_events"}).json()
    assert b["estimate"] is None and b["warning"]["level"] == "NO_ESTIMATE" and b["warning"]["out_of_scope"] is True


def test_verify_rewrite_is_unavailable_without_database(client_nodb, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    b = client_nodb.post("/advise", json={"sql": SIMPLE, "verify_rewrite": True}).json()
    assert b["rewrite"]["status"] == "UNAVAILABLE" and "rewritten_sql" not in b["rewrite"]


def test_stats_endpoint(client_nodb):
    s = client_nodb.get("/rewrite/stats").json()
    assert s["flagged_attempts"] == 0 and s["success_rate"] is None and s["funnel"][0]["count"] == 0


@pytest.fixture()
def client_db(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk-test")
    app = App(database_url=DB, runs_dir=str(tmp_path))
    app.llm_opener = fake_llm(DATE_FAST)
    return app, make_client(app)


@pytest.mark.skipif(not DB, reason="set QCP_TEST_DATABASE_URL")
def test_estimate_uses_plain_explain_and_never_executes(client_db, monkeypatch):
    app, c = client_db

    def no_analyze(*a, **k):
        raise AssertionError("the estimate path must not execute the query (no EXPLAIN ANALYZE)")
    monkeypatch.setattr(live_mod.Session, "exec_ms", no_analyze)
    monkeypatch.setattr(live_mod.Session, "rows", no_analyze)
    b = c.post("/advise", json={"sql": DATE_ORIG, "scale_factor": 0.1}).json()
    assert b["estimate"]["plan_source"] == "database" and b["estimate"]["runtime_ms"] > 0 and b["rewrite"] is None


@pytest.mark.skipif(not DB, reason="set QCP_TEST_DATABASE_URL")
def test_database_errors_and_writes_are_422_and_nothing_changes(client_db):
    app, c = client_db
    with app.live.session(4096) as s:
        before = s.conn.execute("select count(*) from orders").fetchone()[0]
    assert c.post("/advise", json={"sql": "SELECT nosuchcol FROM orders"}).status_code == 422
    assert c.post("/advise", json={"sql": "DELETE FROM orders"}).status_code == 422
    with app.live.session(4096) as s:
        assert s.conn.execute("select count(*) from orders").fetchone()[0] == before


@pytest.mark.skipif(not DB, reason="set QCP_TEST_DATABASE_URL")
def test_verified_rewrite_only_when_flagged_and_every_gate_passes(client_db):
    app, c = client_db
    ok = c.post("/advise", json={"sql": DATE_ORIG, "scale_factor": 0.1, "threshold_ms": 0.0001, "verify_rewrite": True}).json()
    rw = ok["rewrite"]
    assert rw["status"] == "RECOMMENDED" and rw["rewritten_sql"] and rw["timing"]["primary_wins"] >= 9 and rw["banner"].startswith("VERIFIED on this database")
    assert rw["funnel"][-1]["count"] == 1 and rw["success_rate"] == 1.0
    nf = c.post("/advise", json={"sql": DATE_ORIG, "scale_factor": 0.1, "threshold_ms": 10**9, "verify_rewrite": True}).json()
    assert nf["rewrite"]["status"] == "NOT_FLAGGED" and "rewritten_sql" not in nf["rewrite"]
    app.llm_opener = fake_llm("SELECT count(*) AS n_lines, sum(l_tax) AS revenue FROM lineitem")  # different answer
    bad = c.post("/advise", json={"sql": DATE_ORIG, "scale_factor": 0.1, "threshold_ms": 0.0001, "verify_rewrite": True}).json()
    assert bad["rewrite"]["status"] == "NOT_EQUIVALENT" and "rewritten_sql" not in bad["rewrite"]
