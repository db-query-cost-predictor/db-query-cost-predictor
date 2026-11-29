# Query Cost Predictor – demo app

A small local web app for presenting the project: type a PostgreSQL query and get a predicted runtime
(without running it), plus tabs for model accuracy, the team's saved RQ1 results and the RQ2 rewrite decisions.

## Run (from the repository root)

```bash
pip install -r app/requirements.txt
cd app
python -m qcp_demo.train      # optional: the small fallback model is also trained automatically on first start (models/ is git-ignored)
python -m qcp_demo.server     # then open http://127.0.0.1:8000
python -m pytest tests -q     # runs from app/
```

Only the standard library, numpy, scikit-learn and joblib are used. The repository's own `src/query_cost_predictor`
helpers (`sqltext`, `safety`) are imported directly; nothing needs to be installed.

## Using the RQ1 v1 models (recommended for the demo)

Extract the two distributed ZIPs with the repo's hash-checking helper (run from the repo root, once):

```bash
python3 scripts/python/extract_handoff_archive.py --asset-id rq1_v1_results --archive <path>/rq1_results_review_20261022_100326_043_1.zip --destination ~/qcp/results
python3 scripts/python/extract_handoff_archive.py --asset-id expanded_release_dataset --archive <path>/expanded_release_1.zip --destination ~/qcp/dataset
```

Then start the server with both folders:

```bash
cd app
python -m qcp_demo.server --v1-results ~/qcp/results --dataset ~/qcp/dataset
```

(or set `QCP_V1_RESULTS` / `QCP_DATASET`). The server verifies `handoff_manifest.json` against the SHA-256 recorded in
`docs/team_handoff.md` and every model file against the manifest **before loading any pickle**, and refuses to start on a mismatch.

With all 8 hand-off models hash-verified and loaded: paste a plain `EXPLAIN (FORMAT JSON)` plan, pick the scale factor and work_mem, and the app runs the
saved `reg_hgb_all` (plus `reg_ridge_all`, `reg_cost_ols` for comparison) and `clf_hgb_all` (P(runtime >= 1 s), shown at the
predeclared untuned 0.5 point). Error bands and the RQ1 tab are read from the saved `metrics_regression.csv`, not recomputed.
`--dataset` adds ~74 real development cases marked **[v1]** to the example list, each with its stored plan.
Without a plan, the small pilot-data fallback below is used and labelled as such.

Feature-parity test (>= 50 development cases, every component, both scale factors and configurations):

```bash
QCP_V1_RESULTS=~/qcp/results QCP_DATASET=~/qcp/dataset python -m pytest tests -q   # 16 tests; the 5 v1 tests skip without the folders
```

## Rewrites ("Make it faster" panel)

For any query you type:

* **Hints (always on, no key, no database):** rule-based pointers such as `NOT IN (subquery)`, arithmetic on a column in `WHERE`
  (non-sargable), a subquery in the SELECT list, `SELECT *`, leading-wildcard `LIKE`, plus plan-based ones (large sequential
  scan with a filter, big nested loop, big sort) when a plan is available. These are advice, not verified speed-ups.
* **LLM rewrite (needs a key):** set `GROQ_API_KEY` (the provider and model of the team's RQ2 study, `openai/gpt-oss-120b`)
  *before* starting the server. Your SQL text (and a short plan summary) is sent to that provider. The suggestion must pass the
  repo's read-only safety validator or it is discarded, and it is **always labelled UNVERIFIED** (the team's study found 2 of 15
  LLM rewrites turned NULL into 0). Never executed or deployed by the app.
* **Predicted before/after:** "Predict the rewrite's runtime" compares model estimates (a model estimate is not a measurement).
* **Time-consuming flag:** a threshold you set (default 1000 ms) highlights queries predicted to be slow.

Optional PostgreSQL connection (`--database-url "host=localhost port=5432 dbname=tpch user=..."` or `QCP_DATABASE_URL`;
needs `pip install "psycopg[binary]"`):

* **Live plain EXPLAIN:** the plan is fetched automatically, so typing a query uses the v1 model with no pasting (never ANALYZE).
* **Verify:** runs original and rewrite read-only (READ ONLY transaction, 15 s timeout, jit off), compares the rows
  (multiset) and reports `SAME ROWS` or `DIFFERENT RESULT`, then the median of 3 alternating timed runs. A different result is never
  presented as a speed-up. This is a quick check, not the team's 11-pair A/A-gated protocol.

```bash
export GROQ_API_KEY=...
python -m qcp_demo.server --v1-results ~/qcp/results --dataset ~/qcp/dataset --database-url "host=localhost dbname=tpch user=me"
```

The database/LLM tests: `QCP_TEST_DATABASE_URL="host=... dbname=tpch" python -m pytest tests -q` (LLM calls are tested with a fake transport;
no live provider call is made by the tests).

## Advisory API (FastAPI)

```bash
pip install -r requirements-api.txt
python -m qcp_demo.api --port 8000 --v1-results <results> --database-url "host=... dbname=tpch ..."
curl -s localhost:8000/advise -H 'Content-Type: application/json' -d '{"sql": "SELECT count(*) FROM orders WHERE o_orderdate >= DATE '"'"'1995-01-01'"'"'", "threshold_ms": 1000}'
```

`POST /advise` accepts one read-only SELECT/WITH (422 otherwise), calls plain `EXPLAIN` on the connected database (or uses a plan you supply), and returns the estimate
(typical runtime, 50/90% bands, P(>= 1 s) at the untuned 0.5 point), a warning (`OK` / `SLOW` / `NO_ESTIMATE`, plus out-of-scope notes), hints, and, only with
`"verify_rewrite": true`, the result of the gated pipeline below. `GET /health`, `GET /rewrite/stats`, interactive docs at `/docs`. See [docs/backend_app.md](../docs/backend_app.md).

## Gated rewrite pipeline ("Verified rewrite" in the Make it faster panel)

A rewrite is shown **only after every gate has passed**; a rejected rewrite is never displayed. Needs `--database-url` (TPC-H schema) and an LLM key.

1. **Flag**: the prediction model must estimate the query at or above your threshold (default 1000 ms), else `NOT_FLAGGED` and nothing is generated.
2. **Generate**: one LLM call, no retries (as in the team's RQ2 protocol), with a short explanation of why it should be cheaper.
3. **Safety**: single read-only statement (the repository's validator).
4. **Valid**: the candidate must plan on the database and use TPC-H tables only.
5. **Same rows** on the real data, as a multiset.
6. **Schema-valid variants** (`fixtures.py`): both queries are re-run on views of the data (CTEs that shadow the tables, so nothing is written):
   customers without orders / suppliers without line items, and NULLs injected only into columns the schema declares nullable. This is what catches
   the NULL-to-0 rewrites the team's study found, which agree on the snapshot.
7. **Cheaper**: the team's own decision engine, reused unchanged (`rq2_pipeline.decisions.evaluate_case`): 2 warm-ups, 11 A/A pairs (noise gate: blocks if 9 pairs
   differ by more than 10% in one direction), 2 warm-ups, 11 A/B pairs with alternating order; recommended only if at least 9 of 11 pairs are strictly more than
   10% faster. Times are server execution times (`EXPLAIN (ANALYZE, TIMING OFF)`, as in the study), 48 executions per run, 15 s limit each.

Every attempt is appended to `runs/attempts.jsonl` (git-ignored). The panel reports the **funnel** (flagged, generated, valid read-only, valid on the database, same rows, same rows on variants, accepted) and the **rewrite success rate** = flagged queries that received a verified,
genuinely cheaper rewrite / flagged queries run through the pipeline (forced runs on unflagged queries are logged but excluded). `GET /api/rewrite_stats` returns it.
Limits: equivalence on one database plus two variants is evidence, not proof; timing is for that database only; one run at a time (timing runs must not overlap).

## RQ2 hand-off (docs/rq2/CONTRACT.md)

The "Hand off to the RQ2 pipeline" button turns the query in the SQL box into an `rq2-input-v1` file (`selected_queries.json`) for the team's pipeline:

* The query must be one of the five registered RQ2 shapes (date arithmetic, correlated sum, NOT IN, join removal, materialized CTE) with parameters
  that fit the template exactly; anything else is reported as "not exported" (the pipeline would mark it REVIEW_REQUIRED).
* Provenance: if the v1 model (`reg_hgb_all`) estimated at least your "time-consuming" threshold, the selection is recorded as
  `rq1` with `model_id` and a `prediction_id`; otherwise as `manual`.
* The manifest is checked with the pipeline's own `load_queries`, and the tests also run `python -m rq2_pipeline validate` on it.
* The panel shows the team's *recorded* RQ2 outcomes for that shape (from `docs/rq2/results.csv`). It never generates, executes or deploys SQL.

## What the fallback predictor is

* Trained on the **220-case pilot dataset** in this repo (22 TPC-H templates x 10 seeds, SF 0.1, median of 3 runs).
* **SQL-only mode** (ExtraTrees): features are the repo's 23 `sql_*` columns plus table-usage counts. No database needed.
* **SQL + plan mode** (GradientBoosting): paste `EXPLAIN (FORMAT JSON)` output (plain, never ANALYZE); adds planner cost/rows and plan-shape counts.
  Plan features use the same definitions as `reference_pilot/scripts/collect.py` (parity-tested on all 220 cases).
* Output is a **typical (median-like) runtime** with 50 % / 90 % error bands from out-of-fold q-errors. Known TPC-H shapes get the
  tighter within-template band; anything else gets the wider leave-template-out band.
* Flags: non-SELECT / multi-statement (rejected by the repo's safety validator), tables outside TPC-H, prediction outside the observed range.
  No 10 s flag. Models load only after their SHA-256 matches `models/pilot_models.meta.json`.

## Limits

* The fallback (no v1 folders, or no plan pasted) is **not** the v1 model set; its numbers are its own out-of-fold errors on 220 pilot cases.
* The v1 models need a plan from a TPC-H-schema database; the v1 models were fitted on all development rows, so no accuracy is computed from them here.
* Queries on tables outside TPC-H are flagged; the fallback withholds its number in that case.
* Live `EXPLAIN` against a running PostgreSQL is not wired in (paste the plan instead); RQ2 hand-off (`docs/rq2/CONTRACT.md`) is not implemented
  (the RQ2 tab only displays `docs/rq2/results.csv`).
