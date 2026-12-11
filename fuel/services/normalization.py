"""Pure text normalization and geospatial helper constants/functions."""

import math
import re

CANADIAN_PROVINCES: frozenset[str] = frozenset(
    {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT"}
)

US_STATES_AND_DC: frozenset[str] = frozenset(
    {
        "AL",
        "AK",
        "AZ",
        "AR",
        "CA",
        "CO",
        "CT",
        "DE",
        "DC",
        "FL",
        "GA",
        "HI",
        "ID",
        "IL",
        "IN",
        "IA",
        "KS",
        "KY",
        "LA",
        "ME",
        "MD",
        "MA",
        "MI",
        "MN",
        "MS",
        "MO",
        "MT",
        "NE",
        "NV",
        "NH",
        "NJ",
        "NM",
        "NY",
        "NC",
        "ND",
        "OH",
        "OK",
        "OR",
        "PA",
        "RI",
        "SC",
        "SD",
        "TN",
        "TX",
        "UT",
        "VT",
        "VA",
        "WA",
        "WV",
        "WI",
        "WY",
    }
)

STATE_FIPS_TO_USPS: dict[str, str] = {
    "01": "AL",
    "02": "AK",
    "04": "AZ",
    "05": "AR",
    "06": "CA",
    "08": "CO",
    "09": "CT",
    "10": "DE",
    "11": "DC",
    "12": "FL",
    "13": "GA",
    "15": "HI",
    "16": "ID",
    "17": "IL",
    "18": "IN",
    "19": "IA",
    "20": "KS",
    "21": "KY",
    "22": "LA",
    "23": "ME",
    "24": "MD",
    "25": "MA",
    "26": "MI",
    "27": "MN",
    "28": "MS",
    "29": "MO",
    "30": "MT",
    "31": "NE",
    "32": "NV",
    "33": "NH",
    "34": "NJ",
    "35": "NM",
    "36": "NY",
    "37": "NC",
    "38": "ND",
    "39": "OH",
    "40": "OK",
    "41": "OR",
    "42": "PA",
    "44": "RI",
    "45": "SC",
    "46": "SD",
    "47": "TN",
    "48": "TX",
    "49": "UT",
    "50": "VT",
    "51": "VA",
    "53": "WA",
    "54": "WV",
    "55": "WI",
    "56": "WY",
}

# Ordered longest-first so compound Census place suffixes strip cleanly before single-word ones.
_PLACE_SUFFIXES: tuple[str, ...] = (
    "city and borough",
    "metropolitan government",
    "consolidated government",
    "unified government",
    "metro government",
    "urban county",
    "charter township",
    "zona urbana",
    "municipality",
    "corporation",
    "plantation",
    "comunidad",
    "borough",
    "township",
    "village",
    "purchase",
    "location",
    "town",
    "city",
    "cdp",
    "grant",
    "gore",
)

_MCD_SUFFIXES: tuple[str, ...] = (
    "census county division",
    "unorganized territory",
    "barrio-pueblo",
    "precinct",
    "district",
    "subarea",
    "barrio",
    "ccd",
    "ut",
) + _PLACE_SUFFIXES

_PARENTHETICAL_RE = re.compile(r"\s*\([^)]*\)\s*$")
_LEADING_TYPE_RE = re.compile(r"^(?:town|city|village|borough)\s+of\s+", re.IGNORECASE)
_PUNCT_TO_SPACE_RE = re.compile(r"[-/.,']+")
_SUFFIX_RE = re.compile(
    r"\s+(?:" + "|".join(re.escape(suffix) for suffix in _PLACE_SUFFIXES) + r")$",
    re.IGNORECASE,
)
_MCD_SUFFIX_RE = re.compile(
    r"\s+(?:"
    + "|".join(re.escape(suffix) for suffix in sorted(_MCD_SUFFIXES, key=len, reverse=True))
    + r")$",
    re.IGNORECASE,
)

_ABBREV_CANONICAL: dict[str, str] = {
    "st": "saint",
    "ste": "sainte",
    "ft": "fort",
    "mt": "mount",
}

SQ_METERS_PER_SQ_MILE = 2_589_988.11
EARTH_RADIUS_MILES = 3958.7613


def normalize_whitespace(value: str) -> str:
    """Trim outer whitespace and collapse internal whitespace runs to single spaces."""
    return " ".join(value.strip().split())


def normalize_text(value: str) -> str:
    """Normalize text for case-insensitive matching."""
    return normalize_whitespace(value).casefold()


def _normalize_name_with_suffix_re(name: str, suffix_re: re.Pattern[str]) -> str:
    """Strip parentheticals, suffixes matching suffix_re, prefixes, punctuation, and abbrevs."""
    cleaned = normalize_whitespace(name)
    cleaned = _PARENTHETICAL_RE.sub("", cleaned).strip()
    while True:
        updated = suffix_re.sub("", cleaned).strip()
        if updated == cleaned:
            break
        cleaned = updated
    cleaned = _LEADING_TYPE_RE.sub("", cleaned).strip()
    cleaned = _PUNCT_TO_SPACE_RE.sub(" ", cleaned)
    tokens = [
        _ABBREV_CANONICAL.get(token, token)
        for token in normalize_whitespace(cleaned).casefold().split()
    ]
    return " ".join(tokens)


def normalize_place_name(name: str) -> str:
    """Normalize a US place name across Census Gazetteer and street-CSV conventions."""
    return _normalize_name_with_suffix_re(name, _SUFFIX_RE)


def normalize_subdivision_name(name: str) -> str:
    """Normalize a US Census county subdivision (MCD/CCD) name."""
    return _normalize_name_with_suffix_re(name, _MCD_SUFFIX_RE)


def extract_consolidated_primary_name(
    raw_name: str, *, funcstat: str = "", lsad: str = ""
) -> str | None:
    """Return normalized primary city name for consolidated city-county entries, else None."""
    lowered = raw_name.casefold()
    is_consolidated = (
        funcstat.upper() == "F"
        or lsad.upper() == "UC"
        or "(balance)" in lowered
        or any(
            marker in lowered
            for marker in (
                "consolidated government",
                "metropolitan government",
                "unified government",
                "metro government",
                "urban county",
                "county",
            )
        )
    )
    if not is_consolidated:
        return None
    head = re.split(r"[-/,]", raw_name, maxsplit=1)[0]
    normalized_head = normalize_place_name(head)
    full_normalized = normalize_place_name(raw_name)
    if not normalized_head or normalized_head == full_normalized:
        return None
    return normalized_head


def haversine_miles(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Return great-circle distance in statute miles between two WGS84 coordinates."""
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lng2 - lng1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2.0 * EARTH_RADIUS_MILES * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
