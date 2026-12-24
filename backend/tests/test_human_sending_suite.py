"""Human-sending suite integration tests (fake Mongo, no real sends)."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from lib import engine
from lib.human_sending import varied_daily_volume
from models.schemas import LeadImport, PlacementMarkIn, PlacementRunIn, SeedInboxIn
import routers.campaigns as campaigns
import routers.placement as placement

NOW = datetime.now(timezone.utc)


def _matches(doc, query):
    for key, cond in (query or {}).items():
        if key == "$or":
            if not any(_matches(doc, sub) for sub in cond):
                return False
            continue
        value = doc.get(key)
        if isinstance(cond, dict):
            for op, operand in cond.items():
                if op == "$in" and value not in operand:
                    return False
                if op == "$nin" and value in operand:
                    return False
                if op == "$lte" and not (value is not None and value <= operand):
                    return False
                if op == "$gte" and not (value is not None and value >= operand):
                    return False
                if op == "$gt" and not (value is not None and value > operand):
                    return False
                if op == "$ne" and value == operand:
                    return False
                if op == "$exists" and (key in doc) != operand:
                    return False
        elif value != cond:
            return False
    return True


class _Result:
    def __init__(self, n=0):
        self.modified_count = n
        self.matched_count = n
        self.deleted_count = n


class FakeCursor:
    def __init__(self, docs):
        self.docs = list(docs)

    def sort(self, key, direction=1):
        self.docs.sort(key=lambda d: (d.get(key) is None, d.get(key)), reverse=direction < 0)
        return self

    async def to_list(self, n):
        return [dict(d) for d in self.docs[:n]]

    def __aiter__(self):
        self._it = iter([dict(d) for d in self.docs])
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = [dict(d) for d in (docs or [])]

    def find(self, query=None, projection=None):
        return FakeCursor([d for d in self.docs if _matches(d, query or {})])

    async def find_one(self, query, projection=None):
        return next((dict(d) for d in self.docs if _matches(d, query)), None)

    async def count_documents(self, query):
        return sum(1 for d in self.docs if _matches(d, query))

    async def insert_one(self, doc):
        self.docs.append(dict(doc))
        return _Result(1)

    async def insert_many(self, docs):
        self.docs.extend(dict(d) for d in docs)
        return _Result(len(docs))

    async def delete_one(self, query):
        for i, d in enumerate(self.docs):
            if _matches(d, query):
                del self.docs[i]
                return _Result(1)
        return _Result(0)

    async def distinct(self, field, query):
        return sorted({d[field] for d in self.docs if _matches(d, query) and field in d})

    async def update_one(self, query, update, upsert=False):
        for d in self.docs:
            if _matches(d, query):
                for k, v in (update.get("$set") or {}).items():
                    d[k] = v
                for k, v in (update.get("$inc") or {}).items():
                    d[k] = (d.get(k) or 0) + v
                return _Result(1)
        return _Result(0)

    async def update_many(self, query, update):
        n = 0
        for d in self.docs:
            if _matches(d, query):
                for k, v in (update.get("$set") or {}).items():
                    d[k] = v
                n += 1
        return _Result(n)


class FakeDB:
    def __init__(self, **collections):
        for name in ("campaigns", "leads", "senders", "messages", "users", "threads",
                     "thread_messages", "notifications", "unsubscribes",
                     "bounce_suppressions", "seed_inboxes", "placement_results"):
            setattr(self, name, FakeCollection(collections.get(name, [])))


def campaign(**over):
    doc = {"id": "c1", "user_id": "u1", "name": "C1", "status": "active",
           "daily_limit": 500, "sender_ids": ["s1"], "timezone": "UTC",
           "send_days": None, "send_start_hour": 0, "send_end_hour": 24,
           "followup_priority": 50, "steps": [{"subject": "Hi", "body": "x"}]}
    doc.update(over)
    return doc


def sender(**over):
    doc = {"id": "s1", "user_id": "u1", "email": "deep@rohencego.com",
           "from_name": "Deepanshu", "status": "active", "daily_limit": 40,
           "imap_host": "imap.gmail.com", "next_available_at": None}
    doc.update(over)
    return doc


def messages(n, bounced=0, unsub=0, sender_id="s1", at=None):
    at = at or NOW
    return [{"id": f"m{i}", "sender_id": sender_id, "campaign_id": "c1",
             "sent_at": at, "bounced": i < bounced,
             "unsubscribed": bounced <= i < bounced + unsub} for i in range(n)]


# --- 1. guardrail -----------------------------------------------------------

@pytest.mark.asyncio
async def test_guardrail_rests_inbox_over_bounce_threshold(monkeypatch):
    s = sender()
    fake = FakeDB(senders=[s], messages=messages(100, bounced=8))
    monkeypatch.setattr(engine, "db", fake)
    factor = await engine.evaluate_sender_guardrail(campaign(), s, engine.TickState())
    assert factor == 0.0
    stored = fake.senders.docs[0]
    assert stored["guardrail_status"] == "resting"
    assert stored["guardrail_rest_until"] > NOW
    assert "bounce" in stored["guardrail_reason"]
    assert fake.notifications.docs[0]["label"] == "inbox_guardrail"


@pytest.mark.asyncio
async def test_guardrail_below_min_sent_never_rests(monkeypatch):
    s = sender()
    fake = FakeDB(senders=[s], messages=messages(20, bounced=10))
    monkeypatch.setattr(engine, "db", fake)
    assert await engine.evaluate_sender_guardrail(campaign(), s, engine.TickState()) == 1.0
    assert fake.notifications.docs == []


@pytest.mark.asyncio
async def test_guardrail_resting_then_ramps_back(monkeypatch):
    resting = sender(guardrail_status="resting", guardrail_rest_until=NOW + timedelta(days=2))
    fake = FakeDB(senders=[resting], messages=[])
    monkeypatch.setattr(engine, "db", fake)
    assert await engine.evaluate_sender_guardrail(campaign(), resting, engine.TickState()) == 0.0

    ramping = sender(guardrail_status="resting", guardrail_rest_until=NOW - timedelta(hours=1))
    fake2 = FakeDB(senders=[ramping], messages=[])
    monkeypatch.setattr(engine, "db", fake2)
    factor = await engine.evaluate_sender_guardrail(campaign(), ramping, engine.TickState())
    assert factor == 0.5
    assert fake2.senders.docs[0]["guardrail_status"] == "ramping"


@pytest.mark.asyncio
async def test_guardrail_disabled_per_inbox(monkeypatch):
    s = sender(guardrail_enabled=False)
    fake = FakeDB(senders=[s], messages=messages(100, bounced=50))
    monkeypatch.setattr(engine, "db", fake)
    assert await engine.evaluate_sender_guardrail(campaign(), s, engine.TickState()) == 1.0


# --- 2 + 5. domain cap + volume variation -----------------------------------

@pytest.mark.asyncio
async def test_domain_cap_and_variation_in_prepare(monkeypatch):
    s1, s2 = sender(), sender(id="s2", email="team@rohencego.com")
    today = messages(2, sender_id="s2")
    fake = FakeDB(campaigns=[campaign()], senders=[s1, s2], messages=today,
                  users=[{"id": "u1", "default_signature": ""}], leads=[])
    monkeypatch.setattr(engine, "db", fake)
    tick = engine.TickState()
    run = await engine.prepare_campaign(
        campaign(domain_daily_cap=2, volume_variation_enabled=True,
                 volume_variation_pct=30, friday_light_enabled=True), tick)
    assert run is not None
    assert tick.domain_capacity["rohencego.com"] == 0
    expected = varied_daily_volume(40, "s1", NOW.date(), band=0.30, friday_factor=0.8)
    assert tick.capacity["s1"] == expected  # deterministic, no reroll


@pytest.mark.asyncio
async def test_existing_campaign_defaults_no_cap_no_variation(monkeypatch):
    s = sender()
    fake = FakeDB(senders=[s], messages=[], users=[{"id": "u1", "default_signature": ""}])
    monkeypatch.setattr(engine, "db", fake)
    tick = engine.TickState()
    await engine.prepare_campaign(campaign(), tick)
    assert tick.capacity["s1"] == 40
    assert tick.domain_capacity == {}


# --- 3. IMAP backoff --------------------------------------------------------

@pytest.mark.asyncio
async def test_imap_auth_failure_backoff_and_error_status(monkeypatch):
    s = sender(imap_auth_failures=4)
    fake = FakeDB(senders=[s])
    monkeypatch.setattr(engine, "db", fake)

    def boom(sender_doc, cursor):
        raise RuntimeError("LOGIN failed: authentication credentials rejected")

    monkeypatch.setattr(engine.mailer, "fetch_new", boom)
    count, error = await engine._sync_sender_safely(s)
    assert count == 0 and error
    stored = fake.senders.docs[0]
    assert stored["imap_auth_failures"] == 5
    assert stored["status"] == "error"
    assert stored["imap_next_retry_at"] > NOW + timedelta(minutes=30)


@pytest.mark.asyncio
async def test_imap_success_clears_backoff(monkeypatch):
    s = sender(status="error", imap_auth_failures=6,
               imap_next_retry_at=NOW + timedelta(hours=2), last_error="x", last_uid=1)
    fake = FakeDB(senders=[s])
    monkeypatch.setattr(engine, "db", fake)
    monkeypatch.setattr(engine.mailer, "fetch_new", lambda sd, cursor: ([], cursor))
    count, error = await engine._sync_sender_safely(s)
    assert (count, error) == (0, None)
    stored = fake.senders.docs[0]
    assert stored["status"] == "active"
    assert stored["imap_auth_failures"] == 0
    assert stored["imap_next_retry_at"] is None


@pytest.mark.asyncio
async def test_sync_tick_skips_backoff_inboxes(monkeypatch):
    due = sender(id="s1")
    backing = sender(id="s2", email="b@rohencego.com",
                     imap_next_retry_at=NOW + timedelta(hours=1))
    fake = FakeDB(senders=[due, backing])
    monkeypatch.setattr(engine, "db", fake)
    seen = []

    async def fake_batch(senders, user_id=None, concurrency=8):
        seen.extend(s["id"] for s in senders)
        return 0, [], len(senders), 0

    monkeypatch.setattr(engine, "_sync_sender_batch", fake_batch)
    await engine.sync_tick()
    assert seen == ["s1"]


# --- 4 + 6. recipient timezone + holidays -----------------------------------

def test_lead_timezone_inference_and_window(monkeypatch):
    c = campaign(use_lead_timezone=True, timezone="UTC", skip_holidays=False)
    lead = {"custom": {"state": "California"}}
    assert str(engine.lead_tz(c, lead)) == "America/Los_Angeles"
    explicit = {"timezone": "Europe/London", "custom": {"state": "California"}}
    assert str(engine.lead_tz(c, explicit)) == "Europe/London"
    off = campaign(use_lead_timezone=False, timezone="Asia/Kolkata")
    assert str(engine.lead_tz(off, lead)) == "Asia/Kolkata"


def test_holiday_skip_blocks_send_window(monkeypatch):
    christmas = datetime(2026, 12, 25, 15, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(engine, "now", lambda: christmas)
    c = campaign(timezone="America/New_York", holiday_country="US", skip_holidays=True)
    assert engine.in_send_window(c, {}) is False
    c["skip_holidays"] = False
    assert engine.in_send_window(c, {}) is True
    uk = campaign(timezone="Europe/London", skip_holidays=True)  # country inferred
    assert engine.holiday_country(uk) == "UK"
    assert engine.in_send_window(uk, {}) is False


# --- 7. positive-reply draft -------------------------------------------------

@pytest.mark.asyncio
async def test_positive_reply_creates_draft_never_sends(monkeypatch):
    lead = {"id": "l1", "campaign_id": "c1", "email": "sam@acme.com",
            "first_name": "Sam", "last_name": "Lee", "company": "Acme"}
    fake = FakeDB(campaigns=[campaign()], senders=[sender()], leads=[lead])
    monkeypatch.setattr(engine, "db", fake)

    async def noop(*args, **kwargs):
        return None

    for name in ("sync_outreach_lead_to_crm", "sync_inbound_reply_to_crm",
                 "notify_hot_reply", "send_hot_reply_notification"):
        monkeypatch.setattr(engine, name, noop)
    ok = await engine.record_reply(
        "u1", lead, "s1", "Re: meetings", "Yes, interested — send details please",
        "msg-1", "sam@acme.com", "deep@rohencego.com")
    assert ok is True
    thread = fake.threads.docs[0]
    assert thread["label"] == "interested"
    assert thread["suggested_reply"]
    assert "Sam" in thread["suggested_reply"]
    # Draft only: no outbound message was created.
    assert all(m["direction"] == "in" for m in fake.thread_messages.docs)


# --- 8. free checks on import ------------------------------------------------

def test_import_free_checks_flags_and_skips(monkeypatch):
    fake = FakeDB(campaigns=[{"id": "c1", "user_id": "u1", "status": "paused",
                              "custom_fields": []}])
    monkeypatch.setattr(campaigns, "db", fake)

    async def fake_providers(emails):
        return {e: "other" for e in emails}

    async def fake_mx(emails):
        return {e: ("no_mx" if e.endswith("@nomx.example") else "mx") for e in emails}

    monkeypatch.setattr(campaigns, "detect_email_providers", fake_providers)
    monkeypatch.setattr(campaigns, "detect_mx_presence", fake_mx)
    body = LeadImport(leads=[
        {"email": "sam@acme.com", "custom": {"state": "Texas"}},
        {"email": "info@acme.com"},
        {"email": "sam@gmail.com"},
        {"email": "x@mailinator.com"},
        {"email": "sam@nomx.example"},
    ])
    assert body.free_checks is True and body.verify_emails is False
    r = asyncio.run(campaigns.import_leads("c1", body, {"id": "u1"}))
    assert r.added == 3
    assert r.skipped_no_mx == 1
    assert r.skipped_invalid == 1  # disposable
    assert r.free_checked == 5
    assert r.free_risky == 2  # role + free provider, flagged not dropped
    assert r.timezone_inferred == 1
    docs = {d["email"]: d for d in fake.leads.docs}
    assert docs["sam@acme.com"]["timezone"] == "America/Chicago"
    assert docs["info@acme.com"]["email_risk_flags"] == ["role"]
    assert docs["info@acme.com"]["email_status"] == "risky"
    assert docs["sam@gmail.com"]["email_risk_flags"] == ["free_provider"]


# --- 9. placement seeds -------------------------------------------------------

@pytest.mark.asyncio
async def test_placement_seed_run_mark_summary(monkeypatch):
    fake = FakeDB(senders=[sender()])
    monkeypatch.setattr(placement, "db", fake)

    async def fake_providers(emails):
        return {e: "google" for e in emails}

    sent = []

    async def fake_deliver(sender_doc, to, subject, html, text, in_reply_to, plain_only=False):
        sent.append((to, plain_only))
        return "<id>"

    monkeypatch.setattr(placement, "detect_email_providers", fake_providers)
    monkeypatch.setattr(placement, "deliver", fake_deliver)
    user = {"id": "u1"}
    seed = await placement.add_seed(SeedInboxIn(email="Me@Gmail.com", label="Personal"), user)
    assert seed.email == "me@gmail.com" and seed.provider == "google"
    with pytest.raises(Exception):
        await placement.add_seed(SeedInboxIn(email="me@gmail.com"), user)

    out = await placement.run_placement(PlacementRunIn(sender_id="s1"), user)
    assert sent == [("me@gmail.com", True)]  # plain text, only on explicit run
    result = out["results"][0]
    assert result["result"] == "pending"  # never fabricated
    assert result["sender_domain"] == "rohencego.com"

    await placement.mark_result(result["id"], PlacementMarkIn(result="spam"), user)
    listed = await placement.list_results(user=user)
    assert listed["summary"]["rohencego.com → google"]["spam"] == 1
    assert listed["results"][0]["result"] == "spam"
