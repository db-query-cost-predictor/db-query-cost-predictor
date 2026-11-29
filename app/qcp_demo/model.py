"""Train, verify, load and use the demo runtime predictors.

Training data: the pilot dataset shipped in this repository
(``reference_pilot/output/query_dataset.csv``: 220 TPC-H-style queries, 22
templates x 10 seeds, scale factor 0.1, median of 3 EXPLAIN ANALYZE runs).
The v1 RQ1 hand-off models and the 4,944-case dataset are separate assets that
are NOT in the repository; this demo does not use or claim their numbers.

Two predictors are trained on ln(median runtime in ms):
  * ``sql_only``  - SQL text alone (no database needed), ExtraTrees;
  * ``sql_plan``  - SQL text + plain EXPLAIN (FORMAT JSON) estimates, GradientBoosting.
Error context comes from out-of-fold q-errors (q = max(pred/true, true/pred)).
"""
from __future__ import annotations

import csv
import hashlib
import json
import math
import platform
from datetime import datetime, timezone
from typing import Any

import joblib
import numpy as np
import sklearn
from sklearn.ensemble import ExtraTreesRegressor, GradientBoostingRegressor
from sklearn.model_selection import GroupKFold, KFold, cross_val_predict

from . import paths
from .features import (
    PLAN_COLUMNS, SQL_ONLY_COLUMNS, SQL_PLAN_COLUMNS, TPCH_TABLES, parse_plan_json, plan_features,
    sql_only_features, to_vector, unknown_relations,
)
from query_cost_predictor.safety import SqlSafetyError, validate_read_only_sql
from query_cost_predictor.sqltext import SqlLexError, literal_insensitive_fingerprint

TARGET_COLUMN = "execution_time_median_ms"
MODE_COLUMNS = {"sql_only": SQL_ONLY_COLUMNS, "sql_plan": SQL_PLAN_COLUMNS}


def _make(mode: str):
    if mode == "sql_only":
        return ExtraTreesRegressor(n_estimators=300, min_samples_leaf=2, random_state=0, n_jobs=1)
    return GradientBoostingRegressor(n_estimators=150, max_depth=2, learning_rate=0.05, random_state=0)


def sha256_file(path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_pilot_rows() -> list[dict[str, str]]:
    with open(paths.PILOT_CSV, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def plan_features_from_row(row: dict[str, str]) -> dict[str, float]:
    """Plan features from the pilot CSV columns (same definitions as ``features.plan_features``)."""
    return {
        "est_total_cost_ln": math.log(float(row["optimizer_total_cost"])),
        "est_startup_cost_ln": math.log1p(float(row["optimizer_startup_cost"])),
        "est_plan_rows_ln": math.log1p(float(row["plan_rows"])),
        **{k: float(row[k]) for k in PLAN_COLUMNS[3:]},
    }


def _qerr(pred: np.ndarray, y: np.ndarray) -> np.ndarray:
    return np.exp(np.abs(pred - y))


def _summ(q: np.ndarray) -> dict[str, float]:
    return {"median_q": float(np.median(q)), "p90_q": float(np.quantile(q, 0.9)),
            "p95_q": float(np.quantile(q, 0.95)), "n": int(len(q))}


def train() -> dict[str, Any]:
    rows = load_pilot_rows()
    y = np.log(np.array([float(r[TARGET_COLUMN]) for r in rows]))
    groups = np.array([int(r["template_id"]) for r in rows])
    feats = [{**sql_only_features(r["sql"]), **plan_features_from_row(r)} for r in rows]

    fingerprints: dict[str, int] = {}
    for r in rows:
        fingerprints.setdefault(literal_insensitive_fingerprint(r["sql"]), int(r["template_id"]))

    models, report = {}, {}
    ols_cost = None
    for mode, cols in MODE_COLUMNS.items():
        X = np.array([to_vector(f, cols) for f in feats])
        oof_random = cross_val_predict(_make(mode), X, y, cv=KFold(5, shuffle=True, random_state=1))
        oof_group = cross_val_predict(_make(mode), X, y, cv=GroupKFold(11), groups=groups)
        qr, qg = _qerr(oof_random, y), _qerr(oof_group, y)
        report[mode] = {
            "random_5fold": _summ(qr),
            "leave_template_out_11fold": _summ(qg),
            "band_known_template": {"q50": float(np.quantile(qr, .5)), "q90": float(np.quantile(qr, .9))},
            "band_new_shape": {"q50": float(np.quantile(qg, .5)), "q90": float(np.quantile(qg, .9))},
        }
        models[mode] = _make(mode).fit(X, y)
    # Constant baseline: each held-out template group is scored against the median of the *other* groups only,
    # so no held-out label influences its own prediction. The all-data median is kept for serving only.
    oof_const = np.empty_like(y)
    for tr, te in GroupKFold(11).split(y, y, groups):
        oof_const[te] = float(np.median(y[tr]))
    const = float(np.median(y))
    report["baseline_train_median"] = {
        "leave_template_out_11fold": _summ(_qerr(oof_const, y)), "median_ms": math.exp(const)}
    # Planner-cost-only baseline (ln cost -> ln ms), the pilot-scale analogue of the project's cost baseline.
    from sklearn.linear_model import LinearRegression
    Xc = np.array([[f["est_total_cost_ln"]] for f in feats])
    oof_c = cross_val_predict(LinearRegression(), Xc, y, cv=GroupKFold(11), groups=groups)
    report["baseline_cost_ols"] = {"leave_template_out_11fold": _summ(_qerr(oof_c, y))}

    bundle = {
        "models": models,
        "columns": {m: list(c) for m, c in MODE_COLUMNS.items()},
        "fingerprints": fingerprints,
        "ln_cost_range": [float(min(f["est_total_cost_ln"] for f in feats)), float(max(f["est_total_cost_ln"] for f in feats))],
        "runtime_ms_range": [float(math.exp(y.min())), float(math.exp(y.max()))],
    }
    paths.MODEL_DIR.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, paths.MODEL_FILE)
    meta = {
        "schema": "qcp-demo-model-meta-v1",
        "trained_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "training_data": "reference_pilot/output/query_dataset.csv",
        "training_data_sha256": sha256_file(paths.PILOT_CSV),
        "n_cases": len(rows), "n_templates": len(set(groups.tolist())), "scale_factor": 0.1,
        "target": "ln(execution_time_median_ms)",
        "runtime_ms_range": bundle["runtime_ms_range"],
        "ln_cost_range": bundle["ln_cost_range"],
        "versions": {"python": platform.python_version(), "scikit-learn": sklearn.__version__, "numpy": np.__version__},
        "model_file": paths.MODEL_FILE.name,
        "model_sha256": sha256_file(paths.MODEL_FILE),
        "evaluation": report,
        "caveats": [
            "Pilot data: TPC-H-style queries only, scale factor 0.1, one machine, warm cache, 220 cases.",
            "Not the RQ1 v1 hand-off models; those assets are distributed separately and are not in this repository.",
            "Out-of-fold errors are descriptive; the final models are refit on all 220 cases.",
        ],
    }
    paths.MODEL_META.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return meta


class IntegrityError(RuntimeError):
    pass


class Predictor:
    """Loads the trained bundle only after its SHA-256 matches the metadata (same discipline as the v1 hand-off)."""

    def __init__(self) -> None:
        if not paths.MODEL_META.exists() or not paths.MODEL_FILE.exists():
            raise FileNotFoundError("model not trained yet: run `python -m qcp_demo.train` from the app/ folder")
        self.meta = json.loads(paths.MODEL_META.read_text(encoding="utf-8"))
        if sha256_file(paths.MODEL_FILE) != self.meta["model_sha256"]:
            raise IntegrityError("model file SHA-256 does not match pilot_models.meta.json; refusing to load a pickle")
        self.bundle = joblib.load(paths.MODEL_FILE)
        self.lo, self.hi = self.bundle["runtime_ms_range"]
        self.cost_lo, self.cost_hi = self.bundle["ln_cost_range"]

    def predict(self, sql: str, plan_json: Any = None) -> dict[str, Any]:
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
        feats = sql_only_features(sql)

        plan_feats = None
        if plan_json is not None and str(plan_json).strip():
            try:
                plan_feats = plan_features(parse_plan_json(plan_json))
            except (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError, RecursionError, json.JSONDecodeError) as exc:
                return {"ok": False, "error": f"EXPLAIN plan not usable: {exc}. Paste the output of EXPLAIN (FORMAT JSON) <query> (plain EXPLAIN, not ANALYZE)."}
        mode = "sql_plan" if plan_feats else "sql_only"
        if plan_feats:
            feats.update(plan_feats)
            if not (self.cost_lo - 0.5 <= plan_feats["est_total_cost_ln"] <= self.cost_hi + 0.5):
                flag("warn", "cost_out_of_range", "Planner cost is outside the range seen in training (pilot SF 0.1 plans); expect extrapolation.")

        fp = literal_insensitive_fingerprint(sql)
        known = self.bundle["fingerprints"].get(fp)
        unknown = unknown_relations(sql)
        if unknown:
            flag("warn", "unknown_tables", "Tables not in the TPC-H schema: " + ", ".join(unknown) + ". The model has never seen them, so the estimate is out of scope.")
        if known is None:
            flag("info", "new_shape", "This is not one of the 22 TPC-H query shapes in the training data; the wider error band applies.")

        cols = self.bundle["columns"][mode]
        x = np.array([to_vector(feats, tuple(cols))])
        ln_ms = float(self.bundle["models"][mode].predict(x)[0])
        ms = math.exp(ln_ms)
        if not (self.lo / 2 <= ms <= self.hi * 2):
            flag("warn", "range", f"Prediction is outside the runtimes observed in training ({self.lo:.1f}-{self.hi:.1f} ms).")

        ev = self.meta["evaluation"][mode]
        band = ev["band_known_template"] if known is not None and not unknown else ev["band_new_shape"]
        scheme = "known_template" if known is not None and not unknown else "new_shape"
        flag("info", "scope", "Trained on TPC-H-style queries at scale factor 0.1 (one machine, warm cache). Other data sizes, hardware or schemas are extrapolation.")
        flag("info", "no_10s", "No 10-second classification is offered (not evaluable in v1).")

        withheld = None
        if unknown:
            withheld = ("No estimate shown: this query uses tables the model has never seen (" + ", ".join(unknown) +
                        "), so any number would be a guess about an unknown table size.")
        return {
            "ok": True,
            "mode": mode,
            "withheld_reason": withheld,
            "predicted_ms": None if withheld else ms,
            "typical_ms_note": "Typical (median-like) runtime of the query, not a worst case.",
            "band_50": None if withheld else [ms / band["q50"], ms * band["q50"]],
            "band_90": None if withheld else [ms / band["q90"], ms * band["q90"]],
            "band_scheme": scheme,
            "band_q": band,
            "known_template": known,
            "unknown_tables": unknown,
            "flags": flags,
            "tables_referenced": {t: feats[f"tbl_{t}_refs"] for t in TPCH_TABLES if feats[f"tbl_{t}_refs"]},
            "model": {"id": f"pilot_{mode}", "evaluation": ev},
        }
