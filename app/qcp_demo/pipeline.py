"""Gated rewrite pipeline: a rewrite is only ever shown to the user after every gate has passed.

  1. FLAG        the prediction model estimates the query at or above your threshold (otherwise NOT_FLAGGED, nothing generated)
  2. SCOPE       the original must use the eight TPC-H tables only (checked BEFORE anything is sent to the LLM provider)
  3. GENERATE    one LLM call (no retries, like the team's RQ2 protocol) with a short explanation of why it should be cheaper
  4. SAFETY      single read-only SELECT/WITH (the repository's validator)
  5. VALID       the candidate plans on the database (syntax, tables, columns) and uses only TPC-H tables
  6. SAME ROWS   exact comparison on the real data in ONE repeatable-read snapshot: same output names and PostgreSQL types, same rows
                 with duplicates and NULLs, and the same row sequence when the original has a top-level ORDER BY (qcp_demo.compare)
  7. FIXTURES    the same exact comparison on schema-valid data variants: customers without orders, NULLs in nullable columns. At least one
                 variant must actually apply, otherwise the gate is INCONCLUSIVE (never a silent pass)
  8. CHEAPER     the team's timing rule, reused unchanged (rq2_pipeline.decisions.evaluate_case): 2 warm-ups, 11 A/A pairs (noise gate;
                 evaluated first, and the run stops if it blocks), 2 warm-ups, 11 A/B pairs, order alternating; recommended only if at
                 least 9 of 11 pairs are strictly more than 10% faster
Only RECOMMENDED results expose the rewritten SQL. Every attempt is logged as lifecycle events (also failures and interruptions) with
the raw timing pairs, so the decision can be replayed. The database connection must be the restricted reader (qcp_demo.live), the run
holds an exclusive lock so other operations of this app cannot disturb the timing, and the whole run has a wall-clock budget.
Equivalence on a database is evidence, not proof; the limits are stated in every result.
"""
from __future__ import annotations

import hashlib
import time
from contextlib import ExitStack
from decimal import Decimal
from typing import Any, Callable

from . import compare as cmp
from . import paths  # noqa: F401
from .attempts import AttemptLog, LogError
from .fixtures import FixtureUnavailable, build_variants, tables_used
from .live import ISOLATION, Live, LiveBusy, LiveError
from .rewrite import RISK_BANNER, RewriteError
from query_cost_predictor.safety import SqlSafetyError, validate_read_only_sql
from rq2_pipeline.comparison import EQUIVALENT, INCONCLUSIVE, NOT_EQUIVALENT
from rq2_pipeline.decisions import CaseDecision, Gate, Outcome, Verification, evaluate_case
from rq2_pipeline.timing import PairOrder, TimingPair, expected_order, milliseconds_to_microseconds

PAIRS = 11
WARMUPS = 2
MAX_RUN_SECONDS = 900

STATUS_TEXT = {
    "RECOMMENDED": "Verified: same results, and at least 9 of 11 paired runs were more than 10% faster.",
    "NOT_FLAGGED": "The query is not predicted to be time-consuming, so no rewrite was generated.",
    "GENERATION_FAILED": "The model did not return a usable rewrite.",
    "UNSAFE": "The rewrite failed the read-only safety check and was discarded.",
    "PRECONDITION_FAILED": "The query or its rewrite is not valid here (syntax, table or column error) or is outside the supported TPC-H scope.",
    "NOT_EQUIVALENT": "The rewrite returns a different result on the real data (rows, column names or types, or required row order) and was discarded.",
    "FIXTURE_REJECTED": "The rewrite agrees on today's data but differs on a schema-valid variant (for example a customer with no orders) and was discarded.",
    "UNCHANGED": "The model found no change to make.",
    "AA_BLOCKED": "Timing is too noisy right now (the same query differed from itself by more than 10% in 9 of 11 pairs); no conclusion.",
    "INCONCLUSIVE": "A step could not complete (timeout, size cap, unsupported value type or an unavailable check); no recommendation.",
    "CONSISTENTLY_FASTER": "Faster in at least 9 of 11 pairs but not by the required 10%; not recommended.",
    "NO_CLEAR_DIFFERENCE": "No clear speed difference; not recommended.",
    "CONSISTENTLY_SLOWER": "The rewrite is slower; not recommended.",
    "DATABASE_ERROR": "The original query could not be planned on the database.",
    "BUSY": "Another timed verification is running; timing runs must not overlap. Try again when it finishes.",
    "ERROR": "An unexpected error stopped the run; no recommendation was made.",
}
LIMITS = ("Equivalence is checked exactly on one repeatable-read snapshot of this database and on schema-valid variants; that is evidence, not a proof. "
          "Timing is server execution time on this database only, with the database otherwise idle.")


def _us(ms: Decimal) -> int:
    return milliseconds_to_microseconds(ms if ms > 0 else Decimal("0.001"))


def _measure(sess, a_sql: str, b_sql: str, check: Callable[[], None]) -> list[TimingPair]:
    """A is the original; B is the form under test (the original again for A/A). Pair i runs A first when i is even."""
    pairs = []
    for i in range(PAIRS):
        order = expected_order(i)
        got: dict[str, int] = {}
        for who in (("a", "b") if order == PairOrder.A_THEN_B else ("b", "a")):
            check()
            got[who] = _us(sess.exec_ms(a_sql if who == "a" else b_sql))
        pairs.append(TimingPair(got["a"], got["b"], i, order))
    return pairs


def _verification(generation=Gate.NOT_RUN, safety=Gate.NOT_RUN, preconditions=Gate.NOT_RUN, snapshot=Gate.NOT_RUN, fixtures=Gate.NOT_RUN) -> Verification:
    return Verification(generation, safety, preconditions, snapshot, fixtures)


def _gate(status: str) -> Gate:
    return Gate.PASSED if status == EQUIVALENT else Gate.FAILED if status == NOT_EQUIVALENT else Gate.INCONCLUSIVE


def _evidence(pairs: list[TimingPair]) -> list[list[Any]]:
    return [[p.a_us, p.b_us, p.order.value] for p in pairs]


def run(sql: str, *, live: Live, suggest: Callable[..., dict[str, Any]], predict: Callable[[str, Any], dict[str, Any]],
        hints_for: Callable[[str, Any], list[dict[str, str]]], log: AttemptLog, threshold_ms: float, force: bool = False,
        work_mem_kb: int | None = 4096, model_label: str | None = None, provenance: dict[str, Any] | None = None,
        budget_s: float = MAX_RUN_SECONDS) -> dict[str, Any]:
    try:
        norm = validate_read_only_sql(sql).sql
    except SqlSafetyError as exc:
        return {"ok": False, "error": f"Rejected ({exc.reason_code}): {exc.detail}"}
    stack = ExitStack()
    try:
        stack.enter_context(live.timed_run())
    except LiveBusy:
        return {"ok": True, "status": "BUSY", "recommended": False, "flagged": False, "steps": [], "reason": STATUS_TEXT["BUSY"],
                "stats": log.stats(), "limits": LIMITS}
    try:
        return _run_locked(norm, live, suggest, predict, hints_for, log, threshold_ms, force, work_mem_kb, model_label, provenance or {}, budget_s)
    finally:
        stack.close()


def _run_locked(norm, live, suggest, predict, hints_for, log, threshold_ms, force, work_mem_kb, model_label, provenance, budget_s) -> dict[str, Any]:
    attempt_id = log.new_id()
    steps: list[dict[str, str]] = []
    rec: dict[str, Any] = {"sql_sha256": hashlib.sha256(norm.encode()).hexdigest(), "flagged": False, "forced": bool(force), "threshold_ms": threshold_ms,
                           "passed": [], "generated": False, "provenance": provenance, "work_mem_kb": work_mem_kb, "database": live.identity,
                           "isolation": ISOLATION, "protocol": {"pairs": PAIRS, "warmups": WARMUPS, "required_wins": 9, "reduction_percent": 10}}
    deadline = time.monotonic() + budget_s

    def check() -> None:
        if time.monotonic() > deadline:
            raise LiveError(f"overall time budget of {budget_s:.0f} s exceeded")

    def step(name: str, status: str, detail: str = "") -> None:
        steps.append({"name": name, "status": status, "detail": detail})
        if status == "PASSED":
            rec["passed"].append(name)

    def finish(status: str, reason: str | None = None, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        rec["status"], rec["steps"] = status, steps
        log_error = None
        try:
            log.append(attempt_id, "terminal", rec)
        except LogError as exc:
            log_error = str(exc)
        out = {"ok": True, "status": status, "recommended": status == "RECOMMENDED", "flagged": rec["flagged"], "steps": steps, "attempt_id": attempt_id,
               "reason": reason or STATUS_TEXT.get(status, status), "stats": log.stats(), "limits": LIMITS, **(extra or {})}
        if log_error:
            out["log_error"] = log_error + "; this attempt is missing from the success-rate statistics"
        return out

    try:
        log.append(attempt_id, "started", {"sql_sha256": rec["sql_sha256"], "threshold_ms": threshold_ms, "forced": bool(force)})
    except LogError as exc:
        return {"ok": False, "error": f"{exc}; nothing was run."}

    info: dict[str, Any] = {}
    try:
        # ---- 1 flag (short read-only session; no transaction is held while the LLM is called)
        with live.session(work_mem_kb, holder=True) as s:
            try:
                plan = s.plan(norm)
            except LiveError as exc:
                step("Plan the original", "FAILED", str(exc))
                return finish("DATABASE_ERROR", str(exc))
        pred = predict(norm, plan)
        ms = pred.get("predicted_ms") if pred.get("ok") else None
        rec.update({"predicted_ms": ms, "predictor": pred.get("mode"), "flagged": bool(ms is not None and ms >= threshold_ms)})
        info["predicted"] = {"original_ms": ms, "mode": pred.get("mode"), "model": model_label, "p_ge_1s": (pred.get("prob_ge_1s") or {}).get("p")}
        step("Flag by prediction", "PASSED" if rec["flagged"] else ("FORCED" if force else "SKIPPED"),
             f"predicted {ms:.1f} ms vs threshold {threshold_ms:g} ms" if ms is not None else "no estimate available")
        log.append(attempt_id, "flagged", {"flagged": rec["flagged"], "predicted_ms": ms, "predictor": pred.get("mode"), "forced": bool(force)})
        if not rec["flagged"] and not force:
            return finish("NOT_FLAGGED", extra=info)
        # ---- 2 scope of the original, before anything leaves the machine
        try:
            tables_used(norm)
        except FixtureUnavailable as exc:
            step("Scope of the original", "FAILED", str(exc))
            return finish("PRECONDITION_FAILED", f"{STATUS_TEXT['PRECONDITION_FAILED']} ({exc})", info)
        check()
        # ---- 3 generate
        try:
            cand = suggest(norm, hints_for(norm, plan), plan, ms)
        except RewriteError as exc:
            msg = str(exc)
            step("Generate a rewrite (LLM)", "FAILED", msg)
            status = "UNSAFE" if "safety check" in msg else "GENERATION_FAILED"
            rec["generated"] = status == "UNSAFE"  # the model answered, but the SQL failed the safety check
            return finish(status, msg, info)
        rec.update({"generated": True, "provider": cand["provider"], "model": cand["model"], "candidate_sql": cand["candidate_sql"],
                    "explanation": cand["explanation"], "risks": cand["risks"]})
        step("Generate a rewrite (LLM)", "PASSED", f"{cand['provider']} / {cand['model']}")
        step("Safety check", "PASSED", "single read-only statement")
        if cand["unchanged"]:
            step("Changed?", "FAILED", "the model returned the original query")
            return finish(evaluate_case(_verification(*(Gate.PASSED,) * 5), [], [], unchanged_sql=True).outcome.value, None, info)
        cand_sql = cand["candidate_sql"]
        # ---- 4-8 verification: one repeatable-read snapshot
        with live.session(work_mem_kb, holder=True) as s:
            rec["snapshot"] = s.snapshot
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
            check()
            # same rows on the real data
            try:
                sig_a, ra, ta = s.rows(norm)
                sig_b, rb, tb = s.rows(cand_sql)
            except LiveError as exc:
                step("Same rows (real data)", "INCONCLUSIVE", str(exc))
                return finish(evaluate_case(_verification(Gate.PASSED, Gate.PASSED, Gate.PASSED, Gate.INCONCLUSIVE), [], []).outcome.value, None, info)
            c = cmp.compare(norm, sig_a, ra, sig_b, rb, truncated=ta or tb)
            step("Same rows (real data)", "PASSED" if c["status"] == EQUIVALENT else ("FAILED" if c["status"] == NOT_EQUIVALENT else "INCONCLUSIVE"),
                 f"{c['rows'][0]} vs {c['rows'][1]} rows; ordering {c['ordering']}; {c['detail']}")
            if c["status"] != EQUIVALENT:
                d = evaluate_case(_verification(Gate.PASSED, Gate.PASSED, Gate.PASSED, _gate(c["status"])), [], [])
                return finish(d.outcome.value, None, info)
            # schema-valid variants
            fx_gate, fx_detail, ran = Gate.PASSED, [], 0
            try:
                variants = build_variants(norm, cand_sql, s.columns(used))
                for v in variants:
                    check()
                    if v["status"] != "APPLICABLE":
                        fx_detail.append(f"{v['name']}: not applicable ({v['note']})")
                        continue
                    fa, fra, fta = s.rows(v["original"])
                    fb, frb, ftb = s.rows(v["candidate"])
                    c2 = cmp.compare(norm, fa, fra, fb, frb, truncated=fta or ftb)
                    ran += 1
                    fx_detail.append(f"{v['name']}: {'same' if c2['status'] == EQUIVALENT else c2['status']} ({c2['rows'][0]} vs {c2['rows'][1]} rows)")
                    if c2["status"] != EQUIVALENT:
                        fx_gate = _gate(c2["status"])
                        break
                if fx_gate == Gate.PASSED and ran == 0:
                    fx_gate = Gate.INCONCLUSIVE
                    fx_detail.append("no data variant applies to this query, so its edge cases could not be checked")
            except (LiveError, FixtureUnavailable) as exc:
                fx_gate, fx_detail = Gate.INCONCLUSIVE, [str(exc)]
            step("Schema-valid variants", fx_gate.value, f"{ran} of 2 variants ran; " + "; ".join(fx_detail))
            if fx_gate != Gate.PASSED:
                d = evaluate_case(_verification(Gate.PASSED, Gate.PASSED, Gate.PASSED, Gate.PASSED, fx_gate), [], [])
                return finish(d.outcome.value, None, info)
            # ---- 8 measurably cheaper (team protocol, unchanged); the A/A noise gate is decided before any A/B timing is spent
            v_all = _verification(*(Gate.PASSED,) * 5)
            try:
                for _ in range(WARMUPS):
                    check()
                    s.exec_ms(norm)
                aa = _measure(s, norm, norm, check)
                rec["timing_evidence"] = {"aa": _evidence(aa), "ab": []}
                early = evaluate_case(v_all, aa, [])
                if early.outcome == Outcome.AA_BLOCKED:
                    step("Cheaper (11 A/A + 11 A/B pairs)", "AA_BLOCKED", f"noise check {early.timing.aa_wins}/{early.timing.aa_reverse_wins} (blocks at 9); A/B timing skipped")
                    return finish("AA_BLOCKED", early.reason, info)
                for _ in range(WARMUPS):
                    check()
                    s.exec_ms(cand_sql)
                ab = _measure(s, norm, cand_sql, check)
            except LiveError as exc:  # e.g. the 15 s statement timeout: incomplete, never imputed
                step("Cheaper (11 A/A + 11 A/B pairs)", "INCONCLUSIVE", str(exc))
                return finish("INCONCLUSIVE", str(exc), info)
            rec["timing_evidence"] = {"aa": _evidence(aa), "ab": _evidence(ab)}
            d: CaseDecision = evaluate_case(v_all, aa, ab)
            t = d.timing
            timing = {"aa_wins": t.aa_wins, "aa_reverse_wins": t.aa_reverse_wins, "strict_faster_pairs": t.strict_faster_pairs,
                      "strict_slower_pairs": t.strict_slower_pairs, "primary_wins": t.primary_wins,
                      "median_reduction_percent": float(t.median_reduction_percent) if t.median_reduction_percent is not None else None,
                      "worst_pair_ratio": float(t.worst_pair_ratio) if t.worst_pair_ratio is not None else None,
                      "pairs": [{"original_ms": p.a_us / 1000, "rewrite_ms": p.b_us / 1000} for p in ab],
                      "median_ratio": sorted(p.a_us / p.b_us for p in ab)[len(ab) // 2]}
            rec["timing"] = {k: v for k, v in timing.items() if k != "pairs"}
            step("Cheaper (11 A/A + 11 A/B pairs)", "PASSED" if d.recommended else d.outcome.value,
                 f"{t.primary_wins} of 11 pairs more than 10% faster; A/A noise check {t.aa_wins}/{t.aa_reverse_wins} (blocks at 9)")
            extra = {**info, "timing": timing, "snapshot": rec["snapshot"]}
            if d.recommended:
                extra.update({"candidate_sql": cand_sql, "explanation": cand["explanation"], "risks": cand["risks"], "banner": RISK_BANNER_VERIFIED,
                              "provider": cand["provider"], "model": cand["model"]})
                return finish("RECOMMENDED", None, extra)
            return finish(d.outcome.value, d.reason, extra)
    except LiveBusy as exc:
        return finish("BUSY", str(exc))
    except LiveError as exc:
        return finish("INCONCLUSIVE", str(exc), info)
    except Exception as exc:  # never let a flagged attempt vanish from the record
        return finish("ERROR", f"{STATUS_TEXT['ERROR']} ({type(exc).__name__})", info)


RISK_BANNER_VERIFIED = ("VERIFIED on this database's snapshot and on schema-valid variants, and at least 9 of 11 paired runs were more than 10% faster. "
                        "This is evidence, not a proof of equivalence, and it is not deployed automatically: review the rewrite before using it.")
