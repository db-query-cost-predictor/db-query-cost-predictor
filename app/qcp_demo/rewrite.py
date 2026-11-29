"""LLM-suggested rewrites. Suggestions only: nothing is executed or deployed here, and every result is marked UNVERIFIED.

Provider (the key is read from the environment server-side and never sent to the browser):
  * GROQ_API_KEY -> Groq, model openai/gpt-oss-120b (the provider and model used in the team's RQ2 study);
    QCP_LLM_MODEL overrides the model name.
Only the SQL text (and a short plan summary if provided) is sent to the provider.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from . import paths
from query_cost_predictor.safety import SqlSafetyError, validate_read_only_sql
from query_cost_predictor.sqltext import normalized_sql_hash

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_GROQ_MODEL = "openai/gpt-oss-120b"

RISK_BANNER = ("UNVERIFIED suggestion from a language model. It may change the answer: in the team's study 2 of 15 LLM rewrites "
               "turned NULL into 0 and were rejected only because fixtures caught it. Compare the results on your own data before using it. "
               "Nothing here is executed or deployed automatically.")


class RewriteError(RuntimeError):
    pass


def provider_status() -> dict[str, Any]:
    available = bool(os.environ.get("GROQ_API_KEY", "").strip())
    model = os.environ.get("QCP_LLM_MODEL") or DEFAULT_GROQ_MODEL
    return {"available": available, "provider": "groq" if available else None, "model": model if available else None}


def schema_text() -> str:
    p = paths.REPO_ROOT / "reference_pilot" / "sql" / "schema.sql"
    return "\n".join(l for l in p.read_text(encoding="utf-8").splitlines() if l.startswith(("CREATE TABLE", "CREATE INDEX")))


def build_messages(sql: str, hints: list[dict[str, str]], plan_summary: str | None, goal_ms: float | None) -> tuple[str, str]:
    system = (
        "You are a PostgreSQL 16 query optimisation assistant. Rewrite the user's SELECT so it returns EXACTLY the same rows "
        "(same columns, names, order of columns, row multiset, NULL handling, duplicates, and ORDER BY/LIMIT semantics) but runs faster.\n"
        "Rules: output one single read-only SELECT or WITH statement; no DDL/DML; do not add or rely on new indexes or extensions; "
        "never turn NULL into 0 (no COALESCE unless the original had it); beware NOT IN vs NOT EXISTS NULL semantics; "
        "keep literal values unchanged. If you cannot find a safe improvement, return the original SQL unchanged and say so.\n"
        "Answer ONLY with a JSON object: {\"sql\": string, \"explanation\": string, \"risks\": string}. "
        "'risks' must state any way the result could differ (or 'none identified').")
    user = ["Schema (TPC-H on PostgreSQL):", schema_text(), "", "Query to optimise:", sql.strip()]
    if hints:
        user += ["", "Automated hints (may be wrong):"] + [f"- {h['title']}: {h['detail']}" for h in hints[:6]]
    if plan_summary:
        user += ["", "Plain EXPLAIN summary:", plan_summary]
    if goal_ms:
        user += ["", f"The query is predicted to take about {goal_ms:.0f} ms."]
    return system, "\n".join(user)


def summarize_plan(plan_doc: Any, limit: int = 14) -> str | None:
    try:
        root = (plan_doc[0] if isinstance(plan_doc, list) else plan_doc)["Plan"]
    except (KeyError, TypeError, IndexError):
        return None
    lines: list[str] = []

    def walk(n: dict[str, Any], d: int) -> None:
        if len(lines) >= limit:
            return
        extra = n.get("Relation Name") or n.get("Index Name") or ""
        lines.append(f"{'  ' * d}{n.get('Node Type')} {extra} rows={n.get('Plan Rows')} cost={n.get('Total Cost')}")
        for c in n.get("Plans", []) or []:
            walk(c, d + 1)

    walk(root, 0)
    return "\n".join(lines)


def _post(url: str, headers: dict[str, str], body: dict[str, Any], opener: Callable) -> dict[str, Any]:
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={**headers, "Content-Type": "application/json", "User-Agent": "qcp-demo/1.0"})
    try:
        with opener(req, timeout=90) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RewriteError(f"LLM provider returned HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise RewriteError("Could not reach the LLM provider (network)") from None
    except ValueError:
        raise RewriteError("LLM provider returned an unreadable response") from None


def call_llm(system: str, user: str, *, opener: Callable = urllib.request.urlopen) -> tuple[str, dict[str, Any]]:
    st = provider_status()
    if not st["available"]:
        raise RewriteError("No LLM key configured. Set GROQ_API_KEY before starting the server.")
    key = os.environ["GROQ_API_KEY"].strip()
    data = _post(GROQ_URL, {"Authorization": f"Bearer {key}"},
                 {"model": st["model"], "temperature": 0.2, "max_completion_tokens": 3000,
                  "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}, opener)
    try:
        return data["choices"][0]["message"]["content"], st
    except (KeyError, IndexError, TypeError):
        raise RewriteError("Unexpected response shape from Groq") from None


def parse_candidate(text: Any) -> dict[str, str]:
    if not isinstance(text, str) or not text.strip():
        raise RewriteError("The model returned no content")
    m = re.search(r"\{.*\}", text, re.S)
    if not m:
        raise RewriteError("The model did not return JSON")
    try:
        obj = json.loads(m.group(0))
        sql, expl = obj["sql"], obj.get("explanation", "")
    except (ValueError, KeyError, TypeError):
        raise RewriteError("The model's JSON was missing the 'sql' field") from None
    if not isinstance(sql, str) or not sql.strip():
        raise RewriteError("The model returned an empty rewrite")
    return {"sql": sql.strip(), "explanation": str(expl), "risks": str(obj.get("risks", ""))}


def suggest(sql: str, hints: list[dict[str, str]], plan_doc: Any = None, predicted_ms: float | None = None,
            *, opener: Callable = urllib.request.urlopen) -> dict[str, Any]:
    system, user = build_messages(sql, hints, summarize_plan(plan_doc) if plan_doc is not None else None, predicted_ms)
    text, st = call_llm(system, user, opener=opener)
    cand = parse_candidate(text)
    try:
        safe = validate_read_only_sql(cand["sql"])
    except SqlSafetyError as exc:
        raise RewriteError(f"The suggested SQL was rejected by the safety check ({exc.reason_code}); it was discarded.") from None
    cand["sql"] = safe.sql
    unchanged = normalized_sql_hash(safe.sql) == normalized_sql_hash(sql)
    return {"ok": True, "status": "UNVERIFIED", "unchanged": unchanged, "provider": st["provider"], "model": st["model"],
            "candidate_sql": cand["sql"], "explanation": cand["explanation"], "risks": cand["risks"], "banner": RISK_BANNER}
