"""Append-only, lifecycle-aware log of gated rewrite attempts, and the success rate / funnel computed from it.

Every attempt gets an id and is logged as events BEFORE and AFTER the work, so a crash or interruption cannot make a failed attempt disappear:
  started  -> flagged -> terminal
An attempt that was flagged but never reached a terminal event is reported as INTERRUPTED and stays in the denominator.
The terminal record keeps the raw timing pairs (A/A and A/B, integer microseconds), the protocol constants, the database identity and snapshot, and the
model identity, so the timing decision can be recomputed from the log with the RQ2 decision engine (see replay_decision).

Success rate = flagged attempts that ended RECOMMENDED / flagged attempts. Runs the user forced on unflagged queries are logged but excluded.
Runs are also broken down by the predictor that flagged them (v1 model vs the small fallback), because they are not the same evidence.
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()


class LogError(RuntimeError):
    pass


class AttemptLog:
    def __init__(self, directory: Path) -> None:
        self.path = Path(directory) / "attempts.jsonl"

    @staticmethod
    def new_id() -> str:
        return uuid.uuid4().hex

    def append(self, attempt_id: str, event: str, data: dict[str, Any] | None = None) -> None:
        rec = {"attempt_id": attempt_id, "event": event, "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **(data or {})}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with _LOCK, open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
                fh.flush()
        except OSError as exc:
            raise LogError(f"cannot write the attempt log ({exc.__class__.__name__})") from exc

    def read(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:
                continue  # a torn last line never breaks reporting
        return out

    def attempts(self) -> dict[str, dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = defaultdict(dict)
        for r in self.read():
            aid = r.get("attempt_id")
            if not aid:
                continue
            merged[aid].update({k: v for k, v in r.items() if k != "event"})
            merged[aid].setdefault("events", []).append(r.get("event"))
        for rec in merged.values():
            if "terminal" not in rec["events"]:
                rec["status"] = "INTERRUPTED" if rec.get("flagged") else None
        return dict(merged)

    def stats(self) -> dict[str, Any]:
        recs = list(self.attempts().values())
        flagged = [r for r in recs if r.get("flagged")]
        ok = [r for r in flagged if r.get("status") == "RECOMMENDED"]
        distinct = {r.get("sql_sha256") for r in flagged}
        distinct_ok = {r.get("sql_sha256") for r in ok}

        def reached(name: str) -> int:
            return sum(1 for r in flagged if name in r.get("passed", []))
        funnel = [
            {"stage": "Flagged as slow", "count": len(flagged)},
            {"stage": "Rewrite generated", "count": sum(1 for r in flagged if r.get("generated"))},
            {"stage": "Valid read-only SQL", "count": reached("Safety check")},
            {"stage": "Valid on the database", "count": reached("Valid on this database")},
            {"stage": "Same rows on real data", "count": reached("Same rows (real data)")},
            {"stage": "Same rows on schema-valid variants", "count": reached("Schema-valid variants")},
            {"stage": "Measurably faster (accepted)", "count": len(ok)},
        ]
        by_pred: dict[str, dict[str, int]] = defaultdict(lambda: {"flagged": 0, "recommended": 0})
        for r in flagged:
            k = r.get("predictor") or "unknown"
            by_pred[k]["flagged"] += 1
            by_pred[k]["recommended"] += r.get("status") == "RECOMMENDED"
        return {
            "funnel": funnel,
            "flagged_attempts": len(flagged), "recommended": len(ok),
            "success_rate": (len(ok) / len(flagged)) if flagged else None,
            "distinct_flagged_queries": len(distinct), "distinct_recommended": len(distinct_ok),
            "distinct_success_rate": (len(distinct_ok) / len(distinct)) if distinct else None,
            "by_status": dict(Counter(r.get("status") for r in flagged)),
            "interrupted": sum(1 for r in flagged if r.get("status") == "INTERRUPTED"),
            "by_predictor": dict(by_pred),
            "not_flagged_runs": sum(1 for r in recs if not r.get("flagged") and "terminal" in r["events"]),
            "definition": "recommended / flagged attempts, including failed and interrupted ones (forced runs on unflagged queries are excluded)",
            "log_file": self.path.name,
        }


def replay_decision(record: dict[str, Any]):
    """Recompute the timing decision of a RECOMMENDED/timed attempt from its logged raw pairs with the RQ2 decision engine."""
    from rq2_pipeline.decisions import Gate, Verification, evaluate_case
    from rq2_pipeline.timing import PairOrder, TimingPair

    def pairs(rows):
        return [TimingPair(int(a), int(b), i, PairOrder(o)) for i, (a, b, o) in enumerate(rows)]
    ev = record["timing_evidence"]
    return evaluate_case(Verification(*(Gate.PASSED,) * 5), pairs(ev["aa"]), pairs(ev["ab"]))
