"""Cloudflare R2 client per sync dei parquet.

R2 è S3-compatibile → usa boto3 con endpoint custom.

Env vars richieste (tutte e tre per attivare R2):
    R2_ACCOUNT_ID         Cloudflare account ID (trovi su dash.cloudflare.com)
    R2_ACCESS_KEY_ID      API token → "R2 Token" con permessi Object Read & Write
    R2_SECRET_ACCESS_KEY  Secret del token

Env vars opzionali:
    R2_BUCKET_NAME        nome bucket (default: immobiliare)

Se le env vars non sono impostate, is_configured() ritorna False e il backend
lavora sui file locali senza toccare R2.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path

log = logging.getLogger(__name__)

BUCKET = os.getenv("R2_BUCKET_NAME", "immobiliare")
LOCAL_CACHE = Path("/tmp/immobiliare")  # dir locale su server (Render)


def is_configured() -> bool:
    """True se tutte le env var R2 sono impostate."""
    return all(
        os.getenv(k)
        for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
    )


def _client():
    """Crea boto3 S3 client puntato su R2."""
    import boto3

    account_id = os.environ["R2_ACCOUNT_ID"]
    return boto3.client(
        "s3",
        endpoint_url=f"https://{account_id}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
    )


# ---------------------------------------------------------------------------
# Operazioni base
# ---------------------------------------------------------------------------

def upload(local_path: Path, r2_key: str) -> None:
    """Upload singolo file su R2."""
    log.debug("R2 upload: %s → %s", local_path, r2_key)
    _client().upload_file(str(local_path), BUCKET, r2_key)


def download(r2_key: str, local_path: Path) -> None:
    """Download singolo file da R2."""
    local_path.parent.mkdir(parents=True, exist_ok=True)
    log.debug("R2 download: %s → %s", r2_key, local_path)
    _client().download_file(BUCKET, r2_key, str(local_path))


def list_keys(prefix: str) -> list[str]:
    """Lista chiavi in R2 con un dato prefisso."""
    paginator = _client().get_paginator("list_objects_v2")
    keys: list[str] = []
    for page in paginator.paginate(Bucket=BUCKET, Prefix=prefix):
        for obj in page.get("Contents", []):
            keys.append(obj["Key"])
    return keys


# ---------------------------------------------------------------------------
# Sync R2 → locale (usato all'avvio del server)
# ---------------------------------------------------------------------------

def sync_from_r2(local_base: Path = LOCAL_CACHE) -> dict[str, int]:
    """Scarica tutti i parquet da R2 al filesystem locale.

    Chiamato all'avvio del server FastAPI (Render) per avere i dati freschi.
    Ritorna conteggi per tipo: {"enriched": N}.
    """
    counts: dict[str, int] = {"enriched": 0}

    # enriched/*.parquet
    enriched_dir = local_base / "enriched"
    enriched_dir.mkdir(parents=True, exist_ok=True)
    for key in list_keys("enriched/"):
        filename = Path(key).name
        if not filename.endswith(".parquet"):
            continue
        local_path = enriched_dir / filename
        # Scarica solo se non già presente (evita download inutili a caldo)
        if not local_path.exists():
            try:
                download(key, local_path)
                counts["enriched"] += 1
                log.info("R2 → locale: %s", local_path)
            except Exception as e:
                log.warning("Download fallito %s: %s", key, e)
        else:
            log.debug("Già presente, skip: %s", local_path)

    return counts


def force_sync_from_r2(local_base: Path = LOCAL_CACHE) -> dict[str, int]:
    """Come sync_from_r2 ma riscrive sempre i file esistenti.

    Usato dall'endpoint /internal/refresh per aggiornare i dati
    subito dopo uno scrape push, senza riavviare il server.
    """
    counts: dict[str, int] = {"enriched": 0}

    enriched_dir = local_base / "enriched"
    enriched_dir.mkdir(parents=True, exist_ok=True)
    for key in list_keys("enriched/"):
        filename = Path(key).name
        if not filename.endswith(".parquet"):
            continue
        local_path = enriched_dir / filename
        try:
            download(key, local_path)
            counts["enriched"] += 1
            log.info("R2 → locale (force): %s", local_path)
        except Exception as e:
            log.warning("Download fallito %s: %s", key, e)

    return counts


# ---------------------------------------------------------------------------
# Push locale → R2 (usato da `scrape push`)
# ---------------------------------------------------------------------------

def push_enriched(local_dir: Path = Path("data/enriched")) -> list[str]:
    """Upload tutti i parquet enriched su R2. Ritorna lista chiavi caricate."""
    uploaded: list[str] = []
    files = sorted(local_dir.glob("*.parquet"))
    if not files:
        log.warning("Nessun file enriched trovato in %s", local_dir)
        return []
    for f in files:
        key = f"enriched/{f.name}"
        upload(f, key)
        uploaded.append(key)
    return uploaded


def push_latest_enriched(local_dir: Path = Path("data/enriched")) -> str | None:
    """Upload solo l'ultimo parquet enriched (quello di oggi). Più veloce."""
    files = sorted(local_dir.glob("*.parquet"))
    if not files:
        return None
    latest = files[-1]
    key = f"enriched/{latest.name}"
    upload(latest, key)
    return key
