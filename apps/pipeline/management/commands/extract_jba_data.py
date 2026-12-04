import typing
from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser

from apps.pipeline.management.date_range import add_date_range_arguments, resolve_dates
from apps.pipeline.models import JBA_STUCK_AFTER, IngestionStatus, JbaIngestionRun
from apps.pipeline.tasks import launch_jba_pipeline, run_jba_pipeline


class Command(BaseCommand):
    help = (
        "Trigger the JBA pipeline. Without arguments, ingests today's forecast. "
        "Use --date for a single past day or --start/--end (inclusive) to backfill a range; "
        "one ingestion run is queued per day. Days that already have a run are skipped, except failed runs, "
        "which are re-run."
    )

    @typing.override
    def add_arguments(self, parser: CommandParser) -> None:
        add_date_range_arguments(parser)
        parser.add_argument(
            "--retry-stuck",
            action="store_true",
            help=(
                f"Also re-run days whose run is PENDING/RUNNING with no status change for {JBA_STUCK_AFTER} "
                "(the worker died mid-run). Needs --date or --start/--end."
            ),
        )

    @typing.override
    def handle(self, *args: Any, **options: Any) -> None:
        dates = resolve_dates(options["date"], options["start"], options["end"])
        retry_stuck: bool = options["retry_stuck"]

        if dates is None:
            if retry_stuck:
                raise CommandError("--retry-stuck needs --date or --start/--end.")
            launch_jba_pipeline.delay()  # type: ignore[attr-defined]
            self.stdout.write(self.style.SUCCESS("Queued JBA extraction for today."))
            return

        # run_date is unique on JbaIngestionRun, so a day can only ever have one run row.
        existing = {run.run_date: run for run in JbaIngestionRun.objects.filter(run_date__in=dates)}

        queued = retried = skipped = 0
        for day in dates:
            run = existing.get(day)
            if run is None:
                launch_jba_pipeline.delay(day.isoformat())  # type: ignore[attr-defined]
                self.stdout.write(f"  Queued {day}")
                queued += 1
            elif run.status == IngestionStatus.FAILED or (retry_stuck and run.is_stuck()):
                # Failed runs roll back their files/impacts, and a stuck run never committed any,
                # so the existing row can simply be re-run.
                reason = "previous run failed" if run.status == IngestionStatus.FAILED else f"stuck in {run.status}"
                run.requeue()
                run_jba_pipeline.delay(run.pk)  # type: ignore[attr-defined]
                self.stdout.write(f"  Re-queued {day} ({reason})")
                retried += 1
            else:
                self.stdout.write(f"  Skipped {day} (existing run is {run.status})")
                skipped += 1

        self.stdout.write(
            self.style.SUCCESS(f"Queued {queued} new JBA run(s), re-queued {retried}, skipped {skipped}."),
        )
