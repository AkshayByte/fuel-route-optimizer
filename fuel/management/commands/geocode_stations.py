"""One-time offline batch geocoding of cleaned stations via US Census + Gazetteer fallback."""

import csv
import io
import math
import re
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import requests
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from fuel.models import CountySubdivision, GeocodeQuality, Place
from fuel.services.normalization import (
    haversine_miles,
    normalize_place_name,
    normalize_subdivision_name,
)

CENSUS_BATCH_URL = "https://geocoding.geo.census.gov/geocoder/locations/addressbatch"
CENSUS_BENCHMARK = "Public_AR_Current"
CENSUS_CHUNK_SIZE = 1000
CENSUS_TIMEOUT_SECONDS = 120
CENSUS_MAX_RETRIES = 4
CENSUS_BACKOFF_BASE_SECONDS = 2.0

EXACT_MAX_CENTROID_MILES = 40.0
NON_EXACT_MAX_CENTROID_MILES = 15.0

GEOCODED_FIELDNAMES = [
    "opis_id",
    "name",
    "address",
    "city",
    "state",
    "price",
    "lat",
    "lng",
    "geocode_quality",
    "uncertainty_miles",
]

_STATE_IN_MATCH_RE = re.compile(r",\s*([A-Z]{2})(?:\s*,|\s+\d{5}(?:-\d{4})?\b|\s*$)")


@dataclass(frozen=True)
class CleanStationInput:
    """Cleaned station input row read from stations_clean.csv."""

    opis_id: int
    name: str
    address: str
    city: str
    state: str
    price: str


@dataclass(frozen=True)
class CensusMatchResult:
    """Parsed outcome for one station from the Census batch geocoder response."""

    status: str  # "Match" | "No_Match" | "Tie"
    match_type: str = ""  # "Exact" | "Non_Exact"
    matched_address: str = ""
    lat: float | None = None
    lng: float | None = None


@dataclass
class GeocodeStationsStats:
    """Summary counts and diagnostics produced by geocode_stations."""

    total: int = 0
    resumed_skipped: int = 0
    exact: int = 0
    city_centroid: int = 0
    failed: int = 0
    downgrade_state_mismatch: int = 0
    downgrade_distance_exact: int = 0
    downgrade_distance_non_exact: int = 0
    unmatched_cities: Counter[tuple[str, str]] = field(default_factory=Counter)
    failed_cities: Counter[tuple[str, str]] = field(default_factory=Counter)


def extract_matched_state(matched_address: str) -> str | None:
    """Extract 2-letter US state code from Census matched address string."""
    matches = _STATE_IN_MATCH_RE.findall(matched_address.upper())
    return matches[-1] if matches else None


def build_census_batch_csv(stations: list[CleanStationInput]) -> str:
    """Build headerless CSV payload (id, street, city, state, zip) for Census batch upload."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    for station in stations:
        writer.writerow([station.opis_id, station.address, station.city, station.state, ""])
    return buf.getvalue()


def parse_census_batch_response(response_text: str) -> dict[int, CensusMatchResult]:
    """Parse Census batch response CSV (Match=8 cols with lng,lat; No_Match/Tie=3 cols)."""
    results: dict[int, CensusMatchResult] = {}
    reader = csv.reader(io.StringIO(response_text))
    for row in reader:
        if not row:
            continue
        try:
            opis_id = int(row[0].strip())
        except ValueError:
            continue

        status = row[2].strip() if len(row) > 2 else "No_Match"
        if status == "Match" and len(row) >= 6:
            match_type = row[3].strip()
            matched_address = row[4].strip()
            coords_raw = row[5].strip()
            try:
                lng_str, lat_str = coords_raw.split(",", maxsplit=1)
                lng = float(lng_str.strip())
                lat = float(lat_str.strip())
            except ValueError:
                results[opis_id] = CensusMatchResult(status="No_Match")
                continue
            results[opis_id] = CensusMatchResult(
                status="Match",
                match_type=match_type,
                matched_address=matched_address,
                lat=lat,
                lng=lng,
            )
        elif status in {"No_Match", "Tie"}:
            results[opis_id] = CensusMatchResult(status=status)
        else:
            results[opis_id] = CensusMatchResult(status="No_Match")
    return results


def post_census_batch_with_retry(
    csv_payload: str,
    *,
    timeout: int = CENSUS_TIMEOUT_SECONDS,
    max_retries: int = CENSUS_MAX_RETRIES,
    backoff_base: float = CENSUS_BACKOFF_BASE_SECONDS,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> str:
    """Submit a batch CSV chunk to the US Census geocoder with exponential backoff retries."""
    last_error: Exception | None = None
    for attempt in range(max_retries):
        try:
            response = requests.post(
                CENSUS_BATCH_URL,
                data={"benchmark": CENSUS_BENCHMARK},
                files={"addressFile": ("batch.csv", csv_payload.encode("utf-8"), "text/csv")},
                timeout=timeout,
            )
            if response.status_code == 200:
                return response.text
            if response.status_code >= 500 or response.status_code == 429:
                last_error = RuntimeError(
                    f"Census geocoder returned HTTP {response.status_code}: {response.text[:200]}"
                )
            else:
                response.raise_for_status()
        except requests.RequestException as exc:
            last_error = exc

        if attempt < max_retries - 1:
            sleep_fn(backoff_base * (2**attempt))

    raise RuntimeError(f"Census batch geocoding failed after {max_retries} attempts: {last_error}")


def _centroid_uncertainty_miles(aland_sqmi: float) -> float:
    """Compute effective radius uncertainty for a city centroid, capped by settings."""
    radius = math.sqrt(max(aland_sqmi, 0.0) / math.pi)
    return min(radius, float(settings.CENTROID_UNCERTAINTY_CAP_MILES))


CentroidTuple = tuple[float, float, float]


def _build_place_index() -> tuple[
    dict[tuple[str, str], CentroidTuple],
    dict[tuple[str, str], CentroidTuple],
]:
    centroids: dict[tuple[str, str], CentroidTuple] = {}
    nospace: dict[tuple[str, str], CentroidTuple] = {}
    for name, state, lat, lng, aland_sqmi in Place.objects.values_list(
        "name", "state", "lat", "lng", "aland_sqmi"
    ):
        val = (lat, lng, aland_sqmi)
        centroids[(name, state)] = val
        ns_key = (name.replace(" ", ""), state)
        if ns_key not in nospace or aland_sqmi > nospace[ns_key][2]:
            nospace[ns_key] = val
    return centroids, nospace


def _build_cousub_index() -> tuple[
    dict[tuple[str, str], CentroidTuple],
    dict[tuple[str, str], CentroidTuple | None],
]:
    centroids: dict[tuple[str, str], CentroidTuple] = {}
    nospace: dict[tuple[str, str], CentroidTuple | None] = {}
    for name, state, lat, lng, aland_sqmi in CountySubdivision.objects.filter(
        is_ambiguous=False
    ).values_list("name", "state", "lat", "lng", "aland_sqmi"):
        val = (lat, lng, aland_sqmi)
        centroids[(name, state)] = val
        ns_key = (name.replace(" ", ""), state)
        if ns_key in nospace:
            # Two distinct subdivisions collapse to the same spaceless key -> treat as ambiguous.
            nospace[ns_key] = None
        else:
            nospace[ns_key] = val
    return centroids, nospace


def _lookup_centroid(
    city: str,
    state: str,
    place_centroids: dict[tuple[str, str], CentroidTuple],
    place_nospace: dict[tuple[str, str], CentroidTuple],
    cousub_centroids: dict[tuple[str, str], CentroidTuple],
    cousub_nospace: dict[tuple[str, str], CentroidTuple | None],
) -> tuple[CentroidTuple | None, CentroidTuple | None]:
    """Return (place_centroid, fallback_centroid) via Place -> unambiguous MCD."""
    norm_place = normalize_place_name(city)
    place_hit = place_centroids.get((norm_place, state))
    if place_hit is None:
        place_hit = place_nospace.get((norm_place.replace(" ", ""), state))
    if place_hit is not None:
        return place_hit, place_hit

    norm_sub = normalize_subdivision_name(city)
    sub_hit = cousub_centroids.get((norm_sub, state))
    if sub_hit is None:
        sub_hit = cousub_nospace.get((norm_sub.replace(" ", ""), state))
    return None, sub_hit


def _resolve_station(
    station: CleanStationInput,
    census_result: CensusMatchResult | None,
    place_centroids: dict[tuple[str, str], CentroidTuple],
    place_nospace: dict[tuple[str, str], CentroidTuple],
    cousub_centroids: dict[tuple[str, str], CentroidTuple],
    cousub_nospace: dict[tuple[str, str], CentroidTuple | None],
    stats: GeocodeStationsStats,
) -> dict[str, str]:
    """Apply Census result, state/distance sanity guards, and Place -> MCD centroid fallback."""
    place_centroid, fallback_centroid = _lookup_centroid(
        station.city,
        station.state,
        place_centroids,
        place_nospace,
        cousub_centroids,
        cousub_nospace,
    )

    def fallback_row() -> dict[str, str]:
        if fallback_centroid is not None:
            uncertainty = _centroid_uncertainty_miles(fallback_centroid[2])
            return {
                "opis_id": str(station.opis_id),
                "name": station.name,
                "address": station.address,
                "city": station.city,
                "state": station.state,
                "price": station.price,
                "lat": f"{fallback_centroid[0]:.6f}",
                "lng": f"{fallback_centroid[1]:.6f}",
                "geocode_quality": GeocodeQuality.CITY_CENTROID,
                "uncertainty_miles": f"{uncertainty:.4f}",
            }
        return {
            "opis_id": str(station.opis_id),
            "name": station.name,
            "address": station.address,
            "city": station.city,
            "state": station.state,
            "price": station.price,
            "lat": "",
            "lng": "",
            "geocode_quality": GeocodeQuality.FAILED,
            "uncertainty_miles": "",
        }

    if (
        census_result is None
        or census_result.status != "Match"
        or census_result.lat is None
        or census_result.lng is None
    ):
        stats.unmatched_cities[(station.city, station.state)] += 1
        return fallback_row()

    matched_state = extract_matched_state(census_result.matched_address)
    if matched_state != station.state:
        stats.downgrade_state_mismatch += 1
        return fallback_row()

    if place_centroid is not None:
        dist_miles = haversine_miles(
            census_result.lat, census_result.lng, place_centroid[0], place_centroid[1]
        )
        is_exact = census_result.match_type == "Exact"
        threshold = EXACT_MAX_CENTROID_MILES if is_exact else NON_EXACT_MAX_CENTROID_MILES
        if dist_miles > threshold:
            if is_exact:
                stats.downgrade_distance_exact += 1
            else:
                stats.downgrade_distance_non_exact += 1
            return fallback_row()

    return {
        "opis_id": str(station.opis_id),
        "name": station.name,
        "address": station.address,
        "city": station.city,
        "state": station.state,
        "price": station.price,
        "lat": f"{census_result.lat:.6f}",
        "lng": f"{census_result.lng:.6f}",
        "geocode_quality": GeocodeQuality.EXACT,
        "uncertainty_miles": f"{float(settings.EXACT_UNCERTAINTY_MILES):.4f}",
    }


def _load_clean_stations(input_path: Path) -> list[CleanStationInput]:
    if not input_path.exists():
        raise FileNotFoundError(f"Cleaned stations CSV not found: {input_path}")

    stations: list[CleanStationInput] = []
    with input_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            stations.append(
                CleanStationInput(
                    opis_id=int(row["opis_id"].strip()),
                    name=row["name"].strip(),
                    address=row["address"].strip(),
                    city=row["city"].strip(),
                    state=row["state"].strip().upper(),
                    price=row["price"].strip(),
                )
            )
    return stations


def _load_existing_ids(output_path: Path) -> set[int]:
    if not output_path.exists() or output_path.stat().st_size == 0:
        return set()
    done_ids: set[int] = set()
    with output_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            raw_id = (row.get("opis_id") or "").strip()
            if raw_id:
                done_ids.add(int(raw_id))
    return done_ids


def _count_output_qualities(output_path: Path, stats: GeocodeStationsStats) -> None:
    stats.total = 0
    stats.exact = 0
    stats.city_centroid = 0
    stats.failed = 0
    stats.failed_cities.clear()
    with output_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            stats.total += 1
            quality = (row.get("geocode_quality") or "").strip()
            if quality == GeocodeQuality.EXACT:
                stats.exact += 1
            elif quality == GeocodeQuality.CITY_CENTROID:
                stats.city_centroid += 1
            else:
                stats.failed += 1
                stats.failed_cities[
                    (row.get("city", "").strip(), row.get("state", "").strip())
                ] += 1


def _load_reused_exact(output_path: Path) -> dict[int, tuple[float, float]]:
    if not output_path.exists():
        raise FileNotFoundError(
            f"Cannot reuse Census results: output CSV does not exist at {output_path}"
        )
    exact_by_id: dict[int, tuple[float, float]] = {}
    with output_path.open("r", encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            if (row.get("geocode_quality") or "").strip() == GeocodeQuality.EXACT:
                exact_by_id[int(row["opis_id"].strip())] = (
                    float(row["lat"]),
                    float(row["lng"]),
                )
    return exact_by_id


def geocode_stations_csv(
    input_path: Path,
    output_path: Path,
    *,
    chunk_size: int = CENSUS_CHUNK_SIZE,
    reuse_census: bool = False,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> GeocodeStationsStats:
    """Batch-geocode cleaned stations with Census API + Place/MCD fallback, resumable by ID."""
    stations = _load_clean_stations(input_path)
    place_centroids, place_nospace = _build_place_index()
    cousub_centroids, cousub_nospace = _build_cousub_index()

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if reuse_census:
        reused_exact = _load_reused_exact(output_path)
        stats = GeocodeStationsStats(resumed_skipped=len(reused_exact))
        resolved_rows: list[dict[str, str]] = []
        for station in stations:
            coords = reused_exact.get(station.opis_id)
            if coords is not None:
                resolved_rows.append(
                    {
                        "opis_id": str(station.opis_id),
                        "name": station.name,
                        "address": station.address,
                        "city": station.city,
                        "state": station.state,
                        "price": station.price,
                        "lat": f"{coords[0]:.6f}",
                        "lng": f"{coords[1]:.6f}",
                        "geocode_quality": GeocodeQuality.EXACT,
                        "uncertainty_miles": f"{float(settings.EXACT_UNCERTAINTY_MILES):.4f}",
                    }
                )
            else:
                resolved_rows.append(
                    _resolve_station(
                        station,
                        None,
                        place_centroids,
                        place_nospace,
                        cousub_centroids,
                        cousub_nospace,
                        stats,
                    )
                )
        with output_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=GEOCODED_FIELDNAMES)
            writer.writeheader()
            writer.writerows(resolved_rows)
        _count_output_qualities(output_path, stats)
        return stats

    done_ids = _load_existing_ids(output_path)
    if not output_path.exists() or output_path.stat().st_size == 0:
        with output_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=GEOCODED_FIELDNAMES)
            writer.writeheader()

    stats = GeocodeStationsStats(resumed_skipped=len(done_ids))
    pending = [station for station in stations if station.opis_id not in done_ids]

    for start in range(0, len(pending), chunk_size):
        chunk = pending[start : start + chunk_size]
        payload = build_census_batch_csv(chunk)
        response_text = post_census_batch_with_retry(payload, sleep_fn=sleep_fn)
        parsed = parse_census_batch_response(response_text)

        resolved_rows = [
            _resolve_station(
                station,
                parsed.get(station.opis_id),
                place_centroids,
                place_nospace,
                cousub_centroids,
                cousub_nospace,
                stats,
            )
            for station in chunk
        ]
        with output_path.open("a", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=GEOCODED_FIELDNAMES)
            writer.writerows(resolved_rows)
            handle.flush()

    _count_output_qualities(output_path, stats)
    return stats


class Command(BaseCommand):
    """Management command to geocode cleaned stations into data/stations_geocoded.csv."""

    help = "Batch-geocode stations_clean.csv via Census API + Place centroid fallback (resumable)."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--input",
            type=Path,
            default=Path(settings.DATA_DIR) / "stations_clean.csv",
            help="Path to cleaned stations CSV.",
        )
        parser.add_argument(
            "--output",
            type=Path,
            default=Path(settings.DATA_DIR) / "stations_geocoded.csv",
            help="Output path for geocoded stations CSV.",
        )
        parser.add_argument(
            "--chunk-size",
            type=int,
            default=CENSUS_CHUNK_SIZE,
            help="Maximum rows per Census batch request (default 1000).",
        )
        parser.add_argument(
            "--reuse-census",
            action="store_true",
            help="Reuse existing exact Census coordinates in output CSV and re-run fallback only.",
        )

    def handle(self, *args, **options) -> None:
        input_path: Path = options["input"]
        output_path: Path = options["output"]
        chunk_size: int = options["chunk_size"]
        reuse_census: bool = options["reuse_census"]

        if not 1 <= chunk_size <= CENSUS_CHUNK_SIZE:
            raise CommandError(f"--chunk-size must be between 1 and {CENSUS_CHUNK_SIZE}")

        try:
            stats = geocode_stations_csv(
                input_path,
                output_path,
                chunk_size=chunk_size,
                reuse_census=reuse_census,
            )
        except (FileNotFoundError, RuntimeError) as exc:
            raise CommandError(str(exc)) from exc

        lines = [
            f"Total stations in output:   {stats.total}",
            f"Resumed (already done):     {stats.resumed_skipped}",
            f"Quality exact:              {stats.exact}",
            f"Quality city_centroid:      {stats.city_centroid}",
            f"Quality failed:             {stats.failed}",
            "Guard downgrades:",
            f"  - state_mismatch:         {stats.downgrade_state_mismatch}",
            f"  - distance_exact (>40mi): {stats.downgrade_distance_exact}",
            f"  - distance_non_exact (>15mi): {stats.downgrade_distance_non_exact}",
            "Top 20 Census-unmatched (city, state) pairs:",
        ]
        for (city, state), count in stats.unmatched_cities.most_common(20):
            lines.append(f"  - {city}, {state}: {count}")
        lines.append("Top 20 remaining failed (city, state) pairs:")
        for (city, state), count in stats.failed_cities.most_common(20):
            lines.append(f"  - {city}, {state}: {count}")
        lines.append(f"Wrote: {output_path}")
        self.stdout.write("\n".join(lines))
