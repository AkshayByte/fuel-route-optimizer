"""API integration tests for /api/route/ and /api/route/map/<key>/."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.throttling import AnonRateThrottle

from fuel.models import GeocodeQuality, Place, RouteCache, Station
from fuel.services.corridor import find_corridor_stations, invalidate_station_cache
from fuel.services.optimizer import FuelStop, optimize_fuel_stops
from fuel.services.routing import (
    GeocodedPlace,
    NoRouteFound,
    OpenRouteServiceProvider,
    RouteResult,
    RoutingProviderError,
    RoutingTimeout,
)
from fuel.services.verify import verify_plan


@pytest.fixture(autouse=True)
def _reset_caches_between_tests():
    invalidate_station_cache()
    cache.clear()
    yield
    invalidate_station_cache()
    cache.clear()


def _seed_dallas_to_seattle_world() -> tuple[np.ndarray, float]:
    """Create Dallas/Seattle Places and corridor stations along a ~2,100 mi synthetic route."""
    Place.objects.create(name="dallas", state="TX", lat=32.7935, lng=-96.7667, aland_sqmi=339.7)
    Place.objects.create(name="seattle", state="WA", lat=47.6205, lng=-122.3509, aland_sqmi=84.0)
    Place.objects.create(
        name="oklahoma city", state="OK", lat=35.4676, lng=-97.5164, aland_sqmi=606.0
    )
    Place.objects.create(name="denver", state="CO", lat=39.7392, lng=-104.9903, aland_sqmi=153.0)
    Place.objects.create(name="boise", state="ID", lat=43.6150, lng=-116.2023, aland_sqmi=84.0)

    # Synthetic 5-leg polyline (~2,100 mi) through Dallas, OKC, Denver, Boise, Seattle
    waypoints = [
        (32.7935, -96.7667),  # Dallas
        (35.4676, -97.5164),  # OKC
        (37.7500, -100.0200),  # Dodge City, KS
        (39.7392, -104.9903),  # Denver
        (42.5000, -110.5000),  # Kemmerer, WY
        (43.6150, -116.2023),  # Boise
        (46.0000, -119.5000),  # Kennewick, WA
        (47.6205, -122.3509),  # Seattle
    ]
    pts = np.asarray(waypoints, dtype=np.float64)

    Station.objects.create(
        opis_id=101,
        name="OKC Fuel",
        address="100 I-35",
        city="Oklahoma City",
        state="OK",
        price=Decimal("2.999"),
        lat=35.4676,
        lng=-97.5164,
        geocode_quality=GeocodeQuality.EXACT,
        uncertainty_miles=0.5,
    )
    Station.objects.create(
        opis_id=106,
        name="Dodge City Fuel",
        address="150 US-50",
        city="Dodge City",
        state="KS",
        price=Decimal("2.899"),
        lat=37.7500,
        lng=-100.0200,
        geocode_quality=GeocodeQuality.EXACT,
        uncertainty_miles=0.5,
    )
    Station.objects.create(
        opis_id=102,
        name="Denver Fuel",
        address="200 I-70",
        city="Denver",
        state="CO",
        price=Decimal("3.399"),
        lat=39.7392,
        lng=-104.9903,
        geocode_quality=GeocodeQuality.CITY_CENTROID,
        uncertainty_miles=6.98,
    )
    Station.objects.create(
        opis_id=103,
        name="Wyoming Stop",
        address="300 I-80",
        city="Kemmerer",
        state="WY",
        price=Decimal("3.199"),
        lat=42.5000,
        lng=-110.5000,
        geocode_quality=GeocodeQuality.EXACT,
        uncertainty_miles=0.5,
    )
    Station.objects.create(
        opis_id=104,
        name="Boise Fuel",
        address="400 I-84",
        city="Boise",
        state="ID",
        price=Decimal("3.099"),
        lat=43.6150,
        lng=-116.2023,
        geocode_quality=GeocodeQuality.EXACT,
        uncertainty_miles=0.5,
    )
    Station.objects.create(
        opis_id=105,
        name="Kennewick Fuel",
        address="500 I-82",
        city="Kennewick",
        state="WA",
        price=Decimal("3.499"),
        lat=46.0000,
        lng=-119.5000,
        geocode_quality=GeocodeQuality.EXACT,
        uncertainty_miles=0.5,
    )
    return pts, 2100.0


@pytest.mark.django_db
def test_post_route_dallas_to_seattle_and_cached_repeat() -> None:
    """POST City, ST makes 1 directions call, 0 geocode calls, and 0 calls on repeat."""
    pts, total_miles = _seed_dallas_to_seattle_world()
    mock_provider = MagicMock()
    mock_provider.get_route.return_value = RouteResult(
        points=pts,
        distance_miles=total_miles,
        duration_minutes=1950.0,
    )

    client = APIClient()
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        resp1 = client.post(
            "/api/route/",
            {"start": "Dallas, TX", "finish": "Seattle, WA"},
            format="json",
        )

    assert resp1.status_code == 200
    assert "X-Request-ID" in resp1
    body1 = resp1.json()
    verify_plan(body1, range_miles=500.0, mpg=10.0, initial_fuel_miles=500.0)
    assert mock_provider.get_route.call_count == 1
    assert mock_provider.geocode_us.call_count == 0

    assert body1["start"]["source"] == "gazetteer"
    assert body1["finish"]["source"] == "gazetteer"
    assert body1["route"]["distance_miles"] == 2100.0
    assert body1["route"]["geometry"]["type"] == "LineString"
    assert body1["geojson"]["type"] == "FeatureCollection"
    # geojson only carries Point features; route LineString lives once in route.geometry
    assert all(f["geometry"]["type"] == "Point" for f in body1["geojson"]["features"])
    assert body1["meta"]["external_calls"] == 1
    assert body1["meta"]["cached"] is False
    assert body1["assumptions"]["initial_fuel_is_free"] is True
    assert body1["assumptions"]["arrives_with_empty_tank"] is True
    assert any("approximate (city-centroid) locations" in note for note in body1["notes"])

    stops = body1["fuel_stops"]
    assert len(stops) >= 3
    # Mile markers strictly ascending and no gap > 500 miles
    miles = [0.0] + [s["mile_marker"] for s in stops] + [2100.0]
    for prev_m, next_m in zip(miles[:-1], miles[1:], strict=True):
        assert next_m >= prev_m
        assert (next_m - prev_m) <= 500.0 + 1e-6

    # Total fuel cost equals exact sum of per-stop cost strings
    stop_sum = sum(Decimal(s["cost"]) for s in stops)
    assert body1["totals"]["total_fuel_cost"] == f"{stop_sum:.2f}"
    assert body1["totals"]["fuel_stops_count"] == len(stops)

    # Map endpoint returns self-contained HTML containing embedded GeoJSON
    map_resp = client.get(body1["map_url"])
    assert map_resp.status_code == 200
    assert "text/html" in map_resp["Content-Type"]
    assert map_resp["Referrer-Policy"] == "strict-origin-when-cross-origin"
    html = map_resp.content.decode("utf-8")
    assert "ROUTE_GEOJSON" in html
    assert '"LineString"' in html
    assert "leaflet.min.js" in html

    # Repeat request with different casing/spacing -> 0 provider calls, cached=True, updated inputs
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        resp2 = client.post(
            "/api/route/",
            {"start": "dallas,tx", "finish": "seattle,wa"},
            format="json",
        )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert mock_provider.get_route.call_count == 1
    assert body2["meta"]["cached"] is True
    assert body2["meta"]["external_calls"] == 0
    assert body2["start"]["input"] == "dallas,tx"
    assert body2["finish"]["input"] == "seattle,wa"

    body1_no_meta = {
        k: v for k, v in body1.items() if k not in {"meta", "start", "finish", "geojson"}
    }
    body2_no_meta = {
        k: v for k, v in body2.items() if k not in {"meta", "start", "finish", "geojson"}
    }
    assert body1_no_meta == body2_no_meta


@pytest.mark.django_db
def test_get_variant_short_route_and_initial_fuel_variants() -> None:
    """Short route (<500 mi) needs 0 stops with full tank, and buys or 422s with 0 start fuel."""
    Place.objects.create(name="dallas", state="TX", lat=32.7935, lng=-96.7667, aland_sqmi=339.7)
    Place.objects.create(name="austin", state="TX", lat=30.2672, lng=-97.7431, aland_sqmi=319.9)
    Station.objects.create(
        opis_id=201,
        name="Waco Stop",
        address="100 I-35",
        city="Waco",
        state="TX",
        price=Decimal("2.899"),
        lat=31.5493,
        lng=-97.1467,
        geocode_quality=GeocodeQuality.EXACT,
        uncertainty_miles=0.5,
    )

    pts = np.asarray(
        [(32.7935, -96.7667), (31.5493, -97.1467), (30.2672, -97.7431)],
        dtype=np.float64,
    )
    mock_provider = MagicMock()
    mock_provider.get_route.return_value = RouteResult(
        points=pts, distance_miles=195.0, duration_minutes=180.0
    )

    client = APIClient()
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        resp_full = client.get("/api/route/", {"start": "Dallas, TX", "finish": "Austin, TX"})
    assert resp_full.status_code == 200
    body_full = resp_full.json()
    verify_plan(body_full, range_miles=500.0, mpg=10.0, initial_fuel_miles=500.0)
    assert body_full["fuel_stops"] == []
    assert body_full["totals"]["total_fuel_cost"] == "0.00"
    assert body_full["totals"]["total_gallons_consumed"] == 19.5
    assert body_full["notes"] == [
        "Route (195 mi) is within the starting range (500 mi); no fuel purchase needed."
    ]

    # With initial_fuel_miles=0 and first station at ~95 mi -> infeasible (422)
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        resp_zero_infeasible = client.post(
            "/api/route/",
            {"start": "Dallas, TX", "finish": "Austin, TX", "initial_fuel_miles": 0},
            format="json",
        )
    assert resp_zero_infeasible.status_code == 422
    assert resp_zero_infeasible.json()["error"]["code"] == "infeasible_route"

    # Put a station right at the start (mile ~0) -> initial_fuel_miles=0 succeeds and buys 19.5 gal
    Station.objects.create(
        opis_id=202,
        name="Dallas Start",
        address="10 I-35",
        city="Dallas",
        state="TX",
        price=Decimal("2.500"),
        lat=32.7935,
        lng=-96.7667,
        geocode_quality=GeocodeQuality.EXACT,
        uncertainty_miles=0.5,
    )
    invalidate_station_cache()
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        resp_zero_ok = client.post(
            "/api/route/",
            {"start": "Dallas, TX", "finish": "Austin, TX", "initial_fuel_miles": 0},
            format="json",
        )
    assert resp_zero_ok.status_code == 200
    body_zero = resp_zero_ok.json()
    verify_plan(body_zero, range_miles=500.0, mpg=10.0, initial_fuel_miles=0.0)
    assert len(body_zero["fuel_stops"]) == 1
    assert Decimal(body_zero["totals"]["total_fuel_cost"]) > Decimal("0.00")


@pytest.mark.django_db
def test_error_mapping_400_404_422_429_502_504() -> None:
    """Verify consistent error envelope across 400, 404, 422, 429, 502, and 504."""
    Place.objects.create(name="dallas", state="TX", lat=32.7935, lng=-96.7667, aland_sqmi=339.7)
    Place.objects.create(name="seattle", state="WA", lat=47.6205, lng=-122.3509, aland_sqmi=84.0)

    client = APIClient()

    # 400 missing field
    r_missing = client.post("/api/route/", {"start": "Dallas, TX"}, format="json")
    assert r_missing.status_code == 400
    assert r_missing.json()["error"]["code"] == "invalid_input"

    # 400 unknown city
    r_unknown = client.post(
        "/api/route/", {"start": "Atlantis, TX", "finish": "Seattle, WA"}, format="json"
    )
    assert r_unknown.status_code == 400
    assert r_unknown.json()["error"]["code"] == "location_not_found"

    # 400 outside-USA coordinates
    r_outside = client.post(
        "/api/route/", {"start": "48.8566, 2.3522", "finish": "Seattle, WA"}, format="json"
    )
    assert r_outside.status_code == 400
    assert r_outside.json()["error"]["code"] == "location_outside_usa"

    # 400 same start and finish
    r_same = client.post(
        "/api/route/", {"start": "Dallas, TX", "finish": "dallas, tx"}, format="json"
    )
    assert r_same.status_code == 400
    assert r_same.json()["error"]["code"] == "same_start_and_finish"

    # 404 unknown map key
    r_map_404 = client.get("/api/route/map/nonexistent-key/")
    assert r_map_404.status_code == 404
    assert r_map_404.json()["error"]["code"] == "map_not_found"

    # 422 infeasible (stations missing on 2,100 mi route)
    pts = np.asarray([(32.7935, -96.7667), (47.6205, -122.3509)], dtype=np.float64)
    mock_provider = MagicMock()
    mock_provider.get_route.return_value = RouteResult(
        points=pts, distance_miles=2100.0, duration_minutes=1900.0
    )
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        r_infeasible = client.post(
            "/api/route/", {"start": "Dallas, TX", "finish": "Seattle, WA"}, format="json"
        )
    assert r_infeasible.status_code == 422
    assert r_infeasible.json()["error"]["code"] == "infeasible_route"
    assert r_infeasible.json()["error"]["details"]["gap_start_mile"] == 0.0

    # 422 NoRouteFound
    mock_provider.get_route.side_effect = NoRouteFound("No road")
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        r_noroute = client.post(
            "/api/route/", {"start": "Dallas, TX", "finish": "Seattle, WA"}, format="json"
        )
    assert r_noroute.status_code == 422
    assert r_noroute.json()["error"]["code"] == "no_route_found"

    # 502 RoutingProviderError
    mock_provider.get_route.side_effect = RoutingProviderError("Upstream 500")
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        r_502 = client.post(
            "/api/route/", {"start": "Dallas, TX", "finish": "Seattle, WA"}, format="json"
        )
    assert r_502.status_code == 502
    assert r_502.json()["error"]["code"] == "routing_provider_error"

    # 504 RoutingTimeout
    mock_provider.get_route.side_effect = RoutingTimeout("Timed out")
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        r_504 = client.post(
            "/api/route/", {"start": "Dallas, TX", "finish": "Seattle, WA"}, format="json"
        )
    assert r_504.status_code == 504
    assert r_504.json()["error"]["code"] == "routing_timeout"

    # 429 Throttled
    with (
        patch.object(AnonRateThrottle, "allow_request", return_value=False),
        patch.object(AnonRateThrottle, "wait", return_value=12.0),
    ):
        r_429 = client.post(
            "/api/route/", {"start": "Dallas, TX", "finish": "Seattle, WA"}, format="json"
        )
    assert r_429.status_code == 429
    assert r_429.json()["error"]["code"] == "throttled"
    assert "X-Request-ID" in r_429

    # 500 catch-all internal_error without leaking traceback
    with patch("fuel.views.plan_route", side_effect=RuntimeError("secret-db-crash")):
        r_500 = client.post(
            "/api/route/", {"start": "Dallas, TX", "finish": "Seattle, WA"}, format="json"
        )
    assert r_500.status_code == 500
    assert r_500.json()["error"]["code"] == "internal_error"
    assert "secret-db-crash" not in r_500.content.decode("utf-8")
    assert "Traceback" not in r_500.content.decode("utf-8")
    assert "X-Request-ID" in r_500


@pytest.mark.django_db
def test_expired_cache_triggers_fresh_provider_call() -> None:
    """Expired RouteCache entries are ignored, re-computed, and replaced."""
    pts, total_miles = _seed_dallas_to_seattle_world()
    mock_provider = MagicMock()
    mock_provider.get_route.return_value = RouteResult(
        points=pts, distance_miles=total_miles, duration_minutes=1950.0
    )

    client = APIClient()
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        resp1 = client.post(
            "/api/route/", {"start": "Dallas, TX", "finish": "Seattle, WA"}, format="json"
        )
    assert resp1.status_code == 200
    assert mock_provider.get_route.call_count == 1

    # Backdate created_at beyond 24h TTL
    RouteCache.objects.all().update(created_at=timezone.now() - timedelta(hours=25))

    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        resp2 = client.post(
            "/api/route/", {"start": "Dallas, TX", "finish": "Seattle, WA"}, format="json"
        )
    assert resp2.status_code == 200
    assert resp2.json()["meta"]["cached"] is False
    assert mock_provider.get_route.call_count == 2


@pytest.mark.django_db
def test_provider_geocoded_input_with_cache_hit() -> None:
    """Free-form address uses provider geocode even on route cache hit."""
    Place.objects.create(name="baltimore", state="MD", lat=39.2904, lng=-76.6122, aland_sqmi=80.9)
    pts = np.asarray([(38.8977, -77.0365), (39.2904, -76.6122)], dtype=np.float64)

    mock_provider = MagicMock()
    mock_provider.geocode_us.return_value = GeocodedPlace(
        lat=38.8977,
        lng=-77.0365,
        label="1600 Pennsylvania Avenue NW, Washington, DC, USA",
        country_code="USA",
    )
    mock_provider.get_route.return_value = RouteResult(
        points=pts, distance_miles=40.0, duration_minutes=50.0
    )

    client = APIClient()
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        r1 = client.post(
            "/api/route/",
            {"start": "1600 Pennsylvania Ave NW, Washington, DC", "finish": "Baltimore, MD"},
            format="json",
        )
        r2 = client.post(
            "/api/route/",
            {"start": "1600 Pennsylvania Ave NW, Washington, DC", "finish": "Baltimore, MD"},
            format="json",
        )

    assert r1.status_code == 200
    assert r1.json()["meta"]["external_calls"] == 2  # 1 geocode + 1 directions
    assert r2.status_code == 200
    assert r2.json()["meta"]["cached"] is True
    assert r2.json()["meta"]["external_calls"] == 1  # 1 geocode + 0 directions


@pytest.mark.django_db
def test_api_total_equals_optimizer_total_cost_exact_decimals() -> None:
    """API total_fuel_cost matches optimizer.total_cost from exact Decimal gallons."""
    pts, total_miles = _seed_dallas_to_seattle_world()
    mock_provider = MagicMock()
    mock_provider.get_route.return_value = RouteResult(
        points=pts, distance_miles=total_miles, duration_minutes=1950.0
    )

    corridor = find_corridor_stations(pts, total_miles)
    direct_opt = optimize_fuel_stops(
        [FuelStop(station_id=s.station_id, mile=s.mile, price=s.price) for s in corridor],
        total_miles=total_miles,
        range_mi=500.0,
        mpg=10.0,
        start_fuel_mi=500.0,
    )

    client = APIClient()
    with patch("fuel.views.get_routing_provider", return_value=mock_provider):
        resp = client.post(
            "/api/route/", {"start": "Dallas, TX", "finish": "Seattle, WA"}, format="json"
        )
    assert resp.status_code == 200
    body = resp.json()
    verify_plan(body, range_miles=500.0, mpg=10.0, initial_fuel_miles=500.0)
    assert body["totals"]["total_fuel_cost"] == f"{direct_opt.total_cost:.2f}"
    for api_stop, opt_stop in zip(body["fuel_stops"], direct_opt.purchases, strict=True):
        assert api_stop["cost"] == f"{opt_stop.cost:.2f}"
        assert api_stop["gallons_purchased"] == round(float(opt_stop.gallons), 3)


@pytest.mark.live
@pytest.mark.django_db
def test_live_ors_smoke_dallas_to_seattle() -> None:
    """Opt-in live smoke test against HeiGIT ORS (run with: pytest -m live)."""
    _seed_dallas_to_seattle_world()
    client = APIClient()
    with patch("fuel.views.get_routing_provider", return_value=OpenRouteServiceProvider()):
        resp = client.post(
            "/api/route/", {"start": "Dallas, TX", "finish": "Seattle, WA"}, format="json"
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["route"]["distance_miles"] > 1800
    assert data["meta"]["external_calls"] == 1
