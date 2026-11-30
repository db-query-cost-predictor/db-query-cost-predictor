"""Read-only summaries of stored study results shown in the UI (nothing recomputed from models)."""
from __future__ import annotations

import csv
import statistics
import json
from collections import OrderedDict, defaultdict
from pathlib import Path

from . import paths

DATA = Path(__file__).resolve().parent / "resources"


def rq1_headline() -> dict:
    return json.loads((DATA / "rq1_headline.json").read_text(encoding="utf-8"))


def examples(pilot_rows: list[dict[str, str]]) -> list[dict]:
    """Custom examples plus one real TPC-H query per template (with its measured pilot runtime for comparison)."""
    out = json.loads((DATA / "examples.json").read_text(encoding="utf-8"))
    seen: dict[int, dict] = {}
    for r in pilot_rows:
        t = int(r["template_id"])
        if t not in seen:
            seen[t] = {"label": f"TPC-H Q{t:02d} (pilot, seed {r['seed']})", "sql": r["sql"].strip(),
                       "measured_ms": float(r["execution_time_median_ms"]), "template_id": t}
    return out + [seen[k] for k in sorted(seen)]


def rq2_summary() -> dict:
    with open(paths.RQ2_RESULTS, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    by_q: "OrderedDict[str, list[dict]]" = OrderedDict()
    for r in rows:
        by_q.setdefault(r["query_id"], []).append(r)
    queries = []
    for qid, cases in by_q.items():
        statuses = [c["status"] for c in cases]
        envs = {(c.get("database"), c.get("configuration")) for c in cases}
        if all(s == "MEETS_PRIMARY_CRITERION" for s in statuses) and len(cases) == 4 and len(envs) == 4:
            decision = "RECOMMENDED"
        elif any(s == "FIXTURE_REJECTED" for s in statuses):
            decision = "REJECTED (changes the answer)"
        else:
            decision = "NOT RECOMMENDED"
        speed = []
        for c in cases:
            if c["original_median_ms"] and c["rewrite_median_ms"] and float(c["rewrite_median_ms"]) > 0:
                speed.append(float(c["original_median_ms"]) / float(c["rewrite_median_ms"]))
        queries.append({
            "query_id": qid, "family": cases[0]["query_type"], "decision": decision,
            "case_statuses": dict(defaultdict(int, {s: statuses.count(s) for s in set(statuses)})),
            "median_speedup": statistics.median(speed) if speed else None,
        })
    return {
        "source": "docs/rq2/results.csv (frozen RQ2 study; 15 queries x 4 environments = 60 cases). The app only displays these recorded decisions; it never deploys SQL.",
        "recommended": sum(q["decision"] == "RECOMMENDED" for q in queries),
        "rejected": sum(q["decision"].startswith("REJECTED") for q in queries),
        "total": len(queries),
        "queries": queries,
    }
