"""Read-only access to the expanded-v1 dataset ZIP contents (examples and the parity test)."""
from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Iterable


def find_dataset_root(root: Path) -> Path:
    root = Path(root)
    for cand in [root, *sorted(root.glob("*"))]:
        if (cand / "derived" / "features.csv").exists() and (cand / "manifest").exists():
            return cand
    raise FileNotFoundError(f"no derived/features.csv + manifest/ under {root}")


def load_entries(root: Path) -> list[dict[str, Any]]:
    mf = next((root / "manifest").glob("manifest_*.json"))
    return json.loads(mf.read_text(encoding="utf-8"))["entries"]


def load_csv(path: Path) -> dict[str, dict[str, str]]:
    with open(path, encoding="utf-8", newline="") as fh:
        return {r["modeling_key"]: r for r in csv.DictReader(fh)}


def load_plans(root: Path, keys: Iterable[str]) -> dict[str, Any]:
    """plain-EXPLAIN plan_json per modeling key, from the raw estimate records."""
    want, found = set(keys), {}
    for f in sorted((root / "raw").glob("*/*.jsonl")):
        if len(found) == len(want):
            break
        with open(f, encoding="utf-8") as fh:
            for line in fh:
                if '"record_type":"estimate"' not in line:
                    continue
                p = json.loads(line)["payload"]
                if p["modeling_key"] in want:
                    found[p["modeling_key"]] = p["plan_json"]
    return found


def build_examples(root: Path, max_examples: int = 80) -> list[dict[str, Any]]:
    """One development case per query family (first by execution order), with its stored plan and measured median."""
    entries = [e for e in load_entries(root) if e["split_role"] == "development"]
    entries.sort(key=lambda e: int(e["execution_order"]))
    seen, chosen = set(), []
    for e in entries:
        if e["family"] not in seen:
            seen.add(e["family"])
            chosen.append(e)
    chosen = chosen[:max_examples]
    labels = load_csv(root / "derived" / "labels.csv")
    plans = load_plans(root, [e["modeling_key"] for e in chosen])
    out = []
    for e in chosen:
        k = e["modeling_key"]
        if k not in plans or labels[k]["status"] != "complete":
            continue
        cfg = e["session_settings"] if isinstance(e["session_settings"], dict) else {}
        out.append({"label": f"{e['family']} · SF {float(e['scale_factor']):g} · {e['configuration_name']}",
                    "sql": e["sql_text"], "plan": plans[k], "scale_factor": float(e["scale_factor"]),
                    "configuration": e["configuration_name"], "measured_ms": float(labels[k]["median_ms"]),
                    "modeling_key": k, "component": e["component"]})
    return out
