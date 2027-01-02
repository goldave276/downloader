import asyncio
import hmac
import logging
import mimetypes
import os
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask

from downloader import cleanup_job_files, create_job, jobs, run_download
from push import get_vapid_keys, send_job_push

# Charge les variables du fichier .env s'il existe
load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("down")


def _get_max_concurrent_jobs() -> int:
    raw = os.getenv("MAX_CONCURRENT_JOBS", "1").strip()
    try:
        return max(1, int(raw))
    except ValueError:
        return 1


MAX_CONCURRENT_JOBS = _get_max_concurrent_jobs()
_download_semaphore = asyncio.Semaphore(MAX_CONCURRENT_JOBS)

app = FastAPI(title="Down API")

# Autorise le frontend (Vite) à appeler le backend (configurable via CORS_ORIGINS)
cors_origins_raw = os.getenv("CORS_ORIGINS", "*").strip()
cors_origins = [o.strip() for o in cors_origins_raw.split(",") if o.strip()] if cors_origins_raw else ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type", "X-API-Key"],
)


def _get_api_secret() -> str:
    return os.getenv("API_SECRET", "").strip()


def _get_invite_keys() -> list[str]:
    raw = os.getenv("INVITE_KEYS", "").strip()
    return [k.strip() for k in raw.split(",") if k.strip()] if raw else []


def verify_api_key(x_api_key: str | None = Header(default=None)) -> None:
    """Vérifie la clé secrète (admin ou invité) si configurée sur le serveur."""
    expected = _get_api_secret()
    invites = _get_invite_keys()
    if not expected and not invites:
        return
    provided = (x_api_key or "").strip()
    if not provided:
        raise HTTPException(status_code=401, detail="Clé API manquante.")
    if expected and hmac.compare_digest(provided, expected):
        return
    if any(hmac.compare_digest(provided, k) for k in invites):
        return
    raise HTTPException(status_code=401, detail="Clé API invalide.")


def verify_admin_key(x_api_key: str | None = Header(default=None)) -> None:
    """Réservé à la clé admin API_SECRET (ex. mise à jour yt-dlp)."""
    expected = _get_api_secret()
    if not expected:
        if _get_invite_keys():
            raise HTTPException(status_code=403, detail="Action réservée à l'administrateur.")
        return
    provided = (x_api_key or "").strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="Action réservée à l'administrateur.")


class PushKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscriptionPayload(BaseModel):
    endpoint: str
    keys: PushKeys


class CreateJobRequest(BaseModel):
    url: str
    push_subscription: PushSubscriptionPayload | None = None


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/push/vapid-public-key")
def get_vapid_public_key() -> dict[str, str]:
    public_key, _, _ = get_vapid_keys()
    return {"publicKey": public_key}


async def _run_download_limited(job_id: str) -> None:
    """Exécute le téléchargement sous sémaphore pour éviter l'OOM Kill (ex. 512 Mo RAM)."""
    async with _download_semaphore:
        logger.info("job_start id=%s max_concurrent=%s", job_id, MAX_CONCURRENT_JOBS)
        await asyncio.to_thread(run_download, job_id)
        job = jobs.get(job_id)
        if job:
            if job.status == "error":
                logger.warning("job_error id=%s platform=%s error=%s", job_id, job.platform, job.error)
            else:
                logger.info("job_done id=%s platform=%s status=%s", job_id, job.platform, job.status)

            if job.status in ("ready", "error") and job.push_subscription:
                if job.status == "ready":
                    push_title = "Téléchargement prêt"
                    push_body = job.filename or job.title or f"Média {job.platform} prêt."
                else:
                    push_title = "Échec du téléchargement"
                    push_body = job.error or "Une erreur est survenue."
                await asyncio.to_thread(
                    send_job_push,
                    job.push_subscription,
                    {
                        "title": push_title,
                        "body": push_body,
                        "jobId": job.job_id,
                        "status": job.status,
                        "url": f"/?job={job_id}",
                    },
                )


@app.post("/api/jobs", dependencies=[Depends(verify_api_key)])
async def start_download(payload: CreateJobRequest) -> dict[str, object]:
    try:
        sub_dict = payload.push_subscription.model_dump() if payload.push_subscription else None
        job = create_job(payload.url, push_subscription=sub_dict)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    logger.info("job_queued id=%s platform=%s", job.job_id, job.platform)
    # Lance le téléchargement en arrière-plan sans dépasser la limite mémoire
    asyncio.create_task(_run_download_limited(job.job_id))
    return job.to_public_dict()


@app.get("/api/jobs/{job_id}", dependencies=[Depends(verify_api_key)])
def get_job_status(job_id: str) -> dict[str, object]:
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job introuvable.")
    return job.to_public_dict()


@app.get("/api/jobs/{job_id}/file")
def download_job_file(
    job_id: str,
    token: str | None = Query(default=None),
    x_api_key: str | None = Header(default=None),
) -> FileResponse:
    job = jobs.get(job_id)
    if not job or job.status != "ready" or not job.file_path or not job.file_path.is_file():
        raise HTTPException(status_code=404, detail="Fichier non prêt.")

    token_ok = bool(token and job.download_token and hmac.compare_digest(token, job.download_token))
    if not token_ok:
        verify_api_key(x_api_key)

    media_type, _ = mimetypes.guess_type(job.file_path.name)
    return FileResponse(
        path=job.file_path,
        media_type=media_type or "application/octet-stream",
        filename=job.filename or job.file_path.name,
        background=BackgroundTask(cleanup_job_files, job_id),
    )

@app.post("/api/update-ytdlp", dependencies=[Depends(verify_admin_key)])
async def update_ytdlp() -> dict[str, str]:
    proc = await asyncio.to_thread(
        subprocess.run,
        [sys.executable, "-m", "pip", "install", "-U", "yt-dlp[default]"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise HTTPException(status_code=500, detail=proc.stderr.strip() or "Échec mise à jour.")
    return {"status": "updated"}


# En production, sert le site Vite compilé (frontend/dist)
FRONTEND_DIST = Path(__file__).resolve().parent.parent / "frontend" / "dist"
if FRONTEND_DIST.is_dir():
    app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/{full_path:path}")
    def serve_spa(full_path: str) -> FileResponse:
        if full_path == "api" or full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Endpoint introuvable.")

        dist_root = FRONTEND_DIST.resolve()
        target = (dist_root / full_path).resolve()
        if full_path and target.is_relative_to(dist_root) and target.is_file():
            media_type = None
            if target.suffix == ".webmanifest":
                media_type = "application/manifest+json"
            elif target.suffix == ".js":
                media_type = "application/javascript"
            return FileResponse(target, media_type=media_type)
        return FileResponse(dist_root / "index.html")