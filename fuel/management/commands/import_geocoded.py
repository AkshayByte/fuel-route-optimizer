"""Import committed data/stations_geocoded.csv into the Station table."""

import csv
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from fuel.models import GeocodeQuality, Station


@dataclass
class ImportGeocodedStats:
    """Counts recorded during import_geocoded."""

    total_rows: int = 0
    skipped_failed: int = 0
    exact_count: int = 0
    city_centroid_count: int = 0
    upserted: int = 0


def import_geocoded_csv(input_path: Path) -> ImportGeocodedStats:
    """Idempotently upsert geocoded stations from CSV into the Station table."""
    if not input_path.exists():
        raise FileNotFoundError(f"Geocoded stations CSV not found: {input_path}")

    stats = ImportGeocodedStats()
    stations: list[Station] = []

    with input_path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for raw_row in reader:
            stats.total_rows += 1
            row = {k.strip(): (v or "").strip() for k, v in raw_row.items() if k is not None}
            quality = row.get("geocode_quality", GeocodeQuality.FAILED)
            if quality == GeocodeQuality.FAILED or not row.get("lat") or not row.get("lng"):
                stats.skipped_failed += 1
                continue

            if quality == GeocodeQuality.EXACT:
                stats.exact_count += 1
            elif quality == GeocodeQuality.CITY_CENTROID:
                stats.city_centroid_count += 1
            else:
                stats.skipped_failed += 1
                continue

            raw_uncertainty = row.get("uncertainty_miles", "")
            uncertainty_miles = (
                float(raw_uncertainty)
                if raw_uncertainty
                else float(settings.EXACT_UNCERTAINTY_MILES)
            )

            stations.append(
                Station(
                    opis_id=int(row["opis_id"]),
                    name=row["name"],
                    address=row["address"],
                    city=row["city"],
                    state=row["state"].upper(),
                    price=Decimal(row["price"]),
                    lat=float(row["lat"]),
                    lng=float(row["lng"]),
                    geocode_quality=quality,
                    uncertainty_miles=uncertainty_miles,
                )
            )

    if stations:
        Station.objects.bulk_create(
            stations,
            batch_size=1000,
            update_conflicts=True,
            unique_fields=["opis_id"],
            update_fields=[
                "name",
                "address",
                "city",
                "state",
                "price",
                "lat",
                "lng",
                "geocode_quality",
                "uncertainty_miles",
            ],
        )

    stats.upserted = len(stations)
    return stats


class Command(BaseCommand):
    """Management command to import committed geocoded stations into SQLite."""

    help = "Idempotently upsert data/stations_geocoded.csv into the Station table."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--path",
            type=Path,
            default=Path(settings.DATA_DIR) / "stations_geocoded.csv",
            help="Path to geocoded stations CSV.",
        )

    def handle(self, *args, **options) -> None:
        input_path: Path = options["path"]
        try:
            stats = import_geocoded_csv(input_path)
        except FileNotFoundError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(
            "\n".join(
                [
                    f"Geocoded CSV:               {input_path}",
                    f"Total rows read:            {stats.total_rows}",
                    f"Skipped (failed/no coords): {stats.skipped_failed}",
                    f"Imported exact:             {stats.exact_count}",
                    f"Imported city_centroid:     {stats.city_centroid_count}",
                    f"Total upserted Station:     {stats.upserted}",
                ]
            )
        )
