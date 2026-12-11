"""Bootstrap database from committed Gazetteer files and geocoded stations CSV."""

from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand

from fuel.models import CountySubdivision, GeocodeQuality, Place, Station


class Command(BaseCommand):
    """Idempotent bootstrap: migrate, load_places, load_county_subdivisions, import_geocoded."""

    help = "Run migrate, load_places, load_county_subdivisions, and import_geocoded in order."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--places-path",
            type=Path,
            default=None,
            help="Optional path to Gazetteer places .txt file.",
        )
        parser.add_argument(
            "--cousubs-path",
            type=Path,
            default=None,
            help="Optional path to Gazetteer county subdivisions .txt file.",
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
        cousubs_path: Path | None = options["cousubs_path"]
        geocoded_path: Path = options["geocoded_path"]

        call_command("migrate", verbosity=verbosity)
        if places_path is not None:
            call_command("load_places", path=places_path)
        else:
            call_command("load_places")
        if cousubs_path is not None:
            call_command("load_county_subdivisions", path=cousubs_path)
        else:
            call_command("load_county_subdivisions")
        call_command("import_geocoded", path=geocoded_path)

        exact_count = Station.objects.filter(geocode_quality=GeocodeQuality.EXACT).count()
        centroid_count = Station.objects.filter(
            geocode_quality=GeocodeQuality.CITY_CENTROID
        ).count()
        unambig_mcd = CountySubdivision.objects.filter(is_ambiguous=False).count()
        ambig_mcd = CountySubdivision.objects.filter(is_ambiguous=True).count()
        self.stdout.write(
            "\n".join(
                [
                    "Bootstrap complete:",
                    f"  Place count:              {Place.objects.count()}",
                    f"  CountySubdivision count:  {CountySubdivision.objects.count()} "
                    f"(unambiguous: {unambig_mcd}, ambiguous: {ambig_mcd})",
                    f"  Station count:            {Station.objects.count()}",
                    f"    - exact:                {exact_count}",
                    f"    - city_centroid:        {centroid_count}",
                ]
            )
        )
