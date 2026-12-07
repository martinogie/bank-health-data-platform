"""Databricks job definition + helpers: sync the notebooks, create/update the job.

What runs where follows BANK_HEALTH_ENV (ingestion/environment.py). Both jobs run the notebooks
the Databricks Asset Bundle deployed to its own folder (ADR 0011); the pipeline only checks they
are there and makes no Git folder or Repos API call:
    prod  job bank_health_pipeline      deployed by deploy/deploy.sh on the VM (deploy/bundle_deploy.sh)
    dev   job bank_health_pipeline_dev  deployed from a checkout: `databricks bundle deploy -t dev`

The job runs the notebooks in order on serverless compute:
    bronze -> silver -> gold -> train_model -> score
Since Phase 4 (PR 9) the job definitions are owned by the Databricks Asset Bundle
(databricks.yml): the jobs are deployed with `databricks bundle deploy`, prod by the VM deploy
(behind the GitHub "production" approval). The pipeline only checks the job (`existing_job_id`) and
the notebooks exist; it never rewrites the job, so the two can't overwrite each other.
`job_settings` stays as the reference a unit test compares databricks.yml with.

`retrain` defaults to "false": weekly runs score with the current @champion model;
04_train_model only retrains when run with retrain=true.
"""

from __future__ import annotations

import logging
import os

import requests

from ingestion.environment import EnvironmentMismatch, Settings
from ingestion.environment import settings as current_settings

log = logging.getLogger(__name__)

BUNDLE_NAME = "bank_health"  # databricks.yml bundle.name
# What to do when a target's notebooks are missing (docs/runbooks/databricks_bundle.md).
HOW_TO_DEPLOY = {
    "prod": "the VM deploy puts them there (deploy/bundle_deploy.sh): re-run the latest Deploy workflow "
    "run on GitHub, then clear sync_databricks_job with downstream (docs/runbooks/deploy.md)",
    "dev": "run `databricks bundle deploy -t dev --profile bank-health` from the checkout first "
    "(docs/runbooks/databricks_bundle.md)",
}
# Serverless environment version for every notebook (Python 3.11, numpy 1.23). Training and
# scoring must share it: a pickled model may not load in another one. Model v5 was trained here.
# Change it only together with a retrain, and update docs/model_card.md and EXPECTED_ENVIRONMENT
# in databricks/notebooks/_common.py.
ENVIRONMENT_VERSION = "2"
ENVIRONMENTS = [{"environment_key": "pinned", "spec": {"environment_version": ENVIRONMENT_VERSION}}]
NOTEBOOK_TASKS = [
    # (task_key, notebook, timeout seconds)
    ("bronze", "01_bronze", 3600),
    ("silver", "02_silver", 3600),
    ("gold", "03_gold", 3600),
    ("train_model", "04_train_model", 3600),
    ("score", "05_score", 1800),
    ("monitor", "07_monitor", 1800),
]


class DatabricksAPI:
    def __init__(self, host: str, token: str, session: requests.Session | None = None):
        if not host or not token:
            raise ValueError("Databricks host and token are required (see .env)")
        self.host = host.rstrip("/")
        self.session = session or requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token}"

    @classmethod
    def from_env(cls) -> DatabricksAPI:
        return cls(os.environ.get("DATABRICKS_HOST", ""), os.environ.get("DATABRICKS_TOKEN", ""))

    def __repr__(self) -> str:
        return f"DatabricksAPI(host={self.host!r})"

    def call(self, method: str, path: str, **kwargs) -> dict:
        resp = self.session.request(method, self.host + path, timeout=60, **kwargs)
        if resp.status_code >= 400:
            raise requests.HTTPError(
                f"Databricks {method} {path} failed: {resp.status_code} {resp.text[:300]}", response=resp
            )
        return resp.json() if resp.text else {}


def _me(api: DatabricksAPI) -> str:
    return api.call("GET", "/api/2.0/preview/scim/v2/Me")["userName"]


def bundle_files_root(api: DatabricksAPI, target: str) -> str:
    """The folder `databricks bundle deploy -t <target>` uploads the files to (workspace.file_path)."""
    return f"/Workspace/Users/{_me(api)}/.bundle/{BUNDLE_NAME}/{target}/files"


def check_bundle_notebooks(api: DatabricksAPI, target: str) -> str:
    """The bundle-deployed files root for `target`, after checking the notebooks are there.
    Uploads nothing: deploying is `databricks bundle deploy`'s job (ADR 0011)."""
    root = bundle_files_root(api, target)
    try:
        api.call(
            "GET", "/api/2.0/workspace/get-status", params={"path": f"{root}/databricks/notebooks/01_bronze"}
        )
    except requests.HTTPError as err:
        if err.response is None or err.response.status_code != 404:
            raise
        raise RuntimeError(f"no notebooks deployed at {root}: {HOW_TO_DEPLOY[target]}") from err
    log.info("Notebooks deployed by the bundle at %s", root)
    return root


def sync_notebooks(api: DatabricksAPI, s: Settings | None = None) -> str:
    """Check the job's notebooks are deployed. Returns the workspace folder the job runs from.

    Both environments run what `databricks bundle deploy` uploaded (ADR 0011); nothing is pulled
    or uploaded here."""
    s = s or current_settings()
    if s.databricks_folder is None:
        raise EnvironmentMismatch(f"BANK_HEALTH_ENV={s.name} has no Databricks job")
    return check_bundle_notebooks(api, "prod" if s.is_prod else "dev")


def job_settings(repo_path: str, s: Settings | None = None) -> dict:
    """Job definition for the current environment (or `s`). The notebooks receive `env` and
    `catalog` and stop if the two don't belong together."""
    s = s or current_settings()
    if s.databricks_job_name is None or s.databricks_catalog is None:
        raise EnvironmentMismatch(f"BANK_HEALTH_ENV={s.name} has no Databricks job")
    tasks, previous = [], None
    for key, notebook, timeout in NOTEBOOK_TASKS:
        task = {
            "task_key": key,
            "notebook_task": {
                "notebook_path": f"{repo_path}/databricks/notebooks/{notebook}",
                "source": "WORKSPACE",
            },
            "timeout_seconds": timeout,
            "max_retries": 0,  # retries are Airflow's job; avoids silent double compute
            "environment_key": "pinned",
        }
        if previous:
            task["depends_on"] = [{"task_key": previous}]
        tasks.append(task)
        previous = key
    return {
        "name": s.databricks_job_name,
        "description": "Bank Health: bronze -> silver -> gold -> train (only if retrain=true) -> score -> monitor",
        "max_concurrent_runs": 1,  # an Airflow retry can never start a parallel copy
        "queue": {"enabled": True},
        "timeout_seconds": 3 * 3600,
        "parameters": [
            {"name": "catalog", "default": s.databricks_catalog},
            {"name": "env", "default": s.name},
            {"name": "retrain", "default": "false"},
        ],
        "tags": {"project": "bank_health", "env": s.name},
        "environments": ENVIRONMENTS,
        "tasks": tasks,
    }


def existing_job_id(api: DatabricksAPI, name: str) -> int:
    """The id of the one job called `name` (deployed by the bundle); never creates or changes it."""
    jobs = api.call("GET", "/api/2.2/jobs/list", params={"name": name}).get("jobs", [])
    if not jobs:
        raise RuntimeError(f"no job named {name}: deploy the bundle (databricks bundle deploy)")
    if len(jobs) > 1:
        raise RuntimeError(f"{len(jobs)} jobs named {name}; expected exactly one")
    job_id = int(jobs[0]["job_id"])
    deployment = (
        api.call("GET", "/api/2.2/jobs/get", params={"job_id": job_id}).get("settings", {}).get("deployment")
    )
    managed = (deployment or {}).get("kind") == "BUNDLE"
    log.info("Job %s (%s): %s", name, job_id, "bundle-managed" if managed else "NOT bundle-managed yet")
    return job_id


if __name__ == "__main__":
    # Manual: python -m ingestion.databricks_jobs   (syncs the notebooks, checks the job, prints its id)
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    from _env import load_env

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    load_env()
    api = DatabricksAPI.from_env()
    sync_notebooks(api)
    name = current_settings().databricks_job_name or ""
    print(f"job {name}: id {existing_job_id(api, name)}")
