"""Motore di scoring 40 parametri per la valutazione di un appartamento.

Ogni parametro produce un punteggio 0-10. Il totale è la media pesata
normalizzata a 100. I pesi riflettono l'importanza relativa per un acquirente
di prima casa a Torino nel range 120-200k.

CATEGORIE E PESI TOTALI:
  Prezzo / Valore       22 pts  ████████████████████████
  Qualità costruttiva   15 pts  ████████████████
  Posizione             18 pts  ████████████████████
  Dimensioni/layout     10 pts  ██████████
  Piano & accesso        9 pts  █████████
  Dotazioni extra        8 pts  ████████
  Spese                  8 pts  ████████
  Annuncio/signaling     5 pts  █████
  Keywords               5 pts  █████
  ────────────────────  100 pts
"""
from __future__ import annotations

import re
from typing import Any

# ---------------------------------------------------------------------------
# Tabelle di conversione
# ---------------------------------------------------------------------------

ENERGY_SCORES: dict[str, float] = {
    "A4": 10, "A3": 9, "A2": 8, "A1": 7,
    "B": 6, "C": 5, "D": 4, "E": 3, "F": 2, "G": 1,
}

CONDITION_SCORES: dict[str, float] = {
    "ristrutturato": 10,
    "ottimo": 9,
    "buono": 7,
    "abitabile": 5,
    "da ristrutturare": 2,
    "da rivedere": 1,
}

# Pesi (somma = 100)
WEIGHTS: dict[str, float] = {
    # --- PREZZO / VALORE (18) ---
    "p01_delta_eur_m2_zona":     9,  # % risparmio vs mediana zona
    "p02_eur_m2_assoluto":       3,  # €/m² assoluto (minore = meglio)
    "p03_prezzo_budget_fit":     3,  # aderenza al budget ideale (140-180k)
    "p04_calo_prezzo_storico":   3,  # riduzione prezzo dal primo snapshot

    # --- QUALITÀ COSTRUTTIVA (15) ---
    "p05_stato_immobile":        7,  # condizioni: ristrutturato vs da ristr.
    "p06_classe_energetica":     5,  # A-G
    "p07_riscaldamento_autonomo":3,  # autonomo >> centralizzato

    # --- POSIZIONE (17) ---
    "p08_dist_metro":            5,  # distanza fermata metro
    "p09_dist_tram":             1,  # distanza fermata tram (peso ridotto — coperto da p08)
    "p10_dist_supermercato":     3,  # distanza supermercato
    "p11_dist_parco":            2,  # distanza parco
    "p12_walkability":           4,  # servizi entro 500m
    "p13_dist_centro":           2,  # distanza da Piazza Castello

    # --- DIMENSIONI / LAYOUT (9) ---
    "p14_superficie":            4,  # mq (ottimale 80-100)
    "p15_mq_per_locale":         2,  # superficie / locali
    "p16_numero_bagni":          2,  # 1 ok, 2 = bonus
    "p17_cucina_abitabile":      1,  # cucina abitabile vs a vista

    # --- PIANO & ACCESSO (9) ---
    "p18_piano_score":           4,  # 2-4 = top, T = malus, alto senza asc = malus
    "p19_ascensore":             2,  # presenza ascensore
    "p20_terrazzo_balcone":      2,  # terrazzo o balcone
    "p21_giardino":              1,  # giardino (bonus piano terra)

    # --- DOTAZIONI EXTRA (7) ---
    "p22_box_garage":            3,  # box o garage
    "p23_cantina":               1,  # cantina
    "p24_posto_auto":            0,  # posto auto (coperto da p22)
    "p25_libero_subito":         3,  # disponibile subito vs occupato

    # --- SPESE (8) ---
    "p26_spese_condominiali":    5,  # €/mese: <80=9, 80-150=7, 150-250=5, >250=3
    "p27_anno_costruzione":      3,  # età edificio (post 1990 o ristrutturato recente)

    # --- ANNUNCIO / SIGNALING (5) ---
    "p28_foto_count":            2,  # n. foto (qualità annuncio)
    "p29_descrizione_qualita":   1,  # lunghezza e completezza descrizione
    "p30_venditore_tipo":        1,  # privato = più trattabile
    "p31_trattabile":            1,  # keyword "trattabile" in descrizione

    # --- KEYWORDS BONUS/MALUS (7) ---
    "p32_kw_luminoso":           1,
    "p33_kw_silenzioso":         1,
    "p34_kw_doppia_esposizione": 1,
    "p35_kw_ristrutturato_recente": 1,
    "p36_kw_nuda_proprieta":     1,  # malus (0 se presente)
    "p37_kw_asta_pignoramenti":  1,  # malus
    "p38_kw_umidita_problemi":   1,  # malus

    # --- ALTRO (5) ---
    "p39_dist_farmacia":         1,  # distanza farmacia
    "p40_microzona_rank":        4,  # rank relativo microzona
}

assert abs(sum(WEIGHTS.values()) - 100) < 0.01, f"Pesi != 100: {sum(WEIGHTS.values())}"


def _clamp(v: float, lo: float = 0, hi: float = 10) -> float:
    return max(lo, min(hi, v))


def _dist_score(dist_m: float | None, good_m: float, max_m: float) -> float:
    """Punteggio 0-10 per distanza: 0m → 10, good_m → 7, max_m → 0."""
    if dist_m is None:
        return 4.0  # sconosciuta = valore neutro
    if dist_m <= good_m:
        return 10.0
    if dist_m >= max_m:
        return 0.0
    return 10.0 * (1 - (dist_m - good_m) / (max_m - good_m))


def score_listing(row: dict[str, Any], zone_medians: dict[str, float]) -> dict[str, float]:
    """Calcola i 40 punteggi parziali + totale pesato per un annuncio.

    Args:
        row: dict flat dell'annuncio (listing + detail + proximity).
        zone_medians: {microzone: mediana_eur_m2} calcolata sull'intero dataset.

    Returns:
        dict con p01_...p40_ + 'score_total' (0-100).
    """
    scores: dict[str, float] = {}

    price: float = row.get("price") or 0
    surface: float = (row.get("d_surface") or row.get("surface") or 0)
    eur_m2: float = price / surface if surface > 0 else 0
    microzone: str = row.get("microzone") or ""
    zone_median: float = zone_medians.get(microzone, 2200.0)
    desc: str = (row.get("d_description") or "").lower()

    # --- P01 delta €/m² vs zona ---
    if eur_m2 > 0 and zone_median > 0:
        delta = (zone_median - eur_m2) / zone_median  # positivo = più economico
        scores["p01_delta_eur_m2_zona"] = _clamp(5 + delta * 25)  # ±25% → 0-10
    else:
        scores["p01_delta_eur_m2_zona"] = 5.0

    # --- P02 €/m² assoluto ---
    if eur_m2 > 0:
        # 1400 = 10, 2200 = 5, 3000+ = 0
        scores["p02_eur_m2_assoluto"] = _clamp(10 - max(0, (eur_m2 - 1400) / 160))
    else:
        scores["p02_eur_m2_assoluto"] = 5.0

    # --- P03 aderenza budget (ideale 140-180k) ---
    if price > 0:
        ideal_mid = 160_000
        dev = abs(price - ideal_mid) / ideal_mid
        scores["p03_prezzo_budget_fit"] = _clamp(10 - dev * 20)
    else:
        scores["p03_prezzo_budget_fit"] = 5.0

    # --- P04 calo prezzo storico ---
    price_drop_pct: float = row.get("price_drop_pct") or 0.0
    scores["p04_calo_prezzo_storico"] = _clamp(5 + price_drop_pct * 0.5)

    # --- P05 stato immobile ---
    condition_raw = (row.get("d_condition") or row.get("condition") or "").lower()
    cond_score = 5.0
    for key, val in CONDITION_SCORES.items():
        if key in condition_raw:
            cond_score = val
            break
    scores["p05_stato_immobile"] = cond_score

    # --- P06 classe energetica ---
    ec = (row.get("d_energy_class") or "").strip().upper()
    scores["p06_classe_energetica"] = ENERGY_SCORES.get(ec, 4.0)

    # --- P07 riscaldamento autonomo ---
    heat = (row.get("d_heating_type") or row.get("heating") or "").lower()
    if "autonomo" in heat:
        scores["p07_riscaldamento_autonomo"] = 10.0
    elif "centralizzato" in heat or "centrale" in heat:
        scores["p07_riscaldamento_autonomo"] = 4.0
    else:
        scores["p07_riscaldamento_autonomo"] = 5.0

    # --- P08 distanza metro ---
    scores["p08_dist_metro"] = _dist_score(row.get("prox_dist_metro"), 300, 1200)

    # --- P09 distanza tram ---
    dist_pt = min(
        v for v in [row.get("prox_dist_metro"), row.get("prox_dist_tram")] if v is not None
    ) if any(v is not None for v in [row.get("prox_dist_metro"), row.get("prox_dist_tram")]) else None
    scores["p09_dist_tram"] = _dist_score(dist_pt, 250, 800)

    # --- P10 distanza supermercato ---
    scores["p10_dist_supermercato"] = _dist_score(row.get("prox_dist_super"), 200, 700)

    # --- P11 distanza parco ---
    scores["p11_dist_parco"] = _dist_score(row.get("prox_dist_park"), 300, 1000)

    # --- P12 walkability (servizi entro 500m) ---
    svc = row.get("prox_services_500m") or 0
    scores["p12_walkability"] = _clamp(svc * 0.8)

    # --- P13 distanza centro ---
    scores["p13_dist_centro"] = _dist_score(row.get("prox_dist_centro"), 1500, 5000)

    # --- P14 superficie ---
    s = surface
    if 80 <= s <= 100:
        scores["p14_superficie"] = 10.0
    elif 70 <= s < 80 or 100 < s <= 115:
        scores["p14_superficie"] = 8.0
    elif 60 <= s < 70 or 115 < s <= 130:
        scores["p14_superficie"] = 6.0
    elif s >= 50:
        scores["p14_superficie"] = 4.0
    else:
        scores["p14_superficie"] = 5.0  # sconosciuta

    # --- P15 mq/locale ---
    rooms = row.get("d_rooms") or row.get("rooms") or 0
    if rooms and isinstance(rooms, str):
        rooms = int(re.search(r"\d+", rooms).group()) if re.search(r"\d+", rooms) else 0
    if rooms and surface:
        ratio = surface / int(rooms)
        scores["p15_mq_per_locale"] = _clamp(ratio / 3)  # 30mq/locale = 10
    else:
        scores["p15_mq_per_locale"] = 5.0

    # --- P16 bagni ---
    baths = row.get("d_bathrooms") or row.get("bathrooms") or 0
    if isinstance(baths, str):
        baths = int(re.search(r"\d+", baths).group()) if re.search(r"\d+", baths) else 0
    scores["p16_numero_bagni"] = {0: 3.0, 1: 7.0}.get(int(baths), 10.0)

    # --- P17 cucina abitabile ---
    kitchen = (row.get("d_kitchen") or "").lower()
    scores["p17_cucina_abitabile"] = 9.0 if "abitabile" in kitchen else 6.0

    # --- P18 piano ---
    floor_raw = row.get("d_floor_value") or row.get("floor") or ""
    floor_str = str(floor_raw).lower()
    elevator = row.get("d_elevator") or row.get("has_elevator") or False
    try:
        if "terra" in floor_str or floor_str in ("t", "0", "piano terra"):
            floor_n = 0
        elif "seminterrato" in floor_str or floor_str in ("s", "-1"):
            floor_n = -1
        else:
            m2 = re.search(r"\d+", floor_str)
            floor_n = int(m2.group()) if m2 else None
    except Exception:
        floor_n = None

    if floor_n is None:
        scores["p18_piano_score"] = 5.0
    elif floor_n < 0:
        scores["p18_piano_score"] = 1.0
    elif floor_n == 0:
        scores["p18_piano_score"] = 4.0
    elif 2 <= floor_n <= 4:
        scores["p18_piano_score"] = 10.0
    elif floor_n == 1:
        scores["p18_piano_score"] = 7.0
    elif floor_n >= 5:
        scores["p18_piano_score"] = 8.0 if elevator else 3.0
    else:
        scores["p18_piano_score"] = 6.0

    # --- P19 ascensore ---
    scores["p19_ascensore"] = 10.0 if elevator else (3.0 if (floor_n or 0) > 2 else 7.0)

    # --- P20 terrazzo/balcone ---
    has_terr = row.get("d_has_terrazzo") or False
    has_balc = row.get("d_has_balcone") or False
    features_set = set((row.get("d_features_list") or []) + (row.get("features") or []))
    # Anche da features listing
    feat_str = " ".join(str(f).lower() for f in features_set)
    if not has_terr:
        has_terr = "terrazzo" in feat_str
    if not has_balc:
        has_balc = "balcone" in feat_str
    scores["p20_terrazzo_balcone"] = 10.0 if has_terr else (7.0 if has_balc else 2.0)

    # --- P21 giardino ---
    has_giar = row.get("d_has_giardino") or "giardino" in feat_str
    scores["p21_giardino"] = 10.0 if has_giar else 5.0

    # --- P22 box/garage ---
    has_box = row.get("d_has_box") or "box" in feat_str or "garage" in feat_str
    scores["p22_box_garage"] = 9.0 if has_box else 3.0

    # --- P23 cantina ---
    has_cant = row.get("d_has_cantina") or "cantina" in feat_str
    scores["p23_cantina"] = 8.0 if has_cant else 4.0

    # --- P24 posto auto ---
    has_pa = row.get("d_has_posto_auto") or "posto auto" in feat_str
    scores["p24_posto_auto"] = 8.0 if (has_box or has_pa) else 3.0

    # --- P25 libero subito ---
    avail = (row.get("d_availability") or "").lower()
    if "libero" in avail and "da" not in avail:
        scores["p25_libero_subito"] = 10.0
    elif "libero" in avail:
        scores["p25_libero_subito"] = 7.0
    elif avail == "":
        scores["p25_libero_subito"] = 6.0  # ignoto = neutro
    else:
        scores["p25_libero_subito"] = 2.0

    # --- P26 spese condominiali ---
    spese = row.get("d_condominium_expenses")
    if spese is None:
        scores["p26_spese_condominiali"] = 5.0
    elif spese < 80:
        scores["p26_spese_condominiali"] = 9.0
    elif spese < 150:
        scores["p26_spese_condominiali"] = 7.0
    elif spese < 250:
        scores["p26_spese_condominiali"] = 5.0
    else:
        scores["p26_spese_condominiali"] = 2.0

    # --- P27 anno costruzione ---
    year = row.get("d_building_year")
    # Se ristrutturato, l'anno conta meno
    is_renovated = cond_score >= 9
    if year is None:
        scores["p27_anno_costruzione"] = 5.0
    elif year >= 2000:
        scores["p27_anno_costruzione"] = 9.0
    elif year >= 1990:
        scores["p27_anno_costruzione"] = 7.0
    elif year >= 1970:
        scores["p27_anno_costruzione"] = 5.0 if not is_renovated else 7.0
    else:
        scores["p27_anno_costruzione"] = 3.0 if not is_renovated else 6.0

    # --- P28 numero foto ---
    photos = row.get("d_photo_count") or row.get("photo_count") or 0
    scores["p28_foto_count"] = _clamp(photos * 0.6)  # 17+ = 10

    # --- P29 descrizione qualità ---
    dlen = row.get("d_description_len") or len(desc)
    scores["p29_descrizione_qualita"] = _clamp(dlen / 80)  # 800 char = 10

    # --- P30 venditore ---
    adv = row.get("advertiser_type") or ""
    scores["p30_venditore_tipo"] = 8.0 if adv == "privato" else 5.0

    # --- P31 trattabile ---
    scores["p31_trattabile"] = 9.0 if "trattabile" in desc else 5.0

    # --- P32-P38 keywords ---
    scores["p32_kw_luminoso"] = 9.0 if (row.get("d_has_luminoso") or "luminoso" in desc) else 5.0
    scores["p33_kw_silenzioso"] = 9.0 if (row.get("d_has_silenzioso") or "silenziosa" in desc) else 5.0
    has_doppia = row.get("d_has_doppia_esposizione") or "doppia esposizione" in desc or "doppia exp" in desc
    scores["p34_kw_doppia_esposizione"] = 9.0 if has_doppia else 5.0
    ristr_recente = ("ristrutturato" in desc and any(str(y) in desc for y in range(2010, 2026)))
    scores["p35_kw_ristrutturato_recente"] = 9.0 if ristr_recente else 5.0
    # Malus: 0 se presente, altrimenti pieno
    scores["p36_kw_nuda_proprieta"] = 0.0 if "nuda propri" in desc or "nuda prop" in (row.get("title") or "").lower() else 10.0
    scores["p37_kw_asta_pignoramenti"] = 0.0 if any(k in desc for k in ("asta", "pignoramento", "esecuzione")) else 10.0
    scores["p38_kw_umidita_problemi"] = 0.0 if any(k in desc for k in ("umidità", "umidita", "muffa", "infiltrazioni")) else 10.0

    # --- P39 distanza farmacia ---
    scores["p39_dist_farmacia"] = _dist_score(row.get("prox_dist_pharma"), 200, 600)

    # --- P40 microzona rank (zone più economiche = upside potenziale) ---
    if zone_medians and microzone in zone_medians:
        sorted_medians = sorted(zone_medians.values())
        rank = sorted_medians.index(zone_medians[microzone]) / max(1, len(sorted_medians) - 1)
        # Zone intermedie = valore migliore (né troppo caro né degradato)
        # Zona a metà classifica = 8, estremi = meno
        scores["p40_microzona_rank"] = _clamp(10 - abs(rank - 0.35) * 12)
    else:
        scores["p40_microzona_rank"] = 5.0

    # --- Totale pesato ---
    total = sum(scores[k] * WEIGHTS[k] for k in WEIGHTS) / 10  # /10 → 0-100
    scores["score_total"] = round(total, 2)

    return scores


def compute_zone_medians(rows: list[dict]) -> dict[str, float]:
    """Calcola il €/m² mediano per microzona sull'intero dataset."""
    from statistics import median
    by_zone: dict[str, list[float]] = {}
    for row in rows:
        price = row.get("price") or 0
        surface = row.get("d_surface") or row.get("surface") or 0
        zone = row.get("microzone") or ""
        if price > 0 and surface > 0 and zone:
            by_zone.setdefault(zone, []).append(price / surface)
    return {z: median(vals) for z, vals in by_zone.items() if vals}
