"""Cross-campaign fairness + send-failure handling tests (H1/H4).

Uses an in-memory fake Mongo so the real engine queue/slice code runs
without production services. No email is sent: deliver() is monkeypatched.
"""
import re
from datetime import datetime, timedelta, timezone

import pytest

from lib import engine

NOW = datetime.now(timezone.utc)


def _matches(doc, query):
    for key, cond in query.items():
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
                if op == "$regex":
                    flags = re.IGNORECASE if "i" in query.get(key, {}).get("$options", "") else 0
                    if not re.search(operand, str(value or ""), flags):
                        return False
                if op == "$options":
                    continue
        elif value != cond:
            return False
    return True


class _Result:
    def __init__(self, modified=0):
        self.modified_count = modified


class FakeCursor:
    def __init__(self, docs):
        self.docs = list(docs)

    def sort(self, key, direction=1):
        self.docs.sort(key=lambda d: (d.get(key) is None, d.get(key)), reverse=direction < 0)
        return self

    def limit(self, n):
        self.docs = self.docs[:n]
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
        for d in self.docs:
            if _matches(d, query):
                return dict(d)
        return None

    async def count_documents(self, query):
        return sum(1 for d in self.docs if _matches(d, query))

    async def insert_one(self, doc):
        self.docs.append(dict(doc))
        return _Result(1)

    def _apply(self, doc, update):
        for key, value in (update.get("$set") or {}).items():
            doc[key] = value
        for key, value in (update.get("$inc") or {}).items():
            doc[key] = (doc.get(key) or 0) + value
        for key, value in (update.get("$setOnInsert") or {}).items():
            doc.setdefault(key, value)

    async def update_one(self, query, update, upsert=False):
        for d in self.docs:
            if _matches(d, query):
                self._apply(d, update)
                return _Result(1)
        if upsert:
            doc = {k: v for k, v in query.items() if not isinstance(v, dict)}
            self._apply(doc, update)
            self.docs.append(doc)
            return _Result(1)
        return _Result(0)

    async def update_many(self, query, update):
        n = 0
        for d in self.docs:
            if _matches(d, query):
                self._apply(d, update)
                n += 1
        return _Result(n)

    async def distinct(self, key, query):
        return list({d.get(key) for d in self.docs if _matches(d, query)})


class FakeDB:
    def __init__(self, **collections):
        for name in ("campaigns", "leads", "senders", "messages", "users",
                     "unsubscribes", "bounce_suppressions", "bounce_events"):
            setattr(self, name, FakeCollection(collections.get(name, [])))


def make_campaign(cid, sender_ids, priority=100):
    return {
        "id": cid, "user_id": "u1", "status": "active", "name": cid,
        "daily_limit": 100, "sender_ids": sender_ids,
        "followup_priority": priority, "timezone": "UTC",
        "send_days": None, "send_start_hour": 0, "send_end_hour": 24,
        "gap_min_minutes": 10, "gap_max_minutes": 15, "random_start_minutes": 0,
        "include_unsubscribe": False, "custom_fields": [],
        "steps": [
            {"subject": "Hi {{first_name}}", "body": "step one", "delay_days": 0},
            {"subject": "", "body": "follow up", "delay_days": 3},
        ],
    }


def make_lead(cid, i, step=0):
    return {
        "id": f"{cid}-lead{i}", "campaign_id": cid, "user_id": "u1",
        "email": f"{cid}{i}@example.com", "first_name": "Sam", "company": "Acme",
        "current_step": step, "status": "pending" if step == 0 else "in_progress",
        "next_send_at": NOW - timedelta(hours=1), "sender_id": None, "custom": {},
    }


def make_sender(i):
    return {"id": f"s{i}", "user_id": "u1", "email": f"inbox{i}@example.com",
            "status": "active", "daily_limit": 15, "next_available_at": None,
            "signatures": []}


def install(monkeypatch, fake, deliver):
    monkeypatch.setattr(engine, "db", fake)
    monkeypatch.setattr(engine, "deliver", deliver)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(engine, "sync_outreach_lead_to_crm", noop)


@pytest.mark.asyncio
async def test_two_campaigns_sharing_inboxes_both_send(monkeypatch):
    """H1: with only 4 ready inboxes, the first campaign must not take all 4."""
    senders = [make_sender(i) for i in range(4)]
    sender_ids = [s["id"] for s in senders]
    campaigns = [make_campaign("camp-a", sender_ids), make_campaign("camp-b", sender_ids)]
    leads = [make_lead("camp-a", i) for i in range(10)] + [make_lead("camp-b", i, step=1) for i in range(10)]
    fake = FakeDB(campaigns=campaigns, leads=leads, senders=senders,
                  users=[{"id": "u1", "default_signature": ""}])
    sent = []

    async def deliver(sender, to, subject, html, text, in_reply_to, unsubscribe_url=None, plain_only=False):
        sent.append(to)
        return f"<{to}@example.com>"

    install(monkeypatch, fake, deliver)
    await engine.send_tick()

    by_campaign = {}
    for m in fake.messages.docs:
        by_campaign[m["campaign_id"]] = by_campaign.get(m["campaign_id"], 0) + 1
    # 4 inboxes, each rests after one send: a fair split is 2 + 2, not 4 + 0.
    assert by_campaign == {"camp-a": 2, "camp-b": 2}
    # Campaign B's sends are its due follow-ups (step index 1).
    assert all(m["step_index"] == 1 for m in fake.messages.docs if m["campaign_id"] == "camp-b")


@pytest.mark.asyncio
async def test_many_inboxes_second_campaign_not_starved(monkeypatch):
    senders = [make_sender(i) for i in range(20)]
    sender_ids = [s["id"] for s in senders]
    campaigns = [make_campaign("camp-a", sender_ids), make_campaign("camp-b", sender_ids)]
    leads = [make_lead("camp-a", i) for i in range(10)] + [make_lead("camp-b", i) for i in range(10)]
    fake = FakeDB(campaigns=campaigns, leads=leads, senders=senders,
                  users=[{"id": "u1", "default_signature": ""}])

    async def deliver(sender, to, subject, html, text, in_reply_to, unsubscribe_url=None, plain_only=False):
        return f"<{to}@example.com>"

    install(monkeypatch, fake, deliver)
    await engine.send_tick()
    by_campaign = {}
    for m in fake.messages.docs:
        by_campaign[m["campaign_id"]] = by_campaign.get(m["campaign_id"], 0) + 1
    assert by_campaign == {"camp-a": 10, "camp-b": 10}


@pytest.mark.asyncio
async def test_transient_outage_trips_circuit_breaker_without_burning_inboxes(monkeypatch):
    """H4: a gateway outage stops the tick; inboxes/leads are not destroyed."""
    senders = [make_sender(i) for i in range(20)]
    sender_ids = [s["id"] for s in senders]
    campaigns = [make_campaign("camp-a", sender_ids)]
    leads = [make_lead("camp-a", i) for i in range(20)]
    fake = FakeDB(campaigns=campaigns, leads=leads, senders=senders,
                  users=[{"id": "u1", "default_signature": ""}])
    attempts = []

    async def deliver(sender, to, subject, html, text, in_reply_to, unsubscribe_url=None, plain_only=False):
        attempts.append(to)
        raise RuntimeError("Could not reach the Gmail SMTP gateway over HTTPS")

    install(monkeypatch, fake, deliver)
    await engine.send_tick()

    assert len(attempts) == engine.TRANSIENT_FAILURE_CIRCUIT_LIMIT
    assert all(s["status"] == "active" for s in fake.senders.docs)
    assert all(l["status"] != "bounced" for l in fake.leads.docs)
    assert fake.bounce_suppressions.docs == []
    # Attempted leads are backed off, not left due for an immediate hammering.
    attempted = {l["email"] for l in fake.leads.docs if l["next_send_at"] > NOW}
    assert attempted == set(attempts)


@pytest.mark.asyncio
async def test_sender_block_550_does_not_suppress_lead(monkeypatch):
    senders = [make_sender(0)]
    campaigns = [make_campaign("camp-a", ["s0"])]
    leads = [make_lead("camp-a", 0)]
    fake = FakeDB(campaigns=campaigns, leads=leads, senders=senders,
                  users=[{"id": "u1", "default_signature": ""}])

    async def deliver(sender, to, subject, html, text, in_reply_to, unsubscribe_url=None, plain_only=False):
        raise RuntimeError("550 5.7.1 Service unavailable; Sender address blocked")

    install(monkeypatch, fake, deliver)
    await engine.send_tick()
    assert fake.leads.docs[0]["status"] == "pending"
    assert fake.bounce_suppressions.docs == []
    assert fake.senders.docs[0]["status"] == "active"


@pytest.mark.asyncio
async def test_recipient_550_still_suppresses_lead(monkeypatch):
    senders = [make_sender(0)]
    campaigns = [make_campaign("camp-a", ["s0"])]
    leads = [make_lead("camp-a", 0)]
    fake = FakeDB(campaigns=campaigns, leads=leads, senders=senders,
                  users=[{"id": "u1", "default_signature": ""}])

    async def deliver(sender, to, subject, html, text, in_reply_to, unsubscribe_url=None, plain_only=False):
        raise RuntimeError("550 5.1.1 User unknown")

    install(monkeypatch, fake, deliver)
    await engine.send_tick()
    assert fake.leads.docs[0]["status"] == "bounced"
    assert len(fake.bounce_suppressions.docs) == 1
    assert fake.senders.docs[0]["status"] == "active"
