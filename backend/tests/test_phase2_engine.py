"""Phase 2 engine: DSN classification, OOO resume, A/B on replies, guardrail."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from lib import engine
from lib.engine import classify_dsn, parse_ooo_resume

AT = datetime(2026, 12, 17, tzinfo=timezone.utc)  # Thursday


def test_dsn_hard_soft_sender_block():
    assert classify_dsn("Final-Recipient: rfc822; a@b.com\nStatus: 5.1.1\nDiagnostic-Code: smtp; 550 user unknown") == "hard"
    assert classify_dsn("Status: 4.2.2\nDiagnostic-Code: smtp; 452 mailbox full") == "soft"
    assert classify_dsn("554 5.7.1 Sender address blocked for abuse") == "sender_block"
    assert classify_dsn("Delivery failed for unspecified reasons") == "unknown"
    assert classify_dsn("550 something ambiguous") == "soft"  # retry-limited, not suppress


def test_ooo_resume_dates():
    assert parse_ooo_resume("I am out of office until 2026-12-28", AT).date().isoformat() == "2026-12-29"
    assert parse_ooo_resume("Back on 5 January", AT).date().isoformat() == "2027-01-06"
    assert parse_ooo_resume("returning on January 5", AT).date().isoformat() == "2027-01-06"
    # until Monday (from Thursday) -> resume Tuesday
    assert parse_ooo_resume("out of office until Monday", AT).weekday() == 1
    assert parse_ooo_resume("away, no date given", AT) == AT + timedelta(days=8)


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = docs or []

    async def count_documents(self, q):
        def match(d):
            for k, v in q.items():
                if isinstance(v, dict) and "$ne" in v:
                    if d.get(k) == v["$ne"]:
                        return False
                elif d.get(k) != v:
                    return False
            return True
        return sum(1 for d in self.docs if match(d))

    async def update_one(self, q, upd, upsert=False):
        for d in self.docs:
            if all(d.get(k) == v for k, v in q.items() if not isinstance(v, dict)):
                d.update(upd.get("$set") or {})
                return type("R", (), {"modified_count": 1})()
        return type("R", (), {"modified_count": 0})()

    async def insert_one(self, doc):
        self.docs.append(doc)


class FakeDB:
    def __init__(self, messages, campaigns):
        self.messages = FakeCollection(messages)
        self.campaigns = FakeCollection(campaigns)
        self.notifications = FakeCollection()


def _msgs(variant, sent, replied, opened=0):
    return [{"campaign_id": "c1", "step_index": 0, "variant": variant,
             "replied_at": AT if i < replied else None,
             "opened_at": AT if i < opened else None} for i in range(sent)]


@pytest.mark.asyncio
async def test_ab_winner_on_replies_not_opens(monkeypatch):
    # A wins opens hugely, B wins replies -> B must win.
    fake = FakeDB(_msgs("a", 100, 1, opened=90) + _msgs("b", 100, 6, opened=10),
                  [{"id": "c1", "steps": [{}]}])
    monkeypatch.setattr(engine, "db", fake)
    winner, _ = await engine.decide_winner({"id": "c1"}, 0, {})
    assert winner == "b"


@pytest.mark.asyncio
async def test_ab_no_winner_without_enough_replies(monkeypatch):
    fake = FakeDB(_msgs("a", 100, 1) + _msgs("b", 100, 1), [{"id": "c1", "steps": [{}]}])
    monkeypatch.setattr(engine, "db", fake)
    winner, _ = await engine.decide_winner({"id": "c1"}, 0, {})
    assert winner is None


@pytest.mark.asyncio
async def test_bounce_guardrail_pauses_campaign(monkeypatch):
    msgs = [{"campaign_id": "c1", "bounced": i < 10} for i in range(100)]
    fake = FakeDB(msgs, [{"id": "c1", "user_id": "u1", "status": "active"}])
    monkeypatch.setattr(engine, "db", fake)
    assert await engine.check_bounce_guardrail("u1", "c1") is True
    assert fake.campaigns.docs[0]["status"] == "paused"
    assert "guardrail_reason" in fake.campaigns.docs[0]
    assert len(fake.notifications.docs) == 1


@pytest.mark.asyncio
async def test_bounce_guardrail_below_threshold(monkeypatch):
    msgs = [{"campaign_id": "c1", "bounced": i < 2} for i in range(100)]
    fake = FakeDB(msgs, [{"id": "c1", "user_id": "u1", "status": "active"}])
    monkeypatch.setattr(engine, "db", fake)
    assert await engine.check_bounce_guardrail("u1", "c1") is False
