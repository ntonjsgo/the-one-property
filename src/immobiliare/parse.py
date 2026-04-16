"""Estrazione dati strutturati dalle pagine di immobiliare.it.

immobiliare.it è un sito Next.js: ogni pagina ha uno script `#__NEXT_DATA__`
con il payload SSR in JSON. Parsare quello è molto più affidabile che fare
scraping del DOM renderizzato, perché cambia meno spesso.
"""
from __future__ import annotations

import json
from typing import Any

from selectolax.parser import HTMLParser


def extract_next_data(html: str) -> dict[str, Any]:
    """Estrae il payload Next.js SSR."""
    tree = HTMLParser(html)
    node = tree.css_first("script#__NEXT_DATA__")
    if node is None:
        raise ValueError("__NEXT_DATA__ non trovato — la pagina potrebbe essere una challenge Cloudflare")
    return json.loads(node.text())


def extract_listings(next_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Estrae la lista di annunci grezzi dal payload Next.

    La struttura tipica è:
      props.pageProps.dehydratedState.queries[].state.data.results[]
    ma la chiave precisa può cambiare. Cerchiamo ricorsivamente un array 'results'
    con oggetti che hanno 'realEstate', che è la forma degli annunci.
    """
    hits: list[dict[str, Any]] = []

    def walk(obj: Any) -> None:
        if isinstance(obj, dict):
            if "results" in obj and isinstance(obj["results"], list):
                for item in obj["results"]:
                    if isinstance(item, dict) and "realEstate" in item:
                        hits.append(item)
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)

    walk(next_data)
    return hits


def extract_total_pages(next_data: dict[str, Any]) -> int | None:
    """Cerca il numero totale di pagine nel payload, se presente."""
    def walk(obj: Any) -> int | None:
        if isinstance(obj, dict):
            if "maxPages" in obj and isinstance(obj["maxPages"], int):
                return obj["maxPages"]
            if "totalAds" in obj and isinstance(obj["totalAds"], int):
                # 25 annunci per pagina è lo standard di immobiliare
                return (obj["totalAds"] // 25) + 1
            for v in obj.values():
                r = walk(v)
                if r is not None:
                    return r
        elif isinstance(obj, list):
            for v in obj:
                r = walk(v)
                if r is not None:
                    return r
        return None

    return walk(next_data)


def _parse_int(v: Any) -> int | None:
    """Estrae un intero da campi tipo '58 m²', '2', 58, None."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(v)
    if isinstance(v, str):
        import re as _re
        m = _re.search(r"\d+", v.replace(".", "").replace(",", ""))
        return int(m.group()) if m else None
    return None


def _dict_val(d: Any, *keys: str) -> Any:
    """Naviga d[k1][k2]... se d è dict, altrimenti None."""
    for k in keys:
        if not isinstance(d, dict):
            return None
        d = d.get(k)
    return d


def flatten_listing(raw: dict[str, Any]) -> dict[str, Any]:
    """Appiattisce un annuncio grezzo in un dict flat adatto a Parquet.

    Path verificati sulla struttura `realEstate.properties[0]` di immobiliare.it
    (aprile 2026). Campi che sono None qui (energy, condition, ...) esistono
    solo sulla pagina di dettaglio, non nella listing.
    """
    re_obj = raw.get("realEstate", {}) or {}
    props = re_obj.get("properties") or [{}]
    prop = props[0] if props else {}
    location = prop.get("location", {}) or {}
    price_info = re_obj.get("price") or prop.get("price") or {}

    # ga4features è una lista di amenities (non un dict)
    features = prop.get("ga4features") or []
    features_set = set(features) if isinstance(features, list) else set()

    # advertiser è dict con "agency" (se agenzia) oppure null/assente (se privato)
    advertiser = re_obj.get("advertiser") or {}
    agency = advertiser.get("agency") if isinstance(advertiser, dict) else None
    advertiser_type = "agenzia" if agency else "privato"
    agency_name = _dict_val(agency, "displayName") or _dict_val(agency, "label")

    return {
        "id": re_obj.get("id"),
        "uuid": re_obj.get("uuid"),
        "url": _dict_val(raw, "seo", "url"),
        "title": prop.get("caption") or re_obj.get("title"),
        "description": prop.get("description"),
        "price": price_info.get("value"),
        "price_formatted": price_info.get("formattedValue"),
        "price_range": price_info.get("priceRange"),
        "surface": _parse_int(prop.get("surface")),
        "surface_raw": prop.get("surface"),
        "rooms": _parse_int(prop.get("rooms")),
        "bathrooms": _parse_int(prop.get("bathrooms")),
        "bedrooms": _parse_int(prop.get("bedRoomsNumber")),
        "floor": _dict_val(prop, "floor", "value"),
        "floor_abbr": _dict_val(prop, "floor", "abbreviation"),
        "has_elevator": bool(prop.get("elevator")) if prop.get("elevator") is not None else None,
        "energy_class": _dict_val(prop, "energy", "class"),
        "condition": prop.get("ga4Condition") or prop.get("condition"),
        "heating": prop.get("ga4Heating"),
        "typology": _dict_val(prop, "typology", "name") or prop.get("typologyGA4Translation"),
        "category": _dict_val(prop, "category", "name"),
        "features": list(features_set),
        "features_count": len(features_set),
        "lat": location.get("latitude"),
        "lng": location.get("longitude"),
        "city": location.get("city"),
        "macrozone": location.get("macrozone"),
        "microzone": location.get("microzone"),
        "address": location.get("address"),
        "advertiser_type": advertiser_type,
        "agency_name": agency_name,
        "is_luxury": re_obj.get("luxury"),
        "photo_count": len(prop.get("multimedia", {}).get("photos", [])) if isinstance(prop.get("multimedia"), dict) else None,
        "raw_json": json.dumps(raw, ensure_ascii=False),
    }
