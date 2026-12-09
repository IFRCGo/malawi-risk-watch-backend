import datetime
from decimal import Decimal

import strawberry
import strawberry_django
from strawberry_django.pagination import NodeType, OffsetPaginated

from apps.admin_areas.graphql.types import AdminAreaType
from apps.pipeline.models import (
    ArcIngestionRun,
    ArcRainfallObservation,
    ArcTriggerEvent,
    Dataset,
    DatasetGrid,
    DatasetKind,
    DatasetMetric,
    DatasetValueType,
    FloodForecastFile,
    FloodForecastImpact,
    GridShape,
    IngestionStatus,
    JbaIngestionRun,
)
from apps.users.graphql.types import UserType
from main.graphql.types import FileType


# Kept generic so the optimizer can still resolve NodeType; the "OffsetPaginated" name
@strawberry.type(name="OffsetPaginated")
class IngestionRunOffsetPaginated(OffsetPaginated[NodeType]):
    @strawberry.field(description="Run date of the latest successful ingestion run (ignores filters).")
    async def last_successful_run_date(self) -> datetime.date | None:
        if self.queryset is None:
            return None
        return await (
            self.queryset.model.objects.filter(status=IngestionStatus.SUCCESS)
            .order_by("-run_date")
            .values_list("run_date", flat=True)
            .afirst()
        )


# ---------------------------------------------------------------------------
# JBA ingestion
# ---------------------------------------------------------------------------


@strawberry_django.type(JbaIngestionRun)
class JbaIngestionRunType:
    id: strawberry.ID
    run_date: strawberry.auto
    forecast_issue_time: strawberry.auto
    status: strawberry.auto
    files_expected: strawberry.auto
    files_processed: strawberry.auto
    # Single CSV covering all lead times for this run
    csv: FileType | None
    error_log: strawberry.auto
    started_at: strawberry.auto
    completed_at: strawberry.auto


@strawberry_django.type(FloodForecastFile)
class FloodForecastFileType:
    id: strawberry.ID
    ingestion_run_id: strawberry.ID | None
    forecast_issue_date: strawberry.auto
    forecast_target_date: strawberry.auto
    tiff: FileType
    original_filename: strawberry.auto
    file_size_bytes: strawberry.auto
    created_at: strawberry.auto

    @strawberry.field(description="Computed as forecast_target_date - forecast_issue_date.")
    def lead_time_days(self) -> int | None:
        if self.forecast_target_date and self.forecast_issue_date:
            return (self.forecast_target_date - self.forecast_issue_date).days
        return None


@strawberry_django.type(FloodForecastImpact)
class FloodForecastImpactType:
    id: strawberry.ID
    forecast_file_id: strawberry.ID | None
    admin_area_id: strawberry.ID
    admin_area: AdminAreaType
    forecast_issue_date: strawberry.auto
    forecast_target_date: strawberry.auto
    band_5_mean: Decimal | None
    band_5_median: Decimal | None
    band_5_p75: Decimal | None
    band_5_p90: Decimal | None
    band_5_max: Decimal | None
    ensembles_nonzero_count: strawberry.auto
    created_at: strawberry.auto

    @strawberry.field(description="Computed as forecast_target_date - forecast_issue_date.")
    def lead_time_days(self) -> int | None:
        if self.forecast_target_date and self.forecast_issue_date:
            return (self.forecast_target_date - self.forecast_issue_date).days
        return None


# ---------------------------------------------------------------------------
# ARC rainfall
# ---------------------------------------------------------------------------


@strawberry_django.type(ArcIngestionRun)
class ArcIngestionRunType:
    id: strawberry.ID
    run_date: strawberry.auto
    status: strawberry.auto
    rows_expected: strawberry.auto
    rows_processed: strawberry.auto
    source_csv: FileType | None
    error_log: strawberry.auto
    started_at: strawberry.auto
    completed_at: strawberry.auto


@strawberry_django.type(ArcRainfallObservation)
class ArcRainfallObservationType:
    id: strawberry.ID
    ingestion_run_id: strawberry.ID | None
    observation_date: strawberry.auto
    admin_area_id: strawberry.ID
    admin_area: AdminAreaType
    rainfall_raw: Decimal | None
    rainfall: Decimal | None
    impact: Decimal | None
    event_rp: strawberry.auto
    cell_trigger: strawberry.auto
    ingested_at: strawberry.auto


@strawberry_django.type(ArcTriggerEvent)
class ArcTriggerEventType:
    id: strawberry.ID
    trigger_date: strawberry.auto
    triggered_admin_areas_count: strawberry.auto
    affected_admin_areas: list[int] | None
    status: strawberry.auto
    reviewed_by_id: strawberry.ID | None
    reviewed_by: UserType | None
    reviewed_at: strawberry.auto
    review_notes: strawberry.auto
    email_sent_at: strawberry.auto
    created_at: strawberry.auto


# ---------------------------------------------------------------------------
# Map datasets
# ---------------------------------------------------------------------------


@strawberry_django.type(DatasetMetric)
class DatasetMetricType:
    id: strawberry.ID
    column: strawberry.auto
    label: strawberry.auto
    value_type: DatasetValueType


@strawberry_django.type(DatasetGrid)
class DatasetGridType:
    id: strawberry.ID
    shape: GridShape
    size_km: strawberry.auto
    min_count: strawberry.auto
    count: strawberry.auto
    suppressed_count: strawberry.auto
    file: FileType

    @strawberry_django.field(only=["size_km"], description="Area of one cell (size_km squared).")
    def cell_area_km2(self, root: strawberry.Parent[DatasetGrid]) -> float:
        return root.cell_area_km2


@strawberry_django.type(Dataset)
class DatasetType:
    id: strawberry.ID
    key: strawberry.auto
    title: strawberry.auto
    description: strawberry.auto
    source_url: strawberry.auto
    kind: DatasetKind
    file: FileType | None
    join_column: strawberry.auto
    count_label: strawberry.auto
    admin_area: AdminAreaType | None
    data_updated_at: strawberry.auto
    metrics: list[DatasetMetricType]
    grids: list[DatasetGridType]
