"""When Databricks refuses to START the weekly job, wait and try again; anything else fails as before.

On 14 Dec 2026 `run_databricks_job` failed twice in a few minutes with
    FEATURE_DISABLED: Triggering new runs for organization <id> is currently disabled temporarily.
No run was created and no compute was used; the same request worked the next day. Such a refusal
says nothing about our code, so the task now waits it out by itself: Airflow retries the task every
REFUSAL_RETRY_DELAY, up to REFUSAL_RETRIES times (24 hours), and one RETRYING message says so.

Only a refusal *before the run exists* is waited out:
- FEATURE_DISABLED "... disabled temporarily" / "Triggering new runs ..." (14 Dec 2026);
- 429 / RESOURCE_EXHAUSTED (the hook's own retries give up with "last error: 429 ...").
Any other error, or any error after the run was created (a notebook failure, a timeout, a wrong
token), keeps the old rule: one retry, then fail. A refused try costs nothing, so the 12 tries can't
touch the Free Edition daily quota. See docs/runbooks/quota_errors.md.

The Airflow side is the operator subclass in airflow/dags/bank_health_weekly.py; this module holds
the decisions so they can be tested without Airflow.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ingestion.alerts import first_lines, notify

REFUSAL_RETRY_DELAY = timedelta(hours=2)
REFUSAL_RETRIES = 12  # 12 x 2 h = 24 h of waiting after the first refusal
OTHER_ERROR_TRIES = 2  # any other error: the first try and one retry, as before
RUNBOOK = "docs/runbooks/quota_errors.md#databricks-refused-to-start-the-run"
# Airflow Variable holding the run_id whose RETRYING message was already sent (one per run).
NOTICE_VARIABLE = "bank_health_databricks_refusal_notice"
CT = ZoneInfo("America/Chicago")

_REFUSED_TO_START_RE = re.compile(
    r"FEATURE_DISABLED[\s\S]*?(?:temporar|new runs)"
    r"|Triggering new runs[\s\S]*?disabled"
    r"|RESOURCE_EXHAUSTED"
    r"|last error: 429\b"
    r"|\b429 Client Error",
    re.I,
)


def is_start_refusal(error: Any, run_started: bool) -> bool:
    """True when Databricks refused to start the run (nothing ran), so waiting can fix it."""
    return not run_started and bool(_REFUSED_TO_START_RE.search(str(error or "")))


def give_up_now(error: Any, run_started: bool, try_number: int) -> bool:
    """True when this failure must not be retried: not a start refusal, and the one retry is used."""
    return not is_start_refusal(error, run_started) and try_number >= OTHER_ERROR_TRIES


def notice_lines(
    *, run_id: str, try_number: int, max_tries: int | None, error: Any, now: datetime
) -> list[str]:
    # Airflow: max_tries = retries; try 1 is the first. Tries still to come after this one:
    left = max(max_tries - try_number + 1, 0) if isinstance(max_tries, int) else None
    if left == 0:
        plan = "That was the last try: a FAILED message follows."
    elif left:
        last = (now + REFUSAL_RETRY_DELAY * left).astimezone(CT)
        plan = (
            f"Airflow tries again every {_hours(REFUSAL_RETRY_DELAY)}, up to {left} more times "
            f"(the last at about {last:%a %d %b %H:%M} CT)."
        )
    else:
        plan = f"Airflow tries again every {_hours(REFUSAL_RETRY_DELAY)}."
    return [
        f"Run: {run_id}",
        "Databricks refused to start the job: nothing ran, no compute used.",
        plan,
        "Nothing to do: you'll get OK when it goes through, or FAILED if it is still refused at the end.",
        "Error:\n" + (first_lines(error, n=3) or "(no message)"),
        f"Runbook: {RUNBOOK}",
    ]


def notify_once(
    *,
    dag_id: str,
    task_id: str,
    run_id: str,
    try_number: int,
    max_tries: int | None,
    error: Any,
    already_sent_for: Callable[[], str | None],
    mark_sent: Callable[[str], None],
    now: datetime | None = None,
    send: Callable[..., Any] = notify,
) -> bool:
    """Send the RETRYING message the first time a run is refused (not on every try).
    Returns True if it was sent. Never raises: a message must not change the task's outcome."""
    try:
        if already_sent_for() == run_id:
            return False
        send(
            f"RETRYING: {dag_id} / {task_id}: Databricks refused to start the run",
            notice_lines(
                run_id=run_id,
                try_number=try_number,
                max_tries=max_tries,
                error=error,
                now=now or datetime.now(CT),
            ),
        )
        mark_sent(run_id)
        return True
    except Exception:  # noqa: BLE001 (the retry matters more than the message)
        return False


def _hours(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    return f"{hours:g} h"
