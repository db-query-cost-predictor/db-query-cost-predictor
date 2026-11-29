"""RQ1 -> RQ2 hand-off: the exported manifest must satisfy the pipeline's own validator (docs/rq2/CONTRACT.md)."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qcp_demo import paths  # noqa: E402
from qcp_demo.rq2_handoff import build_manifest, detect_family  # noqa: E402

EXAMPLES = json.loads((paths.REPO_ROOT / "examples" / "rq2" / "selected_queries.json").read_text())["queries"]


@pytest.mark.parametrize("q", EXAMPLES, ids=[q["family"] for q in EXAMPLES])
def test_registered_shapes_are_detected_with_the_right_parameters(q):
    fam, params = detect_family(q["sql"])
    assert fam == q["family"] and params == q["parameters"]


def test_export_is_accepted_by_the_pipeline_cli_validator(tmp_path):
    items = []
    for i, q in enumerate(EXAMPLES):
        r = build_manifest(q["sql"], flagged_by={"model_id": "reg_hgb_all", "run_id": "run-x", "predicted_ms": 1500.0, "prediction_id": "pred-test"} if i % 2 == 0 else None)
        assert r["supported"] and r["input_status"] == "SUPPORTED"
        items.append(r["manifest"]["queries"][0])
        assert r["selection"]["method"] == ("rq1" if i % 2 == 0 else "manual")
    f = tmp_path / "selected_queries.json"
    f.write_text(json.dumps({"version": "rq2-input-v1", "queries": items}))
    out = subprocess.run([sys.executable, "-m", "rq2_pipeline", "validate", "--input", str(f)], cwd=paths.REPO_ROOT, capture_output=True, text=True,
                         env={"PYTHONPATH": str(paths.SRC_DIR), "PATH": ""})
    assert out.returncode == 0, out.stdout + out.stderr


def test_unregistered_shape_is_not_exported_and_unsafe_sql_is_rejected():
    r = build_manifest("SELECT count(*) FROM orders")
    assert r["supported"] is False and "REVIEW_REQUIRED" in r["reason"]
    assert detect_family("DELETE FROM orders") is None
    # a registered shape with a changed token must not match the template
    assert detect_family(EXAMPLES[0]["sql"].replace("sum(l_extendedprice)", "sum(l_tax)")) is None


def test_recorded_evidence_matches_the_study():
    ev = {q["family"]: build_manifest(q["sql"])["evidence"] for q in EXAMPLES}
    assert ev["date_arithmetic"]["recommended"] == 3 and ev["anti_subquery"]["recommended"] == 0
    assert ev["correlated_sum"]["rejected"] == 2


def test_an_rq1_selection_needs_a_recorded_prediction_id():
    with pytest.raises(ValueError, match="prediction_id"):
        build_manifest(EXAMPLES[0]["sql"], flagged_by={"model_id": "reg_hgb_all", "run_id": "r", "predicted_ms": 5000.0})
