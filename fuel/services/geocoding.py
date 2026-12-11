"""Location resolution service: coordinates -> offline Gazetteer -> Pelias fallback."""

import re
from dataclasses import dataclass
from typing import Literal

from fuel.models import CountySubdivision, Place
from fuel.services.normalization import (
    CANADIAN_PROVINCES,
    US_STATES_AND_DC,
    normalize_place_name,
    normalize_subdivision_name,
    normalize_whitespace,
)
from fuel.services.routing import OpenRouteServiceProvider, RoutingProvider

_COORDS_RE = re.compile(r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$")

US_STATE_NAME_TO_ABBR: dict[str, str] = {
    "alabama": "AL",
    "alaska": "AK",
    "arizona": "AZ",
    "arkansas": "AR",
    "california": "CA",
    "colorado": "CO",
    "connecticut": "CT",
    "delaware": "DE",
    "district of columbia": "DC",
    "washington dc": "DC",
    "washington d.c.": "DC",
    "florida": "FL",
    "georgia": "GA",
    "hawaii": "HI",
    "idaho": "ID",
    "illinois": "IL",
    "indiana": "IN",
    "iowa": "IA",
    "kansas": "KS",
    "kentucky": "KY",
    "louisiana": "LA",
    "maine": "ME",
    "maryland": "MD",
    "massachusetts": "MA",
    "michigan": "MI",
    "minnesota": "MN",
    "mississippi": "MS",
    "missouri": "MO",
    "montana": "MT",
    "nebraska": "NE",
    "nevada": "NV",
    "new hampshire": "NH",
    "new jersey": "NJ",
    "new mexico": "NM",
    "new york": "NY",
    "north carolina": "NC",
    "north dakota": "ND",
    "ohio": "OH",
    "oklahoma": "OK",
    "oregon": "OR",
    "pennsylvania": "PA",
    "rhode island": "RI",
    "south carolina": "SC",
    "south dakota": "SD",
    "tennessee": "TN",
    "texas": "TX",
    "utah": "UT",
    "vermont": "VT",
    "virginia": "VA",
    "washington": "WA",
    "west virginia": "WV",
    "wisconsin": "WI",
    "wyoming": "WY",
}

CANADIAN_PROVINCE_NAMES: frozenset[str] = frozenset(
    {
        "alberta",
        "british columbia",
        "manitoba",
        "new brunswick",
        "newfoundland and labrador",
        "newfoundland",
        "northwest territories",
        "nova scotia",
        "nunavut",
        "ontario",
        "prince edward island",
        "quebec",
        "saskatchewan",
        "yukon",
    }
)


class LocationNotFound(Exception):
    """Raised when a location input is malformed or cannot be resolved."""


class LocationOutsideUSA(Exception):
    """Raised when a location falls outside the United States."""


@dataclass(frozen=True)
class ResolvedLocation:
    """Resolved coordinate pair with human label, resolution source, and external call count."""

    lat: float
    lng: float
    label: str
    source: Literal["coordinates", "gazetteer", "provider"]
    external_calls: int


def is_within_us_bounds(lat: float, lng: float) -> bool:
    """Check whether (lat, lng) lies inside generous bounding boxes for CONUS, AK, or HI."""
    in_conus = 24.0 <= lat <= 49.6 and -125.5 <= lng <= -66.5
    in_alaska = 51.0 <= lat <= 71.6 and (-179.9 <= lng <= -129.9 or 172.0 <= lng <= 180.0)
    in_hawaii = 18.8 <= lat <= 22.4 and -160.5 <= lng <= -154.7
    return in_conus or in_alaska or in_hawaii


def _resolve_gazetteer_offline(city_raw: str, state_abbr: str) -> tuple[float, float] | None:
    """Look up (lat, lng) in Place (exact normalized, then spaceless), then unambiguous MCD."""
    norm_city = normalize_place_name(city_raw)
    if not norm_city:
        return None

    place = Place.objects.filter(name=norm_city, state=state_abbr).values_list("lat", "lng").first()
    if place is not None:
        return (float(place[0]), float(place[1]))

    spaceless = norm_city.replace(" ", "")
    for name, lat, lng in Place.objects.filter(state=state_abbr).values_list("name", "lat", "lng"):
        if name.replace(" ", "") == spaceless:
            return (float(lat), float(lng))

    norm_sub = normalize_subdivision_name(city_raw)
    cousub = (
        CountySubdivision.objects.filter(name=norm_sub, state=state_abbr, is_ambiguous=False)
        .values_list("lat", "lng")
        .first()
    )
    if cousub is not None:
        return (float(cousub[0]), float(cousub[1]))

    sub_spaceless = norm_sub.replace(" ", "")
    matches = [
        (float(lat), float(lng))
        for name, lat, lng in CountySubdivision.objects.filter(
            state=state_abbr, is_ambiguous=False
        ).values_list("name", "lat", "lng")
        if name.replace(" ", "") == sub_spaceless
    ]
    if len(matches) == 1:
        return matches[0]
    return None


def resolve_location(
    text: str,
    provider: RoutingProvider | None = None,
) -> ResolvedLocation:
    """Resolve 'lat,lng', 'City, ST', 'City, Statename', or free-form US address."""
    cleaned = normalize_whitespace(text)
    if not cleaned:
        raise LocationNotFound("Location cannot be empty.")

    coord_match = _COORDS_RE.match(cleaned)
    if coord_match:
        lat = float(coord_match.group(1))
        lng = float(coord_match.group(2))
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lng <= 180.0):
            raise LocationNotFound(f"Coordinates out of valid lat/lng range: {cleaned!r}")
        if not is_within_us_bounds(lat, lng):
            raise LocationOutsideUSA(f"Coordinates ({lat}, {lng}) are outside the USA.")
        return ResolvedLocation(
            lat=lat,
            lng=lng,
            label=f"{lat:.6f}, {lng:.6f}",
            source="coordinates",
            external_calls=0,
        )

    parts = [part.strip() for part in cleaned.split(",")]
    if len(parts) == 2 and parts[0] and parts[1]:
        city_part, state_part = parts
        state_lower = state_part.casefold()
        state_upper = state_part.upper()

        state_abbr: str | None = None
        if len(state_upper) == 2 and state_upper.isalpha():
            if state_upper in CANADIAN_PROVINCES:
                raise LocationOutsideUSA(f"Location {cleaned!r} is in Canada (USA only).")
            if state_upper not in US_STATES_AND_DC:
                raise LocationNotFound(f"Unknown US state code: {state_part!r}")
            state_abbr = state_upper
        elif state_lower in CANADIAN_PROVINCE_NAMES:
            raise LocationOutsideUSA(f"Location {cleaned!r} is in Canada (USA only).")
        elif state_lower in US_STATE_NAME_TO_ABBR:
            state_abbr = US_STATE_NAME_TO_ABBR[state_lower]

        if state_abbr is not None:
            coords = _resolve_gazetteer_offline(city_part, state_abbr)
            if coords is None:
                raise LocationNotFound(
                    f"Could not find US city/place {city_part!r} in state {state_abbr}."
                )
            display_city = normalize_whitespace(city_part).title()
            return ResolvedLocation(
                lat=coords[0],
                lng=coords[1],
                label=f"{display_city}, {state_abbr}",
                source="gazetteer",
                external_calls=0,
            )

    active_provider = provider or OpenRouteServiceProvider()
    geocoded = active_provider.geocode_us(cleaned)
    if geocoded is None:
        raise LocationNotFound(f"Could not geocode US location: {cleaned!r}")
    if (geocoded.country_code and geocoded.country_code != "USA") or not is_within_us_bounds(
        geocoded.lat, geocoded.lng
    ):
        raise LocationOutsideUSA(f"Geocoded location {geocoded.label!r} is outside the USA.")

    return ResolvedLocation(
        lat=geocoded.lat,
        lng=geocoded.lng,
        label=geocoded.label,
        source="provider",
        external_calls=1,
    )
