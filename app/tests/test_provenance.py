"""RQ1 selection provenance comes only from a prediction record the server issued and still holds (docs/rq2/CONTRACT.md).
Needs the v1 assets and a database: QCP_V1_RESULTS, QCP_TEST_DATABASE_URL."""
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
V1, DB = os.environ.get("QCP_V1_RESULTS"), os.environ.get("QCP_TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not (V1 and DB), reason="needs QCP_V1_RESULTS and QCP_TEST_DATABASE_URL")

from http_helpers import Client  # noqa: E402
from qcp_demo.server import App  # noqa: E402
from rq2_pipeline.contract import load_queries  # noqa: E402

SQL = "SELECT count(*) AS n_lines, sum(l_extendedprice) AS revenue FROM lineitem WHERE l_shipdate + 17 BETWEEN DATE '1994-04-13' AND DATE '1994-04-13' + 6"
OTHER = SQL.replace("+ 17", "+ 18").replace("'1994-04-13' + 6", "'1994-04-13' + 6")


@pytest.fixture()
def env(tmp_path):
    app = App(V1, None, DB, runs_dir=str(tmp_path))
    c = Client(app)
    plan = c.post("/api/explain", {"sql": SQL, "work_mem_kb": 4096})["plan"]
    pred = c.post("/api/predict", {"sql": SQL, "plan": json.dumps(plan), "scale_factor": 0.1, "work_mem_kb": 4096})
    assert pred["ok"] and pred["mode"] == "v1" and pred["prediction_id"].startswith("pred-")
    yield c, pred, tmp_path
    c.close()


def export(c, **body):
    return c.post("/api/rq2_export", {"sql": SQL, **body})


def test_a_server_side_prediction_at_or_above_the_threshold_gives_an_rq1_selection(env):
    c, pred, tmp = env
    r = export(c, prediction_id=pred["prediction_id"], threshold_ms=pred["predicted_ms"] / 2)
    assert r["supported"] and r["selection"] == {"method": "rq1", "model_id": "reg_hgb_all", "prediction_id": pred["prediction_id"]}
    load_queries(r["manifest"])  # the pipeline's own contract validator
    kept = [json.loads(x) for x in (tmp / "predictions.jsonl").read_text().splitlines()]
    assert kept[-1]["id"] == pred["prediction_id"] and kept[-1]["predicted_ms"] == pred["predicted_ms"] and kept[-1]["used_for"] == "rq2_export"
    assert kept[-1]["run_id"] and kept[-1]["sql_sha256"] and kept[-1]["plan_sha256"]


def test_fabricated_claims_cannot_create_an_rq1_selection(env):
    c, pred, _ = env
    manual = {"method": "manual"}
    assert export(c, flagged=True, mode="v1", predicted_ms=99999.0)["selection"] == manual                       # the old client-side claims are ignored
    assert export(c, prediction_id="pred-deadbeef", threshold_ms=1)["selection"] == manual                        # unknown id
    assert export(c, prediction_id=pred["prediction_id"], threshold_ms=pred["predicted_ms"] * 2)["selection"] == manual   # below the threshold
    assert export(c, prediction_id=pred["prediction_id"], threshold_ms=-1)["selection"] == manual
    assert export(c, prediction_id=pred["prediction_id"], threshold_ms="nan")["selection"] == manual
    assert export(c, prediction_id=["x"], threshold_ms=1)["selection"] == manual
    other = c.post("/api/rq2_export", {"sql": OTHER, "prediction_id": pred["prediction_id"], "threshold_ms": 0.001})   # id belongs to different SQL
    assert other["selection"] == manual


def test_a_fallback_model_prediction_never_becomes_an_rq1_selection(env):
    c, _, _ = env
    fallback = c.post("/api/predict", {"sql": SQL, "scale_factor": 0.1, "work_mem_kb": 4096})   # no plan: the small model answers
    assert fallback["mode"] != "v1" and fallback["prediction_id"]
    assert export(c, prediction_id=fallback["prediction_id"], threshold_ms=0.001)["selection"] == {"method": "manual"}


def test_each_prediction_gets_its_own_unguessable_id(env):
    c, pred, _ = env
    again = c.post("/api/predict", {"sql": SQL, "scale_factor": 0.1, "work_mem_kb": 4096})
    assert again["prediction_id"] != pred["prediction_id"] and len(pred["prediction_id"]) >= 24
