"""Management command to load HDX risk assessment datasets for Malawi as map datasets.

Fetches each CSV from the HEIGiT public storage, stores it in Django's file
storage (Azure Blob in prod, local media in dev) for clients to fetch, and
records it as a district-table ``Dataset`` with the columns it offers as
metrics. Safe to re-run — existing datasets and their files are replaced.

Source: https://data.humdata.org/dataset/malawi---risk-assessment-indicators
Dataset validity: 13 October 2025 – 13 April 2026

Usage:
    docker compose exec web python manage.py load_hdx_data
"""

import csv
import io
import typing
import urllib.request
from dataclasses import dataclass
from typing import Any

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.pipeline.datasets import save_dataset_file
from apps.pipeline.models import Dataset, DatasetKind, DatasetMetric, DatasetValueType

BASE_URL = "https://hot.storage.heigit.org/heigit-hdx-public/risk_assessment_inputs/mwi"
SOURCE_URL = "https://data.humdata.org/dataset/malawi---risk-assessment-indicators"
JOIN_COLUMN = "ADM2_PCODE"

COUNT = DatasetValueType.COUNT
PERCENT = DatasetValueType.PERCENT


@dataclass(frozen=True)
class Metric:
    column: str
    label: str
    value_type: str


@dataclass(frozen=True)
class HdxDatasetSpec:
    name: str
    title: str
    description: str
    metrics: tuple[Metric, ...]

    @property
    def url(self) -> str:
        return f"{BASE_URL}/{self.name}.csv"


# Only the listed columns are offered on the map; the CSVs hold more
DATASETS = (
    HdxDatasetSpec(
        name="MWI_ADM2_flood_exposure",
        title="Flood exposure (1-in-100-year)",
        description=(
            "Flood exposure per ADM2 at return periods 10/50/100/500 years (30cm depth): "
            "exposed population groups, educational institutions, hospitals, and primary healthcare "
            "facilities (counts and percentages)."
        ),
        metrics=(
            Metric("RP100_pop_u15_30cm", "Under-15 population exposed", COUNT),
            Metric("RP100_female_pop_30cm", "Female population exposed", COUNT),
            Metric("RP100_elderly_30cm", "Elderly population exposed", COUNT),
            Metric("RP100_hospitals_30cm_pct", "Hospitals at risk (%)", PERCENT),
            Metric("RP100_education_30cm_pct", "Education facilities at risk (%)", PERCENT),
        ),
    ),
    HdxDatasetSpec(
        name="MWI_ADM2_vulnerability",
        title="Vulnerability",
        description=(
            "Vulnerable population counts per ADM2: female, children under 5, elderly (65+), "
            "population under 15, and rural sub-breakdowns with rural population percentage."
        ),
        metrics=(
            Metric("pop_u15", "Under-15 population", COUNT),
            Metric("female_pop", "Female population", COUNT),
            Metric("elderly", "Elderly population", COUNT),
            Metric("rural_pop_perc", "Rural population (%)", PERCENT),
        ),
    ),
    HdxDatasetSpec(
        name="MWI_ADM2_facilities",
        title="Facilities",
        description="Number of hospitals per ADM2 district.",
        metrics=(Metric("hospitals_count", "Hospitals", COUNT),),
    ),
    HdxDatasetSpec(
        name="MWI_ADM2_access",
        title="Access",
        description=(
            "Population accessibility indicators per ADM2: population within 5/10/20km of "
            "educational facilities and within 30min/1hr/2hr of hospitals and primary healthcare."
        ),
        metrics=(
            Metric("access_pop_hospitals_30min", "Population within 30 min of a hospital", COUNT),
            Metric("access_pop_primary_healthcare_30min", "Population within 30 min of primary care", COUNT),
            Metric("access_pop_education_5km", "Population within 5 km of education", COUNT),
        ),
    ),
    HdxDatasetSpec(
        name="MWI_ADM2_demographics",
        title="Demographics",
        description=(
            "Total population demographics per ADM2: female population, children under 5, "
            "female under 5, elderly (65+), population under 15, and female under 15."
        ),
        metrics=(
            Metric("pop_u15", "Under-15 population", COUNT),
            Metric("elderly", "Elderly population", COUNT),
            Metric("female_pop", "Female population", COUNT),
        ),
    ),
    HdxDatasetSpec(
        name="MWI_ADM2_rural_population",
        title="Rural population",
        description=(
            "Rural population breakdown per ADM2 district: female population, children under 5, "
            "elderly, population under 15, and rural population percentage."
        ),
        metrics=(
            Metric("rural_pop_perc", "Rural (%)", PERCENT),
            Metric("pop_u15_rural", "Rural under-15 population", COUNT),
        ),
    ),
)


class Command(BaseCommand):
    help = "Load HDX risk assessment CSVs into file storage and record them as district-table map datasets."

    @typing.override
    def handle(self, *args: Any, **options: Any) -> None:
        for spec in DATASETS:
            self.stdout.write(f"  Fetching {spec.name} …")
            try:
                raw = self._fetch(spec.url)
            except Exception as exc:
                self.stdout.write(self.style.ERROR(f"    Failed to fetch: {exc}"))
                continue

            missing = self._missing_columns(raw, spec)
            if missing:
                self.stdout.write(self.style.ERROR(f"    CSV is missing column(s): {', '.join(missing)}"))
                continue

            try:
                with transaction.atomic():
                    dataset = self._store(spec, raw)
            except Exception as exc:
                self.stdout.write(self.style.ERROR(f"    Failed to store: {exc}"))
                continue
            self.stdout.write(self.style.SUCCESS(f"    {dataset.key}: {len(spec.metrics)} metric(s) → {dataset.file.name}"))

    def _store(self, spec: HdxDatasetSpec, raw: bytes) -> Dataset:
        existing = Dataset.objects.filter(key=spec.name).exclude(kind=DatasetKind.DISTRICT_TABLE).first()
        if existing is not None:
            raise ValueError(f"key '{spec.name}' is already used by the {existing.kind} '{existing}'")

        dataset, _ = Dataset.objects.update_or_create(
            key=spec.name,
            defaults={
                "title": spec.title,
                "description": spec.description,
                "source_url": SOURCE_URL,
                "kind": DatasetKind.DISTRICT_TABLE,
                "file": save_dataset_file(f"{spec.name}.csv", raw),
                "join_column": JOIN_COLUMN,
                "count_label": "",
                "admin_area": None,
                "data_updated_at": timezone.now(),
            },
        )
        dataset.metrics.all().delete()
        DatasetMetric.objects.bulk_create(
            DatasetMetric(
                dataset=dataset,
                column=metric.column,
                label=metric.label,
                value_type=metric.value_type,
                position=position,
            )
            for position, metric in enumerate(spec.metrics)
        )
        return dataset

    def _missing_columns(self, raw: bytes, spec: HdxDatasetSpec) -> list[str]:
        header = next(csv.reader(io.StringIO(raw.decode("utf-8-sig"))), [])
        return [column for column in (JOIN_COLUMN, *(metric.column for metric in spec.metrics)) if column not in header]

    def _fetch(self, url: str) -> bytes:
        with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310
            return response.read()
