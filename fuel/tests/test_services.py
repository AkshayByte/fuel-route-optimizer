"""Tests for routing provider, geocoding service, and 3D spherical corridor matcher."""

import math
import time
from decimal import Decimal
from unittest.mock import MagicMock

import numpy as np
import polyline
import pytest
import requests

from fuel.models import CountySubdivision, GeocodeQuality, Place, Station
from fuel.services.corridor import (
    build_station_index_from_rows,
    find_corridor_stations,
    get_station_cache,
    invalidate_station_cache,
)
from fuel.services.geocoding import (
    LocationNotFound,
    LocationOutsideUSA,
    resolve_location,
)
from fuel.services.normalization import EARTH_RADIUS_MILES, haversine_miles
from fuel.services.routing import (
    GeocodedPlace,
    NoRouteFound,
    OpenRouteServiceProvider,
    RoutingProviderError,
    RoutingTimeout,
)

# Real trimmed probe schema from HeiGIT ORS v2/directions/driving-car (LA -> NY)
REAL_ORS_POLYLINE = polyline.encode(
    [(34.05234, -118.24357), (35.19828, -111.65130), (39.73924, -104.99025), (40.71216, -74.00561)],
    5,
)
REAL_ORS_PROBE_PAYLOAD = {
    "bbox": [-118.24357, 34.05234, -74.00561, 40.71216],
    "metadata": {
        "query": {
            "coordinates": [[-118.243683, 34.052235], [-74.005974, 40.712776]],
            "format": "json",
            "profile": "driving-car",
        },
        "service": "routing",
    },
    "routes": [
        {
            "bbox": [-118.24357, 34.05234, -74.00561, 40.71216],
            "geometry": REAL_ORS_POLYLINE,
            "segments": [],
            "summary": {"distance": 4489143.0, "duration": 159842.5},
            "way_points": [0, 3],
        }
    ],
}


def _mock_http_response(status_code: int, json_data: dict | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    if json_data is not None:
        resp.json.return_value = json_data
    else:
        resp.json.side_effect = ValueError("No JSON")
    return resp


def test_ors_provider_success_parses_probe_fixture() -> None:
    """OpenRouteServiceProvider sends lng,lat coordinates and decodes precision-5 polyline."""
    session = MagicMock()
    session.request.return_value = _mock_http_response(200, REAL_ORS_PROBE_PAYLOAD)

    provider = OpenRouteServiceProvider(
        api_key="secret-test-key",
        base_url="https://api.heigit.org",
        timeout_seconds=10,
        session=session,
        sleep_fn=lambda _: None,
    )
    result = provider.get_route((34.052235, -118.243683), (40.712776, -74.005974))

    assert session.request.call_count == 1
    call_kwargs = session.request.call_args.kwargs
    assert call_kwargs["url"] == "https://api.heigit.org/openrouteservice/v2/directions/driving-car"
    assert call_kwargs["json"]["coordinates"] == [[-118.243683, 34.052235], [-74.005974, 40.712776]]
    assert "preference" not in call_kwargs["json"]
    assert "geometry_simplify" not in call_kwargs["json"]
    assert call_kwargs["json"]["radiuses"] == [5000, 5000]
    assert call_kwargs["headers"]["Authorization"] == "secret-test-key"

    assert result.points.shape == (4, 2)
    assert result.points[0][0] == pytest.approx(34.05234, abs=1e-4)
    assert result.points[-1][1] == pytest.approx(-74.00561, abs=1e-4)
    assert result.distance_miles == pytest.approx(4489143.0 / 1609.344)
    assert result.duration_minutes == pytest.approx(159842.5 / 60.0)


def test_ors_provider_retries_once_on_5xx_then_succeeds() -> None:
    """Provider retries once on 5xx and succeeds on the second attempt."""
    session = MagicMock()
    session.request.side_effect = [
        _mock_http_response(503),
        _mock_http_response(200, REAL_ORS_PROBE_PAYLOAD),
    ]
    provider = OpenRouteServiceProvider(
        api_key="k",
        base_url="https://api.heigit.org/openrouteservice",
        session=session,
        sleep_fn=lambda _: None,
    )
    result = provider.get_route((34.05, -118.24), (40.71, -74.00))
    assert session.request.call_count == 2
    assert result.distance_miles > 2700.0


def test_ors_provider_timeout_never_retries_and_raises_routing_timeout() -> None:
    """Provider never retries on Timeout, failing fast with RoutingTimeout (1 call)."""
    session = MagicMock()
    session.request.side_effect = requests.Timeout("timed out")
    provider = OpenRouteServiceProvider(
        api_key="k",
        base_url="https://api.heigit.org",
        session=session,
        sleep_fn=lambda _: None,
    )
    with pytest.raises(RoutingTimeout):
        provider.get_route((34.05, -118.24), (40.71, -74.00))
    assert session.request.call_count == 1


def test_ors_provider_retries_once_on_connection_error_then_succeeds() -> None:
    """Provider retries once on ConnectionError and succeeds on the second attempt."""
    session = MagicMock()
    session.request.side_effect = [
        requests.ConnectionError("reset by peer"),
        _mock_http_response(200, REAL_ORS_PROBE_PAYLOAD),
    ]
    provider = OpenRouteServiceProvider(
        api_key="k",
        base_url="https://api.heigit.org",
        session=session,
        sleep_fn=lambda _: None,
    )
    result = provider.get_route((34.05, -118.24), (40.71, -74.00))
    assert session.request.call_count == 2
    assert result.distance_miles > 2700.0


@pytest.mark.parametrize("status_code", [401, 403, 429])
def test_ors_provider_4xx_auth_or_rate_limit_never_retries_and_hides_key(status_code: int) -> None:
    """401/403/429 errors map to RoutingProviderError without retrying or leaking key."""
    secret = "super-secret-ors-key-123"
    session = MagicMock()
    session.request.return_value = _mock_http_response(status_code, {"error": {"message": "bad"}})
    provider = OpenRouteServiceProvider(
        api_key=secret,
        base_url="https://api.heigit.org",
        session=session,
        sleep_fn=lambda _: None,
    )
    with pytest.raises(RoutingProviderError) as exc_info:
        provider.get_route((34.05, -118.24), (40.71, -74.00))
    assert session.request.call_count == 1
    assert secret not in str(exc_info.value)


def test_ors_provider_unroutable_raises_no_route_found_without_retry() -> None:
    """Unroutable ORS 400 (code 2010) raises NoRouteFound immediately without retrying."""
    session = MagicMock()
    session.request.return_value = _mock_http_response(
        400, {"error": {"code": 2010, "message": "Could not find routable point"}}
    )
    provider = OpenRouteServiceProvider(
        api_key="k",
        base_url="https://api.heigit.org",
        session=session,
        sleep_fn=lambda _: None,
    )
    with pytest.raises(NoRouteFound):
        provider.get_route((34.05, -118.24), (40.71, -74.00))
    assert session.request.call_count == 1


def test_ors_provider_geocode_us_passes_layers_and_returns_label() -> None:
    """Pelias fallback restricts to USA and street/venue/locality layers and preserves label."""
    session = MagicMock()
    session.request.return_value = _mock_http_response(
        200,
        {
            "features": [
                {
                    "geometry": {"type": "Point", "coordinates": [-77.036548, 38.897473]},
                    "properties": {
                        "layer": "address",
                        "country_a": "USA",
                        "label": "1600 Pennsylvania Avenue NW, Washington, DC, USA",
                    },
                }
            ]
        },
    )
    provider = OpenRouteServiceProvider(
        api_key="k",
        base_url="https://api.heigit.org",
        session=session,
    )
    place = provider.geocode_us("1600 Pennsylvania Ave NW, Washington, DC")
    assert place is not None
    assert place.label == "1600 Pennsylvania Avenue NW, Washington, DC, USA"
    assert place.country_code == "USA"
    params = session.request.call_args.kwargs["params"]
    assert params["boundary.country"] == "USA"
    assert params["layers"] == "address,street,venue,locality"
    assert params["size"] == 1


@pytest.mark.django_db
def test_geocoding_resolution_modes_and_errors() -> None:
    """Verify coordinate parsing, offline City ST/Statename/MCD, outside-USA, and Pelias."""
    Place.objects.create(name="boise", state="ID", lat=43.6007, lng=-116.2311, aland_sqmi=84.0)
    Place.objects.create(name="saint louis", state="MO", lat=38.6357, lng=-90.2446, aland_sqmi=61.7)
    CountySubdivision.objects.create(
        name="mahwah", state="NJ", lat=41.0880, lng=-74.1650, aland_sqmi=25.6, is_ambiguous=False
    )

    # 1. Direct coordinates inside CONUS & Alaska
    loc_coords = resolve_location("32.7767, -96.7970")
    assert loc_coords.source == "coordinates"
    assert loc_coords.external_calls == 0
    assert loc_coords.lat == pytest.approx(32.7767)

    loc_ak = resolve_location("61.2181, -149.9003")
    assert loc_ak.source == "coordinates"

    # 2. Outside-USA coordinates (Europe, Mexico, northern Canada)
    with pytest.raises(LocationOutsideUSA):
        resolve_location("48.8566, 2.3522")  # Paris
    with pytest.raises(LocationOutsideUSA):
        resolve_location("19.4326, -99.1332")  # Mexico City

    # 3. City, ST (plus lowercase and extra whitespace)
    loc_city_st = resolve_location("  boise ,  id ")
    assert loc_city_st.source == "gazetteer"
    assert loc_city_st.external_calls == 0
    assert loc_city_st.lat == pytest.approx(43.6007)

    # 4. City, Statename with St./Saint normalization
    loc_city_state = resolve_location("St. Louis, Missouri")
    assert loc_city_state.source == "gazetteer"
    assert loc_city_state.external_calls == 0
    assert loc_city_state.lat == pytest.approx(38.6357)

    # 5. Unambiguous CountySubdivision offline fallback
    loc_mcd = resolve_location("Mahwah, New Jersey")
    assert loc_mcd.source == "gazetteer"
    assert loc_mcd.external_calls == 0

    # 6. Canadian province & unknown city/state
    with pytest.raises(LocationOutsideUSA):
        resolve_location("Toronto, ON")
    with pytest.raises(LocationNotFound):
        resolve_location("Nowhereville, ZZ")
    with pytest.raises(LocationNotFound):
        resolve_location("Atlantis, ID")

    # 7. Free-form address falls back to provider (mocked, 1 external call)
    mock_provider = MagicMock()
    mock_provider.geocode_us.return_value = GeocodedPlace(
        lat=38.8977,
        lng=-77.0365,
        label="1600 Pennsylvania Ave NW, Washington, DC, USA",
        country_code="USA",
    )
    loc_provider = resolve_location(
        "1600 Pennsylvania Ave NW, Washington, DC", provider=mock_provider
    )
    assert loc_provider.source == "provider"
    assert loc_provider.external_calls == 1
    assert mock_provider.geocode_us.call_count == 1

    # Provider returning non-USA country raises LocationOutsideUSA
    mock_provider.geocode_us.return_value = GeocodedPlace(
        lat=43.65, lng=-79.38, label="Toronto, ON, CAN", country_code="CAN"
    )
    with pytest.raises(LocationOutsideUSA):
        resolve_location("CN Tower, Toronto", provider=mock_provider)


def _offset_lat_for_miles(miles: float) -> float:
    return math.degrees(miles / EARTH_RADIUS_MILES)


def test_corridor_straight_route_uncertainty_and_mile_marker() -> None:
    """Verify 5-mi acceptance, 8-mi rejection at 0.5 uncertainty, and 8-mi accept at 12.0."""
    # Straight east-west line at lat=35.0, lng from -100.0 to -96.0 (201 pts)
    lngs = np.linspace(-100.0, -96.0, 201)
    lats = np.full_like(lngs, 35.0)
    route_points = np.column_stack((lats, lngs))
    true_miles = haversine_miles(35.0, -100.0, 35.0, -96.0)

    mid_lng = -98.0
    index = build_station_index_from_rows(
        [
            # Station 1: 3 miles north of midpoint, uncertainty 0.5 -> accepted
            (
                1,
                "S3",
                "a",
                "c",
                "TX",
                35.0 + _offset_lat_for_miles(3.0),
                mid_lng,
                Decimal("3.0"),
                0.5,
            ),
            # Station 2: 8 miles north of midpoint, uncertainty 0.5 -> rejected
            (
                2,
                "S8_rej",
                "a",
                "c",
                "TX",
                35.0 + _offset_lat_for_miles(8.0),
                mid_lng,
                Decimal("3.0"),
                0.5,
            ),
            # Station 3: 8 miles north of midpoint, uncertainty 12.0 -> accepted
            (
                3,
                "S8_acc",
                "a",
                "c",
                "TX",
                35.0 + _offset_lat_for_miles(8.0),
                mid_lng,
                Decimal("3.0"),
                12.0,
            ),
        ]
    )

    matches = find_corridor_stations(
        route_points, total_distance_miles=true_miles, corridor_miles=5.0, station_index=index
    )
    assert [m.station_id for m in matches] == [1, 3]
    assert matches[0].offset_miles == pytest.approx(3.0, abs=0.05)
    assert matches[1].offset_miles == pytest.approx(8.0, abs=0.05)
    assert matches[0].mile == pytest.approx(true_miles / 2.0, abs=1.0)


def test_corridor_sparse_route_densifies_and_matches_midpoint() -> None:
    """Sparse route (20-mile gaps) densifies to <=0.25 mi so midpoint stations match accurately."""
    # 5 points, ~20 miles apart along lat=35.0 (total ~80 miles)
    total_miles = 80.0
    d_lng_total = math.degrees(total_miles / (EARTH_RADIUS_MILES * math.cos(math.radians(35.0))))
    lngs = np.linspace(-100.0, -100.0 + d_lng_total, 5)
    route_points = np.column_stack((np.full_like(lngs, 35.0), lngs))

    # Middle of segment 1 (between mile 20 and mile 40) is mile 30 (t = 3/8 of total)
    mid_seg_lng = -100.0 + (3.0 / 8.0) * d_lng_total
    index = build_station_index_from_rows(
        [
            (
                101,
                "MidSeg3mi",
                "a",
                "c",
                "OK",
                35.0 + _offset_lat_for_miles(3.0),
                mid_seg_lng,
                Decimal("3.0"),
                0.5,
            ),
            (
                102,
                "MidSeg8mi",
                "a",
                "c",
                "OK",
                35.0 + _offset_lat_for_miles(8.0),
                mid_seg_lng,
                Decimal("3.0"),
                0.5,
            ),
        ]
    )
    matches = find_corridor_stations(
        route_points, total_distance_miles=total_miles, corridor_miles=5.0, station_index=index
    )
    assert [m.station_id for m in matches] == [101]
    assert matches[0].offset_miles == pytest.approx(3.0, abs=0.05)
    assert matches[0].mile == pytest.approx(30.0, abs=1.0)


def test_corridor_long_diagonal_25n_to_48n_no_latitude_distortion() -> None:
    """3D ECEF projection keeps offsets accurate at both 25N and 48N on long routes."""
    merid_lats = np.linspace(25.0, 48.0, 5000)
    merid_route = np.column_stack((merid_lats, np.full_like(merid_lats, -95.0)))

    def d_lng_for_miles(lat_deg: float, miles: float) -> float:
        return math.degrees(miles / (EARTH_RADIUS_MILES * math.cos(math.radians(lat_deg))))

    index = build_station_index_from_rows(
        [
            # Near 25N: 3 mi and 4.5 mi east (accepted); 8 mi east (rejected).
            # A broken cos(mean_lat=36.5) scale inflates 4.5 mi at 25N to ~5.04 mi (false reject).
            (
                10,
                "25N_3mi",
                "a",
                "c",
                "TX",
                25.5,
                -95.0 + d_lng_for_miles(25.5, 3.0),
                Decimal("3.0"),
                0.5,
            ),
            (
                11,
                "25N_8mi",
                "a",
                "c",
                "TX",
                25.5,
                -95.0 + d_lng_for_miles(25.5, 8.0),
                Decimal("3.0"),
                0.5,
            ),
            (
                12,
                "25N_4.5mi",
                "a",
                "c",
                "TX",
                25.5,
                -95.0 + d_lng_for_miles(25.5, 4.5),
                Decimal("3.0"),
                0.5,
            ),
            # Near 48N: 3 mi east (accepted); 5.6 mi east (rejected).
            # A broken cos(mean_lat=36.5) scale shrinks 5.6 mi at 48N to ~4.66 mi (false accept).
            (
                20,
                "48N_3mi",
                "a",
                "c",
                "ND",
                47.5,
                -95.0 + d_lng_for_miles(47.5, 3.0),
                Decimal("3.0"),
                0.5,
            ),
            (
                21,
                "48N_5.6mi",
                "a",
                "c",
                "ND",
                47.5,
                -95.0 + d_lng_for_miles(47.5, 5.6),
                Decimal("3.0"),
                0.5,
            ),
        ]
    )

    matches = find_corridor_stations(
        merid_route, total_distance_miles=1589.0, corridor_miles=5.0, station_index=index
    )
    matched_by_id = {m.station_id: m for m in matches}
    assert set(matched_by_id.keys()) == {10, 12, 20}
    assert matched_by_id[10].offset_miles == pytest.approx(3.0, abs=0.05)
    assert matched_by_id[12].offset_miles == pytest.approx(4.5, abs=0.05)
    assert matched_by_id[20].offset_miles == pytest.approx(3.0, abs=0.05)

    # Also verify a true diagonal 25N,-80W -> 48N,-122W route accepts endpoints within 3 mi
    diag_lats = np.linspace(25.0, 48.0, 4000)
    diag_lngs = np.linspace(-80.0, -122.0, 4000)
    diag_route = np.column_stack((diag_lats, diag_lngs))
    diag_index = build_station_index_from_rows(
        [
            (
                30,
                "diag_25N",
                "a",
                "c",
                "FL",
                25.0 - _offset_lat_for_miles(3.0),
                -80.0,
                Decimal("3.0"),
                0.5,
            ),
            (
                31,
                "diag_48N",
                "a",
                "c",
                "WA",
                48.0 + _offset_lat_for_miles(3.0),
                -122.0,
                Decimal("3.0"),
                0.5,
            ),
            (
                32,
                "diag_far",
                "a",
                "c",
                "WA",
                48.0 + _offset_lat_for_miles(8.0),
                -122.0,
                Decimal("3.0"),
                0.5,
            ),
        ]
    )
    diag_matches = find_corridor_stations(
        diag_route, total_distance_miles=2800.0, corridor_miles=5.0, station_index=diag_index
    )
    assert [m.station_id for m in diag_matches] == [30, 31]
    assert diag_matches[0].offset_miles == pytest.approx(3.0, abs=0.05)
    assert diag_matches[1].offset_miles == pytest.approx(3.0, abs=0.05)


def test_corridor_performance_20000_points_6000_stations() -> None:
    """20,000 route points x 6,000 stations must run in well under 100 ms."""
    rng = np.random.default_rng(42)
    lats = np.linspace(26.0, 48.0, 20_000)
    lngs = np.linspace(-122.0, -74.0, 20_000)
    route_points = np.column_stack((lats, lngs))

    s_lats = rng.uniform(25.0, 49.0, size=6_000)
    s_lngs = rng.uniform(-124.0, -70.0, size=6_000)
    rows = [
        (
            i + 1,
            f"S{i}",
            "addr",
            "city",
            "TX",
            float(s_lats[i]),
            float(s_lngs[i]),
            Decimal("3.0"),
            0.5,
        )
        for i in range(6_000)
    ]
    station_index = build_station_index_from_rows(rows)

    t0 = time.perf_counter()
    matches = find_corridor_stations(
        route_points, total_distance_miles=2800.0, corridor_miles=5.0, station_index=station_index
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    print(f" [perf_corridor_20k_x_6k={elapsed_ms:.3f}ms matches={len(matches)}]", end="")

    assert elapsed_ms < 100.0, f"Corridor matching took {elapsed_ms:.2f} ms (expected < 100 ms)"


@pytest.mark.django_db
def test_corridor_lazy_station_cache_and_invalidation(django_assert_num_queries) -> None:
    """Station cache loads lazily once from DB and reloads after invalidation."""
    invalidate_station_cache()
    Station.objects.create(
        opis_id=1,
        name="S1",
        address="100 Main",
        city="Dallas",
        state="TX",
        price=Decimal("3.199"),
        lat=32.78,
        lng=-96.80,
        geocode_quality=GeocodeQuality.EXACT,
        uncertainty_miles=0.5,
    )

    with django_assert_num_queries(1):
        cache1 = get_station_cache()
    with django_assert_num_queries(0):
        cache2 = get_station_cache()

    assert cache1 is cache2
    assert len(cache1.ids) == 1

    invalidate_station_cache()
    with django_assert_num_queries(1):
        cache3 = get_station_cache()
    assert cache3 is not cache1
    invalidate_station_cache()
