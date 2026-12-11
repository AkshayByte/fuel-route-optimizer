"""Live end-to-end smoke script hitting real HeiGIT ORS and the local SQLite Station DB."""

import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

import django  # noqa: E402

django.setup()

from django.core.cache import cache  # noqa: E402
from rest_framework.test import APIClient  # noqa: E402

from fuel.models import RouteCache  # noqa: E402


def main() -> None:
    """Run four representative route requests against live ORS and print summary metrics."""
    # Clear RouteCache entries for these smoke pairs so cold vs repeat runs are genuine.
    cache.clear()
    RouteCache.objects.all().delete()

    client = APIClient()
    cases = [
        ("Dallas, TX -> Seattle, WA (cold)", "Dallas, TX", "Seattle, WA"),
        ("Miami, FL -> Los Angeles, CA", "Miami, FL", "Los Angeles, CA"),
        ("New York, NY -> Boston, MA", "New York, NY", "Boston, MA"),
        ("Dallas, TX -> Seattle, WA (repeat)", "Dallas, TX", "Seattle, WA"),
    ]

    header = (
        f"{'Route':<38} {'Status':>6} {'Dist(mi)':>10} {'Stops':>5} "
        f"{'Cost($)':>9} {'Calls':>5} {'Cached':>6} {'Elapsed(ms)':>11} {'Prov(ms)':>9}"
    )
    print(header)
    print("-" * len(header))

    for label, start, finish in cases:
        resp = client.post(
            "/api/route/",
            {"start": start, "finish": finish},
            format="json",
            HTTP_HOST="localhost",
        )
        if resp.status_code == 200:
            data = resp.json()
            print(
                f"{label:<38} {resp.status_code:>6} "
                f"{data['route']['distance_miles']:>10.2f} "
                f"{data['totals']['fuel_stops_count']:>5} "
                f"{data['totals']['total_fuel_cost']:>9} "
                f"{data['meta']['external_calls']:>5} "
                f"{str(data['meta']['cached']):>6} "
                f"{data['meta']['elapsed_ms']:>11.2f} "
                f"{data['meta']['provider_ms']:>9.2f}"
            )
        else:
            print(f"{label:<38} {resp.status_code:>6} ERROR: {resp.json()}")


if __name__ == "__main__":
    main()
