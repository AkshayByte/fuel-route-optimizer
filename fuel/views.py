"""API views, caching, throttling error envelope, and Leaflet map endpoint."""

import hashlib
import logging
import time
import uuid
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView, exception_handler

from fuel.models import RouteCache
from fuel.serializers import RouteRequestSerializer
from fuel.services.corridor import CorridorStation, find_corridor_stations
from fuel.services.geocoding import (
    LocationNotFound,
    LocationOutsideUSA,
    ResolvedLocation,
    resolve_location,
)
from fuel.services.map import (
    MAX_RESPONSE_POLYLINE_POINTS,
    build_route_geojson,
    downsample_route_points,
    points_to_geojson_line,
    render_route_map_html,
)
from fuel.services.normalization import normalize_whitespace
from fuel.services.optimizer import FuelStop, InfeasibleRoute, optimize_fuel_stops
from fuel.services.routing import (
    NoRouteFound,
    OpenRouteServiceProvider,
    RoutingProvider,
    RoutingProviderError,
    RoutingTimeout,
)

logger = logging.getLogger("fuel")

ALGORITHM_VERSION = "v1"


def get_routing_provider() -> RoutingProvider:
    """Return the configured RoutingProvider instance (overridable in tests)."""
    return OpenRouteServiceProvider()


def error_response(
    code: str,
    message: str,
    http_status: int,
    *,
    details: dict[str, Any] | None = None,
) -> Response:
    """Build a consistent JSON error envelope."""
    error_body: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error_body["details"] = details
    return Response({"error": error_body}, status=http_status)


def custom_exception_handler(exc: Exception, context: dict[str, Any]) -> Response | None:
    """Map DRF exceptions (e.g., Throttled 429, ValidationError 400) to consistent JSON."""
    response = exception_handler(exc, context)
    if response is None:
        return None

    if isinstance(exc, Throttled):
        return error_response(
            "throttled",
            "Request was throttled. Please retry later.",
            status.HTTP_429_TOO_MANY_REQUESTS,
            details={"wait_seconds": exc.wait} if exc.wait is not None else None,
        )

    if isinstance(exc, ValidationError):
        return error_response(
            "invalid_input",
            "Invalid request parameters.",
            status.HTTP_400_BAD_REQUEST,
            details=response.data if isinstance(response.data, dict) else {"errors": response.data},
        )

    detail = response.data.get("detail") if isinstance(response.data, dict) else None
    return error_response(
        getattr(exc, "default_code", "request_error"),
        str(detail or "Request failed."),
        response.status_code,
    )


def _build_cache_key(
    start: ResolvedLocation,
    finish: ResolvedLocation,
    initial_fuel_miles: float,
) -> str:
    raw = (
        f"{start.lat:.3f},{start.lng:.3f}|"
        f"{finish.lat:.3f},{finish.lng:.3f}|"
        f"{initial_fuel_miles:.2f}|{ALGORITHM_VERSION}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _is_cache_valid(entry: RouteCache) -> bool:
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


class RouteOptimizeView(APIView):
    """Compute optimal fuel stops along a USA driving route (POST JSON or GET query params)."""

    def post(self, request: Request) -> Response:
        return self._handle_route(request, request.data)

    def get(self, request: Request) -> Response:
        return self._handle_route(request, request.query_params)

    def _handle_route(self, request: Request, raw_data: Any) -> Response:
        t_start = time.perf_counter()
        request_id = uuid.uuid4().hex[:12]

        serializer = RouteRequestSerializer(data=raw_data)
        if not serializer.is_valid():
            return error_response(
                "invalid_input",
                "Invalid route request parameters.",
                status.HTTP_400_BAD_REQUEST,
                details=serializer.errors,
            )

        data = serializer.validated_data
        start_input: str = data["start"]
        finish_input: str = data["finish"]
        initial_fuel_miles: float = data.get(
            "initial_fuel_miles", float(settings.INITIAL_FUEL_MILES)
        )

        if (
            normalize_whitespace(start_input).casefold()
            == normalize_whitespace(finish_input).casefold()
        ):
            return error_response(
                "same_start_and_finish",
                "Start and finish locations must be different.",
                status.HTTP_400_BAD_REQUEST,
            )

        provider = get_routing_provider()
        provider_ms = 0.0

        try:
            t_geo = time.perf_counter()
            start_loc = resolve_location(start_input, provider=provider)
            finish_loc = resolve_location(finish_input, provider=provider)
            if start_loc.external_calls or finish_loc.external_calls:
                provider_ms += (time.perf_counter() - t_geo) * 1000.0
        except LocationOutsideUSA as exc:
            logger.warning("request_id=%s location_outside_usa: %s", request_id, exc)
            return error_response(
                "location_outside_usa",
                str(exc),
                status.HTTP_400_BAD_REQUEST,
            )
        except LocationNotFound as exc:
            logger.warning("request_id=%s location_not_found: %s", request_id, exc)
            return error_response(
                "location_not_found",
                str(exc),
                status.HTTP_400_BAD_REQUEST,
            )
        except RoutingTimeout:
            logger.error("request_id=%s geocode timeout", request_id)
            return error_response(
                "routing_timeout",
                "Upstream geocoding provider timed out.",
                status.HTTP_504_GATEWAY_TIMEOUT,
            )
        except RoutingProviderError as exc:
            logger.error("request_id=%s geocode provider error: %s", request_id, exc)
            return error_response(
                "routing_provider_error",
                "Upstream geocoding provider failed.",
                status.HTTP_502_BAD_GATEWAY,
            )

        if (
            abs(start_loc.lat - finish_loc.lat) < 1e-5
            and abs(start_loc.lng - finish_loc.lng) < 1e-5
        ):
            return error_response(
                "same_start_and_finish",
                "Resolved start and finish coordinates are identical.",
                status.HTTP_400_BAD_REQUEST,
            )

        geocode_calls = start_loc.external_calls + finish_loc.external_calls
        cache_key = _build_cache_key(start_loc, finish_loc, initial_fuel_miles)

        cached_entry = RouteCache.objects.filter(key=cache_key).first()
        if cached_entry is not None and _is_cache_valid(cached_entry):
            payload = dict(cached_entry.payload)
            elapsed_ms = (time.perf_counter() - t_start) * 1000.0
            payload["meta"] = {
                "external_calls": geocode_calls,
                "cached": True,
                "elapsed_ms": round(elapsed_ms, 2),
                "provider_ms": round(provider_ms, 2),
                "compute_ms": round(max(0.0, elapsed_ms - provider_ms), 2),
            }
            logger.info(
                "request_id=%s cached=True elapsed_ms=%.2f provider_ms=%.2f external_calls=%d",
                request_id,
                elapsed_ms,
                provider_ms,
                geocode_calls,
            )
            return Response(payload, status=status.HTTP_200_OK)

        try:
            t_dir = time.perf_counter()
            route_result = provider.get_route(
                (start_loc.lat, start_loc.lng),
                (finish_loc.lat, finish_loc.lng),
            )
            provider_ms += (time.perf_counter() - t_dir) * 1000.0
        except NoRouteFound as exc:
            logger.warning("request_id=%s no_route_found: %s", request_id, exc)
            return error_response(
                "no_route_found",
                str(exc),
                status.HTTP_422_UNPROCESSABLE_ENTITY,
            )
        except RoutingTimeout:
            logger.error("request_id=%s routing timeout", request_id)
            return error_response(
                "routing_timeout",
                "Upstream routing provider timed out.",
                status.HTTP_504_GATEWAY_TIMEOUT,
            )
        except RoutingProviderError as exc:
            logger.error("request_id=%s routing provider error: %s", request_id, exc)
            return error_response(
                "routing_provider_error",
                "Upstream routing provider failed.",
                status.HTTP_502_BAD_GATEWAY,
            )

        corridor_matches = find_corridor_stations(
            route_result.points,
            route_result.distance_miles,
        )
        corridor_by_id: dict[int, CorridorStation] = {
            station.station_id: station for station in corridor_matches
        }

        stops_input = [
            FuelStop(station_id=s.station_id, mile=s.mile, price=s.price) for s in corridor_matches
        ]

        range_miles = float(settings.VEHICLE_MAX_RANGE_MILES)
        mpg = float(settings.VEHICLE_MPG)
        try:
            opt_result = optimize_fuel_stops(
                stops_input,
                total_miles=route_result.distance_miles,
                range_mi=range_miles,
                mpg=mpg,
                start_fuel_mi=initial_fuel_miles,
            )
        except InfeasibleRoute as exc:
            logger.warning("request_id=%s infeasible_route at mile=%.2f", request_id, exc.mile)
            return error_response(
                "infeasible_route",
                str(exc),
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                details={
                    "gap_start_mile": round(exc.mile, 2),
                    "range_miles": _as_clean_number(range_miles),
                },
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
                    "gallons_purchased": round(float(purchase.gallons), 2),
                    "cost": f"{purchase.cost:.2f}",
                }
            )

        downsampled = downsample_route_points(route_result.points, MAX_RESPONSE_POLYLINE_POINTS)
        line_geometry = points_to_geojson_line(downsampled)
        geojson = build_route_geojson(
            start_payload, finish_payload, line_geometry, fuel_stops_payload
        )

        total_gallons_consumed = round(route_result.distance_miles / mpg, 2)
        total_gallons_purchased = round(float(opt_result.total_gallons_purchased), 2)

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
            defaults={"payload": payload, "created_at": timezone.now()},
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
        logger.info(
            "request_id=%s cached=False elapsed_ms=%.2f provider_ms=%.2f compute_ms=%.2f "
            "external_calls=%d stops=%d",
            request_id,
            elapsed_ms,
            provider_ms,
            compute_ms,
            external_calls,
            len(fuel_stops_payload),
        )
        return Response(payload, status=status.HTTP_200_OK)


class RouteMapView(APIView):
    """Serve a self-contained Leaflet + OpenStreetMap HTML page for a cached route."""

    throttle_classes: list = []

    def get(self, request: Request, cache_key: str) -> Response | HttpResponse:
        entry = RouteCache.objects.filter(key=cache_key).first()
        if entry is None or not _is_cache_valid(entry):
            return error_response(
                "map_not_found",
                "Route map not found or expired.",
                status.HTTP_404_NOT_FOUND,
            )

        html = render_route_map_html(entry.payload)
        return HttpResponse(html, content_type="text/html; charset=utf-8")
