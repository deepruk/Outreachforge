import pytest

from routers import analytics
from lib import mailer


class UpdateResult:
    def __init__(self, modified_count=1):
        self.modified_count = modified_count


class FakeMessages:
    def __init__(self, row):
        self.row = row
        self.updates = []

    async def find_one(self, query, projection=None):
        return self.row

    async def update_one(self, query, update):
        self.updates.append((query, update))
        return UpdateResult(1 if "$or" in query else 0)


class FakeCollection:
    def __init__(self):
        self.updates = []

    async def update_one(self, query, update):
        self.updates.append((query, update))
        return UpdateResult()


class FakeDB:
    def __init__(self, row):
        self.messages = FakeMessages(row)
        self.leads = FakeCollection()
        self.campaigns = FakeCollection()


@pytest.mark.asyncio
async def test_open_tracking_records_first_and_repeat_open(monkeypatch):
    fake = FakeDB({"id": "m1", "lead_id": "l1", "campaign_id": "c1", "opened_at": None})
    monkeypatch.setattr(analytics, "db", fake)
    monkeypatch.setattr(analytics, "now", lambda: __import__("datetime").datetime.now(__import__("datetime").timezone.utc))
    resp = await analytics.track_open("m1", type("Req", (), {"headers": {"user-agent": "Mozilla/5.0"}})())
    assert resp.media_type == "image/gif"
    assert any("$inc" in update and update["$inc"].get("open_count") == 1 for _, update in fake.messages.updates)
    assert len(fake.leads.updates) == 1
    assert fake.campaigns.updates[0][1]["$inc"]["unique_opens"] == 1


@pytest.mark.asyncio
async def test_open_tracking_ignores_identified_security_scanner(monkeypatch):
    fake = FakeDB({"id": "m1", "lead_id": "l1", "campaign_id": "c1", "opened_at": None})
    monkeypatch.setattr(analytics, "db", fake)
    req = type("Req", (), {"headers": {"user-agent": "Proofpoint Security Scanner"}})()
    resp = await analytics.track_open("m1", req)
    assert resp.media_type == "image/gif"
    assert fake.messages.updates == []


def test_html_tracking_pixel_and_safe_click_links():
    # Open pixel is the only tracking; links are never rewritten,
    # even when a legacy track_clicks=True is passed/stored.
    html = mailer.build_html("Hi <Sam>\nVisit https://example.com/path", "m1", "https://outreachforge.onrender.com", True, True)
    assert 'src="https://outreachforge.onrender.com/api/t/o/m1.gif"' in html
    assert "/api/t/c/" not in html
    assert 'href="https://example.com/path"' in html
    assert "Hi &lt;Sam&gt;" in html


# --- Deliverability MIME fixes (offline construction only, never sent) ---
import email as _email
import email.policy as _email_policy
import inspect as _inspect

from models.schemas import CampaignOut as _CampaignOut, CampaignTestEmailIn as _CampaignTestEmailIn

SENDER = {"email": "deep@rohencepro.com", "from_name": "Deepanshu Singh"}
SIG = "Kind Regards,\nDeepanshu Singh\nFounder | Rohence"


def _parsed(msg):
    return _email.parser.BytesParser(policy=_email_policy.default).parsebytes(msg.as_bytes())


def test_plain_only_is_single_text_part_with_date():
    msg = mailer.build_message(
        SENDER, "lead@example.com", "Quick question",
        "<div>html</div>", "Hi Sam,\n\nPlain body.\n\nBest,\nDeepanshu",
        plain_only=True,
    )
    raw = msg.as_bytes()
    parsed = _parsed(msg)
    assert not parsed.is_multipart()
    assert parsed.get_content_type() == "text/plain"
    assert parsed["Date"]
    assert parsed["Message-ID"].endswith("@rohencepro.com>")
    assert b"text/html" not in raw
    assert b"base64" not in raw.lower()
    assert "Plain body." in parsed.get_content()


def test_html_mode_is_multipart_alternative_quoted_printable():
    msg = mailer.build_message(
        SENDER, "lead@example.com", "Quick question",
        "<div>Hi Sam</div>", "Hi Sam",
        unsubscribe_url="https://app.rohenceflow.com/api/u/m1",
        plain_only=False,
    )
    parsed = _parsed(msg)
    assert parsed.is_multipart()
    assert [p.get_content_type() for p in parsed.iter_parts()] == ["text/plain", "text/html"]
    for part in parsed.iter_parts():
        assert part["Content-Transfer-Encoding"] in ("7bit", "quoted-printable")
    assert parsed["Date"]
    # Compliance exit stays: RFC 8058 one-click headers untouched.
    assert parsed["List-Unsubscribe"] == "<https://app.rohenceflow.com/api/u/m1>"
    assert parsed["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


def test_unicode_body_and_subject_round_trip_without_base64():
    msg = mailer.build_message(
        SENDER, "lead@example.com", "Café — quick question ☕",
        "<div>unused</div>", "Hi José,\n\nNaïve café — ₹100 budget.\n\nBest,\nDeepanshu",
        plain_only=True,
    )
    raw = msg.as_bytes()
    parsed = _parsed(msg)
    assert "base64" not in raw.decode("ascii", "ignore").lower()
    assert str(parsed["Subject"]) == "Café — quick question ☕"
    assert "Naïve café — ₹100 budget." in parsed.get_content()


def test_threading_headers_preserved():
    msg = mailer.build_message(
        SENDER, "lead@example.com", "Re: Quick question", "", "Following up.",
        in_reply_to="<first@rohencepro.com>", plain_only=True,
    )
    parsed = _parsed(msg)
    assert parsed["In-Reply-To"] == "<first@rohencepro.com>"
    assert parsed["References"] == "<first@rohencepro.com>"


def test_signature_not_stacked_on_existing_signoff():
    body = "Hi Sam,\n\nWorth a look?\n\nBest,\nDeepanshu"
    assert mailer.append_signature(body, SIG) == body
    body2 = "Hi Sam,\n\nWorth a look?\n\nKind Regards,\nDeepanshu Singh\nFounder | Rohence"
    assert mailer.append_signature(body2, SIG) == body2
    body3 = "Hi Sam,\n\nWorth a look?\n\nBest, Deepanshu"
    assert mailer.append_signature(body3, SIG) == body3


def test_signature_appended_when_no_signoff():
    body = "Hi Sam,\n\nWorth a look?"
    out = mailer.append_signature(body, SIG)
    assert out.endswith(SIG + "\n")
    assert out.count("Deepanshu Singh") == 1


def test_preheader_has_no_padding_fingerprint():
    html = mailer.build_html("Hi Sam", "m1", "https://app.rohenceflow.com",
                             False, False, preheader="Preview text")
    assert "Preview text" in html
    assert "&nbsp;" not in html
    assert "&zwnj;" not in html


def test_manual_inbox_sends_plain_unless_tracking_on():
    from routers import inbox

    for fn in (inbox.compose, inbox.reply):
        assert "plain_only=not body.track_opens" in _inspect.getsource(fn)


def test_new_campaign_defaults_are_plain_and_untracked():
    # Schema-level defaults used for test sends and campaign output.
    assert _CampaignTestEmailIn(to_email="a@example.com", sender_id="s1").plain_text_only is True
    assert _CampaignOut.model_fields["plain_text_only"].default is True
    assert _CampaignOut.model_fields["include_unsubscribe"].default is True
    # Creation defaults in the campaigns router.
    from routers import campaigns

    src = _inspect.getsource(campaigns.create_campaign)
    assert '"track_opens": False' in src
    assert '"track_clicks": False' in src
    assert '"plain_text_only": True' in src
    assert '"include_unsubscribe": True' in src


# --- Plain text always; open pixel is the only tracking ---

def test_plain_default_no_pixel_no_rewritten_links():
    # build_message defaults to plain: single part, raw URL, no pixel/redirect.
    html = mailer.build_html("Hi Sam\nVisit https://example.com/path", "m1",
                             "https://app.rohenceflow.com", False, True)
    assert "/api/t/o/" not in html and "/api/t/c/" not in html
    msg = mailer.build_message(
        SENDER, "lead@example.com", "Quick question", html,
        "Hi Sam\nVisit https://example.com/path",
    )
    parsed = _parsed(msg)
    assert not parsed.is_multipart()
    assert parsed.get_content_type() == "text/plain"
    assert "https://example.com/path" in parsed.get_content()
    raw = msg.as_bytes().decode("ascii", "ignore")
    assert "/api/t/c/" not in raw and "/api/t/o/" not in raw


def test_open_tracking_on_has_pixel_but_links_not_rewritten():
    html = mailer.build_html("Hi Sam\nVisit https://example.com/path", "m1",
                             "https://app.rohenceflow.com", True, True)
    assert 'src="https://app.rohenceflow.com/api/t/o/m1.gif"' in html
    assert "/api/t/c/" not in html
    assert 'href="https://example.com/path"' in html
    # Pixel requires an HTML part: multipart text + HTML.
    msg = mailer.build_message(
        SENDER, "lead@example.com", "Quick question", html,
        "Hi Sam\nVisit https://example.com/path", plain_only=False,
    )
    parsed = _parsed(msg)
    assert [p.get_content_type() for p in parsed.iter_parts()] == ["text/plain", "text/html"]


def test_stored_track_clicks_true_still_no_rewrite_in_engine():
    from lib import engine

    src = _inspect.getsource(engine)
    assert "track_clicks = False" in src
    assert 'c.get("track_clicks"' not in src
    assert 'step.get("track_clicks")' not in src
    # Plain unless opens explicitly on, whatever legacy plain_text_only says.
    assert "plain_only = not track_opens" in src


def test_deliver_and_send_defaults_are_plain():
    from lib import engine

    assert _inspect.signature(engine.deliver).parameters["plain_only"].default is True
    assert _inspect.signature(mailer.send_email).parameters["plain_only"].default is True
    assert _inspect.signature(mailer.build_message).parameters["plain_only"].default is True


def test_campaign_output_and_update_force_click_tracking_off():
    from routers import campaigns

    out_src = _inspect.getsource(campaigns._out)
    assert '"track_clicks": False' in out_src
    upd_src = _inspect.getsource(campaigns.update_campaign)
    assert 'upd["track_clicks"] = False' in upd_src
    # Test sends are always plain text with no tracking.
    test_src = _inspect.getsource(campaigns.send_campaign_test_email)
    assert "plain_only=True" in test_src
