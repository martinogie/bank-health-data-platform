# Bank Health Data Platform

[![CI](https://github.com/martinogie/bank-health-data-platform/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/martinogie/bank-health-data-platform/actions/workflows/ci.yml)

**Which of the banks you depend on should you worry about this quarter, and why?**

Regulators rate every US bank, but those ratings are confidential. Everyone else with money at
risk at a bank has to work it out from public filings:

- a **fintech** whose customer accounts sit at one small sponsor bank,
- a **company treasurer** holding deposits above the $250,000 FDIC limit,
- a **bank** with loan participations or correspondent accounts at other banks.

When Silicon Valley Bank failed in March 2023, and when Synapse collapsed in 2024 and froze its
fintech customers' funds, those were the people caught out.

This project is an early-warning system for them, built only from public data. Every quarter it
rates every FDIC-insured bank (4,257 in 2026 Q2) on its chance of distress in the next 12 months
(new banks and offices of foreign banks are listed but not scored).
It gives each bank's top three reasons and compares it with banks of the same size. A
**watchlist** lets you enter the banks you deal with and see their scores, trends and reasons on
one page.

**Try the watchlist:** [finance.martinsogiekpolor.com/bankhealth/watchlist/](https://finance.martinsogiekpolor.com/bankhealth/watchlist/)

It runs on 26 years of FDIC call reports for 27,835 banks and nearly 2 million CFPB consumer
complaints, through a full production-style pipeline.

> A screening tool on public data, not a supervisory rating. Use it to decide which banks to look
> at more closely, not to judge any bank.

## What it answers

- Which of the banks I depend on should I worry about this quarter, and why?
- How healthy is the US banking system right now, and how has it changed since 2000?
- Which large banks get the most consumer complaints for their size?
- Which banks are most likely to enter distress in the next 12 months, and why?
- For any one bank: are its bad loans, capital and profits keeping up with banks of the same size?

## Architecture

```mermaid
flowchart LR
    A[FDIC BankFind API<br/>financials, institutions, failures] --> AF
    B[CFPB Complaint API<br/>complaints since Oct 2023] --> AF
    AF[Apache Airflow in Docker<br/>Oracle Cloud Arm VM<br/>weekly DAG, Mondays 06:00 CT] -->|upload raw files| V[(Databricks<br/>Unity Catalog volume)]
    AF -->|run job| DB
    subgraph DB[Databricks, PySpark]
      BR[bronze<br/>raw Delta] --> SI[silver<br/>typed, de-duplicated,<br/>complaint company to FDIC bank] --> GO[gold<br/>one row per bank per quarter]
      GO --> ML[MLflow<br/>train + register model] --> SC[score latest quarter]
    end
    V --> BR
    GO -->|load| SF[(Snowflake RAW)]
    SC -->|load| SF
    SF --> DBT[dbt<br/>staging, intermediate, marts<br/>96 data tests]
    DBT --> M[(Snowflake MARTS)]
    M -->|Import, key-pair login| PBI[Power BI report]
    AF -->|every run| OPS[(Snowflake OPS<br/>run log, dbt results,<br/>warnings, health view)]
    AF -->|failures, late runs,<br/>weekly OK| AL[Slack + Discord]
```

Why Airflow downloads the data instead of Databricks: Databricks Free Edition only allows outbound
internet to a short list of trusted domains, so Airflow fetches the files and pushes them into a Unity
Catalog volume.

| Step | Tool | What happens |
|---|---|---|
| Ingest | Airflow + Python (`ingestion/`) | Pages through the FDIC and CFPB APIs. Watermarks mean only new quarters and new complaint dates are fetched after the first run. |
| Bronze / silver / gold | Databricks notebooks (`databricks/notebooks/`) | PySpark turns raw files into Delta tables, removes duplicates, matches complaint companies to FDIC banks and builds about 40 columns of ratios and growth rates per bank-quarter. |
| Model | Databricks + MLflow | Gradient-boosted classifier, tracked and registered in Unity Catalog as `bank_health.ml.distress_model@champion`. |
| Warehouse | Snowflake | `RAW`, `STAGING`, `MARTS` and `OPS` schemas, an XSMALL warehouse that suspends after 60 s, a 5-credit monthly account cap (plus a 1-credit cap on the dev warehouse), key-pair service users. |
| Transform + test | dbt (`dbt/`) via astronomer-cosmos | 12 models and 96 data tests, one Airflow task per model. Every result is recorded in `OPS.DBT_RESULTS`; warnings, with sample row keys, in `OPS.DBT_WARNINGS_AUDIT`. |
| Operations | Airflow + Snowflake `OPS` | Alerts to Slack and Discord, freshness and volume checks, one `PIPELINE_RUNS` row per run (rows, duration, tests, credits), a late-run check against the Monday 12:00 CT objective. |
| Report | Power BI (`powerbi/`) | Three pages, built from code as a Power BI project (`build_report.py`). |

## Results from the first full run (20 Oct 2026)

| | |
|---|---|
| FDIC history | 106 quarters, 2000 Q1 to 2026 Q2; 743,802 bank-quarters; 4,117 bank failures |
| CFPB complaints | 1,969,948 (1 Oct 2023 to 19 Oct 2026, credit bureaus excluded) |
| Complaints matched to an FDIC bank | 30.0% (591,795) from 142 companies. The rest are mostly debt collectors, fintechs and credit unions, which are not FDIC banks. |
| dbt | 12 models built; 89 tests: 87 passed, 2 warned (real outliers in FDIC data), 0 errors; 5 of 5 freshness checks passed |
| Snowflake cost | about 0.2 credits for the full run |
| Spot checks against the live APIs | JPMorgan Chase total assets Q2 2026, Wells Fargo Q4 2008, complaint counts for Jan 2025 and Jul 2026, failed-bank list: all exact matches |

### Distress model (version 5)

A bank-quarter is labelled **distressed** if, within the next 4 quarters, the bank fails, loses money two
quarters in a row, has non-current loans above 3%, or has Tier 1 leverage below 5%. Training uses
2001–2019 and the model is tested once on 2020–2024, so it never sees the future. The model uses
**FDIC call-report features only**; CFPB complaints are shown next to the scores as context, not
used as inputs. Full details and known limits: [model card](docs/model_card.md).

Next: v6 and v7. See [docs/ROADMAP.md](docs/ROADMAP.md).

Version 5 fixes data problems found in a review of v4
([investigation](docs/investigations/model_credibility.md)) and is compared with v4 on the **same
test period and the same 86,296 test rows** (4,761 distressed, base rate 5.5%):

| Test 2020–2024, same rows | v5 (gradient boosting) | v4 | Logistic regression baseline (v5 data) |
|---|---|---|---|
| ROC-AUC | **0.8515** | 0.8519 | 0.733 |
| PR-AUC | **0.333** (6.0× the base rate) | 0.335 | 0.207 |
| Distress cases caught in the riskiest 10% | **52.6%** | 53.0% | 39.0% |

v5 ranks banks as well as v4 while fixing what v4 got wrong: capital ratios that banks don't
report were read as 0% (from 2020, 42.6% of banks use the simpler leverage framework and file no
risk-based ratio), offices of foreign banks were flagged as "already in distress", and new banks
were scored on start-up losses.

**Why v4's earlier figure (PR-AUC 0.357) was higher.** It was measured on a test set that still
included banks under 3 years old. Their start-up losses trigger the "two losses in a row" label
and are easy to predict, which flattered the score. On the same rows, v4 scores 0.335.

**Label sensitivity check.** A challenger trained on a stricter label (failure, Tier 1 < 5% or
non-current loans > 3%; no "two losses" rule) reaches ROC-AUC 0.858 and PR-AUC 0.243 on its own,
rarer outcome (base rate 3.1%). Judged on the main label it is clearly weaker (PR-AUC 0.233), so
the main label stays. The challenger is logged in MLflow, not registered.

**Risk bands** have fixed meanings: the share of banks in the band that became distressed within
a year, measured out of sample on 2003–2019 (each year predicted by a model trained only on
earlier years):

| Band | Probability | Distress rate, 2003–2019 (sets the cut-off) | Distress rate, 2020–2024 (report only) |
|---|---|---|---|
| High | ≥ 0.358 | 50.0% (35,858 bank-quarters) | 43.8% (3,177) |
| Elevated | 0.163 – 0.358 | 25.0% (45,564) | 20.0% (5,899) |
| Watch | 0.036 – 0.163 | 10.0% (123,720) | 6.5% (23,853) |
| Low | < 0.036 | 2.8% (188,966) | 1.2% (53,367) |

"Distress" includes crossing the 3% non-current-loan line, so banks just under it score high: 32
of v5's 50 riskiest banks in 2026 Q2 have non-current loans between 2% and 3%, against 7% of all
scored banks.

Banks under 3 years old (**New bank – not scored**) and US offices of foreign banks (**Office of a
foreign bank – not scored**) get no probability. Scores for 2026 Q2 with v5 (4,257 banks): High
150, Elevated 230, Watch 878, Low 2,618, Already in distress 346, New bank 20, Foreign office 15.
Each scored bank gets its top three reasons, found by resetting one reported feature at a time to
the median and measuring how much the probability falls.

> This is a portfolio model on public data. It is not a supervisory rating and should not be used to
> judge any real bank.

## Watchlist

[`watchlist.html`](https://finance.martinsogiekpolor.com/bankhealth/watchlist/) answers the
question for one organisation's own banks. Search by name, city, state or FDIC certificate number
and add the banks you depend on. Each card shows:

- the risk band, the probability of distress in the next 12 months and the percentile against banks
  of the same size,
- the top three reasons in plain words,
- what changed since last quarter, and 8-quarter trend lines for non-current loans, Tier 1 leverage,
  ROA, efficiency ratio and deposit growth, each against the median of same-size banks,
- consumer complaints, for banks matched to the CFPB data.

Banks under 3 years old are labelled *"new bank: ratios distorted by start-up costs"* (review finding
M-02, until the model handles start-up losses). The list is kept in the browser and in the link
(`watchlist.html?certs=628,3511`), so it can be shared, and exported to CSV. Plain HTML, CSS and
JavaScript with no build step and no libraries.

| Desktop | Phone (375 px) |
|---|---|
| ![Watchlist on desktop](docs/images/watchlist_desktop.png) | ![Watchlist at phone width](docs/images/watchlist_phone.png) |

The data is `site/data/watchlist.json` (schema in [`site/data/README.md`](site/data/README.md)): one
record per scored bank, exported from Snowflake `MARTS` by `scripts/export_watchlist_data.py` and by
the DAG's final task, `export_watchlist`, on every run.

## Power BI report

| Overview | Early warning | Bank detail (drill-through) |
|---|---|---|
| ![Overview](powerbi/screenshots/overview.png) | ![Early warning](powerbi/screenshots/early_warning.png) | ![Bank detail for Synchrony Bank](powerbi/screenshots/bank_detail.png) |

- **Overview:** six KPI cards with the change from the previous quarter, the share of banks with bad
  loans above 3% since 2000, the number of banks left, complaint rates for large banks, banks by size.
- **Early warning:** counts by risk band, a sortable table of every bank's probability and reasons,
  risk versus complaints.
- **Bank detail:** right-click any bank → Drill through. The bank's ratios against the median of banks
  the same size, the reasons behind its score, and what customers complain about.

Design: white page with a teal top bar and page tabs, flat white cards, question-style titles, teal
for good news and orange for bad news on the change lines.

The report is stored as a Power BI project (`.pbip`, TMDL model + PBIR pages), so every measure and
visual is readable text in git. `powerbi/build_report.py` generates the whole thing (model, 60+ DAX
measures, relationships, theme and the three pages), so the report can be rebuilt from code. Power BI connects to Snowflake
in Import mode as `SVC_POWERBI`, a read-only service user with key-pair login
(`snowflake/powerbi_user.sql`).

## Browse all the data in PostgreSQL

A local PostgreSQL 16 copy of **every** layer (Databricks bronze, silver, gold and ml; Snowflake RAW
and MARTS) plus pgAdmin, so each table can be inspected and compared with plain SQL. It runs in its
own Docker project (`postgres/docker-compose.yaml`), separate from Airflow, listening on 127.0.0.1 only.

| Schema | What it holds |
|---|---|
| `bronze` | Databricks bronze: raw files as Delta, every value as delivered (text), plus `_source_file`, `_file_modified_at`, `_ingested_at`. Keeps duplicates when a file was loaded twice. |
| `silver` | Databricks silver: typed, de-duplicated tables, CFPB company → FDIC bank map, data-quality results |
| `gold` | Databricks gold: `bank_quarter`, one row per bank per quarter with derived ratios and complaint counts |
| `ml` | Databricks ml: model features and labels (`model_frame`), model metrics, `risk_scores` |
| `snowflake_raw` | Snowflake `RAW`: the Databricks exports loaded by Airflow |
| `snowflake_marts` | Snowflake `MARTS`: the dbt marts Power BI uses |
| `explore` | Views for checking the data (below), `mirror_log`, and `fdic_capital_flags` (`CBLRIND`, `IBA` per bank-quarter from the public FDIC API, 2020 onward; not yet loaded by the pipeline) |

Views in `explore`: `lineage_counts` (rows per dataset at each layer and why they drop),
`top_risk_50`, `cblr_zero_capital`, `foreign_offices`, `new_banks`, `bank_history` (one bank across
layers) and `bronze_vs_silver_duplicates`.

**Start it and copy the data** (add `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_VIEWER_PASSWORD`,
`PGADMIN_EMAIL` and `PGADMIN_PASSWORD` to `.env` first):

```bash
cd postgres && docker compose --env-file ../.env up -d && cd ..
python scripts/mirror_to_postgres.py                      # everything (Databricks, Snowflake, FDIC flags, views)
python scripts/mirror_to_postgres.py --source snowflake   # one source
python scripts/mirror_to_postgres.py --tables "silver.*"  # some tables; --force reloads matching ones
```

Each table loads in one transaction (drop, create, `COPY` in chunks, keys and indexes), so a failed
table is rolled back and a re-run skips tables that already match. The script ends with source vs
Postgres row counts for every table and fails on any mismatch. Databricks tables are read through the
serverless SQL warehouse as Arrow; if that fails, a small notebook writes the table to Parquet in a
volume and the script downloads it with the Files API. The script stops if today's Databricks usage is
already high (`--dbu-warn`, default 4 DBU).

**pgAdmin:** open http://localhost:5050 and sign in with `PGADMIN_EMAIL` / `PGADMIN_PASSWORD`. The
server *bank_health (local mirror)* is pre-registered as the read-only user `viewer`: expand it and
type `POSTGRES_VIEWER_PASSWORD`. To register it yourself: host **`postgres`** (the container name, as
pgAdmin runs inside Docker), port 5432, database `bank_health`. From the PC itself (psql, DBeaver,
Python) use host **`localhost`**.

**First mirror run (24 Oct 2026):** 24 tables (14 Databricks, 10 Snowflake) plus the FDIC flags,
13.5 million rows, **25 of 25 row counts MATCH**; database size 5.07 GB; about 46 minutes, most of it
streaming the two-million-row complaint tables. Snowflake: about 0.13 credits (estimate from query
history). Databricks: about 49 minutes of the 2X-Small serverless SQL warehouse running.

![explore.top_risk_50 in pgAdmin](docs/images/pgadmin_top_risk_50.png)

Example queries:

```sql
-- 1. How many rows each layer holds, and why they drop
select * from explore.lineage_counts;

-- 2. The 50 highest probabilities this quarter, with age, capital and the CBLR / IBA flags
select bank_name, state_code, age_years, risk_band, probability, total_risk_based_capital_pct, cblr_flag, iba_flag
from explore.top_risk_50;

-- 3. One bank through every layer (JPMorgan Chase, CERT 628)
select * from explore.bank_history where cert = 628 order by report_date desc limit 8;

-- 4. Why total risk-based capital is 0 this quarter
select why_zero, count(*) from explore.cblr_zero_capital group by why_zero;

-- 5. Rows loaded twice into bronze, and the copy silver kept
select dataset, row_key, _source_file, _ingested_at, kept_by_silver
from explore.bronze_vs_silver_duplicates order by row_key limit 20;

-- 6. Same bank-quarter in Databricks silver and Snowflake RAW: any differences?
select count(*) as differing_rows
from silver.fdic_financials s join snowflake_raw.fdic_financials r using (cert, report_date)
where s.total_assets_k is distinct from r.total_assets_k
   or s.tier1_leverage_pct is distinct from r.tier1_leverage_pct;
```

## Production and operations

**Where prod runs.** Production Airflow runs on an Oracle Cloud Always Free Arm VM
(4 OCPU / 24 GB, Ubuntu 24.04), from the cutover in Phase 2; until the cutover the PC runs it.
Exactly one machine may run the prod schedule: `BANK_HEALTH.CONTROL.PROD_SCHEDULER` names it, and
a run on any other machine stops at its first task. Why a VM and how it's built:
[ADR 0001](docs/adr/0001-oracle-vm-and-self-hosted-runner.md),
[VM runbook](docs/runbooks/oracle_vm_setup.md).

**The Airflow UI** is never on the internet. The VM accepts SSH only, from one IP, and the UI
listens on `127.0.0.1`. Open a tunnel (`ssh bank-health-vm`, with `LocalForward` in your SSH
config), then browse to `http://localhost:8080` (`8090` while the PC still uses 8080).

**Deploys** happen only from `main`, after CI passes, and only after the owner approves the
`production` environment in GitHub. A self-hosted runner on the VM then fast-forwards to that
commit, rebuilds, restarts and runs a smoke check ([deploy runbook](docs/runbooks/deploy.md)).

**Infrastructure as code** (Phase 4). Terraform describes the stable infrastructure, **imported,
not recreated**: on Oracle Cloud the network, the VM, the $5 budget, a quota policy that allows only
the Always Free Arm VM and 200 GB of storage, and the VM's reserved IP; on Snowflake the warehouses,
databases, schemas, roles and resource monitors. State lives in a private, versioned OCI bucket. A
plan guard blocks deletes, replacements and any VM change, and nothing is applied before the owner
has seen the plan ([ADR 0010](docs/adr/0010-terraform-import-only.md)).

**Secrets** live in **OCI Vault** only. The VM reads them as itself (no stored key) into RAM at boot
and on each deploy; no secret is on disk ([vault runbook](docs/runbooks/vault.md)). The VM has a
reserved IP, and Snowflake accepts the pipeline's login only from it
([network policy](docs/runbooks/network_policy.md)). The **Databricks jobs are code** too
(`databricks.yml`, an Asset Bundle), and the bundle deploys the notebooks with each approved VM
deploy, so the weekly run makes no Git call
([bundle runbook](docs/runbooks/databricks_bundle.md), [ADR 0011](docs/adr/0011-deploy-notebooks-with-the-bundle.md)).

**Alerts** go to both Slack and Discord ([ADR 0002](docs/adr/0002-alert-channels-slack-and-discord.md)):
- a task failing after its last retry, naming a Databricks quota stop plainly when that's the
  cause ([ADR 0003](docs/adr/0003-databricks-free-edition-limits.md));
- a failed freshness or volume check;
- no successful run by **Monday 12:00 CT**, checked on the VM and again from GitHub Actions;
- one *OK* message per run.

**The run log.** Every run writes one row to `OPS.PIPELINE_RUNS`: state, failed tasks, rows per
layer, dbt results, credits, the model used, the latest FDIC quarter, the complaint match rate and
the data-contract counts. Model monitoring (drift and backtest) goes to `OPS.MODEL_MONITORING`. The view
`OPS.HEALTH_RUNS_LAST_12` is the data behind the future health page
([contract](docs/health_page_contract.md)). What to do for each alert:
[alerts runbook](docs/runbooks/alerts.md).

## Environments

Every component reads `BANK_HEALTH_ENV` (`dev`, `ci` or `prod`). It has no default: if it is
missing or wrong, the DAG fails to load, containers refuse to start, and dbt and the scripts stop.

| | dev | ci | prod |
|---|---|---|---|
| Runs | a separate dev checkout on the PC | GitHub Actions | the Oracle Cloud Arm VM (since the 29 Oct 2026 cutover) |
| Snowflake | `BANK_HEALTH_DEV` (zero-copy clone of prod), role `DEV_ROLE` | temporary schema `BANK_HEALTH_DEV.CI_<run_id>`, role `CI_ROLE`; reads prod | `BANK_HEALTH`, role `BANK_PIPELINE_ROLE` |
| Databricks | catalog `bank_health_dev`, job `bank_health_pipeline_dev` | none | catalog `bank_health`, job `bank_health_pipeline` |
| Airflow | port 8081, own project and metadata database | DAG import check only | port 8080 |
| Can write prod, publish the watchlist, move `@champion` | no | no | yes |

Two independent layers keep dev and CI out of prod: the code checks every write, publish and
model promotion (`ingestion/environment.py`), and Snowflake itself gives `DEV_ROLE` and
`CI_ROLE` no write rights on `BANK_HEALTH` (`snowflake/setup_dev.sql`). Both layers are tested.
Dev also has its own monthly warehouse cap, inside the account-wide cap (both raised for the
Phase 4 dev work until late November 2026; [quota_errors.md](docs/runbooks/quota_errors.md)).
Details and the dev setup: [CONTRIBUTING.md](CONTRIBUTING.md).

## How changes are tested

Every change goes through a branch and a pull request; `main` only moves when all CI checks
pass. On each push and pull request, [GitHub Actions](.github/workflows/ci.yml) runs:

| Check | What it does |
|---|---|
| `lint` | `ruff check` and `ruff format --check` |
| `types` | `mypy` on `ingestion/` and `airflow/dags/` |
| `unit` | all unit tests with coverage; fails under 80% for `ingestion/` and for the label, feature and exclusion logic |
| `dag-import` | builds the Airflow image and loads the DAG as prod and as dev (Cosmos renders the dbt project); a missing `BANK_HEALTH_ENV` must be refused |
| `docker (linux/amd64)`, `docker (linux/arm64)` | builds the custom Airflow image for both platforms (arm64 is the VM); no push |
| `secrets` | gitleaks over the whole git history and the current files |
| `dbt-slim-ci` | when a change touches dbt: builds only the changed models, plus everything downstream, into a throwaway schema, reading unchanged models from prod (`--defer` against the manifest of the latest successful prod run; with no manifest yet, `dbt build --empty`); then checks that the CI login cannot write prod; the schema is dropped at the end. Changes that don't touch dbt pass without using Snowflake |

Latest result: the first CI run (pull request #7, 26 Oct 2026) passed all 8 checks. `dbt-slim-ci` had no prod manifest yet, so it built every model into its throwaway schema (107 passed, 2 warnings, 0 errors), and the CI login was refused every write to prod (10 passed).

Locally, pre-commit runs ruff, whitespace fixes, a private-key check and gitleaks on every
commit. Dependabot proposes dependency updates weekly; each goes through the same CI.

## Testing

Five kinds of tests, each in code, plus the checks above:

| Type | What it checks | Where | Latest result |
|---|---|---|---|
| **Unit** | One function on its own. Also the Phase 2 operations code: alerts to both channels (both succeed, one fails, both fail, the webhook URL never reaches a log), the one-scheduler guard, the Monday 12:00 CT objective across clock changes, freshness, volume thresholds, the run-log row. HTTP sessions, files and clients are replaced with fakes (`FakeSession`, `monkeypatch`, `tmp_path`), so the tests run offline in seconds and never hit a real API. Covers paging, date windows, watermarks, file naming, retry logic, the watchlist export (JSON schema, rounding, not-scored bands, 8-quarter ordering), the scoring rules (bands, new banks and foreign offices not scored, a missing value stays missing, reasons never cite an unreported value), the top-20 release check, the **label, feature and exclusion logic** (`_features.py` run on a local Spark session over hand-made bank histories) and **environment safety** (dev and ci can't write prod, publish or promote, in every code path that writes). Phase 4 added: the Terraform plan guard, the Vault fetch and the container's secret loader, the cleanup and database-password scripts (run on fake folders), the credential expiry check, the per-bank waterfall files, the public-docs scanner, the validation reproduce check, and a check that `databricks.yml` matches the job definition. | `ingestion/tests/` | 484 passed in CI on `main`; coverage: `ingestion/` 94%, label/feature/exclusion logic 100% (6 Nov 2026) |
| **Integration** | Real pieces together: the live FDIC and CFPB APIs, a Databricks Files API upload, list and delete, Snowflake key-pair login and a small `write_pandas` load, and **environment safety at the grant level**: logged in as the dev (or CI) service user, every attempt to write `BANK_HEALTH` is refused by Snowflake. Skipped when credentials are missing. | `tests/integration/` (21 tests) | 19 passed, 2 skipped (CI-only checks, run in GitHub Actions); 26 Oct 2026, against dev |
| **End-to-end** | The whole pipeline after a DAG run: Airflow run state, Snowflake RAW and MARTS row counts, freshness, and numbers checked against the live sources. The DAG's own `verify_pipeline` task repeats the core checks on every run. | `tests/e2e/`, task `verify_pipeline` | Prod run 6 Nov 2026 (all secrets from Vault, the network policy on, the Databricks job managed by the bundle): **65 tasks succeeded in 16 minutes**, 4,257 banks scored (FDIC 2026 Q2), dbt 12 models and 97 tests passed, Databricks 7.5 minutes, 0 data-contract failures. Earlier: 17 passed (20 Oct 2026 run); prod run 26 Oct 2026: 53 tasks succeeded, 4,257 banks scored. Dev run 26 Oct 2026 (2 FDIC quarters, about a month of complaints, into `bank_health_dev` / `BANK_HEALTH_DEV`): 53 tasks succeeded, the 2 prod-only tasks (watchlist, dbt manifest) skipped, 4,257 banks scored with prod's `@champion` read-only |
| **Data quality** | The data itself: unique and not-null keys, relationships, accepted values (including the not-scored bands), value ranges, source freshness, and a capital ratio that isn't reported is never 0 (`tests/assert_unreported_capital_is_null.sql`). Gold and scoring notebooks add their own checks. | dbt tests in `dbt/models/**/_*.yml` (`dbt_utils`, `dbt_expectations`), `dbt/tests/`, and checks in the Databricks notebooks | prod run 6 Nov 2026: 97 tests passed, 0 failed; earlier 96 tests: 94 passed, 2 warned (real outliers in FDIC data), 0 errors (25 Oct 2026, v5) |
| **Release check** | The 20 riskiest scored banks contain no new bank, no foreign-bank office, no 0% or missing Tier 1 ratio and no reason quoting an unusable capital ratio. Runs in the DAG after scoring, before dbt publishes the marts. | `ingestion/sanity_checks.py`, `scripts/sanity_check_top20.py`, task `sanity_check_top20` | passed on v5 scores in Databricks and in Snowflake RAW (25 Oct 2026) |
| **Smoke** | Does it start at all: Airflow containers healthy, the API server answers, the DAG imports with no errors, task order (the environment check first, the release check before dbt). In CI the DAG is also loaded as prod and as dev inside the built image, and must be refused without `BANK_HEALTH_ENV` (`tests/smoke/check_dag_import.py`). | `tests/smoke/` | 7 passed on the dev stack (26 Oct 2026); DAG import check passed for prod and dev, both DAGs, every task with a failure alert (27 Oct 2026) |
| **Browser smoke** | The watchlist page in Chromium (Playwright): add 3 banks, reload and the list persists; a `?certs=` link renders in a fresh browser; sort order; a new bank shows "New bank – not scored"; works with localStorage blocked; no sideways scroll at 375 px. | `tests/browser/` | 7 passed (v5 data, 25 Oct 2026) |

Unit tests use test doubles (fake HTTP sessions, fake Snowflake connections and cursors,
in-memory tables for Spark), so they run offline and never touch a real service.

How to run them:

```bash
pytest                                        # unit tests (offline)
pytest --cov && coverage report --include="ingestion/*" --fail-under=80   # with the coverage gate
pytest tests/integration -m integration       # needs .env credentials (run it in a dev checkout)
pytest tests/smoke -m smoke                   # needs the Airflow stack running
pytest tests/e2e -m e2e                       # after a full DAG run
python -m playwright install chromium         # once
pytest tests/browser -m browser               # watchlist page in a real browser
cd dbt && dbt build                           # models + data tests
```

## Run it yourself

1. **Accounts:** Databricks Free Edition, a Snowflake trial and Docker Desktop. Copy `.env.example`
   to `.env` and fill it in. Secrets stay in `.env` and `keys/`, which git ignores.
2. **Snowflake:** run `snowflake/setup.sql` as ACCOUNTADMIN, then attach your public key to
   `SVC_BANK_PIPELINE`. For dev and CI, run `snowflake/setup_dev.sql` (see CONTRIBUTING.md).
   Set `BANK_HEALTH_ENV=prod` in the production `.env`.
3. **Databricks:** deploy the bundle (`databricks bundle deploy -t <target>`) and run `00_setup` once.
4. **Airflow:** `cd airflow && docker compose up -d`, open http://localhost:8080, then trigger
   `bank_health_weekly`. The first run loads the full history; later runs only add new data.
5. **Power BI:** run `snowflake/powerbi_user.sql`, open `powerbi/BankHealth.pbip`, sign in with
   **Key pair** as `SVC_POWERBI`, then click Refresh. Details are in `powerbi/DASHBOARD_GUIDE.md`.
6. **Watchlist:** the DAG refreshes `watchlist.json` on every prod run, outside the git checkout
   (`data/site/` on the PC, `/srv/bank-health/var/site/` on the VM), so a deploy never meets a
   changed file. To publish: copy it to `site/data/watchlist.json` on a branch and open a pull
   request (or run `python scripts/export_watchlist_data.py`, which writes `site/data/` directly).
   Preview with `python -m http.server` and open http://localhost:8000/watchlist.html.

## Repository layout

```
.github/      CI (ci.yml), deploy to the VM and the Databricks bundle (deploy.yml),
              late-run watchdog, Dependabot
airflow/      Docker Compose stack (prod; docker-compose.dev.yaml adds dev), custom image, DAGs
              bank_health_weekly and bank_health_slo_check
deploy/       deploy.sh and smoke_check.sh (run on the VM by the approved deploy), the Vault fetch
              (vault_secrets.py, bank-health-secrets.service), cleanup and password scripts
infra/        Terraform (import only): oci/, snowflake/, sandbox/ (the create-and-destroy demo)
databricks.yml  the Databricks jobs as code (Asset Bundle)
ops/          credentials.yml: key and token dates for the weekly expiry check (no secrets)
ingestion/    FDIC + CFPB clients, Databricks upload, Snowflake load (+ unit tests)
databricks/   notebooks 00_setup to 05_score (PySpark, MLflow)
snowflake/    setup*.sql (incl. setup_control.sql, setup_network_policy.sql), powerbi_user.sql
dbt/          staging, intermediate and mart models with tests
powerbi/      BankHealth.pbip (TMDL + PBIR), build_report.py, theme, screenshots
watchlist.html  the watchlist page (plain HTML/CSS/JS); index.html is the project page
site/data/    watchlist.json + its schema (README.md)
scripts/      export_watchlist_data.py and helper scripts
tests/        integration, smoke, browser and end-to-end tests
docs/         workflow PDF, end-to-end run report, screenshots, runbooks/, adr/, health page contract
```

## Documentation

- **Decisions:** [architecture decision records](docs/adr/) (0001–0010: the Oracle VM and runner,
  alert channels, Databricks limits, Snowflake with a PostgreSQL mirror, write-audit-publish,
  incremental loads, data contracts, monitoring thresholds, gated promotion, Terraform import only).
- **Operations:** [runbook index](docs/runbooks/README.md) (find the page by the alert you see) and
  [service levels](docs/slos.md).
- **Security:** [SECURITY.md](SECURITY.md): who can do what, where secrets live, network exposure,
  what to do if something leaks.
- **Model:** [model card](docs/model_card.md); [validation pack](docs/validation/README.md) for an
  independent reviewer (scope, 20 checks, report template, `scripts/validation_reproduce.py`);
  [yearly review checklist](docs/model_review_checklist.md).
- **dbt docs:** built and checked, not published yet ([how](docs/dbt_docs_publishing.md)).
- **Plans:** [Phase 3](docs/phase3_plan.md), [Phase 4](docs/phase4_plan.md), [roadmap](docs/ROADMAP.md).

## Data quality and loading

- **Data contracts.** Every downloaded file is checked against its contract
  (`ingestion/contracts/`: fields, types, allowed nulls, code lists) before it reaches bronze. A
  removed, renamed or retyped field fails the run; a new field or code value warns. Prod runs in
  enforce mode since 3 Nov 2026 (after clean warn-mode runs); the counts go in the run log.
- **Idempotent loading.** Silver merges on its keys (newest load wins); the incremental marts
  merge only changed rows; the marts are built and tested in `MARTS_NEXT` and swapped in only if
  every critical test passed (write, audit, publish). Checked in dev: the same week loaded twice,
  the same period backfilled twice, and incremental vs full refresh left **every table identical**
  (row counts and checksums; bronze on distinct keys).
- **Backfill.** Any past period can be redone from the Airflow trigger form or
  `scripts/backfill.py`; it never moves the watermarks and never retrains
  ([runbook](docs/runbooks/backfill.md)).
- **Complaint matching quality.** CFPB names companies, the FDIC banks. A one-time audit of 250
  companies (labels proposed by Claude Code and reviewed by Martins, 3 Nov 2026) measured
  precision 92.9% by company (95% interval 86.1–96.5%) and 99.9% by complaint volume, and recall
  94.8% by complaint volume. The fixes it led to (two missed banks, Bread Financial and USAA; six
  wrong holding-company matches; a sense check on small banks) raise the share of complaints
  matched to a bank from 30.0% to 31.7%
  ([results](docs/investigations/e01_results.md)). Every run logs the match rate and alerts if it
  drops more than 2 points.

## Data sources

- FDIC BankFind Suite API, public domain: <https://api.fdic.gov/banks/>
- CFPB Consumer Complaint Database, CC0: <https://www.consumerfinance.gov/data-research/consumer-complaints/>

---

Built by **Martins Ogiekpolor** · [github.com/martinogie](https://github.com/martinogie) · Built with
AI-assisted coding ([Claude Code](https://claude.com/claude-code), listed as a contributor); the design,
analysis and review are my own. MIT licence.

Third-party parts keep their own licences: `airflow/docker-compose.yaml` is adapted from Apache
Airflow's official file (Apache License 2.0, header kept); the site's fonts, Inter and Newsreader, are
under the SIL Open Font License 1.1 ([site/public/licenses/fonts.txt](site/public/licenses/fonts.txt));
FDIC data is a US government work and CFPB complaint data is CC0.
