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


# --- Short unsubscribe link (/api/u/<token>); old /api/u/<id> and root /u/<token> keep working ---
import inspect
import re
import string

from lib import engine, mailer
from lib.util import UNSUB_TOKEN_LENGTH, new_unsub_token

SHORT_URL = "https://app.rohenceflow.com/api/u/x7k2p9Qm4a"


def test_token_is_short_base62_and_unique():
    tokens = [new_unsub_token() for _ in range(2000)]
    assert all(len(t) == UNSUB_TOKEN_LENGTH == 10 for t in tokens)
    assert all(set(t) <= set(string.ascii_letters + string.digits) for t in tokens)
    assert len(set(tokens)) == len(tokens)  # no collisions in practice
    # CSPRNG, not random/hash of ids: tokens must not be derivable.
    from lib import util
    assert "secrets.choice" in inspect.getsource(util.new_unsub_token)


def test_plain_text_footer_is_short_and_human():
    body = "Hi Sam,\n\nWorth a look?\n\nBest,\nDeepanshu" + engine.UNSUB_FOOTER.format(url=SHORT_URL)
    assert body.endswith(f"Don't want these emails? Unsubscribe: {SHORT_URL}")
    assert "app.rohenceflow.com/u/" not in body  # root /u/ rewrite is not deployed
    msg = mailer.build_message(
        {"email": "deep@rohencehq.com", "from_name": "Deepanshu"}, "lead@example.com",
        "Quick question", "", body, unsubscribe_url=SHORT_URL, plain_only=True)
    assert not msg.is_multipart()  # plain default unchanged
    assert msg["List-Unsubscribe"] == f"<{SHORT_URL}>"  # RFC 8058 header, short URL
    assert msg["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


def test_html_shows_only_the_word_unsubscribe():
    body = "Hi Sam,\n\nWorth a look?\n\nBest,\nDeepanshu" + engine.UNSUB_FOOTER.format(url=SHORT_URL)
    html = mailer.build_html(body, "m1", "https://app.rohenceflow.com", True, False)
    assert f'href="{SHORT_URL}"' in html
    assert ">Unsubscribe</a>" in html
    visible = re.sub(r"<[^>]+>", " ", html)
    assert SHORT_URL not in visible  # URL hidden behind the word
    assert "Don't want these emails" not in visible
    assert "/api/t/c/" not in html  # no click tracking reintroduced


def test_html_still_converts_old_long_footer():
    old = "Hi Sam\n\n--\nNot interested? Unsubscribe here: https://app.rohenceflow.com/api/u/abc-123"
    html = mailer.build_html(old, "m1", "https://app.rohenceflow.com", True, False)
    assert 'href="https://app.rohenceflow.com/api/u/abc-123"' in html
    assert ">Unsubscribe</a>" in html


class _Cursor:
    def __init__(self, rows):
        self.rows = rows

    def __aiter__(self):
        self._it = iter(self.rows)
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


class _Collection:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.updates = []

    def _match(self, row, query):
        if "$or" in query:
            return any(self._match(row, q) for q in query["$or"])
        return all(row.get(k) == v for k, v in query.items()
                   if not isinstance(v, dict))

    async def find_one(self, query, projection=None):
        for row in self.rows:
            if self._match(row, query):
                return row
        return None

    def find(self, query, projection=None):
        return _Cursor([r for r in self.rows if self._match(r, query)])

    async def update_one(self, query, update, upsert=False):
        self.updates.append((query, update, upsert))
        return UpdateResultShim()

    async def update_many(self, query, update):
        self.updates.append((query, update, False))
        return UpdateResultShim()


class UpdateResultShim:
    modified_count = 1


class _EngineDB:
    def __init__(self):
        self.messages = _Collection([{
            "id": "msg-1", "unsub_token": "x7k2p9Qm4a", "user_id": "u1",
            "to_email": "Lead@Example.com", "campaign_id": "c1"}])
        self.unsubscribes = _Collection()
        self.leads = _Collection([{"id": "l1", "user_id": "u1", "email": "lead@example.com"}])


@pytest.mark.asyncio
@pytest.mark.parametrize("identifier", ["x7k2p9Qm4a", "msg-1"])  # new token, old id
async def test_unsubscribe_by_token_and_old_id_suppresses_workspace_wide(monkeypatch, identifier):
    fake = _EngineDB()
    monkeypatch.setattr(engine, "db", fake)

    async def no_crm(*args, **kwargs):
        return None

    monkeypatch.setattr(engine, "sync_outreach_lead_to_crm", no_crm)
    assert await engine.unsubscribe_message(identifier) is True
    # Message flagged, suppression row upserted, all leads for the email stopped.
    assert fake.messages.updates[0][0] == {"id": "msg-1"}
    assert fake.unsubscribes.updates[0][0] == {"user_id": "u1", "email": "lead@example.com"}
    assert fake.unsubscribes.updates[0][2] is True  # upsert
    assert fake.leads.updates[0][1]["$set"]["status"] == "unsubscribed"


@pytest.mark.asyncio
async def test_unsubscribe_unknown_token_is_false(monkeypatch):
    fake = _EngineDB()
    monkeypatch.setattr(engine, "db", fake)
    assert await engine.unsubscribe_message("zzzzzzzzzz") is False
    assert fake.unsubscribes.updates == []


@pytest.mark.asyncio
async def test_get_short_token_shows_confirmation_unknown_is_same_404(monkeypatch):
    fake = _EngineDB()
    monkeypatch.setattr(analytics, "db", fake)
    resp = await analytics.unsubscribe_get("x7k2p9Qm4a")
    assert resp.status_code == 200
    assert 'method="post"' in resp.body.decode()
    missing = await analytics.unsubscribe_get("zzzzzzzzzz")
    assert missing.status_code == 404
    assert "no longer valid" in missing.body.decode()


def test_engine_generates_short_url_and_stores_token():
    src = inspect.getsource(engine)
    assert 'unsub_url = f"{base_url()}/api/u/{unsub_token}"' in src
    assert 'f"{base_url()}/u/{unsub_token}"' not in src  # root /u/ rewrite not deployed
    assert '"unsub_token": unsub_token' in src
    assert "/api/u/{mid}" not in src
