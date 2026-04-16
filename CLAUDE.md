# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Setup
python -m venv .venv && .venv/Scripts/activate
pip install -e .
patchright install chromium   # scarica Chromium patchato (~110MB, solo prima volta)

# Scraping giornaliero (tutti gli annunci, ~15-20 min)
scrape run --max-pages 9

# Arricchimento con dettagli + proximity OSM (resume automatico)
scrape enrich --top 10

# Top 10 dall'ultimo enriched senza rifare fetch
scrape top10

# Query analitiche
scrape analyze --query overview       # statistiche per snapshot
scrape analyze --query zones          # €/m² per microzona
scrape analyze --query deals          # annunci sotto mediana zona
scrape analyze --query price_changes  # variazioni prezzo nel tempo
scrape analyze --query "SELECT ..."   # SQL libero su DuckDB

# Elenco snapshot salvati
scrape snapshots
```

## Architettura

Il flusso dati è in tre fasi sequenziali:

```
scrape run → data/raw/snapshot_date=YYYY-MM-DD/listings.parquet
scrape enrich → data/enriched/YYYY-MM-DD.parquet
scrape top10 / analyze → output terminale
```

**`fetch.py`** — Client HTTP curl_cffi con TLS impersonation Chrome131. Usato solo se DataDome non blocca (raramente). Ha `inject_cookies()` per ricevere cookie dal browser.

**`browser_fetch.py`** — Patchright (playwright fork anti-detection) con Chrome di sistema (`channel="chrome"`). Contiene il solver automatico per slider challenge DataDome (`solve_datadome_slider` → `_human_drag` con curva ease-in-out + jitter). Funzione chiave: `open_persistent_context()` ritorna `(playwright, context)` per riuso della sessione tra pagine.

**`parse.py`** — Estrae `__NEXT_DATA__` (payload SSR Next.js) dall'HTML listing. `flatten_listing()` mappa i path verificati su immobiliare.it (aprile 2026) in un dict flat Parquet-ready.

**`detail_parse.py`** — Stesso approccio di `parse.py` ma per `props.pageProps.detailData.realEstate`. Aggiunge campi disponibili solo sul dettaglio: `d_energy_class`, `d_condominium_expenses` (parsato da "€ 50/mese"), `d_heating_type`, `d_building_year`, `d_floors_building`, `d_has_balcone/terrazzo/box/cantina`, `d_description`, `d_photo_count`, `d_availability`.

**`proximity.py`** — Query OpenStreetMap Overpass API (no API key). Cache `lru_cache` per griglia ~500m (`_grid_key`). Una query per cella restituisce metro/tram/supermercati/parchi/farmacie/scuole entro raggi definiti. `haversine()` calcola distanze reali post-query.

**`score.py`** — 40 parametri pesati (somma pesi = 100). Ogni parametro → score 0-10, totale = media pesata × 10. `WEIGHTS` dict è la fonte di verità. `compute_zone_medians()` calcola il €/m² mediano per microzona usato da `p01_delta_eur_m2_zona`. Parametri chiave per peso: `p01` (9), `p05_stato_immobile` (7), `p06_classe_energetica` (5), `p08_dist_metro` (5), `p26_spese_condominiali` (5).

**`storage.py`** — Parquet partizionato Hive (`snapshot_date=YYYY-MM-DD/listings.parquet`), letto da DuckDB con `hive_partitioning=true`.

**`cli.py`** — `enrich` è il comando più complesso: carica enriched esistente, identifica gap (dettaglio = `d_description` assente, proximity = `prox_dist_metro` assente), fa solo il necessario (resume). Apre browser con `open_persistent_context`, naviga dettagli con `_wait_for_page` che integra il solver slider, poi chiude browser e fa proximity via HTTP.

## Dettagli tecnici critici

**DataDome**: usa `channel="chrome"` (Chrome di sistema in `C:/Program Files/Google/Chrome/`) — più stealth del Chromium scaricato. Il `--mode browser` è l'unico che funziona per lo scraping listing. `headless=False` di default.

**Schema `__NEXT_DATA__`**: la struttura può cambiare con deploy di immobiliare.it. Se parsing fallisce, ispezionare `raw_json` nel parquet (sempre salvato) senza rifare scrape.

**Indicatore "dettaglio fetchato"**: usare `d_description` (sempre presente se il fetch è riuscito). NON usare `d_energy_class` — campo facoltativo, il 28% dei venditori non lo compila.

**Proximity sleep**: `0.05s` tra query (veloce perché lru_cache evita HTTP duplicate per zone vicine). Il vero collo di bottiglia è Overpass API (~1-3s per cella unica).

**URL ricerca attuale**: `DEFAULT_SEARCH_URL` in `fetch.py` — trilocali Torino 120-200k, zone specifiche (idMZona/idQuartiere), no aste. Paginazione: `&pag=N` (non `?pag=N` perché l'URL ha già query params).
