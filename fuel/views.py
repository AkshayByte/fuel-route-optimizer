"""Thin API views, single-table exception mapping, X-Request-ID header, and Leaflet map view."""

import logging
import uuid
from typing import Any

from django.conf import settings
from django.http import HttpResponse
from rest_framework import status
from rest_framework.exceptions import Throttled, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView, exception_handler

from fuel.models import RouteCache
from fuel.serializers import RouteRequestSerializer
from fuel.services.geocoding import LocationNotFound, LocationOutsideUSA
from fuel.services.map import render_route_map_html
from fuel.services.optimizer import InfeasibleRoute
from fuel.services.route_planner import SameLocationError, is_cache_valid, plan_route
from fuel.services.routing import (
    NoRouteFound,
    OpenRouteServiceProvider,
    RoutingProvider,
    RoutingProviderError,
    RoutingTimeout,
)

logger = logging.getLogger("fuel")

_EXCEPTION_MAP: tuple[tuple[type[Exception], str, int], ...] = (
    (SameLocationError, "same_start_and_finish", status.HTTP_400_BAD_REQUEST),
    (LocationOutsideUSA, "location_outside_usa", status.HTTP_400_BAD_REQUEST),
    (LocationNotFound, "location_not_found", status.HTTP_400_BAD_REQUEST),
    (NoRouteFound, "no_route_found", status.HTTP_422_UNPROCESSABLE_ENTITY),
    (InfeasibleRoute, "infeasible_route", status.HTTP_422_UNPROCESSABLE_ENTITY),
    (RoutingTimeout, "routing_timeout", status.HTTP_504_GATEWAY_TIMEOUT),
    (RoutingProviderError, "routing_provider_error", status.HTTP_502_BAD_GATEWAY),
)


def get_routing_provider() -> RoutingProvider:
    """Return the configured RoutingProvider instance (overridable in tests)."""
    return OpenRouteServiceProvider()


def error_response(
    code: str,
    message: str,
    http_status: int,
    *,
    details: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> Response:
    """Build a consistent JSON error envelope with optional X-Request-ID header."""
    error_body: dict[str, Any] = {"code": code, "message": message}
    if details is not None:
        error_body["details"] = details
    resp = Response({"error": error_body}, status=http_status)
    if request_id:
        resp["X-Request-ID"] = request_id
    return resp


def custom_exception_handler(exc: Exception, context: dict[str, Any]) -> Response | None:
    """Map DRF exceptions (e.g., Throttled 429, ValidationError 400) to consistent JSON."""
    request = context.get("request")
    request_id = getattr(request, "request_id", None) or uuid.uuid4().hex[:12]

    response = exception_handler(exc, context)
    if response is None:
        logger.exception("request_id=%s unhandled DRF exception", request_id)
        return error_response(
            "internal_error",
            "An unexpected internal error occurred.",
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            request_id=request_id,
        )

    if isinstance(exc, Throttled):
        return error_response(
            "throttled",
            "Request was throttled. Please retry later.",
            status.HTTP_429_TOO_MANY_REQUESTS,
            details={"wait_seconds": exc.wait} if exc.wait is not None else None,
            request_id=request_id,
        )

    if isinstance(exc, ValidationError):
        return error_response(
            "invalid_input",
            "Invalid request parameters.",
            status.HTTP_400_BAD_REQUEST,
            details=response.data if isinstance(response.data, dict) else {"errors": response.data},
            request_id=request_id,
        )

    detail = response.data.get("detail") if isinstance(response.data, dict) else None
    return error_response(
        getattr(exc, "default_code", "request_error"),
        str(detail or "Request failed."),
        response.status_code,
        request_id=request_id,
    )


def _map_domain_exception(exc: Exception, request_id: str) -> Response:
    """Map domain exceptions via _EXCEPTION_MAP or fall back to safe HTTP 500."""
    for exc_type, code, http_status in _EXCEPTION_MAP:
        if isinstance(exc, exc_type):
            details: dict[str, Any] | None = None
            if isinstance(exc, InfeasibleRoute):
                range_mi = float(settings.VEHICLE_MAX_RANGE_MILES)
                details = {
                    "gap_start_mile": round(exc.mile, 2),
                    "range_miles": int(range_mi) if range_mi.is_integer() else round(range_mi, 2),
                }
            # Never expose internal provider/exception text on 5xx; log safely with request_id.
            if http_status >= 500:
                logger.error("request_id=%s %s: %s", request_id, code, exc)
                msg = (
                    "Upstream routing provider timed out."
                    if http_status == status.HTTP_504_GATEWAY_TIMEOUT
                    else "Upstream routing provider failed."
                )
            else:
                logger.warning("request_id=%s %s: %s", request_id, code, exc)
                msg = str(exc)
            return error_response(code, msg, http_status, details=details, request_id=request_id)

    logger.exception("request_id=%s unhandled internal error", request_id)
    return error_response(
        "internal_error",
        "An unexpected internal error occurred.",
        status.HTTP_500_INTERNAL_SERVER_ERROR,
        request_id=request_id,
    )


class RouteOptimizeView(APIView):
    """Thin API endpoint validating input, invoking plan_route, and mapping exceptions."""

    def initial(self, request: Request, *args: Any, **kwargs: Any) -> None:
        request.request_id = uuid.uuid4().hex[:12]  # type: ignore[attr-defined]
        super().initial(request, *args, **kwargs)

    def post(self, request: Request) -> Response:
        return self._handle_route(request, request.data)

    def get(self, request: Request) -> Response:
        return self._handle_route(request, request.query_params)

    def _handle_route(self, request: Request, raw_data: Any) -> Response:
        request_id: str = getattr(request, "request_id", None) or uuid.uuid4().hex[:12]

        serializer = RouteRequestSerializer(data=raw_data)
        if not serializer.is_valid():
            return error_response(
                "invalid_input",
                "Invalid route request parameters.",
                status.HTTP_400_BAD_REQUEST,
                details=serializer.errors,
                request_id=request_id,
            )

        data = serializer.validated_data
        start_input: str = data["start"]
        finish_input: str = data["finish"]
        initial_fuel_miles: float = data.get(
            "initial_fuel_miles", float(settings.INITIAL_FUEL_MILES)
        )

        try:
            result = plan_route(
                start_input=start_input,
                finish_input=finish_input,
                initial_fuel_miles=initial_fuel_miles,
                provider=get_routing_provider(),
            )
        except Exception as exc:  # noqa: BLE001 - intentional catch-all mapping to 500 JSON
            return _map_domain_exception(exc, request_id)

        logger.info(
            "request_id=%s cached=%s elapsed_ms=%.2f provider_ms=%.2f compute_ms=%.2f "
            "external_calls=%d stops=%d",
            request_id,
            result.cached,
            result.payload["meta"]["elapsed_ms"],
            result.provider_ms,
            result.compute_ms,
            result.external_calls,
            result.payload["totals"]["fuel_stops_count"],
        )
        resp = Response(result.payload, status=status.HTTP_200_OK)
        resp["X-Request-ID"] = request_id
        return resp


class RouteMapView(APIView):
    """Serve a self-contained Leaflet + OpenStreetMap HTML page for a cached route."""

    throttle_classes: list = []

    def get(self, request: Request, cache_key: str) -> Response | HttpResponse:
        request_id = uuid.uuid4().hex[:12]
        entry = RouteCache.objects.filter(key=cache_key).first()
        if entry is None or not is_cache_valid(entry):
            return error_response(
                "map_not_found",
                "Route map not found or expired.",
                status.HTTP_404_NOT_FOUND,
                request_id=request_id,
            )

        html = render_route_map_html(entry.payload)
        resp = HttpResponse(html, content_type="text/html; charset=utf-8")
        resp["X-Request-ID"] = request_id
        return resp
