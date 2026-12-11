"""Bootstrap database from committed Gazetteer places and geocoded stations CSVs."""

from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand

from fuel.models import GeocodeQuality, Place, Station


class Command(BaseCommand):
    """Idempotent bootstrap: migrate -> load_places -> import_geocoded -> print counts."""

    help = "Run migrate, load_places, and import_geocoded in order and print final counts."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--places-path",
            type=Path,
            default=None,
            help="Optional path to Gazetteer places .txt file.",
        )
        parser.add_argument(
            "--geocoded-path",
            type=Path,
            default=Path(settings.DATA_DIR) / "stations_geocoded.csv",
            help="Path to committed stations_geocoded.csv.",
        )

    def handle(self, *args, **options) -> None:
        verbosity: int = options["verbosity"]
        places_path: Path | None = options["places_path"]
        geocoded_path: Path = options["geocoded_path"]

        call_command("migrate", verbosity=verbosity)
        if places_path is not None:
            call_command("load_places", path=places_path)
        else:
            call_command("load_places")
        call_command("import_geocoded", path=geocoded_path)

        exact_count = Station.objects.filter(geocode_quality=GeocodeQuality.EXACT).count()
        centroid_count = Station.objects.filter(
            geocode_quality=GeocodeQuality.CITY_CENTROID
        ).count()
        self.stdout.write(
            "\n".join(
                [
                    "Bootstrap complete:",
                    f"  Place count:              {Place.objects.count()}",
                    f"  Station count:            {Station.objects.count()}",
                    f"    - exact:                {exact_count}",
                    f"    - city_centroid:        {centroid_count}",
                ]
            )
        )
