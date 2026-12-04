"""Tests for the load_admin_boundaries command."""

import gzip
import json
from pathlib import Path

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from apps.admin_areas.management.commands.load_admin_boundaries import BUNDLED_DIR
from apps.admin_areas.models import AdminArea

_RING = [[33.0, -14.0], [34.0, -14.0], [34.0, -13.0], [33.0, -13.0], [33.0, -14.0]]


def _feature(level: int, pcode: str, geometry_type: str = "Polygon") -> dict[str, object]:
    coords = [_RING] if geometry_type == "Polygon" else [[_RING]]
    return {
        "type": "Feature",
        "properties": {f"adm{level}_pcode": pcode},
        "geometry": {"type": geometry_type, "coordinates": coords},
    }


def _write(directory: Path, level: int, *features: dict[str, object]) -> None:
    with gzip.open(directory / f"mwi_admin{level}.geojson.gz", "wt", encoding="utf-8") as f:
        json.dump({"type": "FeatureCollection", "features": list(features)}, f)


@pytest.fixture
def country() -> AdminArea:
    return AdminArea.objects.create(pcode="MW", name="Malawi", level=0)


@pytest.mark.django_db
def test_loads_country_and_district_polygons_by_pcode(tmp_path: Path, country: AdminArea):
    district = AdminArea.objects.create(pcode="MW206", name="Lilongwe", level=2, parent=country)
    _write(tmp_path, 0, _feature(0, "MW", "MultiPolygon"))
    _write(tmp_path, 2, _feature(2, "MW206"), _feature(2, "MW999"))  # MW999 has no row: skipped

    call_command("load_admin_boundaries", data_dir=tmp_path)

    country.refresh_from_db()
    district.refresh_from_db()
    assert country.geometry is not None
    assert district.geometry is not None
    assert district.geometry.geom_type == "MultiPolygon"


@pytest.mark.django_db
def test_fails_and_rolls_back_when_a_district_has_no_polygon(tmp_path: Path, country: AdminArea):
    AdminArea.objects.create(pcode="MW206", name="Lilongwe", level=2, parent=country)
    AdminArea.objects.create(pcode="MW210", name="Lilongwe City", level=2, parent=country)
    _write(tmp_path, 0, _feature(0, "MW"))
    _write(tmp_path, 2, _feature(2, "MW206"))

    with pytest.raises(CommandError, match="MW210"):
        call_command("load_admin_boundaries", data_dir=tmp_path)

    assert not AdminArea.objects.filter(geometry__isnull=False).exists()


@pytest.mark.django_db
def test_dry_run_writes_nothing(tmp_path: Path, country: AdminArea):
    AdminArea.objects.create(pcode="MW206", name="Lilongwe", level=2, parent=country)
    _write(tmp_path, 0, _feature(0, "MW"))
    _write(tmp_path, 2, _feature(2, "MW206"))

    call_command("load_admin_boundaries", data_dir=tmp_path, dry_run=True)

    assert not AdminArea.objects.filter(geometry__isnull=False).exists()


def test_bundled_files_cover_the_country_and_all_32_districts():
    def pcodes(level: int) -> set[str]:
        with gzip.open(BUNDLED_DIR / f"mwi_admin{level}.geojson.gz", "rt", encoding="utf-8") as f:
            return {feat["properties"][f"adm{level}_pcode"] for feat in json.load(f)["features"]}

    assert pcodes(0) == {"MW"}
    districts = pcodes(2)
    assert len(districts) == 32
    assert {"MW206", "MW210", "MW107"} <= districts  # Lilongwe, Lilongwe City, Mzuzu City
