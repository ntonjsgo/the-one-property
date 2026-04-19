"""Query analitiche su enriched parquet via DuckDB.

Ogni funzione ritorna dati JSON-serializable (list[dict] o dict)
pronti per essere serviti dagli endpoint FastAPI al frontend Next.js.

Sorgente dati:
  - Se R2 configurato (server Render): /tmp/immobiliare/enriched/*.parquet
    (sincronizzati da R2 all'avvio tramite api.py lifespan)
  - Altrimenti (locale): data/enriched/*.parquet
"""
from __future__ import annotations

import math
from pathlib import Path
from typing import Any

import duckdb

from .r2 import LOCAL_CACHE, is_configured as _r2_configured


def _enriched_glob() -> str:
    """Glob dei parquet enriched: /tmp/immobiliare/ se R2, data/ locale altrimenti."""
    if _r2_configured():
        return (LOCAL_CACHE / "enriched").as_posix() + "/*.parquet"
    # DuckDB richiede forward slashes anche su Windows
    return Path("data/enriched").absolute().as_posix() + "/*.parquet"


def _raw_glob() -> str:
    return Path("data/raw").absolute().as_posix() + "/snapshot_date=*/listings.parquet"


def _con() -> duckdb.DuckDBPyConnection:
    """Connessione DuckDB in-process (read-only sui parquet)."""
    return duckdb.connect()


def _enriched_view(con: duckdb.DuckDBPyConnection) -> None:
    """Crea view 'enriched' dal glob. Colonna snapshot_date estratta dal nome file."""
    glob = _enriched_glob()
    con.execute(f"""
        CREATE OR REPLACE VIEW enriched AS
        SELECT *,
               regexp_extract(filename, '(\\d{{4}}-\\d{{2}}-\\d{{2}})', 1) AS snap_date
        FROM read_parquet('{glob}', filename=true)
    """)


def _raw_view(con: duckdb.DuckDBPyConnection) -> None:
    con.execute(f"""
        CREATE OR REPLACE VIEW raw_listings AS
        SELECT *, snapshot_date
        FROM read_parquet('{_raw_glob()}', hive_partitioning=true)
    """)


def _safe_exec(con: duckdb.DuckDBPyConnection, sql: str) -> list[dict]:
    try:
        # Usa polars (già dipendenza del progetto) invece di pandas
        return con.execute(sql).pl().to_dicts()
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Listings GeoJSON (per mappa)
# ---------------------------------------------------------------------------

def get_listings_geojson(
    min_score: float = 0,
    min_price: int = 0,
    max_price: int = 10_000_000,
    min_surface: int = 0,
    zone: str | None = None,
    snap_date: str | None = None,
) -> dict:
    """GeoJSON FeatureCollection con tutti gli annunci dell'ultimo snapshot.

    Args:
        min_score: filtra per score_total >= min_score
        min_price / max_price: range prezzo
        min_surface: superficie minima
        zone: filtra per microzone (exact match)
        snap_date: data snapshot specifica (YYYY-MM-DD); se None = più recente

    Returns:
        GeoJSON FeatureCollection compatibile con Mapbox/Leaflet.
    """
    con = _con()
    _enriched_view(con)

    date_filter = ""
    if snap_date:
        date_filter = f"AND snap_date = '{snap_date}'"
    else:
        date_filter = "AND snap_date = (SELECT MAX(snap_date) FROM enriched)"

    zone_filter = f"AND microzone = '{zone}'" if zone else ""

    rows = _safe_exec(con, f"""
        SELECT id, title, url, price,
               COALESCE(d_surface, surface) AS superficie,
               microzone, lat, lng,
               score_total,
               d_energy_class, d_condition,
               prox_dist_metro,
               ROUND(price / NULLIF(COALESCE(d_surface, surface), 0)) AS eur_m2,
               snap_date
        FROM enriched
        WHERE lat IS NOT NULL AND lng IS NOT NULL
          AND lat != 0 AND lng != 0
          AND score_total >= {min_score}
          AND price BETWEEN {min_price} AND {max_price}
          AND COALESCE(d_surface, surface, 0) >= {min_surface}
          {zone_filter}
          {date_filter}
        ORDER BY score_total DESC
    """)

    features = []
    for r in rows:
        if r.get("lat") is None or r.get("lng") is None:
            continue
        props = {k: v for k, v in r.items() if k not in ("lat", "lng")}
        # Converti None → null-safe
        for k, v in props.items():
            if isinstance(v, float) and math.isnan(v):
                props[k] = None
        features.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [r["lng"], r["lat"]]},
            "properties": props,
        })

    return {"type": "FeatureCollection", "features": features}


# ---------------------------------------------------------------------------
# Top listings
# ---------------------------------------------------------------------------

def get_top_listings(
    limit: int = 10,
    min_score: float = 0,
    min_price: int = 0,
    max_price: int = 10_000_000,
    zone: str | None = None,
    snap_date: str | None = None,
) -> list[dict]:
    """Top N annunci per score_total con tutti i campi rilevanti."""
    con = _con()
    _enriched_view(con)

    date_filter = (
        f"AND snap_date = '{snap_date}'"
        if snap_date
        else "AND snap_date = (SELECT MAX(snap_date) FROM enriched)"
    )
    zone_filter = f"AND microzone = '{zone}'" if zone else ""

    return _safe_exec(con, f"""
        SELECT id, title, url, price,
               COALESCE(d_surface, surface) AS superficie,
               microzone, lat, lng,
               score_total,
               d_energy_class, d_condition, d_heating_type,
               d_condominium_expenses, d_availability,
               d_has_terrazzo, d_has_balcone, d_has_box, d_has_cantina,
               prox_dist_metro, prox_dist_tram, prox_dist_super,
               ROUND(price / NULLIF(COALESCE(d_surface, surface), 0)) AS eur_m2,
               advertiser_type, price_drop_pct, snap_date
        FROM enriched
        WHERE score_total >= {min_score}
          AND price BETWEEN {min_price} AND {max_price}
          {zone_filter}
          {date_filter}
        ORDER BY score_total DESC
        LIMIT {limit}
    """)


def get_listing_scores(listing_id: int) -> dict[str, Any]:
    """Dettaglio breakdown 40 parametri per un singolo annuncio."""
    con = _con()
    _enriched_view(con)

    rows = _safe_exec(con, f"""
        SELECT * FROM enriched
        WHERE id = {listing_id}
        ORDER BY snap_date DESC
        LIMIT 1
    """)
    if not rows:
        return {}

    row = rows[0]
    # Estrai tutti i campi p01_...p40_ + score_total
    score_fields = {k: v for k, v in row.items() if k.startswith("p") and "_" in k}
    score_fields["score_total"] = row.get("score_total")
    return {
        "id": listing_id,
        "title": row.get("title"),
        "scores": score_fields,
    }


# ---------------------------------------------------------------------------
# Analytics: scatter €/m² vs superficie
# ---------------------------------------------------------------------------

def get_scatter_eur_m2_superficie(snap_date: str | None = None) -> list[dict]:
    """Dati per scatter plot €/m² (y) vs superficie (x), colorati per zona."""
    con = _con()
    _enriched_view(con)

    date_filter = (
        f"AND snap_date = '{snap_date}'"
        if snap_date
        else "AND snap_date = (SELECT MAX(snap_date) FROM enriched)"
    )

    return _safe_exec(con, f"""
        SELECT id,
               COALESCE(d_surface, surface) AS superficie,
               ROUND(price / NULLIF(COALESCE(d_surface, surface), 0)) AS eur_m2,
               microzone AS zona,
               score_total,
               price,
               title
        FROM enriched
        WHERE price > 0
          AND COALESCE(d_surface, surface, 0) > 0
          {date_filter}
        ORDER BY eur_m2
    """)


# ---------------------------------------------------------------------------
# Analytics: price history per listing
# ---------------------------------------------------------------------------

def get_price_history(listing_id: int) -> list[dict]:
    """Timeline storica dei prezzi per un singolo annuncio."""
    con = _con()
    _enriched_view(con)

    return _safe_exec(con, f"""
        SELECT snap_date AS data,
               price AS prezzo,
               ROUND(price / NULLIF(COALESCE(d_surface, surface), 0)) AS eur_m2
        FROM enriched
        WHERE id = {listing_id} AND price > 0
        ORDER BY snap_date
    """)


# ---------------------------------------------------------------------------
# Analytics: days-on-market per zona
# ---------------------------------------------------------------------------

def get_dom_by_zone() -> list[dict]:
    """Distribuzione days-on-market (giorni dal primo snapshot) per microzona.

    Ritorna record con: zona, dom_mediana, dom_p25, dom_p75, n_annunci.
    """
    con = _con()
    _enriched_view(con)

    # Calcola first/last seen per ogni annuncio
    con.execute("""
        CREATE OR REPLACE TEMP VIEW listing_dates AS
        SELECT id, microzone,
               MIN(snap_date) AS first_seen,
               MAX(snap_date) AS last_seen,
               COUNT(DISTINCT snap_date) AS n_snapshots
        FROM enriched
        WHERE microzone IS NOT NULL
        GROUP BY id, microzone
    """)

    return _safe_exec(con, """
        SELECT microzone AS zona,
               COUNT(*) AS n_annunci,
               ROUND(MEDIAN(
                   datediff('day',
                       strptime(first_seen, '%Y-%m-%d'),
                       strptime(last_seen, '%Y-%m-%d'))
               )) AS dom_mediana,
               ROUND(QUANTILE_CONT(
                   datediff('day',
                       strptime(first_seen, '%Y-%m-%d'),
                       strptime(last_seen, '%Y-%m-%d')),
                   0.25
               )) AS dom_p25,
               ROUND(QUANTILE_CONT(
                   datediff('day',
                       strptime(first_seen, '%Y-%m-%d'),
                       strptime(last_seen, '%Y-%m-%d')),
                   0.75
               )) AS dom_p75
        FROM listing_dates
        GROUP BY microzone
        HAVING n_annunci >= 2
        ORDER BY dom_mediana DESC
    """)


# ---------------------------------------------------------------------------
# Analytics: trend prezzo mediano nel tempo
# ---------------------------------------------------------------------------

def get_median_price_trend() -> list[dict]:
    """Prezzo mediano €/m² per snapshot_date (linea nel tempo)."""
    con = _con()
    _enriched_view(con)

    return _safe_exec(con, """
        SELECT snap_date AS data,
               COUNT(*) AS n_annunci,
               ROUND(MEDIAN(price)) AS prezzo_mediano,
               ROUND(MEDIAN(price / NULLIF(COALESCE(d_surface, surface), 0))) AS eur_m2_mediano,
               ROUND(MEDIAN(score_total), 1) AS score_mediano
        FROM enriched
        WHERE price > 0 AND COALESCE(d_surface, surface, 0) > 0
        GROUP BY snap_date
        ORDER BY snap_date
    """)


# ---------------------------------------------------------------------------
# Analytics: heatmap riduzioni prezzo zona × settimana
# ---------------------------------------------------------------------------

def get_price_reduction_heatmap() -> list[dict]:
    """Numero riduzioni prezzo per zona e settimana (matrice zona×settimana).

    Ritorna: [{zona, settimana, n_riduzioni, riduzione_media_pct}]
    """
    con = _con()
    _enriched_view(con)

    # Confronta price tra snapshot consecutivi per ogni annuncio
    con.execute("""
        CREATE OR REPLACE TEMP VIEW price_changes AS
        SELECT a.id, a.microzone AS zona,
               a.snap_date AS data,
               a.price AS prezzo_nuovo,
               b.price AS prezzo_vecchio,
               ROUND(100.0 * (b.price - a.price) / NULLIF(b.price, 0), 1) AS riduzione_pct,
               strftime(strptime(a.snap_date, '%Y-%m-%d'), '%Y-W%W') AS settimana
        FROM enriched a
        JOIN enriched b ON a.id = b.id
        WHERE a.snap_date > b.snap_date
          AND a.price > 0 AND b.price > 0
          AND a.price < b.price  -- solo riduzioni
          AND a.microzone IS NOT NULL
    """)

    return _safe_exec(con, """
        SELECT zona, settimana,
               COUNT(*) AS n_riduzioni,
               ROUND(AVG(riduzione_pct), 1) AS riduzione_media_pct
        FROM price_changes
        GROUP BY zona, settimana
        ORDER BY settimana, zona
    """)


# ---------------------------------------------------------------------------
# Analytics: distribuzione classi energetiche
# ---------------------------------------------------------------------------

def get_energy_class_distribution(snap_date: str | None = None) -> list[dict]:
    """Distribuzione annunci per classe energetica (A4→G + N.D.)."""
    con = _con()
    _enriched_view(con)

    date_filter = (
        f"AND snap_date = '{snap_date}'"
        if snap_date
        else "AND snap_date = (SELECT MAX(snap_date) FROM enriched)"
    )

    rows = _safe_exec(con, f"""
        SELECT
            COALESCE(NULLIF(TRIM(d_energy_class), ''), 'N.D.') AS classe,
            COUNT(*) AS n,
            ROUND(AVG(price / NULLIF(COALESCE(d_surface, surface), 0))) AS eur_m2_medio
        FROM enriched
        WHERE price > 0
          {date_filter}
        GROUP BY classe
        ORDER BY n DESC
    """)

    # Ordine canonico classi energetiche
    order = ["A4", "A3", "A2", "A1", "B", "C", "D", "E", "F", "G", "N.D."]
    order_map = {c: i for i, c in enumerate(order)}
    return sorted(rows, key=lambda r: order_map.get(r["classe"], 99))


# ---------------------------------------------------------------------------
# Analytics: piano vs €/m²
# ---------------------------------------------------------------------------

def get_floor_vs_eur_m2(snap_date: str | None = None) -> list[dict]:
    """€/m² mediano e distribuzione per piano dell'immobile."""
    con = _con()
    _enriched_view(con)

    date_filter = (
        f"AND snap_date = '{snap_date}'"
        if snap_date
        else "AND snap_date = (SELECT MAX(snap_date) FROM enriched)"
    )

    return _safe_exec(con, f"""
        SELECT
            COALESCE(NULLIF(TRIM(d_floor_value), ''), '?') AS piano,
            COUNT(*) AS n,
            ROUND(MEDIAN(price / NULLIF(COALESCE(d_surface, surface), 0))) AS eur_m2_mediano,
            ROUND(AVG(price / NULLIF(COALESCE(d_surface, surface), 0))) AS eur_m2_medio,
            ROUND(QUANTILE_CONT(price / NULLIF(COALESCE(d_surface, surface), 0), 0.25)) AS eur_m2_p25,
            ROUND(QUANTILE_CONT(price / NULLIF(COALESCE(d_surface, surface), 0), 0.75)) AS eur_m2_p75
        FROM enriched
        WHERE price > 0 AND COALESCE(d_surface, surface, 0) > 0
          AND d_floor_value IS NOT NULL
          {date_filter}
        GROUP BY piano
        HAVING n >= 3
        ORDER BY n DESC
    """)


# ---------------------------------------------------------------------------
# Analytics: curva sopravvivenza annunci (Kaplan-Meier manuale)
# ---------------------------------------------------------------------------

def get_survival_curve() -> list[dict]:
    """Curva sopravvivenza Kaplan-Meier: % annunci ancora attivi per giorno.

    Metodologia:
    - T0 = first_seen di ogni annuncio
    - Evento = annuncio scompare dal feed (venduto/ritirato)
    - Censored = ancora presente nell'ultimo snapshot
    - Ritorna [{giorno: N, pct_attivi: X.X}] da giorno 0 a max_dom

    Returns:
        Lista ordinata per giorno con pct_attivi (0-100).
    """
    con = _con()
    _enriched_view(con)

    # Calcola durata vita di ogni annuncio
    con.execute("""
        CREATE OR REPLACE TEMP VIEW lifetimes AS
        SELECT id,
               MIN(snap_date) AS first_seen,
               MAX(snap_date) AS last_seen,
               (MAX(snap_date) = (SELECT MAX(snap_date) FROM enriched)) AS censored,
               datediff('day',
                   strptime(MIN(snap_date), '%Y-%m-%d'),
                   strptime(MAX(snap_date), '%Y-%m-%d')
               ) AS days_survived
        FROM enriched
        GROUP BY id
    """)

    life_rows = _safe_exec(con, """
        SELECT days_survived, censored FROM lifetimes
        ORDER BY days_survived
    """)

    if not life_rows:
        return []

    # Kaplan-Meier step function
    n_total = len(life_rows)
    max_day = max(r["days_survived"] or 0 for r in life_rows)

    # Conta eventi (non censored) per giorno
    events_by_day: dict[int, int] = {}
    for r in life_rows:
        day = r["days_survived"] or 0
        if not r["censored"]:
            events_by_day[day] = events_by_day.get(day, 0) + 1

    # Calcola KM
    result = []
    survivors = n_total
    km_survival = 1.0

    for day in range(0, max_day + 1):
        if day in events_by_day:
            # Quanti erano a rischio prima di questo giorno
            at_risk = sum(1 for r in life_rows if (r["days_survived"] or 0) >= day)
            if at_risk > 0:
                km_survival *= (1 - events_by_day[day] / at_risk)

        result.append({
            "giorno": day,
            "pct_attivi": round(km_survival * 100, 1),
            "n_eventi": events_by_day.get(day, 0),
        })

    return result


# ---------------------------------------------------------------------------
# Analytics: rank zone per score
# ---------------------------------------------------------------------------

def get_zone_score_ranking(snap_date: str | None = None) -> list[dict]:
    """Score mediano e €/m² mediano per microzona."""
    con = _con()
    _enriched_view(con)

    date_filter = (
        f"AND snap_date = '{snap_date}'"
        if snap_date
        else "AND snap_date = (SELECT MAX(snap_date) FROM enriched)"
    )

    return _safe_exec(con, f"""
        SELECT microzone AS zona,
               COUNT(*) AS n_annunci,
               ROUND(MEDIAN(score_total), 1) AS score_mediano,
               ROUND(MEDIAN(price / NULLIF(COALESCE(d_surface, surface), 0))) AS eur_m2_mediano,
               ROUND(MIN(price)) AS prezzo_min,
               ROUND(MAX(price)) AS prezzo_max
        FROM enriched
        WHERE microzone IS NOT NULL AND score_total > 0
          {date_filter}
        GROUP BY microzone
        HAVING n_annunci >= 2
        ORDER BY score_mediano DESC
    """)


# ---------------------------------------------------------------------------
# Meta: lista snapshot disponibili + zone
# ---------------------------------------------------------------------------

def get_available_snapshots() -> list[str]:
    """Lista date snapshot disponibili nei dati enriched (ordinate)."""
    con = _con()
    _enriched_view(con)
    rows = _safe_exec(con, "SELECT DISTINCT snap_date FROM enriched ORDER BY snap_date")
    return [r["snap_date"] for r in rows if r.get("snap_date")]


def get_available_zones(snap_date: str | None = None) -> list[str]:
    """Lista microzone presenti nell'ultimo (o specificato) snapshot."""
    con = _con()
    _enriched_view(con)

    date_filter = (
        f"WHERE snap_date = '{snap_date}'"
        if snap_date
        else "WHERE snap_date = (SELECT MAX(snap_date) FROM enriched)"
    )

    rows = _safe_exec(con, f"""
        SELECT DISTINCT microzone FROM enriched
        {date_filter}
        AND microzone IS NOT NULL
        ORDER BY microzone
    """)
    return [r["microzone"] for r in rows if r.get("microzone")]
