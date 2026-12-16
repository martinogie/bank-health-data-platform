"""
### Bank Health — weekly pipeline

Every Monday 06:00 America/Chicago. Every task is safe to re-run (clear it, or the whole run).

**Environment:** `BANK_HEALTH_ENV` (dev or prod, set in the Compose file) decides the Snowflake
database, Databricks catalog and job, and dbt target. It is required: if it is missing or wrong,
this DAG fails to load. Only prod publishes the watchlist and the dbt manifest.

| Task | What it does | Why a re-run is safe |
|---|---|---|
| `check_environment` | logs the environment; checks the Snowflake session is in that environment's database; in prod, stops unless this machine is the one named in `CONTROL.PROD_SCHEDULER` (one scheduler only) | read-only |
| `check_backfill` | weekly run, or a backfill? Checks the backfill dates (below) before anything is downloaded | read-only |
| `download_fdic` | new FDIC quarters (last 2 re-pulled for amendments), institutions, failures. Backfill: only the chosen quarters | fixed file names; complete quarters already on disk are reused |
| `download_cfpb` | complaints since the watermark (30-day look-back), credit bureaus excluded. Backfill: only the chosen dates | complete months already on disk are reused |
| `check_contracts` | each fresh file against its data contract (`ingestion/contracts/`) before anything reaches bronze; saves the observed schema. `CONTRACTS_MODE=enforce` fails the run on a breaking change; `warn` only reports | read-only on the data; schema files are new each run |
| `upload_raw` | fresh files and their schema files -> Databricks Volume; reused files only if the Volume lacks them | uploads overwrite |
| `save_watermarks` | remember how far we got (after the upload succeeded). Backfill: not moved | writes the same values again |
| `decide_retrain` | retrain only if a new FDIC quarter arrived or `retrain_model` is true. Backfill: never | pure decision |
| `sync_databricks_job` | Check the notebooks `databricks bundle deploy` uploaded are there (prod: the VM deploy; dev: from a checkout; ADR 0011) and the job exists (its definition is the bundle's, `databricks.yml`). Read-only: no Git folder or Repos API call | idempotent (GETs only) |
| `run_databricks_job` | bronze -> silver -> gold -> train (only if `decide_retrain` says so) -> score -> monitor | Auto Loader checkpoints; silver/gold/scores overwrite; job allows 1 run at a time. Databricks refusing to start the run (nothing ran): retried every 2 h for up to 24 h; other errors: 1 retry |
| `load_snowflake` | Databricks exports -> Snowflake `RAW` | each table replaced by an atomic swap |
| `sanity_check_top20` | fails if the 20 riskiest scored banks include a new bank, a foreign-bank office or a 0% capital ratio | read-only |
| `prepare_marts` | write, audit, publish: clone MARTS into MARTS_NEXT; `full_refresh=true` rebuilds the incremental marts | MARTS_NEXT is recreated; MARTS untouched |
| `dbt_build` | Cosmos: one task per dbt model with its tests, plus source freshness. Marts are built in MARTS_NEXT; `fct_bank_quarter` and `fct_complaints` merge only new or changed rows | dbt rebuilds models; incremental merges are idempotent |
| `publish_marts` | only if every model and critical test passed: grant the readers on MARTS_NEXT, then swap it with MARTS | a re-run after a swap would swap back: clear `prepare_marts` and downstream instead |
| `dbt_docs_generate` | dbt docs site (for GitHub Pages) | regenerates files |
| `publish_dbt_manifest` | prod only: upload `manifest.json` to `@BANK_HEALTH.RAW.DBT_ARTIFACTS` for dbt slim CI | overwrites the file |
| `verify_pipeline` | end-to-end checks in Snowflake | read-only |
| `collect_metrics` | row counts per layer (Databricks notebook summaries, Snowflake MARTS), latest FDIC quarter | read-only |
| `check_freshness` | MARTS rebuilt in this run, the FDIC quarter expected for today, scored banks in range | read-only |
| `check_volumes` | rows added to bronze per source vs the usual (0, under 50% or over 3x alerts; a backfill only reports them); silver, gold, marts and scored banks vs the median of the last 4 successful weekly runs; the share of complaints matched to a bank (alert if more than 2 points below the usual) (`ingestion/volume_checks.py`) | read-only |
| `check_model` | model monitoring (`07_monitor`): PSI of the score and features vs the previous 4 quarters and vs 2001–2019, the backtest from 2020 -> `OPS.MODEL_MONITORING`; a MODEL message when alerts are on (`MODEL_MONITOR_ALERTS`). Never fails the run | replaces this run's rows |
| `check_credentials` | Databricks token expiry (token API) and the dates in `ops/credentials.yml`: an EXPIRING message for anything due within 14 days. Never fails the run | read-only |
| `export_watchlist` | prod only: refresh `watchlist.json` and `waterfalls/<cert>.json` in `WATCHLIST_DIR` (outside the git checkout) for the watchlist page | waterfall folder swapped in first, then the file replaced atomically |
| `record_run` | always runs last (even after failures): one `OPS.PIPELINE_RUNS` row; the weekly success message | updates this run's row; a run resumed after a fix keeps its first start and lists the earlier attempts (`ROWS_DETAIL:attempts`) |

**Alerts** (Slack and Discord, `ingestion/alerts.py`): any task failing after its last retry, the
freshness and volume checks, a run not finished by Monday 12:00 CT (`bank_health_slo_check`), and
one success message per run. Response guide: `docs/runbooks/alerts.md`.

**Redo a past period (backfill):** Trigger, fill in the FDIC quarter dates and/or the CFPB dates,
Trigger (or `scripts/backfill.py`; `docs/runbooks/backfill.md`). Every step runs as usual for that
period only. Rules (`ingestion/backfill.py`): each range needs both dates, from <= to, nothing in
the future or newer than what the weekly run has loaded; the watermarks are never moved; the
model is never retrained; in prod, no backfills on Mondays. One run at a time (max_active_runs=1),
so a backfill never runs alongside the weekly run.

The model retrains automatically when a new FDIC quarter arrives; trigger with
`{"retrain_model": true}` to force a retrain. A retrained model is registered as `@candidate`;
scoring keeps using `@champion` until a person reviews the candidate and promotes it
(docs/runbook.md).
"""

from __future__ import annotations

import os
from datetime import date, timedelta
from pathlib import Path

import pendulum
from airflow.providers.databricks.operators.databricks import DatabricksRunNowOperator
from airflow.providers.standard.operators.bash import BashOperator
from airflow.sdk import Asset, Param, Variable, dag, task
from cosmos import DbtTaskGroup, ExecutionConfig, ProfileConfig, ProjectConfig, RenderConfig
from cosmos.constants import LoadMode, SourceRenderingBehavior, TestBehavior

from ingestion import databricks_refusal, environment
from ingestion.alerts import AlreadyReported, task_failure_callback
from ingestion.site_publish import WEEKLY_SUCCESS_ASSET


class RunNowWaitingOutRefusals(DatabricksRunNowOperator):
    """DatabricksRunNowOperator that waits out a refusal to START the run (ingestion/databricks_refusal.py).

    Databricks refused to start the job (FEATURE_DISABLED "disabled temporarily", or 429): re-raise,
    so Airflow retries in REFUSAL_RETRY_DELAY, for up to REFUSAL_RETRIES tries; one RETRYING message
    per run. Any other error, or one after the run was created: one retry, then fail at once."""

    def execute(self, context):
        try:
            return super().execute(context)
        except Exception as err:
            from airflow.sdk.exceptions import AirflowFailException

            ti = context["ti"]
            text = f"{type(err).__name__}: {err}"
            started = self.run_id is not None
            if databricks_refusal.is_start_refusal(text, run_started=started):
                databricks_refusal.notify_once(
                    dag_id=ti.dag_id,
                    task_id=ti.task_id,
                    run_id=ti.run_id,
                    try_number=ti.try_number,
                    max_tries=getattr(ti, "max_tries", None),
                    error=text,
                    already_sent_for=lambda: Variable.get(databricks_refusal.NOTICE_VARIABLE, default=None),
                    mark_sent=lambda run_id: Variable.set(databricks_refusal.NOTICE_VARIABLE, run_id),
                )
                raise
            if databricks_refusal.give_up_now(text, run_started=started, try_number=ti.try_number):
                raise AirflowFailException(text) from err  # no more tries: don't spend compute again
            raise


# Fails the DAG import (shown in the Airflow UI) if BANK_HEALTH_ENV is missing or invalid, or if
# .env belongs to another environment. Nothing runs with a guessed environment.
ENV = environment.settings()
if ENV.databricks_job_name is None or ENV.databricks_catalog is None:
    raise environment.EnvironmentMismatch(
        f"BANK_HEALTH_ENV={ENV.name}: the pipeline DAG runs in dev or prod, not {ENV.name}"
    )

RAW_DIR = Path("/opt/airflow/data/raw")
SITE_DATA = Path("/opt/airflow/site/data")  # WATCHLIST_DIR on the host (docker-compose.yaml)
DBT_DIR = "/opt/airflow/dbt"
DBT_BIN = os.environ.get("DBT_EXECUTABLE", "/home/airflow/dbt_venv/bin/dbt")
TZ = "America/Chicago"
CATALOG = ENV.databricks_catalog
JOB_NAME = ENV.databricks_job_name

# Airflow Variables used as watermarks (visible under Admin -> Variables)
FDIC_WATERMARK = "fdic_last_repdte"  # e.g. "2026-06-30"
CFPB_WATERMARK = "cfpb_last_date_received"  # e.g. "2026-10-18"

# The Trigger form. Empty dates (the default, and every scheduled run) mean the normal weekly run.
BACKFILL_SECTION = "Redo a past period (backfill): leave empty for the normal weekly run"
OPTIONS_SECTION = "Other options"
BACKFILL_FIELDS = (
    (
        "backfill_fdic_from",
        "FDIC quarters: from",
        "First quarter-end to redo, e.g. 2026-03-31. Quarters end on Mar 31, Jun 30, Sep 30 and Dec 31.",
    ),
    (
        "backfill_fdic_to",
        "FDIC quarters: to",
        "Last quarter-end to redo, e.g. 2026-06-30. Not newer than the newest quarter already loaded.",
    ),
    (
        "backfill_cfpb_from",
        "CFPB complaints: from",
        "First day of complaints (date received) to redo, e.g. 2026-09-01. At most 3 years back.",
    ),
    (
        "backfill_cfpb_to",
        "CFPB complaints: to",
        "Last day to redo, e.g. 2026-09-30. Not after the last day already loaded.",
    ),
)


def _as_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


# ------------------------------------------------------------------ helpers for the Phase 2 tasks
class _snowflake_cursor:
    """`with _snowflake_cursor() as cur:` (the account is in the login URL, so connector logs are quiet)."""

    def __enter__(self):
        import logging

        from airflow.providers.snowflake.hooks.snowflake import SnowflakeHook

        logging.getLogger("snowflake").setLevel(logging.ERROR)
        self.conn = SnowflakeHook(snowflake_conn_id="snowflake_default").get_conn()
        return self.conn.cursor()

    def __exit__(self, *exc):
        self.conn.close()
        return False


def _collect_metrics(ti) -> dict:
    """Current counts, JSON-safe. Each source is optional: a failed run has fewer of them."""
    from ingestion import run_log
    from ingestion.databricks_jobs import DatabricksAPI

    out: dict = {"layers": {}, "marts": None, "latest_quarter": None}
    run_id = ti.xcom_pull(task_ids="run_databricks_job", key="run_id")
    if run_id:
        try:
            api = DatabricksAPI.from_env()
            out["layers"] = run_log.layer_rows(run_log.databricks_outputs(api, run_id))
            out["databricks_minutes"] = run_log.job_run_minutes(api, run_id)
        except Exception as exc:
            print(f"Databricks summaries not available: {type(exc).__name__}")
    try:
        with _snowflake_cursor() as cur:
            out["marts"] = run_log.marts_counts(cur)
            out["latest_quarter"] = str(run_log.latest_fdic_quarter(cur))
    except Exception as exc:
        print(f"Snowflake counts not available: {type(exc).__name__}")
    layers, marts = out["layers"], out["marts"] or {}
    out["current"] = {
        "BRONZE_ROWS": layers.get("BRONZE_ROWS"),
        "SILVER_ROWS": layers.get("SILVER_ROWS"),
        "GOLD_ROWS": layers.get("GOLD_ROWS"),
        "MARTS_ROWS": sum(marts.values()) if marts else None,
        "SCORED_BANKS": marts.get("MART_EARLY_WARNING"),
    }
    print("metrics:", out["current"])
    return out


def _task_states(dag_id: str, run_id: str) -> dict[str, str | None]:
    """{task_id: state} for this run, through the Task SDK (tasks can't read the metadata DB)."""
    from airflow.sdk.execution_time.task_runner import RuntimeTaskInstance

    states = RuntimeTaskInstance.get_task_states(dag_id=dag_id, run_ids=[run_id])
    inner = states.get(run_id, states) if isinstance(states, dict) else {}
    return {str(k): (str(v) if v is not None else None) for k, v in inner.items()}


def _run_failed_class():
    """RunFailed: no retry (AirflowFailException), no second alert (AlreadyReported)."""
    from airflow.sdk.exceptions import AirflowFailException

    class RunFailed(AlreadyReported, AirflowFailException):
        pass

    return RunFailed


RunFailed = _run_failed_class()


def _record_run() -> dict:
    from airflow.sdk import get_current_context

    from ingestion import run_log, scheduler_guard
    from ingestion.alerts import notify

    ctx = get_current_context()
    ti, dag_run = ctx["ti"], ctx["dag_run"]
    host = os.environ.get("PROD_HOST_ID") or None
    with _snowflake_cursor() as cur:
        if ENV.is_prod:
            try:
                scheduler_guard.check(cur, host)
            except scheduler_guard.SchedulerNotAuthorized as exc:
                print(f"Not the prod scheduler, nothing recorded: {exc}")
                # check_environment already failed (and alerted) on this machine; end red, not green
                raise RunFailed("not the prod scheduler; nothing recorded") from None
        state, failed = run_log.run_outcome(_task_states(dag_run.dag_id, dag_run.run_id), ti.task_id)
        metrics = ti.xcom_pull(task_ids="collect_metrics") or _collect_metrics(ti)
        volume = ti.xcom_pull(task_ids="check_volumes", key="volume_result") or {}
        ended = pendulum.now("UTC")
        warehouse = os.environ.get("SNOWFLAKE_WAREHOUSE", "")
        try:
            dbt = run_log.dbt_counts(cur, dag_run.run_id)
        except Exception as exc:
            print(f"dbt results not available: {type(exc).__name__}")
            dbt = {}
        # A run resumed after a fix (tasks cleared) keeps its first start and its earlier attempts;
        # without this the resume replaced the failed row (run_log.resume_info).
        first_start, resume = run_log.resume_info(
            run_log.prior_attempt(cur, dag_run.run_id), dag_run.start_date
        )
        if resume:
            print(
                f"resumed run: first started {first_start}, {len(resume['attempts'])} earlier attempt(s) kept"
            )
        credits = run_log.credits_used(cur, warehouse, first_start, ended) if first_start else None
        row = run_log.build_row(
            run_id=dag_run.run_id,
            environment=ENV.name,
            host_id=host or (None if ENV.is_prod else "dev"),
            dag_id=dag_run.dag_id,
            started_at=first_start or ended,  # STARTED_AT is NOT NULL
            # SLO_MET only for scheduled runs; manual runs (tests, cutover) record NULL
            scheduled=str(getattr(dag_run.run_type, "value", dag_run.run_type)).lower() == "scheduled",
            ended_at=ended,
            state=state,
            failed_tasks=failed,
            layers=metrics.get("layers"),
            marts=metrics.get("marts"),
            dbt=dbt,
            credits=credits,
            latest_quarter=metrics.get("latest_quarter"),
            volume_anomalies=volume.get("anomalies"),
            backfill=ti.xcom_pull(task_ids="check_backfill"),
            contracts=ti.xcom_pull(task_ids="check_contracts"),
            databricks_minutes=metrics.get("databricks_minutes"),
            resume=resume,
        )
        run_log.write_row(cur, row)
        backfilled = run_log.backfill_final_credits(cur, warehouse, ended)
    print(
        f"recorded {dag_run.run_id}: {state}, failed {failed or 'none'}; final credits filled for {backfilled} run(s)"
    )
    if state == "success":
        from ingestion.data_contracts import summary_line

        title, lines = run_log.success_message(row)
        contract_line = summary_line(ti.xcom_pull(task_ids="check_contracts"))
        notify(title, lines + [contract_line] if contract_line else lines)
    if state == "failed":
        # record_run is the run's last task and succeeds after failures (all_done), which would
        # make Airflow show the whole run as a success. Fail it, so the run is red in Airflow;
        # the failed task already alerted, so this doesn't alert again (AlreadyReported).
        raise RunFailed(
            f"run failed: {', '.join(failed) or 'an upstream task'}; recorded in OPS.PIPELINE_RUNS"
        )
    return {"recorded": True, "state": state, "failed_tasks": failed}


@dag(
    dag_id="bank_health_weekly",
    schedule="0 6 * * 1",
    start_date=pendulum.datetime(2026, 10, 1, tz=TZ),
    catchup=False,
    max_active_runs=1,
    default_args={
        "retries": 2,
        "retry_delay": timedelta(minutes=5),
        "on_failure_callback": task_failure_callback,  # alert once, after the last retry
    },
    description="Weekly bank data pipeline. To redo a past period, Trigger and fill in the backfill dates.",
    params={
        **{
            name: Param(
                None,
                type=["null", "string"],
                format="date",
                title=title,
                description=text,
                section=BACKFILL_SECTION,
            )
            for name, title, text in BACKFILL_FIELDS
        },
        "retrain_model": Param(
            False,
            type="boolean",
            title="Retrain the model",
            description="Retrain and register a new @candidate model. Not allowed in a backfill.",
            section=OPTIONS_SECTION,
        ),
        "full_refresh": Param(
            False,
            type="boolean",
            title="Rebuild the incremental marts in full",
            description="fct_bank_quarter and fct_complaints are rebuilt from scratch instead of merged.",
            section=OPTIONS_SECTION,
        ),
    },
    doc_md=__doc__,
    tags=["bank-health", ENV.name, "fdic", "cfpb", "databricks", "snowflake", "dbt"],
)
def bank_health_weekly():
    @task(
        retries=0,
        doc_md="First task of every run: log the environment (names only) and check that the "
        "Snowflake connection is in this environment's database. Read-only.",
    )
    def check_environment() -> dict:
        import logging

        from airflow.providers.snowflake.hooks.snowflake import SnowflakeHook

        from ingestion.snowflake_load import check_target_database

        print("BANK_HEALTH_ENV:", environment.describe())
        logging.getLogger("snowflake").setLevel(logging.ERROR)  # login URL contains the account
        conn = SnowflakeHook(snowflake_conn_id="snowflake_default").get_conn()
        try:
            database = check_target_database(conn)
        finally:
            conn.close()
        print(f"Snowflake session database: {database}")
        host = os.environ.get("PROD_HOST_ID") or None
        if ENV.is_prod:
            # One scheduler only: stop here unless CONTROL.PROD_SCHEDULER names this machine.
            from ingestion import scheduler_guard

            with _snowflake_cursor() as cur:
                host = scheduler_guard.check(cur, host)
            print(f"Prod scheduler: this machine ({host}) is the one assigned in {scheduler_guard.TABLE}")
        return {"env": ENV.name, "snowflake_database": database, "databricks_catalog": CATALOG, "host": host}

    @task(
        retries=0,  # wrong dates don't fix themselves
        doc_md="Weekly run or backfill? With no backfill dates in the trigger form (every scheduled run): "
        "the weekly run. With dates: checks them (ingestion/backfill.py) against today and the watermarks, "
        "and fails with every reason before anything is downloaded. Refuses runs made by Airflow's own "
        "Backfill (they would only repeat plain weekly runs). Read-only.",
    )
    def check_backfill() -> dict:
        from airflow.sdk import get_current_context
        from airflow.sdk.exceptions import AirflowFailException

        from ingestion import backfill

        ctx = get_current_context()
        run_type = ctx["dag_run"].run_type
        try:
            plan = backfill.plan(
                dict(ctx["params"]),
                pendulum.now(TZ).date(),
                _as_date(Variable.get(FDIC_WATERMARK, default=None)),
                _as_date(Variable.get(CFPB_WATERMARK, default=None)),
                ENV.is_prod,
                run_type=str(getattr(run_type, "value", run_type)).lower(),
            )
        except backfill.BackfillRefused as exc:
            raise AirflowFailException(str(exc)) from None
        print(backfill.describe(plan))
        return plan

    @task(
        doc_md="FDIC: new quarters (+ last 2 refreshed), institutions, failures -> data/raw/fdic. "
        "Complete quarters already on disk are reused, so retries are cheap. Backfill: downloads only "
        "the chosen quarters again, and leaves the watermark where it is."
    )
    def download_fdic(plan: dict) -> dict:
        from ingestion import fdic

        today = pendulum.now(TZ).date()
        out = RAW_DIR / "fdic"
        last = _as_date(Variable.get(FDIC_WATERMARK, default=None))
        if plan["mode"] == "backfill":
            fresh = fdic.download_financials([date.fromisoformat(q) for q in plan["fdic_quarters"]], out)
            unchanged = plan["fdic_watermark"]
            return {
                "fresh": [str(p) for p in fresh],
                "cached": [],
                "watermark": unchanged,
                "previous": unchanged,
            }
        latest = fdic.latest_financials_quarter()
        quarters = fdic.quarters_to_download(last, latest)
        to_fetch, cached = fdic.split_cached_quarters(quarters, out, latest)
        fresh = fdic.download_financials(to_fetch, out)
        fresh.append(fdic.download_institutions(out, today))
        fresh.append(fdic.download_failures(out, today))
        return {
            "fresh": [str(p) for p in fresh],
            "cached": [str(p) for p in cached],
            "watermark": latest.isoformat(),
            "previous": last.isoformat() if last else None,
        }

    @task(
        doc_md="Retrain only when a new FDIC quarter has arrived (about quarterly) or when the run is "
        "triggered with retrain_model=true; other weeks just re-score with @champion. "
        "Text values like 'False'/'false'/'0' count as false."
    )
    def decide_retrain(fdic_result: dict, plan: dict) -> str:
        from airflow.sdk import get_current_context

        from ingestion.pipeline_flags import should_retrain

        if plan["mode"] == "backfill":
            print("backfill: no retrain; scoring uses @champion")
            return "false"
        requested = get_current_context()["params"].get("retrain_model", False)
        previous = _as_date(fdic_result["previous"])
        latest = date.fromisoformat(fdic_result["watermark"])  # always set by download_fdic
        retrain = should_retrain(requested, previous, latest)
        print(
            f"retrain_model param={requested!r}, previous quarter={previous}, latest={latest} -> retrain={retrain}"
        )
        return "true" if retrain else "false"

    @task(
        doc_md="CFPB complaints since the watermark (bureaus excluded) -> data/raw/cfpb. "
        "Complete months already on disk are reused. Backfill: downloads only the chosen dates again, "
        "and leaves the watermark where it is."
    )
    def download_cfpb(plan: dict) -> dict:
        from ingestion import cfpb

        today = pendulum.now(TZ).date()
        if plan["mode"] == "backfill":
            result: dict[str, list[Path]] = {"fresh": [], "cached": []}
            if plan["cfpb_from"]:
                result = cfpb.download_range(
                    date.fromisoformat(plan["cfpb_from"]),
                    date.fromisoformat(plan["cfpb_to"]),
                    RAW_DIR / "cfpb",
                )
            return {
                "fresh": [str(p) for p in result["fresh"]],
                "cached": [],
                "watermark": plan["cfpb_watermark"],
            }
        last = _as_date(Variable.get(CFPB_WATERMARK, default=None))
        result = cfpb.download_complaints(last, today, RAW_DIR / "cfpb")
        return {
            "fresh": [str(p) for p in result["fresh"]],
            "cached": [str(p) for p in result["cached"]],
            "watermark": (today - timedelta(days=1)).isoformat(),
        }

    @task(
        retries=0,  # a broken contract won't fix itself on a retry
        doc_md="Check each freshly downloaded file against its data contract (ingestion/contracts/*.yml) "
        "before anything reaches bronze, and save each file's observed schema under data/raw/_schemas. "
        "CONTRACTS_MODE=enforce fails the run (with an alert naming the field) on a breaking change; "
        "warn mode reports what would fail and carries on, and is fail-open: an error inside the "
        "checker itself is a warning, never a failure. Warnings go in the success message.",
    )
    def check_contracts(fdic_result: dict, cfpb_result: dict) -> dict:
        from airflow.sdk.exceptions import AirflowFailException

        from ingestion import data_contracts as dc  # stdlib-only at import, so this can't fail

        # warn mode is fail-open: run_checks never raises in it, even if the checker itself breaks
        try:
            return dc.run_checks(
                fdic_result["fresh"] + cfpb_result["fresh"],
                os.environ.get("CONTRACTS_MODE", "enforce"),
                RAW_DIR / "_schemas",
                pendulum.now("UTC").strftime("%Y%m%dT%H%M%S"),
            )
        except dc.ContractViolation as exc:  # enforce mode only
            raise AirflowFailException(str(exc)) from None

    @task(doc_md="Upload fresh files to the Databricks Volume; reused files only if the Volume lacks them.")
    def upload_raw(fdic_result: dict, cfpb_result: dict, contracts: dict) -> dict:
        from ingestion.databricks_files import DatabricksFiles

        dbx = DatabricksFiles.from_env()
        # the schema files go to _schemas/ in the Volume, outside the folders Auto Loader reads
        fresh = [Path(p) for p in fdic_result["fresh"] + cfpb_result["fresh"] + contracts["schema_files"]]
        cached = [Path(p) for p in fdic_result["cached"] + cfpb_result["cached"]]
        uploaded = dbx.upload_files(fresh, RAW_DIR)
        backfilled = dbx.upload_if_missing(cached, RAW_DIR)
        return {
            "fresh_uploaded": len(uploaded),
            "cached_uploaded": len(backfilled),
            "cached_already_in_volume": len(cached) - len(backfilled),
        }

    @task(
        doc_md="Advance the FDIC and CFPB watermarks once the files are safely in Databricks. "
        "Backfill: the watermarks are not touched (they only ever move forward, with the weekly run)."
    )
    def save_watermarks(fdic_result: dict, cfpb_result: dict, upload_result: dict, plan: dict) -> dict:
        if plan["mode"] == "backfill":
            print(
                f"backfill: watermarks not moved (FDIC {fdic_result['watermark']}, CFPB {cfpb_result['watermark']})"
            )
            return {"fdic": fdic_result["watermark"], "cfpb": cfpb_result["watermark"]}
        Variable.set(FDIC_WATERMARK, fdic_result["watermark"])
        Variable.set(CFPB_WATERMARK, cfpb_result["watermark"])
        return {"fdic": fdic_result["watermark"], "cfpb": cfpb_result["watermark"]}

    @task(
        doc_md="Check the notebooks the Databricks Asset Bundle deployed are there (prod: by the VM "
        "deploy, deploy/bundle_deploy.sh; dev: `databricks bundle deploy -t dev`) and the job exists "
        "(ADR 0011). Read-only: no Git folder pull, so no Repos API 429. If the notebooks are missing, "
        "the error says how to deploy them.",
        execution_timeout=timedelta(minutes=10),
    )
    def sync_databricks_job() -> int:
        from ingestion import databricks_jobs as dj

        api = dj.DatabricksAPI.from_env()
        # both: check the bundle-deployed notebooks (ADR 0011)
        dj.sync_notebooks(api, ENV)
        # The job definition is the bundle's (databricks.yml); only check it exists, never rewrite it.
        return dj.existing_job_id(api, JOB_NAME or "")

    run_databricks_job = RunNowWaitingOutRefusals(
        task_id="run_databricks_job",
        doc_md="Run job bank_health_pipeline (bronze -> silver -> gold -> train if decide_retrain says so -> "
        "score) on serverless and wait. If Databricks refuses to start the run (FEATURE_DISABLED "
        "'disabled temporarily', or 429), nothing ran: it tries again every 2 hours for up to 24 hours, "
        "with one RETRYING message. Any other failure: one retry only, to protect the Free Edition "
        "daily quota (docs/runbooks/quota_errors.md).",
        databricks_conn_id="databricks_default",
        job_name=JOB_NAME,
        job_parameters={
            "catalog": CATALOG,
            "env": ENV.name,
            "retrain": "{{ ti.xcom_pull(task_ids='decide_retrain') }}",
        },
        wait_for_termination=True,
        polling_period_seconds=60,
        # Up to 24 h of start refusals (nothing runs); other errors stop after one retry (the class)
        retries=databricks_refusal.REFUSAL_RETRIES,
        retry_delay=databricks_refusal.REFUSAL_RETRY_DELAY,
        execution_timeout=timedelta(hours=3),
    )

    @task(doc_md="Load Databricks Parquet exports into Snowflake RAW (atomic swap per table).")
    def load_snowflake() -> dict:
        from airflow.providers.snowflake.hooks.snowflake import SnowflakeHook

        from ingestion.databricks_files import DatabricksFiles
        from ingestion.snowflake_load import load_all

        conn = SnowflakeHook(snowflake_conn_id="snowflake_default").get_conn()
        try:
            return load_all(conn, DatabricksFiles.from_env())
        finally:
            conn.close()

    @task(
        retries=0,
        doc_md="Release guardrail on RAW.ML_RISK_SCORES, before dbt publishes the marts: the 20 riskiest "
        "scored banks must not include a new bank, a foreign-bank office, a 0% or missing Tier 1 "
        "leverage ratio, or a reason quoting an unusable capital ratio. Fails with the list of problems.",
    )
    def sanity_check_top20() -> dict:
        import logging

        from airflow.providers.snowflake.hooks.snowflake import SnowflakeHook

        from ingestion import sanity_checks

        logging.getLogger("snowflake").setLevel(logging.ERROR)  # login URL contains the account
        conn = SnowflakeHook(snowflake_conn_id="snowflake_default").get_conn()
        try:
            cur = conn.cursor()
            try:
                return sanity_checks.run(cur, "RAW.ML_RISK_SCORES")
            finally:
                cur.close()
        finally:
            conn.close()

    dbt_build = DbtTaskGroup(
        group_id="dbt_build",
        project_config=ProjectConfig(DBT_DIR),
        profile_config=ProfileConfig(
            profile_name="bank_health",
            target_name=ENV.dbt_target,
            profiles_yml_filepath=f"{DBT_DIR}/profiles.yml",
        ),
        execution_config=ExecutionConfig(dbt_executable_path=DBT_BIN),
        # dbt packages are installed once into dbt/dbt_packages (`dbt deps`), so neither
        # parsing nor each task needs to download them again.
        render_config=RenderConfig(
            load_method=LoadMode.DBT_LS,
            dbt_deps=False,
            test_behavior=TestBehavior.AFTER_EACH,
            source_rendering_behavior=SourceRenderingBehavior.WITH_TESTS_OR_FRESHNESS,
            should_detach_multiple_parents_tests=True,
        ),
        # AIRFLOW_RUN_ID tags every dbt result in OPS.DBT_RESULTS (macros/record_dbt_results.sql).
        # marts_schema: write, audit, publish. The marts are built and tested in MARTS_NEXT (a clone
        # made by prepare_marts); publish_marts swaps it in only if every critical test passed.
        operator_args={
            "install_deps": False,
            "env": {"AIRFLOW_RUN_ID": "{{ run_id }}"},
            "append_env": True,
            "vars": {"marts_schema": "MARTS_NEXT"},
        },
        default_args={"retries": 1, "on_failure_callback": task_failure_callback},
    )

    @task(
        retries=1,
        doc_md="Write, audit, publish, step 1: clone MARTS into MARTS_NEXT (zero-copy) for dbt to build "
        "and test in. With full_refresh=true, or for an incremental mart that has no _ROW_HASH yet, "
        "that mart is dropped from the clone so dbt rebuilds it in full. The published MARTS is not "
        "touched. Safe to re-run: MARTS_NEXT is recreated.",
    )
    def prepare_marts() -> dict:
        from airflow.sdk import get_current_context

        from ingestion import marts_publish

        full = bool(get_current_context()["params"].get("full_refresh", False))
        with _snowflake_cursor() as cur:
            out = marts_publish.prepare(cur, ENV.snowflake_database, full_refresh=full)
        print(out)
        return out

    @task(
        retries=1,
        doc_md="Write, audit, publish, step 3: runs only if every dbt model and critical test passed. "
        "Grants the readers (prod: BANK_REPORTER_ROLE for Power BI, CI_ROLE for slim CI) on MARTS_NEXT, "
        "then swaps it with MARTS in one step, so readers never lose access. Last week's marts stay in "
        "MARTS_NEXT until the next run (rollback: swap again; docs/runbooks/marts_publish.md).",
    )
    def publish_marts() -> dict:
        from ingestion import marts_publish

        with _snowflake_cursor() as cur:
            out = marts_publish.publish(cur, ENV.snowflake_database, marts_publish.READERS[ENV.name])
        print(out)
        return out

    dbt_docs_generate = BashOperator(
        task_id="dbt_docs_generate",
        doc_md="Generate the dbt docs site (models, tests, lineage) into dbt/target.",
        bash_command=f"cd {DBT_DIR} && {DBT_BIN} docs generate --profiles-dir . --target {ENV.dbt_target} "
        "--target-path target",
    )

    @task(doc_md="End-to-end checks in Snowflake: tables populated, fresh and consistent.")
    def verify_pipeline(watermarks: dict) -> dict:
        from airflow.providers.snowflake.hooks.snowflake import SnowflakeHook

        hook = SnowflakeHook(snowflake_conn_id="snowflake_default")
        tables = [
            "RAW.FDIC_FINANCIALS",
            "RAW.FDIC_INSTITUTIONS",
            "RAW.FDIC_FAILURES",
            "RAW.CFPB_COMPLAINTS",
            "RAW.ML_RISK_SCORES",
            "MARTS.DIM_BANK",
            "MARTS.FCT_BANK_QUARTER",
            "MARTS.FCT_COMPLAINTS",
            "MARTS.MART_BANK_SCORECARD",
            "MARTS.MART_EARLY_WARNING",
        ]
        counts = {t: hook.get_first(f"select count(*) from {t}")[0] for t in tables}
        problems = [t for t, n in counts.items() if not n]
        latest_q = str(hook.get_first("select max(report_date) from MARTS.FCT_BANK_QUARTER")[0])
        if latest_q != watermarks["fdic"]:
            problems.append(f"fct_bank_quarter latest {latest_q} != FDIC watermark {watermarks['fdic']}")
        hours = hook.get_first(
            "select datediff(hour, min(_loaded_at), current_timestamp()) from RAW.CFPB_COMPLAINTS"
        )[0]
        if hours > 24:
            problems.append(f"RAW.CFPB_COMPLAINTS loaded {hours}h ago")
        if counts["RAW.CFPB_COMPLAINTS"] != counts["MARTS.FCT_COMPLAINTS"]:
            problems.append("fct_complaints row count differs from RAW")
        if counts["RAW.ML_RISK_SCORES"] != counts["MARTS.MART_EARLY_WARNING"]:
            problems.append("mart_early_warning row count differs from RAW risk scores")
        print("row counts:", counts)
        if problems:
            raise ValueError("Pipeline checks failed: " + "; ".join(problems))
        return {"counts": counts, "latest_quarter": latest_q}

    @task(
        doc_md="Refresh watchlist.json (one record per scored bank) for the watchlist page, in "
        "WATCHLIST_DIR outside the git checkout. Overwrites the file atomically, so it is safe to re-run. "
        "Also writes waterfalls/<cert>.json (one small file per bank, swapped in as a whole folder first). "
        "To publish, copy watchlist.json and the waterfalls/ folder to site/data/ on a branch and open a pull request."
    )
    def export_watchlist() -> dict:
        import logging

        from airflow.providers.snowflake.hooks.snowflake import SnowflakeHook
        from airflow.sdk.exceptions import AirflowSkipException

        from ingestion.watchlist_export import export

        if not ENV.is_prod:
            raise AirflowSkipException(f"BANK_HEALTH_ENV={ENV.name}: only prod publishes the watchlist")
        logging.getLogger("snowflake").setLevel(logging.ERROR)  # login URL contains the account
        conn = SnowflakeHook(snowflake_conn_id="snowflake_default").get_conn()
        try:
            return export(conn, SITE_DATA / "watchlist.json")
        finally:
            conn.close()

    @task(
        doc_md="Prod only: upload dbt/target/manifest.json (from dbt_docs_generate, after a successful "
        "dbt build) to @BANK_HEALTH.RAW.DBT_ARTIFACTS. dbt slim CI compares pull requests against it. "
        "Skipped in dev."
    )
    def publish_dbt_manifest() -> dict:
        from airflow.providers.snowflake.hooks.snowflake import SnowflakeHook
        from airflow.sdk.exceptions import AirflowSkipException

        from ingestion.dbt_manifest import publish_manifest

        if not ENV.is_prod:
            raise AirflowSkipException(f"BANK_HEALTH_ENV={ENV.name}: only prod publishes the dbt manifest")
        conn = SnowflakeHook(snowflake_conn_id="snowflake_default").get_conn()
        try:
            return publish_manifest(conn, Path(DBT_DIR) / "target" / "manifest.json")
        finally:
            conn.close()

    @task(
        retries=1,
        doc_md="Row counts per layer for the volume checks and the run log: bronze, silver and gold from "
        "the Databricks notebooks' exit summaries, MARTS from Snowflake. Read-only.",
    )
    def collect_metrics() -> dict:
        from airflow.sdk import get_current_context

        return _collect_metrics(get_current_context()["ti"])

    @task(
        retries=0,
        doc_md="Freshness gate before the watchlist: every MARTS table rebuilt in this run, the FDIC quarter "
        "expected for today's date, scored banks in range (ingestion/freshness.py). Fails (and alerts) if not.",
    )
    def check_freshness(metrics: dict) -> dict:
        from airflow.sdk import get_current_context

        from ingestion import freshness, volume_checks

        ctx = get_current_context()
        with _snowflake_cursor() as cur:
            history = volume_checks.fetch_history(cur, ctx["dag_run"].run_id)
            median = volume_checks.baseline(history).get("SCORED_BANKS")
            result = freshness.check(cur, ctx["dag_run"].start_date, pendulum.now(TZ).date(), median)
        print(result)
        if result["problems"]:
            raise ValueError("Freshness check failed: " + "; ".join(result["problems"]))
        return result

    @task(
        retries=0,
        doc_md="Rows added to bronze per source (alert if 0, under 50% or over 3x the usual; a new FDIC "
        "quarter may add more) and silver, gold, marts and scored-bank totals vs the median of the last 4 "
        "successful weekly runs in OPS.PIPELINE_RUNS (ingestion/volume_checks.py). Fails and alerts on an "
        "anomaly; passes with a note while there are fewer than 3 earlier runs. In a backfill, rows added "
        "are only reported (a backfill adds more by design); every other check applies.",
    )
    def check_volumes(metrics: dict, plan: dict) -> dict:
        from airflow.sdk import get_current_context

        from ingestion import volume_checks

        ctx = get_current_context()
        with _snowflake_cursor() as cur:
            history = volume_checks.fetch_history(cur, ctx["dag_run"].run_id)
        detail = (metrics.get("layers") or {}).get("detail") or {}
        result = volume_checks.compare(
            {**metrics["current"], "ROWS_DETAIL": detail},
            history,
            current_added=detail.get("bronze_added"),
            new_quarter=volume_checks.is_new_quarter(metrics.get("latest_quarter"), history),
            backfill=plan["mode"] == "backfill",
        )
        ctx["ti"].xcom_push(key="volume_result", value=result)  # record_run keeps it even on failure
        print(result["note"])
        for finding in result["reported"]:
            print("reported, not checked (backfill):", volume_checks.describe(finding))
        if result["anomalies"]:
            raise ValueError(
                "Volume anomaly: " + "; ".join(volume_checks.describe(a) for a in result["anomalies"])
            )
        return result

    @task(
        retries=1,
        doc_md="Model monitoring (M-08): reads 07_monitor's summary from the Databricks run, writes one row "
        "per metric to OPS.MODEL_MONITORING (PSI vs the previous 4 quarters and vs 2001-2019; backtest from "
        "2020) and, when MODEL_MONITOR_ALERTS=on, sends a MODEL message for what would alert. Never fails "
        "the run: drift doesn't make this week's scores wrong.",
    )
    def check_model() -> dict:
        from airflow.sdk import get_current_context

        from ingestion import model_monitoring as mm
        from ingestion import run_log
        from ingestion.alerts import notify
        from ingestion.databricks_jobs import DatabricksAPI

        ctx = get_current_context()
        run_id = ctx["ti"].xcom_pull(task_ids="run_databricks_job", key="run_id")
        try:
            summary = (
                run_log.databricks_outputs(DatabricksAPI.from_env(), run_id).get("monitor")
                if run_id
                else None
            )
        except Exception as exc:
            print(f"monitor summary not available: {type(exc).__name__}")
            summary = None
        if not summary:
            print("no 07_monitor summary in this run; nothing to record")
            return {"recorded": 0}
        records = mm.rows(summary, ctx["dag_run"].run_id, ENV.name)
        written = 0
        with _snowflake_cursor() as cur:
            if mm.table_exists(cur):
                written = mm.write(cur, ctx["dag_run"].run_id, records)
            else:
                print(f"{mm.TABLE} doesn't exist yet (run snowflake/setup_monitoring.sql): not written")
        line, would_alert = mm.headline(summary), summary.get("alerts") or []
        print(line)
        for a in would_alert:
            print("would alert:", a)
        enabled = mm.alerts_enabled(os.environ.get("MODEL_MONITOR_ALERTS"))
        if would_alert and enabled:
            notify("MODEL: monitoring found a shift or a weaker backtest", [line, *would_alert])
        return {"recorded": written, "alerts": would_alert, "alerts_enabled": enabled, "headline": line}

    @task(
        retries=0,
        doc_md="Credential expiry (O-05): Databricks tokens from the token API, everything else from "
        "ops/credentials.yml (no secrets). One EXPIRING message for anything due within 14 days or overdue "
        "(docs/runbooks/rotation.md). Never fails the run.",
    )
    def check_credentials() -> dict:
        from pathlib import Path as _Path

        from ingestion import credentials
        from ingestion.alerts import notify
        from ingestion.databricks_jobs import DatabricksAPI

        try:
            entries = credentials.load(_Path("/opt/airflow/ops/credentials.yml"))
        except Exception as exc:
            entries = [{"name": f"ops/credentials.yml could not be read ({type(exc).__name__})", "due": None}]
        try:
            tokens = credentials.token_deadlines(
                DatabricksAPI.from_env().call("GET", "/api/2.0/token/list").get("token_infos", [])
            )
        except Exception as exc:
            print(f"Databricks token list not available: {type(exc).__name__}")
            tokens = []
        lines = credentials.due(entries, tokens, pendulum.now(TZ).date())
        for line in lines:
            print("due:", line)
        if lines:
            notify(f"EXPIRING: {len(lines)} credential(s) or reminder(s) due within 14 days", lines)
        return {"due": lines, "checked": len(entries) + len(tokens)}

    @task(
        trigger_rule="all_done",
        retries=1,
        # Starts bank_health_publish_site (the website's data). Airflow records an asset event only when
        # this task succeeds, and it fails whenever the run failed (RunFailed), so the website is only
        # ever refreshed after a fully successful run. A publish failure can't affect this run.
        outlets=[Asset(WEEKLY_SUCCESS_ASSET)],
        doc_md="Always runs last, even after failures: writes this run's OPS.PIPELINE_RUNS row (state, failed "
        "tasks, rows per layer, dbt results, credits, model, latest quarter, SLO) and sends the weekly success "
        "message. On a machine that is not the assigned prod scheduler it writes nothing. On success it "
        "signals bank_health_publish_site.",
    )
    def record_run() -> dict:
        return _record_run()

    env_checked = check_environment()
    plan = check_backfill()
    fdic_result = download_fdic(plan)
    cfpb_result = download_cfpb(plan)
    contracts = check_contracts(fdic_result, cfpb_result)
    uploads = upload_raw(fdic_result, cfpb_result, contracts)
    watermarks = save_watermarks(fdic_result, cfpb_result, uploads, plan)
    retrain = decide_retrain(fdic_result, plan)
    job = sync_databricks_job()
    env_checked >> [plan, job]
    [watermarks, job, retrain] >> run_databricks_job
    loaded = load_snowflake()
    # write, audit, publish: build and test in MARTS_NEXT, swap in only after every test passed;
    # docs (and the manifest slim CI defers to) are generated after the swap, against MARTS
    run_databricks_job >> loaded >> sanity_check_top20() >> prepare_marts() >> dbt_build
    dbt_build >> publish_marts() >> dbt_docs_generate
    manifest = publish_dbt_manifest()
    dbt_docs_generate >> manifest
    metrics = collect_metrics()
    dbt_docs_generate >> verify_pipeline(watermarks) >> metrics
    watchlist = export_watchlist()
    [check_freshness(metrics), check_volumes(metrics, plan)] >> watchlist
    model_check = check_model()
    metrics >> model_check
    creds = check_credentials()
    env_checked >> creds
    [watchlist, manifest, model_check, creds] >> record_run()


bank_health_weekly()
