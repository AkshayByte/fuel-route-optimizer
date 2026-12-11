"""Load US Census Gazetteer County Subdivisions (MCDs) for unambiguous centroid fallback."""

import csv
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from fuel.management.commands.load_places import detect_gazetteer_delimiter
from fuel.models import CountySubdivision
from fuel.services.normalization import (
    SQ_METERS_PER_SQ_MILE,
    STATE_FIPS_TO_USPS,
    US_STATES_AND_DC,
    normalize_subdivision_name,
)

REQUIRED_COUSUB_COLUMNS: frozenset[str] = frozenset(
    {"GEOID", "NAME", "ALAND", "INTPTLAT", "INTPTLONG"}
)


@dataclass(frozen=True)
class SubdivisionCandidate:
    """Parsed county subdivision row with ambiguity tracking per (normalized_name, state)."""

    name: str
    state: str
    lat: float
    lng: float
    aland_sqmi: float
    is_ambiguous: bool = False


@dataclass
class LoadSubdivisionsStats:
    """Counts recorded during county subdivision import."""

    total_rows: int = 0
    skipped_non_us_or_invalid: int = 0
    unique_names: int = 0
    unambiguous_names: int = 0
    ambiguous_names: int = 0


def discover_cousubs_file(data_dir: Path) -> Path:
    """Locate the Census Gazetteer county subdivisions .txt file inside data_dir."""
    candidates = sorted(data_dir.glob("*Gaz*cousub*.txt"))
    if not candidates:
        raise FileNotFoundError(f"No county subdivisions Gazetteer .txt file found in {data_dir}")
    if len(candidates) > 1:
        raise FileNotFoundError(
            f"Multiple cousub .txt files found in {data_dir}; pass --path explicitly: {candidates}"
        )
    return candidates[0]


def parse_gazetteer_subdivisions(
    input_path: Path,
) -> tuple[list[SubdivisionCandidate], LoadSubdivisionsStats]:
    """Parse pipe- or tab-delimited county subdivisions and flag ambiguous (name, state) keys."""
    if not input_path.exists():
        raise FileNotFoundError(f"County subdivisions file not found: {input_path}")

    stats = LoadSubdivisionsStats()
    by_key: dict[tuple[str, str], SubdivisionCandidate] = {}

    with input_path.open("r", encoding="utf-8-sig", newline="") as handle:
        header_line = handle.readline()
        if not header_line:
            raise ValueError(f"County subdivisions file is empty: {input_path}")
        delimiter = detect_gazetteer_delimiter(
            header_line, required_columns=REQUIRED_COUSUB_COLUMNS
        )
        fieldnames = [col.strip() for col in header_line.rstrip("\r\n").split(delimiter)]
        reader = csv.DictReader(handle, fieldnames=fieldnames, delimiter=delimiter)

        for raw_row in reader:
            stats.total_rows += 1
            row = {k.strip(): (v or "").strip() for k, v in raw_row.items() if k is not None}

            state = row.get("USPS", "").upper()
            if not state:
                state = STATE_FIPS_TO_USPS.get(row.get("GEOID", "")[:2], "")
            raw_name = row.get("NAME", "")
            if state not in US_STATES_AND_DC or not raw_name:
                stats.skipped_non_us_or_invalid += 1
                continue

            try:
                lat = float(row["INTPTLAT"])
                lng = float(row["INTPTLONG"])
            except (KeyError, ValueError):
                stats.skipped_non_us_or_invalid += 1
                continue

            try:
                aland = int(row.get("ALAND", "0") or 0)
            except ValueError:
                aland = 0

            raw_aland_sqmi = row.get("ALAND_SQMI", "")
            try:
                aland_sqmi = (
                    float(raw_aland_sqmi) if raw_aland_sqmi else aland / SQ_METERS_PER_SQ_MILE
                )
            except ValueError:
                aland_sqmi = aland / SQ_METERS_PER_SQ_MILE

            normalized_name = normalize_subdivision_name(raw_name)
            if not normalized_name:
                stats.skipped_non_us_or_invalid += 1
                continue

            key = (normalized_name, state)
            existing = by_key.get(key)
            if existing is None:
                by_key[key] = SubdivisionCandidate(
                    name=normalized_name,
                    state=state,
                    lat=lat,
                    lng=lng,
                    aland_sqmi=aland_sqmi,
                    is_ambiguous=False,
                )
            elif not existing.is_ambiguous:
                by_key[key] = SubdivisionCandidate(
                    name=existing.name,
                    state=existing.state,
                    lat=existing.lat,
                    lng=existing.lng,
                    aland_sqmi=existing.aland_sqmi,
                    is_ambiguous=True,
                )

    subdivisions = sorted(by_key.values(), key=lambda item: (item.state, item.name))
    stats.unique_names = len(subdivisions)
    stats.ambiguous_names = sum(1 for item in subdivisions if item.is_ambiguous)
    stats.unambiguous_names = stats.unique_names - stats.ambiguous_names
    return subdivisions, stats


def import_subdivisions(input_path: Path) -> LoadSubdivisionsStats:
    """Parse Gazetteer county subdivisions and idempotently upsert CountySubdivision rows."""
    candidates, stats = parse_gazetteer_subdivisions(input_path)
    objects = [
        CountySubdivision(
            name=item.name,
            state=item.state,
            lat=item.lat,
            lng=item.lng,
            aland_sqmi=item.aland_sqmi,
            is_ambiguous=item.is_ambiguous,
        )
        for item in candidates
    ]
    if objects:
        CountySubdivision.objects.bulk_create(
            objects,
            batch_size=1000,
            update_conflicts=True,
            unique_fields=["name", "state"],
            update_fields=["lat", "lng", "aland_sqmi", "is_ambiguous"],
        )
    return stats


class Command(BaseCommand):
    """Management command to load US Census Gazetteer county subdivisions into SQLite."""

    help = "Load US Census Gazetteer county subdivisions .txt into CountySubdivision (idempotent)."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--path",
            type=Path,
            default=None,
            help="Optional path to the Census Gazetteer county subdivisions .txt file.",
        )

    def handle(self, *args, **options) -> None:
        input_path: Path | None = options["path"]
        try:
            if input_path is None:
                input_path = discover_cousubs_file(Path(settings.DATA_DIR))
            stats = import_subdivisions(input_path)
        except (FileNotFoundError, ValueError) as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(
            "\n".join(
                [
                    f"Cousubs file:               {input_path}",
                    f"Total rows read:            {stats.total_rows}",
                    f"Skipped (non-US/invalid):   {stats.skipped_non_us_or_invalid}",
                    f"Unique (name, state) keys:  {stats.unique_names}",
                    f"  - unambiguous (usable):   {stats.unambiguous_names}",
                    f"  - ambiguous (excluded):   {stats.ambiguous_names}",
                ]
            )
        )
