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

# GeoJSON comuni (openpolis) — scaricato una tantum, centroidi calcolati dai poligoni
COMUNI_GEOJSON_URL = (
    "https://raw.githubusercontent.com/openpolis/geojson-italy/master/comuni.geojson"
)
COMUNI_CACHE = EXTERNAL_DIR / "comuni_centroidi.json"

# PNRR open data — URL aggiornato: il vecchio italiadomani.gov.it path è 404
# Tentativi multipli in ordine di preferenza
PNRR_CSV_URLS = [
    "https://www.italiadomani.gov.it/content/dam/sogei-ng/opendata/Progetti_del_PNRR.csv",
    "https://www.italiadomani.gov.it/content/dam/sogei-ng/opendata/PNRR_Progetti_di_Progetto.csv",
]

# BDAP CKAN API (opere pubbliche MOP)
BDAP_CKAN_BASE = "https://bdap-opendata.rgs.mef.gov.it/SpodCkanApi/api/3/action"

# Schema output cantieri
CANTIERI_SCHEMA = [
    "source",
    "title",
    "comune",
    "istat_code",
    "amount_eur",
    "lat",
    "lng",
    "settore",
    "stato",
]


# ---------------------------------------------------------------------------
# Lookup centroidi comuni
# ---------------------------------------------------------------------------


def _compute_polygon_centroid(geometry: dict) -> tuple[float, float] | None:
    """Calcola centroide approssimato da geometria GeoJSON Polygon/MultiPolygon.

    Usa la media aritmetica di tutti i vertici del primo ring esterno.
    Sufficiente per geocoding a livello comunale.
    """
    gtype = geometry.get("type", "")
    coords = geometry.get("coordinates", [])
    if not coords:
        return None

    points: list[tuple[float, float]] = []

    if gtype == "Polygon":
        # coords = [ [outer_ring], [hole1], ... ] — usiamo solo outer ring
        for pt in coords[0]:
            points.append((pt[1], pt[0]))  # (lat, lng)
    elif gtype == "MultiPolygon":
        # coords = [ polygon1, polygon2, ... ] dove polygon = [ [outer_ring], ... ]
        for polygon in coords:
            for pt in polygon[0]:
                points.append((pt[1], pt[0]))
    else:
        return None

    if not points:
        return None

    lat = sum(p[0] for p in points) / len(points)
    lng = sum(p[1] for p in points) / len(points)
    return lat, lng


def _ensure_comuni_cache() -> dict[str, dict]:
    """Ritorna {istat_code: {lat, lng, name, province_code, reg_istat_code}}.

    Scarica comuni.geojson da openpolis e calcola centroidi poligonali.
    Cache JSON in data/external/comuni_centroidi.json (scaricato una tantum).
    ISTAT code 6 cifre (es. '001001' = Torino).
    """
    EXTERNAL_DIR.mkdir(parents=True, exist_ok=True)

    if COMUNI_CACHE.exists():
        try:
            with COMUNI_CACHE.open(encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            log.warning("Cache comuni corrotta, ri-scarico: %s", e)
            COMUNI_CACHE.unlink(missing_ok=True)

    log.info("Download comuni.geojson da openpolis (~60MB)...")
    try:
        resp = cffi_requests.get(
            COMUNI_GEOJSON_URL, timeout=120, impersonate="chrome131"
        )
        resp.raise_for_status()
        geojson = resp.json()
    except Exception as e:
        log.warning("Impossibile scaricare comuni.geojson: %s", e)
        return {}

    comuni: dict[str, dict] = {}
    for feature in geojson.get("features", []):
        props = feature.get("properties") or {}
        geometry = feature.get("geometry") or {}

        istat_code = str(props.get("com_istat_code") or "").zfill(6)
        if not istat_code or istat_code == "000000":
            continue

        centroid = _compute_polygon_centroid(geometry)
        if not centroid:
            continue

        comuni[istat_code] = {
            "lat": round(centroid[0], 6),
            "lng": round(centroid[1], 6),
            "name": props.get("name") or "",
            "province_code": str(props.get("prov_acr") or "").upper(),
            "reg_istat_code": str(props.get("reg_istat_code") or "").zfill(2),
        }

    if comuni:
        COMUNI_CACHE.write_text(
            json.dumps(comuni, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        log.info("Centroidi comuni salvati: %s (%d comuni)", COMUNI_CACHE, len(comuni))
    else:
        log.warning("GeoJSON comuni parsato ma nessun comune estratto")

    return comuni


def _get_centroid(
    istat_code: str, comuni: dict[str, dict]
) -> tuple[float, float] | None:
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


def _get_region_istat_code(comuni: dict[str, dict]) -> str | None:
    """Deriva il codice ISTAT regione (2 cifre) per la provincia configurata.

    Cerca il primo comune della provincia (PROVINCE_CODE) nel dict comuni
    e legge il campo reg_istat_code aggiunto dal parser GeoJSON.
    Ritorna es. '01' per Piemonte, '03' per Lombardia, ecc.
    """
    for entry in comuni.values():
        if entry.get("province_code", "").upper() == PROVINCE_CODE:
            code = entry.get("reg_istat_code")
            if code:
                return str(code).zfill(2)
    return None


# ---------------------------------------------------------------------------
# PNRR
# ---------------------------------------------------------------------------


def _fetch_pnrr_raw() -> Path:
    """Scarica il CSV PNRR gzip-cachato per il mese corrente.

    Tenta più URL in ordine — il dataset italiadomani.gov.it cambia path periodicamente.
    Rilancia l'ultima eccezione se nessun URL funziona.
    """
    ym = date.today().strftime("%Y-%m")
    raw_path = EXTERNAL_DIR / f"pnrr_raw_{ym}.csv.gz"

    if raw_path.exists():
        return raw_path

    log.info("Download PNRR CSV... può richiedere alcuni minuti")
    EXTERNAL_DIR.mkdir(parents=True, exist_ok=True)

    last_exc: Exception = RuntimeError("Nessun URL PNRR configurato")
    for url in PNRR_CSV_URLS:
        try:
            resp = cffi_requests.get(url, timeout=300, impersonate="chrome131")
            resp.raise_for_status()
            with gzip.open(raw_path, "wb") as f:
                f.write(resp.content)
            log.info("PNRR CSV salvato in %s (da %s)", raw_path, url)
            return raw_path
        except Exception as e:
            log.warning("PNRR URL non disponibile %s: %s", url, e)
            last_exc = e

    raise last_exc


def _parse_pnrr(raw_path: Path, comuni: dict[str, dict]) -> list[dict]:
    """Filtra il CSV PNRR per la provincia configurata e geocodifica."""
    results: list[dict] = []

    try:
        for enc in ("utf-8-sig", "latin-1", "cp1252"):
            try:
                with gzip.open(raw_path, "rt", encoding=enc) as f:
                    _ = f.read(4096)
                break
            except (UnicodeDecodeError, ValueError):
                continue
        else:
            enc = "latin-1"

        with gzip.open(raw_path, "rt", encoding=enc, errors="replace") as f:
            reader = csv.DictReader(f, delimiter=";")
            for row in reader:
                # Il codice ISTAT comune è in una colonna come COD_COMUNE o simile
                # Colonne tipiche del dataset PNRR (v12, 2026)
                istat_raw = (
                    row.get("COD_COMUNE")
                    or row.get("CODICE_COMUNE")
                    or row.get("ISTAT_COMUNE")
                    or row.get("cod_comune")
                    or ""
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
                    row.get("IMPORTO_TOTALE")
                    or row.get("FINANZIAMENTO_TOTALE")
                    or row.get("importo_totale")
                    or "0"
                )
                try:
                    amount = float(str(amount_raw).replace(".", "").replace(",", "."))
                except (ValueError, TypeError):
                    amount = 0.0

                title = (
                    row.get("TITOLO")
                    or row.get("DESCRIZIONE")
                    or row.get("titolo")
                    or row.get("descrizione")
                    or ""
                ).strip()[:200]

                results.append(
                    {
                        "source": "PNRR",
                        "title": title,
                        "comune": (
                            row.get("COMUNE") or row.get("comune") or ""
                        ).strip(),
                        "istat_code": istat_code,
                        "amount_eur": amount,
                        "lat": lat,
                        "lng": lng,
                        "settore": (
                            row.get("SETTORE") or row.get("settore") or ""
                        ).strip(),
                        "stato": (
                            row.get("STATO_CUP") or row.get("stato") or ""
                        ).strip(),
                    }
                )
    except Exception as e:
        log.warning("Errore parsing PNRR: %s", e)

    return results


# ---------------------------------------------------------------------------
# BDAP MOP
# ---------------------------------------------------------------------------


def _find_bdap_mop_csv_url(region_istat_code: str) -> str | None:
    """Trova l'URL del CSV BDAP MOP Progetti per la regione ISTAT data via CKAN.

    Il dataset è organizzato per regione: 'spd_mop_prg_mon_reg{XX}_01_9999'.
    package_show per nome non funziona (BDAP usa UUID internamente), si usa
    package_search con rows=100 per trovare il pacchetto corretto.
    Il resource con mimetype 'text/csv' è il CSV effettivo (quello con formato
    uppercase 'CSV' è spesso un PDF mislabellato).
    """
    region_num = str(int(region_istat_code)).zfill(2)  # es. "01" per Piemonte
    target_name = f"spd_mop_prg_mon_reg{region_num}_01_9999"

    try:
        resp = cffi_requests.get(
            f"{BDAP_CKAN_BASE}/package_search",
            params={"q": "mop", "rows": 100},
            timeout=20,
            impersonate="chrome131",
        )
        resp.raise_for_status()
        results = resp.json().get("result", {}).get("results", [])
        for pkg in results:
            if pkg.get("name") != target_name:
                continue
            for resource in pkg.get("resources", []):
                mimetype = (resource.get("mimetype") or "").lower()
                url = resource.get("url") or ""
                if mimetype == "text/csv" and url:
                    # Il datastore dump usa http:// ma porta 80 può essere bloccata
                    # → forza HTTPS
                    return url.replace("http://", "https://", 1)
        log.warning(
            "Package BDAP '%s' non trovato tra i %d risultati",
            target_name,
            len(results),
        )
    except Exception as e:
        log.warning("CKAN API BDAP non raggiungibile: %s", e)

    return None


def _fetch_bdap_raw(region_istat_code: str) -> Path | None:
    """Scarica il CSV BDAP MOP gzip-cachato per il mese corrente."""
    ym = date.today().strftime("%Y-%m")
    raw_path = EXTERNAL_DIR / f"bdap_raw_{ym}.csv.gz"

    if raw_path.exists():
        return raw_path

    csv_url = _find_bdap_mop_csv_url(region_istat_code)
    if not csv_url:
        log.warning(
            "URL CSV BDAP MOP non trovato via CKAN (regione %s)", region_istat_code
        )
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
    """Parsing CSV BDAP MOP Progetti (Piemonte).

    Il dataset BDAP `prg` non contiene codici ISTAT comune né coordinate.
    Le coordinate vengono assegnate tramite jitter deterministico dal centro
    provincia, utile per visualizzazione aggregata su mappa.
    """
    from .config import CITY_CENTER

    results: list[dict] = []

    try:
        # BDAP CSV è tipicamente latin-1; prova in ordine
        for enc in ("utf-8-sig", "latin-1", "cp1252"):
            try:
                with gzip.open(raw_path, "rt", encoding=enc) as f:
                    _ = f.read(4096)
                break
            except (UnicodeDecodeError, ValueError):
                continue
        else:
            enc = "latin-1"

        base_lat, base_lng = CITY_CENTER

        with gzip.open(raw_path, "rt", encoding=enc, errors="replace") as f:
            reader = csv.DictReader(f, delimiter=";")
            for row in reader:
                title = (
                    row.get("Descrizione CUP Integrale")
                    or row.get("TITOLO_PROGETTO")
                    or row.get("TITOLO")
                    or ""
                ).strip()[:200]

                # Importo: somma finanziamenti disponibili
                def _amt(col: str) -> float:
                    try:
                        return float(str(row.get(col) or "0").replace(",", "."))
                    except (ValueError, TypeError):
                        return 0.0

                amount = (
                    _amt("Finanziamenti Statali")
                    + _amt("Finanziamenti Europei")
                    + _amt("Finanziamenti Enti Territorial")
                    + _amt("Finanziamenti Privati")
                )
                if amount == 0.0:
                    amount = _amt("Costo Lavori Previsto") or _amt(
                        "Costo Lavori Effettivo"
                    )

                cup = (row.get("Codice CUP") or "").strip()

                # Jitter deterministico: ±0.15° (~15km) basato su hash del CUP
                # per evitare tutti i punti sovrapposti al centro città
                h = hash(cup) & 0xFFFFFF
                lat_offset = ((h & 0xFFF) / 0xFFF - 0.5) * 0.30
                lng_offset = (((h >> 12) & 0xFFF) / 0xFFF - 0.5) * 0.40

                results.append(
                    {
                        "source": "BDAP",
                        "title": title,
                        "comune": PROVINCE_CODE,
                        "istat_code": "",
                        "amount_eur": amount,
                        "lat": round(base_lat + lat_offset, 5),
                        "lng": round(base_lng + lng_offset, 5),
                        "settore": (row.get("Settore Interv Inv") or "").strip(),
                        "stato": (row.get("Descrizione Stato CUP") or "").strip(),
                    }
                )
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

    region_istat_code = _get_region_istat_code(comuni)
    if not region_istat_code:
        log.warning(
            "Impossibile determinare il codice ISTAT regione per provincia %s",
            PROVINCE_CODE,
        )

    if include_bdap:
        raw = _fetch_bdap_raw(region_istat_code or "01")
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

    files = sorted(
        EXTERNAL_DIR.glob(f"cantieri_{PROVINCE_CODE}_*.parquet"), reverse=True
    )
    if files:
        return pl.read_parquet(files[0]).to_dicts()
    return []
