"""DRF serializers for fuel route request validation."""

from django.conf import settings
from rest_framework import serializers


class RouteRequestSerializer(serializers.Serializer):
    """Validate start, finish, and optional initial_fuel_miles query/body inputs."""

    start = serializers.CharField(
        required=True,
        allow_blank=False,
        trim_whitespace=True,
        max_length=255,
    )
    finish = serializers.CharField(
        required=True,
        allow_blank=False,
        trim_whitespace=True,
        max_length=255,
    )
    initial_fuel_miles = serializers.FloatField(required=False)

    def validate_initial_fuel_miles(self, value: float) -> float:
        max_range = float(settings.VEHICLE_MAX_RANGE_MILES)
        if value < 0.0 or value > max_range:
            raise serializers.ValidationError(
                f"initial_fuel_miles must be between 0 and {max_range:g}."
            )
        return value
