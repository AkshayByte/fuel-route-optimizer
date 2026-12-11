"""Tests for the Phase 2 data pipeline commands and normalization helpers."""

import csv
import math
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command

from fuel.management.commands.geocode_stations import geocode_stations_csv
from fuel.management.commands.import_geocoded import import_geocoded_csv
from fuel.management.commands.load_county_subdivisions import import_subdivisions
from fuel.management.commands.load_places import import_places, parse_gazetteer_places
from fuel.management.commands.load_stations import clean_stations_csv
from fuel.models import CountySubdivision, GeocodeQuality, Place, Station
from fuel.services.normalization import normalize_place_name, normalize_subdivision_name


def test_normalize_place_name_strips_suffixes_and_casefolds() -> None:
    """Suffixes like city, town, village, CDP, borough, municipality are stripped."""
    assert normalize_place_name("Dallas city") == "dallas"
    assert normalize_place_name("Big Cabin town") == "big cabin"
    assert normalize_place_name("Oak Park village") == "oak park"
    assert normalize_place_name("Bethesda CDP") == "bethesda"
    assert normalize_place_name("State College borough") == "state college"
    assert normalize_place_name("Anchorage municipality") == "anchorage"
    assert normalize_place_name("Indianapolis city (balance)") == "indianapolis"
    assert normalize_place_name("Sitka city and borough") == "sitka"


def test_load_stations_filters_canada_and_dedupes_lowest_price(tmp_path: Path) -> None:
    """Exclude Canadian provinces, dedupe OPIS IDs by lowest price, then collapse same address."""
    raw_csv = tmp_path / "raw.csv"
    clean_csv = tmp_path / "stations_clean.csv"

    rows = [
        # Canadian rows (excluded)
        ["100", "Petro Canada", "100 Main St", "Toronto", "ON", "1", "4.500"],
        ["101", "Husky", "200 Hwy 1", "Calgary", "AB", "1", "4.200"],
        # Duplicate OPIS ID 200 with conflicting prices (keep 3.199)
        ["200", "Pilot #200", "100 Interstate Dr", "Dallas", "TX", "1", "3.499"],
        ["200", "Pilot #200", "100 Interstate Dr", "Dallas", "TX", "2", "3.199"],
        # Exact duplicate of OPIS ID 201
        ["201", "Loves #201", "500 Hwy 80", "Abilene", "TX", "1", "3.299"],
        ["201", "Loves #201", "500 Hwy 80", "Abilene", "TX", "1", "3.299"],
        # Distinct OPIS ID 202 sharing normalized address with 201, cheaper price (keep 202)
        ["202", "Loves Travel", "  500  HWY 80 ", "abilene", "TX", "3", "3.099"],
    ]

    with raw_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "OPIS Truckstop ID",
                "Truckstop Name",
                "Address",
                "City",
                "State",
                "Rack ID",
                "Retail Price",
            ]
        )
        writer.writerows(rows)

    stats = clean_stations_csv(raw_csv, clean_csv)

    assert stats.total_rows == 7
    assert stats.dropped_canada == 2
    assert stats.dropped_opis_duplicates == 2
    assert stats.exact_duplicate_rows == 1
    assert stats.conflicting_price_opis_ids == 1
    assert stats.dropped_location_duplicates == 1
    assert stats.kept_rows == 2

    with clean_csv.open("r", encoding="utf-8", newline="") as handle:
        result = list(csv.DictReader(handle))

    assert [(r["opis_id"], r["price"]) for r in result] == [
        ("200", "3.199"),
        ("202", "3.099"),
    ]


@pytest.mark.django_db
def test_load_places_tab_fixture_prefers_incorporated_and_is_idempotent(tmp_path: Path) -> None:
    """Tab-delimited Gazetteer fixture strips header whitespace and upserts idempotently."""
    gaz_path = tmp_path / "gaz_places_tab.txt"
    gaz_content = (
        "USPS\tGEOID\tNAME\tLSAD\tFUNCSTAT\tALAND\tINTPTLAT\tINTPTLONG   \n"
        "TX\t4869596\tSpringfield CDP\t57\tS\t5000000\t31.0000\t-97.0000\n"
        "TX\t4869597\tSpringfield city\t25\tA\t1000000\t31.1111\t-97.1111\n"
        "OK\t4048350\tMidway CDP\t57\tS\t1000\t35.1000\t-96.1000\n"
        "OK\t4048351\tMidway CDP\t57\tS\t9000\t35.2000\t-96.2000\n"
        "ON\t9900001\tToronto city\t25\tA\t1000\t43.6500\t-79.3800\n"
    )
    gaz_path.write_text(gaz_content, encoding="utf-8")

    candidates, stats = parse_gazetteer_places(gaz_path)
    assert stats.total_rows == 5
    assert stats.skipped_non_us_or_invalid == 1
    assert stats.deduped_collisions == 2
    assert len(candidates) == 2

    # First import
    import_places(gaz_path)
    # Second import (idempotent upsert)
    import_places(gaz_path)

    assert Place.objects.count() == 2
    springfield = Place.objects.get(name="springfield", state="TX")
    assert springfield.lat == pytest.approx(31.1111)
    assert springfield.lng == pytest.approx(-97.1111)

    midway = Place.objects.get(name="midway", state="OK")
    assert midway.lat == pytest.approx(35.2)
    assert midway.lng == pytest.approx(-96.2)


@pytest.mark.django_db
def test_load_places_pipe_fixture_and_geoid_fips_fallback(tmp_path: Path) -> None:
    """Pipe-delimited Gazetteer fixture parses cleanly and derives state from GEOID if needed."""
    gaz_path = tmp_path / "gaz_places_pipe.txt"
    gaz_content = (
        "GEOID|NAME|LSAD|ALAND|INTPTLAT|INTPTLONG\n"
        "4819000|Dallas city|25|880000000|32.7935|-96.7667\n"
        "4006050|Big Cabin town|43|5500000|36.5442|-95.2216\n"
    )
    gaz_path.write_text(gaz_content, encoding="utf-8")

    stats = import_places(gaz_path)
    assert stats.total_rows == 2
    assert stats.upserted == 2
    dallas = Place.objects.get(name="dallas", state="TX")
    assert dallas.lat == pytest.approx(32.7935)
    assert dallas.lng == pytest.approx(-96.7667)
    big_cabin = Place.objects.get(name="big cabin", state="OK")
    assert big_cabin.lat == pytest.approx(36.5442)


def test_load_places_fails_loudly_on_unknown_delimiter(tmp_path: Path) -> None:
    """Reject files whose header is neither pipe- nor tab-delimited with required columns."""
    bad_path = tmp_path / "bad_gaz.txt"
    bad_path.write_text("USPS,GEOID,NAME,LSAD,ALAND,INTPTLAT,INTPTLONG\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Could not detect Gazetteer delimiter"):
        parse_gazetteer_places(bad_path)


@pytest.mark.django_db
def test_import_geocoded_skips_failed_and_is_idempotent(tmp_path: Path) -> None:
    """import_geocoded excludes failed rows and updates existing stations on re-run."""
    geocoded_csv = tmp_path / "stations_geocoded.csv"
    header = [
        "opis_id",
        "name",
        "address",
        "city",
        "state",
        "price",
        "lat",
        "lng",
        "geocode_quality",
    ]
    with geocoded_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerow(
            ["10", "Pilot", "100 Main St", "Dallas", "TX", "3.199", "32.77", "-96.80", "exact"]
        )
        writer.writerow(
            [
                "11",
                "Loves",
                "I-44 Exit 283",
                "Big Cabin",
                "OK",
                "3.299",
                "36.54",
                "-95.22",
                "city_centroid",
            ]
        )
        writer.writerow(["12", "Ghost", "Nowhere", "Unknown", "TX", "3.499", "", "", "failed"])

    stats_first = import_geocoded_csv(geocoded_csv)
    assert stats_first.skipped_failed == 1
    assert stats_first.exact_count == 1
    assert stats_first.city_centroid_count == 1
    assert stats_first.upserted == 2
    assert Station.objects.count() == 2

    # Update price in CSV and re-import to verify idempotent upsert
    with geocoded_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerow(
            ["10", "Pilot", "100 Main St", "Dallas", "TX", "2.999", "32.77", "-96.80", "exact"]
        )
        writer.writerow(
            [
                "11",
                "Loves",
                "I-44 Exit 283",
                "Big Cabin",
                "OK",
                "3.299",
                "36.54",
                "-95.22",
                "city_centroid",
            ]
        )

    import_geocoded_csv(geocoded_csv)
    assert Station.objects.count() == 2
    station_10 = Station.objects.get(opis_id=10)
    assert station_10.price == Decimal("2.999")
    assert station_10.geocode_quality == GeocodeQuality.EXACT


REAL_PROBE_RESPONSE = "\n".join(
    [
        '"1","4600 Silver Hill Rd, Washington, DC, ","Match","Exact",'
        '"4600 SILVER HILL RD, WASHINGTON, DC, 20233",'
        '"-76.92836638093,38.84505589808","657091557","L"',
        '"2","1600 Pennsylvania Ave NW, Washington, DC, ","Match","Exact",'
        '"1600 PENNSYLVANIA AVE NW, WASHINGTON, DC, 20500",'
        '"-77.035189204737,38.898702605246","76225813","L"',
        '"3","I-44 EXIT 283 & US-69, Big Cabin, OK, ","No_Match"',
        '"4","1000 Main St, Dallas, TX, ","Match","Exact",'
        '"1000 MAIN ST, DALLAS, TX, 75202","-96.80361089758,32.77964269801","102910076","R"',
        '"5","99999 Nonexistent Hwy, Nowhere, ZZ, ","No_Match"',
    ]
)


def _write_clean_csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["opis_id", "name", "address", "city", "state", "price"])
        writer.writerows(rows)


def _mock_post_response(text: str, status_code: int = 200) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    return resp


@pytest.mark.django_db
def test_geocode_stations_probe_fixture_and_resume(tmp_path: Path) -> None:
    """Verify real 5-row probe fixture handling, CSV quoting, and resumability."""
    Place.objects.create(name="washington", state="DC", lat=38.9041, lng=-77.0171)
    Place.objects.create(name="big cabin", state="OK", lat=36.5442, lng=-95.2216)
    Place.objects.create(name="dallas", state="TX", lat=32.7935, lng=-96.7667)

    clean_csv = tmp_path / "stations_clean.csv"
    geocoded_csv = tmp_path / "stations_geocoded.csv"
    _write_clean_csv(
        clean_csv,
        [
            ["1", "Station 1", "4600 Silver Hill Rd", "Washington", "DC", "3.100"],
            ["2", "Station 2", "1600 Pennsylvania Ave NW", "Washington", "DC", "3.200"],
            ["3", "Station 3", "I-44, EXIT 283 & US-69", "Big Cabin", "OK", "3.050"],
            ["4", "Station 4", "1000 Main St", "Dallas", "TX", "2.990"],
            ["5", "Station 5", "99999 Nonexistent Hwy", "Nowhere", "ZZ", "3.500"],
        ],
    )

    with patch(
        "fuel.management.commands.geocode_stations.requests.post",
        return_value=_mock_post_response(REAL_PROBE_RESPONSE),
    ) as mock_post:
        stats = geocode_stations_csv(clean_csv, geocoded_csv, sleep_fn=lambda _: None)

    assert mock_post.call_count == 1
    uploaded_bytes = mock_post.call_args.kwargs["files"]["addressFile"][1]
    assert b'"I-44, EXIT 283 & US-69"' in uploaded_bytes

    assert stats.total == 5
    assert stats.exact == 3
    assert stats.city_centroid == 1
    assert stats.failed == 1

    with geocoded_csv.open("r", encoding="utf-8", newline="") as handle:
        by_id = {row["opis_id"]: row for row in csv.DictReader(handle)}

    # Check lng,lat inversion was corrected to lat,lng
    assert float(by_id["1"]["lat"]) == pytest.approx(38.845056, abs=1e-5)
    assert float(by_id["1"]["lng"]) == pytest.approx(-76.928366, abs=1e-5)
    assert by_id["1"]["geocode_quality"] == "exact"
    assert by_id["3"]["geocode_quality"] == "city_centroid"
    assert float(by_id["3"]["lat"]) == pytest.approx(36.5442)
    assert by_id["5"]["geocode_quality"] == "failed"
    assert by_id["5"]["lat"] == ""

    # Append a 6th station and re-run to verify resume skips IDs 1..5
    _write_clean_csv(
        clean_csv,
        [
            ["1", "Station 1", "4600 Silver Hill Rd", "Washington", "DC", "3.100"],
            ["2", "Station 2", "1600 Pennsylvania Ave NW", "Washington", "DC", "3.200"],
            ["3", "Station 3", "I-44, EXIT 283 & US-69", "Big Cabin", "OK", "3.050"],
            ["4", "Station 4", "1000 Main St", "Dallas", "TX", "2.990"],
            ["5", "Station 5", "99999 Nonexistent Hwy", "Nowhere", "ZZ", "3.500"],
            ["6", "Station 6", "100 Oak St", "Big Cabin", "OK", "3.150"],
        ],
    )
    tie_response = '"6","100 Oak St, Big Cabin, OK, ","Tie"\n'
    with patch(
        "fuel.management.commands.geocode_stations.requests.post",
        return_value=_mock_post_response(tie_response),
    ) as mock_post_resume:
        resumed_stats = geocode_stations_csv(clean_csv, geocoded_csv, sleep_fn=lambda _: None)

    assert mock_post_resume.call_count == 1
    resumed_payload = mock_post_resume.call_args.kwargs["files"]["addressFile"][1].decode("utf-8")
    assert resumed_payload.strip() == "6,100 Oak St,Big Cabin,OK,"
    assert resumed_stats.resumed_skipped == 5
    assert resumed_stats.total == 6
    assert resumed_stats.city_centroid == 2


@pytest.mark.django_db
def test_geocode_stations_guards_state_mismatch_and_distance_thresholds(tmp_path: Path) -> None:
    """Verify state-mismatch and Exact (>40mi) / Non_Exact (>15mi) distance downgrades."""
    # Centroid for Dallas, TX ~ (32.7935, -96.7667)
    Place.objects.create(name="dallas", state="TX", lat=32.7935, lng=-96.7667)
    Place.objects.create(name="austin", state="TX", lat=30.2672, lng=-97.7431)

    clean_csv = tmp_path / "stations_clean.csv"
    geocoded_csv = tmp_path / "stations_geocoded.csv"
    _write_clean_csv(
        clean_csv,
        [
            # 10: state mismatch (CSV says TX, matched address says OK) -> city_centroid
            ["10", "S10", "100 Main St", "Dallas", "TX", "3.100"],
            # 11: Exact match ~65 miles from Dallas centroid (>40mi) -> city_centroid
            ["11", "S11", "200 Main St", "Dallas", "TX", "3.100"],
            # 12: Non_Exact match ~20 miles from Austin centroid (>15mi) -> city_centroid
            ["12", "S12", "300 Main St", "Austin", "TX", "3.100"],
            # 13: Non_Exact match ~5 miles from Austin centroid (<=15mi) -> exact
            ["13", "S13", "400 Main St", "Austin", "TX", "3.100"],
            # 14: Exact match with NO Place centroid, passes state check -> exact
            ["14", "S14", "500 Main St", "Ruralville", "TX", "3.100"],
            # 15: State mismatch with NO Place centroid -> failed
            ["15", "S15", "600 Main St", "Ruralville", "TX", "3.100"],
        ],
    )

    mock_response = "\n".join(
        [
            '"10","100 Main St, Dallas, TX, ","Match","Exact",'
            '"100 MAIN ST, DALLAS, OK, 73000","-96.7667,32.7935","1","L"',
            '"11","200 Main St, Dallas, TX, ","Match","Exact",'
            '"200 MAIN ST, DALLAS, TX, 75201","-96.7667,33.7500","2","L"',
            '"12","300 Main St, Austin, TX, ","Match","Non_Exact",'
            '"300 MAIN ST, AUSTIN, TX, 78701","-97.7431,30.5600","3","L"',
            '"13","400 Main St, Austin, TX, ","Match","Non_Exact",'
            '"400 MAIN ST, AUSTIN, TX, 78701","-97.7431,30.3300","4","L"',
            '"14","500 Main St, Ruralville, TX, ","Match","Exact",'
            '"500 MAIN ST, RURALVILLE, TX, 76000","-97.1000,31.5000","5","L"',
            '"15","600 Main St, Ruralville, TX, ","Match","Exact",'
            '"600 MAIN ST, RURALVILLE, OK, 73000","-97.1000,31.5000","6","L"',
        ]
    )

    with patch(
        "fuel.management.commands.geocode_stations.requests.post",
        return_value=_mock_post_response(mock_response),
    ):
        stats = geocode_stations_csv(clean_csv, geocoded_csv, sleep_fn=lambda _: None)

    assert stats.downgrade_state_mismatch == 2
    assert stats.downgrade_distance_exact == 1
    assert stats.downgrade_distance_non_exact == 1
    assert stats.exact == 2
    assert stats.city_centroid == 3
    assert stats.failed == 1

    with geocoded_csv.open("r", encoding="utf-8", newline="") as handle:
        by_id = {row["opis_id"]: row for row in csv.DictReader(handle)}

    assert by_id["10"]["geocode_quality"] == "city_centroid"
    assert by_id["11"]["geocode_quality"] == "city_centroid"
    assert by_id["12"]["geocode_quality"] == "city_centroid"
    assert by_id["13"]["geocode_quality"] == "exact"
    assert by_id["14"]["geocode_quality"] == "exact"
    assert by_id["15"]["geocode_quality"] == "failed"


@pytest.mark.django_db
def test_normalization_variants_and_consolidated_places(tmp_path: Path) -> None:
    """Verify St./Saint, Ft./Fort, Mt./Mount, Town of, consolidated, and space variants."""
    assert normalize_place_name("St. Louis city") == "saint louis"
    assert normalize_place_name("Saint Louis") == "saint louis"
    assert normalize_place_name("Ste. Genevieve city") == "sainte genevieve"
    assert normalize_place_name("Ft. Worth city") == "fort worth"
    assert normalize_place_name("Mt. Vernon city") == "mount vernon"
    assert normalize_place_name("Town of Pecos city") == "pecos"
    assert normalize_place_name("Winston-Salem city") == "winston salem"
    assert normalize_place_name("Winston Salem") == "winston salem"

    gaz_path = tmp_path / "gaz.txt"
    gaz_path.write_text(
        "\n".join(
            [
                "USPS|GEOID|NAME|LSAD|FUNCSTAT|ALAND|ALAND_SQMI|INTPTLAT|INTPTLONG",
                "TN|4752006|Nashville-Davidson metropolitan government (balance)"
                "|00|F|1232000000|475.8|36.17|-86.78",
                "KY|2148006|Louisville/Jefferson County metro government (balance)"
                "|00|F|985000000|380.4|38.22|-85.74",
                "KY|2148000|Louisville city|25|N|160000000|61.8|38.25|-85.76",
                "GA|1304204|Augusta-Richmond County consolidated government (balance)"
                "|00|F|783000000|302.3|33.47|-81.97",
                "IN|1836003|Indianapolis city (balance)|25|A|936000000|361.4|39.77|-86.15",
                "MO|2965000|St. Louis city|25|A|160000000|61.8|38.63|-90.20",
                "AL|0145112|McCalla CDP|57|S|30000000|11.58|33.34|-87.01",
                "TX|4856444|Town of Pecos city|25|A|19000000|7.34|31.42|-103.49",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    import_places(gaz_path)

    # Standalone Louisville city (38.25) beats consolidated Louisville/Jefferson County (38.22)
    assert Place.objects.get(name="louisville", state="KY").lat == pytest.approx(38.25)
    assert Place.objects.get(name="nashville", state="TN").lat == pytest.approx(36.17)
    assert Place.objects.get(name="augusta", state="GA").lat == pytest.approx(33.47)
    assert Place.objects.get(name="indianapolis", state="IN").lat == pytest.approx(39.77)
    assert Place.objects.get(name="saint louis", state="MO").lat == pytest.approx(38.63)
    assert Place.objects.get(name="pecos", state="TX").lat == pytest.approx(31.42)

    clean_csv = tmp_path / "clean.csv"
    geocoded_csv = tmp_path / "geocoded.csv"
    _write_clean_csv(
        clean_csv,
        [
            ["1", "S1", "I-40", "Nashville", "TN", "3.100"],
            ["2", "S2", "I-20", "Augusta", "GA", "3.100"],
            ["3", "S3", "I-70", "Saint Louis", "MO", "3.100"],
            ["4", "S4", "I-20", "Mc Calla", "AL", "3.100"],
            ["5", "S5", "I-20", "Pecos", "TX", "3.100"],
        ],
    )
    no_matches = "\n".join(f'"{i}","addr","No_Match"' for i in range(1, 6))
    with patch(
        "fuel.management.commands.geocode_stations.requests.post",
        return_value=_mock_post_response(no_matches),
    ):
        stats = geocode_stations_csv(clean_csv, geocoded_csv, sleep_fn=lambda _: None)

    assert stats.failed == 0
    assert stats.city_centroid == 5


def test_dedupe_lowest_price_both_orders(tmp_path: Path) -> None:
    """Surviving row for duplicate OPIS ID or shared normalized address is strictly lowest price."""
    raw_csv = tmp_path / "raw_orders.csv"
    clean_csv = tmp_path / "clean_orders.csv"
    with raw_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
                "OPIS Truckstop ID",
                "Truckstop Name",
                "Address",
                "City",
                "State",
                "Rack ID",
                "Retail Price",
            ]
        )
        # Same OPIS ID 10: low then high (must keep 2.899)
        writer.writerow(["10", "LowFirst", "100 Elm St", "Austin", "TX", "1", "2.899"])
        writer.writerow(["10", "LowFirst", "100 Elm St", "Austin", "TX", "2", "3.499"])
        # Same OPIS ID 20: high then low (must keep 2.799)
        writer.writerow(["20", "HighFirst", "200 Oak St", "Waco", "TX", "1", "3.599"])
        writer.writerow(["20", "HighFirst", "200 Oak St", "Waco", "TX", "2", "2.799"])
        # Shared normalized address with different OPIS IDs: low (30) then high (31)
        writer.writerow(["30", "Cheaper", "300 Pine St", "Dallas", "TX", "1", "2.699"])
        writer.writerow(["31", "Pricier", "  300   PINE  ST ", "dallas", "TX", "2", "3.199"])
        # Shared normalized address with different OPIS IDs: high (40) then low (41)
        writer.writerow(["40", "Pricier2", "400 Maple Ave", "Tulsa", "OK", "1", "3.399"])
        writer.writerow(["41", "Cheaper2", "400 maple ave", "TULSA", "OK", "2", "2.599"])

    stats = clean_stations_csv(raw_csv, clean_csv)
    assert stats.dropped_opis_duplicates == 2
    assert stats.dropped_location_duplicates == 2
    assert stats.kept_rows == 4

    with clean_csv.open("r", encoding="utf-8", newline="") as handle:
        by_id = {int(r["opis_id"]): r["price"] for r in csv.DictReader(handle)}

    assert by_id == {10: "2.899", 20: "2.799", 30: "2.699", 41: "2.599"}


@pytest.mark.django_db
def test_location_uncertainty_exact_centroid_and_cap(tmp_path: Path) -> None:
    """Verify exact=0.5, small centroid=sqrt(aland_sqmi/pi), and large centroid capped at 12.0."""
    # Small city: aland_sqmi = 12.56637 -> sqrt(12.56637 / pi) ~= 2.0 miles
    Place.objects.create(
        name="smallville", state="TX", lat=31.0, lng=-97.0, aland_sqmi=4.0 * math.pi
    )
    # Huge consolidated city: aland_sqmi = 900.0 -> sqrt(900 / pi) ~= 16.9 -> capped at 12.0
    Place.objects.create(name="megacity", state="TX", lat=32.0, lng=-96.0, aland_sqmi=900.0)

    clean_csv = tmp_path / "clean.csv"
    geocoded_csv = tmp_path / "geocoded.csv"
    _write_clean_csv(
        clean_csv,
        [
            ["1", "ExactStation", "100 Main St", "Smallville", "TX", "3.100"],
            ["2", "SmallCentroid", "I-35", "Smallville", "TX", "3.200"],
            ["3", "BigCentroid", "I-20", "Megacity", "TX", "3.300"],
        ],
    )
    mock_resp = "\n".join(
        [
            '"1","100 Main St, Smallville, TX, ","Match","Exact",'
            '"100 MAIN ST, SMALLVILLE, TX, 76000","-97.0000,31.0000","1","L"',
            '"2","I-35, Smallville, TX, ","No_Match"',
            '"3","I-20, Megacity, TX, ","No_Match"',
        ]
    )
    with patch(
        "fuel.management.commands.geocode_stations.requests.post",
        return_value=_mock_post_response(mock_resp),
    ):
        geocode_stations_csv(clean_csv, geocoded_csv, sleep_fn=lambda _: None)

    import_geocoded_csv(geocoded_csv)
    assert Station.objects.get(opis_id=1).uncertainty_miles == pytest.approx(0.5)
    assert Station.objects.get(opis_id=2).uncertainty_miles == pytest.approx(2.0, abs=1e-3)
    assert Station.objects.get(opis_id=3).uncertainty_miles == pytest.approx(12.0)


@pytest.mark.django_db
def test_bootstrap_data_idempotent_on_fixtures(tmp_path: Path) -> None:
    """bootstrap_data runs migrate, load_places, load_county_subdivisions, and import_geocoded."""
    gaz_path = tmp_path / "gaz.txt"
    gaz_path.write_text(
        "USPS|GEOID|NAME|LSAD|FUNCSTAT|ALAND|ALAND_SQMI|INTPTLAT|INTPTLONG\n"
        "TX|4819000|Dallas city|25|A|880000000|339.7|32.7935|-96.7667\n",
        encoding="utf-8",
    )
    cousub_path = tmp_path / "cousub.txt"
    cousub_path.write_text(
        "USPS|GEOID|NAME|FUNCSTAT|ALAND|ALAND_SQMI|INTPTLAT|INTPTLONG\n"
        "NJ|3400342750|Mahwah township|A|66500000|25.67|41.088|-74.165\n",
        encoding="utf-8",
    )
    geocoded_csv = tmp_path / "stations_geocoded.csv"
    with geocoded_csv.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(
            [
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
        )
        writer.writerow(
            [
                "100",
                "Pilot",
                "100 Main St",
                "Dallas",
                "TX",
                "3.199",
                "32.78",
                "-96.80",
                "exact",
                "0.5000",
            ]
        )
        writer.writerow(["101", "Ghost", "Nowhere", "Unknown", "TX", "3.299", "", "", "failed", ""])

    call_command(
        "bootstrap_data",
        places_path=gaz_path,
        cousubs_path=cousub_path,
        geocoded_path=geocoded_csv,
        verbosity=0,
    )
    call_command(
        "bootstrap_data",
        places_path=gaz_path,
        cousubs_path=cousub_path,
        geocoded_path=geocoded_csv,
        verbosity=0,
    )

    assert Place.objects.count() == 1
    assert CountySubdivision.objects.count() == 1
    assert Station.objects.count() == 1
    assert Station.objects.get(opis_id=100).uncertainty_miles == pytest.approx(0.5)


@pytest.mark.django_db
def test_county_subdivision_unambiguous_ambiguous_fallback_order_and_reuse(tmp_path: Path) -> None:
    """Verify MCD suffix normalization, unambiguous vs ambiguous MCD, fallback order, and reuse."""
    assert normalize_subdivision_name("Mahwah township") == "mahwah"
    assert normalize_subdivision_name("Autaugaville CCD") == "autaugaville"
    assert normalize_subdivision_name("North Aroostook UT") == "north aroostook"
    assert normalize_subdivision_name("Oak Precinct") == "oak"

    cousub_path = tmp_path / "cousub.txt"
    cousub_path.write_text(
        "\n".join(
            [
                "USPS|GEOID|NAME|FUNCSTAT|ALAND|ALAND_SQMI|INTPTLAT|INTPTLONG",
                # Unambiguous NJ township (area = 4*pi sqmi -> uncertainty ~= 2.0 mi)
                f"NJ|3400342750|Mahwah township|A|1000000|{4.0 * math.pi:.6f}|41.0880|-74.1650",
                # Unambiguous PA township, also present in Place to verify Place wins
                "PA|4200100001|Springfield township|A|1000000|10.0|40.1111|-75.1111",
                # Ambiguous PA township: appears twice in PA
                "PA|4200100002|Liberty township|A|1000000|15.0|40.2000|-77.2000",
                "PA|4200100003|Liberty township|A|2000000|20.0|41.3000|-78.3000",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    sub_stats = import_subdivisions(cousub_path)
    assert sub_stats.unambiguous_names == 2
    assert sub_stats.ambiguous_names == 1
    assert CountySubdivision.objects.get(name="liberty", state="PA").is_ambiguous is True

    # Place entry for Springfield, PA has different coords from Springfield township
    Place.objects.create(
        name="springfield", state="PA", lat=39.9300, lng=-75.3200, aland_sqmi=4.0 * math.pi
    )

    clean_csv = tmp_path / "clean.csv"
    geocoded_csv = tmp_path / "geocoded.csv"
    _write_clean_csv(
        clean_csv,
        [
            # 1: Census Exact match -> stays exact (0.5 mi)
            ["1", "ExactOne", "100 Main St", "Springfield", "PA", "3.100"],
            # 2: No_Match, exists in BOTH Place and MCD -> Place wins (39.93, -75.32)
            ["2", "PlaceWins", "I-95", "Springfield", "PA", "3.200"],
            # 3: No_Match, unambiguous MCD (Mahwah, NJ) -> resolves via MCD (41.088, -74.165)
            ["3", "UnambigMCD", "Rt 17", "Mahwah", "NJ", "3.300"],
            # 4: No_Match, ambiguous MCD (Liberty, PA) -> stays failed
            ["4", "AmbigMCD", "US-15", "Liberty", "PA", "3.400"],
        ],
    )
    mock_resp = "\n".join(
        [
            '"1","100 Main St, Springfield, PA, ","Match","Exact",'
            '"100 MAIN ST, SPRINGFIELD, PA, 19064","-75.3200,39.9300","1","L"',
            '"2","I-95, Springfield, PA, ","No_Match"',
            '"3","Rt 17, Mahwah, NJ, ","No_Match"',
            '"4","US-15, Liberty, PA, ","No_Match"',
        ]
    )
    with patch(
        "fuel.management.commands.geocode_stations.requests.post",
        return_value=_mock_post_response(mock_resp),
    ):
        stats = geocode_stations_csv(clean_csv, geocoded_csv, sleep_fn=lambda _: None)

    assert stats.exact == 1
    assert stats.city_centroid == 2
    assert stats.failed == 1

    with geocoded_csv.open("r", encoding="utf-8", newline="") as handle:
        by_id = {row["opis_id"]: row for row in csv.DictReader(handle)}

    assert by_id["1"]["geocode_quality"] == "exact"
    assert float(by_id["1"]["uncertainty_miles"]) == pytest.approx(0.5)
    # Place wins over MCD
    assert by_id["2"]["geocode_quality"] == "city_centroid"
    assert float(by_id["2"]["lat"]) == pytest.approx(39.9300)
    # Unambiguous MCD resolves with uncertainty ~= 2.0
    assert by_id["3"]["geocode_quality"] == "city_centroid"
    assert float(by_id["3"]["lat"]) == pytest.approx(41.0880)
    assert float(by_id["3"]["uncertainty_miles"]) == pytest.approx(2.0, abs=1e-3)
    # Ambiguous MCD stays failed
    assert by_id["4"]["geocode_quality"] == "failed"

    # Verify --reuse-census makes 0 requests.post calls and preserves exact + re-runs fallback
    with patch("fuel.management.commands.geocode_stations.requests.post") as mock_no_call:
        reused_stats = geocode_stations_csv(clean_csv, geocoded_csv, reuse_census=True)
    assert mock_no_call.call_count == 0
    assert reused_stats.exact == 1
    assert reused_stats.city_centroid == 2
    assert reused_stats.failed == 1
