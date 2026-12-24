"""Background workers: campaign sender + IMAP reply sync."""
import asyncio
import hashlib
import logging
import random
import os
import re
from dataclasses import dataclass, field
from datetime import timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from lib import mailer
from lib.human_sending import (GuardrailConfig, evaluate_inbox_guardrail,
    generate_positive_reply_draft, imap_auth_decision, infer_recipient_timezone,
    is_holiday, ramp_back_limits, varied_daily_volume)
from lib.provider import detect_email_providers, matching_mode, routing_bucket, sender_provider
from lib.slack import send_hot_reply_notification
from lib.db import db
from lib.ramp import effective_daily_limit
from lib.util import new_id, new_unsub_token, now, start_of_today
from routers.crm import sync_inbound_reply_to_crm, sync_outreach_lead_to_crm

log = logging.getLogger("engine")
OOO_RE = re.compile(r"out of (the )?office|automatic reply|auto(-| )?reply|on vacation|on leave", re.I)
NOT_RE = re.compile(r"not interested|no thanks|no, thanks|remove me|unsubscribe|stop emailing|take me off|don'?t contact|not a fit|not looking", re.I)
WRONG_RE = re.compile(r"not the right person|wrong person|no longer (work|with)|reach out to (our|my)", re.I)
MEETING_RE = re.compile(r"\b(booked|scheduled|calendar invite|send (me |over )?an? invite|see you (on|then)|(monday|tuesday|wednesday|thursday|friday) at \d|works for me|let'?s (meet|talk|chat|connect|do it)|happy to (chat|talk|meet|jump)|book(ed)? a (slot|time|call|meeting))", re.I)
INTEREST_RE = re.compile(r"\b(interested|sounds (good|great|interesting)|tell me more|send (over )?(more )?(info|details|pricing|case stud)|pricing|how much|curious|open to|keen|let me know more|what does .* look like|demo)\b", re.I)
HOT_LABELS = {"interested", "meeting_booked"}

# Per-tick sending bounds. Campaigns are served round-robin in small slices
# (see send_tick) so no single campaign can claim every ready inbox before
# the next campaign gets a turn; each campaign still sends at most
# MAX_SENDS_PER_CAMPAIGN_TICK emails per tick, as before.
MAX_SENDS_PER_CAMPAIGN_TICK = 25
CAMPAIGN_SLICE_SIZE = 2
# Consecutive transient/sender-block failures in one tick that trip the
# circuit breaker and stop the tick instead of burning more inboxes.
TRANSIENT_FAILURE_CIRCUIT_LIMIT = 5
# Consecutive auth failures before an inbox is marked status="error".
AUTH_FAILURE_LIMIT = 3
# Cooldown applied to an inbox (and retry delay for the lead) after a
# transient or sender-block failure.
SEND_FAILURE_BACKOFF_MINUTES = 30


@dataclass
class TickState:
    """State shared by every campaign served in one send tick.

    Sender dicts and remaining daily capacity are shared by reference so a
    send (and its cooldown) by one campaign is immediately visible to the
    next campaign in the same tick, even though each campaign fetched its
    own sender list. Also carries the transient-failure circuit breaker.
    """

    senders_by_id: dict = field(default_factory=dict)
    capacity: dict = field(default_factory=dict)
    domain_capacity: dict = field(default_factory=dict)
    guardrail_checked: set = field(default_factory=set)
    transient_failure_streak: int = 0
    circuit_open: bool = False

    def record_success(self) -> None:
        self.transient_failure_streak = 0

    def record_transient_failure(self) -> bool:
        """Count a transient failure; return True if the breaker just tripped."""
        self.transient_failure_streak += 1
        if self.transient_failure_streak >= TRANSIENT_FAILURE_CIRCUIT_LIMIT:
            self.circuit_open = True
        return self.circuit_open


@dataclass
class CampaignRun:
    """One campaign's prepared queue for a tick, consumed in slices."""

    campaign: dict
    steps: list
    budget: int
    senders: list
    leads: list
    workspace_signature: str = ""
    index: int = 0
    sent_now: int = 0

    @property
    def exhausted(self) -> bool:
        return self.index >= len(self.leads) or self.sent_now >= min(self.budget, MAX_SENDS_PER_CAMPAIGN_TICK)


_ENHANCED_CODE_RE = re.compile(r"\b([245]\.\d{1,3}\.\d{1,3})\b")
_SMTP_CODE_RE = re.compile(r"\b([245]\d\d)\b")

_AUTH_PHRASES = (
    "authentication failed", "authentication unsuccessful", "invalid credentials",
    "bad credentials", "app password", "authorization expired", "authorization was rejected",
    "reconnect this gmail", "login failed", "username and password not accepted",
)
_SENDER_BLOCK_PHRASES = (
    "sender address blocked", "sender blocked", "blocked for abuse", "message blocked",
    "blocked due to spam", "spam content", "policy violation", "poor reputation",
    "blacklisted", "blocklisted", "dnsbl", "daily sending quota", "sending quota exceeded",
    "quota exceeded", "rate limit exceeded for sender",
)
_RECIPIENT_PHRASES = (
    "user unknown", "unknown user", "no such user", "no such recipient",
    "mailbox not found", "address not found", "recipient not found",
    "invalid recipient", "recipient address rejected: user unknown",
    "mailbox unavailable", "user not local", "account does not exist",
    "no mailbox here", "invalid mailbox",
)
_TRANSIENT_PHRASES = (
    "timeout", "timed out", "connection", "temporarily", "temporary failure",
    "try again", "greylist", "graylist", "dns", "could not reach", "gateway",
    "rate limit", "too many requests", "throttl", "mailbox full", "over quota",
    "service unavailable", "server busy", "deferred",
)


def classify_send_error(error: str | Exception) -> str:
    """Classify an SMTP send failure.

    Returns one of:
    - "recipient": the recipient address is permanently bad; suppress it.
    - "sender_block": the receiving server rejected us (policy/reputation/
      quota); never suppress the lead for this.
    - "auth": sender credentials/authorization problem.
    - "transient": temporary/infrastructure failure; retry later.

    Anything unrecognised is "transient" — the safe default, since it neither
    suppresses a possibly-good lead nor permanently errors an inbox.
    """
    err = str(error).lower()
    enhanced = set(_ENHANCED_CODE_RE.findall(err))
    codes = set(_SMTP_CODE_RE.findall(err))

    if "535" in codes or "530" in codes or "5.7.8" in enhanced or any(p in err for p in _AUTH_PHRASES):
        return "auth"
    # 5.7.x is policy/security rejection of the sender/message, not a bad
    # recipient (5.7.8 auth handled above). Sender-block wording wins even
    # when it arrives with a 550, e.g. Gmail "554 5.7.1 Sender address blocked".
    if any(code.startswith("5.7.") for code in enhanced) or any(p in err for p in _SENDER_BLOCK_PHRASES):
        return "sender_block"
    if enhanced & {"5.1.1", "5.1.2", "5.1.3", "5.1.4", "5.2.1", "5.5.0"}:
        return "recipient"
    if any(p in err for p in _RECIPIENT_PHRASES):
        return "recipient"
    # 553 is a mailbox-name/recipient syntax rejection in practice here.
    if "553" in codes or "551" in codes:
        return "recipient"
    if codes & {"421", "450", "451", "452", "454"} or enhanced & {"4.2.2", "5.2.2"}:
        return "transient"
    if any(p in err for p in _TRANSIENT_PHRASES):
        return "transient"
    # Bare 550/554 and anything else unknown: do not suppress the lead and do
    # not permanently error the inbox on an ambiguous error.
    return "transient"


async def record_sender_send_failure(sender: dict, category: str, err: str) -> None:
    """Record a send failure against an inbox without burning it on one error.

    Transient/sender-block failures only cool the inbox down. Auth failures
    mark the inbox status="error" after AUTH_FAILURE_LIMIT consecutive
    failures. Counts live on the sender document so they survive restarts.
    """
    consecutive = int(sender.get("consecutive_send_failures") or 0) + 1
    auth_failures = int(sender.get("auth_failure_count") or 0) + (1 if category == "auth" else 0)
    sender["consecutive_send_failures"] = consecutive
    sender["auth_failure_count"] = auth_failures
    sender["last_error"] = err
    sender["next_available_at"] = now() + timedelta(minutes=SEND_FAILURE_BACKOFF_MINUTES)
    update = {
        "consecutive_send_failures": consecutive,
        "auth_failure_count": auth_failures,
        "last_error": err,
        "last_error_at": now(),
        "next_available_at": sender["next_available_at"],
    }
    if category == "auth" and auth_failures >= AUTH_FAILURE_LIMIT:
        sender["status"] = "error"
        update["status"] = "error"
    await db.senders.update_one({"id": sender["id"]}, {"$set": update})


async def record_sender_send_success(sender: dict) -> None:
    """Clear failure counters after a successful send (only writes if needed)."""
    if sender.get("consecutive_send_failures") or sender.get("auth_failure_count"):
        sender["consecutive_send_failures"] = 0
        sender["auth_failure_count"] = 0
        await db.senders.update_one(
            {"id": sender["id"]},
            {"$set": {"consecutive_send_failures": 0, "auth_failure_count": 0, "last_error": ""}},
        )


def classify_reply(subject: str, body: str) -> str | None:
    """Keyword triage of an inbound reply → thread label (None = leave unlabeled)."""
    text = f"{subject}\n{body[:1500]}"
    if OOO_RE.search(text):
        return "out_of_office"
    if NOT_RE.search(text):
        return "not_interested"
    if WRONG_RE.search(text):
        return "wrong_person"
    if MEETING_RE.search(text):
        return "meeting_booked"
    if INTEREST_RE.search(text):
        return "interested"
    return None


def reply_suppression_operation(user_id: str, email: str, at):
    """Return the user-scoped, cross-campaign lead update for any inbound reply."""
    return (
        {"user_id": user_id, "email": email.strip().lower(), "status": {"$nin": ["bounced", "unsubscribed"]}},
        {"$set": {"status": "replied", "next_send_at": None, "replied_at": at}},
    )


_MONTHS = {m: i + 1 for i, m in enumerate(
    ("january", "february", "march", "april", "may", "june", "july",
     "august", "september", "october", "november", "december"))}
_WEEKDAYS = {d: i for i, d in enumerate(
    ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"))}


def parse_ooo_resume(body: str, at):
    """Best-effort return date from an OOO reply; default +7 days, capped 60."""
    from datetime import datetime, timezone
    text = (body or "").lower()
    resume = None
    m = re.search(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", text)
    if m:
        try:
            resume = datetime(int(m.group(1)), int(m.group(2)), int(m.group(3)), tzinfo=timezone.utc)
        except ValueError:
            resume = None
    if resume is None:
        m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(" + "|".join(_MONTHS) + r")\b", text)
        if m:
            year = at.year + (1 if _MONTHS[m.group(2)] < at.month else 0)
            try:
                resume = datetime(year, _MONTHS[m.group(2)], int(m.group(1)), tzinfo=timezone.utc)
            except ValueError:
                resume = None
    if resume is None:
        m = re.search(r"\b(" + "|".join(_MONTHS) + r")\s+(\d{1,2})(?:st|nd|rd|th)?\b", text)
        if m:
            year = at.year + (1 if _MONTHS[m.group(1)] < at.month else 0)
            try:
                resume = datetime(year, _MONTHS[m.group(1)], int(m.group(2)), tzinfo=timezone.utc)
            except ValueError:
                resume = None
    if resume is None:
        m = re.search(r"\b(?:until|back on|return(?:ing)? on)\s+(" + "|".join(_WEEKDAYS) + r")\b", text)
        if m:
            delta = (_WEEKDAYS[m.group(1)] - at.weekday()) % 7 or 7
            resume = at + timedelta(days=delta)
    if resume is None:
        resume = at + timedelta(days=7)
    # Resume the day after they return, never in the past, never absurdly far.
    resume = resume + timedelta(days=1)
    return max(at + timedelta(days=1), min(resume, at + timedelta(days=60)))


def classify_dsn(body: str, subject: str = "") -> str:
    """Classify a delivery-status notice: hard | soft | sender_block | unknown."""
    text = f"{subject}\n{body or ''}"
    status_lines = " ".join(re.findall(r"(?im)^\s*(?:Status|Diagnostic-Code|X-.*?(?:Code|Status))\s*:.*$", text))
    category = classify_send_error(status_lines or text)
    if category == "recipient":
        return "hard"
    if category in ("sender_block", "auth"):
        return "sender_block"
    # classify_send_error defaults unknown -> transient; distinguish a real
    # soft signal (4.x code / mailbox full / greylist) from no signal at all.
    if re.search(r"\b4\.\d{1,3}\.\d{1,3}\b|\b4\d\d\b|mailbox full|over quota|greylist|graylist|temporar|try again|deferred", text, re.I):
        return "soft"
    if re.search(r"\b5\.\d{1,3}\.\d{1,3}\b|\b5\d\d\b", text):
        return "soft"  # ambiguous 5xx: retry-limited, never instant-suppress
    return "unknown"


async def check_bounce_guardrail(user_id: str, campaign_id: str) -> bool:
    """Auto-pause a campaign whose hard-bounce rate spikes. Returns True if paused."""
    sent = await db.messages.count_documents({"campaign_id": campaign_id})
    if sent < BOUNCE_GUARDRAIL_MIN_SENT:
        return False
    bounced = await db.messages.count_documents({"campaign_id": campaign_id, "bounced": True})
    rate = bounced / sent if sent else 0
    if rate <= BOUNCE_GUARDRAIL_RATE:
        return False
    result = await db.campaigns.update_one(
        {"id": campaign_id, "user_id": user_id, "status": "active"},
        {"$set": {"status": "paused", "guardrail_paused_at": now(),
                  "guardrail_reason": f"Auto-paused: bounce rate {rate:.1%} ({bounced}/{sent}) exceeds {BOUNCE_GUARDRAIL_RATE:.0%}"}})
    if getattr(result, "modified_count", 0):
        log.warning("bounce guardrail paused campaign=%s rate=%.3f sent=%s bounced=%s",
                    campaign_id, rate, sent, bounced)
        notifications = getattr(db, "notifications", None)
        if notifications is not None:
            await notifications.insert_one({
                "id": new_id(), "user_id": user_id, "thread_id": "", "label": "bounce_guardrail",
                "contact_name": "", "company": "", "campaign_name": "",
                "snippet": f"Campaign auto-paused: bounce rate {rate:.1%} ({bounced}/{sent}).",
                "created_at": now(), "read": False})
        return True
    return False


async def notify_hot_reply(user_id: str, thread_id: str, label: str, contact_name: str, company: str,
                           snippet: str, campaign_id: str) -> None:
    camp = await db.campaigns.find_one({"id": campaign_id}, {"_id": 0, "name": 1}) or {}
    await db.notifications.insert_one({
        "id": new_id(), "user_id": user_id, "thread_id": thread_id, "label": label,
        "contact_name": contact_name, "company": company, "snippet": snippet,
        "campaign_name": camp.get("name", ""), "created_at": now(), "read": False,
    })
BOUNCE_FROM = ("mailer-daemon", "postmaster")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
DSN_RECIPIENT_RE = re.compile(r"(?im)^\s*(?:Final-Recipient|Original-Recipient|X-Failed-Recipients|Failed-Recipient|Original-Rcpt-To|X-Original-To)\s*:\s*(?:rfc822\s*;\s*)?([^\s;<>\\]+@[^\s;<>\\]+)")
BOUNCE_NARRATIVE_RE = re.compile(
    r"(?i)(?:your message to|your message (?:wasn't|was not) delivered to|"
    r"message to|email to|delivery to|"
    r"could not be delivered to|couldn't be delivered to|was not delivered to|"
    r"couldn't be found|could not be found|address not found|"
    r"failed to deliver to|undeliverable to|recipient address(?:\s+\S+){0,3}?)"
    r"\s*[<\"']?([A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,})",
)
AB_MIN_SENDS = int(os.environ.get("AB_MIN_SENDS", "100"))  # per variant before a winner is picked
AB_MIN_REPLIES = int(os.environ.get("AB_MIN_REPLIES", "5"))  # total replies before locking a winner
BOUNCE_GUARDRAIL_RATE = float(os.environ.get("BOUNCE_GUARDRAIL_RATE", "0.05"))
BOUNCE_GUARDRAIL_MIN_SENT = int(os.environ.get("BOUNCE_GUARDRAIL_MIN_SENT", "100"))
SOFT_BOUNCE_LIMIT = 3
SEND_CLAIM_TTL_MINUTES = 15
# Human, short footer for plain-text mail. The token identifies the
# message server-side; old long /api/u/<message-id> links keep working.
# Generated path is /api/u/<token>: the app domain already rewrites
# /api/* to the backend, while a root /u/* rewrite is not deployed.
UNSUB_FOOTER = "\n\nDon't want these emails? Unsubscribe: {url}"


def base_url() -> str:
    """Absolute public origin used in email tracking links and pixels.

    Email clients cannot reliably load relative image URLs. Use the backend public
    URL as a production fallback so the tracking pixel is reachable even when
    PUBLIC_BASE_URL / APP_URL have not been configured in Render.
    """
    configured = (os.environ.get("PUBLIC_BASE_URL") or os.environ.get("APP_URL") or "").strip()
    if configured.startswith(("https://", "http://")):
        # Origin only: tracking paths are appended as /api/... and the
        # frontend static site rewrites /api/* to the backend (render.yaml),
        # so PUBLIC_BASE_URL=https://app.rohenceflow.com works end to end.
        from urllib.parse import urlparse
        parsed = urlparse(configured)
        return f"{parsed.scheme}://{parsed.netloc}"
    return "https://outreachforge.onrender.com"


async def sent_today(sender_id: str) -> int:
    return await db.messages.count_documents({"sender_id": sender_id, "sent_at": {"$gte": start_of_today()}})


async def deliver(sender: dict, to: str, subject: str, html: str, text: str, in_reply_to: str | None,
                  unsubscribe_url: str | None = None, plain_only: bool = True) -> str:
    """Real SMTP for real senders; demo senders simulate delivery."""
    if sender.get("status") == "demo":
        return f"<{new_id()}@{sender['email'].split('@')[-1]}>"
    return await asyncio.to_thread(mailer.send_email, sender, to, subject, html, text, in_reply_to, unsubscribe_url, plain_only)


async def pick_variant(c: dict, idx: int, step: dict) -> str:
    """A/B test (subject and/or body): split evenly, then lock in the higher reply rate (opens are machine-inflated)."""
    if not (step.get("subject_b") or "").strip() and not (step.get("body_b") or "").strip():
        return "a"
    winner, sent = await decide_winner(c, idx, step)
    if winner:
        return winner
    return "a" if sent["a"] <= sent["b"] else "b"


async def decide_winner(c: dict, idx: int, step: dict) -> tuple[str | None, dict]:
    """Lock in the higher-reply-rate variant once sample guards are met."""
    if step.get("ab_winner") in ("a", "b"):
        return step["ab_winner"], {"a": 0, "b": 0}
    base = {"campaign_id": c["id"], "step_index": idx}
    sent = {v: await db.messages.count_documents({**base, "variant": v}) for v in ("a", "b")}
    if min(sent.values()) < AB_MIN_SENDS:
        return None, sent
    replied = {v: await db.messages.count_documents({**base, "variant": v, "replied_at": {"$ne": None}}) for v in ("a", "b")}
    if sum(replied.values()) < AB_MIN_REPLIES:
        return None, sent
    rate_a, rate_b = replied["a"] / sent["a"], replied["b"] / sent["b"]
    if rate_a == rate_b:
        return None, sent
    winner = "b" if rate_b > rate_a else "a"
    await db.campaigns.update_one({"id": c["id"]}, {"$set": {f"steps.{idx}.ab_winner": winner}})
    step["ab_winner"] = winner
    log.info("A/B winner for campaign %s step %s: %s", c["id"], idx + 1, winner)
    return winner, sent


async def unsubscribe_message(identifier: str) -> bool:
    """Unsubscribe by short token (new links) or message id (old long links).

    Suppression is workspace-wide and immediate: an unsubscribes row plus
    every lead with that email under the same user is marked unsubscribed.
    """
    m = await db.messages.find_one(
        {"$or": [{"id": identifier}, {"unsub_token": identifier}]}, {"_id": 0})
    if not m:
        return False
    await db.messages.update_one({"id": m["id"]}, {"$set": {"unsubscribed": True}})
    await db.unsubscribes.update_one(
        {"user_id": m["user_id"], "email": m["to_email"].lower()},
        {"$setOnInsert": {"id": new_id(), "at": now(), "campaign_id": m["campaign_id"]}}, upsert=True)
    await db.leads.update_many(
        {"user_id": m["user_id"], "email": m["to_email"].lower(), "status": {"$in": ["pending", "in_progress", "completed"]}},
        {"$set": {"status": "unsubscribed", "next_send_at": None}})
    async for lead in db.leads.find({"user_id": m["user_id"], "email": m["to_email"].lower()}, {"_id": 0}):
        await sync_outreach_lead_to_crm(m["user_id"], {**lead, "status": "unsubscribed"})
    return True


def zone(name: str | None) -> ZoneInfo | None:
    try:
        return ZoneInfo(name) if name else None
    except (ZoneInfoNotFoundError, ValueError):
        return None


def lead_tz(c: dict, lead: dict) -> ZoneInfo:
    if c.get("use_lead_timezone"):
        explicit = zone(lead.get("timezone"))
        if explicit:
            return explicit
        inferred = infer_recipient_timezone(custom_fields=lead.get("custom") or {})
        if inferred and zone(inferred.timezone):
            return zone(inferred.timezone)
    return zone(c.get("timezone")) or ZoneInfo("UTC")


def holiday_country(c: dict) -> str:
    country = str(c.get("holiday_country") or "").upper()
    if country in ("US", "UK", "IN", "NONE"):
        return country
    tz = str(c.get("timezone") or "")
    if tz in ("Europe/London",):
        return "UK"
    if tz in ("Asia/Kolkata", "Asia/Calcutta"):
        return "IN"
    return "US"


def start_offset(sender_id: str, day: str, max_minutes: int) -> int:
    """Stable per-inbox, per-day random delay (minutes) added to the window start."""
    if max_minutes <= 0:
        return 0
    return int(hashlib.sha256(f"{sender_id}:{day}".encode()).hexdigest(), 16) % (max_minutes + 1)


def sender_started(c: dict, sender: dict, lead: dict) -> bool:
    local = now().astimezone(lead_tz(c, lead))
    off = start_offset(sender["id"], local.date().isoformat(), int(c.get("random_start_minutes", 0)))
    return local.hour * 60 + local.minute >= c.get("send_start_hour", 0) * 60 + off


def in_send_window(c: dict, lead: dict) -> bool:
    """Sending calendar: allowed weekday + hour range, in the lead's timezone (if enabled) else the campaign's."""
    local = now().astimezone(lead_tz(c, lead))
    days = c.get("send_days")
    if days is not None and local.weekday() not in days:
        return False
    if c.get("skip_holidays", True):
        country = holiday_country(c)
        if country != "NONE":
            try:
                if is_holiday(country, local.date()):
                    return False
            except ValueError:
                pass
    return c.get("send_start_hour", 0) <= local.hour < c.get("send_end_hour", 24)


def gap_range(c: dict) -> tuple[int, int]:
    lo, hi = int(c.get("gap_min_minutes", 10)), int(c.get("gap_max_minutes", 15))
    return min(lo, hi), max(lo, hi)


def sender_ready(s: dict) -> bool:
    t = s.get("next_available_at")
    return t is None or t <= now()


def choose_sender(available: list[dict], assigned_sender_id: str | None,
                  capacity: dict[str, int], lead_provider: str | None = None,
                  provider_matching: str = "off") -> dict | None:
    """Pick a sender for one lead.

    The lead's original sender always wins when available (thread
    continuity). Otherwise the available sender with most remaining
    capacity wins, narrowed by provider matching for new leads:
    "prefer" tries same-provider inboxes first and falls back to any;
    "strict" only uses same-provider inboxes and returns None (the lead
    waits) when none is available. Unknown lead providers route as
    "other". Capacity/cooldown eligibility is the caller's job: only
    ready senders with capacity belong in ``available``.
    """
    if not available:
        return None
    if assigned_sender_id:
        original = next((s for s in available if s["id"] == assigned_sender_id), None)
        if original is not None:
            return original
    if provider_matching in ("prefer", "strict"):
        bucket = routing_bucket(lead_provider)
        matching = [s for s in available if sender_provider(s) == bucket]
        if matching:
            return max(matching, key=lambda sender: capacity.get(sender["id"], 0))
        if provider_matching == "strict":
            return None
    return max(available, key=lambda sender: capacity.get(sender["id"], 0))


def prioritize_due_leads(leads: list[dict], followup_priority: int) -> list[dict]:
    """Order an already-due queue by the configured follow-up share.

    0 means all new leads first; 100 means all follow-ups first.
    Intermediate values use a stable weighted interleave while preserving
    FIFO order within each group.
    """
    priority = max(0, min(100, int(followup_priority)))
    followups = [lead for lead in leads if (lead.get("current_step") or 0) > 0]
    new_leads = [lead for lead in leads if (lead.get("current_step") or 0) == 0]
    if not followups or not new_leads:
        return leads
    if priority == 0:
        return new_leads + followups
    if priority == 100:
        return followups + new_leads

    ordered: list[dict] = []
    fu_idx = nw_idx = 0
    while fu_idx < len(followups) or nw_idx < len(new_leads):
        # Weighted fair queuing: serve whichever group is furthest behind
        # its configured share. Ties go to new leads, so 50% strictly
        # alternates new/follow-up instead of bunching follow-ups.
        if fu_idx >= len(followups):
            ordered.append(new_leads[nw_idx])
            nw_idx += 1
        elif nw_idx >= len(new_leads):
            ordered.append(followups[fu_idx])
            fu_idx += 1
        elif (fu_idx + 1) / priority < (nw_idx + 1) / (100 - priority):
            ordered.append(followups[fu_idx])
            fu_idx += 1
        else:
            ordered.append(new_leads[nw_idx])
            nw_idx += 1
    return ordered


def bounce_suppression_required(lead: dict, has_bounced_message: bool = False) -> bool:
    """A bounce on any step permanently suppresses the lead from this sequence."""
    return lead.get("status") == "bounced" or has_bounced_message


async def suppress_bounced_recipient(user_id: str, email: str, lead_id: str | None = None) -> None:
    """Persist a workspace-wide hard-bounce suppression and stop every matching sequence."""
    normalized = (email or "").strip().lower()
    if not normalized:
        return
    email_filter = {"$regex": f"^{re.escape(normalized)}$", "$options": "i"}
    await db.bounce_suppressions.update_one(
        {"user_id": user_id, "email": normalized},
        {"$setOnInsert": {"id": new_id(), "user_id": user_id, "email": normalized, "created_at": now(), "reason": "hard_bounce"}},
        upsert=True,
    )
    await db.leads.update_many(
        {"user_id": user_id, "email": email_filter},
        {"$set": {"status": "bounced", "next_send_at": None}},
    )
    await db.messages.update_many(
        {"user_id": user_id, "to_email": email_filter},
        {"$set": {"bounced": True}},
    )
    if lead_id:
        await db.messages.update_many(
            {"user_id": user_id, "lead_id": lead_id},
            {"$set": {"bounced": True}},
        )


async def lead_has_bounced_message(user_id: str, email: str, lead_id: str) -> bool:
    normalized = (email or "").strip().lower()
    if not normalized:
        return False
    email_filter = {"$regex": f"^{re.escape(normalized)}$", "$options": "i"}
    if await db.bounce_suppressions.find_one({"user_id": user_id, "email": normalized}, {"_id": 1}):
        return True
    if await db.leads.find_one({"user_id": user_id, "email": email_filter, "status": "bounced"}, {"_id": 1}):
        return True
    if await db.messages.find_one({
        "user_id": user_id, "bounced": True,
        "$or": [{"lead_id": lead_id}, {"to_email": email_filter}],
    }, {"_id": 1}):
        return True
    return bool(await db.bounce_events.find_one({"user_id": user_id, "matched_recipients": normalized}, {"_id": 1}))


def _aware(dt):
    from datetime import timezone as _tz
    if dt is None:
        return None
    return dt.replace(tzinfo=_tz.utc) if getattr(dt, "tzinfo", None) is None else dt


async def evaluate_sender_guardrail(c: dict, sender: dict, tick: TickState) -> float:
    """Return volume factor for this sender (0 while resting).

    Rolling 14-day counts per inbox. Conservative thresholds from the
    campaign settings; a rest is persisted on the sender so every
    campaign honours it, then volume ramps back over 3 days.
    """
    if not c.get("inbox_guardrail_enabled", True) or sender.get("guardrail_enabled") is False:
        return 1.0
    n = now()
    rest_until = _aware(sender.get("guardrail_rest_until"))
    if rest_until and rest_until > n:
        return 0.0
    factor = 1.0
    if rest_until and rest_until <= n:
        ramp_start = _aware(sender.get("guardrail_ramp_started_at")) or rest_until
        day_index = max(0, (n.date() - ramp_start.date()).days)
        limits = ramp_back_limits(100)
        if day_index < len(limits):
            factor = limits[day_index] / 100.0
            if sender.get("guardrail_status") != "ramping":
                sender["guardrail_status"] = "ramping"
                sender["guardrail_ramp_started_at"] = ramp_start
                await db.senders.update_one({"id": sender["id"]}, {"$set": {
                    "guardrail_status": "ramping", "guardrail_ramp_started_at": ramp_start}})
        elif sender.get("guardrail_status") in ("resting", "ramping"):
            sender.update(guardrail_status="ok", guardrail_reason="",
                          guardrail_rest_until=None, guardrail_ramp_started_at=None)
            await db.senders.update_one({"id": sender["id"]}, {"$set": {
                "guardrail_status": "ok", "guardrail_reason": "",
                "guardrail_rest_until": None, "guardrail_ramp_started_at": None}})
    if sender["id"] in tick.guardrail_checked:
        return factor
    tick.guardrail_checked.add(sender["id"])
    since = n - timedelta(days=14)
    base = {"sender_id": sender["id"], "sent_at": {"$gte": since}}
    sent = await db.messages.count_documents(base)
    if sent < int(c.get("guardrail_min_sent", 50)):
        return factor
    bounced = await db.messages.count_documents({**base, "bounced": True})
    unsubs = await db.messages.count_documents({**base, "unsubscribed": True})
    removes = await db.threads.count_documents({
        "sender_id": sender["id"], "label": "not_interested", "last_at": {"$gte": since}})
    config = GuardrailConfig(
        min_sent=int(c.get("guardrail_min_sent", 50)),
        bounce_rate_threshold=float(c.get("guardrail_bounce_rate_pct", 5.0)) / 100.0,
        complaint_rate_threshold=float(c.get("guardrail_complaint_rate_pct", 2.0)) / 100.0,
        rest_days_bounce=int(c.get("guardrail_rest_days", 3)),
        rest_days_complaint=int(c.get("guardrail_rest_days", 3)) + 2,
        window_days=14)
    decision = evaluate_inbox_guardrail(
        sent, bounced, unsubscribes=unsubs, remove_requests=removes,
        evaluated_on=n.date(), config=config)
    sender["guardrail_bounce_rate_14d"] = round(decision.bounce_rate * 100, 1)
    sender["guardrail_complaint_rate_14d"] = round(decision.complaint_rate * 100, 1)
    if decision.should_rest:
        reason = "; ".join(decision.reasons)
        rest_until = n + timedelta(days=decision.rest_days)
        sender.update(guardrail_status="resting", guardrail_reason=reason,
                      guardrail_rest_until=rest_until, guardrail_ramp_started_at=None)
        await db.senders.update_one({"id": sender["id"]}, {"$set": {
            "guardrail_status": "resting", "guardrail_reason": reason,
            "guardrail_rest_until": rest_until, "guardrail_ramp_started_at": None,
            "guardrail_bounce_rate_14d": sender["guardrail_bounce_rate_14d"],
            "guardrail_complaint_rate_14d": sender["guardrail_complaint_rate_14d"]}})
        notifications = getattr(db, "notifications", None)
        if notifications is not None:
            await notifications.insert_one({
                "id": new_id(), "user_id": sender.get("user_id", c["user_id"]),
                "thread_id": "", "label": "inbox_guardrail", "contact_name": sender.get("email", ""),
                "company": "", "campaign_name": c.get("name", ""),
                "snippet": f"Inbox resting {decision.rest_days} days: {reason}",
                "created_at": n, "read": False})
        log.warning("inbox guardrail resting sender=%s reason=%s", sender.get("email"), reason)
        return 0.0
    await db.senders.update_one({"id": sender["id"]}, {"$set": {
        "guardrail_bounce_rate_14d": sender["guardrail_bounce_rate_14d"],
        "guardrail_complaint_rate_14d": sender["guardrail_complaint_rate_14d"]}})
    if decision.action == "watch":
        return min(factor, decision.volume_factor)
    return factor


def sender_domain(sender: dict) -> str:
    return str(sender.get("email") or "").rsplit("@", 1)[-1].lower()


async def prepare_campaign(c: dict, tick: TickState) -> CampaignRun | None:
    """Fetch one campaign's due queue and senders for this tick.

    Sender dicts/capacity come from the shared TickState registry so sends
    and cooldowns by other campaigns in the same tick are visible here.
    """
    n = now()
    if c.get("send_days") == []:
        return None
    steps = c.get("steps") or []
    if not steps:
        return None
    camp_today = await db.messages.count_documents({"campaign_id": c["id"], "sent_at": {"$gte": start_of_today()}})
    budget = c.get("daily_limit", 50) - camp_today
    if budget <= 0:
        return None
    fetched = await db.senders.find({"id": {"$in": c.get("sender_ids", [])}, "status": {"$in": ["active", "demo"]}}, {"_id": 0}).to_list(100)
    if not fetched:
        return None
    senders = []
    for sender in fetched:
        canonical = tick.senders_by_id.get(sender["id"])
        if canonical is None:
            canonical = sender
            tick.senders_by_id[sender["id"]] = canonical
            base_limit = effective_daily_limit(sender)
            if c.get("volume_variation_enabled"):
                base_limit = varied_daily_volume(
                    base_limit, sender["id"], n.date(),
                    band=max(0, min(80, int(c.get("volume_variation_pct", 30)))) / 100.0,
                    friday_factor=0.8 if c.get("friday_light_enabled", True) else 1.0)
            factor = await evaluate_sender_guardrail(c, canonical, tick)
            limit = int(base_limit * factor) if factor < 1 else base_limit
            tick.capacity[sender["id"]] = limit - await sent_today(sender["id"])
            # Domain cap: remaining sends today across every inbox on the
            # domain (workspace-wide), shared across campaigns in the tick.
            domain = sender_domain(sender)
            cap = int(c.get("domain_daily_cap") or 0)
            if cap > 0 and domain not in tick.domain_capacity:
                peers = await db.senders.find(
                    {"user_id": c["user_id"]}, {"_id": 0, "id": 1, "email": 1}).to_list(500)
                peer_ids = [x["id"] for x in peers if sender_domain(x) == domain]
                used = await db.messages.count_documents(
                    {"sender_id": {"$in": peer_ids}, "sent_at": {"$gte": start_of_today()}})
                tick.domain_capacity[domain] = cap - used
            elif cap > 0 and domain in tick.domain_capacity:
                tick.domain_capacity[domain] = min(tick.domain_capacity[domain], cap)
        senders.append(canonical)
    due_filter = {
        "campaign_id": c["id"],
        "status": {"$in": ["pending", "in_progress"]},
        "next_send_at": {"$lte": n},
    }
    # Fetch each queue independently. Fetching the oldest 200 overall first
    # can fill the entire page with new leads and hide due follow-ups before
    # the priority setting ever gets a chance to order them.
    followup_leads = await db.leads.find(
        {**due_filter, "current_step": {"$gt": 0}},
        {"_id": 0},
    ).sort("next_send_at", 1).to_list(200)
    new_leads = await db.leads.find(
        {**due_filter, "$or": [{"current_step": 0}, {"current_step": None}]},
        {"_id": 0},
    ).sort("next_send_at", 1).to_list(200)
    leads = followup_leads + new_leads
    # Apply the configured share after both queues have been fetched; each
    # bucket remains FIFO. At 100%, every fetched due follow-up precedes new leads.
    priority = c.get("followup_priority", 50)
    leads = prioritize_due_leads(leads, priority)
    log.info(
        "campaign queue campaign=%s priority=%s due_followups=%s due_new=%s",
        c["id"], priority, len(followup_leads), len(new_leads),
    )
    # Fetch the workspace default signature once per campaign tick; used as a fallback below.
    user = await db.users.find_one({"id": c["user_id"]}, {"_id": 0, "default_signature": 1})
    workspace_signature = ((user or {}).get("default_signature") or "").strip()
    return CampaignRun(
        campaign=c, steps=steps, budget=budget, senders=senders,
        leads=leads, workspace_signature=workspace_signature,
    )


async def process_campaign_slice(run: CampaignRun, tick: TickState, max_sends: int) -> int:
    """Send up to ``max_sends`` emails for one campaign; returns sends made.

    The lead pointer advances past skipped leads so later slices in the same
    tick never rescan them. Per-campaign tick cap, daily budget, follow-up
    priority order, per-inbox limits/cooldowns and send windows are all
    preserved from the pre-round-robin engine.
    """
    c = run.campaign
    steps = run.steps
    senders = run.senders
    capacity = tick.capacity
    workspace_signature = run.workspace_signature
    sent_in_slice = 0
    while run.index < len(run.leads):
        if tick.circuit_open:
            break
        if sent_in_slice >= max_sends or run.sent_now >= min(run.budget, MAX_SENDS_PER_CAMPAIGN_TICK):
            break
        lead = run.leads[run.index]
        run.index += 1
        # Re-read immediately before processing: the queue snapshot may predate
        # a reply sync that has already suppressed this lead.
        fresh_lead = await db.leads.find_one(
            {"id": lead["id"], "user_id": c["user_id"], "status": {"$in": ["pending", "in_progress"]}},
            {"_id": 0},
        )
        if not fresh_lead:
            continue
        lead = fresh_lead
        # Treat a bounce recorded on ANY earlier step as a hard sequence stop,
        # even if an older/inconsistent lead status still says in_progress.
        if bounce_suppression_required(lead, await lead_has_bounced_message(c["user_id"], lead["email"], lead["id"])):
            await db.leads.update_one(
                {"id": lead["id"], "user_id": c["user_id"]},
                {"$set": {"status": "bounced", "next_send_at": None}},
            )
            continue
        if not in_send_window(c, lead):
            continue
        avail = [s for s in senders if s.get("status") in ("active", "demo") and capacity.get(s["id"], 0) > 0
                 and tick.domain_capacity.get(sender_domain(s), 1) > 0
                 and sender_ready(s) and sender_started(c, s, lead)]
        if not avail:
            # This lead cannot send right now, but do not block other due leads
            # that may have a sender with available capacity.
            continue
        idx = lead.get("current_step", 0)
        if idx >= len(steps):
            await db.leads.update_one({"id": lead["id"]}, {"$set": {"status": "completed"}})
            await sync_outreach_lead_to_crm(c["user_id"], {**lead, "status": "completed"})
            continue
        # Follow-ups keep the original inbox (thread continuity), whatever
        # the provider-matching mode: if that inbox is resting or out of
        # daily capacity the lead simply waits for a later tick instead of
        # switching senders mid-thread. Only when the original inbox is no
        # longer an active campaign sender do we fall back, so a removed
        # inbox can't wedge the sequence forever.
        original_sender_id = lead.get("sender_id")
        if idx > 0 and original_sender_id:
            if any(s["id"] == original_sender_id for s in senders):
                sender = next((s for s in avail if s["id"] == original_sender_id), None)
                if sender is None:
                    continue
            else:
                sender = choose_sender(avail, None, capacity)
                log.info(
                    "follow-up sender fallback lead=%s original_sender=%s selected_sender=%s",
                    lead["id"], original_sender_id, sender["id"],
                )
        else:
            mode = matching_mode(c)
            lead_provider = lead.get("email_provider")
            if mode != "off" and lead_provider not in ("google", "microsoft", "other"):
                # Backfill leads imported before provider detection existed
                # (or whose lookup failed): detect once, persist, then route.
                detected = (await detect_email_providers([lead["email"]])).get(
                    lead["email"].strip().lower(), "unknown")
                lead_provider = detected
                lead = {**lead, "email_provider": detected}
                await db.leads.update_one(
                    {"id": lead["id"], "user_id": c["user_id"]},
                    {"$set": {"email_provider": detected}},
                )
            sender = choose_sender(avail, None, capacity,
                                   lead_provider=lead_provider, provider_matching=mode)
            if sender is None:
                # Strict matching with no same-provider inbox ready: wait.
                continue
        if await db.unsubscribes.find_one({"user_id": c["user_id"], "email": lead["email"]}):
            await db.leads.update_one({"id": lead["id"]}, {"$set": {"status": "unsubscribed", "next_send_at": None}})
            await sync_outreach_lead_to_crm(c["user_id"], {**lead, "status": "unsubscribed"})
            continue
        step = steps[idx]
        # known CSV columns render empty (or their |fallback) for leads that lack a value
        lead = {**lead, "custom": {**{f: "" for f in c.get("custom_fields") or []}, **(lead.get("custom") or {})}}
        first = await db.messages.find_one({"lead_id": lead["id"], "step_index": 0}, {"_id": 0})
        variant = await pick_variant(c, idx, step)
        mid = new_id()
        unsub_token = new_unsub_token()
        unsub_url = f"{base_url()}/api/u/{unsub_token}"
        raw_subject = (step.get("subject_b") if variant == "b" and (step.get("subject_b") or "").strip()
                       else step.get("subject"))
        subject = mailer.spin(mailer.render_vars(raw_subject or "", lead))
        if not subject.strip():
            subject = "Re: " + (first["subject"] if first else "Quick question")
        raw_body = (step.get("body_b") if variant == "b" and (step.get("body_b") or "").strip()
                    else step.get("body")) or ""
        body = mailer.spin(mailer.render_vars(raw_body, lead, {"unsubscribe_link": unsub_url}))
        # Per-inbox signature rotation — stable per lead so follow-ups keep the same sign-off.
        sigs = [s for s in (sender.get("signatures") or []) if (s or "").strip()]
        if not sigs and workspace_signature:
            # Fall back to the workspace-level default when the inbox has none of its own.
            sigs = [workspace_signature]
        if sigs:
            seed = int(hashlib.sha256(f"{sender['id']}:{lead['id']}".encode()).hexdigest(), 16)
            sig = sigs[seed % len(sigs)]
            body = mailer.append_signature(body, sig)
        if c.get("include_unsubscribe", True) and "unsubscribe_link" not in raw_body:
            body += UNSUB_FOOTER.format(url=unsub_url)
        # Smart subject: don't accumulate "Re: Re:" prefixes on follow-ups.
        if c.get("smart_subject") and subject:
            subject = re.sub(r"^(?:\s*re\s*:\s*)+", "Re: ", subject, flags=re.I).strip() or subject
        # Plain text always. Open tracking is the only tracking allowed,
        # and only when explicitly enabled (step override, else campaign).
        # Click tracking is removed: stored track_clicks values (campaign
        # or step) are ignored and links are never rewritten.
        s_opens = step.get("track_opens")
        track_opens = c.get("track_opens", False) if s_opens is None else bool(s_opens)
        track_clicks = False
        # A pixel needs an HTML part, so opens-on sends multipart
        # (text + HTML with pixel); opens-off is single-part plain text,
        # regardless of any legacy plain_text_only value.
        plain_only = not track_opens
        preheader = mailer.spin(mailer.render_vars(step.get("preheader") or "", lead))
        html = mailer.build_html(body, mid, base_url(), track_opens, track_clicks, preheader=preheader)
        # Final suppression check immediately before the provider send call. This
        # prevents stale queue entries from sending after an inbound reply was synced.
        still_sendable = await db.leads.find_one(
            {"id": lead["id"], "user_id": c["user_id"], "status": {"$in": ["pending", "in_progress"]}},
            {"_id": 0, "id": 1},
        )
        if not still_sendable:
            continue
        # Last-moment guard: a bounce may have been synced while this queue
        # item was being prepared. Never send a follow-up after that event.
        if await lead_has_bounced_message(c["user_id"], lead["email"], lead["id"]):
            await db.leads.update_one(
                {"id": lead["id"], "user_id": c["user_id"]},
                {"$set": {"status": "bounced", "next_send_at": None}},
            )
            continue
        # Atomic claim: only one engine instance may send this lead/step.
        # The conditional update fails if another instance claimed it first
        # (claim expires after SEND_CLAIM_TTL_MINUTES so a crash can't wedge it).
        claim_token = new_id()
        claim = await db.leads.update_one(
            {"id": lead["id"], "user_id": c["user_id"],
             "status": {"$in": ["pending", "in_progress"]},
             "$or": [{"claim_token": {"$exists": False}}, {"claim_token": None},
                     {"claimed_at": {"$lte": now() - timedelta(minutes=SEND_CLAIM_TTL_MINUTES)}}]},
            {"$set": {"claim_token": claim_token, "claimed_at": now()}})
        if not getattr(claim, "modified_count", 0):
            continue
        try:
            header_id = await deliver(sender, lead["email"], subject, html, body,
                                      first["message_id_header"] if first else None,
                                      unsub_url if c.get("include_unsubscribe", True) else None,
                                      plain_only=plain_only)
        except Exception as e:  # noqa: BLE001
            err = str(e)[:300]
            await db.leads.update_one({"id": lead["id"], "claim_token": claim_token},
                                      {"$set": {"claim_token": None}})
            category = classify_send_error(e)
            log.warning("send failed %s -> %s: %s [%s]", sender["email"], lead["email"], err, category)
            if category == "recipient":
                # The provider answered, so this is not an infrastructure
                # failure and must not count toward the circuit breaker.
                tick.record_success()
                await suppress_bounced_recipient(c["user_id"], lead["email"], lead.get("id"))
                await check_bounce_guardrail(c["user_id"], c["id"])
                await sync_outreach_lead_to_crm(c["user_id"], {**lead, "status": "bounced"})
            elif category == "auth":
                await record_sender_send_failure(sender, category, err)
                # Lead stays due; another inbox can try it on a later tick.
            else:
                # Transient or sender-block: cool the inbox down, back the
                # lead off, never suppress it, and trip the breaker if many
                # sends fail this way in a row (gateway/DNS outage).
                await record_sender_send_failure(sender, category, err)
                await db.leads.update_one(
                    {"id": lead["id"], "user_id": c["user_id"]},
                    {"$set": {"next_send_at": now() + timedelta(minutes=SEND_FAILURE_BACKOFF_MINUTES)}},
                )
                if tick.record_transient_failure():
                    log.warning(
                        "send circuit breaker tripped after %s consecutive transient failures; stopping tick",
                        tick.transient_failure_streak,
                    )
            continue
        await db.messages.insert_one({
            "id": mid, "user_id": c["user_id"], "campaign_id": c["id"], "lead_id": lead["id"],
            "sender_id": sender["id"], "step_index": idx, "variant": variant, "to_email": lead["email"], "subject": subject,
            "sender_provider": sender_provider(sender), "lead_provider": lead.get("email_provider") or "unknown",
            "body": body, "message_id_header": header_id, "unsub_token": unsub_token,
            "sent_at": now(), "opened_at": None,
            "open_count": 0, "last_opened_at": None, "clicked_at": None, "click_count": 0,
            "last_clicked_at": None, "replied_at": None, "bounced": False,
        })
        capacity[sender["id"]] -= 1
        if sender_domain(sender) in tick.domain_capacity:
            tick.domain_capacity[sender_domain(sender)] -= 1
        run.sent_now += 1
        sent_in_slice += 1
        tick.record_success()
        await record_sender_send_success(sender)
        # gap: this inbox rests a random min–max minutes before its next email (any campaign)
        lo, hi = gap_range(c)
        sender["next_available_at"] = now() + timedelta(seconds=random.uniform(lo * 60, hi * 60))
        await db.senders.update_one({"id": sender["id"]}, {"$set": {"next_available_at": sender["next_available_at"]}})
        nxt = idx + 1
        upd: dict = {"current_step": nxt, "last_sent_at": now(), "last_subject": subject, "sender_id": sender["id"], "claim_token": None}
        if nxt >= len(steps):
            upd.update(status="completed", next_send_at=None)
        else:
            # Extra jitter (opt-in) shifts the next send by up to ±N minutes so follow-ups
            # don't line up on a predictable "exactly N days later" slot.
            jitter_m = int(c.get("extra_jitter_minutes", 0) or 0)
            jitter = timedelta(seconds=random.uniform(-jitter_m * 60, jitter_m * 60)) if jitter_m else timedelta(0)
            upd.update(status="in_progress", next_send_at=now() + timedelta(days=steps[nxt].get("delay_days", 1)) + jitter)
        await db.leads.update_one({"id": lead["id"]}, {"$set": upd})
        await sync_outreach_lead_to_crm(c["user_id"], {**lead, **upd})
    return sent_in_slice


async def finalize_campaign(run: CampaignRun) -> None:
    remaining = await db.leads.count_documents({"campaign_id": run.campaign["id"], "status": {"$in": ["pending", "in_progress"]}})
    if remaining == 0:
        await db.campaigns.update_one({"id": run.campaign["id"]}, {"$set": {"status": "completed"}})


async def process_campaign(c: dict) -> None:
    """Process one campaign for a full tick slice budget (single-campaign path)."""
    tick = TickState()
    run = await prepare_campaign(c, tick)
    if run is None:
        return
    await process_campaign_slice(run, tick, MAX_SENDS_PER_CAMPAIGN_TICK)
    await finalize_campaign(run)


_tick_rotation = 0


async def send_tick() -> None:
    """Serve all active campaigns round-robin in small slices.

    Previously campaigns ran sequentially, each sending up to 25 emails and
    putting every used inbox on cooldown, so the first campaign monopolised
    shared inboxes and later campaigns starved. Now each campaign sends at
    most CAMPAIGN_SLICE_SIZE emails per pass, sharing one TickState (sender
    cooldowns/capacity/circuit breaker), until every campaign reaches its
    per-tick cap or runs out of due leads. The starting campaign rotates
    each tick so slice order does not systematically favour one campaign.
    """
    global _tick_rotation
    campaigns = await db.campaigns.find({"status": "active"}, {"_id": 0}).to_list(500)
    if not campaigns:
        return
    tick = TickState()
    runs: list[CampaignRun] = []
    for c in campaigns:
        try:
            run = await prepare_campaign(c, tick)
        except Exception:  # noqa: BLE001
            log.exception("campaign %s failed to prepare", c.get("id"))
            continue
        if run is not None:
            runs.append(run)
    if runs:
        start = _tick_rotation % len(runs)
        _tick_rotation += 1
        runs = runs[start:] + runs[:start]
    while runs and not tick.circuit_open:
        progressed = False
        for run in runs:
            if tick.circuit_open:
                break
            if run.exhausted:
                continue
            before = (run.index, run.sent_now)
            try:
                await process_campaign_slice(run, tick, CAMPAIGN_SLICE_SIZE)
            except Exception:  # noqa: BLE001
                log.exception("campaign %s failed", run.campaign.get("id"))
                run.index = len(run.leads)  # do not retry a crashing campaign this tick
            if (run.index, run.sent_now) != before:
                progressed = True
        if not progressed:
            break
    for run in runs:
        try:
            await finalize_campaign(run)
        except Exception:  # noqa: BLE001
            log.exception("campaign %s failed to finalize", run.campaign.get("id"))


async def record_reply(user_id: str, lead: dict, sender_id: str, subject: str, body: str,
                       message_id: str, from_email: str, to_email: str) -> bool:
    if message_id and await db.thread_messages.find_one({"message_id": message_id, "user_id": user_id}):
        return False
    at = now()
    snippet = " ".join(body.split())[:160]
    label = classify_reply(subject, body)
    # Any genuine inbound response suppresses automated outreach, regardless of
    # classification (including out-of-office and unclassified replies). Suppress
    # the address across every campaign owned by this user, not only the matched
    # lead record, so another active sequence cannot continue contacting them.
    lead_email = (lead.get("email") or from_email).strip().lower()
    is_ooo = label == "out_of_office"
    if is_ooo:
        # OOO is not a genuine reply: pause this lead's sequence and resume
        # after their return date instead of ending it permanently.
        resume_at = parse_ooo_resume(body, at)
        await db.leads.update_one(
            {"id": lead["id"], "user_id": user_id, "status": {"$in": ["pending", "in_progress"]}},
            {"$set": {"status": "in_progress", "next_send_at": resume_at, "ooo_until": resume_at}})
        await sync_outreach_lead_to_crm(user_id, {**lead, "status": "in_progress"}, reply_label=label, at=at)
    else:
        suppression_filter, suppression_update = reply_suppression_operation(user_id, lead_email, at)
        await db.leads.update_many(suppression_filter, suppression_update)
        await sync_outreach_lead_to_crm(user_id, {**lead, "status": "replied"}, reply_label=label, at=at)
    thread = await db.threads.find_one({"user_id": user_id, "lead_id": lead["id"]}, {"_id": 0})
    if thread:
        upd = {"snippet": snippet, "last_at": at, "unread": True}
        if label and (thread.get("label") in ("none", "out_of_office") or label in HOT_LABELS):
            upd["label"] = label
        contact_name = thread["contact_name"]
        await db.threads.update_one({"id": thread["id"]}, {"$set": upd})
        tid = thread["id"]
    else:
        tid = new_id()
        await db.threads.insert_one({
            "id": tid, "user_id": user_id, "lead_id": lead["id"], "campaign_id": lead["campaign_id"],
            "sender_id": sender_id, "contact_email": lead["email"],
            "contact_name": f"{lead.get('first_name', '')} {lead.get('last_name', '')}".strip() or lead["email"],
            "company": lead.get("company", ""), "subject": subject, "snippet": snippet, "last_at": at,
            "unread": True, "label": label or "none",
        })
        contact_name = f"{lead.get('first_name', '')} {lead.get('last_name', '')}".strip() or lead["email"]
    if label in HOT_LABELS:
        campaign_doc = await db.campaigns.find_one(
            {"id": lead["campaign_id"], "user_id": user_id}, {"_id": 0}) or {}
        if campaign_doc.get("positive_draft_enabled", True):
            sender_doc = await db.senders.find_one({"id": sender_id}, {"_id": 0, "from_name": 1, "email": 1}) or {}
            draft = generate_positive_reply_draft(
                recipient_name=contact_name,
                sender_name=sender_doc.get("from_name") or "Deepanshu",
                topic=f"how we can help {lead.get('company')}" if lead.get("company") else None,
                original_subject=subject)
            await db.threads.update_one({"id": tid}, {"$set": {
                "suggested_reply": draft.body, "suggested_reply_at": at}})
    await db.thread_messages.insert_one({
        "id": new_id(), "user_id": user_id, "thread_id": tid, "direction": "in", "from_email": from_email,
        "to_email": to_email, "subject": subject, "body": body, "at": at, "message_id": message_id, "kind": "reply",
    })
    await sync_inbound_reply_to_crm(user_id, lead, tid, subject, body, at, message_id)
    # Create an in-app notification for every new inbound reply, not only hot leads.
    await notify_hot_reply(user_id, tid, label or "new_reply", contact_name, lead.get("company", ""), snippet, lead["campaign_id"])
    if label in HOT_LABELS:
        campaign = await db.campaigns.find_one({"id": lead["campaign_id"], "user_id": user_id}, {"_id": 0, "name": 1}) or {}
        await send_hot_reply_notification(
            label=label, thread_id=tid, contact_name=contact_name,
            contact_email=from_email, company=lead.get("company", ""),
            campaign_name=campaign.get("name", ""), subject=subject, body=body, received_at=at,
        )
    # Every inbound reply counts in campaign analytics, including out-of-office
    # and unclassified replies. Attribute it to the latest sent message only,
    # so per-step reply counts sum to unique replies instead of double-counting
    # every prior step. Suppression above is unchanged (always stop).
    if not is_ooo and await mark_latest_message_replied(user_id, lead["id"], at):
        await db.campaigns.update_one({"id": lead["campaign_id"]}, {"$inc": {"replies": 1}})
    return True


async def mark_latest_message_replied(user_id: str, lead_id: str, at) -> bool:
    """Mark only the lead's most recent unreplied sent message as replied."""
    latest = await db.messages.find(
        {"user_id": user_id, "lead_id": lead_id, "replied_at": None},
        {"_id": 0, "id": 1},
    ).sort("sent_at", -1).to_list(1)
    if not latest:
        return False
    result = await db.messages.update_one(
        {"id": latest[0]["id"], "user_id": user_id, "replied_at": None},
        {"$set": {"replied_at": at}},
    )
    return bool(getattr(result, "modified_count", 0))


async def _sync_sender_unlocked(sender: dict) -> int:
    total = 0
    cursor = int(sender.get("last_uid") or 0)
    for _ in range(50):  # bounded batches per cycle; cursor persists each batch
        msgs, max_uid = await asyncio.to_thread(mailer.fetch_new, sender, cursor)
        total += await _process_inbound(sender, msgs)
        if max_uid != cursor:
            cursor = max_uid
            fields = {"last_uid": cursor}
            if sender.get("auth_type") == "google_oauth":
                fields["gmail_history_id"] = str(cursor)
            await db.senders.update_one({"id": sender["id"]}, {"$set": fields})
        if len(msgs) < 200:
            break
    # A completed check is a successful sync even when no new mail arrived:
    # always stamp last_synced_at and clear any stale error, otherwise quiet
    # inboxes look hours stale in Sender Accounts while sync is healthy.
    fields = {"last_synced_at": now(), "last_error": "",
              "imap_auth_failures": 0, "imap_next_retry_at": None}
    if sender.get("status") == "error":
        fields["status"] = "active"  # recovered (e.g. re-authorized Google)
    await db.senders.update_one({"id": sender["id"]}, {"$set": fields})
    return total


async def _process_inbound(sender: dict, msgs: list) -> int:
    uid = sender["user_id"]
    count = 0
    for m in msgs:
        if m["from_email"] == sender["email"].lower():
            continue
        if any(b in m["from_email"] for b in BOUNCE_FROM) or any(
            marker in (m.get("subject") or "").lower()
            for marker in ("undeliverable", "delivery status notification", "delivery failure", "delivery has failed", "mail delivery failed", "message blocked", "message has been blocked", "could not be delivered", "couldn't be delivered", "was not delivered", "recipient address rejected", "delivery incomplete", "returned mail", "failure notice", "delivery failed", "delivery failure", "message not delivered", "undelivered mail")
        ):
            # Always retain the original bounce notice, even when the recipient cannot
            # be matched confidently. This preserves evidence for manual review.
            bounce_body = (m.get("body") or "")[:30000]
            # Only auto-classify recipients explicitly named by a delivery-status notice.
            # Addresses in quoted text are not reliable proof of a failed delivery.
            explicit_recipients = {addr.lower().strip(".,;<>") for addr in DSN_RECIPIENT_RE.findall(bounce_body)}
            # Some providers (including Mimecast) use human-readable notices such as
            # "Your message to address@example.com has been blocked" instead of DSN headers.
            explicit_recipients.update(addr.lower().strip(".,;<>") for addr in BOUNCE_NARRATIVE_RE.findall(bounce_body))
            matched = []
            for addr in explicit_recipients:
                lead = await db.leads.find_one(
                    {"user_id": uid, "email": {"$regex": f"^{re.escape(addr)}$", "$options": "i"}},
                    {"_id": 0},
                )
                if not lead:
                    continue
                sent_message = await db.messages.find_one(
                    {"user_id": uid, "lead_id": lead["id"], "sent_at": {"$exists": True}},
                    {"_id": 0, "id": 1},
                )
                if sent_message:
                    matched.append((lead, addr))
            event_key = m.get("message_id") or hashlib.sha256((sender["id"] + "|" + m.get("from_email", "") + "|" + (m.get("subject") or "") + "|" + bounce_body).encode("utf-8", "ignore")).hexdigest()
            await db.bounce_events.update_one(
                {"user_id": uid, "event_key": event_key},
                {"$setOnInsert": {
                    "id": new_id(), "user_id": uid, "sender_id": sender["id"],
                    "from_email": m["from_email"], "to_email": sender["email"],
                    "subject": m.get("subject") or "(no subject)", "body": bounce_body,
                    "at": m.get("at") or now(), "event_key": event_key,
                    "matched_recipients": sorted({addr for _, addr in matched}),
                    "candidate_addresses": sorted(set(EMAIL_RE.findall(bounce_body))),
                    "matched_campaign_ids": sorted({lead["campaign_id"] for lead, _ in matched}),
                    "classification": classify_dsn(bounce_body, m.get("subject") or ""),
                    "status": "matched" if matched else "needs_review",
                }},
            )
            classification = classify_dsn(bounce_body, m.get("subject") or "")
            for lead, addr in matched:
                if classification == "hard":
                    # Confirmed recipient bounce: suppress workspace-wide.
                    await suppress_bounced_recipient(uid, addr, lead.get("id"))
                    await check_bounce_guardrail(uid, lead["campaign_id"])
                    await sync_outreach_lead_to_crm(uid, {**lead, "status": "bounced"})
                elif classification == "sender_block":
                    # We were blocked, the lead is fine: back off, never suppress.
                    await db.leads.update_one(
                        {"id": lead["id"], "user_id": uid, "status": {"$in": ["pending", "in_progress"]}},
                        {"$set": {"next_send_at": now() + timedelta(days=1)}})
                else:
                    # Soft/unknown: retry-limited. Suppress only after repeated soft bounces.
                    soft_count = int(lead.get("soft_bounce_count") or 0) + 1
                    if soft_count >= SOFT_BOUNCE_LIMIT:
                        await suppress_bounced_recipient(uid, addr, lead.get("id"))
                        await sync_outreach_lead_to_crm(uid, {**lead, "status": "bounced"})
                    else:
                        await db.leads.update_one(
                            {"id": lead["id"], "user_id": uid, "status": {"$in": ["pending", "in_progress"]}},
                            {"$set": {"soft_bounce_count": soft_count,
                                      "next_send_at": now() + timedelta(days=3)}})
            continue
        lead = None
        refs = [r for r in (m["in_reply_to"] + " " + m["references"]).split() if r]
        if refs:
            orig = await db.messages.find_one({"user_id": uid, "message_id_header": {"$in": refs}}, {"_id": 0, "lead_id": 1})
            if orig:
                lead = await db.leads.find_one({"id": orig["lead_id"]}, {"_id": 0})
        if not lead:
            # Match the exact sender address, then use recent send history as a fallback.
            recent = await db.leads.find(
                {"user_id": uid, "email": m["from_email"], "current_step": {"$gt": 0}},
                {"_id": 0},
            ).sort("last_sent_at", -1).to_list(50)
            if len(recent) == 1:
                lead = recent[0]
            elif recent:
                incoming_subject = " ".join((m.get("subject") or "").strip().split()).lower()
                def normalise_subject(value: str) -> str:
                    value = " ".join((value or "").strip().split()).lower()
                    while True:
                        updated = value
                        for prefix in ("re:", "fw:", "fwd:"):
                            if value.startswith(prefix):
                                value = value[len(prefix):].strip()
                        if value == updated:
                            return value
                matching = [
                    candidate for candidate in recent
                    if normalise_subject(candidate.get("last_subject", "")) == normalise_subject(incoming_subject)
                    and candidate.get("last_subject")
                ]
                lead = matching[0] if matching else recent[0]
        if not lead:
            # Replies to manually composed inbox emails have no campaign lead.
            # Match them to the standalone conversation created by /inbox/compose.
            incoming_subject = " ".join((m.get("subject") or "").strip().split()).lower()
            def clean_subject(value: str) -> str:
                value = " ".join((value or "").strip().split()).lower()
                while value.startswith(("re:", "fw:", "fwd:")):
                    value = value.split(":", 1)[1].strip()
                return value
            candidates = await db.threads.find(
                {"user_id": uid, "sender_id": sender["id"], "contact_email": m["from_email"].lower(), "lead_id": ""},
                {"_id": 0},
            ).sort("last_at", -1).to_list(20)
            thread = next((t for t in candidates if clean_subject(t.get("subject", "")) == clean_subject(incoming_subject)), None)
            if thread and not await db.thread_messages.find_one({"user_id": uid, "message_id": m.get("message_id")}):
                body = mailer.strip_quoted(m["body"])
                at = m.get("at") or now()
                await db.thread_messages.insert_one({
                    "id": new_id(), "user_id": uid, "thread_id": thread["id"], "direction": "in",
                    "from_email": m["from_email"], "to_email": sender["email"],
                    "subject": m.get("subject") or thread["subject"], "body": body, "at": at,
                    "message_id": m.get("message_id"), "kind": "reply",
                })
                await db.threads.update_one({"id": thread["id"]}, {"$set": {
                    "last_at": at, "snippet": " ".join(body.split())[:160], "unread": True,
                }})
                count += 1
            continue
        body = mailer.strip_quoted(m["body"])
        normalized_subject = " ".join((m.get("subject") or "").strip().split())
        reply_subject = normalized_subject if normalized_subject.lower().startswith("re:") else f"Re: {normalized_subject or lead.get('last_subject') or 'your message'}"
        if await record_reply(uid, lead, sender["id"], reply_subject, body, m["message_id"], m["from_email"], sender["email"]):
            count += 1
    return count


# Prevent manual sync and the background worker from querying the same mailbox
# concurrently within this backend process.
_sender_sync_locks: dict[str, asyncio.Lock] = {}


async def sync_sender(sender: dict) -> int:
    lock = _sender_sync_locks.setdefault(sender["id"], asyncio.Lock())
    async with lock:
        return await _sync_sender_unlocked(sender)


async def _sync_sender_safely(sender: dict, user_id: str | None = None) -> tuple[int, str | None]:
    """Sync one mailbox and isolate failures so other inboxes keep progressing."""
    try:
        return await sync_sender(sender), None
    except Exception as e:  # noqa: BLE001
        message = str(e)[:200]
        owner_id = user_id or sender.get("user_id")
        auth_failed = sender.get("auth_type") == "google_oauth" and any(
            phrase in message.lower() for phrase in (
                "authorization expired", "revoked", "reconnect this gmail",
                "authorization was rejected", "stored google authorization is unreadable",
            )
        )
        if auth_failed:
            safe_message = "Google authorization expired or was revoked. Reconnect this Google account."
            failures = int(sender.get("imap_auth_failures") or 0) + 1
            decision = imap_auth_decision(failures, last_failure_at=now())
            await db.senders.update_one(
                {"id": sender["id"], "user_id": owner_id},
                {"$set": {"status": "error", "last_error": safe_message,
                          "imap_auth_failures": failures,
                          "imap_next_retry_at": decision.retry_at}},
            )
            return 0, safe_message
        # Never leak raw provider/IMAP errors into the UI; log detail server-side.
        log.warning("inbox sync failed sender=%s: %s", sender.get("email"), message)
        lowered = message.lower()
        if "timed out" in lowered or "timeout" in lowered:
            safe = "Inbox sync timed out; will retry automatically."
        elif any(w in lowered for w in ("login", "auth", "credential", "password")):
            safe = "Inbox sign-in failed; reconnect this account."
        else:
            safe = "Inbox sync failed; will retry automatically."
        # Record the failure but keep last_synced_at: it means "last
        # successful check", so a failing inbox honestly ages in the UI.
        fields = {"last_error": safe}
        if any(w in lowered for w in ("login", "auth", "credential", "password")):
            failures = int(sender.get("imap_auth_failures") or 0) + 1
            decision = imap_auth_decision(failures, last_failure_at=now())
            fields["imap_auth_failures"] = failures
            fields["imap_next_retry_at"] = decision.retry_at
            if decision.should_mark_error:
                fields["status"] = "error"
        await db.senders.update_one(
            {"id": sender["id"], "user_id": owner_id},
            {"$set": fields},
        )
        return 0, safe


async def _sync_sender_batch(senders: list[dict], user_id: str | None = None,
                             concurrency: int = 8) -> tuple[int, list[str], int, int]:
    """Run independent inboxes concurrently with a bounded connection count.

    Returns (replies, errors, synced, failed) so cycle logs can prove every
    inbox was actually checked, not just scanned.
    """
    semaphore = asyncio.Semaphore(concurrency)

    async def run_one(sender: dict) -> tuple[int, str | None]:
        async with semaphore:
            return await _sync_sender_safely(sender, user_id)

    results = await asyncio.gather(*(run_one(sender) for sender in senders))
    total = sum(count for count, _ in results)
    errors = [
        f"{sender.get('email', 'unknown inbox')}: {error}"
        for sender, (_, error) in zip(senders, results) if error
    ]
    failed = sum(1 for _, error in results if error)
    return total, errors, len(senders) - failed, failed


async def sync_user(user_id: str) -> tuple[int, list[str]]:
    senders = await db.senders.find(
        {"user_id": user_id, "$or": [{"imap_host": {"$ne": ""}}, {"auth_type": "google_oauth"}],
         "status": {"$in": ["active", "error"]}}, {"_id": 0}
    ).to_list(500)
    total, errors, _synced, _failed = await _sync_sender_batch(senders, user_id)
    return total, errors


async def sync_tick() -> None:
    senders = await db.senders.find(
        {"$or": [{"imap_host": {"$ne": ""}}, {"auth_type": "google_oauth"}],
         "status": {"$in": ["active", "error"]},
         "user_id": {"$exists": True, "$ne": ""}}, {"_id": 0}
    ).to_list(500)
    # Respect IMAP auth backoff: a failing inbox is retried on its
    # exponential schedule, not every 2-minute cycle.
    senders = [s for s in senders
               if not _aware(s.get("imap_next_retry_at")) or _aware(s.get("imap_next_retry_at")) <= now()]
    total, errors, synced, failed = await _sync_sender_batch(senders, concurrency=8)
    # Per-user breakdown: the UI counts one workspace's inboxes, this tick
    # counts every workspace's — the source of the old 42-vs-48 confusion.
    by_user: dict[str, int] = {}
    for sender in senders:
        by_user[sender.get("user_id", "?")] = by_user.get(sender.get("user_id", "?"), 0) + 1
    log.info("inbox sync cycle complete: inboxes=%s synced=%s failed=%s skipped=%s "
             "users=%s replies=%s errors=%s",
             len(senders), synced, failed, len(senders) - synced - failed,
             len(by_user), total, len(errors))
    for error in errors:
        log.warning("inbox sync: %s", error)


async def _sync_loop() -> None:
    """Reply sync on its own loop so a busy send tick cannot starve it.

    Previously sync ran inline every 4th send-loop iteration; while sending
    was active each send_tick took minutes, stretching sync cadence to
    32-43 minutes (observed 2026-12-17/18). Per-sender locks still prevent
    manual + background sync of the same mailbox overlapping.
    """
    interval = max(30, int(os.environ.get("IMAP_SYNC_INTERVAL_SECONDS", "120")))
    while True:
        try:
            await sync_tick()
        except Exception:  # noqa: BLE001
            log.exception("inbox sync tick failed")
        await asyncio.sleep(interval)


async def run_forever() -> None:
    sync_task = asyncio.create_task(_sync_loop())
    try:
        while True:
            try:
                await send_tick()
            except Exception:  # noqa: BLE001
                log.exception("engine tick failed")
            await asyncio.sleep(30)
    finally:
        sync_task.cancel()
