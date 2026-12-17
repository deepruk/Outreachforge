"""IMAP sync freshness: last_synced_at means last *successful* check.

Regression for 2026-12-18: sync cycles completed with errors=0, but quiet
inboxes showed "1h/2h ago" in Sender Accounts because the timestamp was only
written when the UID cursor advanced (i.e. new mail arrived), and stale
last_error text was never cleared on success.
"""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from lib import engine

OLD = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc)


class FakeSenders:
    def __init__(self, docs):
        self.docs = docs

    async def update_one(self, q, upd, upsert=False):
        for d in self.docs:
            if all(d.get(k) == v for k, v in q.items() if not isinstance(v, dict)):
                d.update(upd.get("$set") or {})
                return type("R", (), {"modified_count": 1})()
        return type("R", (), {"modified_count": 0})()


class FakeDB:
    def __init__(self, senders):
        self.senders = FakeSenders(senders)


def _sender(**over):
    doc = {"id": "s1", "user_id": "u1", "email": "a@example.com",
           "auth_type": "smtp", "status": "active", "last_uid": 42,
           "last_synced_at": OLD, "last_error": "The read operation timed out"}
    doc.update(over)
    return doc


@pytest.mark.asyncio
async def test_empty_sync_updates_timestamp_and_clears_error(monkeypatch):
    sender = _sender()
    monkeypatch.setattr(engine, "db", FakeDB([sender]))
    # No new mail: cursor does not advance.
    monkeypatch.setattr(engine.mailer, "fetch_new", lambda s, cursor: ([], cursor))
    count, error = await engine._sync_sender_safely(sender)
    assert (count, error) == (0, None)
    assert sender["last_synced_at"] > OLD
    assert sender["last_error"] == ""
    assert sender["last_uid"] == 42


@pytest.mark.asyncio
async def test_successful_sync_recovers_error_status(monkeypatch):
    sender = _sender(status="error")
    monkeypatch.setattr(engine, "db", FakeDB([sender]))
    monkeypatch.setattr(engine.mailer, "fetch_new", lambda s, cursor: ([], cursor))
    await engine._sync_sender_safely(sender)
    assert sender["status"] == "active"
    assert sender["last_error"] == ""


@pytest.mark.asyncio
async def test_failed_sync_keeps_timestamp_records_safe_error(monkeypatch):
    sender = _sender(last_error="")
    monkeypatch.setattr(engine, "db", FakeDB([sender]))

    def boom(s, cursor):
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(engine.mailer, "fetch_new", boom)
    count, error = await engine._sync_sender_safely(sender)
    assert count == 0 and error
    assert sender["last_synced_at"] == OLD  # last *successful* check unchanged
    assert "timed out" in sender["last_error"].lower()


@pytest.mark.asyncio
async def test_batch_counts_synced_and_failed(monkeypatch):
    ok = _sender(id="s1", email="ok@example.com")
    bad = _sender(id="s2", email="bad@example.com")
    monkeypatch.setattr(engine, "db", FakeDB([ok, bad]))

    def fetch(s, cursor):
        if s["id"] == "s2":
            raise TimeoutError("timed out")
        return [], cursor

    monkeypatch.setattr(engine.mailer, "fetch_new", fetch)
    total, errors, synced, failed = await engine._sync_sender_batch([ok, bad])
    assert (total, synced, failed) == (0, 1, 1)
    assert len(errors) == 1 and "bad@example.com" in errors[0]
    assert ok["last_synced_at"] > OLD
    assert bad["last_synced_at"] == OLD


@pytest.mark.asyncio
async def test_sync_loop_ticks_independently(monkeypatch):
    ticks = []
    done = asyncio.Event()

    async def fake_tick():
        ticks.append(1)
        done.set()

    monkeypatch.setattr(engine, "sync_tick", fake_tick)
    monkeypatch.setenv("IMAP_SYNC_INTERVAL_SECONDS", "30")
    task = asyncio.create_task(engine._sync_loop())
    try:
        await asyncio.wait_for(done.wait(), timeout=2)
    finally:
        task.cancel()
    assert ticks == [1]
