"""run_databricks_job waits out a refusal to START the run, and only that (ingestion/databricks_refusal.py)."""

from datetime import datetime

import pytest

from ingestion import alerts
from ingestion import databricks_refusal as dr

# The real error of 14 Dec 2026 (organization id replaced), as the operator raised it.
PAUSED = (
    'DatabricksApiError: Response: {"error_code":"FEATURE_DISABLED","message":"Triggering new runs for '
    'organization 1234567890 is currently disabled temporarily.","details":[]}, Status Code: 403'
)
# The provider's hook gives up on a 429 with this wording (apache-airflow-providers-databricks 7.23.0).
TOO_MANY = (
    "AirflowException: API requests to Databricks failed 4 times (last error: 429 Client Error: "
    "Too Many Requests for url: https://dbc-example.cloud.databricks.com/api/2.2/jobs/run-now). Giving up."
)
EXHAUSTED = (
    'DatabricksApiError: Response: {"error_code":"RESOURCE_EXHAUSTED","message":"Cannot create the '
    'resource, please try again later."}, Status Code: 429'
)
NOTEBOOK_FAILED = "AirflowException: Job run failed with terminal state: TERMINATED FAILED (task gold)"
BAD_TOKEN = 'DatabricksApiError: Response: {"error_code":"PERMISSION_DENIED"}, Status Code: 403'
OTHER_FEATURE = 'DatabricksApiError: {"error_code":"FEATURE_DISABLED","message":"Serverless is not enabled"}'


@pytest.mark.parametrize("error", [PAUSED, TOO_MANY, EXHAUSTED])
def test_a_refusal_to_start_is_waited_out(error):
    assert dr.is_start_refusal(error, run_started=False)
    for try_number in range(1, dr.REFUSAL_RETRIES + 2):
        assert not dr.give_up_now(error, run_started=False, try_number=try_number)


@pytest.mark.parametrize("error", [NOTEBOOK_FAILED, BAD_TOKEN, OTHER_FEATURE])
def test_other_errors_keep_one_retry_then_fail(error):
    assert not dr.is_start_refusal(error, run_started=False)
    assert not dr.give_up_now(error, run_started=False, try_number=1)
    assert dr.give_up_now(error, run_started=False, try_number=2)


def test_an_error_after_the_run_started_is_never_waited_out():
    # e.g. a 429 while polling a run that exists: retrying for 24 h could start more compute
    assert not dr.is_start_refusal(TOO_MANY, run_started=True)
    assert dr.give_up_now(TOO_MANY, run_started=True, try_number=2)


def test_the_retries_cover_24_hours_and_never_touch_the_quota():
    assert dr.REFUSAL_RETRIES * dr.REFUSAL_RETRY_DELAY.total_seconds() == 24 * 3600
    assert dr.OTHER_ERROR_TRIES == 2


def test_one_retrying_message_per_run():
    sent, flag = [], {"value": None}

    def send(title, lines):
        sent.append((title, lines))

    kw = dict(
        dag_id="bank_health_weekly",
        task_id="run_databricks_job",
        run_id="scheduled__2026-12-14T12:00:00+00:00",
        max_tries=12,
        error=PAUSED,
        already_sent_for=lambda: flag["value"],
        mark_sent=lambda run_id: flag.update(value=run_id),
        now=datetime(2026, 12, 14, 6, 5, tzinfo=dr.CT),
        send=send,
    )
    assert dr.notify_once(try_number=1, **kw)
    assert not dr.notify_once(try_number=2, **kw)  # same run: quiet
    assert len(sent) == 1
    title, lines = sent[0]
    assert title.startswith("RETRYING: bank_health_weekly / run_databricks_job")
    text = "\n".join(lines)
    assert "nothing ran, no compute used" in text
    assert "every 2 h, up to 12 more times (the last at about Tue 15 Dec 06:05 CT)" in text
    assert dr.RUNBOOK in text
    assert "quota" not in title.lower()  # not the daily compute quota
    # a later run gets its own message
    assert dr.notify_once(try_number=1, **{**kw, "run_id": "scheduled__2026-12-21T12:00:00+00:00"})


def test_a_message_problem_never_changes_the_task_outcome():
    def broken(*_a, **_k):
        raise RuntimeError("webhook down")

    assert not dr.notify_once(
        dag_id="d",
        task_id="t",
        run_id="r",
        try_number=1,
        max_tries=12,
        error=PAUSED,
        already_sent_for=lambda: None,
        mark_sent=lambda _r: None,
        send=broken,
    )


def test_the_last_try_says_failed_follows():
    lines = dr.notice_lines(run_id="r", try_number=13, max_tries=12, error=PAUSED, now=datetime(2026, 12, 15))
    assert "last try" in "\n".join(lines)


def test_the_final_failed_alert_names_the_pause_not_the_quota():
    label, runbook = alerts.quota_reason(PAUSED)
    assert label == alerts.PAUSED_LINE
    assert runbook == dr.RUNBOOK
    assert alerts.quota_reason(OTHER_FEATURE) is None
