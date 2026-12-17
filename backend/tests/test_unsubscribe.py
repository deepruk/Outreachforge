"""M2: GET must never unsubscribe (scanner prefetch); POST one-click must."""
import pytest

from routers import analytics


class FakeMessages:
    def __init__(self, row):
        self.row = row

    async def find_one(self, query, projection=None):
        return self.row


class FakeDB:
    def __init__(self, row):
        self.messages = FakeMessages(row)


class FakeRequest:
    def __init__(self, form=None):
        self._form = form or {}

    async def form(self):
        return self._form


@pytest.fixture
def unsub_calls(monkeypatch):
    calls = []

    async def fake_unsubscribe(mid):
        calls.append(mid)
        return True

    monkeypatch.setattr(analytics, "unsubscribe_message", fake_unsubscribe)
    monkeypatch.setattr(analytics, "db", FakeDB({"id": "m1"}))
    return calls


@pytest.mark.asyncio
async def test_get_shows_confirmation_and_does_not_unsubscribe(unsub_calls):
    resp = await analytics.unsubscribe_get("m1")
    assert resp.status_code == 200
    body = resp.body.decode()
    assert 'method="post"' in body
    assert "Unsubscribe" in body
    assert unsub_calls == []


@pytest.mark.asyncio
async def test_get_unknown_message_is_404_and_does_not_unsubscribe(monkeypatch, unsub_calls):
    monkeypatch.setattr(analytics, "db", FakeDB(None))
    resp = await analytics.unsubscribe_get("missing")
    assert resp.status_code == 404
    assert unsub_calls == []


@pytest.mark.asyncio
async def test_post_one_click_unsubscribes_and_returns_ok(unsub_calls):
    # RFC 8058: mail client POSTs List-Unsubscribe=One-Click, no confirm field.
    result = await analytics.unsubscribe_post("m1", FakeRequest({"List-Unsubscribe": "One-Click"}))
    assert result == {"ok": True}
    assert unsub_calls == ["m1"]


@pytest.mark.asyncio
async def test_post_confirmation_form_unsubscribes_with_page(unsub_calls):
    resp = await analytics.unsubscribe_post("m1", FakeRequest({"confirm": "1"}))
    assert resp.status_code == 200
    assert "unsubscribed" in resp.body.decode().lower()
    assert unsub_calls == ["m1"]
