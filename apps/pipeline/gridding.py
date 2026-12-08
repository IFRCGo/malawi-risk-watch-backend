"""Equal-area square and hexagon grids for binning points.

Cells are laid out in metres in UTM zone 36S (EPSG:32736), which covers all of
Malawi, from a fixed origin, so a point always lands in the same cell across
reloads. ``size_km`` means the same for both shapes: the side of a square with
the cell's area. A 2 km hexagon and a 2 km square both cover 4 km², so switching
shape on the map compares like with like.
"""

import functools
import math
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass

from pyproj import Transformer

GRID_CRS = "EPSG:32736"
GEOGRAPHIC_CRS = "EPSG:4326"

SQRT_3 = math.sqrt(3)

type CellKey = tuple[int, int]


@functools.cache
def _to_grid() -> Transformer:
    return Transformer.from_crs(GEOGRAPHIC_CRS, GRID_CRS, always_xy=True)


@functools.cache
def _to_geographic() -> Transformer:
    return Transformer.from_crs(GRID_CRS, GEOGRAPHIC_CRS, always_xy=True)


@dataclass
class CellTotal:
    count: int = 0
    value_sum: float = 0.0

    @property
    def mean(self) -> float:
        return self.value_sum / self.count


class Grid:
    """A square or pointy-top hexagon grid with cells of ``size_km`` squared area."""

    def __init__(self, shape: str, size_km: float) -> None:
        if size_km <= 0:
            raise ValueError("size_km must be positive")
        if shape not in ("square", "hexagon"):
            raise ValueError(f"Unknown grid shape: {shape}")
        self.shape = shape
        self.size_km = size_km
        area_m2 = (size_km * 1000) ** 2
        self._side = size_km * 1000
        # Centre-to-corner radius of a regular hexagon with that area (area = 3√3/2 · r²)
        self._radius = math.sqrt(2 * area_m2 / (3 * SQRT_3))

    @property
    def cell_area_km2(self) -> float:
        return self.size_km**2

    def cell_at(self, x: float, y: float) -> CellKey:
        """Cell containing a point given in grid metres."""
        if self.shape == "square":
            return math.floor(x / self._side), math.floor(y / self._side)
        return self._hexagon_at(x, y)

    def cell_ring(self, key: CellKey) -> list[tuple[float, float]]:
        """Closed outer ring of a cell as (longitude, latitude) pairs."""
        corners = self._square_corners(key) if self.shape == "square" else self._hexagon_corners(key)
        lons, lats = _to_geographic().transform([x for x, _ in corners], [y for _, y in corners])
        ring = list(zip(lons, lats, strict=True))
        return [*ring, ring[0]]

    def _square_corners(self, key: CellKey) -> list[tuple[float, float]]:
        column, row = key
        x0, y0 = column * self._side, row * self._side
        x1, y1 = x0 + self._side, y0 + self._side
        return [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]

    def _hexagon_at(self, x: float, y: float) -> CellKey:
        # Axial coordinates (q, r) of a pointy-top layout, rounded through cube coordinates
        q = (SQRT_3 / 3 * x - y / 3) / self._radius
        r = (2 / 3 * y) / self._radius
        s = -q - r
        rq, rr, rs = round(q), round(r), round(s)
        dq, dr, ds = abs(rq - q), abs(rr - r), abs(rs - s)
        if dq > dr and dq > ds:
            rq = -rr - rs
        elif dr > ds:
            rr = -rq - rs
        return int(rq), int(rr)

    def _hexagon_corners(self, key: CellKey) -> list[tuple[float, float]]:
        q, r = key
        cx = self._radius * (SQRT_3 * q + SQRT_3 / 2 * r)
        cy = self._radius * 1.5 * r
        return [
            (
                cx + self._radius * math.cos(math.radians(30 + 60 * i)),
                cy + self._radius * math.sin(math.radians(30 + 60 * i)),
            )
            for i in range(6)
        ]


def bin_points(points: Iterable[tuple[float, float, float]], grid: Grid) -> dict[CellKey, CellTotal]:
    """Count points and sum their values per cell; points are (longitude, latitude, value)."""
    point_list = list(points)
    if not point_list:
        return {}
    xs, ys = _to_grid().transform([lon for lon, _, _ in point_list], [lat for _, lat, _ in point_list])
    totals: dict[CellKey, CellTotal] = defaultdict(CellTotal)
    for x, y, (_, _, value) in zip(xs, ys, point_list, strict=True):
        total = totals[grid.cell_at(x, y)]
        total.count += 1
        total.value_sum += value
    return dict(totals)
