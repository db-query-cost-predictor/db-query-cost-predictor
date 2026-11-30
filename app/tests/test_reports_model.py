"""RQ2 summary statistics and the fallback model's baseline protocol."""
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qcp_demo import paths, reports  # noqa: E402

HEAD = "query_id,query_type,database,configuration,status,verification_passed,original_median_ms,rewrite_median_ms,reason\n"
ENVS = [("tpch_sf0_1", "C1_baseline"), ("tpch_sf0_1", "C2_reduced_work_mem"), ("tpch_sf1", "C1_baseline"), ("tpch_sf1", "C2_reduced_work_mem")]


def summary(tmp_path, monkeypatch, rows):
    f = tmp_path / "r.csv"
    f.write_text(HEAD + "".join(f"{q},T,{d},{c},{s},True,{o},{r},x\n" for q, d, c, s, o, r in rows))
    monkeypatch.setattr(paths, "RQ2_RESULTS", f)
    return reports.rq2_summary()["queries"]


def test_median_speedup_for_zero_one_two_and_four_cases(tmp_path, monkeypatch):
    ok = "MEETS_PRIMARY_CRITERION"
    q = {x["query_id"]: x for x in summary(tmp_path, monkeypatch, [
        ("A", *ENVS[0], ok, 10, 5),
        ("B", *ENVS[0], ok, 10, 5), ("B", *ENVS[1], ok, 10, 2),
        ("C", *ENVS[0], ok, 10, 0)])}
    assert q["A"]["median_speedup"] == 2.0
    assert q["B"]["median_speedup"] == 3.5          # mean of the two middle values, not the upper one
    assert q["C"]["median_speedup"] is None


def test_the_recorded_q07_median_is_the_mean_of_the_middle_pair():
    q = next(x for x in reports.rq2_summary()["queries"] if x["query_id"] == "Q07")
    assert q["median_speedup"] == pytest.approx(4.875658, abs=1e-5)


def test_recommended_needs_four_distinct_environments(tmp_path, monkeypatch):
    ok = "MEETS_PRIMARY_CRITERION"
    q = {x["query_id"]: x for x in summary(tmp_path, monkeypatch, [
        *[("GOOD", *e, ok, 10, 5) for e in ENVS],
        *[("DUP", *ENVS[0], ok, 10, 5) for _ in range(4)],
        *[("THREE", *e, ok, 10, 5) for e in ENVS[:3]]])}
    assert q["GOOD"]["decision"] == "RECOMMENDED"
    assert q["DUP"]["decision"] == "NOT RECOMMENDED" and q["THREE"]["decision"] == "NOT RECOMMENDED"


def test_constant_baseline_uses_the_training_fold_median(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "MODEL_DIR", tmp_path)
    monkeypatch.setattr(paths, "MODEL_FILE", tmp_path / "m.joblib")
    monkeypatch.setattr(paths, "MODEL_META", tmp_path / "m.json")
    from sklearn.model_selection import GroupKFold
    from qcp_demo import model
    rows = model.load_pilot_rows()
    y = np.log(np.array([float(r[model.TARGET_COLUMN]) for r in rows]))
    g = np.array([int(r["template_id"]) for r in rows])
    pred = np.empty_like(y)
    for tr, te in GroupKFold(11).split(y, y, g):
        pred[te] = np.median(y[tr])
    expected = model._summ(model._qerr(pred, y))
    leaky = model._summ(model._qerr(np.full_like(y, np.median(y)), y))
    got = model.train()["evaluation"]["baseline_train_median"]["leave_template_out_11fold"]
    assert got["median_q"] == pytest.approx(expected["median_q"]) and got["p90_q"] == pytest.approx(expected["p90_q"])
    assert expected != leaky
