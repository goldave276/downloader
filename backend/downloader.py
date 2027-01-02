
import html
import http.cookiejar
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
import urllib.error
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


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith(f".{d}") for d in domains)


def detect_platform(url: str) -> str:
    """Détecte le réseau social à partir du nom de domaine."""
    host = (urllib.parse.urlparse(url).hostname or "").strip().lower()
    if _host_matches(host, ("instagram.com", "instagr.am")):
        return "Instagram"
    if _host_matches(host, ("tiktok.com", "tiktokv.com")):
        return "TikTok"
    if _host_matches(host, ("snapchat.com",)):
        return "Snapchat"
    if _host_matches(host, ("x.com", "twitter.com", "t.co", "fxtwitter.com", "vxtwitter.com", "fixupx.com", "fixvx.com")):
        return "X"
    if _host_matches(host, ("threads.net", "threads.com")):
        return "Threads"
    if host == "pin.it" or re.search(r"(?:^|\.)pinterest\.[a-z.]+$", host):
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
    push_subscription: dict[str, Any] | None = None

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


def create_job(raw_text: str, push_subscription: dict[str, Any] | None = None) -> JobRecord:
    cleanup_expired_jobs()
    url = extract_url(raw_text)
    if not url:
        raise ValueError("Aucune URL valide trouvée.")

    job_id = uuid.uuid4().hex
    record = JobRecord(
        job_id=job_id,
        url=url,
        platform=detect_platform(url),
        push_subscription=push_subscription,
    )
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

# User-Agent applicatif dédié : api.vxtwitter.com bloque les UA Chrome via Cloudflare (403)
X_API_UA = "Down/1.0"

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
    re.compile(r'"video_versions"\s*:\s*\[\s*\{[^}]*?"url"\s*:\s*"(https?://[^"]+)"', re.I),
    re.compile(r'"video_url"\s*:\s*"(https?://[^"]+)"', re.I),
    re.compile(r'"contentUrl"\s*:\s*"(https?://[^"]+)"', re.I),
    re.compile(r'<video[^>]+src=["\'](https?://[^"\']+)["\']', re.I),
    re.compile(r'(https?://[^"\'\s<>]+?\.mp4(?:\?[^"\'\s<>]*)?)', re.I),
]

_NON_VIDEO_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".svg", ".avif", ".ico", ".bmp", ".css", ".js")
_VIDEO_EXTENSIONS = (".mp4", ".m3u8", ".webm", ".mov", ".m4v")
_NOISE_MP4_HINTS = ("/static/", "promo-banner", "placeholder", "favicon", "sprite")


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        _validate_public_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _needs_redirect_resolution(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    host = (parsed.hostname or "").strip().lower()
    path = (parsed.path or "").lower()
    if _host_matches(host, ("vm.tiktok.com", "vt.tiktok.com", "instagr.am", "pin.it", "t.co")):
        return True
    if _host_matches(host, ("tiktok.com",)) and path.startswith("/t/"):
        return True
    if _host_matches(host, ("instagram.com",)) and path.startswith("/share/"):
        return True
    if _host_matches(host, ("snapchat.com",)) and path.startswith("/t/"):
        return True
    return False


def _resolve_redirects(url: str) -> str:
    """Suit les redirections des liens courts/de partage avec contrôle anti-SSRF à chaque saut."""
    parsed = urllib.parse.urlparse(url)
    is_ig_share = _host_matches((parsed.hostname or "").lower(), ("instagram.com",)) and (parsed.path or "").lower().startswith("/share/")
    ua = "curl/7.88.1" if is_ig_share else BROWSER_UA
    opener = urllib.request.build_opener(_SafeRedirectHandler())
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
        },
    )
    try:
        with opener.open(req, timeout=10) as resp:
            final_url = resp.geturl()
            if final_url and final_url.startswith(("http://", "https://")):
                return _validate_public_url(final_url)
    except ValueError:
        raise
    except Exception:
        pass
    return url


def _normalize_platform_url(url: str, platform: str) -> tuple[str, str]:
    """Résout les liens de partage et normalise les variantes non reconnues par yt-dlp."""
    normalized = url
    if _needs_redirect_resolution(normalized):
        normalized = _resolve_redirects(normalized)
        platform = detect_platform(normalized)

    parsed = urllib.parse.urlparse(normalized)
    host = (parsed.hostname or "").strip().lower()
    path = parsed.path or ""

    # Instagram : instagr.am -> www.instagram.com
    if platform == "Instagram" and _host_matches(host, ("instagr.am",)):
        normalized = urllib.parse.urlunparse(parsed._replace(netloc="www.instagram.com"))
    # TikTok : m.tiktok.com/v/<id>.html -> https://www.tiktok.com/@i/video/<id>
    elif platform == "TikTok" and _host_matches(host, ("tiktok.com",)):
        m = re.match(r"^/v/(\d+)(?:\.html)?/?$", path, re.I)
        if m:
            normalized = f"https://www.tiktok.com/@i/video/{m.group(1)}"
    # Snapchat : /@user/spotlight/<id> -> /spotlight/<id> (attendu par SnapchatSpotlightIE)
    elif platform == "Snapchat" and _host_matches(host, ("snapchat.com",)):
        m = re.match(r"^/@[^/]+/spotlight/(\w+)", path, re.I)
        if m:
            normalized = f"https://www.snapchat.com/spotlight/{m.group(1)}"
    # X : domaines proxy/mobiles -> x.com (attendu par TwitterIE)
    elif platform == "X" and _host_matches(
        host, ("fxtwitter.com", "vxtwitter.com", "fixupx.com", "fixvx.com", "mobile.twitter.com")
    ):
        normalized = urllib.parse.urlunparse(parsed._replace(netloc="x.com"))

    return normalized, platform


def _check_unsupported_media_url(url: str, platform: str, has_cookies: bool) -> None:
    """Échoue tôt avec un message français clair pour les formats non vidéo ou protégés."""
    path = (urllib.parse.urlparse(url).path or "").lower()
    if platform == "TikTok":
        if re.search(r"/@[^/]+/live/?$|^/share/live/\d+", path):
            raise RuntimeError("Les directs TikTok ne sont pas pris en charge.")
        if path.startswith("/music/"):
            raise RuntimeError("Ce lien TikTok pointe vers un son, pas une vidéo.")
    elif platform == "Instagram":
        if path.startswith("/stories/") and not has_cookies:
            raise RuntimeError(
                "Les Stories Instagram nécessitent un fichier cookies.txt sur le serveur."
            )
        if path.startswith("/reels/audio/"):
            raise RuntimeError("Ce lien Instagram pointe vers un audio, pas une vidéo.")
    elif platform == "X":
        if path.startswith("/i/spaces/"):
            raise RuntimeError("Les Espaces audio X ne sont pas pris en charge.")


def _is_likely_video_url(candidate: str, pattern_index: int) -> bool:
    """Écarte les images (ex: contentUrl .jpg Pinterest) et les URL MP4 parasites."""
    lower = candidate.lower()
    parsed = urllib.parse.urlparse(candidate)
    path_lower = (parsed.path or "").lower()
    if any(path_lower.endswith(ext) for ext in _NON_VIDEO_EXTENSIONS):
        return False
    # Pour contentUrl (index 7), exiger une extension vidéo ou un sous-domaine vidéo explicite
    if pattern_index == 7:
        has_vid_ext = any(ext in path_lower for ext in _VIDEO_EXTENSIONS)
        has_vid_host = any(tok in (parsed.hostname or "").lower() for tok in ("video", "vod", "v1.", "v.pinimg"))
        if not (has_vid_ext or has_vid_host):
            return False
    # Pour le pattern .mp4 générique (dernier), ignorer les bannières/assets statiques
    if pattern_index == len(_META_VIDEO_PATTERNS) - 1 and any(h in lower for h in _NOISE_MP4_HINTS):
        return False
    try:
        _validate_public_url(candidate)
    except ValueError:
        return False
    return True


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


def _extract_best_video_version(normalized_html: str) -> str | None:
    """Choisit la vidéo de plus haute résolution dans les tableaux JSON video_versions (Meta/IG/Threads)."""
    best_url: str | None = None
    best_area = -1
    for block in re.finditer(r'"video_versions"\s*:\s*\[([^\]]+)\]', normalized_html, re.I):
        for obj in re.finditer(r'\{([^{}]+)\}', block.group(1)):
            chunk = obj.group(1)
            url_match = re.search(r'"url"\s*:\s*"(https?://[^"]+)"', chunk, re.I)
            if not url_match:
                continue
            candidate = url_match.group(1).strip()
            if not _is_likely_video_url(candidate, 0):
                continue
            w_match = re.search(r'"width"\s*:\s*(\d+)', chunk)
            h_match = re.search(r'"height"\s*:\s*(\d+)', chunk)
            area = int(w_match.group(1)) * int(h_match.group(1)) if (w_match and h_match) else 0
            if area > best_area:
                best_area = area
                best_url = candidate
    return best_url


def _is_watermarked_or_unplayable(fmt: dict[str, Any]) -> bool:
    note = str(fmt.get("format_note") or "").lower()
    vcodec = str(fmt.get("vcodec") or "").lower()
    fmt_id = str(fmt.get("format_id") or "").lower()
    return (
        "watermark" in note
        or "watermark" in fmt_id
        or "unplayable" in note
        or vcodec == "bytevc2"
    )


def _select_best_clean_format(ctx: dict[str, Any]) -> list[dict[str, Any]]:
    """Sélectionne la meilleure qualité sans filigrane et lisible (DASH ou progressif)."""
    all_formats = list(ctx.get("formats") or [])
    if not all_formats:
        return []

    def has_video(f: dict[str, Any]) -> bool:
        return f.get("vcodec") not in (None, "none")

    def has_audio(f: dict[str, Any]) -> bool:
        return f.get("acodec") not in (None, "none")

    def res_key(item: tuple[int, dict[str, Any]]) -> tuple[int, int, float, float, int]:
        idx, f = item
        w = int(f.get("width") or 0)
        h = int(f.get("height") or 0)
        return (w * h, int(f.get("preference") or 0), float(f.get("fps") or 0), float(f.get("tbr") or 0), idx)

    indexed = list(enumerate(all_formats))
    clean = [(i, f) for i, f in indexed if not _is_watermarked_or_unplayable(f)]
    pool = clean if any(has_video(f) for _, f in clean) else [
        (i, f) for i, f in indexed if "unplayable" not in str(f.get("format_note") or "").lower()
    ] or indexed

    progressive = [(i, f) for i, f in pool if has_video(f) and has_audio(f)]
    video_only = [(i, f) for i, f in pool if has_video(f) and not has_audio(f)]
    audio_only = [(i, f) for i, f in pool if has_audio(f) and not has_video(f)]

    # yt-dlp passe les formats triés du moins bon au meilleur selon format_sort :
    # l'index sert à départager les égalités en faveur du meilleur format (ex: H.264 > VP9).
    best_prog = max(progressive, key=res_key) if progressive else None
    best_v = max(video_only, key=res_key) if video_only else None
    best_a = audio_only[-1][1] if audio_only else None

    if best_v and best_a:
        if not best_prog or res_key(best_v)[:4] > res_key(best_prog)[:4]:
            v_fmt = best_v[1]
            return [{
                "format_id": f"{v_fmt['format_id']}+{best_a['format_id']}",
                "ext": v_fmt.get("ext") or "mp4",
                "requested_formats": [v_fmt, best_a],
                "protocol": f"{v_fmt.get('protocol', '')}+{best_a.get('protocol', '')}",
            }]
    if best_prog:
        return [best_prog[1]]
    if best_v:
        return [best_v[1]]
    if best_a:
        return [best_a]
    return [pool[-1][1]]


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
            best_version = _extract_best_video_version(normalized)
            if best_version:
                return best_version
            for idx, pattern in enumerate(_META_VIDEO_PATTERNS):
                for match in pattern.finditer(normalized):
                    candidate = match.group(1).strip()
                    if candidate.startswith(("http://", "https://")) and _is_likely_video_url(candidate, idx):
                        return candidate
    return None


def _download_direct_asset(
    asset_url: str,
    dest_dir: Path,
    base_name: str,
    referer: str,
    cookies_path: Path | None,
    fallback_ext: str = ".jpg",
) -> Path:
    """Télécharge un fichier média (image/audio) en streaming avec contrôle anti-SSRF."""
    _validate_public_url(asset_url)
    handlers: list[urllib.request.BaseHandler] = [_SafeRedirectHandler()]
    if cookies_path and cookies_path.is_file():
        jar = http.cookiejar.MozillaCookieJar(str(cookies_path))
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
            handlers.append(urllib.request.HTTPCookieProcessor(jar))
        except Exception:
            pass

    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(
        asset_url,
        headers={"User-Agent": BROWSER_UA, "Referer": referer},
    )
    with opener.open(req, timeout=25) as resp:
        ctype = (resp.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        ext_map = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/webp": ".webp",
            "audio/mp4": ".m4a",
            "audio/mpeg": ".mp3",
            "audio/ogg": ".ogg",
            "video/mp4": ".mp4",
        }
        ext = ext_map.get(ctype)
        if not ext:
            path_ext = Path(urllib.parse.urlparse(asset_url).path).suffix.lower()
            ext = path_ext if path_ext in (".jpg", ".jpeg", ".png", ".webp", ".m4a", ".mp3", ".mp4") else fallback_ext
        out_path = dest_dir / f"{base_name}{ext}"
        with out_path.open("wb") as fh:
            shutil.copyfileobj(resp, fh)
    if not out_path.is_file() or out_path.stat().st_size == 0:
        raise RuntimeError("Fichier média téléchargé vide.")
    return out_path


def _mux_image_audio_to_mp4(image_path: Path, audio_path: Path, output_path: Path) -> None:
    """Mux une image fixe et une piste audio en vidéo MP4 compatible H.264/AAC."""
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loop",
            "1",
            "-framerate",
            "1",
            "-i",
            str(image_path),
            "-i",
            str(audio_path),
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "stillimage",
            "-threads",
            "1",
            "-vf",
            "scale='min(1080,iw)':-2:flags=fast_bilinear,format=yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-shortest",
            "-movflags",
            "+faststart",
            str(output_path),
        ],
        timeout=60,
        check=True,
        capture_output=True,
    )


_IG_MOBILE_HEADERS = {
    "x-ig-app-locale": "en_US",
    "x-ig-device-locale": "en_US",
    "x-ig-mapped-locale": "en_US",
    "User-Agent": "Instagram 275.0.0.27.98 Android (33/13; 280dpi; 720x1423; Xiaomi; Redmi 7; onclite; qcom; en_US; 458229237)",
    "Accept-Language": "en-US",
    "x-fb-http-engine": "Liger",
    "x-fb-client-ip": "True",
    "x-fb-server-cluster": "True",
}


def _extract_instagram_shortcode(page_url: str) -> str | None:
    path = urllib.parse.urlparse(page_url).path
    match = re.search(r"/(?:p|reel|reels|tv)/([^/?#]+)", path)
    return match.group(1) if match else None


def _extract_audio_url_from_json(node: Any) -> str | None:
    """Recherche récursive d'une URL audio progressive dans un payload JSON Instagram."""
    if isinstance(node, dict):
        for key in ("fast_start_progressive_download_url", "progressive_download_url"):
            val = node.get(key)
            if isinstance(val, str) and val.startswith("http"):
                try:
                    return _validate_public_url(val)
                except ValueError:
                    pass
        for val in node.values():
            found = _extract_audio_url_from_json(val)
            if found:
                return found
    elif isinstance(node, list):
        for item in node:
            found = _extract_audio_url_from_json(item)
            if found:
                return found
    return None


def _extract_image_url_from_ig_item(item: dict[str, Any]) -> str | None:
    """Extrait l'URL image HD depuis un item Mobile API (image_versions2 ou carousel_media)."""
    candidates = item.get("image_versions2", {}).get("candidates")
    if isinstance(candidates, list) and candidates:
        url = candidates[0].get("url")
        if isinstance(url, str):
            try:
                return _validate_public_url(url)
            except ValueError:
                pass
    carousel = item.get("carousel_media")
    if isinstance(carousel, list) and carousel and isinstance(carousel[0], dict):
        return _extract_image_url_from_ig_item(carousel[0])
    return None


def _extract_instagram_mobile_api(
    shortcode: str,
    opener: urllib.request.OpenerDirector,
) -> tuple[str | None, str | None, str | None]:
    """Cascade Cobalt Tier 1 : oembed -> media_id -> /api/v1/media/{id}/info/."""
    oembed_url = f"https://i.instagram.com/api/v1/oembed/?url={urllib.parse.quote(f'https://www.instagram.com/p/{shortcode}/', safe='')}"
    try:
        req = urllib.request.Request(oembed_url, headers=_IG_MOBILE_HEADERS)
        with opener.open(req, timeout=12) as resp:
            oembed_data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except Exception:
        return None, None, None

    media_id = oembed_data.get("media_id")
    if not media_id:
        return None, None, None

    info_url = f"https://i.instagram.com/api/v1/media/{urllib.parse.quote(str(media_id), safe='')}/info/"
    try:
        req = urllib.request.Request(info_url, headers=_IG_MOBILE_HEADERS)
        with opener.open(req, timeout=12) as resp:
            info_data = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except Exception:
        return None, None, None

    items = info_data.get("items")
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        return None, None, None

    item = items[0]
    image_url = _extract_image_url_from_ig_item(item)
    audio_url = _extract_audio_url_from_json(item)
    caption = item.get("caption")
    title = caption.get("text")[:80] if isinstance(caption, dict) and isinstance(caption.get("text"), str) else None
    return image_url, audio_url, title


def _extract_instagram_graphql(
    shortcode: str,
    opener: urllib.request.OpenerDirector,
) -> tuple[str | None, str | None, str | None]:
    """Cascade Cobalt Tier 2 : PolarisPostActionLoadPostQueryQuery via GraphQL."""
    post_url = f"https://www.instagram.com/p/{shortcode}/"
    try:
        req = urllib.request.Request(
            post_url,
            headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-GB,en;q=0.9",
            },
        )
        with opener.open(req, timeout=15) as resp:
            page_html = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return None, None, None

    lsd_match = re.search(r'\["LSD",.*?,(\{.*?\}),\d+\]', page_html)
    csrf_match = re.search(r'\["InstagramSecurityConfig",.*?,(\{.*?\}),\d+\]', page_html)
    lsd_token = secrets.token_urlsafe(8)
    csrf_token = ""
    if lsd_match:
        try:
            lsd_token = json.loads(lsd_match.group(1)).get("token") or lsd_token
        except Exception:
            pass
    if csrf_match:
        try:
            csrf_token = json.loads(csrf_match.group(1)).get("csrf_token") or ""
        except Exception:
            pass

    gql_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Content-Type": "application/x-www-form-urlencoded",
        "X-IG-App-ID": "936619743392459",
        "X-FB-LSD": lsd_token,
        "X-FB-Friendly-Name": "PolarisPostActionLoadPostQueryQuery",
        "X-ASBD-ID": "129477",
    }
    if csrf_token:
        gql_headers["X-CSRFToken"] = csrf_token

    body = urllib.parse.urlencode(
        {
            "__d": "www",
            "__a": "1",
            "__user": "0",
            "lsd": lsd_token,
            "fb_api_caller_class": "RelayModern",
            "fb_api_req_friendly_name": "PolarisPostActionLoadPostQueryQuery",
            "variables": json.dumps(
                {
                    "shortcode": shortcode,
                    "fetch_tagged_user_count": None,
                    "hoisted_comment_id": None,
                    "hoisted_reply_id": None,
                }
            ),
            "server_timestamps": "true",
            "doc_id": "8845758582119845",
        }
    ).encode("utf-8")

    try:
        req = urllib.request.Request("https://www.instagram.com/graphql/query", data=body, headers=gql_headers)
        with opener.open(req, timeout=15) as resp:
            gql_json = json.loads(resp.read().decode("utf-8", errors="ignore"))
    except Exception:
        return None, None, None

    data = gql_json.get("data") if isinstance(gql_json, dict) else None
    if not isinstance(data, dict):
        return None, None, None

    media = data.get("xdt_shortcode_media") or data.get("shortcode_media")
    if not isinstance(media, dict):
        return None, None, None

    image_url: str | None = None
    display_url = media.get("display_url")
    if isinstance(display_url, str):
        try:
            image_url = _validate_public_url(display_url)
        except ValueError:
            image_url = None
    if not image_url:
        edges = media.get("edge_sidecar_to_children", {}).get("edges")
        if isinstance(edges, list) and edges and isinstance(edges[0], dict):
            node_url = edges[0].get("node", {}).get("display_url")
            if isinstance(node_url, str):
                try:
                    image_url = _validate_public_url(node_url)
                except ValueError:
                    pass

    audio_url = _extract_audio_url_from_json(media)
    return image_url, audio_url, None


def _extract_instagram_media_fallback(
    page_url: str,
    cookies_path: Path | None,
) -> tuple[str | None, str | None, str | None]:
    """Extrait l'image et l'audio d'un post Instagram (Mobile API -> GraphQL -> HTML fallback)."""
    handlers: list[urllib.request.BaseHandler] = [_SafeRedirectHandler()]
    if cookies_path and cookies_path.is_file():
        jar = http.cookiejar.MozillaCookieJar(str(cookies_path))
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
            handlers.append(urllib.request.HTTPCookieProcessor(jar))
        except Exception:
            pass

    opener = urllib.request.build_opener(*handlers)
    image_url: str | None = None
    audio_url: str | None = None
    title: str | None = None

    shortcode = _extract_instagram_shortcode(page_url)
    if shortcode:
        m_img, m_aud, m_title = _extract_instagram_mobile_api(shortcode, opener)
        image_url = image_url or m_img
        audio_url = audio_url or m_aud
        title = title or m_title

        if not (image_url and audio_url):
            g_img, g_aud, g_title = _extract_instagram_graphql(shortcode, opener)
            image_url = image_url or g_img
            audio_url = audio_url or g_aud
            title = title or g_title

    if image_url and audio_url:
        return image_url, audio_url, title

    for ua in _PREVIEW_UAS:
        req = urllib.request.Request(
            page_url,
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
        if not title:
            t_match = re.search(
                r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']',
                normalized,
                re.I,
            ) or re.search(
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']',
                normalized,
                re.I,
            )
            if t_match:
                title = html.unescape(t_match.group(1)).strip()[:80] or None

        if not image_url:
            img_match = re.search(
                r'<meta[^>]+property=["\']og:image(?::secure_url)?["\'][^>]+content=["\']([^"\']+)["\']',
                normalized,
                re.I,
            ) or re.search(
                r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image(?::secure_url)?["\']',
                normalized,
                re.I,
            )
            if img_match:
                candidate = img_match.group(1).strip()
                lower_cand = candidate.lower()
                if "static.cdninstagram.com" not in lower_cand and "/rsrc.php/" not in lower_cand:
                    try:
                        image_url = _validate_public_url(candidate)
                    except ValueError:
                        image_url = None

        if not audio_url:
            aud_match = re.search(
                r'"progressive_download_url"\s*:\s*"(https?://[^"]+)"',
                normalized,
                re.I,
            ) or re.search(
                r'(https?://[^"\'\s<>]+?\.(?:m4a|mp3)(?:\?[^"\'\s<>]*)?)',
                normalized,
                re.I,
            )
            if aud_match:
                candidate = aud_match.group(1).strip()
                try:
                    audio_url = _validate_public_url(candidate)
                except ValueError:
                    audio_url = None

        if image_url and audio_url:
            break

    return image_url, audio_url, title


def _pick_fx_video_url(node: dict[str, Any], index: int = 0) -> str | None:
    media = node.get("media")
    if not isinstance(media, dict):
        return None
    videos = media.get("videos")
    if not isinstance(videos, list) or not videos:
        all_media = media.get("all")
        if isinstance(all_media, list):
            videos = [m for m in all_media if isinstance(m, dict) and m.get("type") in ("video", "gif")]
        else:
            videos = []
    if not videos:
        return None
    ordered = [videos[index]] + [v for i, v in enumerate(videos) if i != index] if 0 <= index < len(videos) else videos
    for item in ordered:
        if not isinstance(item, dict):
            continue
        formats = item.get("formats")
        if isinstance(formats, list):
            mp4s = [
                f for f in formats
                if isinstance(f, dict)
                and isinstance(f.get("url"), str)
                and f["url"].startswith(("http://", "https://"))
                and (f.get("container") == "mp4" or "mp4" in str(f.get("content_type", "")))
            ]
            if mp4s:
                best = max(mp4s, key=lambda f: int(f.get("bitrate") or 0))
                return _validate_public_url(best["url"])
        url = item.get("url")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return _validate_public_url(url)
    return None


def _pick_vx_video_url(node: dict[str, Any], index: int = 0) -> str | None:
    media_ext = node.get("media_extended")
    if not isinstance(media_ext, list):
        return None
    videos = [item for item in media_ext if isinstance(item, dict) and item.get("type") in ("video", "gif")]
    if not videos:
        return None
    ordered = [videos[index]] + [v for i, v in enumerate(videos) if i != index] if 0 <= index < len(videos) else videos
    for item in ordered:
        url = item.get("url")
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return _validate_public_url(url)
    return None


def _extract_x_fallback_video_url(page_url: str) -> tuple[str, str | None]:
    """Extrait l'URL vidéo directe d'un tweet via api.fxtwitter.com / api.vxtwitter.com."""
    match = re.search(
        r"(?:x\.com|twitter\.com|fxtwitter\.com|vxtwitter\.com|fixupx\.com|fixvx\.com)/([^/]+)/status/(\d+)(?:/video/(\d+))?",
        page_url,
        re.I,
    )
    if match:
        screen_name, tweet_id = match.group(1), match.group(2)
        video_index = max(0, int(match.group(3)) - 1) if match.group(3) else 0
    else:
        id_match = re.search(r"/status/(\d+)(?:/video/(\d+))?", page_url)
        if not id_match:
            raise RuntimeError("Lien X incomplet (identifiant du post manquant).")
        screen_name, tweet_id = "i", id_match.group(1)
        video_index = max(0, int(id_match.group(2)) - 1) if id_match.group(2) else 0

    saw_tweet_without_video = False
    saw_not_found = False
    saw_blocked = False
    errors: list[str] = []

    api_candidates = (
        ("fxtwitter", f"https://api.fxtwitter.com/{urllib.parse.quote(screen_name)}/status/{tweet_id}"),
        ("vxtwitter", f"https://api.vxtwitter.com/{urllib.parse.quote(screen_name)}/status/{tweet_id}"),
    )
    for provider, api_url in api_candidates:
        try:
            req = urllib.request.Request(
                api_url,
                headers={"User-Agent": X_API_UA, "Accept": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                saw_not_found = True
            elif exc.code in (401, 403, 429):
                saw_blocked = True
            errors.append(f"{provider}: HTTP {exc.code}")
            continue
        except Exception as exc:
            errors.append(f"{provider}: {type(exc).__name__}")
            continue

        if not isinstance(data, dict):
            errors.append(f"{provider}: réponse invalide")
            continue

        # Format FxTwitter (tweet + éventuel tweet cité)
        if provider == "fxtwitter":
            tweet = data.get("tweet")
            if isinstance(tweet, dict):
                title = (tweet.get("text") or "").strip()[:80] or None
                for node in (tweet, tweet.get("quote")):
                    if not isinstance(node, dict):
                        continue
                    url = _pick_fx_video_url(node, video_index)
                    if url:
                        return url, title
                saw_tweet_without_video = True
            elif data.get("code") == 404:
                saw_not_found = True
            continue

        # Format VxTwitter (tweet + éventuel quote / retweet)
        if "media_extended" in data or "tweetID" in data:
            title = (data.get("text") or "").strip()[:80] or None
            for node in (data, data.get("qrt"), data.get("retweet")):
                if not isinstance(node, dict):
                    continue
                url = _pick_vx_video_url(node, video_index)
                if url:
                    return url, title
            saw_tweet_without_video = True

    # Tier 3 Cobalt : Twitter Syndication API (ne nécessite pas de token)
    try:
        syn_url = f"https://cdn.syndication.twimg.com/tweet-result?id={tweet_id}&token=42"
        syn_req = urllib.request.Request(
            syn_url,
            headers={"User-Agent": BROWSER_UA, "Accept": "application/json"},
        )
        with urllib.request.urlopen(syn_req, timeout=12) as resp:
            syn_data = json.loads(resp.read().decode("utf-8", errors="ignore"))
        if isinstance(syn_data, dict):
            title = (syn_data.get("text") or "").strip()[:80] or None
            media_details = syn_data.get("mediaDetails")
            if isinstance(media_details, list):
                for item in media_details:
                    if not isinstance(item, dict):
                        continue
                    variants = item.get("video_info", {}).get("variants")
                    if isinstance(variants, list):
                        mp4s = [
                            v for v in variants
                            if isinstance(v, dict)
                            and v.get("content_type") == "video/mp4"
                            and isinstance(v.get("url"), str)
                        ]
                        if mp4s:
                            best = max(mp4s, key=lambda v: int(v.get("bitrate") or 0))
                            return _validate_public_url(best["url"]), title
    except Exception:
        pass

    if saw_tweet_without_video:
        raise RuntimeError("Ce post X ne contient aucune vidéo téléchargeable.")
    if saw_not_found and not saw_blocked:
        raise RuntimeError("Post X introuvable, supprimé ou privé.")
    detail = f" ({', '.join(errors)})" if errors else ""
    raise RuntimeError(
        f"Impossible d'extraire la vidéo depuis X (post privé, sans vidéo ou bloqué){detail}."
    )


def _extract_tiktok_media_fallback(page_url: str) -> tuple[str | None, str | None, str | None]:
    """Extrait imagePost (photo) + music.playUrl depuis __UNIVERSAL_DATA_FOR_REHYDRATION__ (méthode Cobalt)."""
    m = re.search(r"/(?:video|photo)/(\d+)", page_url)
    target_url = f"https://www.tiktok.com/@i/video/{m.group(1)}" if m else page_url
    try:
        req = urllib.request.Request(
            target_url,
            headers={
                "User-Agent": BROWSER_UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_html = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return None, None, None

    script_match = re.search(
        r'<script[^>]+id=["\']__UNIVERSAL_DATA_FOR_REHYDRATION__["\'][^>]*>(.*?)</script>',
        raw_html,
        re.S,
    )
    if not script_match:
        return None, None, None

    try:
        payload = json.loads(script_match.group(1))
    except Exception:
        return None, None, None

    detail = (
        payload.get("__DEFAULT_SCOPE__", {})
        .get("webapp.video-detail", {})
        .get("itemInfo", {})
        .get("itemStruct")
    )
    if not isinstance(detail, dict):
        return None, None, None

    title = (detail.get("desc") or "").strip()[:80] or None
    image_url: str | None = None
    images = detail.get("imagePost", {}).get("images")
    if isinstance(images, list) and images and isinstance(images[0], dict):
        url_list = images[0].get("imageURL", {}).get("urlList")
        if isinstance(url_list, list) and url_list:
            preferred = next((u for u in url_list if isinstance(u, str) and ".jpeg" in u.lower()), url_list[0])
            if isinstance(preferred, str):
                try:
                    image_url = _validate_public_url(preferred)
                except ValueError:
                    image_url = None

    audio_url: str | None = None
    play_url = detail.get("music", {}).get("playUrl")
    if isinstance(play_url, str) and play_url.startswith("http"):
        try:
            audio_url = _validate_public_url(play_url)
        except ValueError:
            audio_url = None

    return image_url, audio_url, title


def _extract_pinterest_media_fallback(page_url: str) -> tuple[str | None, str | None, str | None]:
    """Extrait vidéo v1.pinimg.com ou image i.pinimg.com depuis un pin Pinterest (méthode Cobalt)."""
    try:
        req = urllib.request.Request(
            page_url,
            headers={"User-Agent": BROWSER_UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_html = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return None, None, None

    vid_match = re.search(r'"url"\s*:\s*"(https://v1\.pinimg\.com/videos/[^"]+)"', raw_html)
    if vid_match:
        try:
            return _validate_public_url(vid_match.group(1).replace("\\u002F", "/")), None, None
        except ValueError:
            pass

    img_matches = re.findall(r'(https://i\.pinimg\.com/[^\s"\'<>]+\.(?:jpg|jpeg|png|gif|webp))', raw_html, re.I)
    if img_matches:
        preferred = next((u for u in img_matches if "/originals/" in u), img_matches[0])
        try:
            return None, _validate_public_url(preferred), None
        except ValueError:
            pass
    return None, None, None


def _extract_snapchat_media_fallback(page_url: str) -> tuple[str | None, str | None, str | None]:
    """Extrait vidéo ou photo Snapchat depuis __NEXT_DATA__ (méthode Cobalt)."""
    try:
        req = urllib.request.Request(
            page_url,
            headers={"User-Agent": BROWSER_UA, "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_html = resp.read().decode("utf-8", errors="ignore")
    except Exception:
        return None, None, None

    script_match = re.search(
        r'<script[^>]+id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
        raw_html,
        re.S,
    )
    if not script_match:
        return None, None, None

    try:
        data = json.loads(script_match.group(1))
    except Exception:
        return None, None, None

    video_url: str | None = None
    image_url: str | None = None

    def _walk(node: Any) -> None:
        nonlocal video_url, image_url
        if isinstance(node, dict):
            snap_urls = node.get("snapUrls")
            if isinstance(snap_urls, dict):
                media_url = snap_urls.get("mediaUrl")
                if isinstance(media_url, str) and media_url.startswith("http"):
                    try:
                        validated = _validate_public_url(media_url)
                        if node.get("snapMediaType") == 0 and not image_url:
                            image_url = validated
                        elif not video_url:
                            video_url = validated
                    except ValueError:
                        pass
            for k in ("contentUrl", "videoUrl"):
                val = node.get(k)
                if isinstance(val, str) and val.startswith("http") and not video_url:
                    try:
                        video_url = _validate_public_url(val)
                    except ValueError:
                        pass
            for val in node.values():
                if video_url:
                    return
                _walk(val)
        elif isinstance(node, list):
            for item in node:
                if video_url:
                    return
                _walk(item)

    _walk(data)
    return video_url, image_url, None


def _finalize_direct_media(
    job: JobRecord,
    job_dir: Path,
    image_url: str | None,
    audio_url: str | None,
    title: str | None,
    cookies_path: Path | None,
) -> bool:
    """Télécharge image/audio directs et fusionne en MP4 si les deux sont présents."""
    if image_url and audio_url:
        img_path = _download_direct_asset(
            image_url, job_dir, f"{job.platform} [{job.job_id[:8]}]_img", job.url, cookies_path, fallback_ext=".jpg"
        )
        aud_path = _download_direct_asset(
            audio_url, job_dir, f"{job.platform} [{job.job_id[:8]}]_aud", job.url, cookies_path, fallback_ext=".m4a"
        )
        mp4_path = job_dir / f"{job.platform} [{job.job_id[:8]}].mp4"
        job.status = "merging"
        job.progress = 90.0
        try:
            _mux_image_audio_to_mp4(img_path, aud_path, mp4_path)
        finally:
            img_path.unlink(missing_ok=True)
            aud_path.unlink(missing_ok=True)
        job.title = title or job.platform
        job.file_path = mp4_path
        job.filename = mp4_path.name
        job.download_token = secrets.token_urlsafe(24)
        job.progress = 100.0
        job.status = "ready"
        return True

    if image_url:
        asset_path = _download_direct_asset(
            image_url, job_dir, f"{job.platform} [{job.job_id[:8]}]", job.url, cookies_path, fallback_ext=".jpg"
        )
        job.title = title or f"{job.platform} photo"
        job.file_path = asset_path
        job.filename = asset_path.name
        job.download_token = secrets.token_urlsafe(24)
        job.progress = 100.0
        job.status = "ready"
        return True

    if audio_url:
        asset_path = _download_direct_asset(
            audio_url, job_dir, f"{job.platform} [{job.job_id[:8]}]", job.url, cookies_path, fallback_ext=".m4a"
        )
        job.title = title or f"{job.platform} audio"
        job.file_path = asset_path
        job.filename = asset_path.name
        job.download_token = secrets.token_urlsafe(24)
        job.progress = 100.0
        job.status = "ready"
        return True

    return False


def _resolve_cookies_path() -> Path | None:
    """Résout cookies.txt via COOKIES_TXT_PATH, Secret File Render (/etc/secrets/cookies.txt), ou local."""
    env_path = os.getenv("COOKIES_TXT_PATH", "").strip()
    candidates = [
        Path(env_path) if env_path else None,
        Path("/etc/secrets/cookies.txt"),
        Path(__file__).resolve().parent / "cookies.txt",
    ]
    for candidate in candidates:
        if candidate and candidate.is_file():
            return candidate
    return None


def _is_login_or_age_error(message: str) -> bool:
    lower = message.lower()
    return any(
        token in lower
        for token in (
            "log in for access",
            "login required",
            "sign in to confirm",
            "not be comfortable for some audiences",
            "age-restricted",
            "use --cookies",
            "cookies-from-browser",
            "requested content is not available, rate-limit reached or login required",
        )
    )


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
        "format": _select_best_clean_format,    # Qualité max sans filigrane (exclut watermarked & bytevc2)
        "format_sort": ["res", "fps", "vcodec:h264", "acodec:aac"],  # Priorité H.264/AAC compatible Android à résolution égale
        "merge_output_format": "mp4",           # Fusion FFmpeg en .mp4
        "remux_video": "mp4",
        "noplaylist": True,
        "retries": 5,
        "quiet": True,
        "no_warnings": True,
        "outtmpl": str(job_dir / "%(title).80B [%(id)s].%(ext)s"),
        "progress_hooks": [on_progress],
    }

    cookies_path = _resolve_cookies_path()
    has_cookies = cookies_path is not None
    if cookies_path is not None:
        ydl_opts["cookiefile"] = str(cookies_path)

    try:
        job.url, job.platform = _normalize_platform_url(job.url, job.platform)
        _check_unsupported_media_url(job.url, job.platform, has_cookies)

        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(job.url, download=True)
                if isinstance(info, dict):
                    job.title = info.get("title") or job.platform
        except Exception as primary_exc:
            fallback_title: str | None = None
            if job.platform == "X":
                x_result = _extract_x_fallback_video_url(job.url)
                fallback_url, fallback_title = x_result
            elif job.platform in ("Threads", "Snapchat", "Instagram", "Pinterest"):
                fallback_url = _extract_fallback_video_url(job.url, cookies_path)
                if not fallback_url:
                    hint = ""
                    if _is_login_or_age_error(str(primary_exc)) and not has_cookies:
                        raise RuntimeError(
                            f"Cette vidéo {job.platform} est restreinte (âge, contenu sensible ou connexion requise) "
                            "et nécessite cookies.txt sur le serveur."
                        ) from primary_exc
                    if job.platform == "Instagram":
                        image_url, audio_url, ig_title = _extract_instagram_media_fallback(job.url, cookies_path)
                        if _finalize_direct_media(job, job_dir, image_url, audio_url, ig_title, cookies_path):
                            return
                    elif job.platform == "Pinterest":
                        pin_vid, pin_img, pin_title = _extract_pinterest_media_fallback(job.url)
                        if pin_vid:
                            fallback_url = pin_vid
                            fallback_title = pin_title
                        elif _finalize_direct_media(job, job_dir, pin_img, None, pin_title, cookies_path):
                            return
                    elif job.platform == "Snapchat":
                        snap_vid, snap_img, snap_title = _extract_snapchat_media_fallback(job.url)
                        if snap_vid:
                            fallback_url = snap_vid
                            fallback_title = snap_title
                        elif _finalize_direct_media(job, job_dir, snap_img, None, snap_title, cookies_path):
                            return

                    if not fallback_url:
                        if job.platform == "Instagram" and not has_cookies:
                            hint = " Ajoute cookies.txt si le compte ou le post demande une connexion."
                        raise RuntimeError(
                            f"Impossible d'extraire la vidéo depuis {job.platform} "
                            f"(post privé, sans vidéo ou bloqué par la plateforme).{hint}"
                        )
            elif job.platform == "TikTok":
                tt_img, tt_aud, tt_title = _extract_tiktok_media_fallback(job.url)
                if _finalize_direct_media(job, job_dir, tt_img, tt_aud, tt_title, cookies_path):
                    return
                msg = str(primary_exc)
                if _is_login_or_age_error(msg):
                    raise RuntimeError(
                        "Cette vidéo TikTok est restreinte (âge ou contenu sensible) et nécessite une connexion "
                        "(cookies.txt sur le serveur)."
                    ) from primary_exc
                if "403" in msg or "Forbidden" in msg or "blocked" in msg.lower():
                    raise RuntimeError(
                        "TikTok a bloqué la requête (403). Vérifie que curl_cffi est installé et que yt-dlp est à jour."
                    ) from primary_exc
                if "photo" in msg.lower() or "unsupported url" in msg.lower():
                    raise RuntimeError(
                        "Lien TikTok non pris en charge (carrousel photo, direct ou format privé)."
                    ) from primary_exc
                raise RuntimeError(
                    "Impossible d'extraire la vidéo depuis TikTok (vidéo privée, supprimée ou bloquée)."
                ) from primary_exc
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
            raise RuntimeError("Aucun fichier média généré.")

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