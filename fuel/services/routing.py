"""Routing provider interface and OpenRouteService (HeiGIT) HTTP client."""

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

import numpy as np
import polyline
import requests
from django.conf import settings

METERS_PER_MILE = 1609.344
SECONDS_PER_MINUTE = 60.0
ORS_POLYLINE_PRECISION = 5
ORS_UNROUTABLE_ERROR_CODES = frozenset({2009, 2010})
ORS_SNAP_RADIUS_METERS = 5000
DEFAULT_RETRY_BACKOFF_SECONDS = 0.25


class RoutingProviderError(Exception):
    """Upstream routing or geocoding provider error (maps to HTTP 502)."""


class RoutingTimeout(Exception):
    """Upstream routing or geocoding provider timed out (maps to HTTP 504)."""


class NoRouteFound(Exception):
    """Provider could not compute a drivable route between the endpoints (maps to HTTP 422/400)."""


@dataclass(frozen=True)
class RouteResult:
    """Decoded route geometry and summary metrics from the routing provider."""

    points: np.ndarray  # shape (n, 2), columns (lat, lng), dtype float64
    distance_miles: float
    duration_minutes: float


@dataclass(frozen=True)
class GeocodedPlace:
    """Single geocoded location returned by the upstream Pelias search endpoint."""

    lat: float
    lng: float
    label: str
    country_code: str


class RoutingProvider(Protocol):
    """Protocol for routing and fallback location geocoding providers."""

    def get_route(self, start: tuple[float, float], finish: tuple[float, float]) -> RouteResult:
        """Compute driving route from start (lat, lng) to finish (lat, lng)."""
        ...

    def geocode_us(self, text: str) -> GeocodedPlace | None:
        """Geocode a free-form US location query, returning None if no matches exist."""
        ...


def _normalize_heigit_base_url(base_url: str) -> str:
    """Strip trailing slash and legacy /openrouteservice suffix to get the HeiGIT API root."""
    cleaned = base_url.rstrip("/")
    if cleaned.endswith("/openrouteservice"):
        return cleaned.removesuffix("/openrouteservice")
    return cleaned


def _extract_ors_error_code(response: requests.Response) -> int | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        return int(code) if isinstance(code, int) else None
    return None


class OpenRouteServiceProvider:
    """OpenRouteService / HeiGIT HTTP client with session reuse and single 5xx/timeout retry."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout_seconds: int | None = None,
        session: requests.Session | None = None,
        retry_backoff_seconds: float = DEFAULT_RETRY_BACKOFF_SECONDS,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self._api_key = settings.ORS_API_KEY if api_key is None else api_key
        raw_base = settings.ORS_BASE_URL if base_url is None else base_url
        self._base_root = _normalize_heigit_base_url(raw_base)
        self._timeout = (
            int(settings.ROUTING_TIMEOUT_SECONDS)
            if timeout_seconds is None
            else int(timeout_seconds)
        )
        self._session = session or requests.Session()
        self._retry_backoff = retry_backoff_seconds
        self._sleep = sleep_fn

    def _headers(self) -> dict[str, str]:
        if not self._api_key:
            raise RoutingProviderError("Routing provider API key is not configured.")
        return {
            "Authorization": self._api_key,
            "Content-Type": "application/json",
        }

    def _request_with_single_retry(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> requests.Response:
        """Execute an HTTP request, retrying ONCE on timeout, connection error, or 5xx."""
        headers = self._headers()
        for attempt in range(2):
            try:
                response = self._session.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=json_body,
                    params=params,
                    timeout=self._timeout,
                )
            except requests.Timeout as exc:
                if attempt == 0:
                    self._sleep(self._retry_backoff)
                    continue
                raise RoutingTimeout("Routing provider request timed out.") from exc
            except requests.RequestException as exc:
                if attempt == 0:
                    self._sleep(self._retry_backoff)
                    continue
                raise RoutingProviderError(
                    f"Routing provider connection failed: {type(exc).__name__}"
                ) from exc

            status = response.status_code
            if status == 200:
                return response

            if status >= 500:
                if attempt == 0:
                    self._sleep(self._retry_backoff)
                    continue
                raise RoutingProviderError(f"Routing provider returned HTTP {status}.")

            # Never retry 4xx errors; classify cleanly without leaking credentials.
            if status in (401, 403):
                raise RoutingProviderError("Routing provider rejected authentication credentials.")
            if status == 429:
                raise RoutingProviderError("Routing provider rate limit exceeded.")
            if status in (400, 404):
                error_code = _extract_ors_error_code(response)
                if status == 404 or error_code in ORS_UNROUTABLE_ERROR_CODES:
                    raise NoRouteFound("No drivable route found between the specified locations.")
                raise NoRouteFound(f"Routing provider rejected request (HTTP {status}).")

            raise RoutingProviderError(f"Routing provider returned unexpected HTTP {status}.")

        raise RoutingProviderError("Routing provider request failed.")

    def get_route(self, start: tuple[float, float], finish: tuple[float, float]) -> RouteResult:
        """Request driving-car directions from ORS (sending lng,lat) and decode polyline."""
        url = f"{self._base_root}/openrouteservice/v2/directions/driving-car"
        payload = {
            "coordinates": [
                [start[1], start[0]],
                [finish[1], finish[0]],
            ],
            "preference": "fastest",
            "geometry_simplify": True,
            "radiuses": [ORS_SNAP_RADIUS_METERS, ORS_SNAP_RADIUS_METERS],
        }
        response = self._request_with_single_retry("POST", url, json_body=payload)
        try:
            body = response.json()
        except ValueError as exc:
            raise RoutingProviderError("Routing provider returned invalid JSON.") from exc

        routes = body.get("routes")
        if not isinstance(routes, list) or not routes:
            raise NoRouteFound("Routing provider returned no routes.")

        route = routes[0]
        summary = route.get("summary") or {}
        geometry = route.get("geometry")
        if not isinstance(geometry, str) or not geometry:
            raise RoutingProviderError(
                "Routing provider response missing encoded polyline geometry."
            )

        decoded = polyline.decode(geometry, precision=ORS_POLYLINE_PRECISION)
        if len(decoded) < 2:
            raise NoRouteFound("Routing provider returned a degenerate route geometry.")

        points = np.asarray(decoded, dtype=np.float64)
        distance_meters = float(summary.get("distance", 0.0))
        duration_seconds = float(summary.get("duration", 0.0))
        return RouteResult(
            points=points,
            distance_miles=distance_meters / METERS_PER_MILE,
            duration_minutes=duration_seconds / SECONDS_PER_MINUTE,
        )

    def geocode_us(self, text: str) -> GeocodedPlace | None:
        """Query HeiGIT Pelias geocoder restricted to USA street/venue/locality layers."""
        url = f"{self._base_root}/pelias/v1/search"
        params = {
            "text": text,
            "boundary.country": "USA",
            "layers": "address,street,venue,locality",
            "size": 1,
        }
        response = self._request_with_single_retry("GET", url, params=params)
        try:
            body = response.json()
        except ValueError as exc:
            raise RoutingProviderError("Geocoding provider returned invalid JSON.") from exc

        features = body.get("features")
        if not isinstance(features, list) or not features:
            return None

        feature = features[0]
        coords = (feature.get("geometry") or {}).get("coordinates")
        if not isinstance(coords, list) or len(coords) < 2:
            return None

        props = feature.get("properties") or {}
        lng, lat = float(coords[0]), float(coords[1])
        label = str(props.get("label") or text)
        country_code = str(props.get("country_a") or "").upper()
        return GeocodedPlace(lat=lat, lng=lng, label=label, country_code=country_code)
