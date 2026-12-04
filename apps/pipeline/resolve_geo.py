"""Resolve geographic points to admin areas.

Reverse-geocoding: given a list of (lat, lon) points, resolve each to the
AdminArea whose real boundary polygon (``AdminArea.geometry``, loaded from
OCHA COD-AB by ``load_admin_boundaries``) covers the point.

Strategy
--------
One query per pipeline run: the coordinates go in as two bound float arrays
and are unnested server-side. Points resolve only to the deepest admin level
``<= target_level`` that has polygons loaded (districts today), never to a
parent; parent figures should be rolled up from that level.

- Covered by a district → that district. Districts do not overlap; a point
  on a shared border is covered by both, and ``aa.id`` keeps that stable.
- Covered by no district but inside the country polygon → nearest district.
  COD-AB has a few small slivers inside Malawi that no district covers.
- Outside the country polygon (Lake Malawi, neighbouring countries) or a
  non-finite coordinate → unresolved.
"""

import logging
import math

from django.db import connection

logger = logging.getLogger(__name__)


def resolve_admin_areas(
    coords: list[tuple[float, float]],
    *,
    target_level: int = 3,
) -> dict[tuple[float, float], list[int]]:
    """Resolve a list of (lat, lon) tuples to the AdminArea PK of the area containing each.

    Returns
    -------
    dict mapping (lat, lon) → a list with the single resolved AdminArea PK,
    or an empty list when the point is outside the country.

    """
    if not coords:
        return {}

    result: dict[tuple[float, float], list[int]] = {c: [] for c in coords}
    finite = [c for c in coords if math.isfinite(c[0]) and math.isfinite(c[1])]
    if len(finite) < len(coords):
        logger.warning("Skipping %d non-finite coordinate pair(s).", len(coords) - len(finite))
    if not finite:
        return result

    sql = """
        WITH pts AS (
            SELECT lat, lon, ST_SetSRID(ST_MakePoint(lon, lat), 4326) AS pt
            FROM unnest(%(lats)s::float8[], %(lons)s::float8[]) AS i(lat, lon)
        ),
        areas AS (
            SELECT id, geometry FROM admin_areas_adminarea
            WHERE geometry IS NOT NULL
              AND level = (
                  SELECT max(level) FROM admin_areas_adminarea
                  WHERE geometry IS NOT NULL AND level <= %(target_level)s
              )
        ),
        country AS (
            SELECT geometry FROM admin_areas_adminarea WHERE level = 0 AND geometry IS NOT NULL
        )
        SELECT p.lat, p.lon, COALESCE(hit.id, near.id)
        FROM pts p
        LEFT JOIN LATERAL (
            SELECT a.id FROM areas a WHERE ST_Covers(a.geometry, p.pt) ORDER BY a.id LIMIT 1
        ) hit ON true
        LEFT JOIN LATERAL (
            SELECT a.id FROM areas a
            WHERE hit.id IS NULL
              AND EXISTS (SELECT 1 FROM country c WHERE ST_Covers(c.geometry, p.pt))
            ORDER BY ST_Distance(a.geometry, p.pt), a.id
            LIMIT 1
        ) near ON true
        WHERE COALESCE(hit.id, near.id) IS NOT NULL
    """
    params = {
        "lats": [lat for lat, _ in finite],
        "lons": [lon for _, lon in finite],
        "target_level": target_level,
    }

    with connection.cursor() as cur:
        cur.execute(sql, params)
        for lat, lon, admin_id in cur.fetchall():
            result[(float(lat), float(lon))].append(admin_id)

    resolved = sum(1 for v in result.values() if v)
    logger.info(
        "Resolved %d/%d coordinate pairs to an admin area (deepest loaded level <= %d).",
        resolved,
        len(coords),
        target_level,
    )
    return result
