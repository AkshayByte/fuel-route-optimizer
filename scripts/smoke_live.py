"""Live smoke script hitting real HeiGIT ORS and local SQLite Station DB."""

import json
import os
import statistics
import sys
from decimal import Decimal
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

import numpy as np  # noqa: E402
from django.conf import settings  # noqa: E402
from django.core.cache import cache  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402

from fuel.models import RouteCache  # noqa: E402
from fuel.services.corridor import find_corridor_stations  # noqa: E402
from fuel.services.verify import verify_plan  # noqa: E402


def main() -> None:
    """Run live smoke routes, verify invariants, and print latency + station-quality tables."""
    cache.clear()
    RouteCache.objects.all().delete()

    client = APIClient()
    cases = [
        ("Dallas, TX -> Seattle, WA (cold)", "Dallas, TX", "Seattle, WA"),
        ("Miami, FL -> Los Angeles, CA", "Miami, FL", "Los Angeles, CA"),
        ("New York, NY -> Boston, MA", "New York, NY", "Boston, MA"),
        ("Dallas, TX -> Seattle, WA (repeat)", "Dallas, TX", "Seattle, WA"),
    ]

    smoke_rows: list[str] = []
    quality_rows: list[str] = []
    dallas_seattle_bytes = 0

    for label, start, finish in cases:
        resp = client.post(
            "/api/route/",
            {"start": start, "finish": finish},
            format="json",
            HTTP_HOST="localhost",
        )
        if resp.status_code != 200:
            smoke_rows.append(f"{label:<38} {resp.status_code:>6} ERROR: {resp.json()}")
            continue

        data = resp.json()
        try:
            verify_plan(
                data,
                range_miles=float(settings.VEHICLE_MAX_RANGE_MILES),
                mpg=float(settings.VEHICLE_MPG),
                initial_fuel_miles=float(settings.INITIAL_FUEL_MILES),
            )
            verify_status = "PASS"
        except AssertionError as exc:
            verify_status = f"FAIL ({exc})"

        smoke_rows.append(
            f"{label:<38} {resp.status_code:>6} "
            f"{data['route']['distance_miles']:>10.2f} "
            f"{data['totals']['fuel_stops_count']:>5} "
            f"{data['totals']['total_fuel_cost']:>9} "
            f"{data['meta']['external_calls']:>5} "
            f"{str(data['meta']['cached']):>6} "
            f"{data['meta']['elapsed_ms']:>11.2f} "
            f"{data['meta']['provider_ms']:>9.2f} "
            f"{verify_status:>6}"
        )

        if label == "Dallas, TX -> Seattle, WA (cold)":
            dallas_seattle_bytes = len(json.dumps(data).encode("utf-8"))

        if "(repeat)" not in label:
            stops = data["fuel_stops"]
            exact_cnt = sum(1 for s in stops if s["location_precision"] == "exact")
            cent_cnt = sum(1 for s in stops if s["location_precision"] == "city_centroid")
            offsets = [float(s["offset_miles"]) for s in stops]
            mean_off = statistics.mean(offsets) if offsets else 0.0
            max_off = max(offsets) if offsets else 0.0
            total_gal = Decimal(str(data["totals"]["total_gallons_purchased"]))
            avg_paid = (
                Decimal(data["totals"]["total_fuel_cost"]) / total_gal
                if total_gal > 0
                else Decimal("0.000")
            )

            # Compute average price of ALL corridor stations along this route for comparison.
            line_pts = np.asarray(
                [[lat, lng] for lng, lat in data["route"]["geometry"]["coordinates"]],
                dtype=np.float64,
            )
            corridor = find_corridor_stations(line_pts, float(data["route"]["distance_miles"]))
            corr_avg = (
                sum((c.price for c in corridor), Decimal("0")) / Decimal(len(corridor))
                if corridor
                else Decimal("0.000")
            )
            quality_rows.append(
                f"{label:<34} {len(stops):>5} {exact_cnt:>5} {cent_cnt:>8} "
                f"{mean_off:>8.2f} {max_off:>8.2f} "
                f"{avg_paid:>9.3f} {corr_avg:>12.3f} ({len(corridor)} corr)"
            )

    header = (
        f"{'Route':<38} {'Status':>6} {'Dist(mi)':>10} {'Stops':>5} "
        f"{'Cost($)':>9} {'Calls':>5} {'Cached':>6} {'Elapsed(ms)':>11} "
        f"{'Prov(ms)':>9} {'Verify':>6}"
    )
    print(header)
    print("-" * len(header))
    for row in smoke_rows:
        print(row)

    print(f"\nDallas -> Seattle response size (after deduplication): {dallas_seattle_bytes} bytes")

    q_header = (
        f"\n{'Route':<34} {'Stops':>5} {'Exact':>5} {'Centroid':>8} "
        f"{'MeanOff':>8} {'MaxOff':>8} {'Paid($/g)':>9} {'CorrAvg($/g)':>12}"
    )
    print(q_header)
    print("-" * len(q_header))
    for row in quality_rows:
        print(row)


if __name__ == "__main__":
    main()
