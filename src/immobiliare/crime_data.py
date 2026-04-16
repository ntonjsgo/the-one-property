"""Statistiche criminalità provinciali da ISTAT SDMX API.

Dataset: DCCV_DELITTIPS — "Delitti denunciati dalle forze di polizia"
Granularità: provinciale (la più fine disponibile via API pubblica ISTAT).
Cache mensile in data/external/crime_{PROVINCE_CODE}.json.

ATTENZIONE: L'API ISTAT è rate-limited a 5 req/min per IP.
Violarlo causa blocco IP di 1-2 giorni. Il modulo rispetta questo limite.

Uso:
    from immobiliare.crime_data import fetch_crime_stats
    stats = fetch_crime_stats()
    # {"province": "TO", "delitti_per_100k": 4123, "anno": 2022, ...}
"""
from __future__ import annotations

import csv
import io
import json
import logging
import time
from datetime import date
from pathlib import Path

from curl_cffi import requests as cffi_requests

from .config import CITY_NAME, PROVINCE_CODE, PROVINCE_ISTAT

log = logging.getLogger(__name__)

EXTERNAL_DIR = Path("data/external")
ISTAT_BASE = "https://esploradati.istat.it/SDMXWS/rest"

# Dataset ISTAT per delitti denunciati
DATAFLOW_ID = "IT1:DCCV_DELITTIPS(1.0)"

# Popolazione provinciale di riferimento per normalizzazione /100k
# Dati ISTAT 2022 — aggiornare se necessario o scaricare dinamicamente
PROVINCE_POPULATION: dict[str, int] = {
    "TO": 2_218_000,
    "MI": 3_238_000,
    "RM": 4_342_000,
    "NA": 3_059_000,
    "GE": 841_000,
    "BO": 1_015_000,
    "FI": 999_000,
    "BA": 1_226_000,
    "PA": 1_239_000,
    "VE": 854_000,
}

# Classificazione delitti per tipo — usato per breakdown
REATO_TYPES = {
    "OMICIDI": "Omicidi volontari",
    "RAPINE": "Rapine",
    "FURTI": "Furti",
    "TRUFFE": "Truffe e frodi",
    "ESTORSIONI": "Estorsioni",
    "DROGA": "Produzione/traffico stupefacenti",
    "TOTALE": "Totale delitti",
}


def _sdmx_query(path: str, accept_csv: bool = True) -> str | None:
    """Query ISTAT SDMX API con rate-limit respect."""
    url = f"{ISTAT_BASE}/{path}"
    headers = {}
    if accept_csv:
        headers["Accept"] = "application/vnd.sdmx.data+csv;version=1.0.0"

    try:
        resp = cffi_requests.get(url, headers=headers, timeout=30, impersonate="chrome131")
        if resp.status_code == 200:
            return resp.text
        log.warning("ISTAT API status %d per %s", resp.status_code, url)
        return None
    except Exception as e:
        log.warning("ISTAT API errore: %s", e)
        return None
    finally:
        # Rate limit: max 5 req/min → aspetta 13s dopo ogni query
        time.sleep(13)


def _parse_sdmx_csv(csv_text: str) -> list[dict]:
    """Parsa il CSV SDMX ISTAT in lista di dict."""
    rows = []
    try:
        reader = csv.DictReader(io.StringIO(csv_text))
        for row in reader:
            rows.append(dict(row))
    except Exception as e:
        log.warning("Parsing CSV ISTAT fallito: %s", e)
    return rows


def _extract_province_data(
    rows: list[dict],
    province_istat: str,
) -> dict[str, int]:
    """Estrae totale delitti per anno per la provincia."""
    # Colonne tipiche SDMX ISTAT: TERRITORIO, TIPO_DELITTO, TIME_PERIOD, OBS_VALUE
    by_year: dict[str, int] = {}
    for row in rows:
        territorio = row.get("TERRITORIO") or row.get("Territory") or ""
        tipo = (row.get("TIPO_DELITTO") or row.get("Type_of_crime") or "").upper()
        anno = row.get("TIME_PERIOD") or row.get("time_period") or ""
        valore = row.get("OBS_VALUE") or row.get("obs_value") or "0"

        # Filtra per provincia (il codice ISTAT provincia inizia con il codice numerico)
        if province_istat not in territorio and province_istat.lstrip("0") not in territorio:
            continue

        # Prendi solo il totale delitti (esclude sotto-categorie)
        if "TOTALE" not in tipo and tipo not in ("", "_T", "TOTAL"):
            continue

        try:
            val = int(float(valore))
            if anno and val > 0:
                by_year[anno] = by_year.get(anno, 0) + val
        except (ValueError, TypeError):
            pass

    return by_year


def fetch_crime_stats(force: bool = False) -> dict:
    """Scarica e cacha le statistiche criminalità provinciali da ISTAT.

    Returns:
        dict con campi:
        - province: sigla provincia (es. "TO")
        - city: nome città
        - delitti_totali: numero assoluto
        - delitti_per_100k: tasso normalizzato su 100.000 abitanti
        - anno: anno di riferimento dei dati
        - fonte: stringa attributo sorgente
        - disponibile: bool (False se ISTAT non raggiungibile)
    """
    EXTERNAL_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = EXTERNAL_DIR / f"crime_{PROVINCE_CODE}.json"

    # Usa cache se recente (< 30 giorni)
    if cache_file.exists() and not force:
        try:
            cached = json.loads(cache_file.read_text(encoding="utf-8"))
            cache_date = cached.get("_cache_date", "")
            today = date.today().isoformat()
            # Rinnova se mese diverso
            if cache_date[:7] == today[:7]:
                cached.pop("_cache_date", None)
                return cached
        except Exception:
            pass

    log.info("Scaricando statistiche criminalità ISTAT per provincia %s...", PROVINCE_CODE)

    # Query SDMX: dati annuali per delitti totali, territorio=provincia
    # Struttura chiave: A (annuale) . {TERRITORIO} . _T (totale delitti)
    path = f"data/{DATAFLOW_ID}/A.{PROVINCE_ISTAT}._T?lastNObservations=5"
    csv_text = _sdmx_query(path)

    result: dict = {
        "province": PROVINCE_CODE,
        "city": CITY_NAME,
        "delitti_totali": None,
        "delitti_per_100k": None,
        "anno": None,
        "fonte": "ISTAT DCCV_DELITTIPS",
        "disponibile": False,
    }

    if csv_text:
        rows = _parse_sdmx_csv(csv_text)
        by_year = _extract_province_data(rows, PROVINCE_ISTAT)

        if by_year:
            # Prendi l'anno più recente
            latest_anno = max(by_year.keys())
            delitti_totali = by_year[latest_anno]
            pop = PROVINCE_POPULATION.get(PROVINCE_CODE, 500_000)
            delitti_per_100k = round(delitti_totali / pop * 100_000)

            # Classificazione rispetto alla media nazionale (~3500/100k ab.)
            if delitti_per_100k < 2500:
                rank_desc = "bassa criminalità (sotto media nazionale)"
            elif delitti_per_100k < 4000:
                rank_desc = "criminalità nella media nazionale"
            elif delitti_per_100k < 6000:
                rank_desc = "criminalità sopra media nazionale"
            else:
                rank_desc = "alta criminalità (grandi città)"

            result.update({
                "delitti_totali": delitti_totali,
                "delitti_per_100k": delitti_per_100k,
                "anno": int(latest_anno),
                "rank_description": rank_desc,
                "disponibile": True,
            })
        else:
            log.warning("Nessun dato ISTAT trovato per provincia %s (ISTAT: %s)", PROVINCE_CODE, PROVINCE_ISTAT)
    else:
        log.warning("ISTAT API non raggiungibile — dati criminalità non disponibili")

    # Cacha (anche i fallimenti, per evitare martellamento API)
    cache_data = {**result, "_cache_date": date.today().isoformat()}
    cache_file.write_text(json.dumps(cache_data, ensure_ascii=False, indent=2), encoding="utf-8")

    return result


def load_cached_crime_stats() -> dict:
    """Carica statistiche criminalità dalla cache senza download."""
    cache_file = EXTERNAL_DIR / f"crime_{PROVINCE_CODE}.json"
    if cache_file.exists():
        try:
            data = json.loads(cache_file.read_text(encoding="utf-8"))
            data.pop("_cache_date", None)
            return data
        except Exception:
            pass
    return {"province": PROVINCE_CODE, "city": CITY_NAME, "disponibile": False}
