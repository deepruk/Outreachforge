import secrets
import string
import uuid
from datetime import datetime, timedelta, timezone

_UNSUB_TOKEN_ALPHABET = string.ascii_letters + string.digits  # base62
UNSUB_TOKEN_LENGTH = 10


def new_unsub_token() -> str:
    """Short unsubscribe token: 10 base62 chars from a CSPRNG (~59 bits).

    Stored on the message row and looked up server-side, so it is not
    derivable from the message/lead id and cannot be enumerated in
    practice (62**10 possibilities; a wrong guess gets the same 404
    'link expired' page as a dead link, leaking nothing). Short enough
    to look human in a plain-text footer: /api/u/x7k2p9Qm4a
    """
    return "".join(secrets.choice(_UNSUB_TOKEN_ALPHABET) for _ in range(UNSUB_TOKEN_LENGTH))


def new_id() -> str:
    return str(uuid.uuid4())


def now() -> datetime:
    return datetime.now(timezone.utc)


def start_of_today() -> datetime:
    n = now()
    return n.replace(hour=0, minute=0, second=0, microsecond=0)


def days_ago(d: int) -> datetime:
    return now() - timedelta(days=d)


def pct(a: int, b: int) -> float:
    """Percentage, always clamped to 0-100 (rates/progress can never exceed it)."""
    if not b:
        return 0.0
    return round(min(100.0, max(0.0, a * 100.0 / b)), 1)
