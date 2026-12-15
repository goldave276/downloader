
import html
import http.cookiejar
import ipaddress
import json
import os
import re
import secrets
import shutil
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yt_dlp

JobStatus = Literal["queued", "downloading", "merging", "ready", "error"]
BASE_TEMP_DIR = Path(tempfile.gettempdir()) / "down_pwa_jobs"
BASE_TEMP_DIR.mkdir(parents=True, exist_ok=True)


# Motif qui repère n'importe quelle URL commençant par http:// ou https://
URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)


def _validate_public_url(url: str) -> str:
    """Vérifie que l'URL est HTTP(S) publique (protection anti-SSRF basique)."""
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    if parsed.scheme not in ("http", "https") or not host:
        raise ValueError("URL invalide.")
    if host in ("localhost", "127.0.0.1", "::1") or host.endswith((".local", ".internal")):
        raise ValueError("URL locale ou privée non autorisée.")
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise ValueError("Adresse IP privée non autorisée.")
    except ValueError as exc:
        if "non autorisée" in str(exc):
            raise
    return url


def extract_url(raw_text: str) -> str | None:
    """Extrait la première URL valide trouvée dans un texte partagé."""
    match = URL_REGEX.search(raw_text.strip())
    if not match:
        return None
    # Enlève d'éventuels signes de ponctuation collés à la fin du lien
    cleaned = match.group(0).rstrip(".,);!?")
    return _validate_public_url(cleaned)


def detect_platform(url: str) -> str:
    """Détecte le réseau social à partir de l'URL."""
    lower = url.lower()
    if "instagram.com" in lower or "instagr.am" in lower:
        return "Instagram"
    if "tiktok.com" in lower:
        return "TikTok"
    if "snapchat.com" in lower:
        return "Snapchat"
    if "x.com" in lower or "twitter.com" in lower or "t.co" in lower or "fxtwitter.com" in lower or "vxtwitter.com" in lower:
        return "X"
    if "threads.net" in lower or "threads.com" in lower:
        return "Threads"
    if "pinterest." in lower or "pin.it" in lower:
        return "Pinterest"
    return "Web"


@dataclass
class JobRecord:
    job_id: str
    url: str
    platform: str
    status: JobStatus = "queued"
    progress: float = 0.0
    title: str | None = None
    filename: str | None = None
    file_path: Path | None = None
    download_token: str | None = None
    error: str | None = None
    created_at: float = field(default_factory=time.time)

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "url": self.url,
            "platform": self.platform,
            "status": self.status,
            "progress": round(self.progress, 1),
            "title": self.title,
            "filename": self.filename,
            "download_token": self.download_token if self.status == "ready" else None,
            "error": self.error,
        }


# Dictionnaire en mémoire qui garde la trace de tous les téléchargements
jobs: dict[str, JobRecord] = {}


def create_job(raw_text: str) -> JobRecord:
    cleanup_expired_jobs()
    url = extract_url(raw_text)
    if not url:
        raise ValueError("Aucune URL valide trouvée.")

    job_id = uuid.uuid4().hex
    record = JobRecord(job_id=job_id, url=url, platform=detect_platform(url))
    jobs[job_id] = record
    return record


def cleanup_job_files(job_id: str) -> None:
    job_dir = BASE_TEMP_DIR / job_id
    if job_dir.exists():
        shutil.rmtree(job_dir, ignore_errors=True)
    job = jobs.get(job_id)
    if job:
        job.file_path = None

def cleanup_expired_jobs(max_age_seconds: int = 900) -> None:
    now = time.time()
    expired = [
        jid
        for jid, rec in jobs.items()
        if (rec.status in ("ready", "error") and (now - rec.created_at) > max_age_seconds)
        or (now - rec.created_at) > max_age_seconds * 4
    ]
    for jid in expired:
        cleanup_job_files(jid)
        jobs.pop(jid, None)


BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_PREVIEW_UAS = (
    "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
    "Discordbot/2.0; +https://discordapp.com",
    BROWSER_UA,
)

_META_VIDEO_PATTERNS = [
    re.compile(r'<meta[^>]+property=["\']og:video(?::secure_url)?["\'][^>]+content=["\']([^"\']+)["\']', re.I),
    re.compile(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:video(?::secure_url)?["\']', re.I),
    re.compile(r'"playable_url_quality_hd"\s*:\s*"(https?://[^"]+)"', re.I),
    re.compile(r'"playable_url"\s*:\s*"(https?://[^"]+)"', re.I),
    re.compile(r'"playback_url"\s*:\s*"(https?://[^"]+)"', re.I),
    re.compile(r'"contentUrl"\s*:\s*"(https?://[^"]+)"', re.I),
    re.compile(r'"video_versions"\s*:\s*\[\s*\{[^}]*?"url"\s*:\s*"(https?://[^"]+)"', re.I),
    re.compile(r'"video_url"\s*:\s*"(https?://[^"]+)"', re.I),
    re.compile(r'<video[^>]+src=["\'](https?://[^"\']+)["\']', re.I),
    re.compile(r'(https?://[^"\'\s<>]+?\.mp4(?:\?[^"\'\s<>]*)?)', re.I),
]


def _normalize_embedded_html(raw_html: str) -> str:
    return (
        html.unescape(raw_html)
        .replace(r"\/", "/")
        .replace(r"\u0026", "&")
        .replace(r"\u002F", "/")
        .replace(r"\u002f", "/")
        .replace(r"\u003D", "=")
        .replace(r"\u003d", "=")
    )


def _extract_fallback_video_url(page_url: str, cookies_path: Path | None) -> str | None:
    """Extrait l'URL vidéo directe depuis le HTML (secours pour Threads / Snapchat)."""
    handlers: list[urllib.request.BaseHandler] = []
    if cookies_path and cookies_path.is_file():
        jar = http.cookiejar.MozillaCookieJar(str(cookies_path))
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
            handlers.append(urllib.request.HTTPCookieProcessor(jar))
        except Exception:
            pass

    opener = urllib.request.build_opener(*handlers)
    candidate_urls = [page_url]
    if "threads.net" in page_url:
        candidate_urls.append(page_url.replace("threads.net", "threads.com", 1))
    elif "threads.com" in page_url:
        candidate_urls.append(page_url.replace("threads.com", "threads.net", 1))

    for target_url in candidate_urls:
        for ua in _PREVIEW_UAS:
            req = urllib.request.Request(
                target_url,
                headers={
                    "User-Agent": ua,
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                    "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
                },
            )
            try:
                with opener.open(req, timeout=20) as resp:
                    raw_html = resp.read().decode("utf-8", errors="ignore")
            except Exception:
                continue

            normalized = _normalize_embedded_html(raw_html)
            for pattern in _META_VIDEO_PATTERNS:
                match = pattern.search(normalized)
                if match:
                    candidate = match.group(1).strip()
                    if candidate.startswith("http"):
                        return candidate
    return None


def _extract_x_fallback_video_url(page_url: str) -> tuple[str, str | None] | None:
    """Extrait l'URL vidéo directe d'un tweet via api.fxtwitter.com / api.vxtwitter.com."""
    match = re.search(r"/status/(\d+)", page_url)
    if not match:
        return None
    tweet_id = match.group(1)

    for api_url in (
        f"https://api.fxtwitter.com/i/status/{tweet_id}",
        f"https://api.vxtwitter.com/i/status/{tweet_id}",
    ):
        try:
            req = urllib.request.Request(api_url, headers={"User-Agent": BROWSER_UA})
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        except Exception:
            continue

        # Format FxTwitter (tweet + éventuel tweet cité)
        tweet = data.get("tweet")
        if isinstance(tweet, dict):
            title = (tweet.get("text") or "").strip()[:80] or None
            for node in (tweet, tweet.get("quote")):
                if not isinstance(node, dict):
                    continue
                videos = (node.get("media") or {}).get("videos") or []
                if isinstance(videos, list) and videos:
                    url = videos[0].get("url")
                    if isinstance(url, str) and url.startswith("http"):
                        return url, title

        # Format VxTwitter
        media_ext = data.get("media_extended") or []
        if isinstance(media_ext, list):
            title = (data.get("text") or "").strip()[:80] or None
            for item in media_ext:
                if isinstance(item, dict) and item.get("type") in ("video", "gif"):
                    url = item.get("url")
                    if isinstance(url, str) and url.startswith("http"):
                        return url, title
    return None


def run_download(job_id: str) -> None:
    job = jobs.get(job_id)
    if not job:
        return

    job_dir = BASE_TEMP_DIR / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    job.status = "downloading"

    # Fonction appelée en direct par yt-dlp à chaque morceau téléchargé
    def on_progress(data: dict[str, Any]) -> None:
        if data.get("status") == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            downloaded = data.get("downloaded_bytes") or 0
            if total > 0:
                job.progress = min(95.0, (downloaded / total) * 95.0)
        elif data.get("status") == "finished":
            job.status = "merging"
            job.progress = 96.0

    ydl_opts: dict[str, Any] = {
        "format": "bv*+ba/b",                   # Meilleure vidéo + meilleur audio
        "merge_output_format": "mp4",           # Fusion FFmpeg en .mp4
        "remux_video": "mp4",
        "noplaylist": True,
        "retries": 5,
        "quiet": True,
        "no_warnings": True,
        "outtmpl": str(job_dir / "%(title).80B [%(id)s].%(ext)s"),
        "progress_hooks": [on_progress],
    }

    cookies_path = Path(__file__).resolve().parent / "cookies.txt"
    if cookies_path.is_file():
        ydl_opts["cookiefile"] = str(cookies_path)

    try:
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(job.url, download=True)
                if isinstance(info, dict):
                    job.title = info.get("title") or job.platform
        except Exception:
            fallback_title: str | None = None
            if job.platform == "X":
                x_result = _extract_x_fallback_video_url(job.url)
                if not x_result:
                    raise RuntimeError(
                        "Impossible d'extraire la vidéo depuis X "
                        "(post privé, sans vidéo ou bloqué)."
                    )
                fallback_url, fallback_title = x_result
            elif job.platform in ("Threads", "Snapchat", "Instagram", "Pinterest"):
                fallback_url = _extract_fallback_video_url(job.url, cookies_path)
                if not fallback_url:
                    raise RuntimeError(
                        f"Impossible d'extraire la vidéo depuis {job.platform} "
                        "(post privé, sans vidéo ou bloqué par la plateforme)."
                    )
            else:
                raise

            fallback_opts = {
                **ydl_opts,
                "outtmpl": str(job_dir / f"{job.platform} [{job_id[:8]}].%(ext)s"),
                "http_headers": {"User-Agent": BROWSER_UA, "Referer": job.url},
            }
            with yt_dlp.YoutubeDL(fallback_opts) as ydl:
                ydl.extract_info(fallback_url, download=True)
                job.title = fallback_title or f"{job.platform} video"

        files = [p for p in job_dir.iterdir() if p.is_file()]
        if not files:
            raise RuntimeError("Aucun fichier vidéo généré.")

        # Prend le .mp4 généré (ou le plus gros fichier)
        mp4s = [p for p in files if p.suffix.lower() == ".mp4"]
        output_file = max(mp4s or files, key=lambda p: p.stat().st_size)

        job.file_path = output_file
        job.filename = output_file.name
        job.download_token = secrets.token_urlsafe(24)
        job.progress = 100.0
        job.status = "ready"
    except Exception as exc:
        job.status = "error"
        job.error = str(exc)
        cleanup_job_files(job_id)