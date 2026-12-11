"""Route planning orchestration service (geocoding -> routing -> corridor -> optimizer -> cache)."""

import copy
import hashlib
import time
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.utils import timezone

from fuel.models import GeocodeQuality, RouteCache
from fuel.services.corridor import CorridorStation, find_corridor_stations
from fuel.services.geocoding import ResolvedLocation, resolve_location
from fuel.services.map import (
    MAX_RESPONSE_POLYLINE_POINTS,
    build_route_geojson,
    downsample_route_points,
    points_to_geojson_line,
)
from fuel.services.normalization import normalize_whitespace
from fuel.services.optimizer import FuelStop, optimize_fuel_stops
from fuel.services.routing import RoutingProvider

ALGORITHM_VERSION = "v2"


class SameLocationError(Exception):
    """Raised when resolved start and finish locations are identical."""


@dataclass(frozen=True)
class PlannedRouteResult:
    """Result returned by ``plan_route`` for serialization and diagnostics."""

    payload: dict[str, Any]
    cache_key: str
    cached: bool
    external_calls: int
    provider_ms: float
    compute_ms: float
    corridor_stations_count: int = 0
    corridor_avg_price: Decimal | None = None


def build_cache_key(
    start: ResolvedLocation,
    finish: ResolvedLocation,
    initial_fuel_miles: float,
) -> str:
    """Compute deterministic SHA-256 cache key from rounded endpoints, start fuel, and version."""
    raw = (
        f"{start.lat:.3f},{start.lng:.3f}|"
        f"{finish.lat:.3f},{finish.lng:.3f}|"
        f"{initial_fuel_miles:.2f}|{ALGORITHM_VERSION}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def is_cache_valid(entry: RouteCache) -> bool:
    """Return True if a RouteCache entry is within ROUTE_CACHE_TTL_SECONDS."""
    ttl = timedelta(seconds=int(settings.ROUTE_CACHE_TTL_SECONDS))
    return (timezone.now() - entry.created_at) <= ttl


def _serialize_location(raw_input: str, resolved: ResolvedLocation) -> dict[str, Any]:
    return {
        "input": raw_input,
        "label": resolved.label,
        "lat": round(resolved.lat, 6),
        "lng": round(resolved.lng, 6),
        "source": resolved.source,
    }


def _as_clean_number(value: float) -> int | float:
    return int(value) if value.is_integer() else round(value, 2)


def _build_notes(
    distance_miles: float,
    initial_fuel_miles: float,
    fuel_stops_payload: list[dict[str, Any]],
) -> list[str]:
    notes: list[str] = []
    if not fuel_stops_payload:
        notes.append(
            f"Route ({round(distance_miles):.0f} mi) is within the starting range "
            f"({_as_clean_number(initial_fuel_miles)} mi); no fuel purchase needed."
        )
        return notes

    centroid_stops = [
        stop
        for stop in fuel_stops_payload
        if stop["location_precision"] == GeocodeQuality.CITY_CENTROID
    ]
    if centroid_stops:
        max_unc = max(float(stop["uncertainty_miles"]) for stop in centroid_stops)
        notes.append(
            f"{len(centroid_stops)} of {len(fuel_stops_payload)} fuel stops use approximate "
            f"(city-centroid) locations; actual stations may be up to {max_unc:g} mi "
            "from the route."
        )
    return notes


def plan_route(
    start_input: str,
    finish_input: str,
    initial_fuel_miles: float,
    provider: RoutingProvider,
) -> PlannedRouteResult:
    """Orchestrate location resolution, caching, directions, corridor search, and optimization."""
    t_start = time.perf_counter()

    if (
        normalize_whitespace(start_input).casefold()
        == normalize_whitespace(finish_input).casefold()
    ):
        raise SameLocationError("Start and finish locations must be different.")

    provider_ms = 0.0
    t_geo = time.perf_counter()
    start_loc = resolve_location(start_input, provider=provider)
    finish_loc = resolve_location(finish_input, provider=provider)
    if start_loc.external_calls or finish_loc.external_calls:
        provider_ms += (time.perf_counter() - t_geo) * 1000.0

    if abs(start_loc.lat - finish_loc.lat) < 1e-5 and abs(start_loc.lng - finish_loc.lng) < 1e-5:
        raise SameLocationError("Resolved start and finish coordinates are identical.")

    geocode_calls = start_loc.external_calls + finish_loc.external_calls
    cache_key = build_cache_key(start_loc, finish_loc, initial_fuel_miles)

    cached_entry = RouteCache.objects.filter(key=cache_key).first()
    if cached_entry is not None and is_cache_valid(cached_entry):
        payload = copy.deepcopy(cached_entry.payload)
        payload["start"]["input"] = start_input
        payload["finish"]["input"] = finish_input

        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        compute_ms = max(0.0, elapsed_ms - provider_ms)
        payload["meta"] = {
            "external_calls": geocode_calls,
            "cached": True,
            "elapsed_ms": round(elapsed_ms, 2),
            "provider_ms": round(provider_ms, 2),
            "compute_ms": round(compute_ms, 2),
        }
        return PlannedRouteResult(
            payload=payload,
            cache_key=cache_key,
            cached=True,
            external_calls=geocode_calls,
            provider_ms=provider_ms,
            compute_ms=compute_ms,
        )

    t_dir = time.perf_counter()
    route_result = provider.get_route(
        (start_loc.lat, start_loc.lng),
        (finish_loc.lat, finish_loc.lng),
    )
    provider_ms += (time.perf_counter() - t_dir) * 1000.0

    corridor_matches = find_corridor_stations(
        route_result.points,
        route_result.distance_miles,
    )
    corridor_by_id: dict[int, CorridorStation] = {
        station.station_id: station for station in corridor_matches
    }
    corridor_avg_price = (
        sum((s.price for s in corridor_matches), Decimal("0")) / Decimal(len(corridor_matches))
        if corridor_matches
        else None
    )

    stops_input = [
        FuelStop(station_id=s.station_id, mile=s.mile, price=s.price) for s in corridor_matches
    ]

    range_miles = float(settings.VEHICLE_MAX_RANGE_MILES)
    mpg = float(settings.VEHICLE_MPG)
    opt_result = optimize_fuel_stops(
        stops_input,
        total_miles=route_result.distance_miles,
        range_mi=range_miles,
        mpg=mpg,
        start_fuel_mi=initial_fuel_miles,
    )

    start_payload = _serialize_location(start_input, start_loc)
    finish_payload = _serialize_location(finish_input, finish_loc)

    fuel_stops_payload: list[dict[str, Any]] = []
    for order_idx, purchase in enumerate(opt_result.purchases, start=1):
        station_meta = corridor_by_id[purchase.station_id]
        fuel_stops_payload.append(
            {
                "order": order_idx,
                "station": {
                    "id": station_meta.station_id,
                    "name": station_meta.name,
                    "address": station_meta.address,
                    "city": station_meta.city,
                    "state": station_meta.state,
                    "lat": round(station_meta.lat, 6),
                    "lng": round(station_meta.lng, 6),
                },
                "mile_marker": round(purchase.mile, 2),
                "offset_miles": round(station_meta.offset_miles, 2),
                "location_precision": station_meta.location_precision,
                "uncertainty_miles": round(station_meta.uncertainty_miles, 2),
                "price_per_gallon": f"{purchase.price:.3f}",
                "gallons_purchased": round(float(purchase.gallons), 3),
                "cost": f"{purchase.cost:.2f}",
            }
        )

    downsampled = downsample_route_points(route_result.points, MAX_RESPONSE_POLYLINE_POINTS)
    line_geometry = points_to_geojson_line(downsampled)
    geojson = build_route_geojson(start_payload, finish_payload, fuel_stops_payload)
    notes = _build_notes(route_result.distance_miles, initial_fuel_miles, fuel_stops_payload)

    total_gallons_consumed = round(route_result.distance_miles / mpg, 2)
    total_gallons_purchased = round(float(opt_result.total_gallons_purchased), 3)

    payload: dict[str, Any] = {
        "start": start_payload,
        "finish": finish_payload,
        "route": {
            "distance_miles": round(route_result.distance_miles, 2),
            "duration_minutes": round(route_result.duration_minutes, 2),
            "geometry": line_geometry,
        },
        "fuel_stops": fuel_stops_payload,
        "totals": {
            "total_fuel_cost": f"{opt_result.total_cost:.2f}",
            "total_gallons_purchased": total_gallons_purchased,
            "total_gallons_consumed": total_gallons_consumed,
            "fuel_stops_count": len(fuel_stops_payload),
        },
        "notes": notes,
        "map_url": f"/api/route/map/{cache_key}/",
        "geojson": geojson,
        "assumptions": {
            "range_miles": _as_clean_number(range_miles),
            "mpg": _as_clean_number(mpg),
            "initial_fuel_miles": _as_clean_number(initial_fuel_miles),
            "initial_fuel_is_free": True,
            "arrives_with_empty_tank": True,
            "corridor_miles": _as_clean_number(float(settings.CORRIDOR_MILES)),
            "centroid_precision_note": (
                "Exact Census street matches have 0.50 mi uncertainty; highway/unmatched "
                "stations use Census Gazetteer place or unambiguous county-subdivision "
                "centroids with radius uncertainty min(sqrt(aland_sqmi/pi), 12) mi. "
                "City, ST and lat,lng inputs resolve offline; free-form queries invoke 1 "
                "external geocode call even on route cache hits."
            ),
        },
    }

    RouteCache.objects.update_or_create(
        key=cache_key,
        defaults={"payload": copy.deepcopy(payload), "created_at": timezone.now()},
    )

    external_calls = geocode_calls + 1
    elapsed_ms = (time.perf_counter() - t_start) * 1000.0
    compute_ms = max(0.0, elapsed_ms - provider_ms)
    payload["meta"] = {
        "external_calls": external_calls,
        "cached": False,
        "elapsed_ms": round(elapsed_ms, 2),
        "provider_ms": round(provider_ms, 2),
        "compute_ms": round(compute_ms, 2),
    }

    return PlannedRouteResult(
        payload=payload,
        cache_key=cache_key,
        cached=False,
        external_calls=external_calls,
        provider_ms=provider_ms,
        compute_ms=compute_ms,
        corridor_stations_count=len(corridor_matches),
        corridor_avg_price=corridor_avg_price,
    )
