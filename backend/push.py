import base64
import json
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from pywebpush import WebPushException, webpush

logger = logging.getLogger("down.push")

DEFAULT_VAPID_SUBJECT = "mailto:down@localhost"


def _read_keys_file(path: Path) -> tuple[str, str] | None:
    try:
        if not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            pub = str(data.get("public_key") or "").strip()
            priv = str(data.get("private_key") or "").strip()
            if pub and priv:
                return pub, priv
    except (OSError, ValueError, TypeError):
        return None
    return None


def _write_keys_file(path: Path, public_key: str, private_key: str) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"public_key": public_key, "private_key": private_key},
            indent=2,
        )
        path.write_text(payload, encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return True
    except OSError:
        return False


def _generate_vapid_keys() -> tuple[str, str]:
    private_key_obj = ec.generate_private_key(ec.SECP256R1())
    public_raw = private_key_obj.public_key().public_bytes(
        encoding=serialization.Encoding.X962,
        format=serialization.PublicFormat.UncompressedPoint,
    )
    public_key_b64 = base64.urlsafe_b64encode(public_raw).rstrip(b"=").decode("ascii")
    private_key_pem = (
        private_key_obj.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        .decode("ascii")
        .strip()
    )
    return public_key_b64, private_key_pem


def get_vapid_keys() -> tuple[str, str, str]:
    """Retourne (public_key_b64, private_key_pem, subject) depuis env, fichier ou génération."""
    subject = os.getenv("VAPID_SUBJECT", "").strip() or DEFAULT_VAPID_SUBJECT

    env_pub = os.getenv("VAPID_PUBLIC_KEY", "").strip()
    env_priv = os.getenv("VAPID_PRIVATE_KEY", "").strip()
    if env_pub and env_priv:
        return env_pub, env_priv.replace("\\n", "\n"), subject

    env_file = os.getenv("VAPID_KEYS_FILE", "").strip()
    primary_path = Path(env_file) if env_file else Path(__file__).resolve().parent / ".vapid_keys.json"
    fallback_path = Path(tempfile.gettempdir()) / "down-vapid-keys.json"

    for candidate in (primary_path, fallback_path):
        loaded = _read_keys_file(candidate)
        if loaded:
            return loaded[0], loaded[1], subject

    public_key_b64, private_key_pem = _generate_vapid_keys()
    if not _write_keys_file(primary_path, public_key_b64, private_key_pem):
        _write_keys_file(fallback_path, public_key_b64, private_key_pem)

    return public_key_b64, private_key_pem, subject


def send_job_push(subscription: dict[str, Any], payload: dict[str, Any]) -> None:
    """Envoie une notification Web Push sans jamais propager d'exception au job."""
    try:
        _, private_key, subject = get_vapid_keys()
        webpush(
            subscription_info=subscription,
            data=json.dumps(payload),
            vapid_private_key=private_key,
            vapid_claims={"sub": subject},
            timeout=10,
        )
    except WebPushException as exc:
        logger.warning("push_webpush_error error=%s", exc)
    except Exception as exc:
        logger.warning("push_send_error error=%s", exc)
