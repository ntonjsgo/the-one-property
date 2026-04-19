"""Job queue per scraping a richiesta dal frontend.

Flusso:
    FE → POST /api/jobs {search_url} → job creato su R2
    Worker locale → GET /api/jobs?status=pending → pick job
    Worker → PATCH /api/jobs/{id} {status: running} → aggiorna
    Worker → scrape run + enrich + push → completato
    Worker → PATCH /api/jobs/{id} {status: done, result: {...}}
    FE → GET /api/jobs/{id} → mostra risultati

Storage:
    - Locale: data/jobs/{id}.json
    - R2 (se configurato): jobs/{id}.json  ← sorgente di verità
      Il server Render legge/scrive sempre da R2.
      Il worker locale legge da R2 via API, non direttamente.
"""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

JobStatus = Literal["pending", "running", "done", "failed"]

JOBS_DIR = Path("data/jobs")


# ---------------------------------------------------------------------------
# Helpers interni
# ---------------------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _job_path(job_id: str) -> Path:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    return JOBS_DIR / f"{job_id}.json"


def _save_local(job: dict) -> None:
    _job_path(job["id"]).write_text(
        json.dumps(job, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _sync_to_r2(job: dict) -> None:
    """Carica il job su R2 (se configurato). Silenzioso in caso di errore."""
    try:
        from .r2 import is_configured, upload
        if is_configured():
            upload(_job_path(job["id"]), f"jobs/{job['id']}.json")
    except Exception:
        pass


def _sync_from_r2(job_id: str) -> bool:
    """Scarica il job da R2 → locale. Ritorna True se riuscito."""
    try:
        from .r2 import is_configured, download
        if is_configured():
            download(f"jobs/{job_id}.json", _job_path(job_id))
            return True
    except Exception:
        pass
    return False


def _load_local(job_id: str) -> dict | None:
    path = _job_path(job_id)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# API pubblica
# ---------------------------------------------------------------------------

def create_job(
    search_url: str,
    city_name: str = "",
    max_pages: int = 50,
) -> dict:
    """Crea un nuovo job di scraping e lo salva in locale + R2."""
    job: dict = {
        "id": uuid.uuid4().hex[:8],
        "search_url": search_url,
        "city_name": city_name,
        "max_pages": max_pages,
        "status": "pending",
        "created_at": _now(),
        "started_at": None,
        "completed_at": None,
        "error": None,
        "result": None,
    }
    _save_local(job)
    _sync_to_r2(job)
    return job


def get_job(job_id: str) -> dict | None:
    """Legge un job: prima locale, poi da R2 se non trovato."""
    job = _load_local(job_id)
    if job:
        return job
    if _sync_from_r2(job_id):
        return _load_local(job_id)
    return None


def update_job(job_id: str, **fields) -> dict | None:
    """Aggiorna campi di un job e sincronizza. Usato dal worker per status."""
    job = get_job(job_id)
    if not job:
        return None
    job.update(fields)
    _save_local(job)
    _sync_to_r2(job)
    return job


def list_jobs(status: JobStatus | None = None, limit: int = 50) -> list[dict]:
    """Lista job ordinati per data di creazione decrescente.

    Se R2 è configurato, sincronizza prima i job mancanti in locale.
    """
    # Sync da R2 se configurato (scarica job creati dal server che non ho in locale)
    try:
        from .r2 import is_configured, list_keys, download
        if is_configured():
            for key in list_keys("jobs/"):
                job_id = Path(key).stem
                if not _job_path(job_id).exists():
                    try:
                        download(key, _job_path(job_id))
                    except Exception:
                        pass
    except Exception:
        pass

    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    jobs: list[dict] = []
    for f in sorted(JOBS_DIR.glob("*.json"), reverse=True)[:limit * 2]:
        try:
            job = json.loads(f.read_text(encoding="utf-8"))
            if status is None or job.get("status") == status:
                jobs.append(job)
                if len(jobs) >= limit:
                    break
        except Exception:
            pass
    return jobs


def pending_jobs() -> list[dict]:
    """Shortcut: lista job in attesa, ordinati per created_at."""
    return list_jobs(status="pending")
