"""Load real boundary polygons into AdminArea.geometry.

Usage
-----
    ./manage.py load_admin_boundaries              # bundled files
    ./manage.py load_admin_boundaries --data-dir path/to/dir
    ./manage.py load_admin_boundaries --dry-run

Why
---
``sync_geo`` only gets bounding rectangles from IFRC GO. Rectangles of
neighbouring districts overlap heavily and reach into Lake Malawi and
neighbouring countries, so they can't decide which district a point is in.
``resolve_admin_areas`` uses these real polygons instead: district polygons
to assign points, the country polygon to tell a gap between districts from
a point outside Malawi.

Source
------
OCHA Common Operational Dataset – Administrative Boundaries (COD-AB) for
Malawi, v02 valid from 2023-04-05, from HDX:
https://data.humdata.org/dataset/cod-ab-mwi (CC BY-IGO).

The bundled ``data/mwi_admin{0,2}.geojson.gz`` are that dataset's
``mwi_admin0.geojson`` (country) and ``mwi_admin2.geojson`` (districts and
cities) with coordinates rounded to 5 decimals (~1 m) and properties trimmed
to pcode, name, valid_on and version. Their P-codes are the ones ``sync_geo``
stores in ``AdminArea.pcode``, so rows are matched on pcode.

Run ``sync_geo`` first so the rows exist. Re-running is safe: matched rows
are overwritten. The command fails, rolling back, if any country or district
AdminArea is left without a polygon.
"""

import gzip
import json
import typing
from pathlib import Path
from typing import Any

from django.contrib.gis.geos import GEOSGeometry, MultiPolygon
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.admin_areas.models import AdminArea

LEVELS = (0, 2)  # country, district
BUNDLED_DIR = Path(__file__).resolve().parents[2] / "data"


class Command(BaseCommand):
    help = "Load Malawi country and district boundary polygons (OCHA COD-AB) into AdminArea.geometry."

    @typing.override
    def add_arguments(self, parser: Any) -> None:
        parser.add_argument(
            "--data-dir",
            type=Path,
            default=BUNDLED_DIR,
            help="Directory with mwi_admin0.geojson.gz and mwi_admin2.geojson.gz",
        )
        parser.add_argument("--dry-run", action="store_true", help="Report matches, then roll back.")

    @typing.override
    def handle(self, *args: Any, **options: Any) -> None:
        with transaction.atomic():
            for level in LEVELS:
                self._load_level(options["data_dir"] / f"mwi_admin{level}.geojson.gz", level)
            if options["dry_run"]:
                transaction.set_rollback(True)
                self.stdout.write(self.style.WARNING("Dry run — rolled back."))

    def _load_level(self, path: Path, level: int) -> None:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            features = json.load(f)["features"]

        areas = {a.pcode: a for a in AdminArea.objects.filter(level=level)}
        if not areas:
            raise CommandError(f"No level-{level} AdminArea rows — run sync_geo first.")

        loaded: set[str] = set()
        for feature in features:
            pcode = feature["properties"][f"adm{level}_pcode"]
            area = areas.get(pcode)
            if area is None:
                self.stdout.write(self.style.WARNING(f"  L{level} {pcode}: in file but no AdminArea row — skipped"))
                continue
            geom = GEOSGeometry(json.dumps(feature["geometry"]), srid=4326)
            area.geometry = geom if isinstance(geom, MultiPolygon) else MultiPolygon(geom, srid=4326)
            area.save(update_fields=["geometry", "updated_at"])
            loaded.add(pcode)

        missing = sorted(set(areas) - loaded)
        if missing:
            raise CommandError(f"No level-{level} boundary polygon for: {', '.join(missing)}")
        self.stdout.write(self.style.SUCCESS(f"  L{level}: loaded {len(loaded)}/{len(areas)} boundaries"))
