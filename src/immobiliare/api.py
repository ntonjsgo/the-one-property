"""FastAPI headless backend — serve JSON al frontend Next.js.

Avvio:
    scrape serve                        # su http://127.0.0.1:8000
    scrape serve --port 8000 --reload   # dev mode con hot-reload

Docs interattiva: http://127.0.0.1:8000/docs (Swagger UI)

Tutti gli endpoint ritornano JSON e supportano CORS (wildcard in dev).
In produzione, restringere allow_origins alle origini Next.js.
"""
from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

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
from .crime_data import load_cached_crime_stats
from .external_data import load_cached_cantieri

app = FastAPI(
    title="Immobiliare Analytics API",
    description=(
        f"Backend headless per analisi mercato immobiliare — {CITY_NAME}. "
        "Dati da snapshot giornalieri immobiliare.it + PNRR/BDAP + ISTAT."
    ),
    version="0.1.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],   # restringere in prod: ["http://localhost:3000"]
    allow_methods=["GET"],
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
    """GeoJSON FeatureCollection con tutti gli annunci (per mappa Mapbox/Leaflet).

    Ogni Feature ha coordinates [lng, lat] e properties con tutti i campi chiave.
    """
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
    """Timeline storica prezzi per un annuncio specifico (multi-snapshot)."""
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
    """Top N annunci per score_total con tutti i dati rilevanti."""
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
    """Scatter plot: €/m² (y) vs superficie (x), colorati per microzona.

    Dati per: `{x: superficie, y: eur_m2, zona, score_total, title}`
    """
    return get_scatter_eur_m2_superficie(snap_date=snap_date)


@app.get("/api/analytics/dom", tags=["analytics"])
def analytics_dom() -> list[dict]:
    """Days-on-market per microzona: mediana, p25, p75, n_annunci.

    Usa tutti gli snapshot disponibili per calcolare quanto tempo
    ogni annuncio rimane sul mercato.
    """
    return get_dom_by_zone()


@app.get("/api/analytics/price-trend", tags=["analytics"])
def analytics_price_trend() -> list[dict]:
    """Prezzo mediano €/m² nel tempo per snapshot_date.

    Dati per: `{data, n_annunci, prezzo_mediano, eur_m2_mediano, score_mediano}`
    """
    return get_median_price_trend()


@app.get("/api/analytics/price-reductions", tags=["analytics"])
def analytics_price_reductions() -> list[dict]:
    """Heatmap riduzioni prezzo per zona×settimana.

    Dati per: `{zona, settimana, n_riduzioni, riduzione_media_pct}`
    """
    return get_price_reduction_heatmap()


@app.get("/api/analytics/energy-class", tags=["analytics"])
def analytics_energy_class(snap_date: str | None = None) -> list[dict]:
    """Distribuzione annunci per classe energetica (A4→G + N.D.).

    Dati per: `{classe, n, eur_m2_medio}`
    """
    return get_energy_class_distribution(snap_date=snap_date)


@app.get("/api/analytics/floor-price", tags=["analytics"])
def analytics_floor_price(snap_date: str | None = None) -> list[dict]:
    """€/m² mediano e distribuzione per piano dell'immobile.

    Dati per: `{piano, n, eur_m2_mediano, eur_m2_p25, eur_m2_p75}`
    """
    return get_floor_vs_eur_m2(snap_date=snap_date)


@app.get("/api/analytics/survival", tags=["analytics"])
def analytics_survival() -> list[dict]:
    """Curva sopravvivenza Kaplan-Meier: % annunci ancora attivi per giorno.

    Dati per: `{giorno, pct_attivi, n_eventi}`
    Usa tutti gli snapshot disponibili.
    """
    return get_survival_curve()


@app.get("/api/analytics/zone-ranking", tags=["analytics"])
def analytics_zone_ranking(snap_date: str | None = None) -> list[dict]:
    """Score mediano e €/m² per microzona, ordinati per score.

    Dati per: `{zona, n_annunci, score_mediano, eur_m2_mediano, prezzo_min, prezzo_max}`
    """
    return get_zone_score_ranking(snap_date=snap_date)


# ---------------------------------------------------------------------------
# External data
# ---------------------------------------------------------------------------

@app.get("/api/cantieri", tags=["external"])
def cantieri() -> list[dict]:
    """Cantieri PNRR + BDAP MOP geocodificati per la provincia.

    Ritorna la cache mensile (aggiornare con `scrape fetch-external`).
    Campi: source, title, comune, amount_eur, lat, lng, settore, stato.
    """
    data = load_cached_cantieri()
    return data


@app.get("/api/crime", tags=["external"])
def crime_stats() -> dict:
    """Statistiche criminalità provinciali (ISTAT, granularità provinciale).

    Ritorna la cache mensile (aggiornare con `scrape fetch-external`).
    Campi: province, city, delitti_per_100k, anno, rank_description, disponibile.
    """
    return load_cached_crime_stats()
