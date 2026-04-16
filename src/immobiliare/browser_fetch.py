"""Fallback browser-based con patchright (playwright + stealth patches).

Include solver automatico per la slider challenge di DataDome.
"""
from __future__ import annotations

import math
import random
import time
from contextlib import contextmanager
from typing import TYPE_CHECKING, Iterator

from patchright.sync_api import sync_playwright

from .fetch import BASE, DEFAULT_SEARCH_URL

if TYPE_CHECKING:
    from patchright.sync_api import Page


@contextmanager
def _browser_context(headless: bool = False) -> Iterator:
    import tempfile
    with sync_playwright() as p:
        user_data = tempfile.mkdtemp(prefix="immob_profile_")
        launch_kwargs = dict(
            user_data_dir=user_data,
            headless=headless,
            locale="it-IT",
            timezone_id="Europe/Rome",
            viewport={"width": 1366, "height": 768},
            no_viewport=False,
        )
        try:
            context = p.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
        except Exception:
            context = p.chromium.launch_persistent_context(**launch_kwargs)
        try:
            yield context
        finally:
            context.close()


# ---------------------------------------------------------------------------
# DataDome slider solver
# ---------------------------------------------------------------------------

def _human_drag(page: "Page", handle_x: float, handle_y: float, target_x: float) -> None:
    """Simula un drag umano: accelerazione iniziale, micro-pause, leggera overshoot."""
    distance = target_x - handle_x
    steps = random.randint(28, 40)

    page.mouse.move(handle_x, handle_y)
    page.mouse.down()
    time.sleep(random.uniform(0.08, 0.15))

    prev_x = handle_x
    for i in range(1, steps + 1):
        # Curva ease-in-out: lento all'inizio e alla fine, veloce nel mezzo
        t = i / steps
        ease = t * t * (3 - 2 * t)
        # Leggero overshoot sul 90% del percorso, poi ritorno
        if t > 0.9:
            ease = 1.0 + (1 - t) * 0.3
        x = handle_x + distance * ease
        # Jitter verticale minimo — mano non perfettamente ferma
        y = handle_y + random.uniform(-1.5, 1.5)
        page.mouse.move(x, y)
        # Pausa variabile: più corta nel mezzo (velocità), più lunga agli estremi
        speed = 0.5 + math.sin(math.pi * t)  # 0.5→1.5→0.5
        time.sleep(random.uniform(0.008, 0.025) / speed)

    page.mouse.up()
    time.sleep(random.uniform(0.3, 0.7))


def solve_datadome_slider(page: "Page", timeout_ms: int = 8_000) -> bool:
    """Rileva e risolve la slider challenge DataDome. Ritorna True se risolta."""
    # DataDome inietta la challenge in un iframe da dd.js
    try:
        # Aspetta l'iframe della challenge (non sempre c'è — se non c'è = pagina ok)
        frame_loc = page.locator("iframe[src*='datadome']")
        frame_loc.wait_for(state="visible", timeout=timeout_ms)
    except Exception:
        return False  # nessuna challenge = già passata

    frame = frame_loc.content_frame()
    if frame is None:
        return False

    try:
        # Trova il pulsante/handle dello slider nell'iframe
        slider = frame.locator("[id*='slider'], [class*='slider'], [aria-label*='slider'], button:has-text('→')")
        slider.wait_for(state="visible", timeout=5_000)
        box = slider.bounding_box()
        if box is None:
            return False

        # Il target è il bordo destro del contenitore del slider
        container = frame.locator("[id*='container'], [class*='container'], [class*='track']").first
        cbox = container.bounding_box()
        target_x = (cbox["x"] + cbox["width"] - box["width"] / 2) if cbox else (box["x"] + 280)

        handle_x = box["x"] + box["width"] / 2
        handle_y = box["y"] + box["height"] / 2

        _human_drag(page, handle_x, handle_y, target_x)

        # Verifica: aspetta che l'iframe sparisca o che compaia __NEXT_DATA__
        try:
            page.wait_for_selector("script#__NEXT_DATA__", state="attached", timeout=6_000)
            return True
        except Exception:
            pass

        # Secondo tentativo con distanza maggiore
        _human_drag(page, handle_x, handle_y, target_x + random.uniform(5, 15))
        try:
            page.wait_for_selector("script#__NEXT_DATA__", state="attached", timeout=5_000)
            return True
        except Exception:
            return False

    except Exception:
        return False


def _wait_for_page(page: "Page", timeout_next_data: int = 30_000) -> bool:
    """Aspetta __NEXT_DATA__ o tenta di risolvere la slider challenge.

    Ritorna True se la pagina è caricata correttamente.
    """
    # Prima prova diretta
    try:
        page.wait_for_selector("script#__NEXT_DATA__", state="attached", timeout=8_000)
        return True
    except Exception:
        pass

    # Potrebbe essere una challenge slider — prova a risolverla
    solved = solve_datadome_slider(page, timeout_ms=6_000)
    if solved:
        return True

    # Ultimo tentativo: aspetta più a lungo (forse la pagina è solo lenta)
    try:
        page.wait_for_selector("script#__NEXT_DATA__", state="attached", timeout=timeout_next_data)
        return True
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Funzioni pubbliche
# ---------------------------------------------------------------------------

def unlock_cookies(headless: bool = False, search_url: str = DEFAULT_SEARCH_URL) -> tuple[list[dict], str]:
    """Passa la challenge DataDome e restituisce (cookies, user_agent)."""
    with _browser_context(headless=headless) as ctx:
        page = ctx.new_page()
        page.goto(BASE + "/", wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(random.randint(1500, 3000))
        page.goto(search_url, wait_until="domcontentloaded", timeout=60_000)
        _wait_for_page(page)
        page.wait_for_timeout(random.randint(1000, 2000))
        cookies = ctx.cookies()
        ua = page.evaluate("() => navigator.userAgent")
        return cookies, ua


def fetch_pages_with_browser(
    max_pages: int,
    headless: bool = False,
    search_url: str = DEFAULT_SEARCH_URL,
) -> Iterator[str]:
    """Scarica le pagine della ricerca col browser, yielding HTML di ognuna.

    Risolve automaticamente le slider challenge DataDome se compaiono.
    """
    with _browser_context(headless=headless) as ctx:
        page = ctx.new_page()
        page.goto(BASE + "/", wait_until="domcontentloaded", timeout=60_000)
        page.wait_for_timeout(random.randint(1500, 3000))

        for n in range(1, max_pages + 1):
            url = search_url if n == 1 else f"{search_url}&pag={n}"
            page.goto(url, wait_until="domcontentloaded", timeout=60_000)

            if not _wait_for_page(page):
                yield ""
                continue

            yield page.content()
            page.wait_for_timeout(random.randint(3000, 5000))


def open_persistent_context(headless: bool = False):
    """Apre un contesto browser persistente per riuso tra listing e detail pages.

    Usato da `enrich` per tenere aperta la stessa sessione durante
    il fetch di tutte le pagine di dettaglio — evita re-auth DataDome.
    Ritorna (playwright_instance, context). Chiamante responsabile di chiuderli.
    """
    import tempfile
    pw = sync_playwright().start()
    user_data = tempfile.mkdtemp(prefix="immob_enrich_")
    launch_kwargs = dict(
        user_data_dir=user_data,
        headless=headless,
        locale="it-IT",
        timezone_id="Europe/Rome",
        viewport={"width": 1366, "height": 768},
    )
    try:
        ctx = pw.chromium.launch_persistent_context(channel="chrome", **launch_kwargs)
    except Exception:
        ctx = pw.chromium.launch_persistent_context(**launch_kwargs)
    return pw, ctx
