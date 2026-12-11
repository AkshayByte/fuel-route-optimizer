"""Load US Census Gazetteer places into the Place table for offline City, ST resolution."""

import csv
from dataclasses import dataclass
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from fuel.models import Place
from fuel.services.normalization import (
    SQ_METERS_PER_SQ_MILE,
    STATE_FIPS_TO_USPS,
    US_STATES_AND_DC,
    extract_consolidated_primary_name,
    normalize_place_name,
)

REQUIRED_GAZETTEER_COLUMNS: frozenset[str] = frozenset(
    {"GEOID", "NAME", "LSAD", "ALAND", "INTPTLAT", "INTPTLONG"}
)


@dataclass(frozen=True)
class PlaceCandidate:
    """Candidate Gazetteer place used to pick the best centroid per (name, state)."""

    name: str
    state: str
    lat: float
    lng: float
    is_incorporated: bool
    is_primary: bool
    aland: int
    aland_sqmi: float


@dataclass
class LoadPlacesStats:
    """Counts recorded during Gazetteer place import."""

    total_rows: int = 0
    skipped_non_us_or_invalid: int = 0
    deduped_collisions: int = 0
    upserted: int = 0


def discover_gazetteer_file(data_dir: Path) -> Path:
    """Locate the Census Gazetteer places .txt file inside data_dir."""
    candidates = sorted(data_dir.glob("*Gaz*place*.txt"))
    if not candidates:
        candidates = sorted(data_dir.glob("*.txt"))
    if not candidates:
        raise FileNotFoundError(f"No Gazetteer .txt file found in {data_dir}")
    if len(candidates) > 1:
        raise FileNotFoundError(
            f"Multiple .txt files found in {data_dir}; pass --path explicitly: {candidates}"
        )
    return candidates[0]


def detect_gazetteer_delimiter(
    header_line: str,
    required_columns: frozenset[str] = REQUIRED_GAZETTEER_COLUMNS,
) -> str:
    """Detect '|' or '\\t' delimiter from header line, failing loudly if columns are missing."""
    stripped_line = header_line.rstrip("\r\n")
    for delimiter in ("|", "\t"):
        columns = {col.strip() for col in stripped_line.split(delimiter) if col.strip()}
        if required_columns.issubset(columns):
            return delimiter
    raise ValueError(
        "Could not detect Gazetteer delimiter ('|' or '\\t') with required columns "
        f"{sorted(required_columns)} from header: {stripped_line!r}"
    )


def parse_gazetteer_places(input_path: Path) -> tuple[list[PlaceCandidate], LoadPlacesStats]:
    """Parse pipe- or tab-delimited Gazetteer file and pick best candidate per (name, state)."""
    if not input_path.exists():
        raise FileNotFoundError(f"Gazetteer file not found: {input_path}")

    stats = LoadPlacesStats()
    best_by_key: dict[tuple[str, str], PlaceCandidate] = {}

    with input_path.open("r", encoding="utf-8-sig", newline="") as handle:
        header_line = handle.readline()
        if not header_line:
            raise ValueError(f"Gazetteer file is empty: {input_path}")
        delimiter = detect_gazetteer_delimiter(header_line)
        fieldnames = [col.strip() for col in header_line.rstrip("\r\n").split(delimiter)]
        reader = csv.DictReader(handle, fieldnames=fieldnames, delimiter=delimiter)
        for raw_row in reader:
            stats.total_rows += 1
            row = {k.strip(): (v or "").strip() for k, v in raw_row.items() if k is not None}

            state = row.get("USPS", "").upper()
            if not state:
                geoid = row.get("GEOID", "")
                state = STATE_FIPS_TO_USPS.get(geoid[:2], "")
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

            normalized_name = normalize_place_name(raw_name)
            if not normalized_name:
                stats.skipped_non_us_or_invalid += 1
                continue

            funcstat = row.get("FUNCSTAT", "").upper()
            lsad = row.get("LSAD", "")
            is_cdp = funcstat == "S" or lsad == "57" or raw_name.casefold().endswith(" cdp")

            candidates_to_register = [
                PlaceCandidate(
                    name=normalized_name,
                    state=state,
                    lat=lat,
                    lng=lng,
                    is_incorporated=not is_cdp,
                    is_primary=True,
                    aland=aland,
                    aland_sqmi=aland_sqmi,
                )
            ]
            consolidated_name = extract_consolidated_primary_name(
                raw_name, funcstat=funcstat, lsad=lsad
            )
            if consolidated_name:
                candidates_to_register.append(
                    PlaceCandidate(
                        name=consolidated_name,
                        state=state,
                        lat=lat,
                        lng=lng,
                        is_incorporated=not is_cdp,
                        is_primary=False,
                        aland=aland,
                        aland_sqmi=aland_sqmi,
                    )
                )

            for candidate in candidates_to_register:
                key = (candidate.name, state)
                existing = best_by_key.get(key)
                if existing is None:
                    best_by_key[key] = candidate
                    continue

                if candidate.is_primary:
                    stats.deduped_collisions += 1
                if (candidate.is_incorporated, candidate.is_primary, candidate.aland) > (
                    existing.is_incorporated,
                    existing.is_primary,
                    existing.aland,
                ):
                    best_by_key[key] = candidate

    places = sorted(best_by_key.values(), key=lambda item: (item.state, item.name))
    stats.upserted = len(places)
    return places, stats


def import_places(input_path: Path) -> LoadPlacesStats:
    """Parse Gazetteer file and idempotently upsert Place rows."""
    candidates, stats = parse_gazetteer_places(input_path)
    objects = [
        Place(
            name=item.name,
            state=item.state,
            lat=item.lat,
            lng=item.lng,
            aland_sqmi=item.aland_sqmi,
        )
        for item in candidates
    ]
    if objects:
        Place.objects.bulk_create(
            objects,
            batch_size=1000,
            update_conflicts=True,
            unique_fields=["name", "state"],
            update_fields=["lat", "lng", "aland_sqmi"],
        )
    return stats


class Command(BaseCommand):
    """Management command to load US Census Gazetteer places into SQLite."""

    help = "Load US Census Gazetteer places .txt into the Place table (idempotent)."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--path",
            type=Path,
            default=None,
            help="Optional path to the Census Gazetteer places .txt file.",
        )

    def handle(self, *args, **options) -> None:
        input_path: Path | None = options["path"]
        try:
            if input_path is None:
                input_path = discover_gazetteer_file(Path(settings.DATA_DIR))
            stats = import_places(input_path)
        except (FileNotFoundError, ValueError) as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(
            "\n".join(
                [
                    f"Gazetteer file:             {input_path}",
                    f"Total rows read:            {stats.total_rows}",
                    f"Skipped (non-US/invalid):   {stats.skipped_non_us_or_invalid}",
                    f"Deduped (name+state tie):   {stats.deduped_collisions}",
                    f"Upserted Place records:     {stats.upserted}",
                ]
            )
        )
