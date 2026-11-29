"""HTTP boundary: admission (Host, Origin, Content-Type, token), input validation, resource bounds, bind policy, for both servers."""
import io
import json
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from http_helpers import Client  # noqa: E402
from qcp_demo import rewrite, security  # noqa: E402
from qcp_demo.server import REQUEST_TIMEOUT_S, App, BoundedServer, make_handler  # noqa: E402

DB = os.environ.get("QCP_TEST_DATABASE_URL")
SQL = "SELECT count(*) FROM nation"


def raw(c, route, body=None, *, method="POST", headers=None, data=None):
    """Send exactly the headers given (no automatic token/Origin) and return (status, parsed json or None)."""
    payload = data if data is not None else (json.dumps(body).encode() if body is not None else b"")
    req = urllib.request.Request(c.base + route, data=payload if method == "POST" else None, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req) as r:
            txt = r.read().decode()
            return r.status, (json.loads(txt) if txt.startswith("{") else txt)
    except urllib.error.HTTPError as e:
        txt = e.read().decode()
        return e.code, (json.loads(txt) if txt.startswith("{") else txt)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "gk-test")
    calls = {"provider": 0, "predict": 0}
    monkeypatch.setattr(rewrite, "suggest", lambda *a, **k: calls.__setitem__("provider", calls["provider"] + 1) or {})
    app = App(runs_dir=str(tmp_path))
    orig = app.predict_for
    app.predict_for = lambda *a, **k: calls.__setitem__("predict", calls["predict"] + 1) or orig(*a, **k)
    c = Client(app)
    c.calls = calls
    yield c
    c.close()


def good(c, **extra):
    return {"Content-Type": "application/json", "Origin": c.base, "X-QCP-Token": c.token, **extra}


# ------------------------------------------------------------------ admission
def test_the_served_page_carries_the_token_and_security_headers(client):
    with urllib.request.urlopen(client.base + "/") as r:
        page, h = r.read().decode(), r.headers
    assert client.token and f'content="{client.token}"' in page and "__QCP_TOKEN__" not in page
    assert "frame-ancestors 'none'" in h["Content-Security-Policy"] and h["X-Content-Type-Options"] == "nosniff" and h["X-Frame-Options"] == "DENY"


@pytest.mark.parametrize("name,headers,status", [
    ("simple cross-origin text/plain post with a stolen-looking token", {"Content-Type": "text/plain", "Origin": "http://evil.example", "X-QCP-Token": "x"}, 415),
    ("text/plain even with the right origin", {"Content-Type": "text/plain"}, 415),
    ("no token", {"Content-Type": "application/json", "Origin": "BASE"}, 403),
    ("wrong token", {"Content-Type": "application/json", "Origin": "BASE", "X-QCP-Token": "wrong"}, 403),
    ("untrusted Origin with a valid token", {"Content-Type": "application/json", "Origin": "http://evil.example", "X-QCP-Token": "TOKEN"}, 403),
    ("untrusted Host (DNS rebinding)", {"Content-Type": "application/json", "Origin": "BASE", "X-QCP-Token": "TOKEN", "Host": "evil.example"}, 403),
])
def test_unauthorized_requests_never_reach_the_provider_or_the_models(client, name, headers, status):
    h = {k: (client.base if v == "BASE" else client.token if v == "TOKEN" else v) for k, v in headers.items()}
    for route in ("/api/rewrite", "/api/predict", "/api/rewrite_pipeline", "/api/verify", "/api/explain", "/api/rq2_export", "/api/hints"):
        code, _ = raw(client, route, {"sql": SQL, "original": SQL, "rewrite": SQL}, headers=h)
        assert code == status, (name, route, code)
    assert client.calls == {"provider": 0, "predict": 0}


def test_an_authorized_request_works_and_get_checks_the_host(client):
    code, body = raw(client, "/api/hints", {"sql": SQL}, headers=good(client))
    assert code == 200 and body["ok"] is True
    assert raw(client, "/api/meta", method="GET", headers={"Host": "evil.example"})[0] == 403
    assert raw(client, "/api/meta", method="GET", headers={"Host": f"localhost:{client.port}"})[0] == 200
    assert raw(client, "/", method="GET", headers={"Host": "evil.example"})[0] == 403


def test_bind_policy():
    for ok in ("127.0.0.1", "localhost", "::1", "[::1]"):
        security.check_bind(ok, False)
    for bad in ("0.0.0.0", "192.168.1.5", "example.com"):
        with pytest.raises(SystemExit, match="allow-remote"):
            security.check_bind(bad, False)
        security.check_bind(bad, True)


# ------------------------------------------------------------------ validation and bounds
@pytest.mark.parametrize("data,status", [
    (b"[1, 2]", 400), (b'"text"', 400), (b"null", 400), (b"{not json", 400), (b'{"sql": NaN}', 400), (b'{"sql": Infinity}', 400),
    (b'{"sql": 5}', 400), (b'{"sql": "select 1", "scale_factor": "x"}', 400), (b'{"sql": "select 1", "scale_factor": 1e9}', 400),
    (b'{"sql": "select 1", "scale_factor": true}', 400), (b'{"sql": "select 1", "plan": 5}', 400), (b'{"sql": "select 1", "plan": "{bad"}', 400),
    (b'{"sql": "select 1", "work_mem_kb": -4}', 400), (b'\xff\xfe', 400),
])
def test_malformed_bodies_get_a_controlled_4xx_never_a_traceback(client, data, status):
    code, body = raw(client, "/api/predict", headers=good(client), data=data)
    assert code == status and isinstance(body, dict) and body["ok"] is False and "Traceback" not in json.dumps(body)


def test_an_empty_statement_is_a_controlled_error(client):
    code, body = raw(client, "/api/predict", {"sql": ""}, headers=good(client))
    assert code in (200, 400) and body["ok"] is False


def test_content_length_edge_cases(client):
    s = socket.create_connection(("127.0.0.1", client.port))
    s.sendall(f"POST /api/predict HTTP/1.1\r\nHost: 127.0.0.1:{client.port}\r\nContent-Type: application/json\r\nOrigin: {client.base}\r\n"
              f"X-QCP-Token: {client.token}\r\nContent-Length: -5\r\n\r\n".encode())
    assert b" 400 " in s.recv(200).split(b"\r\n")[0]
    s.close()
    s = socket.create_connection(("127.0.0.1", client.port))
    s.sendall(f"POST /api/predict HTTP/1.1\r\nHost: 127.0.0.1:{client.port}\r\nContent-Type: application/json\r\nOrigin: {client.base}\r\n"
              f"X-QCP-Token: {client.token}\r\n\r\n".encode())
    assert b" 411 " in s.recv(200).split(b"\r\n")[0]
    s.close()
    big = b'{"sql": "' + b"x" * (security.MAX_BODY + 10) + b'"}'
    code, _ = raw(client, "/api/predict", headers=good(client), data=big)
    assert code == 413


def test_an_empty_or_malformed_plan_is_an_input_error_not_a_crash(client):
    for plan in ([], [[]], {"Plan": {"Plans": "x"}}, [{"Plan": {"Plans": [1]}}], {"nope": 1}):
        code, body = raw(client, "/api/predict", {"sql": SQL, "plan": plan}, headers=good(client))
        assert code == 200 and body["ok"] is False and "plan" in body["error"].lower() or "EXPLAIN" in body["error"], plan


def test_a_deep_or_huge_plan_is_refused(client):
    deep = node = {"Node Type": "Seq Scan", "Total Cost": 1.0}
    for _ in range(300):
        nxt = {"Node Type": "Seq Scan", "Total Cost": 1.0}
        node["Plans"] = [nxt]
        node = nxt
    code, body = raw(client, "/api/predict", {"sql": SQL, "plan": [{"Plan": deep}]}, headers=good(client))
    assert code == 200 and body["ok"] is False and "too deep" in body["error"]
    code, _ = raw(client, "/api/predict", {"sql": SQL, "plan": "x" * (security.MAX_PLAN_CHARS + 1)}, headers=good(client))
    assert code == 413


def test_quick_suggestion_checks_the_original_before_anything_is_sent_out(client):
    code, body = raw(client, "/api/rewrite", {"sql": "DELETE FROM orders"}, headers=good(client))
    assert code == 200 and body["ok"] is False and "Nothing was sent to the provider" in body["error"] and client.calls["provider"] == 0


def test_a_provider_reply_with_null_content_is_a_clean_error(client, monkeypatch):
    class R(io.BytesIO):
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.undo()
    monkeypatch.setenv("GROQ_API_KEY", "gk-test")
    client.app.llm_opener = lambda req, timeout=0: R(json.dumps({"choices": [{"message": {"content": None}}]}).encode())
    code, body = raw(client, "/api/rewrite", {"sql": SQL}, headers=good(client))
    assert code == 200 and body["ok"] is False and "no content" in body["error"]
    client.app.llm_opener = lambda req, timeout=0: R(json.dumps({"choices": [{"message": {"content": [1, 2]}}]}).encode())
    assert raw(client, "/api/rewrite", {"sql": SQL}, headers=good(client))[1]["ok"] is False


def test_concurrency_is_capped_and_stalled_clients_time_out(tmp_path):
    app = App(runs_dir=str(tmp_path))
    srv = BoundedServer(("127.0.0.1", 0), make_handler(app), max_requests=1)
    import threading
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    port = srv.server_address[1]
    try:
        hog = socket.create_connection(("127.0.0.1", port))          # occupies the only slot and sends nothing
        time.sleep(0.3)
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/api/rq2")
            overloaded = False
        except urllib.error.HTTPError as e:
            overloaded = e.code == 503
        assert overloaded
        hog.close()
        time.sleep(0.5)
        assert urllib.request.urlopen(f"http://127.0.0.1:{port}/api/rq2").status == 200   # slot freed
        assert make_handler(app).timeout == REQUEST_TIMEOUT_S == 30
    finally:
        srv.shutdown()


@pytest.mark.skipif(not DB, reason="set QCP_TEST_DATABASE_URL")
@pytest.mark.parametrize("wm", [10**9, 63, 4096.5, -1, "4096", True])
def test_execution_routes_refuse_an_unsafe_work_mem(tmp_path, wm):
    c = Client(App(database_url=DB, runs_dir=str(tmp_path)))
    try:
        for route in ("/api/explain", "/api/verify", "/api/rewrite_pipeline"):
            code, body = raw(c, route, {"sql": SQL, "original": SQL, "rewrite": SQL, "work_mem_kb": wm}, headers=good(c))
            assert code == 400 and body["ok"] is False and "work_mem" in body["error"], (route, wm)
    finally:
        c.close()


# ------------------------------------------------------------------ FastAPI
def test_fastapi_requires_token_host_and_bounded_json(tmp_path):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient
    from qcp_demo.api import create_api
    app = App(runs_dir=str(tmp_path))
    api = create_api(app)
    c = TestClient(api, base_url="http://127.0.0.1")
    ok = {"X-QCP-Token": app.token}
    assert c.get("/health").status_code == 200                                                     # liveness is open
    assert c.post("/advise", json={"sql": SQL}).status_code == 403                                 # no token
    assert c.post("/advise", json={"sql": SQL}, headers={"X-QCP-Token": "nope"}).status_code == 403
    assert c.get("/rewrite/stats").status_code == 403
    assert c.post("/advise", json={"sql": SQL}, headers=ok).status_code == 200
    assert c.get("/rewrite/stats", headers=ok).status_code == 200
    evil = TestClient(api, base_url="http://evil.example")
    assert evil.post("/advise", json={"sql": SQL}, headers=ok).status_code == 400                  # untrusted Host
    assert c.post("/advise", content=b'{"sql": "select 1"}', headers={**ok, "Content-Type": "text/plain"}).status_code == 422   # not treated as JSON
    assert c.post("/advise", content=b"x" * (security.MAX_BODY + 1), headers={**ok, "Content-Type": "application/json"}).status_code == 413
    assert c.post("/advise", content=b'{"sql": "select 1", "scale_factor": NaN}', headers={**ok, "Content-Type": "application/json"}).status_code in (400, 422)
    deep = node = {"Node Type": "Seq Scan", "Total Cost": 1.0}
    for _ in range(300):
        nxt = {"Node Type": "Seq Scan", "Total Cost": 1.0}
        node["Plans"] = [nxt]
        node = nxt
    r = c.post("/advise", json={"sql": SQL, "plan": [{"Plan": deep}]}, headers=ok)
    assert r.status_code == 422 and "too deep" in r.json()["detail"]
