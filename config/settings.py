"""Django settings for the USA Fuel Route Optimizer API."""

from pathlib import Path

from decouple import Csv, config

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"

SECRET_KEY = config("SECRET_KEY", default="django-insecure-local-placeholder-only")
DEBUG = config("DEBUG", default=False, cast=bool)
ALLOWED_HOSTS = config("ALLOWED_HOSTS", default="localhost,127.0.0.1", cast=Csv()) or [
    "localhost",
    "127.0.0.1",
]

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.staticfiles",
    "rest_framework",
    "fuel",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
]
SECURE_REFERRER_POLICY = "strict-origin-when-cross-origin"

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
    }
}

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = False
USE_TZ = True

STATIC_URL = "static/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

ROUTE_THROTTLE_RATE = config("ROUTE_THROTTLE_RATE", default="30/min")
ROUTE_CACHE_TTL_SECONDS = config("ROUTE_CACHE_TTL_SECONDS", default=86400, cast=int)

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [],
    "DEFAULT_PERMISSION_CLASSES": [],
    "UNAUTHENTICATED_USER": None,
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.AnonRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "anon": ROUTE_THROTTLE_RATE,
    },
    "EXCEPTION_HANDLER": "fuel.views.custom_exception_handler",
}

# Routing provider settings (accept ORS_* or legacy OPENROUTESERVICE_* env names)
ORS_API_KEY = config("ORS_API_KEY", default="") or config("OPENROUTESERVICE_API_KEY", default="")
_RAW_ORS_BASE_URL = config("ORS_BASE_URL", default="") or config(
    "OPENROUTESERVICE_BASE_URL",
    default="https://api.heigit.org",
)
# api.openrouteservice.org was shut down on 2026-11-24 in favor of api.heigit.org.
ORS_BASE_URL = (
    "https://api.heigit.org"
    if "api.openrouteservice.org" in _RAW_ORS_BASE_URL
    else _RAW_ORS_BASE_URL
)
ROUTING_TIMEOUT_SECONDS = config("ROUTING_TIMEOUT_SECONDS", default=30, cast=int)

# Vehicle and corridor domain constants
VEHICLE_MAX_RANGE_MILES = config("VEHICLE_MAX_RANGE_MILES", default=500, cast=float)
VEHICLE_MPG = config("VEHICLE_MPG", default=10, cast=float)
INITIAL_FUEL_MILES = config("INITIAL_FUEL_MILES", default=500, cast=float)
CORRIDOR_MILES = config("CORRIDOR_MILES", default=5, cast=float)
# Phase 4 corridor acceptance: distance_to_route <= max(CORRIDOR_MILES, station.uncertainty_miles)
EXACT_UNCERTAINTY_MILES = config("EXACT_UNCERTAINTY_MILES", default=0.5, cast=float)
CENTROID_UNCERTAINTY_CAP_MILES = config("CENTROID_UNCERTAINTY_CAP_MILES", default=12.0, cast=float)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
        },
    },
    "loggers": {
        "fuel": {
            "handlers": ["console"],
            "level": "INFO",
            "propagate": False,
        },
    },
}
