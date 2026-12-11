"""Pure-Python optimal refueling planner for a fixed linear route.

Assumptions & Money Model
-------------------------
- The vehicle begins at mile 0 with ``start_fuel_mi`` of **free, unbilled** fuel
  (defaulting to a full 500-mile tank).
- At the destination (``total_miles``), the optimal plan leaves the vehicle with an
  **empty tank** (never buying extra fuel past the destination).
- All quantities and prices use ``Decimal`` arithmetic (no binary float drift).
  Each purchase's ``cost`` is rounded to the nearest cent (``ROUND_HALF_UP``), and
  ``total_cost`` equals the exact sum of the per-purchase rounded ``cost`` values so
  line items always add up to the cent. ``total_cost_exact`` preserves the unrounded
  ``Decimal`` total.

Why the greedy rule is optimal for a fixed route
----------------------------------------------
Imagine driving along a 1D line from mile 0 to ``total_miles`` with tank capacity
``range_mi`` and stations ordered by mile marker. Every gallon burned over the trip
is fixed by the route length (``total_miles / mpg``); the only choice is *which*
station sells us each gallon and *when* we hold it in the tank.

At any station ``i``:
1. Find the nearest later station ``j`` (including a 0-price destination sentinel at
   ``total_miles``) that has a **strictly lower** price than station ``i``.
2. **If ``j`` is reachable on one full tank** (``mile[j] - mile[i] <= range_mi``):
   buy *only* enough fuel to arrive at ``j`` with an empty tank (0 if current fuel
   is already enough).
   - *Why optimal?* Every gallon purchased at ``i`` beyond what is needed to reach
     ``j`` could instead be bought at ``j`` for strictly less money (``price[j] < price[i]``),
     while the tank can never be empty before ``j`` if we buy up to ``mile[j] - mile[i]``.
3. **If no strictly cheaper station is within ``range_mi``**:
   fill the tank completely to ``range_mi`` (or just to ``total_miles`` if closer).
   - *Why optimal?* We *must* cross the next ``range_mi`` miles without encountering
     any cheaper price (every reachable station has ``price >= price[i]``). Buying as
     much cheap fuel as fits in the tank at ``i`` displaces gallons we would otherwise
     have to buy at equal or higher prices along the next ``range_mi`` miles.

By an exchange argument, any feasible refueling schedule can be transformed step by
step into this greedy schedule without ever increasing total cost. Using a monotonic
stack to precompute ``next_cheaper[i]`` makes the entire algorithm run in **O(n)** time
and **O(n)** space after sorting.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

EPS = Decimal("1e-9")
CENT_QUANTUM = Decimal("0.01")


class InfeasibleRoute(Exception):
    """Raised when a route contains a gap exceeding vehicle fuel capacity."""

    def __init__(self, mile: float, message: str | None = None) -> None:
        self.mile = mile
        super().__init__(
            message or f"Route is infeasible: gap exceeds range starting at mile {mile}"
        )


@dataclass(frozen=True)
class FuelStop:
    """Candidate refueling station along the route."""

    station_id: int
    mile: float
    price: Decimal


@dataclass(frozen=True)
class FuelPurchase:
    """Optimal refueling purchase at one station along the route."""

    station_id: int
    mile: float
    gallons: Decimal
    price: Decimal
    cost: Decimal
    cost_exact: Decimal


@dataclass(frozen=True)
class OptimizationResult:
    """Complete refueling plan and exact/rounded cost totals."""

    purchases: list[FuelPurchase]
    total_cost: Decimal
    total_cost_exact: Decimal
    total_gallons_purchased: Decimal


def _to_decimal(value: Decimal | int | float | str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _dedupe_same_mile_stops(stops: Sequence[FuelStop]) -> list[tuple[int, Decimal, Decimal]]:
    """Sort stops by mile inside [0, total_miles) and keep the cheapest at identical miles."""
    sorted_raw = sorted(
        ((_to_decimal(stop.mile), _to_decimal(stop.price), stop.station_id) for stop in stops),
        key=lambda item: (item[0], item[1], item[2]),
    )
    deduped: list[tuple[int, Decimal, Decimal]] = []
    for mile, price, station_id in sorted_raw:
        if deduped and abs(mile - deduped[-1][1]) <= EPS:
            # Already sorted by (mile, price, station_id), so earlier entry is cheaper or equal.
            continue
        deduped.append((station_id, mile, price))
    return deduped


def optimize_fuel_stops(
    stops: Sequence[FuelStop],
    total_miles: float,
    *,
    range_mi: float = 500.0,
    mpg: float = 10.0,
    start_fuel_mi: float = 500.0,
) -> OptimizationResult:
    """Compute minimum-cost fuel purchases along a fixed 1D route in O(n) time."""
    total_dec = _to_decimal(total_miles)
    range_dec = _to_decimal(range_mi)
    mpg_dec = _to_decimal(mpg)
    start_fuel_dec = _to_decimal(start_fuel_mi)

    if total_dec < Decimal("0"):
        raise ValueError("total_miles must be non-negative")
    if range_dec <= Decimal("0"):
        raise ValueError("range_mi must be positive")
    if mpg_dec <= Decimal("0"):
        raise ValueError("mpg must be positive")
    if start_fuel_dec < Decimal("0") or start_fuel_dec > range_dec + EPS:
        raise ValueError("start_fuel_mi must be between 0 and range_mi")

    if total_dec <= EPS:
        return OptimizationResult(
            purchases=[],
            total_cost=Decimal("0.00"),
            total_cost_exact=Decimal("0"),
            total_gallons_purchased=Decimal("0"),
        )

    filtered = [
        stop for stop in stops if Decimal("0") - EPS <= _to_decimal(stop.mile) < total_dec - EPS
    ]
    for stop in filtered:
        if _to_decimal(stop.price) <= Decimal("0"):
            raise ValueError(f"Station {stop.station_id} price must be positive")

    cleaned = _dedupe_same_mile_stops(filtered)
    # Clamp tiny negative zero-mile tolerances to 0.
    nodes: list[tuple[int, Decimal, Decimal]] = [
        (sid, max(Decimal("0"), mile), price) for sid, mile, price in cleaned
    ]
    # Append destination sentinel with price 0 so every real station has a cheaper node ahead.
    nodes.append((-1, total_dec, Decimal("0")))

    # Monotonic stack: for each node i, find the nearest later node j with strictly lower price.
    next_cheaper = [-1] * len(nodes)
    stack: list[int] = []
    for idx, (_, _, price) in enumerate(nodes):
        while stack and price < nodes[stack[-1]][2]:
            next_cheaper[stack.pop()] = idx
        stack.append(idx)

    # Drive from origin (mile 0) to the first node.
    first_gap = nodes[0][1]
    if first_gap > start_fuel_dec + EPS:
        raise InfeasibleRoute(
            mile=0.0,
            message=(
                f"Origin gap ({float(first_gap):.2f} mi) exceeds starting fuel "
                f"({float(start_fuel_dec):.2f} mi)"
            ),
        )
    fuel_mi = max(Decimal("0"), start_fuel_dec - first_gap)

    purchases: list[FuelPurchase] = []
    total_cost_exact = Decimal("0")
    total_gallons = Decimal("0")

    num_stations = len(nodes) - 1
    for i in range(num_stations):
        station_id, mile_i, price_i = nodes[i]
        next_mile = nodes[i + 1][1]
        step_gap = next_mile - mile_i
        if step_gap > range_dec + EPS:
            raise InfeasibleRoute(
                mile=float(mile_i),
                message=(
                    f"Gap from mile {float(mile_i):.2f} to {float(next_mile):.2f} "
                    f"({float(step_gap):.2f} mi) exceeds range ({float(range_dec):.2f} mi)"
                ),
            )

        cheaper_idx = next_cheaper[i]
        dist_to_cheaper = nodes[cheaper_idx][1] - mile_i
        if dist_to_cheaper <= range_dec + EPS:
            target_fuel_mi = dist_to_cheaper
        else:
            target_fuel_mi = min(range_dec, total_dec - mile_i)

        buy_mi = min(range_dec - fuel_mi, max(Decimal("0"), target_fuel_mi - fuel_mi))
        if buy_mi > EPS:
            gallons = buy_mi / mpg_dec
            cost_exact = gallons * price_i
            cost_rounded = cost_exact.quantize(CENT_QUANTUM, rounding=ROUND_HALF_UP)
            purchases.append(
                FuelPurchase(
                    station_id=station_id,
                    mile=float(mile_i),
                    gallons=gallons,
                    price=price_i,
                    cost=cost_rounded,
                    cost_exact=cost_exact,
                )
            )
            total_cost_exact += cost_exact
            total_gallons += gallons
            fuel_mi += buy_mi

        fuel_mi = max(Decimal("0"), fuel_mi - step_gap)

    total_cost = sum((p.cost for p in purchases), Decimal("0.00"))
    return OptimizationResult(
        purchases=purchases,
        total_cost=total_cost,
        total_cost_exact=total_cost_exact,
        total_gallons_purchased=total_gallons,
    )
