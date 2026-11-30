"""Databricks job definition + helpers: sync the notebooks, create/update the job.

What runs where follows BANK_HEALTH_ENV (ingestion/environment.py):
    prod  job bank_health_pipeline      notebooks from the Git folder, pulled to main (skipped when
                                        it is already at the deployed commit, ops/deployed_commit)
    dev   job bank_health_pipeline_dev  notebooks uploaded from this checkout to a plain
                                        workspace folder (never a Git folder, so it can't be
                                        mistaken for prod's)

The job runs the notebooks in order on serverless compute:
    bronze -> silver -> gold -> train_model -> score
Since Phase 4 (PR 9) the job definitions are owned by the Databricks Asset Bundle
(databricks.yml): the jobs are deployed with `databricks bundle deploy`, prod through the GitHub
"production" approval. The pipeline only checks the job exists (`existing_job_id`) and makes the
notebooks current; it no longer rewrites the job, so the two can't overwrite each other.
`job_settings` stays as the reference a unit test compares databricks.yml with.

`retrain` defaults to "false": weekly runs score with the current @champion model;
04_train_model only retrains when run with retrain=true.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import time
from collections.abc import Callable
from pathlib import Path

import requests

from ingestion.environment import SETTINGS, EnvironmentMismatch, ProdWriteRefused, Settings
from ingestion.environment import settings as current_settings

log = logging.getLogger(__name__)

PROD_GIT_BRANCH = "main"
# The commit deployed on this machine: written by deploy/deploy.sh to ops/deployed_commit (git-ignored,
# mounted read-only at /opt/airflow/ops). The environment variable overrides it (tests, manual runs).
DEPLOYED_COMMIT_FILE = Path(__file__).resolve().parent.parent / "ops" / "deployed_commit"
DEPLOYED_COMMIT_ENV = "BANK_HEALTH_DEPLOYED_COMMIT"
# Waits (minutes) after a 429 on the Git folder pull, before each new try: 3 + 6 + 12 = 21 minutes,
# then stop. Databricks refused this call in prod on 6 Nov and 30 Nov 2026 (429 RESOURCE_EXHAUSTED,
# no compute used); retries seconds apart don't help, a pull in the browser did.
GIT_PULL_WAITS_MINUTES = (3, 6, 12)
# The error message must not contain the word "quota" (not even the runbook's file name): the alert
# would then report the daily compute quota instead of this 429 (ingestion/alerts.py). The alert adds
# the runbook link itself.
GIT_PULL_RUNBOOK = 'the runbook section "Databricks refused a request (429)" linked in the alert'
NOTEBOOK_DIR = Path(__file__).resolve().parent.parent / "databricks" / "notebooks"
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


def find_git_folder(api: DatabricksAPI, folder: str) -> dict:
    """The Git folder at /Users/<me>/<folder>.

    Matched by path, not by repository URL: two Git folders of the same repo share a URL, and
    prod must never pick up another folder. The Repos list can be empty on Free Edition even
    for a real Git folder, so fall back to fetching it by its workspace id."""
    path = f"/Users/{_me(api)}/{folder}"
    for r in api.call("GET", "/api/2.0/repos").get("repos", []):
        if r.get("path", "").rstrip("/") == path:
            return r
    status = api.call("GET", "/api/2.0/workspace/get-status", params={"path": path})
    return api.call("GET", f"/api/2.0/repos/{status['resource_id']}")


class GitFolderPullRefused(RuntimeError):
    """Databricks kept refusing the Git folder pull (429). The message says what to do."""


def deployed_commit() -> str | None:
    """The full commit SHA deployed on this machine, or None if unknown (dev, or started by hand)."""
    value = os.environ.get(DEPLOYED_COMMIT_ENV, "").strip()
    if not value and DEPLOYED_COMMIT_FILE.is_file():
        value = DEPLOYED_COMMIT_FILE.read_text(encoding="utf-8").strip()
    if not value:
        return None
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        log.warning("Ignoring the deployed commit %r: not a 40-character commit SHA", value[:50])
        return None
    return value


def _is_429(err: requests.HTTPError) -> bool:
    return err.response is not None and err.response.status_code == 429


def _at_commit(repo: dict, commit: str | None) -> bool:
    return bool(commit) and repo.get("head_commit_id") == commit


def pull_git_folder(
    api: DatabricksAPI,
    folder: str,
    branch: str = PROD_GIT_BRANCH,
    expected_commit: str | None = None,
    sleep: Callable[[float], None] = time.sleep,
    waits_minutes: tuple[int, ...] = GIT_PULL_WAITS_MINUTES,
) -> dict:
    """Update the Git folder to the latest commit of `branch` (safe to repeat).

    With `expected_commit` (the deployed commit), nothing is pulled when the folder is already
    there: the weekly run then makes no Repos API write at all. On a 429 it waits minutes (3, 6,
    12), checks the folder again (a pull in the browser meanwhile counts), and tries again; after
    the last wait it raises GitFolderPullRefused telling you to pull by hand. Other errors are
    raised at once."""
    repo = find_git_folder(api, folder)
    repo_url = f"/api/2.0/repos/{repo['id']}"
    if expected_commit and _at_commit(repo, expected_commit):
        log.info(
            "Git folder %s already at the deployed commit %s: no pull", repo["path"], expected_commit[:7]
        )
        return repo

    for attempt, wait in enumerate((*waits_minutes, None), start=1):
        try:
            api.call("PATCH", repo_url, json={"branch": branch})
            break
        except requests.HTTPError as err:
            if not _is_429(err):
                raise
            if wait is None:
                raise GitFolderPullRefused(
                    f"Databricks refused the Git folder pull {attempt} times over "
                    f"{sum(waits_minutes)} minutes (429 RESOURCE_EXHAUSTED). Pull it by hand: open "
                    f"{repo['path']} in Databricks, click the branch name, then Pull"
                    + (f" (expect commit {expected_commit[:7]})" if expected_commit else "")
                    + f". Then clear sync_databricks_job with downstream. See {GIT_PULL_RUNBOOK}. "
                    f"Last error: {err}"
                ) from err
            log.warning(
                "Git folder pull refused (429), try %s of %s; waiting %s minutes",
                attempt,
                len(waits_minutes) + 1,
                wait,
            )
            sleep(wait * 60)
            if expected_commit:
                try:
                    repo = api.call("GET", repo_url)
                except requests.HTTPError as get_err:
                    if not _is_429(get_err):
                        raise
                    continue
                if _at_commit(repo, expected_commit):
                    log.info("Git folder %s reached the deployed commit while waiting", repo["path"])
                    return repo

    repo = api.call("GET", repo_url)
    head = repo.get("head_commit_id", "")
    log.info("Git folder %s at %s @ %s", repo["path"], branch, head[:7])
    if expected_commit and head != expected_commit:
        # main has moved past what this machine runs (merged, not deployed yet), or the reverse
        log.warning("Git folder is at %s, but this machine runs %s", head[:7], expected_commit[:7])
    return repo


def upload_notebooks(api: DatabricksAPI, folder: str, notebook_dir: Path = NOTEBOOK_DIR) -> str:
    """Copy this checkout's notebooks to /Users/<me>/<folder>/databricks/notebooks (a plain
    workspace folder). Returns the folder root. Refuses prod's Git folder."""
    if folder == SETTINGS["prod"].databricks_folder:
        raise ProdWriteRefused(f"refusing to upload notebooks over the prod Git folder {folder}")
    # the notebooks and their sub-folders (tools/, e.g. dev test notebooks), keeping the layout
    files = sorted(p for p in Path(notebook_dir).rglob("*.py") if "__pycache__" not in p.parts)
    if not files:
        raise FileNotFoundError(f"no notebooks in {notebook_dir}")
    root = f"/Users/{_me(api)}/{folder}"
    target = f"{root}/databricks/notebooks"
    folders = sorted({f.relative_to(notebook_dir).parent.as_posix() for f in files} - {"."})
    for sub in [""] + folders:
        api.call("POST", "/api/2.0/workspace/mkdirs", json={"path": f"{target}/{sub}".rstrip("/")})
    for f in files:
        api.call(
            "POST",
            "/api/2.0/workspace/import",
            json={
                "path": f"{target}/{f.relative_to(notebook_dir).with_suffix('').as_posix()}",
                "format": "SOURCE",
                "language": "PYTHON",
                "overwrite": True,
                "content": base64.b64encode(f.read_bytes()).decode(),
            },
        )
    log.info("Uploaded %s notebooks to %s", len(files), target)
    return root


def sync_notebooks(api: DatabricksAPI, s: Settings | None = None) -> str:
    """Make the job's notebooks current. Returns the workspace folder the job runs from.

    prod: pull the Git folder to main, unless it is already at the deployed commit.
    dev: upload this checkout's notebooks."""
    s = s or current_settings()
    if s.databricks_folder is None:
        raise EnvironmentMismatch(f"BANK_HEALTH_ENV={s.name} has no Databricks job")
    if s.is_prod:
        return pull_git_folder(api, s.databricks_folder, PROD_GIT_BRANCH, deployed_commit())["path"]
    return upload_notebooks(api, s.databricks_folder)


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
