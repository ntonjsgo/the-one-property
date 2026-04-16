"""HTTP client per immobiliare.it con TLS impersonation (curl_cffi).

curl_cffi usa libcurl-impersonate per replicare esattamente il TLS fingerprint di Chrome,
che è la parte principale che Cloudflare usa per bloccare client non-browser.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass

from curl_cffi import requests
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

BASE = "https://www.immobiliare.it"

DEFAULT_SEARCH_URL = (
    "https://www.immobiliare.it/vendita-trilocali/torino/"
    "?criterio=rilevanza&prezzoMinimo=120000&prezzoMassimo=200000&noAste=1"
    "&idMZona[0]=183&idMZona[1]=173&idMZona[2]=177&idMZona[3]=178&idMZona[4]=174&idMZona[5]=175"
    "&idQuartiere[0]=673&idQuartiere[1]=657&idQuartiere[2]=653&idQuartiere[3]=13156&idQuartiere[4]=656"
)


class BlockedError(Exception):
    """Sollevato su 403/429/503 — probabile rilevamento bot."""


@dataclass
class FetchConfig:
    min_sleep: float = 2.0
    max_sleep: float = 5.0
    max_pages: int = 50
    impersonate: str = "chrome131"
    timeout: float = 30.0


class ImmobiliareClient:
    def __init__(self, config: FetchConfig | None = None):
        self.config = config or FetchConfig()
        self.session = requests.Session(impersonate=self.config.impersonate)
        # Accept-Language italiana — il resto degli headers li mette curl_cffi
        # coerenti col profilo Chrome (sec-ch-ua, sec-fetch-*, etc.)
        self.session.headers.update({
            "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
        })
        self._warmed_up = False

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=2, min=4, max=30),
        retry=retry_if_exception_type((requests.RequestsError, TimeoutError)),
    )
    def _get(self, url: str, referer: str | None = None) -> str:
        headers = {"Referer": referer} if referer else {}
        resp = self.session.get(url, timeout=self.config.timeout, headers=headers)
        if resp.status_code in (403, 429, 503):
            raise BlockedError(
                f"Status {resp.status_code} su {url} "
                f"(cookies in sessione: {len(self.session.cookies)})"
            )
        resp.raise_for_status()
        return resp.text

    def _warmup(self) -> None:
        """Visita la homepage per raccogliere i cookie anti-bot prima di toccare
        la listing page. Un browser reale fa sempre questo giro."""
        if self._warmed_up:
            return
        self._get(BASE + "/")
        time.sleep(random.uniform(1.5, 3.0))
        self._warmed_up = True

    def inject_cookies(self, cookies: list[dict], user_agent: str | None = None) -> None:
        """Carica in sessione cookies ottenuti da un browser (per bypassare
        la challenge DataDome e poi usare curl_cffi veloce sulle pagine)."""
        for c in cookies:
            self.session.cookies.set(
                name=c["name"],
                value=c["value"],
                domain=c.get("domain"),
                path=c.get("path", "/"),
            )
        if user_agent:
            self.session.headers["User-Agent"] = user_agent
        self._warmed_up = True

    def polite_sleep(self) -> None:
        time.sleep(random.uniform(self.config.min_sleep, self.config.max_sleep))

    def fetch_listing_page(self, page: int = 1, search_url: str = DEFAULT_SEARCH_URL) -> str:
        """Scarica una pagina della ricerca. Gestisce il paging aggiungendo &pag=N."""
        self._warmup()
        url = search_url if page == 1 else f"{search_url}&pag={page}"
        # Referer = homepage al primo accesso, poi la stessa search URL per le pagine successive
        referer = BASE + "/" if page == 1 else search_url
        return self._get(url, referer=referer)

    def fetch_detail(self, detail_url: str) -> str:
        """Scarica la pagina di dettaglio di un singolo annuncio."""
        self._warmup()
        if detail_url.startswith("/"):
            detail_url = BASE + detail_url
        return self._get(detail_url, referer=f"{BASE}{LISTINGS_PATH}")
