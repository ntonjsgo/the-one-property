"""CLI: `scrape run` | `scrape enrich` | `scrape top10` | `scrape analyze`"""
from __future__ import annotations

import random
import time
from datetime import date
from pathlib import Path

import duckdb
import polars as pl
import typer
from rich.console import Console
from rich.progress import BarColumn, MofNCompleteColumn, Progress, SpinnerColumn, TextColumn
from rich.table import Table

from .browser_fetch import _wait_for_page, fetch_pages_with_browser, open_persistent_context, unlock_cookies
from .config import SEARCH_URL as DEFAULT_SEARCH_URL
from .detail_parse import extract_detail_data, flatten_detail
from .fetch import BlockedError, FetchConfig, ImmobiliareClient
from .parse import extract_listings, extract_next_data, extract_total_pages, flatten_listing
from .proximity import get_proximity
from .score import WEIGHTS, compute_zone_medians, score_listing
from .storage import list_snapshots, write_snapshot

app = typer.Typer(no_args_is_help=True, add_completion=False)
console = Console()


# ---------------------------------------------------------------------------
# scrape run
# ---------------------------------------------------------------------------

@app.command()
def run(
    max_pages: int = typer.Option(50, help="Numero massimo di pagine"),
    min_sleep: float = typer.Option(3.0, help="Sleep minimo tra richieste (sec)"),
    max_sleep: float = typer.Option(5.0, help="Sleep massimo tra richieste (sec)"),
    mode: str = typer.Option("browser", help="browser | hybrid | http"),
    headless: bool = typer.Option(False, help="Browser headless"),
    search_url: str = typer.Option(
        None,
        "--search-url", "-u",
        envvar="IMMOB_SEARCH_URL",
        help=(
            "URL di ricerca immobiliare.it. "
            "Se omesso usa IMMOB_SEARCH_URL dal .env o il default Torino trilocali. "
            "Esempio: https://www.immobiliare.it/vendita-bilocali/milano/?prezzoMinimo=100000"
        ),
    ),
) -> None:
    """Scarica snapshot giornaliero dalla ricerca configurata."""
    url = search_url or DEFAULT_SEARCH_URL
    console.print(f"[dim]Search URL: {url[:80]}{'...' if len(url) > 80 else ''}[/dim]")
    all_rows: list[dict] = []
    total_pages: int | None = None

    def process_html(html: str, page_num: int) -> bool:
        nonlocal total_pages
        if not html:
            return False
        try:
            data = extract_next_data(html)
        except ValueError as e:
            console.print(f"[red]Parse fallito pagina {page_num}: {e}[/red]")
            return False
        listings = extract_listings(data)
        if not listings:
            console.print(f"[yellow]Pagina {page_num} vuota — fine.[/yellow]")
            return False
        all_rows.extend(flatten_listing(l) for l in listings)
        if total_pages is None:
            total_pages = extract_total_pages(data)
            if total_pages:
                console.print(f"[green]Totale pagine: {total_pages}[/green]")
        return True

    if mode == "browser":
        with Progress(SpinnerColumn(), TextColumn("[cyan]{task.description}"),
                      BarColumn(), MofNCompleteColumn(), console=console) as progress:
            task = progress.add_task("Scaricando...", total=max_pages)
            for i, html in enumerate(fetch_pages_with_browser(max_pages, headless=headless, search_url=url), 1):
                if not process_html(html, i):
                    break
                progress.update(task, advance=1, description=f"Pagina {i} ({len(all_rows)} annunci)")
                if total_pages and i >= total_pages:
                    break
    else:
        client = ImmobiliareClient(FetchConfig(min_sleep=min_sleep, max_sleep=max_sleep))
        if mode == "hybrid":
            console.print("[cyan]Sblocco DataDome...[/cyan]")
            cookies, ua = unlock_cookies(headless=headless, search_url=url)
            client.inject_cookies(cookies, user_agent=ua)
            console.print(f"[green]Cookies: {len(cookies)}[/green]")
        with Progress(SpinnerColumn(), TextColumn("[cyan]{task.description}"),
                      BarColumn(), MofNCompleteColumn(), console=console) as progress:
            task = progress.add_task("Scaricando...", total=max_pages)
            for page_n in range(1, max_pages + 1):
                try:
                    html = client.fetch_listing_page(page_n, search_url=url)
                except BlockedError as e:
                    console.print(f"[red]Bloccato: {e}[/red]")
                    break
                if not process_html(html, page_n):
                    break
                progress.update(task, advance=1, description=f"Pagina {page_n} ({len(all_rows)} annunci)")
                if total_pages and page_n >= total_pages:
                    break
                client.polite_sleep()

    if not all_rows:
        console.print("[red]Nessun annuncio raccolto.[/red]")
        raise typer.Exit(1)

    seen: set = set()
    deduped = [r for r in all_rows if not (r["id"] in seen or seen.add(r["id"]))]
    path = write_snapshot(deduped)
    console.print(f"[green]Salvati {len(deduped)} annunci in {path}[/green]")


# ---------------------------------------------------------------------------
# scrape enrich  (resume-first: recupera solo i dati mancanti)
# ---------------------------------------------------------------------------

@app.command()
def enrich(
    top: int = typer.Option(10, help="Quante case mostrare nella top list"),
    skip_proximity: bool = typer.Option(False, help="Salta query OSM"),
    headless: bool = typer.Option(False, help="Browser headless"),
) -> None:
    """Visita dettagli, calcola 40 parametri, stampa top N.

    Modalità resume automatica: recupera solo i dati mancanti
    rispetto all'enriched già salvato oggi.
    """
    snaps = list_snapshots()
    if not snaps:
        console.print("[red]Nessuno snapshot. Esegui prima `scrape run`.[/red]")
        raise typer.Exit(1)

    base_rows = pl.read_parquet(snaps[-1]).to_dicts()

    # --- Carica enriched esistente ---
    enriched_path = Path("data/enriched") / f"{date.today().isoformat()}.parquet"
    existing: dict[int, dict] = {}
    if enriched_path.exists():
        for r in pl.read_parquet(enriched_path).to_dicts():
            existing[r["id"]] = r
        console.print(f"[cyan]Resume: {len(existing)} già in enriched[/cyan]")

    # --- Identifica gap ---
    # Indicatore affidabile: d_description è sempre presente se il dettaglio è stato fetchato
    need_detail = [r for r in base_rows if not existing.get(r["id"], {}).get("d_description")]
    need_proximity = [
        existing.get(r["id"], r)
        for r in base_rows
        if not existing.get(r["id"], {}).get("prox_dist_metro") and r.get("lat") and r.get("lng")
    ]
    console.print(f"[yellow]Dettagli mancanti: {len(need_detail)} | Proximity mancante: {len(need_proximity)}[/yellow]")

    # --- Storico prezzi ---
    price_history: dict[int, list[float]] = {}
    for snap in list_snapshots()[:-1]:
        try:
            for r in pl.read_parquet(snap).select(["id", "price"]).to_dicts():
                if r["price"]:
                    price_history.setdefault(r["id"], []).append(float(r["price"]))
        except Exception:
            pass

    def price_drop(lid: int, cur: float) -> float:
        hist = price_history.get(lid)
        if not hist or not cur:
            return 0.0
        return max(0.0, (hist[0] - cur) / hist[0] * 100) if hist[0] > 0 else 0.0

    # --- Fase 2: fetch dettagli mancanti ---
    if need_detail:
        console.print(f"[cyan]Browser: {len(need_detail)} pagine dettaglio...[/cyan]")
        pw, ctx = open_persistent_context(headless=headless)
        try:
            page = ctx.new_page()
            page.goto("https://www.immobiliare.it/", wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(2000)
            with Progress(SpinnerColumn(), TextColumn("[cyan]{task.description}"),
                          BarColumn(), MofNCompleteColumn(), console=console) as progress:
                task = progress.add_task("Dettagli...", total=len(need_detail))
                for i, row in enumerate(need_detail):
                    url = row.get("url")
                    lid = row.get("id")
                    detail: dict = {}
                    if url:
                        try:
                            page.goto(url, wait_until="domcontentloaded", timeout=45_000)
                            if _wait_for_page(page, timeout_next_data=20_000):
                                detail = flatten_detail(extract_detail_data(page.content()))
                        except Exception as e:
                            console.print(f"[yellow]Fallito {lid}: {e}[/yellow]")
                    existing[lid] = {**row, **detail, "price_drop_pct": price_drop(lid, row.get("price") or 0)}
                    progress.update(task, advance=1, description=f"{i+1}/{len(need_detail)} — {row.get('microzone','?')}")
                    page.wait_for_timeout(random.randint(3000, 5000))
        finally:
            ctx.close()
            pw.stop()
    else:
        console.print("[green]Dettagli: nessun gap.[/green]")

    # Assicura che tutti i base_rows siano in existing
    for row in base_rows:
        lid = row["id"]
        if lid not in existing:
            existing[lid] = {**row, "price_drop_pct": price_drop(lid, row.get("price") or 0)}

    # --- Fase 3: proximity mancante ---
    if not skip_proximity and need_proximity:
        console.print(f"[cyan]OSM Overpass: {len(need_proximity)} annunci da geolocalizzare (no browser, API HTTP)...[/cyan]")
        for i, row in enumerate(need_proximity):
            lid = row.get("id")
            lat, lng = row.get("lat"), row.get("lng")
            zone = row.get("microzone") or "?"
            if lat and lng:
                try:
                    prox = get_proximity(float(lat), float(lng))
                    existing[lid] = {**existing.get(lid, row), **prox}
                    metro = prox.get("prox_dist_metro")
                    metro_str = f"{int(metro)}m metro" if metro else "—"
                    console.print(f"  [{i+1}/{len(need_proximity)}] {zone} lat={lat:.4f} → {metro_str} ✓")
                except Exception as e:
                    console.print(f"  [{i+1}/{len(need_proximity)}] {zone} → ERRORE: {e}")
            time.sleep(0.05)
    elif not need_proximity:
        console.print("[green]Proximity: nessun gap.[/green]")

    # --- Fase 4: scoring ---
    enriched_rows = list(existing.values())
    zone_medians = compute_zone_medians(enriched_rows)
    for i, row in enumerate(enriched_rows):
        enriched_rows[i] = {**row, **score_listing(row, zone_medians)}

    # --- Fase 5: salva ---
    enriched_path.parent.mkdir(parents=True, exist_ok=True)
    pl.DataFrame(enriched_rows, infer_schema_length=None).write_parquet(enriched_path, compression="zstd")
    console.print(f"[green]Salvato: {enriched_path} ({len(enriched_rows)} annunci)[/green]")

    scored = sorted(enriched_rows, key=lambda r: r.get("score_total", 0), reverse=True)
    _print_top(scored[:top], zone_medians)


# ---------------------------------------------------------------------------
# _print_top
# ---------------------------------------------------------------------------

def _print_top(rows: list[dict], zone_medians: dict[str, float]) -> None:
    console.print(f"\n[bold green]TOP {len(rows)} CASE — Score su 40 parametri pesati (0-100)[/bold green]\n")
    for rank, row in enumerate(rows, 1):
        score = row.get("score_total", 0)
        price = row.get("price") or 0
        surface = row.get("d_surface") or row.get("surface") or 0
        eur_m2 = int(price / surface) if surface else 0
        zone = row.get("microzone") or row.get("macrozone") or "?"
        zone_med = zone_medians.get(zone, 0)
        delta = int((zone_med - eur_m2) / zone_med * 100) if zone_med and eur_m2 else 0
        condition = row.get("d_condition") or row.get("condition") or "?"
        energy = row.get("d_energy_class") or "?"
        spese = row.get("d_condominium_expenses")
        spese_str = f"€{int(spese)}/mese" if spese else "n.d."
        heat_raw = row.get("d_heating_type") or row.get("heating") or "?"
        heating = heat_raw[:35] if heat_raw else "?"
        avail = row.get("d_availability") or "?"
        url = row.get("url") or ""
        dist_metro = row.get("prox_dist_metro")
        dist_str = f"{int(dist_metro)}m metro" if dist_metro else "—"

        param_scores = {k: row.get(k, 0) * WEIGHTS[k] for k in WEIGHTS if k in row}
        top_params = sorted(param_scores.items(), key=lambda x: x[1], reverse=True)[:4]
        top_str = ", ".join(f"{k.split('_',1)[1].replace('_',' ')} ({v:.0f})" for k, v in top_params)

        feats = []
        if row.get("d_has_terrazzo"): feats.append("terrazzo")
        if row.get("d_has_balcone"): feats.append("balcone")
        if row.get("d_has_box"): feats.append("box")
        if row.get("d_has_cantina"): feats.append("cantina")
        if row.get("d_elevator") or row.get("has_elevator"): feats.append("ascensore")
        feats_str = " | ".join(feats) if feats else "—"

        console.print(
            f"[bold]#{rank}[/bold]  [yellow]{score:.1f}/100[/yellow]  "
            f"[green]{price:,}€[/green]  {surface}mq  [cyan]{eur_m2}€/m²[/cyan]  "
            f"[dim]({delta:+}% vs {zone})[/dim]"
        )
        console.print(f"     Stato: {condition}  |  Energia: {energy}  |  Riscaldamento: {heating}")
        console.print(f"     Spese: {spese_str}  |  Disponibilità: {avail}  |  Trasporti: {dist_str}")
        console.print(f"     Dotazioni: {feats_str}")
        console.print(f"     Score drivers: {top_str}")
        console.print(f"     {url}")
        console.print()


# ---------------------------------------------------------------------------
# scrape top10
# ---------------------------------------------------------------------------

@app.command()
def top10(top: int = typer.Option(10, help="Quante case mostrare")) -> None:
    """Mostra la top list dall'ultimo enriched senza rifare fetch."""
    enriched_dir = Path("data/enriched")
    files = sorted(enriched_dir.glob("*.parquet")) if enriched_dir.exists() else []
    if not files:
        console.print("[red]Nessun file enriched. Esegui prima `scrape enrich`.[/red]")
        raise typer.Exit(1)
    rows = pl.read_parquet(files[-1]).to_dicts()
    zone_medians = compute_zone_medians(rows)
    _print_top(sorted(rows, key=lambda r: r.get("score_total", 0), reverse=True)[:top], zone_medians)


# ---------------------------------------------------------------------------
# scrape analyze
# ---------------------------------------------------------------------------

@app.command()
def analyze(query: str = typer.Option("overview", help="Nome preset o SQL grezzo")) -> None:
    """Query DuckDB sui parquet raw."""
    snaps = list_snapshots()
    if not snaps:
        console.print("[red]Nessuno snapshot.[/red]")
        raise typer.Exit(1)
    con = duckdb.connect()
    con.execute("CREATE VIEW listings AS SELECT * FROM read_parquet('data/raw/snapshot_date=*/listings.parquet', hive_partitioning=true)")
    presets = {
        "overview": """
            SELECT snapshot_date, COUNT(*) AS annunci,
                   ROUND(MEDIAN(price)) AS prezzo_mediano,
                   ROUND(MEDIAN(price/NULLIF(surface,0))) AS eur_m2_mediano
            FROM listings WHERE price>0 AND surface>0
            GROUP BY snapshot_date ORDER BY snapshot_date
        """,
        "zones": """
            SELECT microzone, COUNT(*) AS n,
                   ROUND(MEDIAN(price)) AS prezzo_mediano,
                   ROUND(MEDIAN(price/NULLIF(surface,0))) AS eur_m2_mediano
            FROM listings WHERE price>0 AND surface>0
              AND snapshot_date=(SELECT MAX(snapshot_date) FROM listings)
            GROUP BY microzone HAVING n>=3 ORDER BY eur_m2_mediano DESC
        """,
        "deals": """
            WITH zm AS (SELECT microzone, MEDIAN(price/NULLIF(surface,0)) AS med
                        FROM listings WHERE price>0 AND surface>0
                          AND snapshot_date=(SELECT MAX(snapshot_date) FROM listings)
                        GROUP BY microzone)
            SELECT l.title, l.microzone, l.price, l.surface,
                   ROUND(l.price/l.surface) AS eur_m2,
                   ROUND(z.med) AS eur_m2_zona,
                   ROUND(100*(l.price/l.surface-z.med)/z.med,1) AS delta_pct, l.url
            FROM listings l JOIN zm z USING(microzone)
            WHERE l.price>0 AND l.surface>0
              AND l.snapshot_date=(SELECT MAX(snapshot_date) FROM listings)
              AND l.price/l.surface < z.med*0.8
            ORDER BY delta_pct LIMIT 30
        """,
        "price_changes": """
            WITH fl AS (SELECT id, title, url,
                               FIRST(price ORDER BY snapshot_date) AS price_first,
                               LAST(price ORDER BY snapshot_date) AS price_last,
                               MIN(snapshot_date) AS first_seen, MAX(snapshot_date) AS last_seen
                        FROM listings WHERE price>0 GROUP BY id,title,url)
            SELECT *, price_last-price_first AS delta,
                   ROUND(100.0*(price_last-price_first)/price_first,1) AS delta_pct
            FROM fl WHERE price_first!=price_last ORDER BY delta_pct
        """,
    }
    sql = presets.get(query, query)
    result = con.execute(sql).pl()
    if len(result) == 0:
        console.print("[yellow]Nessun risultato.[/yellow]")
        return
    table = Table(show_lines=False)
    for col in result.columns:
        table.add_column(col)
    for row in result.iter_rows():
        table.add_row(*[str(v) if v is not None else "-" for v in row])
    console.print(table)


# ---------------------------------------------------------------------------
# scrape snapshots
# ---------------------------------------------------------------------------

@app.command()
def snapshots() -> None:
    """Elenca gli snapshot salvati."""
    snaps = list_snapshots()
    if not snaps:
        console.print("[yellow]Nessuno snapshot.[/yellow]")
        return
    for s in snaps:
        console.print(f"  {s.parent.name}  ({s.stat().st_size/1024/1024:.1f} MB)")


# ---------------------------------------------------------------------------
# scrape push
# ---------------------------------------------------------------------------

@app.command()
def push(
    all_files: bool = typer.Option(False, "--all", help="Upload tutti gli enriched (default: solo l'ultimo)"),
    refresh: bool = typer.Option(True, "--refresh/--no-refresh", help="Chiama /internal/refresh sul backend dopo upload"),
    api_url: str = typer.Option(None, envvar="IMMOB_API_URL", help="URL backend remoto (es. https://xxx.onrender.com)"),
    api_key: str = typer.Option(None, envvar="IMMOB_API_KEY", help="API key per /internal/refresh"),
) -> None:
    """Upload parquet enriched su Cloudflare R2, poi aggiorna il backend Render.

    Flusso tipico giornaliero:
        scrape run && scrape enrich && scrape push

    Env vars necessarie (una volta in .env):
        R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY
        IMMOB_API_URL, IMMOB_API_KEY  (per il refresh automatico)
    """
    from .r2 import is_configured, push_enriched, push_latest_enriched

    if not is_configured():
        console.print(
            "[red]R2 non configurato.[/red]\n"
            "Imposta le variabili d'ambiente:\n"
            "  R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY"
        )
        raise typer.Exit(1)

    # Upload su R2
    console.print("[cyan]Upload parquet su Cloudflare R2...[/cyan]")
    if all_files:
        keys = push_enriched()
    else:
        latest = push_latest_enriched()
        keys = [latest] if latest else []

    if not keys:
        console.print("[yellow]Nessun file enriched trovato in data/enriched/[/yellow]")
        raise typer.Exit(1)

    for k in keys:
        console.print(f"  [green]✓[/green] {k}")
    console.print(f"[green]Upload completato: {len(keys)} file.[/green]")

    # Refresh backend
    if refresh and api_url and api_key:
        console.print(f"[cyan]Refresh backend {api_url}...[/cyan]")
        import json
        import urllib.request

        req = urllib.request.Request(
            f"{api_url.rstrip('/')}/internal/refresh",
            method="POST",
            headers={"x-api-key": api_key, "Content-Length": "0"},
            data=b"",
        )
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                result = json.loads(resp.read())
                console.print(f"[green]Backend aggiornato: {result}[/green]")
        except Exception as e:
            console.print(f"[yellow]Refresh fallito (dati su R2 comunque ok): {e}[/yellow]")
    elif refresh and not (api_url and api_key):
        console.print(
            "[dim]Tip: imposta IMMOB_API_URL e IMMOB_API_KEY in .env "
            "per aggiornare il backend automaticamente dopo ogni push.[/dim]"
        )


# ---------------------------------------------------------------------------
# scrape fetch-external
# ---------------------------------------------------------------------------

@app.command("fetch-external")
def fetch_external(
    force: bool = typer.Option(False, "--force", help="Riscrica anche se cache valida"),
    no_pnrr: bool = typer.Option(False, "--no-pnrr", help="Salta PNRR (file ~294MB)"),
    no_bdap: bool = typer.Option(False, "--no-bdap", help="Salta BDAP MOP"),
    no_crime: bool = typer.Option(False, "--no-crime", help="Salta criminalità ISTAT"),
) -> None:
    """Scarica dati esterni: PNRR, BDAP cantieri, criminalità ISTAT.

    I dati vengono cachati in data/external/ e serviti dall'API senza
    ri-download fino al mese successivo (usa --force per forzare).
    """
    from .external_data import fetch_cantieri
    from .crime_data import fetch_crime_stats

    if not no_pnrr or not no_bdap:
        console.print("[cyan]Download cantieri PNRR + BDAP...[/cyan]")
        console.print("[dim]Il CSV PNRR è ~294MB — la prima volta può richiedere qualche minuto.[/dim]")
        try:
            cantieri = fetch_cantieri(
                force=force,
                include_pnrr=not no_pnrr,
                include_bdap=not no_bdap,
            )
            n_pnrr = sum(1 for c in cantieri if c.get("source") == "PNRR")
            n_bdap = sum(1 for c in cantieri if c.get("source") == "BDAP")
            console.print(
                f"[green]Cantieri: {len(cantieri)} totali "
                f"(PNRR: {n_pnrr}, BDAP: {n_bdap})[/green]"
            )
        except Exception as e:
            console.print(f"[red]Cantieri non disponibili: {e}[/red]")

    if not no_crime:
        console.print("[cyan]Download criminalità ISTAT (rate limit: 13s)...[/cyan]")
        try:
            crime = fetch_crime_stats(force=force)
            if crime.get("disponibile"):
                console.print(
                    f"[green]Criminalità {crime['province']}: "
                    f"{crime['delitti_per_100k']:,}/100k ab. ({crime['anno']}) — "
                    f"{crime.get('rank_description', '')}[/green]"
                )
            else:
                console.print("[yellow]Dati criminalità non disponibili (ISTAT API irraggiungibile)[/yellow]")
        except Exception as e:
            console.print(f"[red]Criminalità ISTAT non disponibile: {e}[/red]")


# ---------------------------------------------------------------------------
# scrape serve
# ---------------------------------------------------------------------------

@app.command()
def serve(
    port: int = typer.Option(8000, help="Porta FastAPI"),
    host: str = typer.Option("127.0.0.1", help="Host (usa 0.0.0.0 per rete locale)"),
    reload: bool = typer.Option(False, help="Hot-reload (dev mode)"),
) -> None:
    """Avvia il backend FastAPI headless (per il frontend Next.js).

    Swagger UI disponibile su http://{host}:{port}/docs
    """
    try:
        import uvicorn
    except ImportError:
        console.print("[red]uvicorn non installato. Esegui: pip install uvicorn[standard][/red]")
        raise typer.Exit(1)

    console.print(f"[green]Backend API su http://{host}:{port}[/green]")
    console.print(f"[dim]Swagger UI: http://{host}:{port}/docs[/dim]")
    uvicorn.run(
        "immobiliare.api:app",
        host=host,
        port=port,
        reload=reload,
    )


if __name__ == "__main__":
    app()
