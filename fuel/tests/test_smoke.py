"""Smoke tests verifying project configuration and settings."""

from django.conf import settings


def test_domain_settings_defaults() -> None:
    """Verify required domain constants and secure defaults in Django settings."""
    assert settings.DEBUG is False
    assert settings.VEHICLE_MAX_RANGE_MILES == 500.0
    assert settings.VEHICLE_MPG == 10.0
    assert settings.INITIAL_FUEL_MILES == 500.0
    assert settings.CORRIDOR_MILES == 5.0
    assert settings.EXACT_UNCERTAINTY_MILES == 0.5
    assert settings.CENTROID_UNCERTAINTY_CAP_MILES == 12.0
