"""Tests for coordinate → admin area resolution against real boundary polygons."""

import math

import pytest
from django.contrib.gis.geos import MultiPolygon, Polygon

from apps.admin_areas.models import AdminArea
from apps.pipeline.resolve_geo import resolve_admin_areas


def _poly(*ring: tuple[float, float]) -> MultiPolygon:
    """A MultiPolygon from one (lon, lat) ring; the ring is closed automatically."""
    return MultiPolygon(Polygon((*ring, ring[0])), srid=4326)


def _box(min_lon: float, min_lat: float, max_lon: float, max_lat: float) -> MultiPolygon:
    return _poly((min_lon, min_lat), (max_lon, min_lat), (max_lon, max_lat), (min_lon, max_lat))


def _area(pcode: str, level: int, geometry: MultiPolygon, parent: AdminArea | None = None) -> AdminArea:
    return AdminArea.objects.create(pcode=pcode, name=pcode, level=level, parent=parent, geometry=geometry)


@pytest.fixture
def country() -> AdminArea:
    return _area("MW", 0, _box(30, -20, 40, -5))


@pytest.mark.django_db
def test_resolves_to_deepest_level_only(country: AdminArea):
    region = _area("MW2", 1, _box(32, -15, 36, -11), country)
    district = _area("MW206", 2, _box(33.5, -14.5, 34.5, -13.5), region)

    assert resolve_admin_areas([(-14.0, 34.0)]) == {(-14.0, 34.0): [district.pk]}


@pytest.mark.django_db
def test_interlocking_districts_resolve_by_real_shape_not_bbox(country: AdminArea):
    """Two L-shaped districts whose bounding boxes overlap almost entirely.

    A is the bottom strip plus the left column; B is the rest. Both bboxes
    cover (0..2, 0..2), so a bbox test can't separate them; the polygons can.
    """
    a = _area("MW101", 2, _poly((0, 0), (2, 0), (2, 1), (1, 1), (1, 2), (0, 2)), country)
    b = _area("MW102", 2, _poly((1, 1), (2, 1), (2, 3), (0, 3), (0, 2), (1, 2)), country)
    assert a.pk < b.pk  # lowest-id tie-break would wrongly pick A for B's cells

    in_b = (1.5, 1.5)  # (lat, lon) inside B's notch, inside A's bbox
    in_a = (0.5, 1.5)
    assert resolve_admin_areas([in_b, in_a]) == {in_b: [b.pk], in_a: [a.pk]}


@pytest.mark.django_db
def test_point_on_shared_border_resolves_to_exactly_one(country: AdminArea):
    left = _area("MW201", 2, _box(33, -14, 34, -13), country)
    _area("MW202", 2, _box(34, -14, 35, -13), country)

    # ST_Covers counts the edge, so both match; the result is still one area.
    assert resolve_admin_areas([(-13.5, 34.0)]) == {(-13.5, 34.0): [left.pk]}


@pytest.mark.django_db
def test_gap_inside_country_goes_to_nearest_district(country: AdminArea):
    """A point inside Malawi that no district polygon covers (a COD-AB sliver) goes to the closest district."""
    near = _area("MW201", 2, _box(33, -14, 34, -12), country)
    _area("MW202", 2, _box(34.02, -14, 35, -12), country)

    gap_point = (-13.0, 34.005)  # ~0.5 km from MW201, ~1.6 km from MW202
    assert resolve_admin_areas([gap_point]) == {gap_point: [near.pk]}


@pytest.mark.django_db
def test_point_just_outside_country_is_dropped_even_next_to_a_district():
    """Lakeshore / cross-border cells: outside the country polygon means unresolved, however close."""
    country = _area("MW", 0, _box(33, -14, 34, -12))
    _area("MW201", 2, _box(33, -14, 34, -12), country)

    lake_point = (-13.0, 34.005)  # ~0.5 km east of the shore
    assert resolve_admin_areas([lake_point]) == {lake_point: []}


@pytest.mark.django_db
def test_parent_only_coverage_never_creates_a_parent_row(country: AdminArea):
    region = _area("MW2", 1, _box(33, -14, 36, -12), country)
    district = _area("MW201", 2, _box(33, -14, 34, -12), region)

    point = (-13.0, 35.5)  # inside region and country, ~165 km from the district
    assert resolve_admin_areas([point]) == {point: [district.pk]}


@pytest.mark.django_db
def test_point_outside_every_boundary_resolves_to_empty(country: AdminArea):
    assert resolve_admin_areas([(10.0, 10.0)]) == {(10.0, 10.0): []}


@pytest.mark.django_db
def test_areas_without_geometry_are_ignored():
    _area("MW", 0, _box(30, -20, 40, -5))
    AdminArea.objects.create(pcode="MW1", name="no polygon", level=1, geometry=None)

    result = resolve_admin_areas([(-13.0, 34.0)])
    assert result == {(-13.0, 34.0): [AdminArea.objects.get(pcode="MW").pk]}


@pytest.mark.django_db
def test_non_finite_coordinates_are_skipped_without_crashing(country: AdminArea):
    district = _area("MW206", 2, _box(33.5, -14.5, 34.5, -13.5), country)
    nan_coord = (math.nan, 34.0)

    result = resolve_admin_areas([nan_coord, (-14.0, 34.0)])

    assert result[(-14.0, 34.0)] == [district.pk]
    assert [v for k, v in result.items() if k != (-14.0, 34.0)] == [[]]
