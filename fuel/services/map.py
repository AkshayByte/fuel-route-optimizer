"""GeoJSON builders, polyline downsampler, and self-contained Leaflet+OSM map renderer."""

import json
from typing import Any

import numpy as np

MAX_RESPONSE_POLYLINE_POINTS = 2000


def downsample_route_points(
    points: np.ndarray,
    max_points: int = MAX_RESPONSE_POLYLINE_POINTS,
) -> np.ndarray:
    """Downsample (n, 2) route points evenly while preserving exact start and end points."""
    if len(points) <= max_points or max_points < 2:
        return points
    indices = np.linspace(0, len(points) - 1, max_points, dtype=np.int64)
    return points[indices]


def points_to_geojson_line(points: np.ndarray) -> dict[str, Any]:
    """Convert (n, 2) lat/lng array into a GeoJSON LineString ([lng, lat])."""
    coords = [[round(float(lng), 5), round(float(lat), 5)] for lat, lng in points]
    return {"type": "LineString", "coordinates": coords}


def build_route_geojson(
    start: dict[str, Any],
    finish: dict[str, Any],
    fuel_stops: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build a GeoJSON FeatureCollection with start, finish, and fuel_stop Point features.

    The route LineString lives once in ``payload["route"]["geometry"]`` to avoid
    duplicating ~2,000 coordinates in the JSON response; ``render_route_map_html``
    combines both when serving the Leaflet page.
    """
    features: list[dict[str, Any]] = [
        {
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [round(float(start["lng"]), 5), round(float(start["lat"]), 5)],
            },
            "properties": {
                "role": "start",
                "input": start["input"],
                "label": start["label"],
            },
        },
        {
            "type": "Feature",
            "geometry": {
                "type": "Point",
                "coordinates": [round(float(finish["lng"]), 5), round(float(finish["lat"]), 5)],
            },
            "properties": {
                "role": "finish",
                "input": finish["input"],
                "label": finish["label"],
            },
        },
    ]

    for stop in fuel_stops:
        station = stop["station"]
        features.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Point",
                    "coordinates": [
                        round(float(station["lng"]), 5),
                        round(float(station["lat"]), 5),
                    ],
                },
                "properties": {
                    "role": "fuel_stop",
                    "order": stop["order"],
                    "station_id": station["id"],
                    "name": station["name"],
                    "address": station["address"],
                    "city": station["city"],
                    "state": station["state"],
                    "mile_marker": stop["mile_marker"],
                    "offset_miles": stop["offset_miles"],
                    "location_precision": stop["location_precision"],
                    "uncertainty_miles": stop["uncertainty_miles"],
                    "price_per_gallon": stop["price_per_gallon"],
                    "gallons_purchased": stop["gallons_purchased"],
                    "cost": stop["cost"],
                },
            }
        )

    return {"type": "FeatureCollection", "features": features}


def _safe_json_for_script(value: Any) -> str:
    """Serialize JSON safely for inline <script> tags by escaping closing tags."""
    return json.dumps(value).replace("</", "<\\/")


def render_route_map_html(payload: dict[str, Any]) -> str:
    """Render a self-contained Leaflet + OpenStreetMap HTML page from a cached route payload."""
    base_geojson = payload["geojson"]
    has_route_feature = any(
        (f.get("properties") or {}).get("role") == "route" for f in base_geojson.get("features", [])
    )
    if has_route_feature:
        map_geojson = base_geojson
    else:
        map_geojson = {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": payload["route"]["geometry"],
                    "properties": {"role": "route"},
                },
                *base_geojson.get("features", []),
            ],
        }
    geojson_json = _safe_json_for_script(map_geojson)
    summary_json = _safe_json_for_script(
        {
            "start_label": payload["start"]["label"],
            "finish_label": payload["finish"]["label"],
            "distance_miles": payload["route"]["distance_miles"],
            "duration_minutes": payload["route"]["duration_minutes"],
            "total_fuel_cost": payload["totals"]["total_fuel_cost"],
            "total_gallons_purchased": payload["totals"]["total_gallons_purchased"],
            "fuel_stops_count": payload["totals"]["fuel_stops_count"],
        }
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Fuel Route Map</title>
  <link
    rel="stylesheet"
    href="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css"
    crossorigin="anonymous"
  />
  <style>
    html, body, #map {{
      height: 100%;
      width: 100%;
      margin: 0;
      padding: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    }}
    .summary-box {{
      position: absolute;
      top: 12px;
      right: 12px;
      z-index: 1000;
      background: rgba(255, 255, 255, 0.96);
      border: 1px solid #cbd5e1;
      border-radius: 8px;
      padding: 12px 16px;
      box-shadow: 0 2px 10px rgba(15, 23, 42, 0.15);
      max-width: 300px;
      font-size: 13px;
      line-height: 1.45;
      color: #0f172a;
    }}
    .summary-box h3 {{
      margin: 0 0 6px 0;
      font-size: 14px;
    }}
    .stop-pin {{
      background: #ea580c;
      color: #ffffff;
      border: 2px solid #ffffff;
      border-radius: 50%;
      width: 24px;
      height: 24px;
      line-height: 20px;
      text-align: center;
      font-weight: 700;
      font-size: 12px;
      box-shadow: 0 1px 4px rgba(0, 0, 0, 0.4);
    }}
  </style>
</head>
<body>
  <div id="map"></div>
  <div class="summary-box" id="summary"></div>
  <script
    src="https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js"
    crossorigin="anonymous"
  ></script>
  <script>
    const ROUTE_GEOJSON = {geojson_json};
    const ROUTE_SUMMARY = {summary_json};

    function escapeHtml(val) {{
      return String(val)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");
    }}

    const summaryEl = document.getElementById("summary");
    summaryEl.innerHTML =
      "<h3>" + escapeHtml(ROUTE_SUMMARY.start_label) +
      " &rarr; " + escapeHtml(ROUTE_SUMMARY.finish_label) + "</h3>" +
      "<div><strong>Distance:</strong> " +
      escapeHtml(ROUTE_SUMMARY.distance_miles) + " mi</div>" +
      "<div><strong>Duration:</strong> " +
      escapeHtml(ROUTE_SUMMARY.duration_minutes) + " min</div>" +
      "<div><strong>Total Fuel Cost:</strong> $" +
      escapeHtml(ROUTE_SUMMARY.total_fuel_cost) + "</div>" +
      "<div><strong>Gallons Purchased:</strong> " +
      escapeHtml(ROUTE_SUMMARY.total_gallons_purchased) + " gal</div>" +
      "<div><strong>Fuel Stops:</strong> " +
      escapeHtml(ROUTE_SUMMARY.fuel_stops_count) + "</div>";

    const map = L.map("map");
    L.tileLayer("https://{{s}}.tile.openstreetmap.org/{{z}}/{{x}}/{{y}}.png", {{
      maxZoom: 18,
      attribution: "&copy; OpenStreetMap contributors"
    }}).addTo(map);

    const layer = L.geoJSON(ROUTE_GEOJSON, {{
      style: function(feature) {{
        if (feature.properties && feature.properties.role === "route") {{
          return {{ color: "#2563eb", weight: 4, opacity: 0.85 }};
        }}
        return {{}};
      }},
      pointToLayer: function(feature, latlng) {{
        const p = feature.properties || {{}};
        if (p.role === "fuel_stop") {{
          const icon = L.divIcon({{
            className: "stop-pin",
            html: escapeHtml(p.order),
            iconSize: [24, 24],
            iconAnchor: [12, 12]
          }});
          return L.marker(latlng, {{ icon: icon }});
        }}
        const color = p.role === "start" ? "#16a34a" : "#dc2626";
        return L.circleMarker(latlng, {{
          radius: 8,
          fillColor: color,
          color: "#ffffff",
          weight: 2,
          fillOpacity: 1
        }});
      }},
      onEachFeature: function(feature, featureLayer) {{
        const p = feature.properties || {{}};
        if (p.role === "start" || p.role === "finish") {{
          featureLayer.bindPopup(
            "<strong>" + escapeHtml(p.role.toUpperCase()) + "</strong><br/>" +
            escapeHtml(p.label)
          );
        }} else if (p.role === "fuel_stop") {{
          featureLayer.bindPopup(
            "<strong>#" + escapeHtml(p.order) + " " + escapeHtml(p.name) + "</strong><br/>" +
            escapeHtml(p.address) + ", " + escapeHtml(p.city) +
            ", " + escapeHtml(p.state) + "<br/>" +
            "Price: $" + escapeHtml(p.price_per_gallon) + "/gal<br/>" +
            "Gallons: " + escapeHtml(p.gallons_purchased) + "<br/>" +
            "Cost: $" + escapeHtml(p.cost) + "<br/>" +
            "Precision: " + escapeHtml(p.location_precision)
          );
        }}
      }}
    }}).addTo(map);

    map.fitBounds(layer.getBounds(), {{ padding: [30, 30] }});
  </script>
</body>
</html>
"""
