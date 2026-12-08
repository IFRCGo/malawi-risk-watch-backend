import typing
from datetime import datetime, timedelta

from django.contrib.postgres.fields import ArrayField
from django.db import models
from django.utils import timezone
from django_stubs_ext.db.models.manager import RelatedManager

# ---------------------------------------------------------------------------
# Choices
# ---------------------------------------------------------------------------


class IngestionStatus(models.TextChoices):
    """Status of a JBA or ARC ingestion run."""

    PENDING = "pending", "Pending"
    RUNNING = "running", "Running"
    SUCCESS = "success", "Success"
    FAILED = "failed", "Failed"
    PARTIAL = "partial", "Partial"


class TriggerEventStatus(models.TextChoices):
    """Workflow status of an ARC parametric trigger event."""

    PENDING_REVIEW = "pending_review", "Pending Review"
    CONFIRMED = "confirmed", "Confirmed"
    REJECTED = "rejected", "Rejected"
    SENT = "sent", "Sent"
    SEND_FAILED = "send_failed", "Send Failed"


# ---------------------------------------------------------------------------
# JBA ingestion
# ---------------------------------------------------------------------------

# A live run changes status at least this often: each attempt is capped by the 35 min Celery
# time limit and each retry wait by ~50 min, so 2 h without a change means the worker died.
JBA_STUCK_AFTER = timedelta(hours=2)
# Attempts per run, however each one ends: an error (then a Celery retry) or the worker dying
# (then a redelivery). The run is marked FAILED once they are used up.
JBA_MAX_ATTEMPTS = 4


class JbaIngestionRun(models.Model):
    """Tracks each daily JBA fetch job."""

    Status = IngestionStatus  # convenience alias

    run_date = models.DateField(unique=True)
    forecast_issue_time = models.DateTimeField(null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=IngestionStatus.choices,
        default=IngestionStatus.PENDING,
    )
    files_expected = models.IntegerField(null=True, blank=True)
    files_processed = models.IntegerField(null=True, blank=True)
    csv = models.FileField(upload_to="jba/csv/", null=True, blank=True)
    error_log = models.JSONField(null=True, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    # Last status change. A PENDING/RUNNING run that has not changed for a long time is stuck.
    updated_at = models.DateTimeField(auto_now=True)
    # Attempts started since the run was (re)queued, counted by the task itself because Celery does
    # not count redeliveries after a worker dies.
    attempts = models.PositiveSmallIntegerField(default=0)

    id: int
    # reverse relation type hints
    forecast_files: typing.ClassVar[RelatedManager["FloodForecastFile"]]

    class Meta:
        verbose_name = "JBA Ingestion Run"
        verbose_name_plural = "JBA Ingestion Runs"
        ordering = ["-run_date"]

    @typing.override
    def __str__(self) -> str:
        return f"JBA run {self.run_date} [{self.status}]"

    def set_status(self, status: IngestionStatus):
        self.status = status
        update_fields = ["status", "updated_at"]
        self.save(update_fields=update_fields)

    def is_stuck(self, now: datetime | None = None) -> bool:
        """True when the run is PENDING/RUNNING but its status has not changed for JBA_STUCK_AFTER."""
        if self.status not in (IngestionStatus.PENDING, IngestionStatus.RUNNING):
            return False
        return (now or timezone.now()) - self.updated_at > JBA_STUCK_AFTER

    def requeue(self) -> None:
        """Reset the run to PENDING with a fresh attempt budget; the caller queues the task."""
        self.status = IngestionStatus.PENDING
        self.error_log = None
        self.attempts = 0
        self.save(update_fields=["status", "error_log", "attempts", "updated_at"])

    def last_attempt_died(self) -> bool:
        """True when an attempt was started but recorded no outcome, i.e. its worker died."""
        recorded = self.error_log.get("attempt") if isinstance(self.error_log, dict) else None
        return self.attempts > 0 and recorded != self.attempts

    def start_attempt(self) -> None:
        """Mark the run RUNNING and count the attempt."""
        self.status = IngestionStatus.RUNNING
        self.attempts += 1
        self.save(update_fields=["status", "attempts", "updated_at"])

    def record_error(self, exc: BaseException, *, attempt: int, final: bool) -> None:
        """Save the latest attempt's error. The status becomes FAILED only on the final attempt."""
        self.error_log = {
            "type": type(exc).__name__,
            "message": (str(exc) or repr(exc))[:2000],
            "attempt": attempt,
            "final": final,
            "at": timezone.now().isoformat(),
        }
        update_fields = ["error_log", "updated_at"]
        if final:
            self.status = IngestionStatus.FAILED
            update_fields.append("status")
        self.save(update_fields=update_fields)


class FloodForecastFile(models.Model):
    """One TIFF file downloaded from JBA, stored in Azure Blob.

    JBA delivers 10 TIFFs per day (one per lead time) plus a single CSV for the
    whole run — the CSV URL lives on JbaIngestionRun, not here.

    lead_time_days is NOT a column — derive it as:
        forecast_target_date - forecast_issue_date
    """

    ingestion_run = models.ForeignKey(
        JbaIngestionRun,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="forecast_files",
    )
    forecast_issue_date = models.DateField()
    forecast_target_date = models.DateField()
    tiff = models.FileField(upload_to="jba/tiff/")
    original_filename = models.TextField(null=True, blank=True)
    file_size_bytes = models.BigIntegerField(null=True, blank=True)
    # bounds (GEOMETRY(Polygon, 4326)) — added via RunSQL in migration, not mapped here
    created_at = models.DateTimeField(auto_now_add=True)

    # reverse relation type hints
    impacts: typing.ClassVar[RelatedManager["FloodForecastImpact"]]

    class Meta:
        verbose_name = "Flood Forecast File"
        verbose_name_plural = "Flood Forecast Files"
        ordering = ["-forecast_issue_date"]
        constraints = [
            models.UniqueConstraint(
                fields=["forecast_issue_date", "forecast_target_date"],
                name="unique_forecast_issue_target_date",
            ),
        ]

    @typing.override
    def __str__(self) -> str:
        return f"Forecast {self.forecast_issue_date} → {self.forecast_target_date}"


class FloodForecastImpact(models.Model):
    """Ensemble-aggregated band_5 stats, one row per admin area per (issue, target) date pair.

    Raw 51-ensemble values are NOT retained — the source CSV in blob storage
    is the authoritative record.
    """

    forecast_file = models.ForeignKey(
        FloodForecastFile,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="impacts",
    )
    admin_area = models.ForeignKey(
        "admin_areas.AdminArea",
        on_delete=models.PROTECT,
        related_name="flood_impacts",
    )
    forecast_issue_date = models.DateField()
    forecast_target_date = models.DateField()
    # NUMERIC columns — DecimalField with generous precision
    band_5_mean = models.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)
    band_5_median = models.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)
    band_5_p75 = models.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)
    band_5_p90 = models.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)
    band_5_max = models.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)
    ensembles_nonzero_count = models.IntegerField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "Flood Forecast Impact"
        verbose_name_plural = "Flood Forecast Impacts"
        ordering = ["-forecast_issue_date"]
        constraints = [
            models.UniqueConstraint(
                fields=["forecast_issue_date", "forecast_target_date", "admin_area"],
                name="unique_impact_issue_target_admin",
            ),
        ]

    @typing.override
    def __str__(self) -> str:
        return f"Impact {self.forecast_issue_date} → {self.forecast_target_date} [{self.admin_area_id}]"  # type: ignore[reportAttributeAccessIssue]


# ---------------------------------------------------------------------------
# ARC parametric rainfall
# ---------------------------------------------------------------------------


class ArcIngestionRun(models.Model):
    """Tracks each daily ARC fetch job.

    Mirrors JbaIngestionRun so operators have a single place to check whether
    today's ingestion ran successfully and to diagnose failures.
    """

    Status = IngestionStatus  # convenience alias

    run_date = models.DateField(unique=True)
    status = models.CharField(
        max_length=20,
        choices=IngestionStatus.choices,
        default=IngestionStatus.PENDING,
    )
    rows_expected = models.IntegerField(null=True, blank=True)
    rows_processed = models.IntegerField(null=True, blank=True)
    source_csv = models.FileField(upload_to="arc/csv/", null=True, blank=True)
    error_log = models.JSONField(null=True, blank=True)
    started_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    # reverse relation type hints
    observations: typing.ClassVar[RelatedManager["ArcRainfallObservation"]]

    class Meta:
        verbose_name = "ARC Ingestion Run"
        verbose_name_plural = "ARC Ingestion Runs"
        ordering = ["-run_date"]

    @typing.override
    def __str__(self) -> str:
        return f"ARC run {self.run_date} [{self.status}]"

    def set_status(self, status: IngestionStatus):
        self.status = status
        update_fields = ["status"]
        self.save(update_fields=update_fields)


class ArcRainfallObservation(models.Model):
    """ARC parametric rainfall observation, keyed by admin area.

    Column name cell_trigger is preserved from the JBA source CSV for
    traceability — do not rename.
    """

    ingestion_run = models.ForeignKey(
        ArcIngestionRun,
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="observations",
    )
    observation_date = models.DateField()
    admin_area = models.ForeignKey(
        "admin_areas.AdminArea",
        on_delete=models.PROTECT,
        related_name="arc_observations",
    )
    rainfall_raw = models.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)
    rainfall = models.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)
    impact = models.DecimalField(max_digits=20, decimal_places=8, null=True, blank=True)
    event_rp = models.IntegerField(null=True, blank=True)
    cell_trigger = models.BooleanField()
    ingested_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "ARC Rainfall Observation"
        verbose_name_plural = "ARC Rainfall Observations"
        ordering = ["-observation_date"]
        constraints = [
            models.UniqueConstraint(
                fields=["observation_date", "admin_area"],
                name="unique_arc_obs_date_admin",
            ),
        ]

    @typing.override
    def __str__(self) -> str:
        return f"ARC {self.observation_date} [{self.admin_area_id}]"  # type: ignore[reportAttributeAccessIssue]


class ArcTriggerEvent(models.Model):
    """Workflow record created each time the ARC threshold trips.

    MRCS staff must confirm or reject before notifications go out.
    affected_admin_areas stores the integer PKs of AdminArea rows
    that crossed the threshold on trigger_date.
    """

    Status = TriggerEventStatus  # convenience alias

    trigger_date = models.DateField(unique=True)
    triggered_admin_areas_count = models.IntegerField()
    affected_admin_areas = ArrayField(models.IntegerField(), null=True, blank=True)
    status = models.CharField(
        max_length=20,
        choices=TriggerEventStatus.choices,
        default=TriggerEventStatus.PENDING_REVIEW,
    )
    reviewed_by = models.ForeignKey(
        "users.User",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="reviewed_trigger_events",
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_notes = models.TextField(null=True, blank=True)
    email_sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    # reverse relation type hints
    notification_logs: typing.ClassVar[RelatedManager["apps.notifications.models.NotificationLog"]]  # type: ignore[name-defined]  # noqa: F821

    class Meta:
        verbose_name = "ARC Trigger Event"
        verbose_name_plural = "ARC Trigger Events"
        ordering = ["-trigger_date"]

    @typing.override
    def __str__(self) -> str:
        return f"Trigger {self.trigger_date} [{self.status}]"

    def get_admin_review_path(self) -> str:
        """Relative URL to the admin review page for this event.

        Prepend APP_DOMAIN at the call site to form an absolute URL for emails.
        Example: f"{settings.APP_DOMAIN}{event.get_admin_review_path()}"
        """
        from django.urls import reverse

        return reverse("admin:pipeline_arctriggerevent_review", args=[self.pk])


# ---------------------------------------------------------------------------
# Map datasets: values per district or per grid cell
# ---------------------------------------------------------------------------


class DatasetKind(models.TextChoices):
    """What a dataset's file holds, which decides how clients can show it."""

    DISTRICT_TABLE = "district_table", "District table"
    GRID_CELLS = "grid_cells", "Grid cells"


class DatasetValueType(models.TextChoices):
    """What a metric's values are: counts can be sized (bubbles), rates and indices only shaded."""

    COUNT = "count", "Count"
    PERCENT = "percent", "Percent"
    INDEX = "index", "Index"


class GridShape(models.TextChoices):
    """Shape of the cells a grid-cells dataset is binned into."""

    HEXAGON = "hexagon", "Hexagon"
    SQUARE = "square", "Square"


class Dataset(models.Model):
    """A map dataset, described well enough that clients can offer it without fetching it.

    The list of datasets carries what each one is and how its values read. The
    data itself is a file fetched only when the dataset is shown:

    - district table: one CSV, a row per district keyed by ``join_column``, a
      column per metric (``load_hdx_data``);
    - grid cells: one GeoJSON per grid, a polygon per cell with the metric's
      value and the cell's point ``count`` (``load_gridded_layers``).
    """

    Kind = DatasetKind  # convenience alias

    key = models.SlugField(unique=True, help_text="Stable identifier set by the loader.")
    title = models.TextField()
    description = models.TextField(blank=True)
    source_url = models.URLField(blank=True, help_text="Where the data comes from, e.g. its HDX page.")
    kind = models.CharField(max_length=20, choices=DatasetKind.choices)
    file = models.FileField(upload_to="datasets/", null=True, blank=True, help_text="District tables: the CSV.")
    join_column = models.CharField(
        max_length=100,
        blank=True,
        help_text="District tables: column holding the district P-code.",
    )
    count_label = models.TextField(blank=True, help_text="Grid cells: what a cell's count counts, e.g. 'Households'.")
    admin_area = models.ForeignKey(
        "admin_areas.AdminArea",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="datasets",
        help_text="Grid cells: area the points were clipped to.",
    )
    data_updated_at = models.DateTimeField(
        help_text="When the data was produced (grid cells) or last loaded (district tables).",
    )

    # reverse relation type hints
    metrics: typing.ClassVar[RelatedManager["DatasetMetric"]]
    grids: typing.ClassVar[RelatedManager["DatasetGrid"]]

    class Meta:
        verbose_name = "Dataset"
        verbose_name_plural = "Datasets"
        ordering = ["title"]

    @typing.override
    def __str__(self) -> str:
        return self.title


class DatasetMetric(models.Model):
    """One value a dataset offers: a CSV column, or the ``value`` of every grid cell."""

    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="metrics")
    column = models.CharField(max_length=100, help_text="CSV column, or the GeoJSON property for grid cells.")
    label = models.TextField()
    value_type = models.CharField(max_length=10, choices=DatasetValueType.choices)
    position = models.PositiveSmallIntegerField(default=0)

    class Meta:
        verbose_name = "Dataset Metric"
        verbose_name_plural = "Dataset Metrics"
        ordering = ["position"]
        constraints = [
            models.UniqueConstraint(fields=["dataset", "column"], name="unique_metric_per_dataset"),
        ]

    @typing.override
    def __str__(self) -> str:
        return self.label


class DatasetGrid(models.Model):
    """One binning of a grid-cells dataset: a cell shape and size, with its own file.

    ``size_km`` is the side of a square with the same area as one cell, for both
    shapes, so a 2 km hexagon and a 2 km square both cover 4 km².
    """

    dataset = models.ForeignKey(Dataset, on_delete=models.CASCADE, related_name="grids")
    shape = models.CharField(max_length=10, choices=GridShape.choices)
    size_km = models.FloatField(help_text="Side of a square with the same area as one cell.")
    min_count = models.PositiveIntegerField(help_text="Cells with fewer points than this were dropped.")
    count = models.PositiveIntegerField(help_text="Points counted in the kept cells.")
    suppressed_count = models.PositiveIntegerField(help_text="Points in cells below the minimum.")
    file = models.FileField(upload_to="datasets/", help_text="GeoJSON, a polygon per cell.")

    class Meta:
        verbose_name = "Dataset Grid"
        verbose_name_plural = "Dataset Grids"
        ordering = ["size_km", "shape"]
        constraints = [
            models.UniqueConstraint(fields=["dataset", "shape", "size_km"], name="unique_grid_per_dataset"),
        ]

    @typing.override
    def __str__(self) -> str:
        return f"{self.size_km:g} km {self.shape}"

    @property
    def cell_area_km2(self) -> float:
        return self.size_km**2
