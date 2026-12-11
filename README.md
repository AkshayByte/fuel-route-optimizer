# USA Fuel Route Optimizer API

Django REST API that computes a driving route between two US locations and selects the cost-minimal sequence of fuel stops along the corridor given a 500-mile maximum tank range and 10 MPG fuel economy.

---

## Quick Start (5 Commands)

### Windows (PowerShell)
```powershell
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env   # then set ORS_API_KEY in .env
.\.venv\Scripts\python.exe manage.py bootstrap_data
.\.venv\Scripts\python.exe manage.py runserver
```

### Linux / macOS
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env         # then set ORS_API_KEY in .env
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

#### Sample `200 OK` Response (abbreviated)
```json
{
  "start": {"input": "Dallas, TX", "label": "Dallas, TX", "lat": 32.7935, "lng": -96.7667, "source": "gazetteer"},
  "finish": {"input": "Seattle, WA", "label": "Seattle, WA", "lat": 47.6205, "lng": -122.3509, "source": "gazetteer"},
  "route": {
    "distance_miles": 2116.2,
    "duration_minutes": 1842.5,
    "geometry": {"type": "LineString", "coordinates": [[-96.7667, 32.7935], "..."]}
  },
  "fuel_stops": [
    {
      "order": 1,
      "station": {
        "id": 1234,
        "name": "Example Travel Center",
        "address": "I-35 Exit 100",
        "city": "Oklahoma City",
        "state": "OK",
        "lat": 35.4676,
        "lng": -97.5164
      },
      "mile_marker": 205.4,
      "offset_miles": 1.12,
      "location_precision": "city_centroid",
      "uncertainty_miles": 12.0,
      "price_per_gallon": "2.999",
      "gallons_purchased": 45.12,
      "cost": "135.31"
    }
  ],
  "totals": {
    "total_fuel_cost": "496.63",
    "total_gallons_purchased": 161.62,
    "total_gallons_consumed": 211.62,
    "fuel_stops_count": 9
  },
  "notes": [
    "9 of 9 fuel stops use approximate (city-centroid) locations; actual stations may be up to 12 mi from the route."
  ],
  "map_url": "/api/route/map/<cache_key>/",
  "geojson": {"type": "FeatureCollection", "features": ["...start/finish/stop Point features..."]},
  "assumptions": {
    "range_miles": 500,
    "mpg": 10,
    "initial_fuel_miles": 500,
    "initial_fuel_is_free": true,
    "arrives_with_empty_tank": true,
    "corridor_miles": 5,
    "centroid_precision_note": "..."
  },
  "meta": {
    "external_calls": 1,
    "cached": false,
    "elapsed_ms": 2581.92,
    "provider_ms": 2457.87,
    "compute_ms": 124.05
  }
}
```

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
| `502` | `routing_provider_error` | Upstream HTTP error/auth/rate-limit failure |
| `504` | `routing_timeout` | Upstream provider exceeded `ROUTING_TIMEOUT_SECONDS` (default `30s`) |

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
   - **What centroid accuracy means:** Roughly 62% of OPIS addresses are highway-exit descriptions (e.g., `I-44, EXIT 283 & US-69`), which street geocoders cannot match. Those stations are placed at their city/township centroid with an explicit uncertainty radius (up to `12` miles) and surfaced via `location_precision: "city_centroid"` and `notes`.

---

## Optimizer Algorithm

`fuel/services/optimizer.py` is pure Python (no Django imports) using `Decimal` arithmetic:

1. Sort stations by mile marker inside `[0, total_miles)`, keeping the cheapest station at identical miles, and append a `$0` destination sentinel at `total_miles`.
2. Precompute `next_cheaper[i]` (nearest later node with strictly lower price) in **O(n)** using a monotonic stack.
3. At station `i`:
   - If `next_cheaper[i]` is within `range_mi` (`500` mi), buy *only* enough fuel to arrive there empty (`0` if current fuel already reaches it). By an exchange argument, buying any extra gallon at `i` instead of `next_cheaper[i]` would strictly increase cost.
   - Otherwise, fill to full `range_mi` (or `total_miles` if closer) so cheap fuel displaces pricier fuel ahead.
4. Round each purchase's `cost` to cents (`ROUND_HALF_UP`); `total_cost` equals the sum of per-purchase rounded costs.

Verified against an independent exhaustive dynamic program over `(station_idx, integer_fuel)` across **500 seeded random instances** (`range_mi` in `5..30`, randomized `start_fuel_mi`, feasible and infeasible cases), and benchmarked on a synthetic 4,500-mile / 300-station route in **`3.3–4.2 ms`**.

---

## Performance & 1-External-Call Design

- **How 1 external call is achieved:** `"City, ST"` and `"City, Statename"` inputs resolve offline against `Place` and `CountySubdivision`; `"lat,lng"` inputs parse locally. Only **1** `POST /openrouteservice/v2/directions/driving-car` call is made per cache miss. `RouteCache` (24h TTL, keyed by SHA-256 of rounded coords + `initial_fuel_miles` + algorithm version) serves repeat `"City, ST"` / `"lat,lng"` requests with **`0`** external calls. *(Note: free-form addresses that fall back to Pelias still make 1 external geocode call on route cache hits.)*
- **Measured corridor speed:** Vectorized 3D-ECEF spherical `cKDTree` (`scipy`) + `0.25`-mi linear densification handles `20,000` route points x `6,000` stations in **`17.2 ms`**.
- **Measured live smoke timings (`scripts/smoke_live.py`):**

| Route | Status | Dist (mi) | Stops | Total Cost | External Calls | Cached | Elapsed (ms) | Provider (ms) | Compute (ms) |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `Dallas, TX -> Seattle, WA` (cold) | `200` | `2116.20` | `9` | `$496.63` | `1` | `False` | `2581.92` | `2457.87` | `124.05` |
| `Miami, FL -> Los Angeles, CA` | `200` | `2743.18` | `13` | `$632.18` | `1` | `False` | `3519.59` | `3465.91` | `53.68` |
| `New York, NY -> Boston, MA` | `200` | `217.00` | `0` | `$0.00` | `1` | `False` | `1834.48` | `1804.57` | `29.91` |
| `Dallas, TX -> Seattle, WA` (repeat) | `200` | `2116.20` | `9` | `$496.63` | `0` | `True` | `8.27` | `0.00` | `8.27` |

*(Cold `Dallas -> Seattle` compute includes lazy loading `6,071` stations from SQLite into the module-level array cache; subsequent warm compute is `30–54 ms` excluding the upstream ORS call. In a 15-call interleaved LA->NY benchmark, default ORS directions had a `4,123.4 ms` median across `2.7–5.9 s` runs.)*

---

## Assumptions & Limitations

### Assumptions
- **Free full starting tank (`500` mi default, unbilled):** Only fuel purchased *along the route* is billed so a 217-mile trip (`NY -> Boston`) costs `$0.00` and requires `0` stops; `initial_fuel_miles` can be overridden (`0..500`).
- **Empty tank on arrival:** The vehicle buys no excess fuel beyond `total_miles`.
- **Vehicle constants:** `500` mi range, `10` MPG (`VEHICLE_MAX_RANGE_MILES`, `VEHICLE_MPG`).
- **Corridor acceptance:** `offset_miles <= max(5, station.uncertainty_miles)` after `0.25`-mile route densification.
- **Snap radius:** `5,000` m (`radiuses: [5000, 5000]`) so coastal Census city centroids (e.g., Boston Harbor) snap to the nearest road without failing.
- **Dedupe rule:** Lowest `Retail Price` per OPIS ID, then lowest price per normalized `(address, city, state)`.
- **Cache & throttling:** `24h` (`86400s`) `RouteCache` TTL; `30/min` `AnonRateThrottle`.

### Limitations
- **Approximate highway coordinates:** `90.27%` of stations use city/MCD centroids (`<= 12` mi uncertainty); actual exit ramps may be several miles from the centroid.
- **Excluded stations:** `159` stations (`2.55%`) in unincorporated exits or ambiguous townships could not be reliably geocoded and are excluded.
- **Static OPIS snapshot:** Fuel prices come from the static assessment CSV with no live availability, station hours, or diesel/gas grade split.
- **US bounding check:** Coordinate bounds (`lat,lng`) use generous rectangles covering CONUS, Alaska, and Hawaii (southern Ontario coordinates near the border can fall inside the CONUS rectangle).

---

## Testing & Data Regeneration

### Run Tests
```powershell
.\.venv\Scripts\ruff.exe check .
.\.venv\Scripts\ruff.exe format --check .
.\.venv\Scripts\pytest.exe -v                 # 46 mocked/unit/API tests (skips @pytest.mark.live)
.\.venv\Scripts\pytest.exe -v -m live         # Opt-in live ORS pytest smoke test
.\.venv\Scripts\python.exe scripts\smoke_live.py  # Live 4-route + verify_plan + quality report
```

### ORS Endpoint & Quota Note
The legacy `api.openrouteservice.org` hostname is deprecated; this project uses `https://api.heigit.org` (`/openrouteservice/v2/directions/driving-car` and `/pelias/v1/search`, and automatically rewrites legacy `api.openrouteservice.org` URLs). HeiGIT free-tier quotas are **`2,000` directions/day** and **`3,000` geocodes/day**.

### Regenerate Geocoded Data (Optional; already committed in `data/`)
```powershell
.\.venv\Scripts\python.exe manage.py migrate
.\.venv\Scripts\python.exe manage.py load_stations
.\.venv\Scripts\python.exe manage.py load_places
.\.venv\Scripts\python.exe manage.py load_county_subdivisions
.\.venv\Scripts\python.exe manage.py geocode_stations --chunk-size 500
.\.venv\Scripts\python.exe manage.py import_geocoded
```
