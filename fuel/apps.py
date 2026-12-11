"""App configuration for fuel."""

from django.apps import AppConfig


class FuelConfig(AppConfig):
    """Django AppConfig for the fuel routing app."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "fuel"
