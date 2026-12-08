"""Bin a CSV of points into the grids a layer spec lists and write the cells to a bundled file.

Run locally by whoever has the source CSV; commit the output, never the CSV.
``load_gridded_layers`` then loads the committed file on any server.

Reads a layer spec (``apps/pipeline/data/gridded_layers/<name>.json``) and a CSV
with one row per point. Keeps the points inside the spec's admin area, bins them
into every grid the spec lists (shape and size) and writes, next to the spec,
``<name>.geojson.gz``: a polygon per cell with the mean value and point count,
plus the layer's description. Cells with fewer than ``min_count`` points are
dropped, so no point or small group of points can be recovered from the file.

Usage:
    docker compose exec web python manage.py build_gridded_layer <spec.json> <points.csv>
"""

import csv
import gzip
import json
import math
import typing
from argparse import ArgumentParser
from pathlib import Path
from typing import Any

from django.contrib.gis.geos import Point
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.admin_areas.models import AdminArea
from apps.pipeline.datasets import bundle_path_for
from apps.pipeline.gridding import Grid, bin_points
from apps.pipeline.serializers import GriddedLayerSpecSerializer

# ~0.1 m; keeps the bundle small without moving cell corners visibly
COORDINATE_DECIMALS = 6
VALUE_DECIMALS = 6


def _parse_float(value: str | None) -> float | None:
    try:
        number = float(value or "")
    except ValueError:
        return None
    return number if math.isfinite(number) else None


class Command(BaseCommand):
    help = "Bin a CSV of points into a layer spec's grids and write the cells next to the spec."

    @typing.override
    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument("spec_path", type=Path, help="Layer spec (JSON).")
        parser.add_argument("csv_path", type=Path, help="CSV with one row per point. Not stored anywhere.")
        parser.add_argument("--output", type=Path, default=None, help="Defaults to <spec>.geojson.gz beside the spec.")

    @typing.override
    def handle(self, *args: Any, **options: Any) -> None:
        spec_path: Path = options["spec_path"]
        csv_path: Path = options["csv_path"]
        output: Path = options["output"] or bundle_path_for(spec_path)
        spec = self._read_spec(spec_path)
        if not csv_path.is_file():
            raise CommandError(f"File not found: {csv_path}")

        admin_area: AdminArea = spec["admin_area"]
        points = self._read_points(csv_path, spec["columns"], admin_area)
        min_count: int = spec["min_count"]

        features: list[dict[str, Any]] = []
        grids: list[dict[str, Any]] = []
        for grid_spec in spec["grids"]:
            grid = Grid(grid_spec["shape"], grid_spec["size_km"])
            grid_features = self._grid_features(grid, points, min_count)
            count = sum(feature["properties"]["count"] for feature in grid_features)
            features.extend(grid_features)
            grids.append(
                {
                    "shape": grid.shape,
                    "size_km": grid.size_km,
                    "min_count": min_count,
                    "count": count,
                    "suppressed_count": len(points) - count,
                },
            )
            self.stdout.write(
                f"  {grid.size_km:g} km {grid.shape}: {len(grid_features)} cells, "
                f"{count} points ({len(points) - count} in cells below {min_count} dropped)",
            )

        bundle = {
            "type": "FeatureCollection",
            "layer": {
                "key": spec["key"],
                "title": spec["title"],
                "description": spec["description"],
                "source_url": spec["source_url"],
                "admin_area": admin_area.pcode,
                "value_label": spec["value_label"],
                "value_type": spec["value_type"],
                "count_label": spec["count_label"],
                "source_file_name": csv_path.name,
                "generated_at": timezone.now().isoformat(),
                "grids": grids,
            },
            "features": features,
        }
        # mtime=0 so rebuilding unchanged data gives byte-identical output apart from generated_at
        with output.open("wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as file:
            file.write(json.dumps(bundle, separators=(",", ":")).encode())
        self.stdout.write(self.style.SUCCESS(f"  Wrote {output} ({output.stat().st_size} bytes)"))

    def _grid_features(
        self,
        grid: Grid,
        points: list[tuple[float, float, float]],
        min_count: int,
    ) -> list[dict[str, Any]]:
        totals = bin_points(points, grid)
        return [
            {
                "type": "Feature",
                "properties": {
                    "shape": grid.shape,
                    "size_km": grid.size_km,
                    "value": round(total.mean, VALUE_DECIMALS),
                    "count": total.count,
                },
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [round(lon, COORDINATE_DECIMALS), round(lat, COORDINATE_DECIMALS)]
                            for lon, lat in grid.cell_ring(key)
                        ],
                    ],
                },
            }
            for key, total in sorted(totals.items())
            if total.count >= min_count
        ]

    def _read_points(
        self,
        csv_path: Path,
        columns: dict[str, str],
        admin_area: AdminArea,
    ) -> list[tuple[float, float, float]]:
        """(longitude, latitude, value) of every usable row inside the admin area."""
        if admin_area.geometry is None:
            raise CommandError(f"'{admin_area.pcode}' has no boundary. Run load_admin_boundaries first.")
        boundary = admin_area.geometry.prepared
        points: list[tuple[float, float, float]] = []
        invalid_count = 0
        outside_count = 0

        with csv_path.open(newline="", encoding="utf-8-sig") as file:
            reader = csv.DictReader(file)
            missing = [column for column in columns.values() if column not in (reader.fieldnames or [])]
            if missing:
                raise CommandError(f"CSV is missing column(s): {', '.join(missing)}")

            for row in reader:
                lat = _parse_float(row[columns["latitude"]])
                lon = _parse_float(row[columns["longitude"]])
                value = _parse_float(row[columns["value"]])
                if lat is None or lon is None or value is None or abs(lat) > 90 or abs(lon) > 180:  # noqa: PLR2004
                    invalid_count += 1
                    continue
                if not boundary.covers(Point(lon, lat, srid=4326)):
                    outside_count += 1
                    continue
                points.append((lon, lat, value))

        if invalid_count:
            self.stdout.write(self.style.WARNING(f"  Skipped {invalid_count} row(s) without a usable point or value"))
        if outside_count:
            self.stdout.write(self.style.WARNING(f"  Skipped {outside_count} point(s) outside {admin_area.name}"))
        if not points:
            raise CommandError(f"No points inside {admin_area.name}; nothing written.")
        return points

    def _read_spec(self, spec_path: Path) -> dict[str, Any]:
        try:
            data = json.loads(spec_path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise CommandError(f"Could not read spec {spec_path}: {exc}") from exc
        serializer = GriddedLayerSpecSerializer(data=data)
        if not serializer.is_valid():
            raise CommandError(f"Invalid spec {spec_path}: {json.dumps(serializer.errors)}")
        return typing.cast("dict[str, Any]", serializer.validated_data)
