"""Email verification via the user's connected NeverBounce/ZeroBounce key.

Opt-in only: callers decide. Provider failures return "unknown" — an outage
must never silently drop a whole import. No key is ever logged.
"""
from __future__ import annotations

import os

import httpx
from cryptography.fernet import Fernet, InvalidToken

from lib.db import db

PROVIDERS = ("neverbounce", "zerobounce")


def parse_neverbounce(data: dict) -> str:
    result = str(data.get("result") or "").lower()
    if result == "valid":
        return "valid"
    if result in ("invalid", "disposable"):
        return "invalid"
    if result in ("catchall", "unknown"):
        return "risky"
    return "unknown"


def parse_zerobounce(data: dict) -> str:
    status = str(data.get("status") or "").lower()
    if status == "valid":
        return "valid"
    if status in ("invalid", "spamtrap", "abuse", "do_not_mail"):
        return "invalid"
    if status in ("catch-all", "unknown", "antispam_system"):
        return "risky"
    return "unknown"


async def _connected_key(user_id: str, provider: str) -> str | None:
    doc = await db.integrations.find_one({"user_id": user_id, "provider": provider})
    if not doc or not doc.get("encrypted_api_key"):
        return None
    key = os.environ.get("INTEGRATION_ENCRYPTION_KEY", "")
    if not key:
        return None
    try:
        return Fernet(key.encode()).decrypt(doc["encrypted_api_key"].encode()).decode()
    except (InvalidToken, ValueError):
        return None


async def verify_emails(user_id: str, emails: list[str], provider: str | None = None,
                        client_factory=None) -> dict[str, str] | None:
    """Return {email: valid|invalid|risky|unknown}, or None if no provider key.

    client_factory is injectable for tests (returns an httpx.AsyncClient-like).
    """
    chosen = None
    api_key = None
    for candidate in ([provider] if provider else list(PROVIDERS)):
        if candidate not in PROVIDERS:
            continue
        api_key = await _connected_key(user_id, candidate)
        if api_key:
            chosen = candidate
            break
    if not chosen:
        return None
    results: dict[str, str] = {}
    factory = client_factory or (lambda: httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0)))
    async with factory() as client:
        for email in emails:
            try:
                if chosen == "neverbounce":
                    resp = await client.get("https://api.neverbounce.com/v4.2/single/check",
                                            params={"key": api_key, "email": email})
                    results[email] = parse_neverbounce(resp.json()) if resp.status_code == 200 else "unknown"
                else:
                    resp = await client.get("https://api.zerobounce.net/v2/validate",
                                            params={"api_key": api_key, "email": email})
                    results[email] = parse_zerobounce(resp.json()) if resp.status_code == 200 else "unknown"
            except Exception:  # noqa: BLE001 - provider outage != invalid list
                results[email] = "unknown"
    return results
