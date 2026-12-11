"""URL routing for the fuel app."""

from django.urls import path

from fuel.views import RouteMapView, RouteOptimizeView

urlpatterns = [
    path("route/", RouteOptimizeView.as_view(), name="route-optimize"),
    path("route/map/<str:cache_key>/", RouteMapView.as_view(), name="route-map"),
]
