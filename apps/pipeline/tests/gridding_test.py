"""Tests for the equal-area square and hexagon grids."""

import pytest
from django.contrib.gis.geos import Point, Polygon

from apps.pipeline.gridding import GRID_CRS, Grid, bin_points

PHALOMBE = (35.65, -15.7)  # (lon, lat)


def _area_km2(ring: list[tuple[float, float]]) -> float:
    polygon = Polygon(ring, srid=4326)
    polygon.transform(GRID_CRS)
    return polygon.area / 1e6


@pytest.mark.parametrize("shape", ["square", "hexagon"])
@pytest.mark.parametrize("size_km", [0.5, 2, 3])
def test_cell_area_is_size_squared_for_both_shapes(shape: str, size_km: float):
    grid = Grid(shape, size_km)
    (key,) = bin_points([(*PHALOMBE, 1.0)], grid)

    assert _area_km2(grid.cell_ring(key)) == pytest.approx(size_km**2, rel=1e-6)
    assert grid.cell_area_km2 == size_km**2


@pytest.mark.parametrize("shape", ["square", "hexagon"])
def test_points_fall_inside_their_cell(shape: str):
    grid = Grid(shape, 2)
    points = [(35.5 + i * 0.013, -15.9 + i * 0.011, 0.0) for i in range(40)]

    for lon, lat, value in points:
        ((key, _),) = bin_points([(lon, lat, value)], grid).items()
        assert Polygon(grid.cell_ring(key), srid=4326).covers(Point(lon, lat, srid=4326))


@pytest.mark.parametrize("shape", ["square", "hexagon"])
def test_cell_ring_is_closed(shape: str):
    grid = Grid(shape, 2)
    ring = grid.cell_ring((3, -7))

    assert ring[0] == ring[-1]
    assert len(ring) == (5 if shape == "square" else 7)


def test_bin_points_counts_and_averages_per_cell():
    grid = Grid("hexagon", 2)
    totals = bin_points([(*PHALOMBE, 0.1), (*PHALOMBE, 0.3), (35.9, -15.5, 1.0)], grid)

    assert sorted((total.count, round(total.mean, 6)) for total in totals.values()) == [(1, 1.0), (2, 0.2)]


def test_rejects_unknown_shape_and_bad_size():
    with pytest.raises(ValueError, match="shape"):
        Grid("triangle", 2)
    with pytest.raises(ValueError, match="positive"):
        Grid("square", 0)
