"""H4: SMTP error classification + sender failure thresholds."""
import pytest

from lib import engine
from lib.engine import classify_send_error


@pytest.mark.parametrize("err,expected", [
    ("550 5.1.1 User unknown", "recipient"),
    ("550-5.1.1 The email account that you tried to reach does not exist", "recipient"),
    ("553 5.1.3 Invalid mailbox name", "recipient"),
    ("553 sorry, that user doesn't exist here", "recipient"),
    ("550 mailbox unavailable", "recipient"),
    ("554 5.7.1 Service unavailable; Sender address blocked", "sender_block"),
    ("550 5.7.1 Message blocked due to spam content", "sender_block"),
    ("550 5.7.26 Unauthenticated email is not accepted due to domain policy", "sender_block"),
    ("550 Sender address blocked for abuse", "sender_block"),
    ("535 5.7.8 Username and Password not accepted", "auth"),
    ("SMTP AUTH authentication failed", "auth"),
    ("Google authorization expired or was revoked", "auth"),
    ("421 4.7.0 Temporary failure, try again later", "transient"),
    ("450 4.2.0 Mailbox busy, greylisted", "transient"),
    ("452 4.2.2 Mailbox full", "transient"),
    ("Could not reach the Gmail SMTP gateway over HTTPS", "transient"),
    ("SMTP gateway returned HTTP 503", "transient"),
    ("Connection timed out", "transient"),
    ("550", "transient"),  # bare/ambiguous: never suppress on this alone
    ("something entirely unexpected", "transient"),
])
def test_classify_send_error(err, expected):
    assert classify_send_error(RuntimeError(err)) == expected


class _FakeSenders:
    def __init__(self):
        self.updates = []

    async def update_one(self, query, update):
        self.updates.append((query, update))


class _FakeDB:
    def __init__(self):
        self.senders = _FakeSenders()


@pytest.mark.asyncio
async def test_single_transient_failure_does_not_error_inbox(monkeypatch):
    monkeypatch.setattr(engine, "db", _FakeDB())
    sender = {"id": "s1", "status": "active"}
    await engine.record_sender_send_failure(sender, "transient", "gateway timeout")
    assert sender["status"] == "active"
    assert sender["consecutive_send_failures"] == 1
    assert sender["next_available_at"] is not None


@pytest.mark.asyncio
async def test_repeated_auth_failures_error_inbox_only_at_limit(monkeypatch):
    monkeypatch.setattr(engine, "db", _FakeDB())
    sender = {"id": "s1", "status": "active"}
    for _ in range(engine.AUTH_FAILURE_LIMIT - 1):
        await engine.record_sender_send_failure(sender, "auth", "535 auth failed")
        assert sender["status"] == "active"
    await engine.record_sender_send_failure(sender, "auth", "535 auth failed")
    assert sender["status"] == "error"


@pytest.mark.asyncio
async def test_success_resets_failure_counters(monkeypatch):
    fake = _FakeDB()
    monkeypatch.setattr(engine, "db", fake)
    sender = {"id": "s1", "status": "active", "consecutive_send_failures": 2, "auth_failure_count": 1}
    await engine.record_sender_send_success(sender)
    assert sender["consecutive_send_failures"] == 0
    assert sender["auth_failure_count"] == 0
    assert fake.senders.updates
