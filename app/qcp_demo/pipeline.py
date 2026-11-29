"""Gated rewrite pipeline: a rewrite is only ever shown to the user after every gate has passed.

  1. FLAG        the prediction model estimates the query at or above your threshold (otherwise NOT_FLAGGED, nothing generated)
  2. GENERATE    one LLM call (no retries, like the team's RQ2 protocol) with a short explanation of why it should be cheaper
  3. SAFETY      single read-only SELECT/WITH (the repository's validator)
  4. VALID       the candidate plans on the database (syntax, tables, columns) and uses only TPC-H tables
  5. SAME ROWS   identical result multiset on the real data
  6. FIXTURES    identical on schema-valid data variants: customers without orders, NULLs in nullable columns
  7. CHEAPER     the team's timing rule, reused unchanged (rq2_pipeline.decisions.evaluate_case): 2 warm-ups, 11 A/A pairs
                 (noise gate), 2 warm-ups, 11 A/B pairs, order alternating; recommended only if at least 9 of 11 pairs are
                 strictly more than 10% faster
Only RECOMMENDED results expose the rewritten SQL. Every attempt is logged and feeds the success rate.
Equivalence on a database is evidence, not proof; the limits are stated in the result.
"""
from __future__ import annotations

import hashlib
import threading
from decimal import Decimal
from typing import Any, Callable

from . import paths  # noqa: F401
from .attempts import AttemptLog
from .fixtures import FixtureUnavailable, build_variants, tables_used
from .live import Live, LiveError
from .rewrite import RISK_BANNER, RewriteError
from query_cost_predictor.safety import SqlSafetyError, validate_read_only_sql
from rq2_pipeline.decisions import CaseDecision, Gate, Outcome, Verification, evaluate_case
from rq2_pipeline.timing import PairOrder, TimingPair, expected_order, milliseconds_to_microseconds

PAIRS = 11
WARMUPS = 2
_BUSY = threading.Lock()

STATUS_TEXT = {
    "RECOMMENDED": "Verified: same results, and at least 9 of 11 paired runs were more than 10% faster.",
    "NOT_FLAGGED": "The query is not predicted to be time-consuming, so no rewrite was generated.",
    "GENERATION_FAILED": "The model did not return a usable rewrite.",
    "UNSAFE": "The rewrite failed the read-only safety check and was discarded.",
    "PRECONDITION_FAILED": "The rewrite is not valid on this database (syntax, table or column error) or uses non-TPC-H tables.",
    "NOT_EQUIVALENT": "The rewrite returns different rows on the real data and was discarded.",
    "FIXTURE_REJECTED": "The rewrite agrees on today's data but differs on a schema-valid variant (for example a customer with no orders) and was discarded.",
    "UNCHANGED": "The model found no change to make.",
    "AA_BLOCKED": "Timing is too noisy right now (the same query differed by more than 10% against itself); no conclusion.",
    "INCONCLUSIVE": "A step could not complete (timeout, size cap or an unavailable check); no recommendation.",
    "CONSISTENTLY_FASTER": "Faster in at least 9 of 11 pairs but not by the required 10%; not recommended.",
    "NO_CLEAR_DIFFERENCE": "No clear speed difference; not recommended.",
    "CONSISTENTLY_SLOWER": "The rewrite is slower; not recommended.",
    "DATABASE_ERROR": "The original query could not be planned on the database.",
    "BUSY": "Another pipeline run is in progress; timing runs must not overlap.",
}


def _us(ms: Decimal) -> int:
    return milliseconds_to_microseconds(ms if ms > 0 else Decimal("0.001"))


def _measure(sess, a_sql: str, b_sql: str) -> list[TimingPair]:
    """A is the original; B is the form under test (the original again for A/A). Pair i runs A first when i is even."""
    pairs = []
    for i in range(PAIRS):
        order = expected_order(i)
        got: dict[str, int] = {}
        for who in (("a", "b") if order == PairOrder.A_THEN_B else ("b", "a")):
            got[who] = _us(sess.exec_ms(a_sql if who == "a" else b_sql))
        pairs.append(TimingPair(got["a"], got["b"], i, order))
    return pairs


def _verification(generation=Gate.NOT_RUN, safety=Gate.NOT_RUN, preconditions=Gate.NOT_RUN, snapshot=Gate.NOT_RUN, fixtures=Gate.NOT_RUN) -> Verification:
    return Verification(generation, safety, preconditions, snapshot, fixtures)


def run(sql: str, *, live: Live, suggest: Callable[..., dict[str, Any]], predict: Callable[[str, Any], dict[str, Any]],
        hints_for: Callable[[str, Any], list[dict[str, str]]], log: AttemptLog, threshold_ms: float, force: bool = False,
        work_mem_kb: int | None = 4096, model_label: str | None = None) -> dict[str, Any]:
    if not _BUSY.acquire(blocking=False):
        return {"ok": True, "status": "BUSY", "reason": STATUS_TEXT["BUSY"], "steps": []}
    steps: list[dict[str, str]] = []
    rec: dict[str, Any] = {"flagged": False, "status": None, "threshold_ms": threshold_ms, "forced": bool(force)}

    rec["passed"] = []

    def step(name: str, status: str, detail: str = "") -> None:
        steps.append({"name": name, "status": status, "detail": detail})
        if status == "PASSED":
            rec["passed"].append(name)

    def finish(status: str, reason: str | None = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        rec["status"] = status
        log.append(rec)
        out = {"ok": True, "status": status, "recommended": status == "RECOMMENDED", "flagged": rec["flagged"], "steps": steps,
               "reason": reason or STATUS_TEXT.get(status, status), "stats": log.stats(), **(extra or {})}
        out["limits"] = ("Equivalence is checked on this database's data and on two schema-valid variants; that is evidence, not a proof. "
                         "Timing is server execution time on this database only.")
        return out

    try:
        try:
            norm = validate_read_only_sql(sql).sql
        except SqlSafetyError as exc:
            return {"ok": False, "error": f"Rejected ({exc.reason_code}): {exc.detail}"}
        rec["sql_sha256"] = hashlib.sha256(norm.encode()).hexdigest()
        with live.session(work_mem_kb) as s:
            # ---- 1 flag
            try:
                plan = s.plan(norm)
            except LiveError as exc:
                step("Plan the original", "FAILED", str(exc))
                return finish("DATABASE_ERROR", str(exc))
            pred = predict(norm, plan)
            ms = pred.get("predicted_ms") if pred.get("ok") else None
            rec["predicted_ms"], rec["predictor"] = ms, pred.get("mode")
            rec["flagged"] = bool(ms is not None and ms >= threshold_ms)
            info = {"predicted": {"original_ms": ms, "mode": pred.get("mode"), "model": model_label,
                                  "p_ge_1s": (pred.get("prob_ge_1s") or {}).get("p")}}
            step("Flag by prediction", "PASSED" if rec["flagged"] else ("SKIPPED" if not force else "FORCED"),
                 f"predicted {ms:.1f} ms vs threshold {threshold_ms:g} ms" if ms is not None else "no estimate available")
            if not rec["flagged"] and not force:
                return finish("NOT_FLAGGED", extra=info)
            if ms is None and not force:
                return finish("NOT_FLAGGED", extra=info)
            # ---- 2 generate
            try:
                cand = suggest(norm, hints_for(norm, plan), plan, ms)
            except RewriteError as exc:
                msg = str(exc)
                step("Generate a rewrite (LLM)", "FAILED", msg)
                status = "UNSAFE" if "safety check" in msg else "GENERATION_FAILED"
                rec["generated"] = status == "UNSAFE"  # the model answered, but the SQL failed the safety check
                return finish(status, msg, info)
            rec["generated"] = True
            rec.update({"provider": cand["provider"], "model": cand["model"], "candidate_sql": cand["candidate_sql"],
                        "explanation": cand["explanation"], "risks": cand["risks"]})
            step("Generate a rewrite (LLM)", "PASSED", f"{cand['provider']} / {cand['model']}")
            step("Safety check", "PASSED", "single read-only statement")
            if cand["unchanged"]:
                step("Changed?", "FAILED", "the model returned the original query")
                v = _verification(Gate.PASSED, Gate.PASSED, Gate.PASSED, Gate.PASSED, Gate.PASSED)
                d = evaluate_case(v, [], [], unchanged_sql=True)
                return finish(d.outcome.value, None, info)
            cand_sql = cand["candidate_sql"]
            # ---- 4 valid on this database
            try:
                cand_plan = s.plan(cand_sql)
                used = tables_used(norm, cand_sql)
            except (LiveError, FixtureUnavailable) as exc:
                step("Valid on this database", "FAILED", str(exc))
                d = evaluate_case(_verification(Gate.PASSED, Gate.PASSED, Gate.FAILED), [], [])
                return finish(d.outcome.value, f"{STATUS_TEXT['PRECONDITION_FAILED']} ({exc})", info)
            step("Valid on this database", "PASSED", "plans successfully; TPC-H tables only")
            try:
                cp = predict(cand_sql, cand_plan)
                info["predicted"]["rewrite_ms"] = cp.get("predicted_ms") if cp.get("ok") else None
            except Exception:  # prediction of the rewrite is informational only
                info["predicted"]["rewrite_ms"] = None
            # ---- 5 same rows on real data
            try:
                ca, ra = s.rows(norm)
                cb, rb = s.rows(cand_sql)
            except LiveError as exc:
                step("Same rows (real data)", "INCONCLUSIVE", str(exc))
                d = evaluate_case(_verification(Gate.PASSED, Gate.PASSED, Gate.PASSED, Gate.INCONCLUSIVE), [], [])
                return finish(d.outcome.value, None, info)
            if len(ra) > 200_000 or len(rb) > 200_000:
                step("Same rows (real data)", "INCONCLUSIVE", "result larger than the comparison cap")
                d = evaluate_case(_verification(Gate.PASSED, Gate.PASSED, Gate.PASSED, Gate.INCONCLUSIVE), [], [])
                return finish(d.outcome.value, None, info)
            same = [c.lower() for c in ca] == [c.lower() for c in cb] and s.multiset(ra) == s.multiset(rb)
            step("Same rows (real data)", "PASSED" if same else "FAILED", f"{len(ra)} vs {len(rb)} rows")
            if not same:
                d = evaluate_case(_verification(Gate.PASSED, Gate.PASSED, Gate.PASSED, Gate.FAILED), [], [])
                return finish(d.outcome.value, None, info)
            # ---- 6 fixtures
            fx_gate, fx_detail = Gate.PASSED, []
            try:
                variants = build_variants(norm, cand_sql, s.columns(used))
                for v in variants:
                    if v["original"] is None:
                        fx_detail.append(f"{v['name']}: {v['note']}")
                        continue
                    fa, fra = s.rows(v["original"])
                    fb, frb = s.rows(v["candidate"])
                    if len(fra) > 200_000 or len(frb) > 200_000:
                        fx_gate = Gate.INCONCLUSIVE
                        fx_detail.append(f"{v['name']}: too large to compare")
                        break
                    ok = [c.lower() for c in fa] == [c.lower() for c in fb] and s.multiset(fra) == s.multiset(frb)
                    fx_detail.append(f"{v['name']}: {'same' if ok else 'DIFFERENT'} ({len(fra)} vs {len(frb)} rows)")
                    if not ok:
                        fx_gate = Gate.FAILED
                        break
            except (LiveError, FixtureUnavailable) as exc:
                fx_gate, fx_detail = Gate.INCONCLUSIVE, [str(exc)]
            step("Schema-valid variants", fx_gate.value, "; ".join(fx_detail))
            if fx_gate != Gate.PASSED:
                d = evaluate_case(_verification(Gate.PASSED, Gate.PASSED, Gate.PASSED, Gate.PASSED, fx_gate), [], [])
                return finish(d.outcome.value, None, info)
            # ---- 7 measurably cheaper (team protocol, unchanged)
            try:
                for _ in range(WARMUPS):
                    s.exec_ms(norm)
                aa = _measure(s, norm, norm)
                for _ in range(WARMUPS):
                    s.exec_ms(cand_sql)
                ab = _measure(s, norm, cand_sql)
            except LiveError as exc:  # e.g. the 15 s statement timeout: incomplete, never imputed
                step("Cheaper (11 A/A + 11 A/B pairs)", "INCONCLUSIVE", str(exc))
                return finish("INCONCLUSIVE", str(exc), info)
            d: CaseDecision = evaluate_case(_verification(*(Gate.PASSED,) * 5), aa, ab)
            t = d.timing
            timing = {"aa_wins": t.aa_wins, "aa_reverse_wins": t.aa_reverse_wins, "strict_faster_pairs": t.strict_faster_pairs,
                      "strict_slower_pairs": t.strict_slower_pairs, "primary_wins": t.primary_wins,
                      "median_reduction_percent": float(t.median_reduction_percent) if t.median_reduction_percent is not None else None,
                      "worst_pair_ratio": float(t.worst_pair_ratio) if t.worst_pair_ratio is not None else None,
                      "pairs": [{"original_ms": p.a_us / 1000, "rewrite_ms": p.b_us / 1000} for p in ab],
                      "median_ratio": sorted(p.a_us / p.b_us for p in ab)[len(ab) // 2]}
            rec.update({"timing": {k: v for k, v in timing.items() if k != "pairs"}})
            step("Cheaper (11 A/A + 11 A/B pairs)", "PASSED" if d.recommended else d.outcome.value,
                 f"{t.primary_wins} of 11 pairs more than 10% faster; A/A noise check {t.aa_wins}/{t.aa_reverse_wins} (blocks at 9)")
            extra = {**info, "timing": timing}
            if d.recommended:
                extra.update({"candidate_sql": cand_sql, "explanation": cand["explanation"], "risks": cand["risks"], "banner": RISK_BANNER,
                              "provider": cand["provider"], "model": cand["model"]})
                return finish("RECOMMENDED", None, extra)
            return finish(d.outcome.value, d.reason, extra)
    finally:
        _BUSY.release()
