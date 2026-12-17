"""Slow-ramp per-inbox daily limits.

Ramp applies only when a sender has ramp_enabled=True (set automatically for
newly connected inboxes). Existing senders without the field keep their full
daily_limit — deploying this must never suddenly cut established inboxes.
An inbox that has already sent a lot is treated as established.
"""
from __future__ import annotations

from datetime import datetime, timezone

DEFAULT_RAMP_START = 5
DEFAULT_RAMP_INCREMENT = 2
ESTABLISHED_SENT_TOTAL = 200


def effective_daily_limit(sender: dict, sent_total: int | None = None, at: datetime | None = None) -> int:
    limit = int(sender.get("daily_limit") or 0)
    if limit <= 0 or not sender.get("ramp_enabled"):
        return limit
    if sent_total is not None and sent_total >= ESTABLISHED_SENT_TOTAL:
        return limit
    created = sender.get("created_at")
    if not isinstance(created, datetime):
        return limit
    at = at or datetime.now(timezone.utc)
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    age_days = max(0, (at - created).days)
    start = int(sender.get("ramp_start_limit") or DEFAULT_RAMP_START)
    increment = int(sender.get("ramp_increment") or DEFAULT_RAMP_INCREMENT)
    return max(1, min(limit, start + increment * age_days))
