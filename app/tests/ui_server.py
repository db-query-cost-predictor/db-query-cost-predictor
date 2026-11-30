"""Test server for the browser check (tests/ui_state_check.js): the real app plus a fake, deliberately slow LLM. Not for production use.
    QCP_V1_RESULTS=... QCP_DATASET=... QCP_TEST_DATABASE_URL=... python tests/ui_server.py 8791"""
import io
import json
import os
import sys
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("GROQ_API_KEY", "test-key-not-real")
from qcp_demo.server import App, make_handler  # noqa: E402

FAST = "SELECT count(*) AS n_lines, sum(l_extendedprice) AS revenue FROM lineitem WHERE l_shipdate BETWEEN DATE '1994-04-13' - 17 AND DATE '1994-04-13' + 6 - 17"


class Resp(io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False


def slow_llm(req, timeout=0):
    time.sleep(float(os.environ.get("QCP_FAKE_LLM_DELAY", "3")))
    return Resp(json.dumps({"choices": [{"message": {"content": json.dumps({"sql": FAST, "explanation": "moves the arithmetic off the column", "risks": "none identified"})}}]}).encode())


if __name__ == "__main__":
    app = App(os.environ["QCP_V1_RESULTS"], os.environ.get("QCP_DATASET"), os.environ["QCP_TEST_DATABASE_URL"], runs_dir=os.environ.get("QCP_RUNS_DIR", "/tmp/qcp_ui_runs"))
    app.llm_opener = slow_llm
    print("ready", flush=True)
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), make_handler(app)).serve_forever()
