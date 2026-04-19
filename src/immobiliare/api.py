"""FastAPI headless backend — serve JSON al frontend Next.js.

Avvio locale:
    scrape serve                        # http://127.0.0.1:8000
    scrape serve --port 8000 --reload   # dev con hot-reload

Su Render (deploy automatico da git):
    start command: uvicorn immobiliare.api:app --host 0.0.0.0 --port $PORT

Docs interattiva: /docs (Swagger UI)

All'avvio, se R2 è configurato (env R2_*), i parquet vengono sincronizzati
da Cloudflare R2 a /tmp/immobiliare/ prima di servire le prime richieste.
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from . import r2
from .jobs import create_job, get_job, list_jobs, update_job
from .analytics import (
    get_available_snapshots,
    get_available_zones,
    get_dom_by_zone,
    get_energy_class_distribution,
    get_floor_vs_eur_m2,
    get_listing_scores,
    get_listings_geojson,
    get_median_price_trend,
    get_price_history,
    get_price_reduction_heatmap,
    get_scatter_eur_m2_superficie,
    get_survival_curve,
    get_top_listings,
    get_zone_score_ranking,
)
from .config import CITY_NAME, PROVINCE_CODE

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Lifespan: sync R2 → locale all'avvio
# ---------------------------------------------------------------------------

@asynccontextmanager
async def lifespan(app: FastAPI):
    if r2.is_configured():
        log.info("R2 configurato — sync parquet in corso...")
        try:
            counts = r2.sync_from_r2()
            log.info("R2 sync completato: %s", counts)
        except Exception as e:
            log.warning("R2 sync fallito all'avvio (continuo senza): %s", e)
    else:
        log.info("R2 non configurato — uso file locali")
    yield


# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(
    title="Immobiliare Analytics API",
    description=(
        f"Backend headless per analisi mercato immobiliare — {CITY_NAME}. "
        "Dati da snapshot giornalieri immobiliare.it + PNRR/BDAP + ISTAT."
    ),
    version="0.1.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # restringere in prod: ["https://tuo-dominio.com"]
    allow_methods=["GET", "POST"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Health / meta
# ---------------------------------------------------------------------------

@app.get("/api/health", tags=["meta"])
def health() -> dict:
    """Verifica che il server sia up e i dati disponibili."""
    snapshots = get_available_snapshots()
    return {
        "status": "ok",
        "city": CITY_NAME,
        "province": PROVINCE_CODE,
        "r2_enabled": r2.is_configured(),
        "snapshots_available": len(snapshots),
        "latest_snapshot": snapshots[-1] if snapshots else None,
    }


@app.get("/api/meta", tags=["meta"])
def meta() -> dict:
    """Metadata: snapshot disponibili e microzone."""
    snapshots = get_available_snapshots()
    zones = get_available_zones()
    return {
        "city": CITY_NAME,
        "province": PROVINCE_CODE,
        "snapshots": snapshots,
        "zones": zones,
    }


# ---------------------------------------------------------------------------
# Internal: refresh dati da R2 senza riavviare il server
# ---------------------------------------------------------------------------

@app.post("/internal/refresh", tags=["internal"])
def refresh_data(x_api_key: Annotated[str, Header()] = "") -> dict:
    """Ri-sincronizza i parquet da R2 (chiamato da `scrape push --refresh`).

    Richiede header X-Api-Key uguale alla env var IMMOB_API_KEY.
    """
    expected_key = os.getenv("IMMOB_API_KEY", "")
    if not expected_key or x_api_key != expected_key:
        raise HTTPException(status_code=403, detail="Chiave API non valida")

    if not r2.is_configured():
        return {"status": "noop", "reason": "R2 non configurato"}

    try:
        counts = r2.force_sync_from_r2()
        return {"status": "ok", "synced": counts}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------------------------
# Listings
# ---------------------------------------------------------------------------

@app.get("/api/listings", tags=["listings"])
def listings_geojson(
    min_score: Annotated[float, Query(ge=0, le=100)] = 0,
    min_price: Annotated[int, Query(ge=0)] = 0,
    max_price: Annotated[int, Query(ge=0)] = 10_000_000,
    min_surface: Annotated[int, Query(ge=0)] = 0,
    zone: str | None = None,
    snap_date: str | None = None,
) -> dict:
    """GeoJSON FeatureCollection con tutti gli annunci (per mappa Mapbox/Leaflet)."""
    return get_listings_geojson(
        min_score=min_score,
        min_price=min_price,
        max_price=max_price,
        min_surface=min_surface,
        zone=zone,
        snap_date=snap_date,
    )


@app.get("/api/listings/{listing_id}/history", tags=["listings"])
def listing_price_history(listing_id: int) -> list[dict]:
    """Timeline storica prezzi per un annuncio specifico."""
    data = get_price_history(listing_id)
    if not data:
        raise HTTPException(status_code=404, detail="Annuncio non trovato")
    return data


@app.get("/api/listings/{listing_id}/scores", tags=["listings"])
def listing_score_detail(listing_id: int) -> dict:
    """Dettaglio breakdown 40 parametri per un singolo annuncio."""
    data = get_listing_scores(listing_id)
    if not data:
        raise HTTPException(status_code=404, detail="Annuncio non trovato")
    return data


# ---------------------------------------------------------------------------
# Top N
# ---------------------------------------------------------------------------

@app.get("/api/top", tags=["listings"])
def top_listings(
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
    min_score: Annotated[float, Query(ge=0, le=100)] = 0,
    min_price: Annotated[int, Query(ge=0)] = 0,
    max_price: Annotated[int, Query(ge=0)] = 10_000_000,
    zone: str | None = None,
    snap_date: str | None = None,
) -> list[dict]:
    """Top N annunci per score_total."""
    return get_top_listings(
        limit=limit,
        min_score=min_score,
        min_price=min_price,
        max_price=max_price,
        zone=zone,
        snap_date=snap_date,
    )


# ---------------------------------------------------------------------------
# Analytics
# ---------------------------------------------------------------------------

@app.get("/api/analytics/scatter", tags=["analytics"])
def analytics_scatter(snap_date: str | None = None) -> list[dict]:
    """Scatter: €/m² (y) vs superficie (x), colorati per microzona."""
    return get_scatter_eur_m2_superficie(snap_date=snap_date)


@app.get("/api/analytics/dom", tags=["analytics"])
def analytics_dom() -> list[dict]:
    """Days-on-market per microzona: mediana, p25, p75."""
    return get_dom_by_zone()


@app.get("/api/analytics/price-trend", tags=["analytics"])
def analytics_price_trend() -> list[dict]:
    """Prezzo mediano €/m² nel tempo per snapshot_date."""
    return get_median_price_trend()


@app.get("/api/analytics/price-reductions", tags=["analytics"])
def analytics_price_reductions() -> list[dict]:
    """Riduzioni prezzo per zona×settimana."""
    return get_price_reduction_heatmap()


@app.get("/api/analytics/energy-class", tags=["analytics"])
def analytics_energy_class(snap_date: str | None = None) -> list[dict]:
    """Distribuzione classi energetiche A4→G."""
    return get_energy_class_distribution(snap_date=snap_date)


@app.get("/api/analytics/floor-price", tags=["analytics"])
def analytics_floor_price(snap_date: str | None = None) -> list[dict]:
    """€/m² per piano dell'immobile."""
    return get_floor_vs_eur_m2(snap_date=snap_date)


@app.get("/api/analytics/survival", tags=["analytics"])
def analytics_survival() -> list[dict]:
    """Curva sopravvivenza Kaplan-Meier annunci."""
    return get_survival_curve()


@app.get("/api/analytics/zone-ranking", tags=["analytics"])
def analytics_zone_ranking(snap_date: str | None = None) -> list[dict]:
    """Score mediano e €/m² per microzona."""
    return get_zone_score_ranking(snap_date=snap_date)


# ---------------------------------------------------------------------------
# Jobs — scraping a richiesta dal frontend
# ---------------------------------------------------------------------------

class JobCreate(BaseModel):
    search_url: str
    city_name: str = ""
    max_pages: int = 50


class JobStatusUpdate(BaseModel):
    status: str
    started_at: str | None = None
    completed_at: str | None = None
    error: str | None = None
    result: dict | None = None


@app.post("/api/jobs", tags=["jobs"], status_code=201)
def create_scrape_job(body: JobCreate) -> dict:
    """Crea un nuovo job di scraping.

    Il worker locale (`scrape worker`) lo raccoglierà e lo eseguirà.
    Il frontend può usare GET /api/jobs/{id} per monitorare lo stato.

    Body: `{search_url: string, city_name?: string, max_pages?: int}`
    """
    if not body.search_url.startswith("https://www.immobiliare.it/"):
        raise HTTPException(
            status_code=422,
            detail="search_url deve iniziare con https://www.immobiliare.it/"
        )
    job = create_job(
        search_url=body.search_url,
        city_name=body.city_name,
        max_pages=body.max_pages,
    )
    return job


@app.get("/api/jobs", tags=["jobs"])
def list_scrape_jobs(
    status: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> list[dict]:
    """Lista job di scraping (ordinati per data creazione decrescente).

    Query param `status`: pending | running | done | failed
    """
    return list_jobs(status=status, limit=limit)  # type: ignore[arg-type]


@app.get("/api/jobs/{job_id}", tags=["jobs"])
def get_scrape_job(job_id: str) -> dict:
    """Stato e risultati di un singolo job."""
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job non trovato")
    return job


@app.patch("/api/jobs/{job_id}", tags=["jobs"])
def update_scrape_job(
    job_id: str,
    body: JobStatusUpdate,
    x_api_key: Annotated[str, Header()] = "",
) -> dict:
    """Aggiorna stato di un job — chiamato dal worker locale (richiede API key).

    Usato internamente: il frontend non chiama questo endpoint.
    """
    expected_key = os.getenv("IMMOB_API_KEY", "")
    if not expected_key or x_api_key != expected_key:
        raise HTTPException(status_code=403, detail="Chiave API non valida")

    updates = {k: v for k, v in body.model_dump().items() if v is not None}
    job = update_job(job_id, **updates)
    if not job:
        raise HTTPException(status_code=404, detail="Job non trovato")
    return job


# ---------------------------------------------------------------------------
# External data (lazy import — curl_cffi non richiesto sul server)
# ---------------------------------------------------------------------------

@app.get("/api/cantieri", tags=["external"])
def cantieri() -> list[dict]:
    """Cantieri PNRR + BDAP geocodificati per la provincia.

    Dati dalla cache mensile locale (aggiornare con `scrape fetch-external && scrape push`).
    """
    try:
        from .external_data import load_cached_cantieri
        return load_cached_cantieri()
    except Exception:
        return []


@app.get("/api/crime", tags=["external"])
def crime_stats() -> dict:
    """Statistiche criminalità provinciali ISTAT.

    Granularità provinciale — non per quartiere.
    Aggiornare con `scrape fetch-external && scrape push`.
    """
    try:
        from .crime_data import load_cached_crime_stats
        return load_cached_crime_stats()
    except Exception:
        return {"province": PROVINCE_CODE, "city": CITY_NAME, "disponibile": False}
