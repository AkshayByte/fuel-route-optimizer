"""Parse, filter, and deduplicate raw OPIS fuel station CSV into stations_clean.csv."""

import csv
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from fuel.services.normalization import (
    CANADIAN_PROVINCES,
    normalize_text,
    normalize_whitespace,
)

CLEAN_FIELDNAMES = ["opis_id", "name", "address", "city", "state", "price"]


@dataclass(frozen=True)
class CleanStationRow:
    """Normalized fuel station record produced by load_stations."""

    opis_id: int
    name: str
    address: str
    city: str
    state: str
    price: Decimal


@dataclass
class LoadStationsStats:
    """Drop and output counts logged by load_stations."""

    total_rows: int = 0
    dropped_canada: int = 0
    dropped_invalid: int = 0
    dropped_opis_duplicates: int = 0
    exact_duplicate_rows: int = 0
    conflicting_price_opis_ids: int = 0
    dropped_location_duplicates: int = 0
    kept_rows: int = 0


def clean_stations_csv(input_path: Path, output_path: Path) -> LoadStationsStats:
    """Filter non-US rows, deduplicate by OPIS ID and normalized location, and write output."""
    if not input_path.exists():
        raise FileNotFoundError(f"Input CSV not found: {input_path}")

    stats = LoadStationsStats()
    by_opis: dict[int, CleanStationRow] = {}
    seen_signatures_by_opis: dict[int, set[tuple[str, str, str, str, Decimal]]] = {}
    seen_prices_by_opis: dict[int, set[Decimal]] = {}

    with input_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for raw_row in reader:
            stats.total_rows += 1
            row = {k.strip(): (v or "").strip() for k, v in raw_row.items() if k is not None}

            state = row.get("State", "").upper()
            if state in CANADIAN_PROVINCES:
                stats.dropped_canada += 1
                continue

            try:
                opis_id = int(row["OPIS Truckstop ID"])
                price = Decimal(row["Retail Price"])
            except (KeyError, ValueError, InvalidOperation):
                stats.dropped_invalid += 1
                continue

            name = normalize_whitespace(row.get("Truckstop Name", ""))
            address = normalize_whitespace(row.get("Address", ""))
            city = normalize_whitespace(row.get("City", ""))
            if len(state) != 2 or not name or not city or price <= Decimal("0"):
                stats.dropped_invalid += 1
                continue

            candidate = CleanStationRow(
                opis_id=opis_id,
                name=name,
                address=address,
                city=city,
                state=state,
                price=price,
            )
            signature = (name, address, city, state, price)

            if opis_id not in by_opis:
                by_opis[opis_id] = candidate
                seen_signatures_by_opis[opis_id] = {signature}
                seen_prices_by_opis[opis_id] = {price}
                continue

            stats.dropped_opis_duplicates += 1
            if signature in seen_signatures_by_opis[opis_id]:
                stats.exact_duplicate_rows += 1
            else:
                seen_signatures_by_opis[opis_id].add(signature)
            seen_prices_by_opis[opis_id].add(price)

            if candidate.price < by_opis[opis_id].price:
                by_opis[opis_id] = candidate

    stats.conflicting_price_opis_ids = sum(
        1 for prices in seen_prices_by_opis.values() if len(prices) > 1
    )

    by_location: dict[tuple[str, str, str], CleanStationRow] = {}
    for station in sorted(by_opis.values(), key=lambda item: item.opis_id):
        loc_key = (normalize_text(station.address), normalize_text(station.city), station.state)
        existing = by_location.get(loc_key)
        if existing is None:
            by_location[loc_key] = station
            continue

        stats.dropped_location_duplicates += 1
        if (station.price, station.opis_id) < (existing.price, existing.opis_id):
            by_location[loc_key] = station

    final_rows = sorted(by_location.values(), key=lambda item: item.opis_id)
    stats.kept_rows = len(final_rows)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CLEAN_FIELDNAMES)
        writer.writeheader()
        for station in final_rows:
            writer.writerow(
                {
                    "opis_id": station.opis_id,
                    "name": station.name,
                    "address": station.address,
                    "city": station.city,
                    "state": station.state,
                    "price": f"{station.price:.3f}",
                }
            )

    return stats


class Command(BaseCommand):
    """Management command to filter and deduplicate the raw OPIS fuel prices CSV."""

    help = (
        "Filter Canadian rows, dedupe OPIS stations keeping lowest price, write stations_clean.csv."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--input",
            type=Path,
            default=Path(settings.DATA_DIR) / "fuel-prices-for-be-assessment.csv",
            help="Path to raw OPIS fuel prices CSV.",
        )
        parser.add_argument(
            "--output",
            type=Path,
            default=Path(settings.DATA_DIR) / "stations_clean.csv",
            help="Output path for deduplicated stations CSV.",
        )

    def handle(self, *args, **options) -> None:
        input_path: Path = options["input"]
        output_path: Path = options["output"]

        try:
            stats = clean_stations_csv(input_path, output_path)
        except FileNotFoundError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(
            "\n".join(
                [
                    f"Read rows:                  {stats.total_rows}",
                    f"Dropped (Canada):           {stats.dropped_canada}",
                    f"Dropped (invalid):          {stats.dropped_invalid}",
                    f"Dropped (dup OPIS ID):      {stats.dropped_opis_duplicates}",
                    f"  - Exact duplicate rows:   {stats.exact_duplicate_rows}",
                    f"  - OPIS IDs w/ price diff: {stats.conflicting_price_opis_ids}",
                    f"Dropped (dup addr, diff ID): {stats.dropped_location_duplicates}",
                    f"Kept clean US stations:     {stats.kept_rows}",
                    f"Wrote: {output_path}",
                ]
            )
        )
