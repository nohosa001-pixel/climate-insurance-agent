"""
Geospatial Utilities for EUDR GeoJSON Polygon Parsing.
Computes centroid (lat, lng), geodesic area in hectares, and canonical SHA-256 polygon hash.
"""

import hashlib
import json
import math
from typing import Any, Dict, List, Tuple


EARTH_RADIUS_M = 6_371_008.8


def parse_geojson_polygon(geojson: Dict[str, Any]) -> Dict[str, Any]:
    """
    Validate and summarize a GeoJSON Polygon (outer ring).
    GeoJSON coordinates follow [longitude, latitude] order.
    """
    if not isinstance(geojson, dict) or geojson.get("type") != "Polygon":
        raise ValueError("geojson_polygon must be a GeoJSON object with type='Polygon'")

    coords = geojson.get("coordinates")
    if not isinstance(coords, list) or not coords or not isinstance(coords[0], list):
        raise ValueError("geojson_polygon.coordinates must contain an outer linear ring")

    ring: List[Tuple[float, float]] = []
    for pt in coords[0]:
        if not isinstance(pt, (list, tuple)) or len(pt) < 2:
            raise ValueError("Each polygon vertex must be [lng, lat]")
        lng, lat = float(pt[0]), float(pt[1])
        if not (-180.0 <= lng <= 180.0 and -90.0 <= lat <= 90.0):
            raise ValueError(f"Polygon vertex out of bounds: [{lng}, {lat}]")
        ring.append((lng, lat))

    if len(ring) < 3:
        raise ValueError("Polygon outer ring must have at least 3 vertices")

    # Exclude closing vertex if ring is closed for centroid calculation
    unique_pts = ring[:-1] if len(ring) > 3 and ring[0] == ring[-1] else ring
    centroid_lng = sum(p[0] for p in unique_pts) / len(unique_pts)
    centroid_lat = sum(p[1] for p in unique_pts) / len(unique_pts)

    area_ha = _polygon_area_hectares(ring, centroid_lat)
    canonical = json.dumps([[round(p[0], 6), round(p[1], 6)] for p in ring], separators=(",", ":"))
    polygon_hash = "0x" + hashlib.sha256(canonical.encode()).hexdigest()

    return {
        "centroid_lat": round(centroid_lat, 6),
        "centroid_lng": round(centroid_lng, 6),
        "vertex_count": len(unique_pts),
        "area_hectares": round(area_ha, 2),
        "polygon_hash": polygon_hash,
    }


def _polygon_area_hectares(ring: List[Tuple[float, float]], ref_lat_deg: float) -> float:
    """Equirectangular local tangent-plane shoelace area in hectares (1 ha = 10,000 m^2)."""
    pts = ring if ring[0] == ring[-1] else ring + [ring[0]]
    cos_lat = math.cos(math.radians(ref_lat_deg))
    m_per_deg_lat = (math.pi / 180.0) * EARTH_RADIUS_M
    m_per_deg_lng = m_per_deg_lat * cos_lat

    area_2 = 0.0
    for i in range(len(pts) - 1):
        x1, y1 = pts[i][0] * m_per_deg_lng, pts[i][1] * m_per_deg_lat
        x2, y2 = pts[i + 1][0] * m_per_deg_lng, pts[i + 1][1] * m_per_deg_lat
        area_2 += (x1 * y2) - (x2 * y1)

    area_m2 = abs(area_2) * 0.5
    return area_m2 / 10_000.0
