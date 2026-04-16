"""Distanze a servizi urbani via OpenStreetMap Overpass API.

Nessuna API key richiesta. Cache in-memory per evitare query duplicate
su annunci nella stessa area (griglia ~500m).
"""
from __future__ import annotations

import math
import time
from functools import lru_cache

from curl_cffi import requests

from .config import CITY_CENTER

OVERPASS_URL = "https://overpass-api.de/api/interpreter"


def haversine(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Distanza in metri tra due coordinate."""
    R = 6_371_000
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def _grid_key(lat: float, lng: float, step: float = 0.005) -> tuple[int, int]:
    """Griglia ~500m — annunci nello stesso quadrante condividono la query."""
    return (round(lat / step), round(lng / step))


@lru_cache(maxsize=2048)
def _overpass_query_cached(grid_lat: int, grid_lng: int, step: float = 0.005) -> dict:
    """Query Overpass cacheata per griglia. Ritorna dict con liste di nodi."""
    lat = grid_lat * step
    lng = grid_lng * step

    # Raggio di ricerca conservativo — poi filtriamo per distanza reale
    query = f"""
[out:json][timeout:15];
(
  node["station"="subway"](around:1500,{lat},{lng});
  node["subway"="yes"](around:1500,{lat},{lng});
  node["railway"="tram_stop"](around:800,{lat},{lng});
  node["railway"="subway_entrance"](around:1500,{lat},{lng});
  node["shop"="supermarket"](around:1000,{lat},{lng});
  node["shop"="convenience"](around:600,{lat},{lng});
  way["leisure"="park"][name](around:800,{lat},{lng});
  node["amenity"="pharmacy"](around:600,{lat},{lng});
  node["amenity"="school"](around:800,{lat},{lng});
  node["amenity"="cafe"](around:500,{lat},{lng});
  node["amenity"="bar"](around:500,{lat},{lng});
  node["amenity"="restaurant"](around:500,{lat},{lng});
);
out center;
"""
    for attempt in range(3):
        try:
            resp = requests.post(
                OVERPASS_URL,
                data={"data": query},
                timeout=20,
                impersonate="chrome131",
            )
            resp.raise_for_status()
            elements = resp.json().get("elements", [])
            result: dict[str, list] = {
                "metro": [], "tram": [], "supermarket": [],
                "park": [], "pharmacy": [], "school": [],
                "food": [],
            }
            for el in elements:
                tags = el.get("tags", {})
                # centro/coordinates per way (park)
                elat = el.get("lat") or (el.get("center") or {}).get("lat")
                elng = el.get("lon") or (el.get("center") or {}).get("lon")
                if elat is None:
                    continue
                coord = (float(elat), float(elng))
                if tags.get("station") == "subway" or tags.get("subway") == "yes" or tags.get("railway") == "subway_entrance":
                    result["metro"].append(coord)
                elif tags.get("railway") == "tram_stop":
                    result["tram"].append(coord)
                elif tags.get("shop") in ("supermarket", "convenience"):
                    result["supermarket"].append(coord)
                elif tags.get("leisure") == "park":
                    result["park"].append(coord)
                elif tags.get("amenity") == "pharmacy":
                    result["pharmacy"].append(coord)
                elif tags.get("amenity") == "school":
                    result["school"].append(coord)
                elif tags.get("amenity") in ("cafe", "bar", "restaurant"):
                    result["food"].append(coord)
            return result
        except Exception:
            if attempt < 2:
                time.sleep(3)
    return {"metro": [], "tram": [], "supermarket": [], "park": [], "pharmacy": [], "school": [], "food": []}


def _min_dist(coords: list[tuple], lat: float, lng: float) -> float | None:
    if not coords:
        return None
    return min(haversine(lat, lng, c[0], c[1]) for c in coords)


def get_proximity(lat: float, lng: float) -> dict[str, float | None]:
    """Ritorna distanze in metri ai servizi principali per un punto."""
    gk = _grid_key(lat, lng)
    data = _overpass_query_cached(gk[0], gk[1])

    dist_metro = _min_dist(data["metro"], lat, lng)
    dist_tram = _min_dist(data["tram"], lat, lng)
    dist_super = _min_dist(data["supermarket"], lat, lng)
    dist_park = _min_dist(data["park"], lat, lng)
    dist_pharma = _min_dist(data["pharmacy"], lat, lng)
    dist_school = _min_dist(data["school"], lat, lng)
    food_500m = sum(1 for c in data["food"] if haversine(lat, lng, c[0], c[1]) <= 500)
    services_500m = sum(
        1 for category in ("supermarket", "pharmacy", "school", "food")
        for c in data[category]
        if haversine(lat, lng, c[0], c[1]) <= 500
    )
    dist_centro = haversine(lat, lng, *TORINO_CENTER)

    return {
        "prox_dist_metro": dist_metro,
        "prox_dist_tram": dist_tram,
        "prox_dist_super": dist_super,
        "prox_dist_park": dist_park,
        "prox_dist_pharma": dist_pharma,
        "prox_dist_school": dist_school,
        "prox_food_500m": float(food_500m),
        "prox_services_500m": float(services_500m),
        "prox_dist_centro": dist_centro,
    }
