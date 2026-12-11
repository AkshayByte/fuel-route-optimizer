"""Fast 3D-spherical spatial corridor matching for fuel stations along a route."""

import threading
from dataclasses import dataclass
from decimal import Decimal

import numpy as np
from django.conf import settings
from scipy.spatial import cKDTree

from fuel.models import GeocodeQuality, Station
from fuel.services.normalization import EARTH_RADIUS_MILES

MAX_SEGMENT_GAP_MILES = 0.25


@dataclass(frozen=True)
class StationIndex:
    """In-memory vectorized station arrays + precomputed 3D ECEF coordinates (miles)."""

    ids: np.ndarray
    names: tuple[str, ...]
    addresses: tuple[str, ...]
    cities: tuple[str, ...]
    states: tuple[str, ...]
    lats: np.ndarray
    lngs: np.ndarray
    ecef: np.ndarray  # shape (m, 3), unit-sphere * EARTH_RADIUS_MILES
    prices: tuple[Decimal, ...]
    uncertainties: np.ndarray
    qualities: tuple[str, ...] = ()


@dataclass(frozen=True)
class CorridorStation:
    """Fuel station matched within corridor tolerance along the route."""

    station_id: int
    name: str
    address: str
    city: str
    state: str
    lat: float
    lng: float
    mile: float
    offset_miles: float
    price: Decimal
    uncertainty_miles: float
    location_precision: str = GeocodeQuality.EXACT


_CACHE_LOCK = threading.Lock()
_STATION_CACHE: StationIndex | None = None


def latlng_to_ecef_miles(points_latlng: np.ndarray) -> np.ndarray:
    """Project (lat, lng) degree coordinates onto 3D sphere of radius EARTH_RADIUS_MILES."""
    if len(points_latlng) == 0:
        return np.empty((0, 3), dtype=np.float64)
    lat_rad = np.radians(points_latlng[:, 0])
    lng_rad = np.radians(points_latlng[:, 1])
    cos_lat = np.cos(lat_rad)
    x = EARTH_RADIUS_MILES * cos_lat * np.cos(lng_rad)
    y = EARTH_RADIUS_MILES * cos_lat * np.sin(lng_rad)
    z = EARTH_RADIUS_MILES * np.sin(lat_rad)
    return np.column_stack((x, y, z))


def build_station_index_from_rows(
    rows: list[
        tuple[int, str, str, str, str, float, float, Decimal, float]
        | tuple[int, str, str, str, str, float, float, Decimal, float, str]
    ],
) -> StationIndex:
    """Build a vectorized StationIndex from station tuples (pure Python/NumPy, no DB)."""
    if not rows:
        return StationIndex(
            ids=np.empty(0, dtype=np.int64),
            names=(),
            addresses=(),
            cities=(),
            states=(),
            lats=np.empty(0, dtype=np.float64),
            lngs=np.empty(0, dtype=np.float64),
            ecef=np.empty((0, 3), dtype=np.float64),
            prices=(),
            uncertainties=np.empty(0, dtype=np.float64),
            qualities=(),
        )

    ids = np.array([r[0] for r in rows], dtype=np.int64)
    names = tuple(r[1] for r in rows)
    addresses = tuple(r[2] for r in rows)
    cities = tuple(r[3] for r in rows)
    states = tuple(r[4] for r in rows)
    lats = np.array([r[5] for r in rows], dtype=np.float64)
    lngs = np.array([r[6] for r in rows], dtype=np.float64)
    ecef = latlng_to_ecef_miles(np.column_stack((lats, lngs)))
    prices = tuple(r[7] for r in rows)
    uncertainties = np.array([r[8] for r in rows], dtype=np.float64)
    qualities = tuple(r[9] if len(r) > 9 else GeocodeQuality.EXACT for r in rows)
    return StationIndex(
        ids=ids,
        names=names,
        addresses=addresses,
        cities=cities,
        states=states,
        lats=lats,
        lngs=lngs,
        ecef=ecef,
        prices=prices,
        uncertainties=uncertainties,
        qualities=qualities,
    )


def get_station_cache() -> StationIndex:
    """Lazily load and cache all geocoded Station arrays from the database."""
    global _STATION_CACHE
    if _STATION_CACHE is not None:
        return _STATION_CACHE
    with _CACHE_LOCK:
        if _STATION_CACHE is None:
            rows = list(
                Station.objects.filter(lat__isnull=False, lng__isnull=False)
                .order_by("id")
                .values_list(
                    "opis_id",
                    "name",
                    "address",
                    "city",
                    "state",
                    "lat",
                    "lng",
                    "price",
                    "uncertainty_miles",
                    "geocode_quality",
                )
            )
            _STATION_CACHE = build_station_index_from_rows(rows)
        return _STATION_CACHE


def invalidate_station_cache() -> None:
    """Clear the module-level station cache (for tests or post-import reloads)."""
    global _STATION_CACHE
    with _CACHE_LOCK:
        _STATION_CACHE = None


def _segment_haversine_miles(points: np.ndarray) -> np.ndarray:
    """Compute vectorized haversine distances between consecutive (lat, lng) route points."""
    if len(points) < 2:
        return np.empty(0, dtype=np.float64)
    lat1 = np.radians(points[:-1, 0])
    lng1 = np.radians(points[:-1, 1])
    lat2 = np.radians(points[1:, 0])
    lng2 = np.radians(points[1:, 1])
    d_lat = lat2 - lat1
    d_lng = lng2 - lng1
    a = np.sin(d_lat / 2.0) ** 2 + np.cos(lat1) * np.cos(lat2) * np.sin(d_lng / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_MILES * np.arctan2(np.sqrt(a), np.sqrt(np.maximum(0.0, 1.0 - a)))


def densify_route_points(
    points: np.ndarray,
    max_gap_miles: float = MAX_SEGMENT_GAP_MILES,
) -> np.ndarray:
    """Vectorized linear interpolation so no consecutive point gap exceeds max_gap_miles."""
    if len(points) < 2:
        return points

    seg_miles = _segment_haversine_miles(points)
    counts = np.maximum(1, np.ceil(seg_miles / max_gap_miles).astype(np.int64))
    if np.all(counts == 1):
        return points

    total_sub = int(counts.sum())
    seg_idx = np.repeat(np.arange(len(seg_miles)), counts)
    starts = np.cumsum(counts) - counts
    offsets = np.arange(total_sub, dtype=np.float64) - np.repeat(starts, counts)
    t = (offsets / np.repeat(counts, counts))[:, None]
    interp = points[seg_idx] + t * (points[seg_idx + 1] - points[seg_idx])
    return np.vstack((interp, points[-1:]))


def cumulative_route_miles(points: np.ndarray, total_distance_miles: float) -> np.ndarray:
    """Compute vectorized haversine cumulative distances, scaled to provider distance_miles."""
    n = len(points)
    if n == 0:
        return np.empty(0, dtype=np.float64)
    if n == 1:
        return np.array([0.0], dtype=np.float64)

    seg_miles = _segment_haversine_miles(points)
    cum = np.concatenate(([0.0], np.cumsum(seg_miles)))
    if cum[-1] > 0.0 and total_distance_miles > 0.0:
        cum *= total_distance_miles / cum[-1]
    return cum


def find_corridor_stations(
    route_points: np.ndarray,
    total_distance_miles: float,
    *,
    corridor_miles: float | None = None,
    station_index: StationIndex | None = None,
) -> list[CorridorStation]:
    """Return stations within max(corridor_miles, station.uncertainty_miles), sorted by mile."""
    if len(route_points) == 0:
        return []

    index = get_station_cache() if station_index is None else station_index
    if len(index.ids) == 0:
        return []

    densified_points = densify_route_points(route_points, max_gap_miles=MAX_SEGMENT_GAP_MILES)
    base_corridor = (
        float(settings.CORRIDOR_MILES) if corridor_miles is None else float(corridor_miles)
    )
    max_radius = max(base_corridor, float(index.uncertainties.max()))

    route_ecef = latlng_to_ecef_miles(densified_points)
    tree = cKDTree(route_ecef)
    chord_dists, nearest_idx = tree.query(
        index.ecef,
        k=1,
        distance_upper_bound=max_radius,
    )

    valid_mask = np.isfinite(chord_dists)
    if not np.any(valid_mask):
        return []

    candidate_indices = np.flatnonzero(valid_mask)
    arc_offsets = (
        2.0
        * EARTH_RADIUS_MILES
        * np.arcsin(np.clip(chord_dists[candidate_indices] / (2.0 * EARTH_RADIUS_MILES), 0.0, 1.0))
    )
    thresholds = np.maximum(base_corridor, index.uncertainties[candidate_indices])
    accepted_mask = arc_offsets <= thresholds
    if not np.any(accepted_mask):
        return []

    accepted_station_idx = candidate_indices[accepted_mask]
    accepted_offsets = arc_offsets[accepted_mask]
    accepted_route_idx = nearest_idx[accepted_station_idx]

    cum_miles = cumulative_route_miles(densified_points, total_distance_miles)
    station_miles = cum_miles[accepted_route_idx]

    results = [
        CorridorStation(
            station_id=int(index.ids[s_idx]),
            name=index.names[s_idx],
            address=index.addresses[s_idx],
            city=index.cities[s_idx],
            state=index.states[s_idx],
            lat=float(index.lats[s_idx]),
            lng=float(index.lngs[s_idx]),
            mile=float(mile),
            offset_miles=float(offset),
            price=index.prices[s_idx],
            uncertainty_miles=float(index.uncertainties[s_idx]),
            location_precision=(
                index.qualities[s_idx] if s_idx < len(index.qualities) else GeocodeQuality.EXACT
            ),
        )
        for s_idx, mile, offset in zip(
            accepted_station_idx, station_miles, accepted_offsets, strict=True
        )
    ]
    results.sort(key=lambda item: (item.mile, item.offset_miles, item.station_id))
    return results
