"""Exhaustive unit, performance, and DP cross-check tests for the pure-Python optimizer."""

import random
import time
from decimal import ROUND_HALF_UP, Decimal
from functools import cache

import pytest

from fuel.services.optimizer import FuelStop, InfeasibleRoute, optimize_fuel_stops


def test_cheap_then_expensive_fills_at_cheap() -> None:
    """Fill full tank at cheap station and buy only remainder at expensive station."""
    stops = [
        FuelStop(station_id=1, mile=200.0, price=Decimal("2.500")),
        FuelStop(station_id=2, mile=450.0, price=Decimal("4.000")),
    ]
    # Total 800 mi, start 500 mi -> arrive at 200 with 300 left.
    # No cheaper within 500 from mile 200 (dest is 600 away) -> fill to 500 (buy 200 mi = 20 gal).
    # Arrive at 450 with 250 left; dest is 350 away -> buy 100 mi = 10 gal at $4.00.
    result = optimize_fuel_stops(stops, total_miles=800.0, range_mi=500.0, mpg=10.0)
    assert [(p.station_id, float(p.gallons), p.cost) for p in result.purchases] == [
        (1, 20.0, Decimal("50.00")),
        (2, 10.0, Decimal("40.00")),
    ]
    assert result.total_cost == Decimal("90.00")


def test_expensive_then_cheap_buys_minimum_to_reach_cheap() -> None:
    """At expensive station, buy only enough fuel to reach cheaper station within range."""
    stops = [
        FuelStop(station_id=1, mile=200.0, price=Decimal("4.000")),
        FuelStop(station_id=2, mile=400.0, price=Decimal("2.500")),
    ]
    # Arrive at 200 with 300 left. Cheaper station at 400 is 200 mi away -> buy 0 at station 1!
    # Arrive at 400 with 100 left. Dest is 400 away -> buy 300 mi = 30 gal at $2.50.
    result = optimize_fuel_stops(stops, total_miles=800.0, range_mi=500.0, mpg=10.0)
    assert [(p.station_id, float(p.gallons), p.cost) for p in result.purchases] == [
        (2, 30.0, Decimal("75.00")),
    ]
    assert result.total_cost == Decimal("75.00")

    # Now start with only 250 mi so at mile 200 we have 50 mi left and MUST buy 150 mi to reach 400.
    result_partial = optimize_fuel_stops(
        stops, total_miles=800.0, range_mi=500.0, mpg=10.0, start_fuel_mi=250.0
    )
    assert [(p.station_id, float(p.gallons), p.cost) for p in result_partial.purchases] == [
        (1, 15.0, Decimal("60.00")),
        (2, 40.0, Decimal("100.00")),
    ]
    assert result_partial.total_cost == Decimal("160.00")


def test_equal_prices_does_not_overbuy() -> None:
    """Equal-price stations across the route purchase exact net fuel required."""
    stops = [
        FuelStop(station_id=1, mile=200.0, price=Decimal("3.000")),
        FuelStop(station_id=2, mile=450.0, price=Decimal("3.000")),
        FuelStop(station_id=3, mile=700.0, price=Decimal("3.000")),
    ]
    result = optimize_fuel_stops(stops, total_miles=900.0, range_mi=500.0, mpg=10.0)
    # Total miles 900 - start 500 = 400 mi needed = 40 gal @ $3.00 = $120.00
    assert result.total_gallons_purchased == Decimal("40")
    assert result.total_cost == Decimal("120.00")


def test_single_station() -> None:
    """Single station buys exact fuel needed to reach destination."""
    stops = [FuelStop(station_id=10, mile=350.0, price=Decimal("3.250"))]
    result = optimize_fuel_stops(stops, total_miles=700.0, range_mi=500.0, mpg=10.0)
    # Arrive at 350 with 150 left, need 350 to finish -> buy 200 mi = 20 gal
    assert len(result.purchases) == 1
    assert result.purchases[0].station_id == 10
    assert result.purchases[0].gallons == Decimal("20")
    assert result.total_cost == Decimal("65.00")


def test_no_stations_and_route_within_start_fuel() -> None:
    """No stops needed and $0.00 cost when route length is under start_fuel_mi."""
    result = optimize_fuel_stops([], total_miles=420.0, range_mi=500.0, start_fuel_mi=500.0)
    assert result.purchases == []
    assert result.total_cost == Decimal("0.00")
    assert result.total_gallons_purchased == Decimal("0")


def test_total_exactly_equals_range() -> None:
    """Route length exactly equal to range_mi with full tank succeeds with zero stops."""
    result = optimize_fuel_stops([], total_miles=500.0, range_mi=500.0, start_fuel_mi=500.0)
    assert result.purchases == []
    assert result.total_cost == Decimal("0.00")


def test_infeasible_first_gap() -> None:
    """Gap from origin to first station exceeding start_fuel_mi raises InfeasibleRoute(0.0)."""
    stops = [FuelStop(station_id=1, mile=350.0, price=Decimal("3.000"))]
    with pytest.raises(InfeasibleRoute) as exc_info:
        optimize_fuel_stops(stops, total_miles=600.0, range_mi=500.0, start_fuel_mi=300.0)
    assert exc_info.value.mile == 0.0


def test_infeasible_mid_gap() -> None:
    """Gap between consecutive stops exceeding range_mi raises InfeasibleRoute at start of gap."""
    stops = [
        FuelStop(station_id=1, mile=200.0, price=Decimal("3.000")),
        FuelStop(station_id=2, mile=750.0, price=Decimal("3.100")),
    ]
    with pytest.raises(InfeasibleRoute) as exc_info:
        optimize_fuel_stops(stops, total_miles=900.0, range_mi=500.0, start_fuel_mi=500.0)
    assert exc_info.value.mile == 200.0


def test_identical_miles_keeps_cheapest() -> None:
    """Multiple stations at the same mile marker collapse to the cheapest station."""
    stops = [
        FuelStop(station_id=1, mile=250.0, price=Decimal("3.899")),
        FuelStop(station_id=2, mile=250.0, price=Decimal("2.999")),
        FuelStop(station_id=3, mile=250.0, price=Decimal("3.499")),
    ]
    result = optimize_fuel_stops(stops, total_miles=600.0, range_mi=500.0, mpg=10.0)
    assert len(result.purchases) == 1
    assert result.purchases[0].station_id == 2
    assert result.purchases[0].price == Decimal("2.999")


def test_performance_4500_mile_300_stations() -> None:
    """4,500-mile synthetic route with 300 stations must optimize well under 50 ms."""
    rng = random.Random(12345)
    stops = [
        FuelStop(
            station_id=i + 1,
            mile=round(15.0 * (i + 0.5), 3),
            price=Decimal(f"{rng.randint(250, 450) / 100:.3f}"),
        )
        for i in range(300)
    ]

    t0 = time.perf_counter()
    result = optimize_fuel_stops(stops, total_miles=4500.0, range_mi=500.0, mpg=10.0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    print(f" [perf_4500mi_300stops={elapsed_ms:.3f}ms]", end="")

    assert elapsed_ms < 50.0, f"Optimizer took {elapsed_ms:.2f} ms (expected < 50 ms)"
    assert result.total_gallons_purchased == Decimal("400")
    assert result.total_cost > Decimal("0")


def _dp_solve_integer_instance(
    stops: list[FuelStop],
    total_miles: int,
    range_mi: int,
    mpg: int,
    start_fuel_mi: int,
) -> Decimal | None:
    """Independent exhaustive DP over (node_index, integer_fuel_mi) returning exact min cost."""
    # Deduplicate same-mile stations keeping cheapest, matching problem spec.
    best_at_mile: dict[int, Decimal] = {}
    for stop in stops:
        m = int(stop.mile)
        if 0 <= m < total_miles and (m not in best_at_mile or stop.price < best_at_mile[m]):
            best_at_mile[m] = stop.price

    nodes: list[tuple[int, Decimal]] = sorted(best_at_mile.items(), key=lambda x: x[0])
    nodes.append((total_miles, Decimal("0")))

    first_gap = nodes[0][0]
    if first_gap > start_fuel_mi:
        return None
    init_fuel = start_fuel_mi - first_gap

    n = len(nodes)
    mpg_dec = Decimal(mpg)

    @cache
    def solve(idx: int, fuel: int) -> Decimal | None:
        if idx == n - 1:
            return Decimal("0")
        gap = nodes[idx + 1][0] - nodes[idx][0]
        if gap > range_mi:
            return None
        price = nodes[idx][1]
        best: Decimal | None = None
        min_buy = max(0, gap - fuel)
        max_buy = range_mi - fuel
        for buy in range(min_buy, max_buy + 1):
            sub = solve(idx + 1, fuel + buy - gap)
            if sub is None:
                continue
            cand = (Decimal(buy) / mpg_dec) * price + sub
            if best is None or cand < best:
                best = cand
        return best

    return solve(0, init_fuel)


def test_randomized_optimality_crosscheck_against_dp() -> None:
    """Verify greedy O(n) matches exhaustive DP across 500 seeded random instances."""
    rng = random.Random(20261211)
    feasible_count = 0
    infeasible_count = 0

    for case_id in range(500):
        total_miles = rng.randint(5, 30)
        range_mi = rng.randint(4, 14)
        start_fuel_mi = rng.randint(0, range_mi)
        mpg = rng.choice([1, 2, 5, 10])
        num_stops = rng.randint(0, 12)
        stops = [
            FuelStop(
                station_id=idx + 1,
                mile=float(rng.randint(0, total_miles - 1)),
                price=Decimal(f"{rng.randint(200, 499) / 100:.2f}"),
            )
            for idx in range(num_stops)
        ]

        dp_cost = _dp_solve_integer_instance(stops, total_miles, range_mi, mpg, start_fuel_mi)
        if dp_cost is None:
            infeasible_count += 1
            with pytest.raises(InfeasibleRoute):
                optimize_fuel_stops(
                    stops,
                    total_miles=float(total_miles),
                    range_mi=float(range_mi),
                    mpg=float(mpg),
                    start_fuel_mi=float(start_fuel_mi),
                )
        else:
            feasible_count += 1
            greedy = optimize_fuel_stops(
                stops,
                total_miles=float(total_miles),
                range_mi=float(range_mi),
                mpg=float(mpg),
                start_fuel_mi=float(start_fuel_mi),
            )
            assert greedy.total_cost_exact == dp_cost, f"Mismatch on case {case_id}"
            assert greedy.total_cost == dp_cost.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    assert feasible_count > 100
    assert infeasible_count > 50
