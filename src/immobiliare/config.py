"""Configurazione city-agnostic caricata da variabili d'ambiente.

Variabili d'ambiente supportate:
    IMMOB_SEARCH_URL      URL di ricerca immobiliare.it (obbligatorio per cambiare città)
    IMMOB_CITY_NAME       nome città per display (default: Torino)
    IMMOB_CITY_LAT        latitudine centro città (default: 45.0735)
    IMMOB_CITY_LNG        longitudine centro città (default: 7.6862)
    IMMOB_PROVINCE_CODE   sigla provincia ISTAT es. TO, MI, RM (default: TO)
    IMMOB_PROVINCE_ISTAT  codice numerico ISTAT provincia, 3 cifre (default: 001)

Come ottenere l'URL di ricerca:
    1. Vai su immobiliare.it e imposta i tuoi filtri (città, tipo, prezzo, zone...)
    2. Copia l'URL dalla barra del browser
    3. Mettilo in IMMOB_SEARCH_URL nel file .env

Esempio per Milano bilocali 100-180k:
    IMMOB_SEARCH_URL=https://www.immobiliare.it/vendita-bilocali/milano/?prezzoMinimo=100000&prezzoMassimo=180000&noAste=1
    IMMOB_CITY_NAME=Milano IMMOB_CITY_LAT=45.4654 IMMOB_CITY_LNG=9.1859
    IMMOB_PROVINCE_CODE=MI IMMOB_PROVINCE_ISTAT=015
"""
from __future__ import annotations

import os

# URL di ricerca — imposta IMMOB_SEARCH_URL nel .env con l'URL della tua ricerca
# Default: trilocali Torino 120-200k nelle zone configurate in origine
_DEFAULT_SEARCH_URL = (
    "https://www.immobiliare.it/vendita-trilocali/torino/"
    "?criterio=rilevanza&prezzoMinimo=120000&prezzoMassimo=200000&noAste=1"
    "&idMZona[0]=183&idMZona[1]=173&idMZona[2]=177&idMZona[3]=178&idMZona[4]=174&idMZona[5]=175"
    "&idQuartiere[0]=673&idQuartiere[1]=657&idQuartiere[2]=653&idQuartiere[3]=13156&idQuartiere[4]=656"
)
SEARCH_URL: str = os.getenv("IMMOB_SEARCH_URL", _DEFAULT_SEARCH_URL)

CITY_NAME: str = os.getenv("IMMOB_CITY_NAME", "Torino")

CITY_CENTER: tuple[float, float] = (
    float(os.getenv("IMMOB_CITY_LAT", "45.0735")),
    float(os.getenv("IMMOB_CITY_LNG", "7.6862")),
)

# Sigla provincia per filtri testuali (es. "TO", "MI", "RM")
PROVINCE_CODE: str = os.getenv("IMMOB_PROVINCE_CODE", "TO").upper()

# Codice numerico ISTAT provincia — 3 cifre con zero padding (es. "001" = Torino)
PROVINCE_ISTAT: str = os.getenv("IMMOB_PROVINCE_ISTAT", "001").zfill(3)
