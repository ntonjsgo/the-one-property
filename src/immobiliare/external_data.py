"""Download e geocodifica dati pubblici: cantieri PNRR + BDAP MOP.

Dati cachati in data/external/ per evitare download ripetuti.
Tutti i dataset sono privi di coordinate → geocodificati con centroidi comunali
da openpolis/geojson-italy (scaricati una tantum).

Uso:
    from immobiliare.external_data import fetch_cantieri
    cantieri = fetch_cantieri()   # list[dict] pronti per l'API
"""
from __future__ import annotations

import csv
import gzip
import io
import json
import logging
from datetime import date
from pathlib import Path

from curl_cffi import requests as cffi_requests

from .config import CITY_NAME, PROVINCE_CODE, PROVINCE_ISTAT

log = logging.getLogger(__name__)

EXTERNAL_DIR = Path("data/external")

# CSV centroidi comunali (openpolis) — scaricato una tantum
COMUNI_CSV_URL = (
    "https://raw.githubusercontent.com/openpolis/geojson-italy/"
    "master/csv/municipalities_centroids.csv"
)
COMUNI_CACHE = EXTERNAL_DIR / "comuni_centroidi.csv"

# PNRR open data (aggiornato mensilmente da italiadomani.gov.it)
PNRR_CSV_URL = (
    "https://www.italiadomani.gov.it/content/dam/sogei-ng/"
    "opendata/PNRR_Progetti_di_Progetto.csv"
)

# BDAP CKAN API (opere pubbliche MOP)
BDAP_CKAN_BASE = "https://bdap-opendata.rgs.mef.gov.it/SpodCkanApi/api/3/action"

# Schema output cantieri
CANTIERI_SCHEMA = [
    "source", "title", "comune", "istat_code",
    "amount_eur", "lat", "lng", "settore", "stato",
]


# ---------------------------------------------------------------------------
# Lookup centroidi comuni
# ---------------------------------------------------------------------------

def _ensure_comuni_cache() -> dict[str, dict]:
    """Ritorna {istat_code: {lat, lng, name, province_code}} dal CSV openpolis.

    Scarica e cacha in data/external/comuni_centroidi.csv se non presente.
    ISTAT code è 6 cifre con zero padding (es. '001001' = Torino).
    """
    EXTERNAL_DIR.mkdir(parents=True, exist_ok=True)

    if not COMUNI_CACHE.exists():
        log.info("Download centroidi comuni da openpolis...")
        try:
            resp = cffi_requests.get(COMUNI_CSV_URL, timeout=30, impersonate="chrome131")
            resp.raise_for_status()
            COMUNI_CACHE.write_text(resp.text, encoding="utf-8")
            log.info("Centroidi comuni salvati in %s", COMUNI_CACHE)
        except Exception as e:
            log.warning("Impossibile scaricare centroidi comuni: %s", e)
            return {}

    comuni: dict[str, dict] = {}
    try:
        with COMUNI_CACHE.open(encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                code = str(row.get("istat_code", "") or row.get("code", "")).zfill(6)
                try:
                    lat = float(row.get("lat") or row.get("latitude") or 0)
                    lng = float(row.get("lng") or row.get("lon") or row.get("longitude") or 0)
                except (ValueError, TypeError):
                    continue
                if lat and lng:
                    comuni[code] = {
                        "lat": lat,
                        "lng": lng,
                        "name": row.get("name") or row.get("comune") or "",
                        "province_code": (row.get("province_code") or row.get("sigla") or "").upper(),
                    }
    except Exception as e:
        log.warning("Errore lettura centroidi: %s", e)

    return comuni


def _get_centroid(istat_code: str, comuni: dict[str, dict]) -> tuple[float, float] | None:
    """Ritorna (lat, lng) per un codice ISTAT comune (padded a 6 cifre)."""
    code = str(istat_code).zfill(6)
    entry = comuni.get(code)
    if entry:
        return entry["lat"], entry["lng"]

    # Prova con i primi 6 caratteri se il codice è più lungo
    code6 = code[:6]
    entry = comuni.get(code6)
    if entry:
        return entry["lat"], entry["lng"]

    return None


# ---------------------------------------------------------------------------
# PNRR
# ---------------------------------------------------------------------------

def _fetch_pnrr_raw() -> Path:
    """Scarica il CSV PNRR gzip-cachato per il mese corrente."""
    ym = date.today().strftime("%Y-%m")
    raw_path = EXTERNAL_DIR / f"pnrr_raw_{ym}.csv.gz"

    if raw_path.exists():
        return raw_path

    log.info("Download PNRR CSV (~294MB)... può richiedere alcuni minuti")
    EXTERNAL_DIR.mkdir(parents=True, exist_ok=True)

    try:
        resp = cffi_requests.get(PNRR_CSV_URL, timeout=300, impersonate="chrome131")
        resp.raise_for_status()
        with gzip.open(raw_path, "wb") as f:
            f.write(resp.content)
        log.info("PNRR CSV salvato in %s", raw_path)
    except Exception as e:
        log.warning("Download PNRR fallito: %s", e)
        raise

    return raw_path


def _parse_pnrr(raw_path: Path, comuni: dict[str, dict]) -> list[dict]:
    """Filtra il CSV PNRR per la provincia configurata e geocodifica."""
    results: list[dict] = []

    try:
        with gzip.open(raw_path, "rt", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f, delimiter=";")
            for row in reader:
                # Il codice ISTAT comune è in una colonna come COD_COMUNE o simile
                # Colonne tipiche del dataset PNRR (v12, 2026)
                istat_raw = (
                    row.get("COD_COMUNE") or
                    row.get("CODICE_COMUNE") or
                    row.get("ISTAT_COMUNE") or
                    row.get("cod_comune") or ""
                )
                istat_code = str(istat_raw).zfill(6) if istat_raw else ""

                # Filtra per provincia: il codice comune inizia con il codice provincia (3 cifre)
                if not istat_code.startswith(PROVINCE_ISTAT):
                    continue

                coords = _get_centroid(istat_code, comuni)
                if not coords:
                    continue
                lat, lng = coords

                # Normalizza l'importo (può essere con virgola decimale italiana)
                amount_raw = (
                    row.get("IMPORTO_TOTALE") or
                    row.get("FINANZIAMENTO_TOTALE") or
                    row.get("importo_totale") or "0"
                )
                try:
                    amount = float(str(amount_raw).replace(".", "").replace(",", "."))
                except (ValueError, TypeError):
                    amount = 0.0

                title = (
                    row.get("TITOLO") or
                    row.get("DESCRIZIONE") or
                    row.get("titolo") or
                    row.get("descrizione") or ""
                ).strip()[:200]

                results.append({
                    "source": "PNRR",
                    "title": title,
                    "comune": (row.get("COMUNE") or row.get("comune") or "").strip(),
                    "istat_code": istat_code,
                    "amount_eur": amount,
                    "lat": lat,
                    "lng": lng,
                    "settore": (row.get("SETTORE") or row.get("settore") or "").strip(),
                    "stato": (row.get("STATO_CUP") or row.get("stato") or "").strip(),
                })
    except Exception as e:
        log.warning("Errore parsing PNRR: %s", e)

    return results


# ---------------------------------------------------------------------------
# BDAP MOP
# ---------------------------------------------------------------------------

def _find_bdap_mop_csv_url() -> str | None:
    """Trova l'URL del CSV del dataset MOP Totale via CKAN API."""
    try:
        resp = cffi_requests.get(
            f"{BDAP_CKAN_BASE}/package_search",
            params={"q": "opere pubbliche MOP totale", "rows": 5},
            timeout=20,
            impersonate="chrome131",
        )
        resp.raise_for_status()
        results = resp.json().get("result", {}).get("results", [])
        for pkg in results:
            for resource in pkg.get("resources", []):
                fmt = (resource.get("format") or "").upper()
                url = resource.get("url") or ""
                name = (resource.get("name") or "").lower()
                if fmt == "CSV" and ("mop" in name or "totale" in name or "opere" in name):
                    return url
    except Exception as e:
        log.warning("CKAN API BDAP non raggiungibile: %s", e)

    return None


def _fetch_bdap_raw() -> Path | None:
    """Scarica il CSV BDAP MOP gzip-cachato per il mese corrente."""
    ym = date.today().strftime("%Y-%m")
    raw_path = EXTERNAL_DIR / f"bdap_raw_{ym}.csv.gz"

    if raw_path.exists():
        return raw_path

    csv_url = _find_bdap_mop_csv_url()
    if not csv_url:
        log.warning("URL CSV BDAP MOP non trovato via CKAN")
        return None

    log.info("Download BDAP MOP CSV da %s ...", csv_url)
    EXTERNAL_DIR.mkdir(parents=True, exist_ok=True)

    try:
        resp = cffi_requests.get(csv_url, timeout=180, impersonate="chrome131")
        resp.raise_for_status()
        with gzip.open(raw_path, "wb") as f:
            f.write(resp.content)
        log.info("BDAP MOP CSV salvato in %s", raw_path)
    except Exception as e:
        log.warning("Download BDAP fallito: %s", e)
        return None

    return raw_path


def _parse_bdap(raw_path: Path, comuni: dict[str, dict]) -> list[dict]:
    """Filtra il CSV BDAP per la provincia e geocodifica."""
    results: list[dict] = []

    try:
        with gzip.open(raw_path, "rt", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f, delimiter=";")
            for row in reader:
                istat_raw = (
                    row.get("COD_COMUNE") or
                    row.get("CODICE_COMUNE_ISTAT") or
                    row.get("cod_comune") or ""
                )
                istat_code = str(istat_raw).zfill(6) if istat_raw else ""

                if not istat_code.startswith(PROVINCE_ISTAT):
                    continue

                coords = _get_centroid(istat_code, comuni)
                if not coords:
                    continue
                lat, lng = coords

                amount_raw = (
                    row.get("IMPORTO_TOTALE") or
                    row.get("IMPORTO") or "0"
                )
                try:
                    amount = float(str(amount_raw).replace(".", "").replace(",", "."))
                except (ValueError, TypeError):
                    amount = 0.0

                title = (
                    row.get("TITOLO_PROGETTO") or
                    row.get("DESCRIZIONE_PROGETTO") or
                    row.get("TITOLO") or ""
                ).strip()[:200]

                results.append({
                    "source": "BDAP",
                    "title": title,
                    "comune": (row.get("DENOMINAZIONE_COMUNE") or row.get("COMUNE") or "").strip(),
                    "istat_code": istat_code,
                    "amount_eur": amount,
                    "lat": lat,
                    "lng": lng,
                    "settore": (row.get("SETTORE") or row.get("CATEGORIA") or "").strip(),
                    "stato": (row.get("STATO_AVANZAMENTO") or row.get("STATO") or "").strip(),
                })
    except Exception as e:
        log.warning("Errore parsing BDAP: %s", e)

    return results


# ---------------------------------------------------------------------------
# API pubblica
# ---------------------------------------------------------------------------

def fetch_cantieri(
    force: bool = False,
    include_pnrr: bool = True,
    include_bdap: bool = True,
) -> list[dict]:
    """Scarica, geocodifica e cacha i cantieri PNRR+BDAP per la provincia configurata.

    Args:
        force: se True ri-scarica anche se la cache del mese è valida.
        include_pnrr: includi progetti PNRR.
        include_bdap: includi opere pubbliche BDAP MOP.

    Returns:
        Lista di dict con campi: source, title, comune, istat_code,
        amount_eur, lat, lng, settore, stato.
    """
    EXTERNAL_DIR.mkdir(parents=True, exist_ok=True)
    ym = date.today().strftime("%Y-%m")
    cache_path = EXTERNAL_DIR / f"cantieri_{PROVINCE_CODE}_{ym}.parquet"

    if cache_path.exists() and not force:
        import polars as pl
        return pl.read_parquet(cache_path).to_dicts()

    comuni = _ensure_comuni_cache()
    if not comuni:
        log.warning("Centroidi comuni non disponibili — cantieri vuoti")
        return []

    all_cantieri: list[dict] = []

    if include_pnrr:
        try:
            raw = _fetch_pnrr_raw()
            pnrr = _parse_pnrr(raw, comuni)
            log.info("PNRR: %d progetti per provincia %s", len(pnrr), PROVINCE_CODE)
            all_cantieri.extend(pnrr)
        except Exception as e:
            log.warning("PNRR non disponibile: %s", e)

    if include_bdap:
        raw = _fetch_bdap_raw()
        if raw:
            bdap = _parse_bdap(raw, comuni)
            log.info("BDAP: %d opere per provincia %s", len(bdap), PROVINCE_CODE)
            all_cantieri.extend(bdap)
        else:
            log.warning("BDAP MOP non disponibile")

    # Cacha risultati filtrati (molto più piccoli del raw)
    if all_cantieri:
        import polars as pl
        pl.DataFrame(all_cantieri).write_parquet(cache_path, compression="zstd")
        log.info("Cantieri cachati: %s (%d record)", cache_path, len(all_cantieri))

    return all_cantieri


def load_cached_cantieri() -> list[dict]:
    """Carica cantieri dall'ultima cache mensile disponibile (senza download)."""
    import polars as pl
    files = sorted(EXTERNAL_DIR.glob(f"cantieri_{PROVINCE_CODE}_*.parquet"), reverse=True)
    if files:
        return pl.read_parquet(files[0]).to_dicts()
    return []
