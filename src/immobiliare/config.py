"""Configurazione city-agnostic caricata da variabili d'ambiente.

Variabili d'ambiente supportate:
    IMMOB_CITY_NAME       nome città per display (default: Torino)
    IMMOB_CITY_LAT        latitudine centro città (default: 45.0735)
    IMMOB_CITY_LNG        longitudine centro città (default: 7.6862)
    IMMOB_PROVINCE_CODE   sigla provincia ISTAT es. TO, MI, RM (default: TO)
    IMMOB_PROVINCE_ISTAT  codice numerico ISTAT provincia, 3 cifre (default: 001)

Esempio per Milano:
    IMMOB_CITY_NAME=Milano IMMOB_CITY_LAT=45.4654 IMMOB_CITY_LNG=9.1859 \\
    IMMOB_PROVINCE_CODE=MI IMMOB_PROVINCE_ISTAT=015 scrape run
"""
from __future__ import annotations

import os

CITY_NAME: str = os.getenv("IMMOB_CITY_NAME", "Torino")

CITY_CENTER: tuple[float, float] = (
    float(os.getenv("IMMOB_CITY_LAT", "45.0735")),
    float(os.getenv("IMMOB_CITY_LNG", "7.6862")),
)

# Sigla provincia per filtri testuali (es. "TO", "MI", "RM")
PROVINCE_CODE: str = os.getenv("IMMOB_PROVINCE_CODE", "TO").upper()

# Codice numerico ISTAT provincia — 3 cifre con zero padding (es. "001" = Torino)
PROVINCE_ISTAT: str = os.getenv("IMMOB_PROVINCE_ISTAT", "001").zfill(3)
