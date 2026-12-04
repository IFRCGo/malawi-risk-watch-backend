import logging
import secrets
from datetime import date

from celery import shared_task
from django.utils import timezone

from apps.pipeline.extraction.arc.pipeline import ArcPipeline
from apps.pipeline.extraction.jba.pipeline import JBAPipeline
from apps.pipeline.models import ArcIngestionRun, IngestionStatus, JbaIngestionRun

logger = logging.getLogger(__name__)

# Retry policy shared by both pipelines
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 600  # delay before the first retry
RETRY_BACKOFF_MAX = 3600  # cap on any single retry delay
RETRY_JITTER_RATIO = 0.25  # ±25%, so parallel runs never retry in lockstep


def retry_countdown(retries: int) -> int:
    """Exponential backoff with jitter, in seconds."""
    delay = min(RETRY_BACKOFF_BASE * (2**retries), RETRY_BACKOFF_MAX)
    spread = round(delay * RETRY_JITTER_RATIO)
    return delay - spread + secrets.randbelow(2 * spread + 1)


@shared_task(
    bind=True,
    max_retries=MAX_RETRIES,
    # Acknowledge only after the task finishes, and requeue it if the worker process dies (OOM, pod
    # restart). Otherwise a killed worker loses the task and leaves the run RUNNING forever.
    acks_late=True,
    reject_on_worker_lost=True,
)
def run_jba_pipeline(self, jba_ingestion_run_id: int) -> None:
    try:
        ingestion_run = JbaIngestionRun.objects.get(id=jba_ingestion_run_id)
    except JbaIngestionRun.DoesNotExist:
        logger.error("JbaIngestionRun %s not found, aborting", jba_ingestion_run_id)
        return

    if ingestion_run.status == IngestionStatus.SUCCESS:
        # A redelivery after the worker died between commit and ack; running again would hit the unique constraints.
        logger.info("JbaIngestionRun %s already succeeded, skipping", jba_ingestion_run_id)
        return

    ingestion_run.set_status(IngestionStatus.RUNNING)

    try:
        pipeline = JBAPipeline(jba_ingestion_run=ingestion_run)
        # pipeline.run() commits files/impacts + SUCCESS status atomically; no set_status here.
        pipeline.run()
    except Exception as exc:
        logger.exception("Pipeline failed for run_id=%s", jba_ingestion_run_id)
        ingestion_run.refresh_from_db(fields=["status"])
        if ingestion_run.status == IngestionStatus.SUCCESS:
            # Another delivery of this run (e.g. a --retry-stuck re-queue) committed first; keep its result.
            logger.warning("JbaIngestionRun %s succeeded in another attempt, dropping this one", jba_ingestion_run_id)
            return
        final = self.request.retries >= self.max_retries
        ingestion_run.record_error(exc, attempt=self.request.retries + 1, final=final)
        if final:
            raise
        raise self.retry(exc=exc, countdown=retry_countdown(self.request.retries)) from exc


@shared_task
def launch_jba_pipeline(run_date: str | None = None) -> None:
    """Create today's (or `run_date`'s) JBA ingestion run and queue it.

    `run_date` is an ISO date string (YYYY-MM-DD) selecting which SFTP day folder to ingest;
    it defaults to today, which is what the scheduled daily run uses. run_date is unique, so an
    existing run for the day is re-run only if it failed; otherwise this does nothing.
    """
    day = date.fromisoformat(run_date) if run_date else timezone.now().date()
    jba_ingestion_run, created = JbaIngestionRun.objects.get_or_create(
        run_date=day,
        defaults={"status": IngestionStatus.PENDING},
    )
    if not created:
        if jba_ingestion_run.status != IngestionStatus.FAILED:
            logger.info(
                "Skipping JBA pipeline for run_date=%s: run %s is already %s",
                day,
                jba_ingestion_run.id,
                jba_ingestion_run.status,
            )
            return
        # Failed runs roll back their files/impacts, so the existing row can simply be re-run.
        jba_ingestion_run.requeue()
    run_jba_pipeline.delay(jba_ingestion_run.id)  # type: ignore[attr-defined]
    logger.info("Queued JBA pipeline. Run ID: %s run_date=%s", jba_ingestion_run.id, jba_ingestion_run.run_date)


@shared_task(
    bind=True,
    max_retries=1,
    default_retry_delay=30,
    acks_late=True,
)
def launch_arc_pipeline(self, run_date: str | None = None) -> None:
    """Create an ARC ingestion run and queue it.

    `run_date` is an ISO date string (YYYY-MM-DD); the pipeline ingests the observations for the
    day before it. It defaults to today, which is what the scheduled daily run uses.
    """
    run = ArcIngestionRun.objects.create(
        status=ArcIngestionRun.Status.PENDING,
        run_date=date.fromisoformat(run_date) if run_date else timezone.now().date(),
    )
    run_arc_pipeline.delay(run.pk)  # type: ignore[attr-defined]
    logger.info("Queued ARC pipeline. Run ID: %s run_date=%s", run.pk, run.run_date)


@shared_task(
    bind=True,
    max_retries=MAX_RETRIES,
    acks_late=True,
    reject_on_worker_lost=True,
)
def run_arc_pipeline(self, arc_ingestion_run_id: int) -> None:
    try:
        ingestion_run = ArcIngestionRun.objects.get(pk=arc_ingestion_run_id)
    except ArcIngestionRun.DoesNotExist:
        logger.error("ArcIngestionRun %s not found, aborting", arc_ingestion_run_id)
        return

    ingestion_run.set_status(ArcIngestionRun.Status.RUNNING)

    try:
        pipeline = ArcPipeline(arc_ingestion_run=ingestion_run)
        pipeline.run()
    except Exception as exc:
        logger.exception("Pipeline failed for run_id=%s", arc_ingestion_run_id)
        if self.request.retries >= self.max_retries:
            ingestion_run.set_status(ArcIngestionRun.Status.FAILED)
            raise
        raise self.retry(exc=exc, countdown=retry_countdown(self.request.retries)) from exc


@shared_task
def celery_queue_uptime_check(queue: str):
    """Check the availability of the Queue."""
    logger.info("Celery Queue %s is consuming tasks.", queue)
