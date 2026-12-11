"""Database models for fuel stations, Gazetteer places, and cached routes."""

from django.db import models


class GeocodeQuality(models.TextChoices):
    """Geocoding precision level for a fuel station."""

    EXACT = "exact", "Exact"
    CITY_CENTROID = "city_centroid", "City Centroid"
    FAILED = "failed", "Failed"


class Station(models.Model):
    """Deduplicated US fuel station with retail price and geocoded coordinates."""

    opis_id = models.IntegerField(unique=True)
    name = models.CharField(max_length=255)
    address = models.CharField(max_length=255)
    city = models.CharField(max_length=128)
    state = models.CharField(max_length=2)
    price = models.DecimalField(max_digits=8, decimal_places=3)
    lat = models.FloatField(null=True, blank=True)
    lng = models.FloatField(null=True, blank=True)
    geocode_quality = models.CharField(
        max_length=20,
        choices=GeocodeQuality.choices,
        default=GeocodeQuality.FAILED,
    )
    # Phase 4 corridor acceptance:
    # distance_to_route <= max(CORRIDOR_MILES, station.uncertainty_miles)
    uncertainty_miles = models.FloatField(default=0.5)

    class Meta:
        indexes = [
            models.Index(fields=["state"], name="fuel_station_state_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.city}, {self.state}) - ${self.price}"


class Place(models.Model):
    """Normalized US Census Gazetteer place centroid for offline city/state resolution."""

    name = models.CharField(max_length=255)
    state = models.CharField(max_length=2)
    lat = models.FloatField()
    lng = models.FloatField()
    aland_sqmi = models.FloatField(default=0.0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["name", "state"], name="fuel_place_name_state_uniq"),
        ]
        indexes = [
            models.Index(fields=["state"], name="fuel_place_state_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.name}, {self.state}"


class CountySubdivision(models.Model):
    """Normalized US Census Gazetteer county subdivision (MCD/CCD) for unambiguous fallback."""

    name = models.CharField(max_length=255)
    state = models.CharField(max_length=2)
    lat = models.FloatField()
    lng = models.FloatField()
    aland_sqmi = models.FloatField(default=0.0)
    is_ambiguous = models.BooleanField(default=False)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["name", "state"],
                name="fuel_cousub_name_state_uniq",
            ),
        ]
        indexes = [
            models.Index(fields=["state"], name="fuel_cousub_state_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.name}, {self.state}"


class RouteCache(models.Model):
    """Persistent cache of computed route responses keyed by normalized start/finish."""

    key = models.CharField(max_length=255, unique=True)
    payload = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:
        return self.key
