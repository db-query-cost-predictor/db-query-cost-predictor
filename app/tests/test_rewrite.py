"""Hints, LLM-rewrite plumbing (fake transport, no network) and, if a PostgreSQL URL is given, the live verify path.
    QCP_TEST_DATABASE_URL="host=/tmp port=5544 user=... dbname=tpch" python -m pytest app/tests/test_rewrite.py -q"""
import io
import json
import os
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qcp_demo import hints, rewrite  # noqa: E402

NOT_IN = "SELECT count(*) FROM customer c WHERE c.c_custkey NOT IN (SELECT o.o_custkey FROM orders o WHERE o.o_orderdate >= DATE '1994-04-13')"


class FakeResp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


def fake_opener(reply_text, store=None):
    def opener(req, timeout=0):
        if store is not None:
            store.append((req.full_url, dict(req.header_items()), json.loads(req.data)))
        return FakeResp(json.dumps({"choices": [{"message": {"content": reply_text}}]}).encode())
    return opener


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for k in ("GROQ_API_KEY", "QCP_LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)


def test_hint_codes():
    assert "not_in_subquery" in {h["code"] for h in hints.hints_for(NOT_IN)}
    assert "non_sargable" in {h["code"] for h in hints.hints_for("SELECT count(*) FROM lineitem WHERE l_shipdate + 17 BETWEEN DATE '1994-04-13' AND DATE '1994-04-13' + 6")}
    assert "select_list_subquery" in {h["code"] for h in hints.hints_for("SELECT s_suppkey, (SELECT sum(l_quantity) FROM lineitem l WHERE l.l_suppkey = s.s_suppkey) FROM supplier s")}
    assert hints.hints_for("SELECT n_name FROM nation WHERE n_regionkey = 1") == []


def test_no_key_means_unavailable_and_clear_error():
    assert rewrite.provider_status()["available"] is False
    with pytest.raises(rewrite.RewriteError, match="No LLM key"):
        rewrite.suggest(NOT_IN, [])


def test_groq_request_and_parsing(monkeypatch):
    good = json.dumps({"sql": "SELECT count(*) FROM customer c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.o_custkey = c.c_custkey AND o.o_orderdate >= DATE '1994-04-13')",
                       "explanation": "anti-join", "risks": "none identified"})
    seen = []
    monkeypatch.setenv("GROQ_API_KEY", "gk-test")
    out = rewrite.suggest(NOT_IN, hints.hints_for(NOT_IN), opener=fake_opener("Sure!\n" + good + "\n", seen))
    assert out["status"] == "UNVERIFIED" and out["provider"] == "groq" and "NOT EXISTS" in out["candidate_sql"] and not out["unchanged"]
    url, headers, body = seen[0]
    assert url == rewrite.GROQ_URL and headers["Authorization"] == "Bearer gk-test" and body["model"] == "openai/gpt-oss-120b"
    assert "gk-test" not in json.dumps(out)  # the key never appears in what is returned to the browser
    monkeypatch.setenv("QCP_LLM_MODEL", "some/other-model")
    seen.clear()
    rewrite.suggest(NOT_IN, [], opener=fake_opener(good, seen))
    assert seen[0][2]["model"] == "some/other-model"


def test_unsafe_or_malformed_model_output_is_discarded(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    for reply in (json.dumps({"sql": "DELETE FROM orders", "explanation": "x"}),
                  json.dumps({"sql": "SELECT 1; DROP TABLE orders", "explanation": "x"}),
                  "no json here", json.dumps({"explanation": "no sql"}), json.dumps({"sql": "  "})):
        with pytest.raises(rewrite.RewriteError):
            rewrite.suggest(NOT_IN, [], opener=fake_opener(reply))


def test_unchanged_rewrite_is_flagged(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    out = rewrite.suggest(NOT_IN, [], opener=fake_opener(json.dumps({"sql": NOT_IN.lower(), "explanation": "no safe change"})))
    assert out["unchanged"] is True


def test_http_endpoints_without_database(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk")
    from qcp_demo.server import App, make_handler
    app = App()
    app.llm_opener = fake_opener(json.dumps({"sql": "SELECT count(*) FROM customer", "explanation": "e", "risks": "r"}))
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    def post(route, body):
        req = urllib.request.Request(base + route, data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
        return json.load(urllib.request.urlopen(req))
    try:
        meta = json.load(urllib.request.urlopen(base + "/api/meta"))
        assert meta["capabilities"]["llm"]["available"] and meta["capabilities"]["database"]["connected"] is False
        assert "gk" not in json.dumps(meta)
        assert post("/api/hints", {"sql": NOT_IN})["hints"][0]["code"] == "not_in_subquery"
        r = post("/api/rewrite", {"sql": NOT_IN})
        assert r["ok"] and r["status"] == "UNVERIFIED" and r["hints"]
        assert post("/api/explain", {"sql": NOT_IN})["ok"] is False  # no database connected
        assert post("/api/verify", {"original": NOT_IN, "rewrite": "select 1"})["ok"] is False
    finally:
        srv.shutdown()


DB = os.environ.get("QCP_TEST_DATABASE_URL")


@pytest.mark.skipif(not DB, reason="set QCP_TEST_DATABASE_URL to a PostgreSQL with the TPC-H schema")
def test_live_verify_catches_null_to_zero_and_rejects_unsafe():
    from qcp_demo.live import Live, LiveError
    live = Live(DB)
    good = "SELECT count(*) FROM customer c WHERE NOT EXISTS (SELECT 1 FROM orders o WHERE o.o_custkey = c.c_custkey AND o.o_orderdate >= DATE '1994-04-13')"
    r = live.verify_pair(NOT_IN, good, 4096, repeats=1)
    assert r["same_result"] is True and r["original_ms"] > 0
    a = "SELECT c_custkey, (SELECT sum(o_totalprice) FROM orders o WHERE o.o_custkey = c.c_custkey) AS s FROM customer c"
    bad = "SELECT c_custkey, COALESCE((SELECT sum(o_totalprice) FROM orders o WHERE o.o_custkey = c.c_custkey), 0) AS s FROM customer c"
    assert live.verify_pair(a, bad, repeats=1)["same_result"] is False
    for evil in ("DELETE FROM orders", "select pg_sleep(30)", "select 1; select 2"):
        with pytest.raises(LiveError):
            live.verify_pair(NOT_IN, evil)
    assert isinstance(live.explain_plain(NOT_IN, 4096), list)
    with pytest.raises(LiveError):
        live.explain_plain("DROP TABLE orders")
