# Malawi Risk Watch — Backend

Django backend for the Malawi Red Cross Society (MRCS) Disaster Risk Management pipeline. Ingests JBA flood forecasts and ARC parametric rainfall data, processes them against Malawi administrative boundaries, and drives an email notification workflow for MRCS staff.

See [`docs/data-pipeline.md`](docs/data-pipeline.md) for a full description of how JBA and ARC data is ingested, transformed, and stored — and how it drives the trigger event and notification workflow.

See [`docs/ifrc-go-queries.md`](docs/ifrc-go-queries.md) for the GraphQL queries the IFRC Go platform should use to fetch map layers (HDX, JBA flood risk, ARC events) and admin area boundaries.

## Requirements

- Docker & Docker Compose

## Getting started

```bash
# Start the dev environment
docker compose up

# Apply migrations
docker compose exec web python manage.py migrate

# Create a superuser
docker compose exec web python manage.py createsuperuser
```

## Management commands

### `sync_geo` — Sync administrative boundaries from IFRC GO

Upserts Malawi admin areas (country, regions, districts) from the IFRC GO API. Safe to re-run.

```bash
# Run the sync
docker compose exec web python manage.py sync_geo

# Preview what would be synced without writing to the database
docker compose exec web python manage.py sync_geo --dry-run
```

IFRC GO only provides bounding rectangles, so `sync_geo` does not store real boundary shapes. Load those next.

### `load_admin_boundaries` — Load real country and district boundaries

Fills `AdminArea.geometry` for the country and the 32 districts/cities from the boundary files bundled in `apps/admin_areas/data/`. ARC rainfall cells are assigned to districts using these shapes. Run it once per environment, after `sync_geo`. It needs no network access or API key. Safe to re-run; it only needs re-running when the bundled files are updated.

```bash
docker compose exec web python manage.py load_admin_boundaries

# Check every district gets a boundary without writing anything
docker compose exec web python manage.py load_admin_boundaries --dry-run
```

Boundaries: OCHA Common Operational Dataset – Administrative Boundaries (COD-AB), Malawi, v02 (valid from 2023-04-05), via [HDX](https://data.humdata.org/dataset/cod-ab-mwi), CC BY-IGO. The bundled copies have coordinates rounded to 5 decimals (~1 m).

### `load_hdx_data` — Load HDX risk assessment datasets

Fetches 6 HDX CSV datasets (demographics, vulnerability, flood exposure, etc.) from HEIGiT public storage and stores them in the database. Safe to re-run — existing records are updated in place.

```bash
docker compose exec web python manage.py load_hdx_data

# Specify which user to set as loaded_by
docker compose exec web python manage.py load_hdx_data --user admin@example.com
```

Requires a superuser to exist (or pass `--user`). Run `sync_geo` first so admin area boundaries are in place.

## Dummy data

Seeds users, JBA forecasts, ARC observations, trigger events, notification recipients, and logs for local development. Safe to re-run.

```bash
docker compose exec web python manage.py create_dummy_data
```

Created users (password `password123`):

| Email | Role | Admin access |
|---|---|---|
| `admin@example.com` | Admin | Superuser |
| `reviewer@example.com` | Reviewer | Review events |
| `viewer@example.com` | Viewer | — |

## Roles

A user's `role` decides what they can do in both the Django admin and GraphQL. Admin login (`is_staff`) follows from the role and cannot be set by hand.

| Role | Admin login | Trigger events | Notification log | Ingestion runs | Recipients | Users |
|---|---|---|---|---|---|---|
| Viewer | No | — | — | — | — | — |
| Reviewer | Yes | View and review | View | — | — | — |
| Admin | Yes | View and review | View | View | Manage | Add and edit, except superusers |
| Superuser (Admin role with superuser status) | Yes | View and review | View | View | Everything | Everything |

Trigger events, ingestion runs, forecasts, rainfall and the notification log are written by the system only, so nobody can add, edit or delete them by hand. An event's status changes only through a review.

The permissions behind each role are in `apps/users/backends.py`.

## Running tests

```bash
docker compose exec web pytest
```

## Linting

```bash
uv run ruff check .
uv run ruff format .
```
