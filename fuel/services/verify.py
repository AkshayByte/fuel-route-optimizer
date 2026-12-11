"""Runtime & test invariant checker for fuel route API response payloads."""

from decimal import Decimal
from typing import Any

from django.conf import settings


class PlanVerificationError(AssertionError):
    """Raised when a route plan violates tank, cost, or corridor invariants."""


def verify_plan(
    payload: dict[str, Any],
    range_miles: float,
    mpg: float,
    initial_fuel_miles: float,
    *,
    corridor_miles: float | None = None,
) -> None:
    """Replay fuel stops in mile order and verify physical, financial, and corridor invariants."""
    effective_corridor = (
        float(settings.CORRIDOR_MILES) if corridor_miles is None else float(corridor_miles)
    )
    distance_miles = float(payload["route"]["distance_miles"])
    stops: list[dict[str, Any]] = payload["fuel_stops"]

    # JSON response rounds mile_marker to 0.01 mi and gallons_purchased to 0.001 gal (~0.01 mi).
    mile_tol = 0.05
    prev_mile = 0.0
    fuel_mi = float(initial_fuel_miles)
    cost_sum = Decimal("0.00")

    for stop in stops:
        mile = float(stop["mile_marker"])
        if mile < prev_mile - 1e-6:
            raise PlanVerificationError(f"Stops out of order: mile {mile} follows {prev_mile}.")
        if mile > distance_miles + mile_tol:
            raise PlanVerificationError(
                f"Stop mile {mile} exceeds route distance {distance_miles}."
            )

        gap = mile - prev_mile
        fuel_mi -= gap
        if fuel_mi < -mile_tol:
            raise PlanVerificationError(
                f"Tank went negative ({fuel_mi:.3f} mi) arriving at stop {stop['order']}."
            )

        gallons = Decimal(str(stop["gallons_purchased"]))
        price = Decimal(stop["price_per_gallon"])
        actual_cost = Decimal(stop["cost"])
        # cost is rounded to the nearest cent from exact Decimal gallons (<= $0.005);
        # gallons_purchased is rounded to 3 decimals for display only (<= 0.0005 * price).
        tolerance = Decimal("0.005") + Decimal("0.0005") * price
        if abs(actual_cost - gallons * price) > tolerance:
            raise PlanVerificationError(
                f"Stop {stop['order']} cost mismatch: |{actual_cost} - {gallons} * "
                f"{price}| > {tolerance}."
            )
        cost_sum += actual_cost

        fuel_mi += float(gallons) * mpg
        if fuel_mi > range_miles + mile_tol:
            raise PlanVerificationError(
                f"Tank exceeded range ({fuel_mi:.3f} > {range_miles}) at stop {stop['order']}."
            )

        allowed_offset = max(effective_corridor, float(stop["uncertainty_miles"])) + 0.02
        if float(stop["offset_miles"]) > allowed_offset:
            raise PlanVerificationError(
                f"Stop {stop['order']} offset {stop['offset_miles']} exceeds {allowed_offset}."
            )

        prev_mile = mile

    final_gap = distance_miles - prev_mile
    fuel_mi -= final_gap
    if fuel_mi < -mile_tol:
        raise PlanVerificationError(
            f"Arrived at destination with negative fuel ({fuel_mi:.3f} mi)."
        )

    total_fuel_cost = Decimal(payload["totals"]["total_fuel_cost"])
    if total_fuel_cost != cost_sum:
        raise PlanVerificationError(
            f"total_fuel_cost ({total_fuel_cost}) != sum of stop costs ({cost_sum})."
        )
