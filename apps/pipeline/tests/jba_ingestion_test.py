"""Tests for JBA ingestion run bookkeeping: one run per day, retries, errors and stuck runs."""

import typing
from collections.abc import Iterator
from datetime import date, timedelta
from io import StringIO
from unittest import mock

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from apps.pipeline.models import JBA_MAX_ATTEMPTS, JBA_STUCK_AFTER, IngestionStatus, JbaIngestionRun
from apps.pipeline.tasks import launch_jba_pipeline, run_jba_pipeline

if typing.TYPE_CHECKING:
    from celery import Task
    from celery.result import EagerResult

DAY = date(2026, 1, 10)


def _run(
    status: IngestionStatus,
    day: date = DAY,
    *,
    idle: timedelta = timedelta(0),
    attempts: int = 0,
    error_log: dict | None = None,
) -> JbaIngestionRun:
    run = JbaIngestionRun.objects.create(run_date=day, status=status, attempts=attempts, error_log=error_log)
    if idle:
        JbaIngestionRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - idle)
        run.refresh_from_db()
    return run


def _execute(run_pk: int) -> "EagerResult":
    """Run the task in-process, retries included (Celery runs eager retries immediately)."""
    return typing.cast("Task", run_jba_pipeline).apply(args=[run_pk])


def _succeed(run_pk: int) -> typing.Callable[[], None]:
    """A pipeline.run() stand-in that commits SUCCESS, like the real one."""

    def run() -> None:
        JbaIngestionRun.objects.filter(pk=run_pk).update(status=IngestionStatus.SUCCESS)

    return run


@pytest.fixture
def queued() -> Iterator[mock.MagicMock]:
    with mock.patch.object(run_jba_pipeline, "delay") as delay:
        yield delay


# ---------------------------------------------------------------------------
# launch_jba_pipeline
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_launch_creates_and_queues_a_new_day(queued: mock.MagicMock):
    launch_jba_pipeline(DAY.isoformat())

    run = JbaIngestionRun.objects.get(run_date=DAY)
    assert run.status == IngestionStatus.PENDING
    queued.assert_called_once_with(run.pk)


@pytest.mark.django_db
@pytest.mark.parametrize("status", [IngestionStatus.SUCCESS, IngestionStatus.RUNNING, IngestionStatus.PENDING])
def test_launch_leaves_an_existing_run_alone(queued: mock.MagicMock, status: IngestionStatus):
    _run(status)

    launch_jba_pipeline(DAY.isoformat())

    assert JbaIngestionRun.objects.filter(run_date=DAY).count() == 1
    assert JbaIngestionRun.objects.get(run_date=DAY).status == status
    queued.assert_not_called()


@pytest.mark.django_db
def test_launch_reruns_a_failed_day_on_the_same_row(queued: mock.MagicMock):
    run = _run(IngestionStatus.FAILED, attempts=JBA_MAX_ATTEMPTS, error_log={"type": "OSError", "attempt": 4})

    launch_jba_pipeline(DAY.isoformat())

    run.refresh_from_db()
    assert run.status == IngestionStatus.PENDING
    assert run.error_log is None
    assert run.attempts == 0  # a fresh attempt budget
    assert JbaIngestionRun.objects.filter(run_date=DAY).count() == 1
    queued.assert_called_once_with(run.pk)


# ---------------------------------------------------------------------------
# run_jba_pipeline
# ---------------------------------------------------------------------------


def test_run_task_is_requeued_when_its_worker_dies():
    assert run_jba_pipeline.acks_late is True
    assert run_jba_pipeline.reject_on_worker_lost is True


@pytest.mark.django_db
@pytest.mark.parametrize("status", [IngestionStatus.SUCCESS, IngestionStatus.FAILED])
def test_run_skips_a_stale_delivery_for_a_finished_run(status: IngestionStatus):
    """E.g. a redelivery after the worker died between commit and ack must not re-ingest."""
    run = _run(status, attempts=1)

    with mock.patch("apps.pipeline.tasks.JBAPipeline") as pipeline:
        _execute(run.pk)

    pipeline.assert_not_called()
    run.refresh_from_db()
    assert run.status == status
    assert run.attempts == 1


@pytest.mark.django_db
def test_run_records_each_failed_attempt_and_retries():
    run = _run(IngestionStatus.PENDING)

    succeed = _succeed(run.pk)
    attempts = iter([FileNotFoundError("no raster folder"), None])

    def fail_once_then_succeed() -> None:
        error = next(attempts)
        if error is not None:
            raise error
        succeed()

    with mock.patch("apps.pipeline.tasks.JBAPipeline") as pipeline:
        pipeline.return_value.run.side_effect = fail_once_then_succeed
        _execute(run.pk)

    run.refresh_from_db()
    assert run.status == IngestionStatus.SUCCESS
    assert pipeline.return_value.run.call_count == 2
    assert run.attempts == 2
    # The failed first attempt stays visible on the successful run.
    assert run.error_log is not None
    assert run.error_log["type"] == "FileNotFoundError"
    assert run.error_log["message"] == "no raster folder"
    assert run.error_log["attempt"] == 1
    assert run.error_log["final"] is False


@pytest.mark.django_db
def test_run_fails_after_the_last_retry_with_the_error_saved():
    run = _run(IngestionStatus.PENDING)

    with mock.patch("apps.pipeline.tasks.JBAPipeline") as pipeline:
        pipeline.return_value.run.side_effect = TimeoutError()
        result = _execute(run.pk)

    assert result.failed()
    assert pipeline.return_value.run.call_count == JBA_MAX_ATTEMPTS
    run.refresh_from_db()
    assert run.status == IngestionStatus.FAILED
    assert run.error_log is not None
    assert run.error_log["type"] == "TimeoutError"
    assert run.error_log["message"] == "TimeoutError()"  # falls back to repr when str() is empty
    assert run.error_log["attempt"] == JBA_MAX_ATTEMPTS
    assert run.error_log["final"] is True


@pytest.mark.django_db
def test_a_redelivery_after_the_worker_died_records_it_and_continues():
    # Attempt 2 started (attempts=2) but only attempt 1 recorded an error: attempt 2's worker died.
    run = _run(IngestionStatus.RUNNING, attempts=2, error_log={"type": "OSError", "attempt": 1, "final": False})

    with mock.patch("apps.pipeline.tasks.JBAPipeline") as pipeline:
        pipeline.return_value.run.side_effect = _succeed(run.pk)
        _execute(run.pk)

    pipeline.return_value.run.assert_called_once()
    run.refresh_from_db()
    assert run.status == IngestionStatus.SUCCESS
    assert run.attempts == 3
    assert run.error_log is not None
    assert run.error_log["type"] == "WorkerLostError"
    assert run.error_log["attempt"] == 2
    assert run.error_log["final"] is False


@pytest.mark.django_db
def test_a_redelivery_after_the_worker_died_on_the_last_attempt_fails_the_run():
    run = _run(IngestionStatus.RUNNING, attempts=JBA_MAX_ATTEMPTS)

    with mock.patch("apps.pipeline.tasks.JBAPipeline") as pipeline:
        _execute(run.pk)

    pipeline.assert_not_called()
    run.refresh_from_db()
    assert run.status == IngestionStatus.FAILED
    assert run.attempts == JBA_MAX_ATTEMPTS
    assert run.error_log is not None
    assert run.error_log["type"] == "WorkerLostError"
    assert run.error_log["attempt"] == JBA_MAX_ATTEMPTS
    assert run.error_log["final"] is True


@pytest.mark.django_db
def test_redeliveries_and_retries_share_one_attempt_budget():
    # Attempts 1-2 died with their workers; 3 and 4 raise. The run fails after attempt 4, not 3 retries later.
    run = _run(IngestionStatus.RUNNING, attempts=2)

    with mock.patch("apps.pipeline.tasks.JBAPipeline") as pipeline:
        pipeline.return_value.run.side_effect = OSError("connection reset")
        _execute(run.pk)

    assert pipeline.return_value.run.call_count == JBA_MAX_ATTEMPTS - 2
    run.refresh_from_db()
    assert run.status == IngestionStatus.FAILED
    assert run.attempts == JBA_MAX_ATTEMPTS
    assert run.error_log is not None
    assert run.error_log["type"] == "OSError"
    assert run.error_log["final"] is True


@pytest.mark.django_db
def test_a_failed_duplicate_delivery_does_not_overwrite_success():
    run = _run(IngestionStatus.PENDING)

    def fail_after_another_delivery_succeeded() -> None:
        _succeed(run.pk)()
        raise RuntimeError("duplicate key value violates unique constraint")

    with mock.patch("apps.pipeline.tasks.JBAPipeline") as pipeline:
        pipeline.return_value.run.side_effect = fail_after_another_delivery_succeeded
        _execute(run.pk)

    assert pipeline.return_value.run.call_count == 1
    run.refresh_from_db()
    assert run.status == IngestionStatus.SUCCESS
    assert run.error_log is None


# ---------------------------------------------------------------------------
# is_stuck
# ---------------------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "idle", "expected"),
    [
        (IngestionStatus.RUNNING, JBA_STUCK_AFTER + timedelta(minutes=1), True),
        (IngestionStatus.PENDING, JBA_STUCK_AFTER + timedelta(minutes=1), True),
        (IngestionStatus.RUNNING, JBA_STUCK_AFTER - timedelta(minutes=1), False),
        (IngestionStatus.SUCCESS, timedelta(days=30), False),
        (IngestionStatus.FAILED, timedelta(days=30), False),
    ],
)
def test_is_stuck(status: IngestionStatus, idle: timedelta, expected: bool):
    assert _run(status, idle=idle).is_stuck() is expected


@pytest.mark.django_db
def test_status_changes_refresh_updated_at():
    run = _run(IngestionStatus.PENDING, idle=timedelta(hours=5))

    run.set_status(IngestionStatus.RUNNING)

    assert not run.is_stuck()


# ---------------------------------------------------------------------------
# extract_jba_data
# ---------------------------------------------------------------------------


def _backfill(*args: str) -> tuple[str, list[str]]:
    """Run the command; return its output and the days it launched as new runs."""
    out = StringIO()
    with mock.patch.object(launch_jba_pipeline, "delay") as launch:
        call_command("extract_jba_data", *args, stdout=out)
    return out.getvalue(), [c.args[0] for c in launch.call_args_list]


@pytest.mark.django_db
def test_backfill_queues_new_days_reruns_failed_and_skips_the_rest(queued: mock.MagicMock):
    failed = _run(IngestionStatus.FAILED, DAY + timedelta(days=1))
    _run(IngestionStatus.SUCCESS, DAY + timedelta(days=2))
    stuck = _run(IngestionStatus.RUNNING, DAY + timedelta(days=3), idle=JBA_STUCK_AFTER * 2)

    output, launched = _backfill("--start", "2026-01-10", "--end", "2026-01-13")

    assert launched == ["2026-01-10"]
    queued.assert_called_once_with(failed.pk)
    failed.refresh_from_db()
    stuck.refresh_from_db()
    assert failed.status == IngestionStatus.PENDING
    assert stuck.status == IngestionStatus.RUNNING  # stuck runs need --retry-stuck
    assert "Queued 1 new JBA run(s), re-queued 1, skipped 2." in output


@pytest.mark.django_db
def test_backfill_retry_stuck_reruns_only_stale_runs(queued: mock.MagicMock):
    stuck = _run(IngestionStatus.RUNNING, DAY, idle=JBA_STUCK_AFTER * 2)
    _run(IngestionStatus.RUNNING, DAY + timedelta(days=1), idle=timedelta(minutes=10))

    output, launched = _backfill("--start", "2026-01-10", "--end", "2026-01-11", "--retry-stuck")

    assert launched == []
    queued.assert_called_once_with(stuck.pk)
    stuck.refresh_from_db()
    assert stuck.status == IngestionStatus.PENDING
    assert "Re-queued 2026-01-10 (stuck in running)" in output
    assert "Skipped 2026-01-11 (existing run is running)" in output


@pytest.mark.django_db
def test_backfill_retry_stuck_needs_dates():
    with pytest.raises(CommandError, match="--retry-stuck needs"):
        call_command("extract_jba_data", "--retry-stuck")
