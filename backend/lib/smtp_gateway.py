"""HTTPS client for the external Gmail SMTP gateway.

Render calls this over HTTPS; the gateway opens the outbound Gmail SMTP socket.
"""
import base64
import os

import requests

from lib.google_gmail import decrypt_sender_password

TIMEOUT = 25


def _config() -> tuple[str, str]:
    base = os.environ.get("SMTP_GATEWAY_URL", "").strip().rstrip("/")
    token = os.environ.get("SMTP_GATEWAY_TOKEN", "").strip()
    if not base or not token:
        raise RuntimeError("Gmail SMTP gateway is not configured (SMTP_GATEWAY_URL / SMTP_GATEWAY_TOKEN)")
    return base, token


def _password(sender: dict) -> str:
    if sender.get("smtp_pass_enc"):
        return decrypt_sender_password(sender["smtp_pass_enc"])
    return str(sender.get("smtp_pass") or "")


def _post(path: str, payload: dict) -> dict:
    base, token = _config()
    try:
        response = requests.post(
            base + path,
            json=payload,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
            timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise RuntimeError("Could not reach the Gmail SMTP gateway over HTTPS") from exc
    try:
        data = response.json()
    except ValueError:
        data = {}
    if response.status_code >= 400 or not data.get("ok"):
        message = str(data.get("error") or f"SMTP gateway returned HTTP {response.status_code}")
        raise RuntimeError(message[:300])
    return data


def test_connection(sender: dict) -> dict:
    email = str(sender.get("smtp_user") or sender.get("email") or "").strip().lower()
    password = _password(sender)
    if not email or not password:
        raise RuntimeError("Gmail address and App Password are required for SMTP")
    return _post("/v1/test", {"email": email, "app_password": password})


def send_message(sender: dict, recipient: str, message) -> str:
    email = str(sender.get("smtp_user") or sender.get("email") or "").strip().lower()
    password = _password(sender)
    if not email or not password:
        raise RuntimeError("Gmail address and App Password are required for SMTP")
    message_id = str(message.get("Message-ID") or "").strip()
    raw = message.as_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    payload = {
        "email": email,
        "app_password": password,
        "to": recipient,
        "raw_message_b64": base64.b64encode(raw).decode("ascii"),
        "message_id": message_id,
    }
    result = _post("/v1/send", payload)
    if not result.get("accepted"):
        raise RuntimeError("SMTP gateway did not confirm message acceptance")
    return message_id
