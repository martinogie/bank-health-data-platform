import pytest
import requests

from ingestion import databricks_jobs as dj
from ingestion.tests.conftest import FakeResponse, FakeSession

HOST = "https://dbc-example.cloud.databricks.com"


def api_with(handler):
    session = FakeSession(handler)
    return dj.DatabricksAPI(HOST, "dapi-test", session=session), session


def test_job_settings_chain_and_safety_flags():
    s = dj.job_settings("/Users/me/bank-health-data-platform")
    keys = [t["task_key"] for t in s["tasks"]]
    assert keys == ["bronze", "silver", "gold", "train_model", "score", "monitor"]
    for prev, task in zip(s["tasks"], s["tasks"][1:]):
        assert task["depends_on"] == [{"task_key": prev["task_key"]}]
    assert (
        s["tasks"][0]["notebook_task"]["notebook_path"]
        == "/Users/me/bank-health-data-platform/databricks/notebooks/01_bronze"
    )
    assert s["max_concurrent_runs"] == 1  # retries can't run in parallel
    assert {"name": "retrain", "default": "false"} in s["parameters"]
    assert all(t["max_retries"] == 0 for t in s["tasks"])
    assert "new_cluster" not in str(s) and "existing_cluster_id" not in str(s)  # serverless


def test_every_task_runs_in_the_pinned_environment():
    s = dj.job_settings("/Users/me/bank-health-data-platform")
    assert s["environments"] == [{"environment_key": "pinned", "spec": {"environment_version": "2"}}]
    assert all(t["environment_key"] == "pinned" for t in s["tasks"])


def jobs_api(jobs, deployment=None):
    def handler(method, url, kw):
        assert method == "GET"  # the pipeline only reads the job now
        if url.endswith("/jobs/list"):
            return FakeResponse(payload={"jobs": jobs} if jobs else {})
        if url.endswith("/jobs/get"):
            return FakeResponse(payload={"settings": {"deployment": deployment}})
        raise AssertionError(url)

    return api_with(handler)


def test_existing_job_is_found_and_never_changed():
    api, session = jobs_api([{"job_id": 7}], deployment={"kind": "BUNDLE"})
    assert dj.existing_job_id(api, "j") == 7
    assert all(method == "GET" for method, _url, _kw in session.calls)


def test_a_missing_job_says_to_deploy_the_bundle():
    api, _ = jobs_api([])
    with pytest.raises(RuntimeError, match="deploy the bundle"):
        dj.existing_job_id(api, "j")


def test_refuses_when_job_name_is_ambiguous():
    api, _ = jobs_api([{"job_id": 1}, {"job_id": 2}])
    with pytest.raises(RuntimeError, match="expected exactly one"):
        dj.existing_job_id(api, "j")


def test_databricks_yml_matches_the_job_definition_in_code():
    """databricks.yml (the bundle) must define the same job as job_settings: same tasks in the same
    chain, notebooks, timeouts, retries, environment, parameters and safety settings."""
    from pathlib import Path

    import yaml

    from ingestion.environment import SETTINGS

    bundle = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "databricks.yml").read_text(encoding="utf-8")
    )
    job = bundle["resources"]["jobs"]["pipeline"]
    ref = dj.job_settings("ROOT", SETTINGS["dev"])
    assert [t["task_key"] for t in job["tasks"]] == [t["task_key"] for t in ref["tasks"]]
    for y, r in zip(job["tasks"], ref["tasks"]):
        assert (
            y["notebook_task"]["notebook_path"].split("/")[-1]
            == r["notebook_task"]["notebook_path"].split("/")[-1]
        )
        assert y["notebook_task"]["source"] == r["notebook_task"]["source"]
        assert (y["timeout_seconds"], y["max_retries"], y["environment_key"]) == (
            r["timeout_seconds"], r["max_retries"], r["environment_key"])  # fmt: skip
        assert y.get("depends_on") == r.get("depends_on")
    assert job["environments"] == ref["environments"]
    assert (job["max_concurrent_runs"], job["timeout_seconds"], job["queue"]) == (
        ref["max_concurrent_runs"], ref["timeout_seconds"], ref["queue"])  # fmt: skip
    assert job["description"] == ref["description"]
    assert [p["name"] for p in job["parameters"]] == [p["name"] for p in ref["parameters"]]
    assert {"name": "retrain", "default": "false"} in job["parameters"]
    for target, env in (("dev", "dev"), ("prod", "prod")):
        v, s = bundle["targets"][target]["variables"], SETTINGS[env]
        assert (v["env"], v["catalog"], v["job_name"]) == (
            s.name,
            s.databricks_catalog,
            s.databricks_job_name,
        )
    # dev runs the notebooks the bundle deployed (ADR 0011); prod still runs its Git folder
    dev, prod = bundle["targets"]["dev"], bundle["targets"]["prod"]
    assert dev["variables"]["notebook_root"] == "${workspace.file_path}/databricks/notebooks"
    assert dev["sync"] == {"paths": ["databricks/notebooks"]}
    assert prod["variables"]["notebook_root"].endswith(
        f"/{SETTINGS['prod'].databricks_folder}/databricks/notebooks"
    )
    assert prod["sync"] == {"exclude": ["**"]}  # uploads nothing until the prod step


def test_find_git_folder_falls_back_to_path_lookup():
    def handler(method, url, kw):
        if url.endswith("/api/2.0/repos"):
            return FakeResponse(payload={})  # empty list (Free Edition)
        if url.endswith("/scim/v2/Me"):
            return FakeResponse(payload={"userName": "me@example.com"})
        if url.endswith("/workspace/get-status"):
            assert kw["params"]["path"] == "/Users/me@example.com/bank-health-data-platform"
            return FakeResponse(payload={"resource_id": 99})
        if url.endswith("/api/2.0/repos/99"):
            return FakeResponse(payload={"id": 99, "path": "/Users/me@example.com/bank-health-data-platform"})
        raise AssertionError(url)

    api, _ = api_with(handler)
    assert dj.find_git_folder(api, "bank-health-data-platform")["id"] == 99


def test_repr_hides_token():
    api, _ = api_with(lambda *a: FakeResponse())
    assert "dapi" not in repr(api)


# --- Git folder pull: skip when current, back off for minutes on a 429 (prod, 6 and 30 Nov 2026) ---

DEPLOYED = "a" * 40
OLD = "b" * 40
FOLDER = "/Users/me@example.com/bank-health-data-platform"
REFUSED_BODY = {
    "error_code": "RESOURCE_EXHAUSTED",
    "message": "Cannot create the resource, please try again later.",
}


def git_folder_api(head, patch_statuses, heads_after_wait=()):
    """A fake workspace with one Git folder at `head`. Each PATCH answers with the next status in
    `patch_statuses` (200 moves the folder to DEPLOYED). GETs of the folder during waits return the
    next head in `heads_after_wait`, if given."""
    state = {"head": head, "patches": list(patch_statuses), "heads": list(heads_after_wait)}

    def handler(method, url, kw):
        if url.endswith("/scim/v2/Me"):
            return FakeResponse(payload={"userName": "me@example.com"})
        if url.endswith("/api/2.0/repos"):
            return FakeResponse(
                payload={"repos": [{"id": 5, "path": FOLDER, "head_commit_id": state["head"]}]}
            )
        if url.endswith("/api/2.0/repos/5") and method == "PATCH":
            assert kw["json"] == {"branch": "main"}
            status = state["patches"].pop(0)
            if status == 200:
                state["head"] = DEPLOYED
                return FakeResponse(payload={})
            return FakeResponse(status_code=status, payload=REFUSED_BODY)
        if url.endswith("/api/2.0/repos/5") and method == "GET":
            if state["heads"]:
                state["head"] = state["heads"].pop(0)
            return FakeResponse(payload={"id": 5, "path": FOLDER, "head_commit_id": state["head"]})
        raise AssertionError((method, url))

    return api_with(handler)


def patches(session):
    return [c for c in session.calls if c[0] == "PATCH"]


def test_no_pull_when_the_git_folder_is_already_at_the_deployed_commit():
    api, session = git_folder_api(DEPLOYED, [])
    waits = []
    repo = dj.pull_git_folder(api, "bank-health-data-platform", expected_commit=DEPLOYED, sleep=waits.append)
    assert repo["head_commit_id"] == DEPLOYED
    assert patches(session) == [] and waits == []
    assert all(method == "GET" for method, _url, _kw in session.calls)  # no Repos API write at all


def test_a_429_backs_off_for_minutes_then_the_pull_succeeds():
    api, session = git_folder_api(OLD, [429, 429, 200])
    waits = []
    repo = dj.pull_git_folder(api, "bank-health-data-platform", expected_commit=DEPLOYED, sleep=waits.append)
    assert repo["head_commit_id"] == DEPLOYED
    assert len(patches(session)) == 3
    assert waits == [3 * 60, 6 * 60]  # minutes, not seconds


def test_a_429_every_time_stops_after_21_minutes_and_asks_for_a_manual_pull():
    api, session = git_folder_api(OLD, [429, 429, 429, 429])
    waits = []
    with pytest.raises(dj.GitFolderPullRefused) as exc:
        dj.pull_git_folder(api, "bank-health-data-platform", expected_commit=DEPLOYED, sleep=waits.append)
    assert len(patches(session)) == 4  # the first try + one after each wait, then stop
    assert waits == [3 * 60, 6 * 60, 12 * 60] and sum(waits) == 21 * 60
    message = str(exc.value)
    assert "Pull" in message and FOLDER in message and DEPLOYED[:7] in message
    assert "clear sync_databricks_job" in message
    assert "Databricks refused a request (429)" in message  # the runbook section
    assert "quota" not in message.lower()  # else the alert would call it the daily compute quota


def test_the_failure_alert_names_the_429_and_links_its_runbook():
    """The alert classifies the task's error as the 429 refusal, not the daily compute quota."""
    from ingestion import alerts

    api, _ = git_folder_api(OLD, [429, 429, 429, 429])
    with pytest.raises(dj.GitFolderPullRefused) as exc:
        dj.pull_git_folder(api, "bank-health-data-platform", expected_commit=DEPLOYED, sleep=lambda s: None)
    assert alerts.quota_reason(str(exc.value)) == (alerts.REFUSED_LINE, alerts.REFUSED_RUNBOOK)


def test_a_manual_pull_during_the_wait_counts_and_no_more_patches_are_sent():
    # Martins pulls in the browser while the task waits: the next check sees the deployed commit.
    api, session = git_folder_api(OLD, [429], heads_after_wait=[DEPLOYED])
    waits = []
    repo = dj.pull_git_folder(api, "bank-health-data-platform", expected_commit=DEPLOYED, sleep=waits.append)
    assert repo["head_commit_id"] == DEPLOYED
    assert len(patches(session)) == 1 and waits == [3 * 60]


def test_other_errors_are_not_retried_by_the_task():
    api, session = git_folder_api(OLD, [500])
    waits = []
    with pytest.raises(requests.HTTPError, match="500"):
        dj.pull_git_folder(api, "bank-health-data-platform", expected_commit=DEPLOYED, sleep=waits.append)
    assert len(patches(session)) == 1 and waits == []  # Airflow's error handling takes over


def test_unknown_deployed_commit_pulls_as_before():
    api, session = git_folder_api(DEPLOYED, [200])
    waits = []
    dj.pull_git_folder(api, "bank-health-data-platform", expected_commit=None, sleep=waits.append)
    assert len(patches(session)) == 1 and waits == []


def test_deployed_commit_comes_from_the_env_or_the_deploy_file(monkeypatch, tmp_path):
    f = tmp_path / "deployed_commit"
    monkeypatch.setattr(dj, "DEPLOYED_COMMIT_FILE", f)
    monkeypatch.delenv(dj.DEPLOYED_COMMIT_ENV, raising=False)
    assert dj.deployed_commit() is None  # dev, or containers started by hand
    f.write_text(DEPLOYED + "\n", encoding="utf-8")
    assert dj.deployed_commit() == DEPLOYED
    monkeypatch.setenv(dj.DEPLOYED_COMMIT_ENV, OLD)
    assert dj.deployed_commit() == OLD
    monkeypatch.setenv(dj.DEPLOYED_COMMIT_ENV, "e9f2f73")  # short SHAs never match head_commit_id
    assert dj.deployed_commit() is None


def test_prod_sync_passes_the_deployed_commit(monkeypatch):
    from ingestion.environment import SETTINGS

    seen = {}

    def fake_pull(api, folder, branch, expected_commit):
        seen.update(folder=folder, branch=branch, expected=expected_commit)
        return {"path": FOLDER}

    monkeypatch.setattr(dj, "pull_git_folder", fake_pull)
    monkeypatch.setenv(dj.DEPLOYED_COMMIT_ENV, DEPLOYED)
    assert dj.sync_notebooks(object(), SETTINGS["prod"]) == FOLDER
    assert seen == {"folder": "bank-health-data-platform", "branch": "main", "expected": DEPLOYED}
