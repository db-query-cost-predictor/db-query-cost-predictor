"""Append-only log of gated rewrite attempts and the success rate computed from it.

Success rate = flagged queries that received a valid, genuinely cheaper rewrite (status RECOMMENDED) / flagged queries
that went through the pipeline. Runs that were not flagged (forced by the user) are logged but excluded from the rate.
"""
from __future__ import annotations

import json
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

_LOCK = threading.Lock()


class AttemptLog:
    def __init__(self, directory: Path) -> None:
        self.path = Path(directory) / "attempts.jsonl"

    def append(self, record: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **record}
        with _LOCK, open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")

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

    def stats(self) -> dict[str, Any]:
        rows = self.read()
        flagged = [r for r in rows if r.get("flagged")]
        ok = [r for r in flagged if r.get("status") == "RECOMMENDED"]
        distinct = {r["sql_sha256"] for r in flagged}
        distinct_ok = {r["sql_sha256"] for r in ok}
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
        return {
            "funnel": funnel,
            "flagged_attempts": len(flagged), "recommended": len(ok),
            "success_rate": (len(ok) / len(flagged)) if flagged else None,
            "distinct_flagged_queries": len(distinct), "distinct_recommended": len(distinct_ok),
            "distinct_success_rate": (len(distinct_ok) / len(distinct)) if distinct else None,
            "by_status": dict(Counter(r.get("status") for r in flagged)),
            "not_flagged_runs": sum(1 for r in rows if not r.get("flagged")),
            "definition": "recommended / flagged queries run through the gated pipeline (forced runs on unflagged queries are excluded)",
            "log_file": self.path.name,
        }
