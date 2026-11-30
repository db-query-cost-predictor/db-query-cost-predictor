"""Integration of the RQ1 v1 hand-off models (reg_hgb_all and friends).

Follows docs/team_handoff.md "Model input/output contract":
  * handoff_manifest.json is checked against its recorded SHA-256, then every model file against the manifest,
    BEFORE any pickle is loaded;
  * the 69 inputs are built from the SQL text (sql_* features), a plain-EXPLAIN plan (est_* features), the scale
    factor and work_mem in kB, ordered exactly as the manifest's ``ordered_columns``;
  * regression output is exp(ln ms) with no smearing correction (typical, median-like runtime);
  * the probability is P(median runtime >= 1 s) with the fixed 0.5 operating point, shown as predeclared/untuned;
  * no 10 s flag is offered.
Error context is read from the saved out-of-fold metrics file (metrics_regression.csv), never recomputed.
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import warnings
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import sklearn

from . import paths  # noqa: F401  (sets sys.path)
from .features import parse_plan_json, unknown_relations
from query_cost_predictor.plans import estimate_features, estimate_scalars
from query_cost_predictor.safety import SqlSafetyError, validate_read_only_sql
from query_cost_predictor.sqltext import SqlLexError, sql_structure_features

EXPECTED_MANIFEST_SHA256 = "a18200fbdd672f4d16e4c4c0697ef503ce9c5d2b94ba1d17b6a85ea8fc88859d"  # docs/team_handoff.md
TRAIN_SCALE_FACTORS = (0.1, 1.0)
TRAIN_WORK_MEM_KB = (4096.0, 256.0)
OBSERVED_MS_RANGE = (0.011, 6906.413)  # docs/team_handoff.md "Scope to enforce or flag"
USED_MODELS = ("reg_cost_ols", "reg_scale_cost_ols", "reg_ridge_all", "reg_hgb_all",
               "clf_cost_logistic", "clf_scale_cost_logistic", "clf_logistic_all", "clf_hgb_all")  # all 8 hand-off models
REG_LABELS = {"reg_hgb_all": "HistGradientBoosting, 69 features (lowest median q-error)", "reg_ridge_all": "Ridge, 69 features",
              "reg_scale_cost_ols": "Planner cost + scale factor (linear)", "reg_cost_ols": "Planner cost only (ln cost, linear)"}
CLF_LABELS = {"clf_hgb_all": "HistGradientBoosting, 69 features (headline)", "clf_logistic_all": "Logistic, 69 features",
              "clf_scale_cost_logistic": "Logistic: planner cost + scale factor", "clf_cost_logistic": "Logistic: planner cost only"}
PROB_NOTE = ("Probability that the median runtime is at least 1 second. Positive label = 1. The 0.5 operating point is "
             "predeclared, untuned, not a recommended production threshold.")


class V1IntegrityError(RuntimeError):
    pass


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def find_handoff_dir(root: Path) -> Path:
    """Accept a run directory, an extracted results ZIP root, or the handoff folder itself."""
    root = Path(root)
    hits = [root] if (root / "handoff_manifest.json").exists() else sorted(root.glob("**/handoff/handoff_manifest.json"))
    if not hits:
        raise FileNotFoundError(f"no handoff/handoff_manifest.json under {root}")
    if len(hits) > 1:
        raise V1IntegrityError(f"{len(hits)} handoff manifests found under {root}; point QCP_V1_RESULTS at exactly one run directory")
    return hits[0] if hits[0].is_dir() else hits[0].parent


class V1Predictor:
    def __init__(self, results_dir: Path) -> None:
        self.handoff = find_handoff_dir(Path(results_dir))
        self.run_dir = self.handoff.parent
        mpath = self.handoff / "handoff_manifest.json"
        if sha256_file(mpath) != EXPECTED_MANIFEST_SHA256:
            raise V1IntegrityError("handoff_manifest.json SHA-256 differs from the value recorded in docs/team_handoff.md; refusing to load models")
        self.manifest = json.loads(mpath.read_text(encoding="utf-8"))
        specs = {m["model_id"]: m for m in self.manifest["models"]}
        for mid, spec in specs.items():  # verify every file before loading any
            f = self.run_dir / spec["file"]
            if not f.exists() or sha256_file(f) != spec["sha256"]:
                raise V1IntegrityError(f"{mid}: file missing or SHA-256 does not match the manifest; refusing to load")
        self.hash_checked = len(specs)
        want = self.manifest["dependency_versions"]["scikit-learn"]
        self.env_warning = None
        if sklearn.__version__ != want:
            msg = f"scikit-learn {sklearn.__version__} installed, models were saved with {want}"
            if os.environ.get("QCP_ALLOW_SKLEARN_MISMATCH") != "1":
                raise V1IntegrityError(msg + "; refusing to load (install the pinned version, or set QCP_ALLOW_SKLEARN_MISMATCH=1 to accept possibly different results)")
            self.env_warning = msg + "; loaded by explicit override, results may differ"
        self.columns = {mid: list(specs[mid]["inputs"]["ordered_columns"]) for mid in USED_MODELS}
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.models = {mid: joblib.load(self.run_dir / specs[mid]["file"]) for mid in USED_MODELS}
        self.pos_idx = {mid: list(self.models[mid].classes_).index(1) for mid in CLF_LABELS}  # positive label = 1 (manifest mapping)
        self.metrics = self._read_metrics()

    def _read_metrics(self) -> dict[str, dict[str, Any]]:
        """Pooled (unstratified) out-of-fold, fold_group metrics from the saved results file."""
        out: dict[str, dict[str, Any]] = {}
        p = self.run_dir / "metrics_regression.csv"
        self.metrics_note = None
        if not p.exists():
            self.metrics_note = "metrics_regression.csv is missing: no error bands are shown"
            return out
        try:
            recorded = json.loads((self.run_dir / "output_manifest.json").read_text(encoding="utf-8"))["files"][p.name]
        except (OSError, ValueError, KeyError, TypeError):
            recorded = None
        if recorded != sha256_file(p):
            self.metrics_note = "metrics_regression.csv does not match the run's output manifest: no error bands are shown"
            return out
        with open(p, encoding="utf-8", newline="") as fh:
            for r in csv.DictReader(fh):
                if r["value"] and not r["stratum_column"] and r["fold_scheme"] == "fold_group" and r["scope"] == "pooled_out_of_fold" and r["metric"] in ("median_qerror", "p90_qerror", "p95_qerror"):
                    out.setdefault(r["model_id"], {})[r["metric"]] = {
                        "value": float(r["value"]),
                        "lo": float(r["ci_lower"]) if r["ci_lower"] else None, "hi": float(r["ci_upper"]) if r["ci_upper"] else None}
        return out

    def info(self) -> dict[str, Any]:
        return {"loaded": True, "run_id": self.manifest["run_id"], "label": self.manifest["label"], "fit_rows": self.manifest["fit_rows"],
                "models_hash_verified": self.hash_checked, "manifest_sha256": EXPECTED_MANIFEST_SHA256,
                "sklearn": sklearn.__version__, "env_warning": self.env_warning, "metrics_note": self.metrics_note, "metrics": self.metrics}

    # ------------------------------------------------------------------ features
    def feature_row(self, sql: str, plan: Any, scale_factor: float, work_mem_kb: float) -> dict[str, float]:
        row = dict(sql_structure_features(sql))
        row.update(estimate_features(plan))
        row["snap_scale_factor"] = float(scale_factor)
        row["cfg_work_mem_kb"] = float(work_mem_kb)
        return row

    def _vector(self, model_id: str, row: dict[str, float], ln_cost: float) -> np.ndarray:
        vals = []
        for c in self.columns[model_id]:
            if c == "ln_cost":      # ln(est_total_cost), NOT est_total_cost_log (= log1p)
                vals.append(ln_cost)
            elif c == "ln_scale":   # natural log of snap_scale_factor (> 0)
                vals.append(math.log(row["snap_scale_factor"]))
            elif c in row:
                vals.append(row[c])
            else:
                raise ValueError(f"missing feature column: {c}")
        x = np.array([vals], dtype="float64")
        if not np.isfinite(x).all():
            raise ValueError("non-finite feature value")
        return x

    def predict(self, sql: str, plan_json: Any, scale_factor: float, work_mem_kb: float) -> dict[str, Any]:
        flags: list[dict[str, str]] = []

        def flag(level: str, code: str, msg: str) -> None:
            flags.append({"level": level, "code": code, "message": msg})

        try:
            safe = validate_read_only_sql(sql)
        except SqlSafetyError as exc:
            return {"ok": False, "error": f"Rejected ({exc.reason_code}): {exc.detail}. Only a single read-only SELECT/WITH query is accepted; nothing is executed."}
        except SqlLexError as exc:
            return {"ok": False, "error": f"Could not tokenize SQL: {exc}"}
        sql = safe.sql
        try:
            doc = parse_plan_json(plan_json)
            scalars = estimate_scalars(doc if isinstance(plan_json, dict) else [doc])
            if not (math.isfinite(scalars["est_total_cost"]) and scalars["est_total_cost"] > 0):
                raise ValueError("plan Total Cost must be a finite number > 0")
            scale_factor, work_mem_kb = float(scale_factor), float(work_mem_kb)
            if not (scale_factor > 0 and work_mem_kb > 0 and math.isfinite(scale_factor) and math.isfinite(work_mem_kb)):
                raise ValueError("scale factor and work_mem must be positive numbers")
            row = self.feature_row(sql, [doc], scale_factor, work_mem_kb)
            ln_cost = math.log(scalars["est_total_cost"])
            preds = {mid: float(self.models[mid].predict(self._vector(mid, row, ln_cost))[0]) for mid in REG_LABELS}
            probs = {mid: float(self.models[mid].predict_proba(self._vector(mid, row, ln_cost))[0, self.pos_idx[mid]]) for mid in CLF_LABELS}
            if not (all(math.isfinite(v) for v in preds.values()) and all(math.isfinite(v) for v in probs.values())):
                raise ValueError("the model produced a non-finite value; the input is outside what it can handle")
            prob = probs["clf_hgb_all"]
        except (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError, RecursionError, json.JSONDecodeError) as exc:
            return {"ok": False, "error": f"Input not usable: {exc}. Paste the output of EXPLAIN (FORMAT JSON) <query> (plain EXPLAIN, not ANALYZE)."}

        if any(k.startswith("Actual") or k == "Execution Time" for k in json.dumps(doc)[:200000].replace('"', " ").split()):
            flag("info", "analyze_plan", "The pasted plan contains ANALYZE data; only planner estimates are used.")
        if scale_factor not in TRAIN_SCALE_FACTORS:
            flag("warn", "scale_factor", f"Scale factor {scale_factor:g} was not in training (0.1 and 1 only); extrapolation.")
        if work_mem_kb not in TRAIN_WORK_MEM_KB:
            flag("warn", "work_mem", f"work_mem {work_mem_kb:g} kB was not in training (4096 or 256 kB); extrapolation.")
        unknown = unknown_relations(sql)
        if unknown:
            flag("warn", "unknown_tables", "Tables not in the TPC-H schema: " + ", ".join(unknown) + ". The v1 models were trained on the TPC-H schema only; treat as out of scope.")
        ms = {mid: math.exp(v) for mid, v in preds.items()}
        main = ms["reg_hgb_all"]
        if not (OBSERVED_MS_RANGE[0] <= main <= OBSERVED_MS_RANGE[1]):
            flag("warn", "range", f"Predicted runtime is outside the observed training range ({OBSERVED_MS_RANGE[0]}-{OBSERVED_MS_RANGE[1]} ms); unsupported.")
        flag("info", "scope", "Trained on PostgreSQL 16.15, TPC-H schema, scale factors 0.1 and 1, work_mem 4 MB or 256 kB, jit off, warm cache, one Windows laptop. Anything else is extrapolation.")
        flag("info", "plan_conditions", "The plan must come from plain EXPLAIN with the same schema and statistics, the chosen work_mem, and jit off.")
        flag("info", "no_10s", "No 10-second flag is offered (not evaluable in v1).")

        mq = self.metrics.get("reg_hgb_all", {})
        q50 = mq.get("median_qerror", {}).get("value")
        q90 = mq.get("p90_qerror", {}).get("value")
        return {
            "band_50": [main / q50, main * q50] if q50 else None,
            "band_90": [main / q90, main * q90] if q90 else None,
            "band_scheme": "v1_grouped_cv",
            "ok": True, "mode": "v1",
            "predicted_ms": main,
            "typical_ms_note": "Typical (median-like) runtime, exp(prediction) with no smearing correction; not a mean or worst case.",
            "other_models": [{"model_id": m, "label": REG_LABELS[m], "ms": ms[m],
                              "median_q": self.metrics.get(m, {}).get("median_qerror", {}).get("value"),
                              "p95_q": self.metrics.get(m, {}).get("p95_qerror", {}).get("value")} for m in REG_LABELS],
            "error_context": {"scheme": "RQ1 v1 out-of-fold, fold_group (whole semantic groups held out), 4,784 development cases",
                              "median_q": mq.get("median_qerror"), "p90_q": mq.get("p90_qerror"), "p95_q": mq.get("p95_qerror")},
            "classifiers": [{"model_id": m, "label": CLF_LABELS[m], "p": probs[m], "label_at_0_5": 1 if probs[m] >= 0.5 else 0} for m in CLF_LABELS],
            "prob_ge_1s": {"p": prob, "label_at_0_5": 1 if prob >= 0.5 else 0, "operating_point": 0.5, "note": PROB_NOTE,
                           "caveat": "All positives in the training data are at scale factor 1; there are none at 0.1. The probability is not calibrated; treat it as a screening score, not a risk percentage."},
            "est_total_cost": scalars["est_total_cost"],
            "unknown_tables": unknown,
            "flags": flags,
        }
