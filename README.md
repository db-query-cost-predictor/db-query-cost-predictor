# DB Query Cost Predictor

The goal is to predict a SQL query's execution cost before it runs, and to recommend a cheaper rewrite only after checking that its results match and that it is faster.

> **Current state: RQ1 v1 complete; local RQ2 study complete; integration pending.**
> This repository holds a reproducible PostgreSQL 16 / TPC-H evidence
> pipeline:
> - an independent audit of the historical pilot;
> - a small smoke dataset;
> - a harness that verifies hand-written query rewrites;
> - the **expanded release**: 4,944 determined cases, collected on 2026-10-04.
>
> The release's full validation is **STOP at gate G-08**: no development case
> reaches 10 s. On 2026-10-22, the single official **RQ1 v1** run (runtime
> regression and 1 s high-runtime classification) ended `COMPLETE` at commit
> `ad66662`. See [docs/rq1_results_v1.md](docs/rq1_results_v1.md).
>
> 10 s classification stays `NOT_YET_EVALUABLE`. The local LLM rewrite study
> evaluated 15 outputs in 60 cases; 8 met its primary rule in all four environments.
> See [RQ2 results and scope](docs/rq2/RESULTS.md). [Evidence status](#evidence-status) separates what has
> been measured from what is planned.
>
> New to the project? Start with [docs/team_handoff.md](docs/team_handoff.md)
> and the setup guide for your system: Windows,
> [docs/teammate_setup.md](docs/teammate_setup.md); macOS or Linux,
> [docs/teammate_setup_posix.md](docs/teammate_setup_posix.md).

---

## Goal

Databases estimate query cost with optimizer heuristics and statistics that
often break down on complex workloads. The project aims to:

1. **Predict** a query's runtime, and flag likely high-runtime queries, using
   only information available *before* the query runs.
2. **Remediate** flagged queries by proposing rewrites. A rewrite is recommended
   only after its results have been compared with the original's and it has
   been measured to be faster.

The repository builds the measurement and verification foundation for both.
RQ1 v1 has trained and evaluated runtime and 1 s models under grouped
cross-validation, and has saved unscored hand-off refits for integration.
Nothing is deployed as a production service. The optional `rq2-pipeline` CLI
calls Groq for generation and verifies candidates on the prepared database;
see [RQ2 setup and handoff](docs/rq2/README.md).

---

## Evidence status

The repository refers to four kinds of evidence. They come from different
sources and are never pooled into one statistic.

| Kind | Status | Size | Where it lives |
|---|---|---|---|
| **Historical reference pilot** | Collected earlier by the team on TPC-H SF 0.1 | 220 query instances, 22 templates, 660 measured runs | `reference_pilot/` (read-only, kept byte-for-byte) |
| **Poster smoke dataset** | Newly collected; results previously reported on **September 23, 2026** | 30 modeling keys, 17 templates, 14 semantic groups, 90 measured executions | Raw evidence in `QCP_DATA_ROOT`, outside the repository |
| **Manual rewrite verification** | Results previously reported on **September 23, 2026** | 4 snapshot-equivalent cases: 2 rewrites faster, 2 slower. 1 non-equivalent negative control, which the harness rejected | Raw evidence in `QCP_DATA_ROOT`; summary in `reports/poster/` (git-ignored) |
| **Expanded release (final study data)** | Collected on 2026-10-04 (UTC); audited 2026-10-21; full validation **STOP at G-08** (only the 10 s gate); not frozen | 4,944 determined cases (4,940 complete, 4 right-censored) in 199 semantic groups: 4,784 development cases and 160 reserved RQ2 cases | [docs/expanded_collection_checkpoint.md](docs/expanded_collection_checkpoint.md); distributed as `expanded_release.zip` ([asset catalogue](docs/handoff_assets_v1.json)) |
| **RQ1 v1 results** | Official run `COMPLETE` on 2026-10-22 (UTC) at commit `ad66662`; verifiable with the documented input, manifest and reproduction checks ([section 15](docs/rq1_results_v1.md#15-verification-and-available-evidence)) | 4,784 development cases; 6 regression and 6 classification models; 3 stored fold schemes; 8 unscored hand-off refits | [docs/rq1_results_v1.md](docs/rq1_results_v1.md); distributed as `rq1_results_review_20261022_100326_043.zip` |

| **Local RQ2 study** | Closed final run on 2026-11-06 (UTC); separate from pilot, development and manual-reference outcomes | 15 fresh LLM outputs, 60 cases; 8 all-four primary passes, with a disclosed 6/15 withholding scenario | [results](docs/rq2/RESULTS.md); [separate evidence catalogue](docs/rq2/assets.json) |

How to read these figures:

* The smoke-dataset and rewrite-verification figures are **previously reported
  results from September 23, 2026**. They were not re-measured while this
  README was written. The raw evidence and generated reports behind them are not
  committed (see [Generated outputs and data](#generated-outputs-and-data)).
  [POSTER_RUNBOOK.md](POSTER_RUNBOOK.md) regenerates them.
* The pilot figures are the values recorded in `reference_pilot/output/`.
  `pilot-audit` recomputes them independently from the raw files. It lists every
  mismatch with a previously reported value and never overwrites one.
* The expanded-release figures come from its full validation report and were
  re-verified in the audit of 2026-10-21. That audit rebuilt every derived file
  byte-for-byte from the raw evidence at source checkpoint `972c00b` and ran the
  unit-test suite: **239 passed**. (The poster milestone earlier reported 142
  passing tests.)
* The RQ1 v1 figures come from the official run's saved outputs, identified by
  run id, source revision and output-manifest hash in
  [docs/rq1_results_v1.md](docs/rq1_results_v1.md#16-run-identity-and-artifacts).
  They are cross-validated results on the development cases only.
* Several files (`POSTER_RUNBOOK.md`, `docs/`, `tests/fixtures/README.md`) say
  the code was written but not executed by its author. That describes how the
  code was written. The results above come from later manual runs.

---

## Prediction inputs and runtime labels

The pipeline keeps what a model may see apart from what it must predict.

* **Inputs are pre-execution features only.** Every field is registered in
  [config/feature_registry.yaml](config/feature_registry.yaml) with an
  availability class. Classes A–D may be used as features: **A** is SQL
  structure, **B** is schema and statistics, **C** is environment and
  configuration, and **D** is a plain `EXPLAIN` estimate, which does not run the
  query. `contract.py` rejects unregistered columns and any class-E field before
  a feature matrix is built.
* **Planner cost is a permitted input.**
  - PostgreSQL's estimated costs from a plain `EXPLAIN` are known before
    execution.
  - The RQ1 learned models use `est_total_cost_log` and `est_startup_cost_log`,
    together with the other pre-execution features.
  - RQ1 tests whether those additional features and learned relationships
    improve on calibrated cost-only baselines. It does not test a model built
    without planner information.
* **Labels are measured with `EXPLAIN ANALYZE`.** Each smoke key gets one plain
  `EXPLAIN (SETTINGS, FORMAT JSON)`, one unmeasured probe, then three measured
  `EXPLAIN (ANALYZE, BUFFERS, WAL, TIMING OFF, SUMMARY ON, SETTINGS, FORMAT JSON)`
  executions. The measured runtime is the label (class **E**). Actual rows,
  buffers, spills and other execution-only values are never model inputs.
* Template, semantic-group and query identifiers are used only for grouping and
  splitting, never as predictors.
* Runs that hit the statement timeout (15 s in the smoke protocol) are kept as
  right-censored observations. They are never dropped or imputed.
* Instrumented `EXPLAIN ANALYZE` server time is not end-to-end client latency.
* **Pilot caveat:** the pilot captured only `EXPLAIN ANALYZE` plans, so its
  D-class features come from the estimate view of those plans with every
  execution-only key removed. New collections capture a plain `EXPLAIN` before
  any execution.

Details: [docs/data_contract.md](docs/data_contract.md),
[docs/rq1_evaluation_protocol.md](docs/rq1_evaluation_protocol.md).

---

## Rewrite verification and its limits

`verify-rewrites` checks hand-written rewrite pairs defined in
[config/poster_smoke.yaml](config/poster_smoke.yaml). Results are labelled
`MANUAL_REFERENCE_REWRITE`; no LLM is called. For each pair the harness:

1. safety-checks both SQL texts (each must be a single read-only statement);
2. checks the schema preconditions that the pair's written equivalence argument
   relies on;
3. runs both queries on the same snapshot and compares their results as exact
   multisets, keeping duplicates and NULLs (order is compared only when the SQL
   requires it);
4. runs paired, order-alternated timings and computes the median speedup.

A rewrite is recommended only if its results match on the snapshot and its
median speedup is at least the configured 1.10×. A deliberately non-equivalent
negative control (`UNION` versus `UNION ALL`) tests that the harness rejects an
incorrect rewrite.

**Snapshot result equivalence is not a universal semantic proof.** Identical
results on one database snapshot show only that the two queries agree on that
data. A different database state could still separate them. The written
equivalence arguments and precondition checks support the claim but do not
prove it. See [docs/rq2_verification_protocol.md](docs/rq2_verification_protocol.md).

---

## Repository structure

```text
.
├── app/                       Backend application: v1 model integration, advisory API, browser UI (docs/backend_app.md)
├── POSTER_RUNBOOK.md          Step-by-step reproduction of the poster evidence
├── pyproject.toml             Package metadata, dependencies, `qcp` entry point, pytest settings
├── docker-compose.yml         PostgreSQL 16 bench-db and evidence-db (127.0.0.1 only) and TPC-H tools
├── .env.example               Template for the git-ignored .env (placeholder values only)
├── config/                    Smoke and expanded-release specs, feature registry, claim registers, RQ1 input record
├── docker/tpch-tools/         Image that builds the pinned TPC-H dbgen and loads the data
├── docs/                      Architecture, data contract and dictionary, RQ1/RQ2 protocols, claim register
├── notebooks/                 Poster-evidence and expanded-release EDA notebooks (committed without outputs)
├── reference_docs/            Planning documents cited by the claim registers (read-only)
├── reference_pilot/           Historical pilot: scripts, raw outputs, validation files (read-only)
├── reports/                   Generated poster outputs (git-ignored except reports/README.md)
├── requirements/              RQ1 tested-environment constraints (rq1_constraints_v1.txt)
├── scripts/powershell/        Numbered runbook scripts 01–09
├── scripts/python/            Standalone helpers (cross-platform handoff-archive extractor)
├── sql/evidence/              Evidence-database migrations V001–V008
├── src/query_cost_predictor/  Python package: CLI, collector, pilot audit, rewrite verification, reporting
└── tests/                     Unit tests with synthetic fixtures only
```

[docs/architecture.md](docs/architecture.md) maps each module to its role.

`reference_pilot/` and `reference_docs/` are historical inputs. The code refuses
to write inside them. `pilot-audit` checks the pilot files' SHA-256 hashes
against the recorded values, so `.gitattributes` turns off line-ending
conversion for both folders.

---

## Requirements

From [pyproject.toml](pyproject.toml) and [POSTER_RUNBOOK.md](POSTER_RUNBOOK.md):

* Windows with PowerShell. The scripts are PowerShell; Bash versions are deferred.
* Docker Desktop with Docker Compose.
* Python 3.11 or later. The runbook uses 3.12.
* Internet access for the first build of the `tpch-tools` image, which clones a
  pinned `tpch-dbgen` commit.

Python dependencies are declared in `pyproject.toml`: numpy, scipy,
scikit-learn, pandas, matplotlib, PyYAML and `psycopg[binary]` 3.2. The
`notebook` extra adds JupyterLab and ipykernel; the `dev` extra adds pytest.

The RQ1 study environment was Python 3.11.9 with scikit-learn 1.9.1, installed
with `requirements/rq1_constraints_v1.txt` as constraints. An RQ1 evidence run
refuses any other scikit-learn version. Offline RQ1 work (inspecting or
reproducing results) needs neither Docker nor a database. Follow Part A of
[docs/teammate_setup.md](docs/teammate_setup.md) on Windows, or
[docs/teammate_setup_posix.md](docs/teammate_setup_posix.md) on macOS or Linux.

---

## Setup

Run these from the repository root in PowerShell (runbook steps 1–3). Each new
terminal first needs:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force
```

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -e ".[notebook,dev]"
.\.venv\Scripts\python.exe -m query_cost_predictor env-check
.\.venv\Scripts\python.exe -m pytest
Copy-Item .env.example .env
```

Then edit `.env`:

* set `QCP_DATA_ROOT` to an existing folder **outside** the repository;
* replace every `CHANGE_ME` password with letters and digits only, at least
  16 characters (the runbook includes a generator command).

Never commit `.env`. It is git-ignored.

---

## Reproducing the evidence

Follow [POSTER_RUNBOOK.md](POSTER_RUNBOOK.md). Each step lists its outputs and
its pass and stop conditions.

| Runbook step | Command | Purpose |
|---|---|---|
| 4 | `.\scripts\powershell\01_preflight.ps1 -OutFile reports\poster\environment\preflight.json` | Check the machine; changes nothing |
| 5 | `.\scripts\powershell\02_start_databases.ps1` | Start `bench-db` and `evidence-db` |
| 6 | `.\scripts\powershell\03_initialize_databases.ps1` | Create roles and databases; apply migrations |
| 6b | `.\scripts\powershell\03b_load_tpch.ps1 -ScaleFactor 0.1` | Generate and load TPC-H SF 0.1; register the snapshot (SF 1 is optional, step 6c) |
| 7 | `.\scripts\powershell\04_run_pilot_audit.ps1` | Audit `reference_pilot/output/` read-only |
| 9a–9c | `.\scripts\powershell\05_run_poster_smoke.ps1 -Step Manifest`, then `-Step Collect`, then `-Step Derive` | Build the manifest, collect (resumable), derive labels and features |
| 10 | `.\scripts\powershell\05_run_poster_smoke.ps1 -Step Validate` | Validate the smoke evidence |
| 11 | `.\scripts\powershell\05b_run_rewrite_verification.ps1` | Verify the manual reference rewrites |
| 12 | `.\scripts\powershell\06_build_poster_evidence.ps1` | Build poster tables and figures |
| 13 | `.\.venv\Scripts\python.exe -m jupyter lab notebooks\01_poster_evidence.ipynb` | Run the notebook one cell at a time |
| 14 | `.\scripts\powershell\07_stop_databases.ps1` | Stop the containers; keep the volumes |

The scripts call the package CLI, `python -m query_cost_predictor <command>`.
The package also installs it as `qcp`.

---

## Generated outputs and data

* Raw evidence, manifests and derived datasets are written to `QCP_DATA_ROOT`,
  outside the repository. Raw evidence is append-only.
* RQ1 runs write to `QCP_DATA_ROOT\results\rq1\rq1-modeling-v1\<run_id>\`. A
  convenience copy of each report goes to `reports\rq1\`, which is
  git-ignored. See [docs/rq1_run_guide.md](docs/rq1_run_guide.md).
* The expanded dataset and the official RQ1 v1 results are distributed as two
  ZIP files, never committed. Their names, sizes, SHA-256 values and
  publication status are in
  [docs/handoff_assets_v1.json](docs/handoff_assets_v1.json).
* Poster tables, figures and validation reports go to `reports/poster/`, which
  is git-ignored.
* The evidence database lives in a Docker volume. `docker compose down --volumes`
  deletes it; the runbook never runs that command.
* Data are *derived from* TPC-H; they are not TPC-H benchmark results. The tools
  image builds a third-party copy of TPC's `dbgen` at the same pinned commit the
  pilot used. Confirm that the TPC license terms are acceptable before building it.

---

## Completed and remaining work

The expanded dataset is collected (see [Evidence status](#evidence-status) and
[docs/expanded_collection_checkpoint.md](docs/expanded_collection_checkpoint.md)).
It holds 4,944 determined cases on TPC-H SF 0.1 and SF 1, from:
- 22 TPC-H-derived templates;
- 128 generated structural groups;
- 24 point/range probes;
- 25 manual rewrite pairs, five of them reserved for RQ2.

Its design is in [docs/expanded_release_spec.md](docs/expanded_release_spec.md),
and the collection steps actually run are in
[EXPANDED_DATASET_RUNBOOK.md](EXPANDED_DATASET_RUNBOOK.md).

### RQ1 runtime regression (complete, v1)

* **Design.** Six regression models were evaluated on the 4,784 development
  cases: a constant baseline, a raw planner-cost ranking, two calibrated
  plan-cost baselines, ridge and gradient boosting. Inputs are pinned by
  [config/rq1_modeling_input_v1.json](config/rq1_modeling_input_v1.json).
* **Folds.** The folds are the three schemes stored in `splits.csv`, never
  regenerated:
  - `fold_group` (primary): whole semantic groups held out;
  - `fold_family` (robustness check): whole structure families held out;
  - `fold_seen_template` (labelled diagnostic): whole query instances held out,
    so templates are seen in training.
* **Not in v1.** A random row-wise split is **deferred beyond v1**, and no
  random-split numbers exist.
* **References.** Results:
  [docs/rq1_results_v1.md](docs/rq1_results_v1.md). Method:
  [docs/rq1_evaluation_protocol.md](docs/rq1_evaluation_protocol.md).

### High-runtime detection

* **1 s (complete, v1).** There are 393 development positives in 106 groups,
  all at SF 1. The classifier is evaluated mainly by average precision (AP),
  with recall and false-negative rate at a predeclared 0.5 threshold.
  - SF 0.1 has no positives, so detection performance there is not
    established.
  - Good ranking does not make the probabilities reliable. See the scope and
    calibration notes in
    [section 7](docs/rq1_results_v1.md#7-high-runtime-classification-at-1-s-primary-fold_group).
* **10 s.** It remains `NOT_YET_EVALUABLE` (gate G-08) and is not trained,
  reported or claimed.

### RQ2 rewriting: local study complete; integration pending

* **LLM-generated rewrite evaluation (RQ2): local study complete.**
  - Primary question: do LLM-assisted rewrites preserve SQL semantics and lower
    measured runtime?
  - The `rq2-pipeline` CLI records generation, safety, schema, snapshot, fixture
    and paired-timing outcomes. All 60 planned cases remain in the denominator.
  - The final LLM protocol is in [docs/rq2/PROTOCOL.md](docs/rq2/PROTOCOL.md);
    the historical manual harness retains its separate rules and results.
  - A secondary experiment compares uncertainty-aware gating policies.
  - Manual reference results are never pooled with LLM results.
  - The 25 manual expanded-release pairs remain `NOT_YET_VERIFIED`.
  - See [docs/rq2_verification_protocol.md](docs/rq2_verification_protocol.md).
* **Integration and reporting.** Predictor-gated selection, total workflow
  overhead, independent RQ2 setup acceptance and application integration remain
  open. The RQ2 CLI and reports are implemented; no HTTP service is included.

Owners, acceptance criteria and dependencies are in
[docs/team_handoff.md](docs/team_handoff.md).

---

## Documentation

| Document | Contents |
|---|---|
| [docs/rq2/README.md](docs/rq2/README.md) | RQ2 pipeline, results, final protocol, setup, evidence replay and integration contract |
| [POSTER_RUNBOOK.md](POSTER_RUNBOOK.md) | Reproduction steps with pass/stop conditions |
| [docs/architecture.md](docs/architecture.md) | Pipeline, components, roles and safety, code map |
| [docs/data_contract.md](docs/data_contract.md) | Feature-availability classes and enforcement |
| [docs/data_dictionary.md](docs/data_dictionary.md) | Field definitions |
| [docs/poster_evidence_scope.md](docs/poster_evidence_scope.md) | What the milestone covers and excludes |
| [docs/poster_claim_register.md](docs/poster_claim_register.md) | Evidence labels and permitted poster claims |
| [docs/rq1_results_v1.md](docs/rq1_results_v1.md) | **RQ1 v1 results**: a scientific summary of the official run, with run identity and artifacts |
| [docs/teammate_setup.md](docs/teammate_setup.md) | Windows PowerShell setup: offline results and reproduction (Part A); database collection and RQ2 execution (Part B) |
| [docs/teammate_setup_posix.md](docs/teammate_setup_posix.md) | macOS/Linux offline setup: verification, extraction, input check, run verification, reproduction checks |
| [docs/pr2_review_response.md](docs/pr2_review_response.md) | Response to the PR #2 review: action, files, validation and pending items for each point |
| [docs/proposal_poster_update_notes.md](docs/proposal_poster_update_notes.md) | Optional reference wording for the external proposal, overview and slides. Their updates are deferred and are not a merge prerequisite |
| [docs/team_handoff.md](docs/team_handoff.md) | What is complete, what remains, owners, acceptance criteria, the model input/output contract |
| [docs/handoff_assets_v1.json](docs/handoff_assets_v1.json) | Dataset and results assets: file names, sizes, SHA-256, study identity, publication status |
| [docs/rq1_evaluation_protocol.md](docs/rq1_evaluation_protocol.md) | RQ1 evaluation protocol, fixed before the run. Its status table predates the official run |
| [docs/rq1_run_guide.md](docs/rq1_run_guide.md) | How to run and verify the RQ1 study (official run complete) |
| [docs/rq2_verification_protocol.md](docs/rq2_verification_protocol.md) | Rewrite verification protocol |
| [docs/final_dataset_plan.md](docs/final_dataset_plan.md) | Earlier final-dataset plan (superseded for collection) |
| [EXPANDED_DATASET_RUNBOOK.md](EXPANDED_DATASET_RUNBOOK.md) | Staged runbook for the expanded release (run 2026-10-03/04) |
| [docs/expanded_release_spec.md](docs/expanded_release_spec.md) | Expanded release design, arithmetic, labels, splits, gates |
| [docs/expanded_collection_checkpoint.md](docs/expanded_collection_checkpoint.md) | Collected release: identities, hashes, audit findings, provenance limits |
| [config/rq1_modeling_input_v1.json](config/rq1_modeling_input_v1.json) | Static RQ1 modeling-input record (pinned evidence and permitted scope) |
| [docs/next_phase_audit.md](docs/next_phase_audit.md) | Audit of reuse, gaps, differences from the plan, risks |
| [docs/query_workload_evidence_register.md](docs/query_workload_evidence_register.md) | Evidence behind each expensive-query family |
| [docs/tuesday_technical_brief.md](docs/tuesday_technical_brief.md) | Short brief on observed results |

---
