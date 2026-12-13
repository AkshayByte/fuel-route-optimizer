# USA Fuel Route Optimizer API

Computes a route and a fuel-stop plan that is cost-optimal for the model (given station locations as geocoded, no detour fuel).

---

## Key Assumptions

- **Free full starting tank:** The vehicle starts with a full `500`-mile tank (`50` gal at `10` MPG) that is **not billed**.
- **Empty arrival tank:** The vehicle arrives at the destination with an **empty tank** (never buying fuel past the destination).
- **Purchased fuel only (`total_fuel_cost`):** Because starting fuel is unbilled, `totals.total_fuel_cost` covers **purchased fuel only**. For example, on `Dallas, TX -> Seattle, WA` (`2,116.2` mi), the plan bills `161.62` gal of the `211.62` gal burned, and trips under `500` mi (such as `New York, NY -> Boston, MA` at `217.00` mi) cost `$0.00` with `0` stops.
- The optional `initial_fuel_miles` request parameter (`0..500`, default `500`) controls the starting fuel level.

---

## Quick Start (5 Commands)

**Prerequisites:** **Python 3.12+** (`requires-python = ">=3.12"`) and a free OpenRouteService / HeiGIT API key from `https://account.heigit.org/signup` (linked from `https://openrouteservice.org/` in `.env.example`; HeiGIT free-tier quota is **`2,000` directions/day** and **`3,000` geocodes/day**).

### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env   # set ORS_API_KEY in .env (ALLOWED_HOSTS defaults to localhost,127.0.0.1)
.\.venv\Scripts\python.exe manage.py bootstrap_data
.\.venv\Scripts\python.exe manage.py runserver
```

### Linux / macOS
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env         # set ORS_API_KEY in .env (ALLOWED_HOSTS defaults to localhost,127.0.0.1)
.venv/bin/python manage.py bootstrap_data
.venv/bin/python manage.py runserver
```

`bootstrap_data` is idempotent: it runs `migrate`, loads the committed US Census Gazetteer places (`31,816` records) and county subdivisions (`26,274` keys), and upserts the committed geocoded fuel stations (`6,071` stations) into `db.sqlite3`.

### Example `curl` Request
```bash
curl -s -X POST http://127.0.0.1:8000/api/route/ \
  -H "Content-Type: application/json" \
  -d '{"start": "Dallas, TX", "finish": "Seattle, WA"}'
```

---

## Architecture

```text
+--------+     POST / GET /api/route/     +------------------+     +-----------------------+
| Client | -----------------------------> | RouteOptimizeView| --> | route_planner.py      |
+--------+                                | (DRF + Throttle) |     | (plan_route)          |
    ^                                     +------------------+     +-----------------------+
    |                                                                  |       |       |
    | JSON + map_url + X-Request-ID                                    v       |       |
    +------------------------------------------------------------------+       |       |
                                                                               v       v
    +------------------+   cached?   +-------------------+              +--------------+
    | RouteCache       | <---------> | geocoding.py      |              | routing.py   |
    | (SQLite, 24h TTL)|             | lat,lng / Gazetteer              | HeiGIT ORS   |
    +------------------+             | / Pelias fallback |              | (1 call)     |
                                     +-------------------+              +--------------+
                                                                               |
                                                                               v
                                     +-------------------+              +--------------+
                                     | optimizer.py      | <----------- | corridor.py  |
                                     | O(n) monotonic    |  matched     | 3D ECEF +    |
                                     | stack + Decimal   |  stops       | cKDTree      |
                                     +-------------------+              +--------------+
```

---

## API Reference

### `POST /api/route/` and `GET /api/route/`

- **POST JSON body:** `{"start": "Dallas, TX", "finish": "Seattle, WA", "initial_fuel_miles": 500}` (`initial_fuel_miles` is optional, float `0..500`, default `500`).
- **GET query params:** `/api/route/?start=Dallas,%20TX&finish=Seattle,%20WA&initial_fuel_miles=500`
- **Accepted location formats:** `"City, ST"`, `"City, Statename"`, `"lat,lng"`, or free-form US address/landmark.
- **Map URL note:** `map_url` in the response is a **relative** path (e.g., `/api/route/map/<cache_key>/`). Prefix your host to open it, e.g. `http://127.0.0.1:8000/api/route/map/<cache_key>/`.

#### Sample `200 OK` Response (captured live, arrays truncated with `"..."`)
```json
{
  "start": {"input": "Dallas, TX", "label": "Dallas, TX", "lat": 32.793333, "lng": -96.766513, "source": "gazetteer"},
  "finish": {"input": "Seattle, WA", "label": "Seattle, WA", "lat": 47.619335, "lng": -122.351538, "source": "gazetteer"},
  "route": {
    "distance_miles": 2116.2,
    "duration_minutes": 2000.34,
    "geometry": {"type": "LineString", "coordinates": [[-96.76642, 32.79325], "..."]}
  },
  "fuel_stops": [
    {
      "order": 1,
      "station": {
        "id": 66341,
        "name": "7-ELEVEN #218",
        "address": "I-44, EXIT 4",
        "city": "Harrold",
        "state": "TX",
        "lat": 34.06757,
        "lng": -99.033091
      },
      "mile_marker": 177.06,
      "offset_miles": 0.86,
      "location_precision": "city_centroid",
      "uncertainty_miles": 1.14,
      "price_per_gallon": "2.687",
      "gallons_purchased": 17.706,
      "cost": "47.57"
    },
    "..."
  ],
  "totals": {
    "total_fuel_cost": "496.63",
    "total_gallons_purchased": 161.62,
    "total_gallons_consumed": 211.62,
    "fuel_stops_count": 9
  },
  "notes": [
    "9 of 9 fuel stops use approximate (city-centroid) locations; actual stations may be up to 5.81 mi from the route."
  ],
  "map_url": "/api/route/map/c8f0fb13d633eefad39e3a917ed29123d9462ff6d99930f8e93c7c7bd3da9c03/",
  "geojson": {
    "type": "FeatureCollection",
    "features": [
      {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [-96.76651, 32.79333]},
        "properties": {"role": "start", "input": "Dallas, TX", "label": "Dallas, TX"}
      },
      "..."
    ]
  },
  "assumptions": {
    "range_miles": 500,
    "mpg": 10,
    "initial_fuel_miles": 500,
    "initial_fuel_is_free": true,
    "arrives_with_empty_tank": true,
    "corridor_miles": 5,
    "centroid_precision_note": "Exact Census street matches have 0.50 mi uncertainty; highway/unmatched stations use Census Gazetteer place or unambiguous county-subdivision centroids with radius uncertainty min(sqrt(aland_sqmi/pi), 12) mi. City, ST and lat,lng inputs resolve offline; free-form queries invoke 1 external geocode call even on route cache hits."
  },
  "meta": {
    "external_calls": 1,
    "cached": false,
    "elapsed_ms": 1985.39,
    "provider_ms": 1870.77,
    "compute_ms": 114.62
  }
}
```
*(Note: `cost` is computed from unrounded gallons, while `gallons_purchased` is displayed to 3 decimals, so `gallons_purchased * price_per_gallon` can differ from `cost` by `$0.01` on some stops (e.g., stops `1` and `6` in this sample). `totals.total_fuel_cost` always equals the sum of the stop `cost` values.)*

### `GET /api/route/map/<cache_key>/`
Returns a self-contained Leaflet + OpenStreetMap HTML page displaying the route polyline, start/finish markers, numbered fuel stops with popups (name, address, price, gallons, cost, precision), and summary totals. Returns `404` JSON if unknown or expired.

### Error Envelope
All errors return `{"error": {"code": "...", "message": "...", "details"?: {...}}}` with `X-Request-ID`:

| HTTP | `error.code` | Cause |
| --- | --- | --- |
| `400` | `invalid_input` | Missing/blank fields or `initial_fuel_miles` outside `0..500` |
| `400` | `same_start_and_finish` | Start and finish match (before or after resolution) |
| `400` | `location_not_found` | Unknown city/state or unresolvable address |
| `400` | `location_outside_usa` | Non-US coordinates, Canadian province, or non-US geocode result |
| `404` | `map_not_found` | Unknown or expired map `cache_key` |
| `422` | `infeasible_route` | Gap from origin or between reachable stations exceeds `500` mi (`details.gap_start_mile`) |
| `422` | `no_route_found` | Upstream routing engine found no drivable route |
| `429` | `throttled` | `AnonRateThrottle` limit exceeded (default `30/min`) |
| `500` | `internal_error` | Unhandled server error (logged with `request_id`, no traceback exposed) |
| `502` | `routing_provider_error` | Upstream HTTP error/auth/rate-limit failure (including unset/invalid `ORS_API_KEY`) |
| `504` | `routing_timeout` | Upstream provider exceeded `ROUTING_TIMEOUT_SECONDS` (default `30s`) |

**Troubleshooting:** A `502 routing_provider_error` with message `"Upstream routing provider failed."` usually means `ORS_API_KEY` is missing or invalid in `.env`; check the server log for the exact reason.

---

## Postman Collection

Import [`postman/fuel-route.postman_collection.json`](postman/fuel-route.postman_collection.json) (default collection variable `base_url = http://127.0.0.1:8000`). Every request includes Postman test assertions, and request #1 populates `map_url` for request #10. Run the `10` requests in order `1` through `10`:

1. `1. Dallas to Seattle (POST)`
2. `2. Dallas to Seattle (POST Repeat / Cached)`
3. `3. Miami to Los Angeles (GET)`
4. `4. New York to Boston (POST Short Route)`
5. `5. Dallas to Seattle (initial_fuel_miles=100)`
6. `6. Error: Unknown City (400)`
7. `7. Error: Outside USA Coordinates (400)`
8. `8. Error: Same Start and Finish (400)`
9. `9. Error: Infeasible with initial_fuel_miles=0 (422)`
10. `10. Get Route Map HTML`

---

## Data Pipeline & Geocoding Accuracy

1. **Source & Cleaning (`load_stations`):**
   - Raw `data/fuel-prices-for-be-assessment.csv`: **`8,151`** rows (no coordinates).
   - Excluded **`620`** Canadian province rows (`AB, BC, MB, NB, NL, NS, NT, NU, ON, PE, QC, SK, YT`).
   - Collapsed **`905`** duplicate OPIS ID rows keeping the lowest `Retail Price` (`26` exact duplicate rows; `487` OPIS IDs had conflicting prices).
   - Collapsed **`396`** distinct OPIS IDs sharing normalized `(address, city, state)` keeping the lowest price.
   - Result: **`6,230`** unique US stations (`data/stations_clean.csv`).
2. **Offline + Batch Geocoding (`geocode_stations`):**
   - Chain: US Census batch street geocoder (`<= 1,000` rows/chunk, state-mismatch guard, `40` mi `Exact` / `15` mi `Non_Exact` centroid sanity guards) -> Census Gazetteer Places (`31,816` normalized `(name, state)` records) -> unambiguous Census Gazetteer County Subdivisions (`22,718` usable of `26,274` unique keys; `3,556` ambiguous excluded) -> `failed` (excluded).
   - Final breakdown (`data/stations_geocoded.csv`):
     - `exact`: **`447`** (`7.17%`, `uncertainty_miles = 0.50`)
     - `city_centroid`: **`5,624`** (`90.27%`, `uncertainty_miles = min(sqrt(aland_sqmi / pi), 12.0)`)
     - `failed`: **`159`** (`2.55%`, unincorporated highway exits or ambiguous townships; excluded from `Station` table)
   - Imported into SQLite (`import_geocoded`): **`6,071`** stations (`97.45%` of cleaned US stations).
   - **What centroid accuracy means:** Most OPIS truckstop addresses are highway-exit descriptions rather than street numbers (`447` exact Census street matches vs `5,624` centroid fallbacks). Those stations are placed at their city or unambiguous county-subdivision centroid with an explicit uncertainty radius `min(sqrt(aland_sqmi / pi), 12)` miles and surfaced via `location_precision: "city_centroid"` and `notes`.

---

## Optimizer Algorithm

`fuel/services/optimizer.py` is pure Python (no Django imports) using `Decimal` arithmetic:

1. Sort stations by mile marker inside `[0, total_miles)`, keeping the cheapest station at identical miles, and append a `$0` destination sentinel at `total_miles`.
2. Precompute `next_cheaper[i]` (nearest later node with strictly lower price) in **O(n)** using a monotonic stack.
3. At station `i`:
   - If `next_cheaper[i]` is within `range_mi` (`500` mi), buy *only* enough fuel to arrive there empty (`0` if current fuel already reaches it). By an exchange argument, buying any extra gallon at `i` instead of `next_cheaper[i]` would strictly increase cost.
   - Otherwise, fill to full `range_mi` (or `total_miles` if closer) so cheap fuel displaces pricier fuel ahead.
4. Round each purchase's `cost` to cents (`ROUND_HALF_UP`); `total_cost` equals the sum of per-purchase rounded costs.

Verified against an independent exhaustive dynamic program over `(station_idx, integer_fuel)` across **500 seeded random instances** (`range_mi` in `5..30`, randomized `start_fuel_mi`, feasible and infeasible cases), and benchmarked on a synthetic `4,500`-mile / `300`-station route in **`2.93–6.55 ms`** (`5` runs).

---

## Performance & 1-External-Call Design

- **How 1 external call is achieved:** `"City, ST"` and `"City, Statename"` inputs resolve offline against `Place` and `CountySubdivision`; `"lat,lng"` inputs parse locally. Only **1** `POST /openrouteservice/v2/directions/driving-car` call is made per cache miss. `RouteCache` (24h TTL, keyed by SHA-256 of rounded coords + `initial_fuel_miles` + algorithm version) serves repeat `"City, ST"` / `"lat,lng"` requests with **`0`** external calls. *(Note: free-form addresses that fall back to Pelias still make 1 external geocode call on route cache hits.)*
- **Measured corridor speed:** Vectorized 3D-ECEF spherical `cKDTree` (`scipy`) + `0.25`-mi linear densification handles `20,000` route points x `6,000` stations in **`25.09–27.16 ms`** (`5` runs).
- **Measured live latency (`scripts/smoke_live.py`, 1 run = 3 cold routes + 1 cached repeat):**
  - **Cold upstream provider latency (`provider_ms`, 3 cold runs):** Cold latency is dominated by the routing provider and varies widely between runs and days (this smoke run: **`1.33–2.27 s`** / `1,327.60–2,273.14 ms`; slower runs were seen during development), and requests exceeding `ROUTING_TIMEOUT_SECONDS` (`30 s`) return `504 routing_timeout` (the client retries once on `5xx` or connection errors, never on timeouts or `4xx`).
  - **Server compute time (`compute_ms`, excluding ORS):** The first request after startup loads all `6,071` stations from SQLite into memory and is slower (**`112.75 ms`**); subsequent cold requests are tens of ms (**`27.52–46.25 ms`**).
  - **Cached repeat (`elapsed_ms`):** **`7.53 ms`**, `0` external calls (`0.00 ms` provider).

| Route | Status | Dist (mi) | Stops | Total Cost | External Calls | Cached | Provider (ms) | Compute (ms) | Elapsed (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `Dallas, TX -> Seattle, WA` (cold) | `200` | `2116.20` | `9` | `$496.63` | `1` | `False` | `2273.14` | `112.75` | `2385.89` |
| `Miami, FL -> Los Angeles, CA` | `200` | `2743.18` | `13` | `$632.18` | `1` | `False` | `1601.99` | `46.25` | `1648.24` |
| `New York, NY -> Boston, MA` | `200` | `217.00` | `0` | `$0.00` | `1` | `False` | `1327.60` | `27.52` | `1355.12` |
| `Dallas, TX -> Seattle, WA` (repeat) | `200` | `2116.20` | `9` | `$496.63` | `0` | `True` | `0.00` | `7.53` | `7.53` |

---

## Modelling Choices and Limitations

### Modelling Choices
- **Greedy small-stop behaviour:** The optimizer buys *only* enough fuel to reach the next strictly cheaper station within `500` miles, so cost-optimal plans can contain many small top-up stops whenever cheaper prices lie ahead.
- **No off-route detour fuel:** Detour distance/fuel to stations offset from the highway is not modelled; candidate stations are accepted within `max(5, station.uncertainty_miles)` miles of the densified route (up to `12` miles for large city centroids).
- **Zero-fuel start edge case:** `initial_fuel_miles=0` is infeasible (`422 infeasible_route`) unless a corridor station sits at mile `0`.
- **Free starting tank:** Starting fuel (`initial_fuel_miles`, `500` mi default) is unbilled so short trips within range (e.g., `NY -> Boston`, `217` mi) cost `$0.00` with `0` stops.
- **5 km ORS road-snap radius:** Requests pass `radiuses: [5000, 5000]` so coastal Census city centroids (e.g., Boston Harbor) snap to the nearest drivable road.
- **Dedupe, cache, and vehicle parameters:** `500` mi range, `10` MPG, lowest retail price per OPIS ID then per normalized `(address, city, state)`, `24h` (`86400s`) `RouteCache` TTL, `30/min` `AnonRateThrottle`, and `30s` `ROUTING_TIMEOUT_SECONDS` (retries once on `5xx`/connection errors, never on timeouts or `4xx`).

### Limitations
- **Approximate highway coordinates (`90.27%` of cleaned stations / `5,624` of `6,071` imported stations):** Because roughly 90% of stations are city-centroid located (`<= 12` mi uncertainty), actual exit ramps may be several miles from the centroid, and reported savings versus the corridor average are an **upper bound**.
- **Excluded stations:** `159` stations (`2.55%`) in unincorporated exits or ambiguous townships could not be reliably geocoded and are excluded.
- **Static OPIS snapshot:** Fuel prices come from the static assessment CSV with no live availability, station hours, or fuel-grade split.
- **US bounding check:** Coordinate bounds (`lat,lng`) use generous rectangles covering CONUS, Alaska, and Hawaii (southern Ontario coordinates near the border can fall inside the CONUS rectangle).

---

## Testing & Data Regeneration

### Run Tests

Install dev/test dependencies first (`requirements-dev.txt` includes `pytest`, `pytest-django`, and `ruff`).

#### Windows (PowerShell)
```powershell
.\.venv\Scripts\pip.exe install -r requirements-dev.txt
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
.\.venv\Scripts\pytest.exe -q                   # 47 mocked/unit/API tests (skips @pytest.mark.live)
.\.venv\Scripts\pytest.exe -v -m live           # Opt-in live ORS pytest smoke test
.\.venv\Scripts\python.exe scripts\smoke_live.py  # Live 4-route + verify_plan + quality report
```

#### Linux / macOS
```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/ruff check .
.venv/bin/ruff format --check .
.venv/bin/pytest -q                   # 47 mocked/unit/API tests (skips @pytest.mark.live)
.venv/bin/pytest -v -m live           # Opt-in live ORS pytest smoke test
.venv/bin/python scripts/smoke_live.py  # Live 4-route + verify_plan + quality report
```

### ORS Endpoint & Quota Note
The legacy `api.openrouteservice.org` hostname is deprecated; this project uses `https://api.heigit.org` (`/openrouteservice/v2/directions/driving-car` and `/pelias/v1/search`, and automatically rewrites legacy `api.openrouteservice.org` URLs). Free-tier API keys are available via `https://account.heigit.org/signup` (`https://openrouteservice.org/`), with quotas of **`2,000` directions/day** and **`3,000` geocodes/day**.

### Regenerate Geocoded Data (Optional; already committed in `data/`)
```powershell
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py load_stations
.\.venv\Scripts\python.exe manage.py load_places
.\.venv\Scripts\python.exe manage.py load_county_subdivisions
.\.venv\Scripts\python.exe manage.py geocode_stations --chunk-size 500
.\.venv\Scripts\python.exe manage.py import_geocoded
```
