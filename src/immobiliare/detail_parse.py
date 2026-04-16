"""Parser per le pagine di dettaglio di immobiliare.it.

La struttura è Next.js come la listing, ma il payload è in
props.pageProps.detailData.realEstate (non in un array di risultati).
"""
from __future__ import annotations

import json
import re
from typing import Any

from selectolax.parser import HTMLParser


def extract_detail_data(html: str) -> dict[str, Any]:
    """Estrae il dict realEstate dalla pagina di dettaglio."""
    tree = HTMLParser(html)
    node = tree.css_first("script#__NEXT_DATA__")
    if node is None:
        raise ValueError("__NEXT_DATA__ non trovato nella pagina dettaglio")
    data = json.loads(node.text())
    try:
        return data["props"]["pageProps"]["detailData"]["realEstate"]
    except (KeyError, TypeError) as e:
        raise ValueError(f"Struttura detailData non trovata: {e}")


def _parse_euro_monthly(s: str | None) -> float | None:
    """'€ 50/mese' → 50.0   '€ 600/anno' → 50.0   None → None"""
    if not s:
        return None
    numbers = re.findall(r"[\d.]+", s.replace(".", "").replace(",", "."))
    if not numbers:
        return None
    val = float(numbers[0])
    if "/anno" in s.lower() or "anno" in s.lower():
        val /= 12
    return round(val, 1)


def _parse_int_from_str(s: Any) -> int | None:
    if s is None:
        return None
    if isinstance(s, int):
        return s
    m = re.search(r"\d+", str(s))
    return int(m.group()) if m else None


def flatten_detail(re_obj: dict[str, Any]) -> dict[str, Any]:
    """Appiattisce il realEstate di dettaglio nei campi rilevanti per lo scoring.

    Tutti i campi sono prefissati con 'd_' per distinguerli dai campi listing.
    """
    props = re_obj.get("properties") or [{}]
    p = props[0] if props else {}

    energy = p.get("energy") or {}
    energy_class_obj = energy.get("class") or {}
    costs = p.get("costs") or {}
    floor_obj = p.get("floor") or {}
    multimedia = p.get("multimedia") or {}

    # Features: unione di ga4features (list) e features (list)
    ga4 = p.get("ga4features") or []
    feats = p.get("features") or []
    all_features = set(f.lower() for f in (ga4 + feats) if isinstance(f, str))

    description = p.get("description") or p.get("defaultDescription") or ""

    return {
        "d_energy_class": energy_class_obj.get("name"),
        "d_heating_type": energy.get("heatingType") or p.get("ga4Heating"),
        "d_epi": energy.get("epi"),
        "d_condition": p.get("ga4Condition") or p.get("condition"),
        "d_condition_id": p.get("conditionId"),
        "d_condominium_expenses": _parse_euro_monthly(costs.get("condominiumExpenses")),
        "d_heating_expenses_monthly": _parse_euro_monthly(costs.get("heatingExpenses")),
        "d_building_year": p.get("buildingYear"),
        "d_floors_building": _parse_int_from_str(p.get("floors")),
        "d_floor_value": floor_obj.get("floorOnlyValue") or floor_obj.get("abbreviation"),
        "d_elevator": p.get("elevator"),
        "d_surface": _parse_int_from_str(p.get("surfaceValue") or p.get("surface")),
        "d_rooms": _parse_int_from_str(p.get("rooms")),
        "d_bathrooms": _parse_int_from_str(p.get("bathrooms")),
        "d_bedrooms": _parse_int_from_str(p.get("bedRoomsNumber")),
        "d_availability": p.get("availability"),
        "d_kitchen": p.get("kitchenStatus"),
        "d_description": description,
        "d_description_len": len(description),
        "d_photo_count": len(multimedia.get("photos") or []),
        # Feature booleans — derivati da all_features
        "d_has_balcone": any("balcone" in f for f in all_features),
        "d_has_terrazzo": any("terrazzo" in f for f in all_features),
        "d_has_cantina": any("cantina" in f for f in all_features),
        "d_has_box": any(k in f for f in all_features for k in ("box", "garage", "posto auto")),
        "d_has_posto_auto": any("posto auto" in f for f in all_features),
        "d_has_doppia_esposizione": any("doppia" in f or "tripla" in f for f in all_features),
        "d_has_giardino": any("giardino" in f for f in all_features),
        "d_has_luminoso": "luminoso" in description.lower() or any("luminoso" in f for f in all_features),
        "d_has_silenzioso": "silenzioso" in description.lower(),
        "d_features_list": list(all_features),
    }
