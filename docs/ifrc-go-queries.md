# IFRC Go — GraphQL Query Reference

Queries the IFRC Go platform (or any consumer) should use to power the Malawi Risk Watch map layers and event displays.

**GraphQL endpoint:** `http://localhost:8060/graphql` (dev) / `https://<prod-domain>/graphql` (prod)

All queries use offset-based pagination (`offset` / `limit`). The `filters` argument is optional on every list query — omit it to fetch all records.

---

## Map datasets (HDX district tables and gridded point data)

One list describes every map dataset; the data itself is a file the client fetches only when the dataset is shown. A client buckets datasets from the list alone:

| `kind` | File | Shows as |
|---|---|---|
| `DISTRICT_TABLE` | `file`: CSV, one row per district keyed by `joinColumn` (P-code), one column per metric | District shading; metrics with `valueType: COUNT` can also be bubbles |
| `GRID_CELLS` | `grids[].file`: GeoJSON per grid, one `Polygon` per cell with properties `value` and `count` | Gridded cells; each grid is a cell shape and size to choose from |

`valueType` says what a metric's values are: `COUNT` (can be sized), `PERCENT` or `INDEX` (a unitless score; shade only). Grid-cell datasets have one metric, whose `column` is `value`. A grid's `sizeKm` is the side of a square with the same area as one cell, for both shapes, so a 2 km hexagon and a 2 km square both cover 4 km² (`cellAreaKm2`). Cells with fewer than `minCount` points are not included.

Titles and labels are served as they are shown; clients do not translate them.

### List all datasets

```graphql
query Datasets {
  datasets(pagination: { limit: 100 }) {
    totalCount
    results {
      id
      key
      title
      description
      sourceUrl
      kind              # DISTRICT_TABLE | GRID_CELLS
      dataUpdatedAt
      file { url }      # DISTRICT_TABLE
      joinColumn        # DISTRICT_TABLE
      countLabel        # GRID_CELLS
      adminArea { pcode }
      metrics {
        column
        label
        valueType       # COUNT | PERCENT | INDEX
      }
      grids {           # GRID_CELLS
        id
        shape           # HEXAGON | SQUARE
        sizeKm
        cellAreaKm2
        minCount
        file { url }
      }
    }
  }
}
```

Filter with `filters: { kind: GRID_CELLS }`, `filters: { key: { exact: "MWI_ADM2_flood_exposure" } }` or `filters: { search: "flood" }`.

### Loaded datasets

| `key` | `kind` | Loaded by |
|---|---|---|
| `MWI_ADM2_flood_exposure` | `DISTRICT_TABLE` | `load_hdx_data` |
| `MWI_ADM2_vulnerability` | `DISTRICT_TABLE` | `load_hdx_data` |
| `MWI_ADM2_demographics` | `DISTRICT_TABLE` | `load_hdx_data` |
| `MWI_ADM2_access` | `DISTRICT_TABLE` | `load_hdx_data` |
| `MWI_ADM2_facilities` | `DISTRICT_TABLE` | `load_hdx_data` |
| `MWI_ADM2_rural_population` | `DISTRICT_TABLE` | `load_hdx_data` |
| `phalombe-hfsvi` | `GRID_CELLS` | `load_gridded_layers` (from `apps/pipeline/data/gridded_layers/`) |

---

### ARC rainfall observations for a specific date

Useful for rendering per-district rainfall intensity on the map:

```graphql
query ArcObservations($date: Date!) {
  arcRainfallObservations(
    filters: { observationDate: { exact: $date } }
    order: { observationDate: DESC }
  ) {
    totalCount
    results {
      id
      observationDate
      adminAreaId
      adminArea {
        id
        name
        pcode
        level
        centroid
      }
      rainfall
      rainfallRaw
      impact
      eventRp
      cellTrigger
    }
  }
}
```

**Variables:**
```json
{ "date": "2026-05-12" }
```

---

## JBA flood forecast

### Latest forecast impacts (for flood risk map layer)

Fetch the most recent `forecast_issue_date` and a specific lead time:

```graphql
query FloodForecastImpacts($issueDate: Date!, $targetDate: Date!) {
  floodForecastImpacts(
    filters: {
      forecastIssueDate: { exact: $issueDate }
      forecastTargetDate: { exact: $targetDate }
    }
    order: { forecastIssueDate: DESC }
  ) {
    totalCount
    results {
      id
      forecastIssueDate
      forecastTargetDate
      leadTimeDays
      adminAreaId
      adminArea {
        id
        name
        pcode
        level
        centroid
      }
      band5Mean
      band5Median
      band5P75
      band5P90
      band5Max
      ensemblesNonzeroCount
    }
  }
}
```

**Variables:**
```json
{
  "issueDate": "2026-05-18",
  "targetDate": "2026-05-21"
}
```

> `leadTimeDays` is a computed field (`targetDate - issueDate`). Use `band5P90` or `band5Max` as the primary risk indicator for map colouring; `ensemblesNonzeroCount` (out of 51) gives a confidence signal.

### List available ingestion runs (to discover available dates)

```graphql
query JbaIngestionRuns {
  jbaIngestionRuns(
    filters: { status: "success" }
    order: { runDate: DESC }
    pagination: { offset: 0, limit: 10 }
  ) {
    totalCount
    results {
      id
      runDate
      forecastIssueTime
      filesProcessed
      csvBlobUrl
    }
  }
}
```

### TIFF files for a run (to get blob URLs per lead time)

```graphql
query FloodForecastFiles($runId: ID!) {
  floodForecastFiles(
    filters: { ingestionRunId: $runId }
    order: { forecastTargetDate: ASC }
  ) {
    results {
      id
      forecastIssueDate
      forecastTargetDate
      leadTimeDays
      tiffBlobUrl
      fileSizeBytes
    }
  }
}
```

---

## Admin areas (for map boundary layer)

```graphql
query AdminAreas($level: Int!) {
  adminAreas(filters: { level: { exact: $level } }) {
    results {
      id
      name
      pcode
      level
      centroid
      bbox
      parent {
        id
        name
      }
    }
  }
}
```

**Variables:**
```json
{ "level": 2 }
```

> Level 2 = districts (32 total). Use `pcode` to join against the HDX CSV datasets (column `ADM2_PCODE`). Use `centroid` / `bbox` for initial map positioning.

---

## Suggested data flow for the IFRC Go map

```
1. Load district boundaries
   adminAreas(level: 2) → render base district polygons

2. Colour by flood risk
   floodForecastImpacts(issueDate, targetDate) → join on adminAreaId
   → colour by band5P90

3. Overlay ARC trigger events
   arcTriggerEvents(status: "sent") → highlight affectedAdminAreas

4. Offer context layers
   datasets → bucket by kind (district shading, bubbles for COUNT metrics, gridded cells)

5. Show a district metric when chosen
   download the dataset's file.url (CSV) → join joinColumn ↔ adminArea.pcode → colour by the metric's column

6. Show gridded point data when chosen
   download the chosen grid's file.url (GeoJSON) → draw cells, colour by value
```
