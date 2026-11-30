"""RQ1 v1 integration tests. They need the two distributed ZIPs, extracted:
    QCP_V1_RESULTS=<results zip folder>  QCP_DATASET=<expanded_release folder>  python -m pytest app/tests/test_v1.py -q
and are skipped otherwise."""
import csv
import json
import math
import os
import sys
from pathlib import Path

import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
V1 = os.environ.get("QCP_V1_RESULTS")
DS = os.environ.get("QCP_DATASET")
pytestmark = pytest.mark.skipif(not (V1 and DS), reason="set QCP_V1_RESULTS and QCP_DATASET to run v1 tests")

from qcp_demo import dataset  # noqa: E402
from qcp_demo.features import parse_plan_json  # noqa: E402
from qcp_demo import v1 as v1mod  # noqa: E402


@pytest.fixture(scope="module")
def pred():
    return v1mod.V1Predictor(Path(V1))


@pytest.fixture(scope="module")
def root():
    return dataset.find_dataset_root(Path(DS))


def test_hashes_verified_and_tamper_refused(pred, tmp_path):
    assert pred.hash_checked == 8
    import shutil
    copy = tmp_path / "run"
    shutil.copytree(pred.run_dir, copy, ignore=shutil.ignore_patterns("figures"))
    f = copy / "handoff" / "reg_hgb_all.joblib"
    f.write_bytes(f.read_bytes() + b"x")
    with pytest.raises(v1mod.V1IntegrityError):
        v1mod.V1Predictor(copy)


def test_saved_metrics_match_documented_table(pred):
    m = pred.metrics
    assert m["reg_hgb_all"]["median_qerror"]["value"] == pytest.approx(1.1258, abs=5e-5)
    assert m["reg_cost_ols"]["median_qerror"]["value"] == pytest.approx(1.5161, abs=5e-5)
    assert m["reg_hgb_all"]["p95_qerror"]["value"] == pytest.approx(2.1812, abs=5e-5)


def test_feature_parity_at_least_50_cases(pred, root):
    """Features from manifest SQL + stored plain-EXPLAIN plan equal derived/features.csv; ln(est_total_cost) equals estimates.csv."""
    entries = [e for e in dataset.load_entries(root) if e["split_role"] == "development"]
    feats = dataset.load_csv(root / "derived" / "features.csv")
    ests = dataset.load_csv(root / "derived" / "estimates.csv")
    # pick up to 4 keys for every (component, scale, config) cell so every component, both SF and both configs are covered
    cells: dict[tuple, list] = {}
    for e in sorted(entries, key=lambda e: int(e["execution_order"])):
        if e["modeling_key"] in feats:
            cells.setdefault((e["component"], e["scale_factor"], e["configuration_name"]), [])
            if len(cells[(e["component"], e["scale_factor"], e["configuration_name"])]) < 4:
                cells[(e["component"], e["scale_factor"], e["configuration_name"])].append(e)
    chosen = [e for v in cells.values() for e in v]
    assert len(chosen) >= 50
    assert {e["component"] for e in chosen} == {"structural", "rewrite", "tpch_derived", "probe"}
    assert {float(e["scale_factor"]) for e in chosen} == {0.1, 1.0} and len({e["configuration_name"] for e in chosen}) == 2
    plans = dataset.load_plans(root, [e["modeling_key"] for e in chosen])
    wm = {"C1_baseline": 4096.0, "C2_reduced_work_mem": 256.0}
    cols = pred.columns["reg_hgb_all"]
    for e in chosen:
        k = e["modeling_key"]
        row = pred.feature_row(e["sql_text"], [parse_plan_json(plans[k])], float(e["scale_factor"]), wm[e["configuration_name"]])
        want = feats[k]
        for c in cols:
            assert float(row[c]) == pytest.approx(float(want[c]), rel=1e-9, abs=1e-9), (k, c)
        assert math.log(float(ests[k]["est_total_cost"])) == pytest.approx(
            math.log(v1mod.estimate_scalars([parse_plan_json(plans[k])])["est_total_cost"]), rel=1e-12)


def test_predict_matches_direct_model_call(pred, root):
    ex = dataset.build_examples(root)[0]
    out = pred.predict(ex["sql"], ex["plan"], ex["scale_factor"], 4096)
    assert out["ok"]
    row = pred.feature_row(ex["sql"], [parse_plan_json(ex["plan"])], ex["scale_factor"], 4096)
    x = np.array([[row[c] for c in pred.columns["reg_hgb_all"]]], dtype="float64")
    assert out["predicted_ms"] == pytest.approx(math.exp(float(pred.models["reg_hgb_all"].predict(x)[0])))
    assert 0 <= out["prob_ge_1s"]["p"] <= 1 and out["prob_ge_1s"]["operating_point"] == 0.5
    assert not any("10" in f["code"] and f["level"] == "warn" for f in out["flags"])


def test_out_of_scope_flags_and_rejections(pred, root):
    ex = dataset.build_examples(root)[0]
    out = pred.predict(ex["sql"], ex["plan"], 10.0, 123.0)
    codes = {f["code"] for f in out["flags"]}
    assert {"scale_factor", "work_mem"} <= codes
    assert pred.predict("DELETE FROM orders", ex["plan"], 1, 4096)["ok"] is False
    bad = json.loads(json.dumps(ex["plan"]))
    bad["Plan"]["Total Cost"] = 0
    assert pred.predict(ex["sql"], bad, 1, 4096)["ok"] is False


def test_all_eight_handoff_models_are_loaded_and_documented_outputs_returned(pred, root):
    ex = dataset.build_examples(root)[0]
    out = pred.predict(ex["sql"], ex["plan"], ex["scale_factor"], 4096)
    assert len(pred.models) == 8
    assert {m["model_id"] for m in out["other_models"]} == {"reg_hgb_all", "reg_ridge_all", "reg_scale_cost_ols", "reg_cost_ols"}
    assert {c["model_id"] for c in out["classifiers"]} == {"clf_hgb_all", "clf_logistic_all", "clf_scale_cost_logistic", "clf_cost_logistic"}
    assert all(0.0 <= c["p"] <= 1.0 for c in out["classifiers"])
    # models that take ln_cost and ln_scale must match a direct call in the manifest's column order
    cost = out["est_total_cost"]
    x = np.array([[math.log(cost), math.log(ex["scale_factor"])]], dtype="float64")
    direct = math.exp(float(pred.models["reg_scale_cost_ols"].predict(x)[0]))
    assert [m["ms"] for m in out["other_models"] if m["model_id"] == "reg_scale_cost_ols"][0] == pytest.approx(direct)
    p = float(pred.models["clf_scale_cost_logistic"].predict_proba(x)[0, pred.pos_idx["clf_scale_cost_logistic"]])
    assert [c["p"] for c in out["classifiers"] if c["model_id"] == "clf_scale_cost_logistic"][0] == pytest.approx(p)


# ---- run-directory integrity (metrics provenance, environment, ambiguity) ----
import shutil as _sh


def _copy_run(tmp_path):
    root = Path(os.environ["QCP_V1_RESULTS"])
    src = next(p.parent for p in root.glob("**/handoff/handoff_manifest.json")).parent
    dst = tmp_path / "run"
    _sh.copytree(src, dst)
    return dst


@pytest.mark.skipif(not os.environ.get("QCP_V1_RESULTS"), reason="set QCP_V1_RESULTS")
def test_tampered_metrics_are_ignored_not_trusted(tmp_path):
    from qcp_demo.v1 import V1Predictor
    run = _copy_run(tmp_path)
    assert V1Predictor(run).metrics
    (run / "metrics_regression.csv").write_text((run / "metrics_regression.csv").read_text() + "\n")
    p = V1Predictor(run)
    assert p.metrics == {} and "output manifest" in p.metrics_note
    ex = dataset.build_examples(dataset.find_dataset_root(Path(DS)))[0]
    out = p.predict(ex["sql"], ex["plan"], ex["scale_factor"], 4096)
    assert out["ok"] is True
    assert out["band_90"] is None and out["band_50"] is None


@pytest.mark.skipif(not os.environ.get("QCP_V1_RESULTS"), reason="set QCP_V1_RESULTS")
def test_missing_metrics_give_no_bands(tmp_path):
    from qcp_demo.v1 import V1Predictor
    run = _copy_run(tmp_path)
    (run / "metrics_regression.csv").unlink()
    p = V1Predictor(run)
    assert p.metrics == {} and "missing" in p.metrics_note


@pytest.mark.skipif(not os.environ.get("QCP_V1_RESULTS"), reason="set QCP_V1_RESULTS")
def test_two_run_directories_are_refused(tmp_path):
    from qcp_demo.v1 import V1IntegrityError, V1Predictor
    run = _copy_run(tmp_path)
    box = tmp_path / "box"
    _sh.copytree(run, box / "a")
    _sh.copytree(run, box / "b")
    with pytest.raises(V1IntegrityError, match="exactly one"):
        V1Predictor(box)


@pytest.mark.skipif(not os.environ.get("QCP_V1_RESULTS"), reason="set QCP_V1_RESULTS")
def test_a_scikit_learn_mismatch_refuses_unless_overridden(monkeypatch):
    import sklearn
    from qcp_demo.v1 import V1IntegrityError, V1Predictor
    monkeypatch.setattr(sklearn, "__version__", "0.0.1")
    with pytest.raises(V1IntegrityError, match="refusing to load"):
        V1Predictor(Path(os.environ["QCP_V1_RESULTS"]))
    monkeypatch.setenv("QCP_ALLOW_SKLEARN_MISMATCH", "1")
    assert V1Predictor(Path(os.environ["QCP_V1_RESULTS"])).env_warning
