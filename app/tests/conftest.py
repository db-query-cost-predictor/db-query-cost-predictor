"""The small fallback model is generated (and git-ignored): train it once if it is missing."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from qcp_demo import paths  # noqa: E402


def pytest_sessionstart(session):
    if not (paths.MODEL_FILE.exists() and paths.MODEL_META.exists()):
        from qcp_demo.model import train
        train()
