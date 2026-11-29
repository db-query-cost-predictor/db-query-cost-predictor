"""Tests for the demo app. Run from the repo root:  python -m pytest app/tests -q"""
import csv
import json
import sys
import threading
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qcp_demo import paths, reports  # noqa: E402
from qcp_demo.features import PLAN_COLUMNS, parse_plan_json, plan_features, plan_structure, sql_only_features, unknown_relations  # noqa: E402
from qcp_demo.model import IntegrityError, Predictor, load_pilot_rows, plan_features_from_row  # noqa: E402
from query_cost_predictor.sqltext import literal_insensitive_fingerprint  # noqa: E402


@pytest.fixture(scope="module")
def predictor():
    return Predictor()


def test_plan_feature_parity_with_pilot_runs():
    """Plan features computed from the stored plan JSON equal the training-CSV columns (>= 50 cases, all templates)."""
    csv_rows = {r["query_id"]: r for r in load_pilot_rows()}
    seen, checked, templates = set(), 0, set()
    with open(paths.PILOT_RUNS, encoding="utf-8") as fh:
        for line in fh:
            rec = json.loads(line)
            qid = rec["query_id"]
            if qid in seen or rec["run_number"] != 1:
                continue
            seen.add(qid)
            row = csv_rows[qid]
            got = plan_features(parse_plan_json({"Plan": rec["plan"]["Plan"]}))
            want = plan_features_from_row(row)
            for col in PLAN_COLUMNS:
                if col in ("est_total_cost_ln", "est_startup_cost_ln", "est_plan_rows_ln"):
                    assert got[col] == pytest.approx(want[col], rel=1e-9), (qid, col)
                else:
                    assert got[col] == want[col], (qid, col)
            checked += 1
            templates.add(rec["template_id"])
    assert checked >= 50 and len(templates) == 22


def test_every_template_has_one_fingerprint():
    fps = {}
    for r in load_pilot_rows():
        fps.setdefault(int(r["template_id"]), set()).add(literal_insensitive_fingerprint(r["sql"]))
    assert all(len(v) == 1 for v in fps.values())
    assert len({next(iter(v)) for v in fps.values()}) == 22


def test_model_hash_checked(tmp_path, monkeypatch):
    meta = json.loads(paths.MODEL_META.read_text())
    meta["model_sha256"] = "0" * 64
    bad = tmp_path / "meta.json"
    bad.write_text(json.dumps(meta))
    monkeypatch.setattr(paths, "MODEL_META", bad)
    with pytest.raises(IntegrityError):
        Predictor()


def test_known_template_prediction_is_close(predictor):
    rows = load_pilot_rows()
    r = next(x for x in rows if x["template_id"] == "6")
    out = predictor.predict(r["sql"])
    assert out["ok"] and out["known_template"] == 6 and out["band_scheme"] == "known_template"
    q = max(out["predicted_ms"] / float(r["execution_time_median_ms"]), float(r["execution_time_median_ms"]) / out["predicted_ms"])
    assert q < 1.5
    assert not any(f["code"] == "no_10s" and f["level"] == "warn" for f in out["flags"])


def test_rejects_non_select_and_multi_statement(predictor):
    for sql in ("DELETE FROM orders", "select 1; select 2", "", "select 'unterminated"):
        out = predictor.predict(sql)
        assert out["ok"] is False and out["error"]


def test_unknown_table_flagged(predictor):
    out = predictor.predict("select * from web_events")
    assert out["ok"] and out["unknown_tables"] == ["web_events"]
    assert out["predicted_ms"] is None and out["withheld_reason"] and out["band_90"] is None
    assert any(f["code"] == "unknown_tables" for f in out["flags"])
    assert out["band_scheme"] == "new_shape"


def test_cte_names_are_not_unknown_tables():
    assert unknown_relations("with t as (select * from orders) select * from t join customer on 1=1") == []


def test_plan_mode_and_bad_plan(predictor):
    rec = json.loads(next(open(paths.PILOT_RUNS, encoding="utf-8")))
    plan = json.dumps([{"Plan": rec["plan"]["Plan"]}])
    out = predictor.predict(rec["sql"], plan)
    assert out["ok"] and out["mode"] == "sql_plan"
    bad = predictor.predict(rec["sql"], "{not json")
    assert bad["ok"] is False


def test_bands_widen_with_confidence(predictor):
    out = predictor.predict("select count(*) from lineitem")
    assert out["band_90"][0] < out["band_50"][0] < out["predicted_ms"] < out["band_50"][1] < out["band_90"][1]


def test_rq2_summary_matches_documented_counts():
    s = reports.rq2_summary()
    assert s["total"] == 15 and s["recommended"] == 8 and s["rejected"] == 2


def test_http_api(predictor):
    from qcp_demo.server import App, make_handler
    app = App()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        assert b"Query Cost Predictor" in urllib.request.urlopen(base + "/").read()
        meta = json.load(urllib.request.urlopen(base + "/api/meta"))
        assert len(meta["examples"]) >= 22
        req = urllib.request.Request(base + "/api/predict", data=json.dumps({"sql": "select count(*) from nation"}).encode(), headers={"Content-Type": "application/json"})
        assert json.load(urllib.request.urlopen(req))["ok"] is True
    finally:
        srv.shutdown()
