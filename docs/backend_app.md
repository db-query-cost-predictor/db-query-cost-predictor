# Backend application (`app/`)

Owner: Backend/reporting. This page maps the backend deliverables in [team_handoff.md](team_handoff.md#backend-reporting-owner) and the
project plan to what `app/` implements, and to the test that evidences each item. Setup and options are in [app/README.md](../app/README.md).

## What it provides

| Surface | What it does |
|---|---|
| Browser UI (`python -m qcp_demo.server`) | Type or paste a query; typical runtime with error band, P(>= 1 s) at the fixed 0.5 point, scope warnings, hints, gated rewrite, RQ2 hand-off. |
| **Advisory API** (`python -m qcp_demo.api`, FastAPI) | `POST /advise`: accepts one read-only SQL statement, calls **plain `EXPLAIN`**, returns an estimate with a warning, and optionally calls the rewrite verifier. `GET /health`, `GET /rewrite/stats`, OpenAPI docs at `/docs`; token-protected, default port 8001. |
| Library (`qcp_demo.v1`, `.advisory`, `.pipeline`, `.rq2_handoff`) | The same logic without a web framework. |

## Acceptance (team_handoff.md, Backend/reporting owner)

| Task | Accept when | Implementation | Evidence |
|---|---|---|---|
| **Integration** | Models load only after SHA-256 checks against `handoff_manifest.json`; the 69 inputs follow the contract; documented outputs and units | `qcp_demo/v1.py` verifies the manifest hash, then every model file, before any `joblib.load`; all eight models are loaded; inputs follow each model's `ordered_columns` (`ln_cost`, `ln_scale` included); `exp(ln ms)` with no smearing; positive class read from `classes_` | `tests/test_v1.py::test_hashes_verified_and_tamper_refused`, `::test_all_eight_handoff_models_are_loaded_and_documented_outputs_returned` |
| Feature parity | >= 50 development keys covering every component, both scale factors and both configurations: features from manifest SQL + stored plain-`EXPLAIN` plan equal `features.csv`; `ln(est_total_cost)` equals `estimates.csv` | `qcp_demo/dataset.py` rebuilds features from the stored plans | `tests/test_v1.py::test_feature_parity_at_least_50_cases` (4 keys per component/scale/config cell) |
| **Live prediction** (optional) | Plain `EXPLAIN`, never `ANALYZE`, with the case's `work_mem` and jit off | `qcp_demo/live.py` (`Session.plan`: `SET LOCAL work_mem`, `jit = off`, READ ONLY, rolled back) | `tests/test_advisory.py::test_estimate_uses_plain_explain_and_never_executes` |
| **Presentation** | Typical runtime with error context; probability at the 0.5 point labelled "predeclared, untuned, not a recommended production threshold"; out-of-scope inputs flagged; no 10 s flag | `qcp_demo/v1.py`, `qcp_demo/advisory.py` | `tests/test_v1.py`, `tests/test_advisory.py` |
| **Reporting deliverables** | Every performance figure comes from the saved held-out results; none computed from the hand-off models on development rows | Error bands and the RQ1 tab are read from the saved `metrics_regression.csv`; the app computes no accuracy from the models | `tests/test_v1.py::test_saved_metrics_match_documented_table` |

## RQ2 connection ([rq2/CONTRACT.md](rq2/CONTRACT.md))

`qcp_demo/rq2_handoff.py` exports selected originals as an `rq2-input-v1` manifest, with `selection` provenance (`rq1` + `model_id` + `prediction_id` when the v1
model flagged the query, otherwise `manual`). It covers the five registered shapes only; anything else is reported as not exported. The manifest is checked with the
pipeline's own `load_queries`, and the tests run `python -m rq2_pipeline validate` on it. Recorded decisions are read from `docs/rq2/results.csv`; nothing is
generated, run or deployed by the export. Evidence: `tests/test_handoff.py`.

## Gated rewrite pipeline

A rewrite is returned only after every gate passes (plan step 7, "send flagged queries to the rewrite step, with its equivalence and timing checks"):

1. flagged by the prediction (at or above a threshold) -> 2. one LLM rewrite with an explanation (no retries) -> 3. read-only safety check -> 4. valid on the database,
TPC-H tables only -> 5. same rows on the real data -> 6. same rows on schema-valid variants (customers without orders, NULLs in nullable columns; built with shadowing
CTEs, nothing written) -> 7. the RQ2 timing rule **reused unchanged** (`rq2_pipeline.decisions.evaluate_case`): 2 warm-ups, 11 A/A pairs, 2 warm-ups, 11 A/B pairs,
recommended only with >= 9 pairs strictly more than 10% faster and the A/A gate passed.

Every attempt is logged (`app/runs/attempts.jsonl`, git-ignored). `GET /rewrite/stats` and the UI report the funnel (flagged, generated, valid read-only, valid on the
database, same rows, same rows on variants, accepted) and the success rate (accepted / flagged). Evidence: `tests/test_pipeline.py` (against a real PostgreSQL;
includes a rewrite that agrees on the data but changes NULL to 0, the exact failure class found in the RQ2 study).

## What is and is not claimed

* Equivalence on one database plus two variants is evidence, not proof. Timing is server execution time on that database only.
* The success rate describes the runs made with that installation; it is not a study-scale evaluation and does not replace [rq2/RESULTS.md](rq2/RESULTS.md).
* The v1 models need a plan from a TPC-H-schema database; without one the app uses a small fallback model trained on the pilot data (labelled as such, with its own
  out-of-fold errors).
* The HTTP surfaces accept requests only from loopback with the per-session token, Host/Origin checks and bounded bodies; the database role must be read-only and non-admin.
* Equivalence means exact agreement of column names, types and values (ordered when the original has a top-level `ORDER BY`) on one repeatable-read snapshot.
* Only `SELECT`/`WITH` is accepted. The estimate executes nothing. `verify_rewrite` and the gated pipeline execute the original and the candidate, read-only, on the
  connected database.
* Validated on Linux and macOS. The Windows start path has not been exercised.

## Running the tests

```bash
python -m pytest app/tests -q          # the database, RQ1 v1 and API tests skip without the assets below
QCP_V1_RESULTS=<results> QCP_DATASET=<dataset> QCP_TEST_DATABASE_URL="host=... dbname=tpch ..." python -m pytest app/tests -q
```

The generated fallback model is not committed (`app/models/` is git-ignored); it is trained on first start. The two distributed ZIP assets are not committed either.
