"""Pure helpers for more human, safer cold-email sending.

This module is deliberately dependency-light (standard library only) and has
no side effects: nothing here reads a database, touches the network, or sends
mail.  Callers aggregate their own rolling counts / schedules and pass plain
values in; every function returns a plain value or a small frozen dataclass
that is easy to log, store, or show in a UI.

Covered areas:

* per-inbox guardrails from rolling sent / bounced / unsubscribe-remove
  counts, with conservative defaults, rest days, and a ramp-back factor;
* a per-domain daily cap ("how many sends are left for this domain today?");
* IMAP auth-failure backoff (exponential, capped) and the point at which an
  inbox should be flagged ``error``;
* deterministic per-sender daily volume variation (same sender + same date
  always gives the same number, in every process), Fridays lighter;
* a US / UK / IN holiday calendar for 2026-2027 plus next-holiday lookup;
* recipient timezone inference from state / country / custom fields;
* a positive-reply *draft* generator in a plain human tone (it only returns
  text for a human to review -- it never sends anything);
* free / disposable / role-based email classification helpers with small,
  original built-in lists (callers may extend them).

Holiday calendar notes
----------------------
* US: federal holidays on their *observed* weekday (a Saturday holiday is
  observed the Friday before, a Sunday holiday the Monday after), which is
  the day offices actually close.  This includes Friday 2027-12-31, when
  New Year's Day 2028 (a Saturday) is observed, so the US has 12 entries
  dated in 2027.
* UK: England & Wales bank holidays, including substitute days.  Scotland
  and Northern Ireland differ (e.g. St Andrew's Day, St Patrick's Day) and
  are not modelled separately.
* IN: the central-government gazetted list (Delhi/New Delhi).  State lists
  add regional holidays, and the Islamic festival dates depend on moon
  sighting, so those entries are flagged ``tentative=True`` and may move by
  a day.

The calendar intentionally covers only 2026-2027; lookups outside that range
return ``None`` / empty rather than guessing.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Literal, Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = [
    # Guardrails
    "GuardrailConfig",
    "GuardrailDecision",
    "DEFAULT_GUARDRAIL_CONFIG",
    "evaluate_inbox_guardrail",
    "ramp_back_limits",
    # Domain cap
    "DomainCapDecision",
    "check_domain_cap",
    "domain_cap_remaining",
    # IMAP backoff
    "ImapBackoffConfig",
    "ImapBackoffDecision",
    "DEFAULT_IMAP_BACKOFF_CONFIG",
    "imap_auth_backoff_seconds",
    "imap_auth_backoff_schedule",
    "imap_status_for_failures",
    "imap_auth_decision",
    # Daily volume variation
    "daily_volume_factor",
    "varied_daily_volume",
    # Holidays
    "Holiday",
    "HOLIDAYS_2026_2027",
    "normalize_holiday_country",
    "holidays_for",
    "holidays_on",
    "holiday_on",
    "is_holiday",
    "next_holiday",
    "days_until_next_holiday",
    # Timezone inference
    "TimezoneInference",
    "infer_recipient_timezone",
    # Positive reply drafts
    "PositiveReplyDraft",
    "generate_positive_reply_draft",
    # Email classification
    "FREE_EMAIL_DOMAINS",
    "DISPOSABLE_EMAIL_DOMAINS",
    "ROLE_LOCAL_PARTS",
    "EmailClassification",
    "normalize_email",
    "email_domain",
    "classify_email",
    "is_free_email",
    "is_disposable_email",
    "is_role_email",
]


# ---------------------------------------------------------------------------
# Small validation helpers (private)
# ---------------------------------------------------------------------------

def _require_non_negative_int(name: str, value: int) -> int:
    """Return ``value`` if it is a non-negative int, else raise ValueError.

    ``bool`` is rejected even though it is an ``int`` subclass -- passing
    ``True`` as a send count is always a caller bug.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, got {type(value).__name__}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")
    return value


def _require_fraction(name: str, value: float, *, allow_zero: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {type(value).__name__}")
    value = float(value)
    lower_ok = value >= 0.0 if allow_zero else value > 0.0
    if not lower_ok or value > 1.0 or math.isnan(value):
        bound = "[0, 1]" if allow_zero else "(0, 1]"
        raise ValueError(f"{name} must be in {bound}, got {value}")
    return value


def _as_date(value: date | datetime) -> date:
    """Normalise a date/datetime to a plain date (datetime is a date subclass)."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raise ValueError(f"expected a date or datetime, got {type(value).__name__}")


# ---------------------------------------------------------------------------
# Per-inbox guardrail
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GuardrailConfig:
    """Thresholds for :func:`evaluate_inbox_guardrail`.

    Conservative defaults, chosen so a small sample can never pause an inbox:

    * at least ``min_sent`` (50) sends in the rolling window before any
      rate-based decision is made;
    * rest when the bounce rate is *above* ``bounce_rate_threshold`` (5%)
      with at least ``min_bounce_count`` (3) bounces;
    * rest when the complaint-proxy rate -- unsubscribes + explicit
      remove-me requests, the closest proxy most senders have for spam
      complaints -- is *above* ``complaint_rate_threshold`` (1%) with at
      least ``min_complaint_count`` (2) such events.  A single unsubscribe
      in 50 sends (2%) therefore does not pause an inbox on its own;
    * a softer ``watch`` state once a rate passes ``watch_fraction`` (70%)
      of its rest threshold, suggesting ``watch_volume_factor`` (75%) of
      normal volume instead of a full rest;
    * after a rest, volume ramps back starting at ``ramp_back_factor``
      (50%) over ``ramp_back_days`` (3) days -- see :func:`ramp_back_limits`.

    ``window_days`` is metadata for callers/logging: the counts passed in
    should already be aggregated over that rolling window.
    """

    min_sent: int = 50
    bounce_rate_threshold: float = 0.05
    min_bounce_count: int = 3
    complaint_rate_threshold: float = 0.01
    min_complaint_count: int = 2
    watch_fraction: float = 0.7
    watch_volume_factor: float = 0.75
    rest_days_bounce: int = 3
    rest_days_complaint: int = 5
    ramp_back_factor: float = 0.5
    ramp_back_days: int = 3
    window_days: int = 7

    def __post_init__(self) -> None:
        if self.min_sent < 1:
            raise ValueError("min_sent must be >= 1")
        _require_fraction("bounce_rate_threshold", self.bounce_rate_threshold)
        _require_fraction("complaint_rate_threshold", self.complaint_rate_threshold)
        _require_fraction("watch_fraction", self.watch_fraction)
        _require_fraction("watch_volume_factor", self.watch_volume_factor)
        _require_fraction("ramp_back_factor", self.ramp_back_factor)
        for name in (
            "min_bounce_count",
            "min_complaint_count",
            "rest_days_bounce",
            "rest_days_complaint",
            "window_days",
        ):
            _require_non_negative_int(name, getattr(self, name))
        if self.ramp_back_days < 1:
            raise ValueError("ramp_back_days must be >= 1")


DEFAULT_GUARDRAIL_CONFIG = GuardrailConfig()

GuardrailAction = Literal["allow", "watch", "rest"]


@dataclass(frozen=True)
class GuardrailDecision:
    """Outcome of :func:`evaluate_inbox_guardrail`.

    ``volume_factor`` is the fraction of normal daily volume suggested right
    now (1.0 allow, ``watch_volume_factor`` on watch, ``ramp_back_factor``
    for the first day back after a rest).  ``suggested_daily_limit`` is that
    factor applied to ``base_daily_limit`` when one was supplied, else None.
    ``resume_on`` is the first day sending may resume after a rest (the
    evaluated date + ``rest_days``), or None when not resting / no date was
    supplied.  ``reasons`` are short human-readable explanations for logs/UI.
    """

    action: GuardrailAction
    sent: int
    bounced: int
    complaint_proxy_count: int
    bounce_rate: float
    complaint_rate: float
    rest_days: int
    resume_on: date | None
    volume_factor: float
    suggested_daily_limit: int | None
    reasons: tuple[str, ...]

    @property
    def should_rest(self) -> bool:
        """True when the inbox should be paused for ``rest_days``."""
        return self.action == "rest"


def evaluate_inbox_guardrail(
    sent: int,
    bounced: int,
    *,
    unsubscribes: int = 0,
    remove_requests: int = 0,
    base_daily_limit: int | None = None,
    evaluated_on: date | datetime | None = None,
    config: GuardrailConfig = DEFAULT_GUARDRAIL_CONFIG,
) -> GuardrailDecision:
    """Decide whether one inbox may keep sending, based on rolling counts.

    Args:
        sent: Sends in the rolling window (see ``config.window_days``).
        bounced: Bounces attributed to those sends.
        unsubscribes: Unsubscribe events in the window.
        remove_requests: Explicit "remove me" / complaint-like replies.
            ``unsubscribes + remove_requests`` is the complaint proxy.
        base_daily_limit: The inbox's normal daily limit, used only to
            compute ``suggested_daily_limit``.
        evaluated_on: Date the decision is made; enables ``resume_on``.
        config: Thresholds; defaults are the conservative values documented
            on :class:`GuardrailConfig`.

    Rates are capped at 1.0: in a rolling window, bounce/complaint events
    can occasionally be attributed after the sends that caused them roll
    out of the window, so a numerator slightly above ``sent`` is treated as
    "everything bounced/complained" rather than crashing the caller.

    Below ``config.min_sent`` sends the decision is always ``allow`` with an
    ``insufficient_data`` reason -- never pause an inbox on a tiny sample.
    """
    sent = _require_non_negative_int("sent", sent)
    bounced = _require_non_negative_int("bounced", bounced)
    unsubscribes = _require_non_negative_int("unsubscribes", unsubscribes)
    remove_requests = _require_non_negative_int("remove_requests", remove_requests)
    if base_daily_limit is not None:
        base_daily_limit = _require_non_negative_int("base_daily_limit", base_daily_limit)

    complaint_proxy = unsubscribes + remove_requests
    bounce_rate = min(1.0, bounced / sent) if sent else 0.0
    complaint_rate = min(1.0, complaint_proxy / sent) if sent else 0.0

    def _suggested(factor: float) -> int | None:
        if base_daily_limit is None:
            return None
        if base_daily_limit == 0:
            return 0
        return max(1, math.floor(base_daily_limit * factor))

    if sent < config.min_sent:
        return GuardrailDecision(
            action="allow",
            sent=sent,
            bounced=bounced,
            complaint_proxy_count=complaint_proxy,
            bounce_rate=bounce_rate,
            complaint_rate=complaint_rate,
            rest_days=0,
            resume_on=None,
            volume_factor=1.0,
            suggested_daily_limit=_suggested(1.0),
            reasons=(
                f"insufficient_data: {sent} sent in window, "
                f"need {config.min_sent} before rate checks apply",
            ),
        )

    reasons: list[str] = []
    rest_days = 0

    bounce_rest = (
        bounced >= config.min_bounce_count
        and bounce_rate > config.bounce_rate_threshold
    )
    complaint_rest = (
        complaint_proxy >= config.min_complaint_count
        and complaint_rate > config.complaint_rate_threshold
    )
    if bounce_rest:
        rest_days = max(rest_days, config.rest_days_bounce)
        reasons.append(
            f"bounce_rate {bounce_rate:.1%} ({bounced}/{sent}) above "
            f"{config.bounce_rate_threshold:.1%} threshold"
        )
    if complaint_rest:
        rest_days = max(rest_days, config.rest_days_complaint)
        reasons.append(
            f"complaint_proxy_rate {complaint_rate:.1%} "
            f"({complaint_proxy}/{sent} unsubscribe/remove) above "
            f"{config.complaint_rate_threshold:.1%} threshold"
        )

    if bounce_rest or complaint_rest:
        resume_on = (
            _as_date(evaluated_on) + timedelta(days=rest_days)
            if evaluated_on is not None
            else None
        )
        return GuardrailDecision(
            action="rest",
            sent=sent,
            bounced=bounced,
            complaint_proxy_count=complaint_proxy,
            bounce_rate=bounce_rate,
            complaint_rate=complaint_rate,
            rest_days=rest_days,
            resume_on=resume_on,
            volume_factor=config.ramp_back_factor,
            suggested_daily_limit=_suggested(config.ramp_back_factor),
            reasons=tuple(reasons),
        )

    bounce_watch = (
        bounced >= config.min_bounce_count
        and bounce_rate > config.bounce_rate_threshold * config.watch_fraction
    )
    complaint_watch = (
        complaint_proxy >= config.min_complaint_count
        and complaint_rate > config.complaint_rate_threshold * config.watch_fraction
    )
    if bounce_watch:
        reasons.append(
            f"bounce_rate {bounce_rate:.1%} ({bounced}/{sent}) approaching "
            f"{config.bounce_rate_threshold:.1%} threshold"
        )
    if complaint_watch:
        reasons.append(
            f"complaint_proxy_rate {complaint_rate:.1%} "
            f"({complaint_proxy}/{sent} unsubscribe/remove) approaching "
            f"{config.complaint_rate_threshold:.1%} threshold"
        )
    if bounce_watch or complaint_watch:
        return GuardrailDecision(
            action="watch",
            sent=sent,
            bounced=bounced,
            complaint_proxy_count=complaint_proxy,
            bounce_rate=bounce_rate,
            complaint_rate=complaint_rate,
            rest_days=0,
            resume_on=None,
            volume_factor=config.watch_volume_factor,
            suggested_daily_limit=_suggested(config.watch_volume_factor),
            reasons=tuple(reasons),
        )

    return GuardrailDecision(
        action="allow",
        sent=sent,
        bounced=bounced,
        complaint_proxy_count=complaint_proxy,
        bounce_rate=bounce_rate,
        complaint_rate=complaint_rate,
        rest_days=0,
        resume_on=None,
        volume_factor=1.0,
        suggested_daily_limit=_suggested(1.0),
        reasons=(
            f"no guardrail triggered: bounce {bounce_rate:.1%} "
            f"({bounced}/{sent}), complaint proxy {complaint_rate:.1%} "
            f"({complaint_proxy}/{sent})",
        ),
    )


def ramp_back_limits(
    base_daily_limit: int,
    config: GuardrailConfig = DEFAULT_GUARDRAIL_CONFIG,
) -> tuple[int, ...]:
    """Daily limits for the ramp-back period after a rest, one per day.

    Starts at ``config.ramp_back_factor`` of the base limit and rises
    linearly to the full limit on the last of ``config.ramp_back_days``
    days (defaults: 50% -> 75% -> 100%).  With ``ramp_back_days == 1`` the
    single day is at the ramp-back factor and full volume resumes after it.
    Limits are floored, never below 1 for a positive base, and the final
    day is exactly ``base_daily_limit`` when there are 2+ ramp days.
    """
    base_daily_limit = _require_non_negative_int("base_daily_limit", base_daily_limit)
    if base_daily_limit == 0:
        return tuple(0 for _ in range(config.ramp_back_days))
    days = config.ramp_back_days
    start = config.ramp_back_factor
    limits: list[int] = []
    for i in range(days):
        if days == 1:
            factor = start
        else:
            factor = start + (1.0 - start) * i / (days - 1)
        limits.append(max(1, math.floor(base_daily_limit * factor)))
    if days >= 2:
        limits[-1] = base_daily_limit
    # Flooring can only flatten the curve, never invert it, but enforce
    # monotonicity explicitly so callers can rely on it.
    for i in range(1, len(limits)):
        limits[i] = max(limits[i], limits[i - 1])
    return tuple(limits)


# ---------------------------------------------------------------------------
# Per-domain daily cap
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class DomainCapDecision:
    """How much of a domain's daily cap is left.

    ``daily_cap``/``remaining`` are None when the domain is uncapped.
    ``utilization`` is (sent + reserved) / cap, capped at 1.0, or None when
    uncapped or the cap is 0.  ``exhausted`` is True when nothing may be
    sent (remaining == 0); an uncapped domain is never exhausted.
    """

    sent_today: int
    reserved: int
    daily_cap: int | None
    remaining: int | None
    exhausted: bool
    utilization: float | None


def check_domain_cap(
    sent_today: int,
    daily_cap: int | None,
    *,
    reserved: int = 0,
) -> DomainCapDecision:
    """Check a domain's daily sending cap.

    ``reserved`` counts sends already claimed/in-flight but not yet recorded
    in ``sent_today``, so concurrent workers do not overshoot the cap.
    ``daily_cap=None`` means uncapped.  A cap of 0 blocks all sending.
    Remaining is never negative, even if ``sent_today`` already exceeds the
    cap (e.g. the cap was lowered mid-day).
    """
    sent_today = _require_non_negative_int("sent_today", sent_today)
    reserved = _require_non_negative_int("reserved", reserved)
    if daily_cap is None:
        return DomainCapDecision(
            sent_today=sent_today,
            reserved=reserved,
            daily_cap=None,
            remaining=None,
            exhausted=False,
            utilization=None,
        )
    daily_cap = _require_non_negative_int("daily_cap", daily_cap)
    used = sent_today + reserved
    remaining = max(0, daily_cap - used)
    utilization = min(1.0, used / daily_cap) if daily_cap else None
    return DomainCapDecision(
        sent_today=sent_today,
        reserved=reserved,
        daily_cap=daily_cap,
        remaining=remaining,
        exhausted=remaining == 0,
        utilization=utilization,
    )


def domain_cap_remaining(
    sent_today: int,
    daily_cap: int | None,
    *,
    reserved: int = 0,
) -> int | None:
    """Sends left under a domain's daily cap today; None if uncapped.

    Thin wrapper over :func:`check_domain_cap` for call sites that only
    need the number, e.g. ``min(inbox_remaining, domain_cap_remaining(...))``
    after handling the uncapped case.
    """
    return check_domain_cap(sent_today, daily_cap, reserved=reserved).remaining


# ---------------------------------------------------------------------------
# IMAP auth-failure backoff
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ImapBackoffConfig:
    """Exponential backoff for repeated IMAP auth failures.

    Delay after failure ``n`` (1-based) is
    ``min(max_seconds, base_seconds * multiplier ** (n - 1))`` -- with the
    defaults: 5m, 10m, 20m, 40m, 80m, ... capped at 24h.  Once consecutive
    failures reach ``error_threshold`` (5) the inbox should be surfaced as
    status ``error`` (credentials almost certainly wrong/revoked) instead of
    silently retrying forever; backoff still applies so a fixed password is
    picked up within a day.
    """

    base_seconds: int = 300
    multiplier: float = 2.0
    max_seconds: int = 86_400
    error_threshold: int = 5

    def __post_init__(self) -> None:
        if self.base_seconds < 1:
            raise ValueError("base_seconds must be >= 1")
        if self.max_seconds < self.base_seconds:
            raise ValueError("max_seconds must be >= base_seconds")
        if isinstance(self.multiplier, bool) or not isinstance(
            self.multiplier, (int, float)
        ) or float(self.multiplier) < 1.0:
            raise ValueError("multiplier must be a number >= 1.0")
        if self.error_threshold < 1:
            raise ValueError("error_threshold must be >= 1")


DEFAULT_IMAP_BACKOFF_CONFIG = ImapBackoffConfig()

ImapStatus = Literal["ok", "backoff", "error"]


@dataclass(frozen=True)
class ImapBackoffDecision:
    """Backoff decision for one inbox's consecutive IMAP auth failures."""

    consecutive_failures: int
    status: ImapStatus
    delay_seconds: int
    retry_at: datetime | None

    @property
    def should_mark_error(self) -> bool:
        """True when the inbox status should be shown as ``error``."""
        return self.status == "error"


def imap_auth_backoff_seconds(
    consecutive_failures: int,
    config: ImapBackoffConfig = DEFAULT_IMAP_BACKOFF_CONFIG,
) -> int:
    """Seconds to wait before the next IMAP attempt.

    0 failures -> 0 (no wait).  Otherwise exponential from
    ``config.base_seconds``, capped at ``config.max_seconds``.  The exponent
    is clamped before exponentiation so absurd failure counts cannot
    overflow.
    """
    consecutive_failures = _require_non_negative_int(
        "consecutive_failures", consecutive_failures
    )
    if consecutive_failures == 0:
        return 0
    exponent = min(consecutive_failures - 1, 64)
    delay = config.base_seconds * (float(config.multiplier) ** exponent)
    return int(min(config.max_seconds, math.ceil(delay)))


def imap_auth_backoff_schedule(
    max_failures: int,
    config: ImapBackoffConfig = DEFAULT_IMAP_BACKOFF_CONFIG,
) -> tuple[int, ...]:
    """Delays after failures 1..``max_failures`` (for display/tests)."""
    max_failures = _require_non_negative_int("max_failures", max_failures)
    return tuple(
        imap_auth_backoff_seconds(n, config) for n in range(1, max_failures + 1)
    )


def imap_status_for_failures(
    consecutive_failures: int,
    config: ImapBackoffConfig = DEFAULT_IMAP_BACKOFF_CONFIG,
) -> ImapStatus:
    """``ok`` (0 failures), ``backoff`` (retrying), or ``error`` (threshold hit)."""
    consecutive_failures = _require_non_negative_int(
        "consecutive_failures", consecutive_failures
    )
    if consecutive_failures == 0:
        return "ok"
    if consecutive_failures >= config.error_threshold:
        return "error"
    return "backoff"


def imap_auth_decision(
    consecutive_failures: int,
    *,
    last_failure_at: datetime | None = None,
    config: ImapBackoffConfig = DEFAULT_IMAP_BACKOFF_CONFIG,
) -> ImapBackoffDecision:
    """Full backoff decision, including ``retry_at`` when a time is known.

    ``retry_at`` is ``last_failure_at + delay`` and preserves whatever
    tzinfo ``last_failure_at`` carries; it is None when no failure time is
    supplied or there have been no failures.
    """
    delay = imap_auth_backoff_seconds(consecutive_failures, config)
    retry_at = (
        last_failure_at + timedelta(seconds=delay)
        if last_failure_at is not None and delay > 0
        else None
    )
    return ImapBackoffDecision(
        consecutive_failures=consecutive_failures,
        status=imap_status_for_failures(consecutive_failures, config),
        delay_seconds=delay,
        retry_at=retry_at,
    )


# ---------------------------------------------------------------------------
# Deterministic daily volume variation
# ---------------------------------------------------------------------------

def daily_volume_factor(
    sender_key: str,
    on: date | datetime,
    *,
    band: float = 0.15,
    friday_factor: float = 0.8,
) -> float:
    """Deterministic volume multiplier for one sender on one day.

    The factor is drawn uniformly from ``[1 - band, 1 + band]`` (default
    +/-15%) using SHA-256 of ``sender_key + date`` -- *not* Python's
    salted ``hash()`` -- so every process and restart computes the same
    value for the same sender/day, while different senders and different
    days vary independently.  Fridays are additionally scaled by
    ``friday_factor`` (default 0.8: people check cold email less before the
    weekend, and a lighter Friday looks human).

    ``sender_key`` is normalised with strip+lower, so an email address works
    regardless of casing.  ``band`` must be in [0, 1); ``friday_factor`` in
    (0, 1].
    """
    if not isinstance(sender_key, str) or not sender_key.strip():
        raise ValueError("sender_key must be a non-empty string")
    if isinstance(band, bool) or not isinstance(band, (int, float)):
        raise ValueError("band must be a number")
    band = float(band)
    if not 0.0 <= band < 1.0 or math.isnan(band):
        raise ValueError(f"band must be in [0, 1), got {band}")
    _require_fraction("friday_factor", friday_factor)

    day = _as_date(on)
    digest = hashlib.sha256(
        f"{sender_key.strip().lower()}|{day.isoformat()}".encode("utf-8")
    ).digest()
    # First 8 bytes -> uniform in [0, 1).  Using an integer fraction keeps
    # the result identical across Python versions/platforms.
    unit = int.from_bytes(digest[:8], "big") / 2**64
    factor = (1.0 - band) + unit * (2.0 * band)
    if day.weekday() == 4:  # Friday
        factor *= float(friday_factor)
    return factor


def varied_daily_volume(
    base_daily_limit: int,
    sender_key: str,
    on: date | datetime,
    *,
    band: float = 0.15,
    friday_factor: float = 0.8,
) -> int:
    """Today's varied daily limit for a sender: ``round(base * factor)``.

    A base of 0 stays 0 (paused inbox); any positive base yields at least 1
    so variation never silently stops a live inbox.  See
    :func:`daily_volume_factor` for determinism and the Friday rule.
    """
    base_daily_limit = _require_non_negative_int("base_daily_limit", base_daily_limit)
    if base_daily_limit == 0:
        # Still validate sender/date/band so caller bugs surface early.
        daily_volume_factor(sender_key, on, band=band, friday_factor=friday_factor)
        return 0
    factor = daily_volume_factor(
        sender_key, on, band=band, friday_factor=friday_factor
    )
    return max(1, round(base_daily_limit * factor))


# ---------------------------------------------------------------------------
# Holiday calendar (US / UK / IN, 2026-2027)
# ---------------------------------------------------------------------------

HolidayCountry = Literal["US", "UK", "IN"]


@dataclass(frozen=True)
class Holiday:
    """One holiday entry.

    ``observed`` marks a weekday substitute/observed date for a holiday
    whose calendar date falls on a weekend (US/UK).  ``tentative`` marks
    dates that may move by a day (Indian Islamic festivals, moon sighting).
    """

    country: HolidayCountry
    day: date
    name: str
    observed: bool = False
    tentative: bool = False


def _h(
    country: HolidayCountry,
    year: int,
    month: int,
    day: int,
    name: str,
    *,
    observed: bool = False,
    tentative: bool = False,
) -> Holiday:
    return Holiday(country, date(year, month, day), name, observed, tentative)


# US federal holidays on observed weekdays; UK = England & Wales bank
# holidays incl. substitute days; IN = central gazetted list.  See the
# module docstring for scope/caveats.
_HOLIDAY_ROWS: tuple[Holiday, ...] = (
    # --- US 2026 ---
    _h("US", 2026, 1, 1, "New Year's Day"),
    _h("US", 2026, 1, 19, "Birthday of Martin Luther King, Jr."),
    _h("US", 2026, 2, 16, "Washington's Birthday"),
    _h("US", 2026, 5, 25, "Memorial Day"),
    _h("US", 2026, 6, 19, "Juneteenth National Independence Day"),
    _h("US", 2026, 7, 3, "Independence Day", observed=True),
    _h("US", 2026, 9, 7, "Labor Day"),
    _h("US", 2026, 10, 12, "Columbus Day"),
    _h("US", 2026, 11, 11, "Veterans Day"),
    _h("US", 2026, 11, 26, "Thanksgiving Day"),
    _h("US", 2026, 12, 25, "Christmas Day"),
    # --- US 2027 (incl. New Year 2028 observed on 2027-12-31) ---
    _h("US", 2027, 1, 1, "New Year's Day"),
    _h("US", 2027, 1, 18, "Birthday of Martin Luther King, Jr."),
    _h("US", 2027, 2, 15, "Washington's Birthday"),
    _h("US", 2027, 5, 31, "Memorial Day"),
    _h("US", 2027, 6, 18, "Juneteenth National Independence Day", observed=True),
    _h("US", 2027, 7, 5, "Independence Day", observed=True),
    _h("US", 2027, 9, 6, "Labor Day"),
    _h("US", 2027, 10, 11, "Columbus Day"),
    _h("US", 2027, 11, 11, "Veterans Day"),
    _h("US", 2027, 11, 25, "Thanksgiving Day"),
    _h("US", 2027, 12, 24, "Christmas Day", observed=True),
    _h("US", 2027, 12, 31, "New Year's Day", observed=True),
    # --- UK (England & Wales) 2026 ---
    _h("UK", 2026, 1, 1, "New Year's Day"),
    _h("UK", 2026, 4, 3, "Good Friday"),
    _h("UK", 2026, 4, 6, "Easter Monday"),
    _h("UK", 2026, 5, 4, "Early May bank holiday"),
    _h("UK", 2026, 5, 25, "Spring bank holiday"),
    _h("UK", 2026, 8, 31, "Summer bank holiday"),
    _h("UK", 2026, 12, 25, "Christmas Day"),
    _h("UK", 2026, 12, 28, "Boxing Day", observed=True),
    # --- UK (England & Wales) 2027 ---
    _h("UK", 2027, 1, 1, "New Year's Day"),
    _h("UK", 2027, 3, 26, "Good Friday"),
    _h("UK", 2027, 3, 29, "Easter Monday"),
    _h("UK", 2027, 5, 3, "Early May bank holiday"),
    _h("UK", 2027, 5, 31, "Spring bank holiday"),
    _h("UK", 2027, 8, 30, "Summer bank holiday"),
    _h("UK", 2027, 12, 27, "Christmas Day", observed=True),
    _h("UK", 2027, 12, 28, "Boxing Day", observed=True),
    # --- IN 2026 (central gazetted list) ---
    _h("IN", 2026, 1, 26, "Republic Day"),
    _h("IN", 2026, 3, 4, "Holi"),
    _h("IN", 2026, 3, 21, "Id-ul-Fitr", tentative=True),
    _h("IN", 2026, 3, 26, "Ram Navami"),
    _h("IN", 2026, 3, 31, "Mahavir Jayanti"),
    _h("IN", 2026, 4, 3, "Good Friday"),
    _h("IN", 2026, 5, 1, "Buddha Purnima"),
    _h("IN", 2026, 5, 27, "Id-ul-Zuha (Bakrid)", tentative=True),
    _h("IN", 2026, 6, 26, "Muharram", tentative=True),
    _h("IN", 2026, 8, 15, "Independence Day"),
    _h("IN", 2026, 8, 26, "Milad-un-Nabi", tentative=True),
    _h("IN", 2026, 9, 4, "Janmashtami"),
    _h("IN", 2026, 10, 2, "Gandhi Jayanti"),
    _h("IN", 2026, 10, 20, "Dussehra"),
    _h("IN", 2026, 11, 8, "Diwali (Deepavali)"),
    _h("IN", 2026, 11, 24, "Guru Nanak's Birthday"),
    _h("IN", 2026, 12, 25, "Christmas Day"),
    # --- IN 2027 (central gazetted list) ---
    _h("IN", 2027, 1, 26, "Republic Day"),
    _h("IN", 2027, 3, 10, "Id-ul-Fitr", tentative=True),
    _h("IN", 2027, 3, 23, "Holi"),
    _h("IN", 2027, 3, 26, "Good Friday"),
    _h("IN", 2027, 4, 15, "Ram Navami"),
    _h("IN", 2027, 4, 19, "Mahavir Jayanti"),
    _h("IN", 2027, 5, 17, "Id-ul-Zuha (Bakrid)", tentative=True),
    _h("IN", 2027, 5, 20, "Buddha Purnima"),
    _h("IN", 2027, 6, 16, "Muharram", tentative=True),
    _h("IN", 2027, 8, 15, "Independence Day"),
    _h("IN", 2027, 8, 15, "Milad-un-Nabi", tentative=True),
    _h("IN", 2027, 8, 25, "Janmashtami"),
    _h("IN", 2027, 10, 2, "Gandhi Jayanti"),
    _h("IN", 2027, 10, 9, "Dussehra"),
    _h("IN", 2027, 10, 29, "Diwali (Deepavali)"),
    _h("IN", 2027, 11, 14, "Guru Nanak's Birthday"),
    _h("IN", 2027, 12, 25, "Christmas Day"),
)

#: All bundled holidays, sorted by (date, country, name).
HOLIDAYS_2026_2027: tuple[Holiday, ...] = tuple(
    sorted(_HOLIDAY_ROWS, key=lambda h: (h.day, h.country, h.name))
)

_HOLIDAY_COUNTRY_ALIASES: Mapping[str, HolidayCountry] = {
    "us": "US",
    "usa": "US",
    "united states": "US",
    "united states of america": "US",
    "america": "US",
    "uk": "UK",
    "gb": "UK",
    "gbr": "UK",
    "united kingdom": "UK",
    "great britain": "UK",
    "britain": "UK",
    "england": "UK",
    "scotland": "UK",
    "wales": "UK",
    "northern ireland": "UK",
    "in": "IN",
    "ind": "IN",
    "india": "IN",
}


def _clean_place(value: object) -> str:
    """Normalise a place string for lookup: lower, no periods, single spaces."""
    if not isinstance(value, str):
        return ""
    cleaned = value.strip().lower().replace(".", "").replace("_", " ")
    cleaned = re.sub(r"[^a-z0-9&' -]+", " ", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip(" -")


def normalize_holiday_country(country: str) -> HolidayCountry:
    """Canonicalise a country value to ``"US"`` / ``"UK"`` / ``"IN"``.

    Accepts ISO codes and common names ("USA", "United Kingdom", "GB",
    "India", ...).  Raises ValueError for anything else -- the bundled
    calendar only covers these three countries.
    """
    canonical = _HOLIDAY_COUNTRY_ALIASES.get(_clean_place(country))
    if canonical is None:
        raise ValueError(
            f"unsupported holiday country {country!r}; expected US, UK or IN"
        )
    return canonical


def holidays_for(country: str, year: int | None = None) -> tuple[Holiday, ...]:
    """All bundled holidays for a country, optionally for one year.

    Years outside 2026-2027 return an empty tuple (the calendar is bounded
    on purpose rather than extrapolated).
    """
    canonical = normalize_holiday_country(country)
    return tuple(
        h
        for h in HOLIDAYS_2026_2027
        if h.country == canonical and (year is None or h.day.year == year)
    )


def holidays_on(country: str, on: date | datetime) -> tuple[Holiday, ...]:
    """Every holiday for ``country`` on a date (usually 0 or 1; IN 2027-08-15 has 2)."""
    canonical = normalize_holiday_country(country)
    day = _as_date(on)
    return tuple(
        h for h in HOLIDAYS_2026_2027 if h.country == canonical and h.day == day
    )


def holiday_on(country: str, on: date | datetime) -> Holiday | None:
    """The first holiday for ``country`` on a date, or None."""
    found = holidays_on(country, on)
    return found[0] if found else None


def is_holiday(country: str, on: date | datetime) -> bool:
    """True when ``on`` is a bundled holiday in ``country``."""
    return holiday_on(country, on) is not None


def next_holiday(
    country: str,
    from_date: date | datetime,
    *,
    inclusive: bool = True,
) -> Holiday | None:
    """Next holiday in ``country`` on/after ``from_date`` (or strictly after).

    Returns None once ``from_date`` is past the end of the bundled
    2026-2027 calendar.
    """
    canonical = normalize_holiday_country(country)
    start = _as_date(from_date)
    for holiday in HOLIDAYS_2026_2027:  # already date-sorted
        if holiday.country != canonical:
            continue
        if holiday.day > start or (inclusive and holiday.day == start):
            return holiday
    return None


def days_until_next_holiday(
    country: str,
    from_date: date | datetime,
    *,
    inclusive: bool = True,
) -> int | None:
    """Days from ``from_date`` to the next holiday, or None past the calendar."""
    holiday = next_holiday(country, from_date, inclusive=inclusive)
    if holiday is None:
        return None
    return (holiday.day - _as_date(from_date)).days


# ---------------------------------------------------------------------------
# Recipient timezone inference
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TimezoneInference:
    """An inferred recipient timezone.

    ``timezone`` is an IANA name (e.g. ``"America/Chicago"``) except when an
    explicit UTC offset was supplied, in which case it is the normalised
    offset string (e.g. ``"UTC+05:30"``) -- callers should handle that form
    or prefer IANA inputs.  ``source`` says where the match came from
    (``custom_timezone``, ``state``, ``country``, ``custom_state``,
    ``custom_country``, ``custom_location``) and ``matched_value`` is the
    original value that matched.  ``confidence`` is ``high`` for an explicit
    timezone or a single-timezone place, ``medium`` for split-timezone
    states / abbreviations / offsets, ``low`` for free-text guesses.
    """

    timezone: str
    source: str
    matched_value: str
    confidence: Literal["high", "medium", "low"]


# US state (code and full name) -> primary IANA timezone.  Split states map
# to the zone covering most of their population; see _US_SPLIT_STATES.
_US_STATE_TIMEZONES: Mapping[str, str] = {
    "al": "America/Chicago", "alabama": "America/Chicago",
    "ak": "America/Anchorage", "alaska": "America/Anchorage",
    "az": "America/Phoenix", "arizona": "America/Phoenix",
    "ar": "America/Chicago", "arkansas": "America/Chicago",
    "ca": "America/Los_Angeles", "california": "America/Los_Angeles",
    "co": "America/Denver", "colorado": "America/Denver",
    "ct": "America/New_York", "connecticut": "America/New_York",
    "de": "America/New_York", "delaware": "America/New_York",
    "dc": "America/New_York", "district of columbia": "America/New_York",
    "fl": "America/New_York", "florida": "America/New_York",
    "ga": "America/New_York", "georgia": "America/New_York",
    "hi": "Pacific/Honolulu", "hawaii": "Pacific/Honolulu",
    "id": "America/Boise", "idaho": "America/Boise",
    "il": "America/Chicago", "illinois": "America/Chicago",
    "in": "America/Indiana/Indianapolis", "indiana": "America/Indiana/Indianapolis",
    "ia": "America/Chicago", "iowa": "America/Chicago",
    "ks": "America/Chicago", "kansas": "America/Chicago",
    "ky": "America/Kentucky/Louisville", "kentucky": "America/Kentucky/Louisville",
    "la": "America/Chicago", "louisiana": "America/Chicago",
    "me": "America/New_York", "maine": "America/New_York",
    "md": "America/New_York", "maryland": "America/New_York",
    "ma": "America/New_York", "massachusetts": "America/New_York",
    "mi": "America/Detroit", "michigan": "America/Detroit",
    "mn": "America/Chicago", "minnesota": "America/Chicago",
    "ms": "America/Chicago", "mississippi": "America/Chicago",
    "mo": "America/Chicago", "missouri": "America/Chicago",
    "mt": "America/Denver", "montana": "America/Denver",
    "ne": "America/Chicago", "nebraska": "America/Chicago",
    "nv": "America/Los_Angeles", "nevada": "America/Los_Angeles",
    "nh": "America/New_York", "new hampshire": "America/New_York",
    "nj": "America/New_York", "new jersey": "America/New_York",
    "nm": "America/Denver", "new mexico": "America/Denver",
    "ny": "America/New_York", "new york": "America/New_York",
    "nc": "America/New_York", "north carolina": "America/New_York",
    "nd": "America/Chicago", "north dakota": "America/Chicago",
    "oh": "America/New_York", "ohio": "America/New_York",
    "ok": "America/Chicago", "oklahoma": "America/Chicago",
    "or": "America/Los_Angeles", "oregon": "America/Los_Angeles",
    "pa": "America/New_York", "pennsylvania": "America/New_York",
    "ri": "America/New_York", "rhode island": "America/New_York",
    "sc": "America/New_York", "south carolina": "America/New_York",
    "sd": "America/Chicago", "south dakota": "America/Chicago",
    "tn": "America/Chicago", "tennessee": "America/Chicago",
    "tx": "America/Chicago", "texas": "America/Chicago",
    "ut": "America/Denver", "utah": "America/Denver",
    "vt": "America/New_York", "vermont": "America/New_York",
    "va": "America/New_York", "virginia": "America/New_York",
    "wa": "America/Los_Angeles", "washington": "America/Los_Angeles",
    "wv": "America/New_York", "west virginia": "America/New_York",
    "wi": "America/Chicago", "wisconsin": "America/Chicago",
    "wy": "America/Denver", "wyoming": "America/Denver",
    "pr": "America/Puerto_Rico", "puerto rico": "America/Puerto_Rico",
    "gu": "Pacific/Guam", "guam": "Pacific/Guam",
    "vi": "America/St_Thomas", "us virgin islands": "America/St_Thomas",
}

# States spanning two zones (primary zone above is a best guess -> medium).
_US_SPLIT_STATES = frozenset({
    "fl", "florida", "id", "idaho", "in", "indiana", "ks", "kansas",
    "ky", "kentucky", "mi", "michigan", "ne", "nebraska", "nd", "north dakota",
    "or", "oregon", "sd", "south dakota", "tn", "tennessee", "tx", "texas",
})

# Indian states/UTs by full name only (2-letter codes collide with US states).
_INDIAN_STATES = frozenset({
    "andhra pradesh", "arunachal pradesh", "assam", "bihar", "chhattisgarh",
    "goa", "gujarat", "haryana", "himachal pradesh", "jharkhand", "karnataka",
    "kerala", "madhya pradesh", "maharashtra", "manipur", "meghalaya",
    "mizoram", "nagaland", "odisha", "punjab", "rajasthan", "sikkim",
    "tamil nadu", "telangana", "tripura", "uttar pradesh", "uttarakhand",
    "west bengal", "delhi", "new delhi", "jammu and kashmir", "ladakh",
    "puducherry", "chandigarh", "andaman and nicobar islands",
    "dadra and nagar haveli and daman and diu", "lakshadweep",
})

# Canadian provinces / Australian states (code and name).
_CA_PROVINCE_TIMEZONES: Mapping[str, str] = {
    "on": "America/Toronto", "ontario": "America/Toronto",
    "qc": "America/Toronto", "quebec": "America/Toronto",
    "bc": "America/Vancouver", "british columbia": "America/Vancouver",
    "ab": "America/Edmonton", "alberta": "America/Edmonton",
    "mb": "America/Winnipeg", "manitoba": "America/Winnipeg",
    "sk": "America/Regina", "saskatchewan": "America/Regina",
    "ns": "America/Halifax", "nova scotia": "America/Halifax",
    "nb": "America/Moncton", "new brunswick": "America/Moncton",
    "pe": "America/Halifax", "prince edward island": "America/Halifax",
    "nl": "America/St_Johns", "newfoundland and labrador": "America/St_Johns",
    "yt": "America/Whitehorse", "yukon": "America/Whitehorse",
    "nt": "America/Yellowknife", "northwest territories": "America/Yellowknife",
    "nu": "America/Iqaluit", "nunavut": "America/Iqaluit",
}

_AU_STATE_TIMEZONES: Mapping[str, str] = {
    "nsw": "Australia/Sydney", "new south wales": "Australia/Sydney",
    "vic": "Australia/Melbourne", "victoria": "Australia/Melbourne",
    "qld": "Australia/Brisbane", "queensland": "Australia/Brisbane",
    "sa": "Australia/Adelaide", "south australia": "Australia/Adelaide",
    "wa": "Australia/Perth", "western australia": "Australia/Perth",
    "tas": "Australia/Hobart", "tasmania": "Australia/Hobart",
    "nt": "Australia/Darwin", "northern territory": "Australia/Darwin",
    "act": "Australia/Sydney", "australian capital territory": "Australia/Sydney",
}

_UK_NATIONS = frozenset({"england", "scotland", "wales", "northern ireland"})

# Country (ISO-2 or common name, cleaned) -> primary IANA timezone.
# Multi-zone countries (US, CA, AU, BR, RU, MX...) map to their most
# populous/business zone at medium confidence unless a state/province is
# also known; see _MULTI_ZONE_COUNTRIES.
_COUNTRY_TIMEZONES: Mapping[str, str] = {
    "us": "America/New_York", "usa": "America/New_York",
    "united states": "America/New_York",
    "united states of america": "America/New_York",
    "uk": "Europe/London", "gb": "Europe/London", "gbr": "Europe/London",
    "united kingdom": "Europe/London", "great britain": "Europe/London",
    "britain": "Europe/London",
    "in": "Asia/Kolkata", "ind": "Asia/Kolkata", "india": "Asia/Kolkata",
    "ca": "America/Toronto", "canada": "America/Toronto",
    "au": "Australia/Sydney", "australia": "Australia/Sydney",
    "nz": "Pacific/Auckland", "new zealand": "Pacific/Auckland",
    "ie": "Europe/Dublin", "ireland": "Europe/Dublin",
    "de": "Europe/Berlin", "germany": "Europe/Berlin",
    "fr": "Europe/Paris", "france": "Europe/Paris",
    "es": "Europe/Madrid", "spain": "Europe/Madrid",
    "it": "Europe/Rome", "italy": "Europe/Rome",
    "nl": "Europe/Amsterdam", "netherlands": "Europe/Amsterdam",
    "holland": "Europe/Amsterdam",
    "be": "Europe/Brussels", "belgium": "Europe/Brussels",
    "ch": "Europe/Zurich", "switzerland": "Europe/Zurich",
    "at": "Europe/Vienna", "austria": "Europe/Vienna",
    "se": "Europe/Stockholm", "sweden": "Europe/Stockholm",
    "no": "Europe/Oslo", "norway": "Europe/Oslo",
    "dk": "Europe/Copenhagen", "denmark": "Europe/Copenhagen",
    "fi": "Europe/Helsinki", "finland": "Europe/Helsinki",
    "pl": "Europe/Warsaw", "poland": "Europe/Warsaw",
    "pt": "Europe/Lisbon", "portugal": "Europe/Lisbon",
    "cz": "Europe/Prague", "czech republic": "Europe/Prague", "czechia": "Europe/Prague",
    "gr": "Europe/Athens", "greece": "Europe/Athens",
    "tr": "Europe/Istanbul", "turkey": "Europe/Istanbul", "turkiye": "Europe/Istanbul",
    "ae": "Asia/Dubai", "uae": "Asia/Dubai",
    "united arab emirates": "Asia/Dubai",
    "sa": "Asia/Riyadh", "saudi arabia": "Asia/Riyadh",
    "qa": "Asia/Qatar", "qatar": "Asia/Qatar",
    "kw": "Asia/Kuwait", "kuwait": "Asia/Kuwait",
    "il": "Asia/Jerusalem", "israel": "Asia/Jerusalem",
    "sg": "Asia/Singapore", "singapore": "Asia/Singapore",
    "jp": "Asia/Tokyo", "japan": "Asia/Tokyo",
    "kr": "Asia/Seoul", "south korea": "Asia/Seoul", "korea": "Asia/Seoul",
    "cn": "Asia/Shanghai", "china": "Asia/Shanghai",
    "hk": "Asia/Hong_Kong", "hong kong": "Asia/Hong_Kong",
    "tw": "Asia/Taipei", "taiwan": "Asia/Taipei",
    "my": "Asia/Kuala_Lumpur", "malaysia": "Asia/Kuala_Lumpur",
    "id": "Asia/Jakarta", "indonesia": "Asia/Jakarta",
    "th": "Asia/Bangkok", "thailand": "Asia/Bangkok",
    "vn": "Asia/Ho_Chi_Minh", "vietnam": "Asia/Ho_Chi_Minh",
    "ph": "Asia/Manila", "philippines": "Asia/Manila",
    "pk": "Asia/Karachi", "pakistan": "Asia/Karachi",
    "bd": "Asia/Dhaka", "bangladesh": "Asia/Dhaka",
    "lk": "Asia/Colombo", "sri lanka": "Asia/Colombo",
    "np": "Asia/Kathmandu", "nepal": "Asia/Kathmandu",
    "ge": "Asia/Tbilisi", "georgia": "Asia/Tbilisi",
    "za": "Africa/Johannesburg", "south africa": "Africa/Johannesburg",
    "ng": "Africa/Lagos", "nigeria": "Africa/Lagos",
    "ke": "Africa/Nairobi", "kenya": "Africa/Nairobi",
    "gh": "Africa/Accra", "ghana": "Africa/Accra",
    "eg": "Africa/Cairo", "egypt": "Africa/Cairo",
    "br": "America/Sao_Paulo", "brazil": "America/Sao_Paulo",
    "mx": "America/Mexico_City", "mexico": "America/Mexico_City",
    "ar": "America/Argentina/Buenos_Aires", "argentina": "America/Argentina/Buenos_Aires",
    "cl": "America/Santiago", "chile": "America/Santiago",
    "co": "America/Bogota", "colombia": "America/Bogota",
    "pe": "America/Lima", "peru": "America/Lima",
    "ru": "Europe/Moscow", "russia": "Europe/Moscow",
    "ua": "Europe/Kyiv", "ukraine": "Europe/Kyiv",
}

_MULTI_ZONE_COUNTRIES = frozenset({
    "us", "usa", "united states", "united states of america",
    "ca", "canada", "au", "australia", "br", "brazil", "mx", "mexico",
    "ru", "russia", "id", "indonesia", "nz", "new zealand",
})

# Common city names (cleaned) -> timezone, for free-text locations.
_CITY_TIMEZONES: Mapping[str, str] = {
    "new york": "America/New_York", "boston": "America/New_York",
    "miami": "America/New_York", "atlanta": "America/New_York",
    "charlotte": "America/New_York", "philadelphia": "America/New_York",
    "washington dc": "America/New_York",
    "chicago": "America/Chicago", "houston": "America/Chicago",
    "dallas": "America/Chicago", "austin": "America/Chicago",
    "nashville": "America/Chicago", "minneapolis": "America/Chicago",
    "denver": "America/Denver", "phoenix": "America/Phoenix",
    "salt lake city": "America/Denver",
    "los angeles": "America/Los_Angeles", "san francisco": "America/Los_Angeles",
    "san diego": "America/Los_Angeles", "seattle": "America/Los_Angeles",
    "portland": "America/Los_Angeles", "las vegas": "America/Los_Angeles",
    "london": "Europe/London", "manchester": "Europe/London",
    "birmingham": "Europe/London", "edinburgh": "Europe/London",
    "mumbai": "Asia/Kolkata", "delhi": "Asia/Kolkata",
    "new delhi": "Asia/Kolkata", "bengaluru": "Asia/Kolkata",
    "bangalore": "Asia/Kolkata", "hyderabad": "Asia/Kolkata",
    "chennai": "Asia/Kolkata", "pune": "Asia/Kolkata",
    "kolkata": "Asia/Kolkata", "ahmedabad": "Asia/Kolkata",
    "jaipur": "Asia/Kolkata", "lucknow": "Asia/Kolkata",
    "toronto": "America/Toronto", "vancouver": "America/Vancouver",
    "montreal": "America/Toronto", "calgary": "America/Edmonton",
    "sydney": "Australia/Sydney", "melbourne": "Australia/Melbourne",
    "brisbane": "Australia/Brisbane", "perth": "Australia/Perth",
    "dubai": "Asia/Dubai", "singapore": "Asia/Singapore",
    "tokyo": "Asia/Tokyo", "berlin": "Europe/Berlin",
    "paris": "Europe/Paris", "amsterdam": "Europe/Amsterdam",
    "dublin": "Europe/Dublin",
}

# Abbreviations are ambiguous (CST = US Central / China / Cuba), so these
# resolve to the most common business meaning at medium confidence.
_TIMEZONE_ABBREVIATIONS: Mapping[str, str] = {
    "est": "America/New_York", "edt": "America/New_York",
    "et": "America/New_York", "eastern": "America/New_York",
    "cst": "America/Chicago", "cdt": "America/Chicago",
    "ct": "America/Chicago", "central": "America/Chicago",
    "mst": "America/Denver", "mdt": "America/Denver",
    "mt": "America/Denver", "mountain": "America/Denver",
    "pst": "America/Los_Angeles", "pdt": "America/Los_Angeles",
    "pt": "America/Los_Angeles", "pacific": "America/Los_Angeles",
    "akst": "America/Anchorage", "akdt": "America/Anchorage",
    "hst": "Pacific/Honolulu",
    "gmt": "Europe/London", "bst": "Europe/London",
    "cet": "Europe/Berlin", "cest": "Europe/Berlin",
    "ist": "Asia/Kolkata",  # note: also Ireland/Israel standard time
    "aest": "Australia/Sydney", "aedt": "Australia/Sydney",
    "acst": "Australia/Adelaide", "awst": "Australia/Perth",
    "nzst": "Pacific/Auckland",
    "utc": "UTC",
}

_CUSTOM_TIMEZONE_KEYS = (
    "timezone", "time_zone", "tz", "recipient_timezone",
    "location_timezone", "time zone",
)
_CUSTOM_STATE_KEYS = ("state", "region", "province", "state_code", "region_code")
_CUSTOM_COUNTRY_KEYS = ("country", "country_code", "country_name")
_CUSTOM_LOCATION_KEYS = ("location", "city", "address", "geo", "geography")

_OFFSET_RE = re.compile(r"^(?:utc|gmt)?\s*([+-])(\d{1,2})(?::?(\d{2}))?$")


def _parse_explicit_timezone(value: object) -> tuple[str, Literal["high", "medium"]] | None:
    """Parse an explicit timezone value: IANA name, abbreviation, or offset."""
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    lowered = raw.lower().replace("_", " ").strip()
    # Abbreviations first: several (EST, MST, HST, CET, GMT...) are also
    # fixed-offset IANA zone names, but a spreadsheet saying "EST" almost
    # always means US Eastern *with* daylight saving, not fixed UTC-5.
    if lowered in _TIMEZONE_ABBREVIATIONS:
        return _TIMEZONE_ABBREVIATIONS[lowered], "medium"
    # IANA names are case-sensitive; try as given, then with underscores
    # for values like "America/New York" from spreadsheets.
    for candidate in (raw, raw.replace(" ", "_")):
        try:
            ZoneInfo(candidate)
            return candidate, "high"
        except (ZoneInfoNotFoundError, ValueError):
            pass
    match = _OFFSET_RE.match(lowered.replace(" ", ""))
    if match:
        sign, hours, minutes = match.group(1), int(match.group(2)), int(match.group(3) or 0)
        if hours <= 14 and minutes < 60:
            return f"UTC{sign}{hours:02d}:{minutes:02d}", "medium"
    return None


def _timezone_from_state(
    state: object, country_hint: str = ""
) -> tuple[str, Literal["high", "medium"]] | None:
    """Resolve a state/province value, using the country as a tie-breaker.

    Without a country hint, US states win (the common cold-email case) and
    Indian/UK region names still resolve.  With a hint of CA/AU/IN/UK the
    matching table is tried first -- this is what disambiguates e.g.
    ``state="WA"`` (Washington vs Western Australia) and ``state="IN"``
    (Indiana vs India, the latter only via the country field).
    """
    cleaned = _clean_place(state)
    if not cleaned:
        return None
    hint = _clean_place(country_hint)

    def us() -> tuple[str, Literal["high", "medium"]] | None:
        tz = _US_STATE_TIMEZONES.get(cleaned)
        if tz is None:
            return None
        return tz, "medium" if cleaned in _US_SPLIT_STATES else "high"

    def ca() -> tuple[str, Literal["high", "medium"]] | None:
        tz = _CA_PROVINCE_TIMEZONES.get(cleaned)
        return (tz, "high") if tz else None

    def au() -> tuple[str, Literal["high", "medium"]] | None:
        tz = _AU_STATE_TIMEZONES.get(cleaned)
        return (tz, "high") if tz else None

    def india() -> tuple[str, Literal["high", "medium"]] | None:
        return ("Asia/Kolkata", "high") if cleaned in _INDIAN_STATES else None

    def uk() -> tuple[str, Literal["high", "medium"]] | None:
        return ("Europe/London", "high") if cleaned in _UK_NATIONS else None

    if hint in ("ca", "canada"):
        order = (ca, us, au, india, uk)
    elif hint in ("au", "australia"):
        order = (au, us, ca, india, uk)
    elif hint in ("in", "ind", "india"):
        order = (india, us, ca, au, uk)
    elif hint in ("uk", "gb", "gbr", "united kingdom", "great britain", "britain"):
        order = (uk, us, ca, au, india)
    else:
        order = (us, india, uk, ca, au)
    for resolver in order:
        found = resolver()
        if found is not None:
            return found
    return None


def _timezone_from_country(
    country: object,
) -> tuple[str, Literal["high", "medium"]] | None:
    cleaned = _clean_place(country)
    tz = _COUNTRY_TIMEZONES.get(cleaned)
    if tz is None:
        return None
    return tz, "medium" if cleaned in _MULTI_ZONE_COUNTRIES else "high"


def _timezone_from_free_text(text: object) -> str | None:
    """Best-effort scan of a free-text location ("Austin, TX", "London, UK").

    Longest known place names are matched first on word boundaries, then
    trailing 2-letter codes are tried as US state / country codes.
    """
    if not isinstance(text, str) or not text.strip():
        return None
    cleaned = _clean_place(text.replace(",", " "))
    if not cleaned:
        return None
    # Explicit timezone embedded in the text, e.g. "Remote (EST)".
    for token in cleaned.split():
        if token in _TIMEZONE_ABBREVIATIONS and len(token) >= 3:
            return _TIMEZONE_ABBREVIATIONS[token]
    known: dict[str, str] = {}
    known.update(_CITY_TIMEZONES)
    for name, tz in _US_STATE_TIMEZONES.items():
        if len(name) > 2:
            known.setdefault(name, tz)
    for name in _INDIAN_STATES:
        known.setdefault(name, "Asia/Kolkata")
    for name in _UK_NATIONS:
        known.setdefault(name, "Europe/London")
    for name, tz in _COUNTRY_TIMEZONES.items():
        if len(name) > 2:
            known.setdefault(name, tz)
    for name in sorted(known, key=len, reverse=True):
        if re.search(rf"(?<![a-z]){re.escape(name)}(?![a-z])", cleaned):
            return known[name]
    # Trailing codes: "austin tx", "london uk", "mumbai in".
    tokens = cleaned.split()
    for token in reversed(tokens):
        if len(token) == 2:
            state_hit = _US_STATE_TIMEZONES.get(token)
            if state_hit:
                return state_hit
            country_hit = _COUNTRY_TIMEZONES.get(token)
            if country_hit:
                return country_hit
    return None


def infer_recipient_timezone(
    *,
    state: str | None = None,
    country: str | None = None,
    custom_fields: Mapping[str, object] | None = None,
) -> TimezoneInference | None:
    """Infer a recipient's timezone from whatever location data exists.

    Priority order (first hit wins):

    1. an explicit timezone in ``custom_fields`` (keys like ``timezone``,
       ``tz``, ``recipient_timezone``; IANA name, abbreviation, or UTC
       offset);
    2. the ``state`` argument (US states by code or name, Indian states,
       UK nations, Canadian provinces, Australian states -- ``country``
       breaks ties such as WA/IN/CA);
    3. the ``country`` argument (ISO-2 or common name; UK -> Europe/London,
       IN -> Asia/Kolkata, US -> America/New_York at medium confidence);
    4. state/region, then country, inside ``custom_fields``;
    5. a free-text ``location``/``city``/``address`` custom field, scanned
       for known city/state/country names at low confidence.

    Returns None when nothing usable is present -- callers should fall back
    to their campaign/default timezone rather than guessing.  Custom-field
    keys are matched case-insensitively with spaces/underscores ignored.
    """
    fields: dict[str, object] = {}
    if custom_fields:
        for key, value in custom_fields.items():
            if isinstance(key, str):
                fields[re.sub(r"[\s_]+", "_", key.strip().lower())] = value

    for key in _CUSTOM_TIMEZONE_KEYS:
        normalised_key = re.sub(r"[\s_]+", "_", key)
        if normalised_key in fields:
            parsed = _parse_explicit_timezone(fields[normalised_key])
            if parsed is not None:
                tz, confidence = parsed
                return TimezoneInference(
                    timezone=tz,
                    source="custom_timezone",
                    matched_value=str(fields[normalised_key]),
                    confidence=confidence,
                )

    if state:
        found = _timezone_from_state(state, country or "")
        if found is not None:
            tz, confidence = found
            return TimezoneInference(tz, "state", str(state), confidence)

    if country:
        found_country = _timezone_from_country(country)
        if found_country is not None:
            tz, confidence = found_country
            return TimezoneInference(tz, "country", str(country), confidence)

    custom_country = next(
        (fields[k] for k in _CUSTOM_COUNTRY_KEYS if fields.get(k)), None
    )
    for key in _CUSTOM_STATE_KEYS:
        if fields.get(key):
            found = _timezone_from_state(
                fields[key], str(custom_country or country or "")
            )
            if found is not None:
                tz, confidence = found
                return TimezoneInference(
                    tz, "custom_state", str(fields[key]), confidence
                )
    if custom_country:
        found_country = _timezone_from_country(custom_country)
        if found_country is not None:
            tz, confidence = found_country
            return TimezoneInference(
                tz, "custom_country", str(custom_country), confidence
            )

    for key in _CUSTOM_LOCATION_KEYS:
        if fields.get(key):
            tz = _timezone_from_free_text(fields[key])
            if tz is not None:
                return TimezoneInference(
                    tz, "custom_location", str(fields[key]), "low"
                )
    return None


# ---------------------------------------------------------------------------
# Positive-reply draft generator (draft only -- never sends)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PositiveReplyDraft:
    """A reply draft for a human to review, edit, and send manually.

    ``requires_review`` is always True and ``send_automatically`` always
    False: this module has no sending capability at all, and the flags make
    that contract explicit for any UI/automation that consumes the draft.
    """

    body: str
    subject_suggestion: str | None
    requires_review: bool = True
    send_automatically: bool = False


def _clean_inline(value: str | None, *, max_length: int = 200) -> str:
    """Collapse a value to one safe line (no newlines / runaway length)."""
    if not value:
        return ""
    cleaned = re.sub(r"\s+", " ", str(value)).strip()
    return cleaned[:max_length].rstrip()


def _first_name(name: str | None) -> str:
    cleaned = _clean_inline(name, max_length=80)
    if not cleaned:
        return ""
    # Drop honorifics so "Dr. Sarah Lee" greets as "Sarah".
    parts = [p for p in cleaned.split(" ") if p.rstrip(".").lower() not in {
        "dr", "mr", "mrs", "ms", "miss", "prof",
    }]
    return parts[0] if parts else ""


def _join_times(times: Sequence[str]) -> str:
    cleaned = [_clean_inline(t, max_length=80) for t in times]
    cleaned = [t for t in cleaned if t]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    if len(cleaned) == 2:
        return f"{cleaned[0]} or {cleaned[1]}"
    return ", ".join(cleaned[:-1]) + f", or {cleaned[-1]}"


def generate_positive_reply_draft(
    *,
    recipient_name: str | None = None,
    sender_name: str | None = None,
    topic: str | None = None,
    proposed_times: Sequence[str] = (),
    booking_link: str | None = None,
    original_subject: str | None = None,
    variant: int = 0,
) -> PositiveReplyDraft:
    """Draft a short, human-sounding reply to a positive/interested reply.

    The draft acknowledges the reply first, keeps sentences simple, offers
    a short call with concrete times and/or a booking link when supplied,
    and otherwise asks what time works.  It is *only* text: nothing is
    sent, queued, or stored, and the result is flagged
    ``requires_review=True`` / ``send_automatically=False`` so a human
    always approves the exact wording before it goes out.

    Args:
        recipient_name: Full name is fine; only the first name is used.
        sender_name: Sign-off name (first name used).  Omitted -> "Best"
            with no name line, so the reviewer fills it in.
        topic: What they replied about, e.g. "booking more meetings for
            your agency".  Woven in lightly; safe to omit.
        proposed_times: Human time strings, e.g. ("Tue 10am ET",
            "Wed 2pm ET").  Callers format timezones themselves.
        booking_link: Optional scheduling URL.
        original_subject: Thread subject; the suggestion adds a single
            "Re: " prefix (never "Re: Re:").
        variant: 0, 1 or 2 select slightly different openers (taken modulo
            3) so repeated drafts do not all read identically.
    """
    first = _first_name(recipient_name)
    sender_first = _first_name(sender_name)
    topic_clean = _clean_inline(topic).rstrip(".")
    times_text = _join_times(proposed_times)
    link = _clean_inline(booking_link, max_length=500)

    greeting = f"Hi {first}," if first else "Hi there,"
    openers = (
        "Thanks for getting back to me, appreciate it.",
        "Thanks for the reply, really appreciate it.",
        "Appreciate you getting back to me.",
    )
    opener = openers[variant % len(openers)]

    lines = [greeting, "", opener, ""]
    if topic_clean:
        lines.append(
            f"Happy to walk you through {topic_clean} on a quick call, "
            "should only take 15 mins."
        )
    else:
        lines.append(
            "Happy to walk you through it on a quick call, "
            "should only take 15 mins."
        )
    lines.append("")
    if times_text:
        lines.append(f"Would {times_text} work for you?")
    elif not link:
        lines.append("What time works best for you this week?")
    if link:
        if times_text:
            lines.append("")
            lines.append(f"If neither works, feel free to grab a time here: {link}")
        else:
            lines.append(f"Feel free to grab a time that suits you here: {link}")
    lines.append("")
    lines.append("Best,")
    if sender_first:
        lines.append(sender_first)

    subject_suggestion: str | None = None
    subject_clean = _clean_inline(original_subject)
    if subject_clean:
        subject_suggestion = (
            subject_clean
            if subject_clean.lower().startswith("re:")
            else f"Re: {subject_clean}"
        )

    return PositiveReplyDraft(
        body="\n".join(lines),
        subject_suggestion=subject_suggestion,
    )


# ---------------------------------------------------------------------------
# Email classification (free / disposable / role-based)
# ---------------------------------------------------------------------------

# Small, original starter lists -- intentionally not exhaustive.  Callers
# with a verification provider should treat that as the source of truth and
# use these only as a cheap pre-filter; extra_* arguments extend the lists.
FREE_EMAIL_DOMAINS: frozenset[str] = frozenset({
    "gmail.com", "googlemail.com",
    "yahoo.com", "yahoo.co.uk", "yahoo.in", "ymail.com", "rocketmail.com",
    "outlook.com", "hotmail.com", "hotmail.co.uk", "live.com", "msn.com",
    "icloud.com", "me.com", "mac.com",
    "aol.com", "proton.me", "protonmail.com", "gmx.com", "gmx.net",
    "mail.com", "yandex.com", "yandex.ru", "zoho.com", "rediffmail.com",
    "inbox.com",
})

DISPOSABLE_EMAIL_DOMAINS: frozenset[str] = frozenset({
    "mailinator.com", "guerrillamail.com", "guerrillamailblock.com",
    "10minutemail.com", "tempmail.com", "temp-mail.org", "throwaway.email",
    "yopmail.com", "getnada.com", "sharklasers.com", "trashmail.com",
    "fakeinbox.com", "dispostable.com", "maildrop.cc", "mintemail.com",
    "mohmal.com", "tempinbox.com", "burnermail.io", "inboxkitten.com",
})

# Local parts that indicate a shared/role inbox rather than a person.
# Matching ignores separators and plus-tags: "no-reply", "no.reply" and
# "sales+leads" all match; "salesforce" and "john.info" do not.
ROLE_LOCAL_PARTS: frozenset[str] = frozenset({
    "info", "sales", "support", "hello", "contact", "admin", "administrator",
    "marketing", "team", "office", "enquiries", "inquiries", "enquiry",
    "inquiry", "help", "billing", "accounts", "accounting", "finance", "hr",
    "jobs", "careers", "recruiting", "press", "media", "legal", "privacy",
    "security", "abuse", "postmaster", "webmaster", "hostmaster", "noreply",
    "donotreply", "no-reply", "notifications", "notification", "alerts",
    "orders", "order", "service", "services", "customerservice",
    "customercare", "feedback", "general", "mail", "email", "inbox",
    "reception", "booking", "bookings", "reservations", "partners",
    "partnerships", "business", "growth", "founders",
})

_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+"
    r"(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
    r"@"
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"[A-Za-z]{2,}$"
)


@dataclass(frozen=True)
class EmailClassification:
    """Classification of one email address (never raises on bad input).

    ``is_business_domain`` means "looks like a company domain": valid
    format and neither a free provider nor disposable.  It says nothing
    about deliverability -- pair it with real verification before sending.
    ``categories`` is a tuple drawn from ``invalid``, ``free``, ``disposable``,
    ``role``, ``business``; ``reasons`` explains each hit in plain words.
    """

    email: str
    local_part: str | None
    domain: str | None
    is_valid_format: bool
    is_free_provider: bool
    is_disposable: bool
    is_role_based: bool
    is_business_domain: bool
    categories: tuple[str, ...]
    reasons: tuple[str, ...]


def normalize_email(email: object) -> str:
    """Strip whitespace and lower-case an email value ('' for non-strings)."""
    if not isinstance(email, str):
        return ""
    return email.strip().lower()


def email_domain(email: object) -> str | None:
    """Domain part of an email address, or None if there is no usable '@'."""
    normalised = normalize_email(email)
    if normalised.count("@") != 1:
        return None
    domain = normalised.rsplit("@", 1)[1].strip().rstrip(".")
    return domain or None


def _domain_matches(domain: str, listed: Iterable[str]) -> bool:
    """True if domain equals a listed domain or is a subdomain of one."""
    return any(domain == item or domain.endswith("." + item) for item in listed)


def _is_role_local_part(local_part: str, role_parts: Iterable[str]) -> bool:
    base = local_part.split("+", 1)[0]  # drop plus-tag: sales+leads -> sales
    joined = re.sub(r"[._-]+", "", base)
    first_token = re.split(r"[._-]+", base, maxsplit=1)[0]
    normalised_roles = {re.sub(r"[._-]+", "", r.lower()) for r in role_parts}
    return joined in normalised_roles or first_token in normalised_roles


def classify_email(
    email: object,
    *,
    extra_free_domains: Iterable[str] = (),
    extra_disposable_domains: Iterable[str] = (),
    extra_role_local_parts: Iterable[str] = (),
) -> EmailClassification:
    """Classify an email as free / disposable / role-based / business.

    Pure string checks against the small built-in lists plus any caller
    extras; no DNS or network lookups.  Invalid input returns
    ``is_valid_format=False`` with all flags False instead of raising, so
    bulk list cleaning can classify every row uniformly.
    """
    normalised = normalize_email(email)
    if not normalised or not _EMAIL_RE.match(normalised):
        return EmailClassification(
            email=normalised,
            local_part=None,
            domain=email_domain(normalised),
            is_valid_format=False,
            is_free_provider=False,
            is_disposable=False,
            is_role_based=False,
            is_business_domain=False,
            categories=("invalid",),
            reasons=("not a valid email format",),
        )

    local_part, domain = normalised.rsplit("@", 1)
    free_domains = FREE_EMAIL_DOMAINS | {
        d.strip().lower().lstrip("@") for d in extra_free_domains if d and d.strip()
    }
    disposable_domains = DISPOSABLE_EMAIL_DOMAINS | {
        d.strip().lower().lstrip("@")
        for d in extra_disposable_domains
        if d and d.strip()
    }
    role_parts = ROLE_LOCAL_PARTS | {
        r.strip().lower() for r in extra_role_local_parts if r and r.strip()
    }

    is_free = _domain_matches(domain, free_domains)
    is_disposable = _domain_matches(domain, disposable_domains)
    is_role = _is_role_local_part(local_part, role_parts)
    is_business = not is_free and not is_disposable

    categories: list[str] = []
    reasons: list[str] = []
    if is_disposable:
        categories.append("disposable")
        reasons.append(f"{domain} is a known disposable/temporary provider")
    if is_free:
        categories.append("free")
        reasons.append(f"{domain} is a free email provider")
    if is_role:
        categories.append("role")
        reasons.append(f"{local_part}@ is a shared/role inbox, not a person")
    if is_business:
        categories.append("business")
        reasons.append(f"{domain} looks like a business domain")

    return EmailClassification(
        email=normalised,
        local_part=local_part,
        domain=domain,
        is_valid_format=True,
        is_free_provider=is_free,
        is_disposable=is_disposable,
        is_role_based=is_role,
        is_business_domain=is_business,
        categories=tuple(categories),
        reasons=tuple(reasons),
    )


def is_free_email(
    email: object, *, extra_free_domains: Iterable[str] = ()
) -> bool:
    """True for free-provider addresses (gmail.com, outlook.com, ...)."""
    return classify_email(
        email, extra_free_domains=extra_free_domains
    ).is_free_provider


def is_disposable_email(
    email: object, *, extra_disposable_domains: Iterable[str] = ()
) -> bool:
    """True for known disposable/temporary addresses."""
    return classify_email(
        email, extra_disposable_domains=extra_disposable_domains
    ).is_disposable


def is_role_email(
    email: object, *, extra_role_local_parts: Iterable[str] = ()
) -> bool:
    """True for role inboxes (info@, sales@, no-reply@, ...)."""
    return classify_email(
        email, extra_role_local_parts=extra_role_local_parts
    ).is_role_based
