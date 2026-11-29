"""Locations and import setup shared by the demo modules."""
from __future__ import annotations

import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = APP_DIR.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:  # use the repo's own sqltext/safety helpers without installing it
    sys.path.insert(0, str(SRC_DIR))

PILOT_CSV = REPO_ROOT / "reference_pilot" / "output" / "query_dataset.csv"
PILOT_RUNS = REPO_ROOT / "reference_pilot" / "output" / "query_runs.jsonl"
RQ2_RESULTS = REPO_ROOT / "docs" / "rq2" / "results.csv"
MODEL_DIR = APP_DIR / "models"
MODEL_FILE = MODEL_DIR / "pilot_models.joblib"
MODEL_META = MODEL_DIR / "pilot_models.meta.json"
STATIC_DIR = APP_DIR / "qcp_demo" / "static"
