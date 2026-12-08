"""Tests for the map dataset loaders (gridded layers and HDX) and the datasets query."""

import csv
import gzip
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
from django.contrib.gis.geos import MultiPolygon, Point, Polygon
from django.core.management import call_command
from django.core.management.base import CommandError
from django.http import HttpResponse
from django.test import RequestFactory

from apps.admin_areas.models import AdminArea
from apps.pipeline.management.commands.load_hdx_data import DATASETS, JOIN_COLUMN
from apps.pipeline.management.commands.load_hdx_data import Command as LoadHdxCommand
from apps.pipeline.models import Dataset, DatasetGrid, DatasetKind
from main.graphql.context import GraphQLContext
from main.graphql.schema import schema

DENSE_POINT = (-15.7, 35.6)  # (lat, lon) inside the district
SPARSE_POINT = (-15.6, 35.8)  # inside the district, too few points to keep
OUTSIDE_POINT = (-14.0, 34.0)

COLUMNS = ["form_number", "gps_latitude", "gps_longitude", "HFSVI"]


@pytest.fixture(autouse=True)
def media_root(settings: Any, tmp_path: Path) -> Path:
    settings.MEDIA_ROOT = tmp_path / "media"
    settings.STORAGES = {
        **settings.STORAGES,
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    }
    return settings.MEDIA_ROOT


@pytest.fixture
def district() -> AdminArea:
    box = Polygon(((35.5, -15.9), (35.9, -15.9), (35.9, -15.5), (35.5, -15.5), (35.5, -15.9)))
    return AdminArea.objects.create(pcode="MW309", name="Phalombe", level=2, geometry=MultiPolygon(box, srid=4326))


def _write_csv(path: Path, rows: Sequence[Sequence[float | str]]) -> Path:
    with path.open("w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(COLUMNS)
        for index, (lat, lon, value) in enumerate(rows):
            writer.writerow([f"FORM-{index}", lat, lon, value])
    return path


def _write_spec(directory: Path, **overrides: Any) -> Path:
    spec = {
        "key": "phalombe-hfsvi",
        "title": "HFSVI",
        "admin_area": "MW309",
        "columns": {"latitude": "gps_latitude", "longitude": "gps_longitude", "value": "HFSVI"},
        "value_label": "Average HFSVI",
        "value_type": "index",
        "count_label": "Households",
        "min_count": 10,
        "grids": [{"shape": "hexagon", "size_km": 2}, {"shape": "square", "size_km": 2}],
        **overrides,
    }
    path = directory / "phalombe_hfsvi.json"
    path.write_text(json.dumps(spec))
    return path


def _read_bundle(path: Path) -> dict[str, Any]:
    with gzip.open(path, "rt") as f:
        return json.load(f)


@pytest.fixture
def points_csv(tmp_path: Path) -> Path:
    dense = [(*DENSE_POINT, 0.1 * (i % 2)) for i in range(12)]  # mean 0.05
    sparse = [(*SPARSE_POINT, 0.3) for _ in range(3)]
    outside = [(*OUTSIDE_POINT, 0.9) for _ in range(5)]
    invalid = [(DENSE_POINT[0], DENSE_POINT[1], ""), ("", "", 0.2)]
    return _write_csv(tmp_path / "UBR_Phalombe_HFSVI_output.csv", dense + sparse + outside + invalid)


@pytest.fixture
def layers_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "gridded_layers"
    directory.mkdir()
    return directory


# ---------------------------------------------------------------------------
# build_gridded_layer
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_build_writes_only_aggregated_cells_beside_the_spec(district: AdminArea, points_csv: Path, layers_dir: Path):
    call_command("build_gridded_layer", _write_spec(layers_dir), points_csv)

    bundle_path = layers_dir / "phalombe_hfsvi.geojson.gz"
    bundle = _read_bundle(bundle_path)
    layer = bundle["layer"]
    assert layer["admin_area"] == "MW309"
    assert layer["source_file_name"] == "UBR_Phalombe_HFSVI_output.csv"
    assert [(grid["shape"], grid["count"], grid["suppressed_count"]) for grid in layer["grids"]] == [
        ("hexagon", 12, 3),
        ("square", 12, 3),
    ]

    assert len(bundle["features"]) == 2  # one kept cell per grid; the sparse cell is dropped
    for feature in bundle["features"]:
        assert set(feature["properties"]) == {"shape", "size_km", "value", "count"}
        assert feature["properties"]["count"] == 12
        assert feature["properties"]["value"] == pytest.approx(0.05)
        assert Polygon(feature["geometry"]["coordinates"][0], srid=4326).covers(
            Point(DENSE_POINT[1], DENSE_POINT[0], srid=4326),
        )

    raw = gzip.decompress(bundle_path.read_bytes()).decode()
    assert "FORM-" not in raw
    assert "35.6," not in raw  # no source coordinate survives


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"admin_area": "MW999"}, "admin_area"),
        ({"grids": []}, "grids"),
        ({"grids": [{"shape": "triangle", "size_km": 2}]}, "shape"),
        ({"grids": [{"shape": "square", "size_km": 2}, {"shape": "square", "size_km": 2}]}, "only once"),
        ({"value_type": "currency"}, "value_type"),
    ],
)
def test_build_rejects_invalid_spec(
    district: AdminArea,
    points_csv: Path,
    layers_dir: Path,
    overrides: dict[str, Any],
    message: str,
):
    with pytest.raises(CommandError, match=message):
        call_command("build_gridded_layer", _write_spec(layers_dir, **overrides), points_csv)


@pytest.mark.django_db
def test_build_rejects_csv_missing_a_spec_column(district: AdminArea, layers_dir: Path, tmp_path: Path):
    path = tmp_path / "points.csv"
    path.write_text("gps_latitude,gps_longitude\n-15.7,35.6\n")

    with pytest.raises(CommandError, match="HFSVI"):
        call_command("build_gridded_layer", _write_spec(layers_dir), path)


# ---------------------------------------------------------------------------
# load_gridded_layers
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_load_creates_a_grid_cells_dataset_with_a_file_per_grid(
    district: AdminArea,
    points_csv: Path,
    layers_dir: Path,
    media_root: Path,
):
    call_command("build_gridded_layer", _write_spec(layers_dir), points_csv)
    call_command("load_gridded_layers", data_dir=layers_dir)

    dataset = Dataset.objects.get(key="phalombe-hfsvi")
    assert (dataset.kind, dataset.count_label, dataset.admin_area) == (DatasetKind.GRID_CELLS, "Households", district)
    (metric,) = dataset.metrics.all()
    assert (metric.column, metric.label, metric.value_type) == ("value", "Average HFSVI", "index")

    grids = list(dataset.grids.all())
    assert [(grid.shape, grid.size_km, grid.count) for grid in grids] == [("hexagon", 2, 12), ("square", 2, 12)]
    content = json.loads(Path(grids[0].file.path).read_text())
    (feature,) = content["features"]
    assert feature["properties"] == {"value": pytest.approx(0.05), "count": 12}
    assert feature["geometry"]["type"] == "Polygon"


@pytest.mark.django_db
def test_reload_replaces_grids_and_their_files(
    district: AdminArea,
    points_csv: Path,
    layers_dir: Path,
    media_root: Path,
):
    call_command("build_gridded_layer", _write_spec(layers_dir), points_csv)
    call_command("load_gridded_layers", data_dir=layers_dir)
    old_files = [Path(grid.file.path) for grid in DatasetGrid.objects.all()]

    spec = _write_spec(layers_dir, min_count=1, grids=[{"shape": "square", "size_km": 3}])
    call_command("build_gridded_layer", spec, points_csv)
    call_command("load_gridded_layers", data_dir=layers_dir)

    (grid,) = DatasetGrid.objects.all()
    assert (grid.shape, grid.size_km, grid.suppressed_count) == ("square", 3, 0)
    assert not any(path.exists() for path in old_files)
    assert Dataset.objects.count() == 1


@pytest.mark.django_db
def test_load_rejects_cells_of_an_undeclared_grid(district: AdminArea, points_csv: Path, layers_dir: Path):
    call_command("build_gridded_layer", _write_spec(layers_dir), points_csv)
    bundle_path = layers_dir / "phalombe_hfsvi.geojson.gz"
    bundle = _read_bundle(bundle_path)
    bundle["layer"]["grids"] = bundle["layer"]["grids"][:1]
    bundle_path.write_bytes(gzip.compress(json.dumps(bundle).encode()))

    with pytest.raises(CommandError, match="does not list"):
        call_command("load_gridded_layers", data_dir=layers_dir)
    assert not Dataset.objects.exists()


# ---------------------------------------------------------------------------
# load_hdx_data
# ---------------------------------------------------------------------------


def _hdx_csv(columns: Sequence[str]) -> bytes:
    header = [JOIN_COLUMN, *columns]
    return (",".join(header) + "\n" + ",".join(["MW309", *("1" for _ in columns)]) + "\n").encode()


@pytest.mark.django_db
def test_load_hdx_records_district_tables_with_their_offered_columns(media_root: Path):
    def fetch(_self: LoadHdxCommand, url: str) -> bytes:
        spec = next(spec for spec in DATASETS if url.endswith(f"/{spec.name}.csv"))
        return _hdx_csv([metric.column for metric in spec.metrics] + ["unused_column"])

    with mock.patch.object(LoadHdxCommand, "_fetch", fetch):
        call_command("load_hdx_data")

    assert Dataset.objects.filter(kind=DatasetKind.DISTRICT_TABLE).count() == len(DATASETS)
    flood = Dataset.objects.get(key="MWI_ADM2_flood_exposure")
    assert flood.join_column == JOIN_COLUMN
    assert Path(flood.file.path).read_bytes().startswith(JOIN_COLUMN.encode())
    assert [(metric.column, metric.value_type) for metric in flood.metrics.all()][-1] == (
        "RP100_education_30cm_pct",
        "percent",
    )
    assert not flood.metrics.filter(column="unused_column").exists()


@pytest.mark.django_db
def test_load_hdx_skips_a_csv_missing_an_offered_column():
    with mock.patch.object(LoadHdxCommand, "_fetch", return_value=_hdx_csv(["something_else"])):
        call_command("load_hdx_data")

    assert not Dataset.objects.exists()


# ---------------------------------------------------------------------------
# datasets query
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_datasets_query_describes_every_dataset_without_its_data(
    district: AdminArea,
    points_csv: Path,
    layers_dir: Path,
):
    call_command("build_gridded_layer", _write_spec(layers_dir), points_csv)
    call_command("load_gridded_layers", data_dir=layers_dir)

    result = schema.execute_sync(
        """
        query {
            datasets {
                results {
                    key title kind countLabel joinColumn dataUpdatedAt
                    adminArea { pcode }
                    metrics { column label valueType }
                    grids { shape sizeKm cellAreaKm2 minCount count file { name url } }
                }
            }
        }
        """,
        context_value=GraphQLContext(request=RequestFactory().post("/graphql/"), response=HttpResponse()),
    )

    assert result.errors is None
    assert result.data is not None
    (dataset,) = result.data["datasets"]["results"]
    assert (dataset["kind"], dataset["countLabel"], dataset["adminArea"]) == (
        "GRID_CELLS",
        "Households",
        {"pcode": "MW309"},
    )
    assert dataset["metrics"] == [{"column": "value", "label": "Average HFSVI", "valueType": "INDEX"}]
    hexagon, square = dataset["grids"]
    assert (hexagon["shape"], hexagon["sizeKm"], hexagon["cellAreaKm2"], hexagon["minCount"]) == ("HEXAGON", 2, 4, 10)
    assert square["file"]["name"].endswith("phalombe-hfsvi/square-2km.geojson")
    # Local storage gives a path, which clients on another origin could not resolve
    assert square["file"]["url"] == f"http://testserver/media/{square['file']['name']}"
