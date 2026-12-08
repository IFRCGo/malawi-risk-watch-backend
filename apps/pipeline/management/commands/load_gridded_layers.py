"""Load the committed gridded layers into map datasets.

Usage:
    ./manage.py load_gridded_layers              # bundled files
    ./manage.py load_gridded_layers --data-dir path/to/dir

Every ``<name>.geojson.gz`` in the directory (written by ``build_gridded_layer``)
becomes a grid-cells ``Dataset``: its description and metric from the file's
``layer`` member, and one GeoJSON file per grid uploaded to storage for clients
to fetch when the grid is shown. No source CSV is needed. Re-running is safe:
each dataset's metric, grids and grid files are replaced.
"""

import gzip
import json
import typing
from collections import defaultdict
from pathlib import Path
from typing import Any

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.pipeline.datasets import BUNDLE_SUFFIX, GRIDDED_LAYERS_DIR, grid_file_name, save_dataset_file
from apps.pipeline.models import Dataset, DatasetGrid, DatasetKind, DatasetMetric
from apps.pipeline.serializers import GriddedLayerBundleSerializer

# Grid cells carry their value under this property, which is the metric's column
VALUE_PROPERTY = "value"

type GridKey = tuple[str, float]


class Command(BaseCommand):
    help = "Load the committed gridded layers (cells per grid) into map datasets."

    @typing.override
    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--data-dir",
            type=Path,
            default=GRIDDED_LAYERS_DIR,
            help=f"Directory with <name>{BUNDLE_SUFFIX} files from build_gridded_layer.",
        )

    @typing.override
    def handle(self, *args: Any, **options: Any) -> None:
        paths = sorted(options["data_dir"].glob(f"*{BUNDLE_SUFFIX}"))
        if not paths:
            self.stdout.write(self.style.WARNING(f"  No {BUNDLE_SUFFIX} files in {options['data_dir']}"))
            return
        for path in paths:
            with transaction.atomic():
                self._load(path)

    def _load(self, path: Path) -> None:
        try:
            with gzip.open(path, "rt", encoding="utf-8") as file:
                bundle = json.load(file)
        except (OSError, json.JSONDecodeError) as exc:
            raise CommandError(f"Could not read {path}: {exc}") from exc

        serializer = GriddedLayerBundleSerializer(data=bundle.get("layer"))
        if not serializer.is_valid():
            raise CommandError(f"Invalid layer in {path}: {json.dumps(serializer.errors)}")
        layer = typing.cast("dict[str, Any]", serializer.validated_data)
        features_by_grid = self._features_by_grid(path, bundle.get("features", []), layer["grids"])

        existing = Dataset.objects.filter(key=layer["key"]).exclude(kind=DatasetKind.GRID_CELLS).first()
        if existing is not None:
            raise CommandError(f"{path}: key '{layer['key']}' is already used by the {existing.kind} '{existing}'.")

        dataset, _ = Dataset.objects.update_or_create(
            key=layer["key"],
            defaults={
                "title": layer["title"],
                "description": layer["description"],
                "source_url": layer["source_url"],
                "kind": DatasetKind.GRID_CELLS,
                "file": None,
                "join_column": "",
                "count_label": layer["count_label"],
                "admin_area": layer["admin_area"],
                "data_updated_at": layer["generated_at"],
            },
        )
        dataset.metrics.all().delete()
        DatasetMetric.objects.create(
            dataset=dataset,
            column=VALUE_PROPERTY,
            label=layer["value_label"],
            value_type=layer["value_type"],
        )

        for old_grid in dataset.grids.all():
            old_grid.file.delete(save=False)
        dataset.grids.all().delete()
        for grid in layer["grids"]:
            features = features_by_grid[(grid["shape"], grid["size_km"])]
            content = json.dumps({"type": "FeatureCollection", "features": features}, separators=(",", ":"))
            DatasetGrid.objects.create(
                dataset=dataset,
                shape=grid["shape"],
                size_km=grid["size_km"],
                min_count=grid["min_count"],
                count=grid["count"],
                suppressed_count=grid["suppressed_count"],
                file=save_dataset_file(grid_file_name(dataset.key, grid["shape"], grid["size_km"]), content.encode()),
            )
            self.stdout.write(
                self.style.SUCCESS(f"  {dataset.key} {grid['size_km']:g} km {grid['shape']}: {len(features)} cells"),
            )

    def _features_by_grid(
        self,
        path: Path,
        features: list[dict[str, Any]],
        grids: list[dict[str, Any]],
    ) -> dict[GridKey, list[dict[str, Any]]]:
        """Each grid's cells, reduced to what clients need: the polygon, value and count."""
        declared = {(grid["shape"], grid["size_km"]) for grid in grids}
        by_grid: dict[GridKey, list[dict[str, Any]]] = defaultdict(list)
        for feature in features:
            properties = feature.get("properties") or {}
            geometry = feature.get("geometry") or {}
            key = (str(properties.get("shape")), float(properties.get("size_km", 0)))
            if key not in declared:
                raise CommandError(f"{path}: a cell belongs to a grid the layer does not list: {key}")
            if geometry.get("type") != "Polygon":
                raise CommandError(f"{path}: cells must be Polygons, got {geometry.get('type')}")
            by_grid[key].append(
                {
                    "type": "Feature",
                    "properties": {VALUE_PROPERTY: properties["value"], "count": properties["count"]},
                    "geometry": geometry,
                },
            )
        missing = declared - by_grid.keys()
        if missing:
            raise CommandError(f"{path}: no cells for grid(s) {sorted(missing)}")
        return by_grid
