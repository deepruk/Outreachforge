"""Provider matching: MX classification, sender derivation, engine routing, import split."""
import asyncio

import routers.campaigns as campaigns
from lib.engine import choose_sender
from lib.provider import (
    classify_mx_records,
    detect_domain_provider,
    detect_email_providers,
    routing_bucket,
    sender_provider,
)
from models.schemas import LeadImport


# ---------- MX classification ----------

def test_classify_google_mx():
    assert classify_mx_records(["1 aspmx.l.google.com.", "5 alt1.aspmx.l.google.com."]) == "google"
    assert classify_mx_records(["10 mail.googlemail.com."]) == "google"


def test_classify_microsoft_mx():
    assert classify_mx_records(["0 example-com.mail.protection.outlook.com."]) == "microsoft"


def test_classify_other_mx():
    assert classify_mx_records(["10 mx1.mailhost.example.net."]) == "other"
    assert classify_mx_records(["10 in1-smtp.messagingengine.com."]) == "other"


def test_classify_no_mx_is_unknown():
    assert classify_mx_records([]) == "unknown"
    assert classify_mx_records([""]) == "unknown"


def test_classify_lowest_priority_mx_wins():
    records = ["20 backup.mail.protection.outlook.com.", "1 aspmx.l.google.com."]
    assert classify_mx_records(records) == "google"


def test_detect_known_consumer_domains_without_dns():
    def boom(domain):
        raise AssertionError("DNS must not be queried for known domains")
    assert detect_domain_provider("gmail.com", query=boom) == "google"
    assert detect_domain_provider("outlook.com", query=boom) == "microsoft"


def test_detect_lookup_failure_is_unknown_not_raised():
    def fail(domain):
        raise OSError("network down")
    assert detect_domain_provider("some-company.example", query=fail) == "unknown"


def test_detect_email_providers_dedupes_domains(monkeypatch):
    import lib.provider as provider
    calls = []

    def fake_query(domain):
        calls.append(domain)
        return ["1 aspmx.l.google.com."] if domain == "acme.example" else ["0 x.mail.protection.outlook.com."]

    monkeypatch.setattr(provider, "_doh_mx_query", fake_query)
    provider._cache.clear()
    result = asyncio.run(detect_email_providers(
        ["a@acme.example", "b@acme.example", "c@beta.example", "d@gmail.com"]))
    assert result == {"a@acme.example": "google", "b@acme.example": "google",
                      "c@beta.example": "microsoft", "d@gmail.com": "google"}
    assert sorted(calls) == ["acme.example", "beta.example"]


# ---------- sender derivation ----------

def test_sender_provider_derivation():
    assert sender_provider({"auth_type": "google_oauth", "smtp_host": "anything"}) == "google"
    assert sender_provider({"auth_type": "smtp", "smtp_host": "smtp.gmail.com"}) == "google"
    assert sender_provider({"auth_type": "smtp", "smtp_host": "smtp.office365.com"}) == "microsoft"
    assert sender_provider({"auth_type": "smtp", "smtp_host": "outlook.office365.com"}) == "microsoft"
    assert sender_provider({"auth_type": "smtp", "smtp_host": "smtp.zoho.com"}) == "other"
    assert sender_provider({}) == "other"


def test_routing_bucket_unknown_counts_as_other():
    assert routing_bucket("unknown") == "other"
    assert routing_bucket(None) == "other"
    assert routing_bucket("google") == "google"


# ---------- engine routing ----------

G = {"id": "g1", "auth_type": "google_oauth", "smtp_host": "smtp.gmail.com"}
G2 = {"id": "g2", "auth_type": "smtp", "smtp_host": "smtp.gmail.com"}
M = {"id": "m1", "auth_type": "smtp", "smtp_host": "smtp.office365.com"}
O = {"id": "o1", "auth_type": "smtp", "smtp_host": "smtp.zoho.com"}


def test_off_mode_uses_most_capacity():
    assert choose_sender([G, M], None, {"g1": 1, "m1": 9},
                         lead_provider="google", provider_matching="off") is M


def test_prefer_picks_matching_provider_over_capacity():
    assert choose_sender([G, M], None, {"g1": 1, "m1": 9},
                         lead_provider="google", provider_matching="prefer") is G
    assert choose_sender([G, M], None, {"g1": 9, "m1": 1},
                         lead_provider="microsoft", provider_matching="prefer") is M


def test_prefer_falls_back_when_no_match_available():
    assert choose_sender([M], None, {"m1": 3},
                         lead_provider="google", provider_matching="prefer") is M


def test_prefer_unknown_lead_prefers_other_senders():
    assert choose_sender([G, O], None, {"g1": 9, "o1": 1},
                         lead_provider="unknown", provider_matching="prefer") is O


def test_strict_only_matching_provider():
    assert choose_sender([G, M], None, {"g1": 1, "m1": 9},
                         lead_provider="google", provider_matching="strict") is G
    assert choose_sender([M, O], None, {"m1": 9, "o1": 9},
                         lead_provider="google", provider_matching="strict") is None


def test_strict_other_lead_waits_without_other_sender():
    assert choose_sender([G, M], None, {"g1": 5, "m1": 5},
                         lead_provider="other", provider_matching="strict") is None
    assert choose_sender([G, O], None, {"g1": 5, "o1": 1},
                         lead_provider="unknown", provider_matching="strict") is O


def test_original_sender_wins_over_provider_matching():
    # Follow-up thread continuity beats matching, in every mode.
    for mode in ("off", "prefer", "strict"):
        assert choose_sender([G, M], "m1", {"g1": 9, "m1": 1},
                             lead_provider="google", provider_matching=mode) is M


def test_matching_picks_most_capacity_within_provider():
    assert choose_sender([G, G2, M], None, {"g1": 2, "g2": 7, "m1": 99},
                         lead_provider="google", provider_matching="strict") is G2


# ---------- import split ----------

class FakeCollection:
    def __init__(self, docs=None):
        self.docs = docs or []

    def _match(self, doc, flt):
        return all(doc.get(k) == v or (isinstance(v, dict) and "$in" in v and doc.get(k) in v["$in"])
                   for k, v in flt.items())

    async def distinct(self, field, flt):
        return sorted({d[field] for d in self.docs if self._match(d, flt)})

    async def find_one(self, flt, proj=None):
        return next((d for d in self.docs if self._match(d, flt)), None)

    async def update_one(self, flt, upd, upsert=False):
        return None

    async def insert_many(self, docs):
        self.docs.extend(docs)


class ImportFakeDB:
    def __init__(self):
        self.campaigns = FakeCollection([{"id": "c1", "user_id": "u1", "status": "paused"}])
        self.leads = FakeCollection([])
        self.unsubscribes = FakeCollection([])
        self.bounce_suppressions = FakeCollection([])


def test_import_detects_providers_and_reports_split(monkeypatch):
    fake = ImportFakeDB()
    monkeypatch.setattr(campaigns, "db", fake)

    async def fake_detect(emails):
        mapping = {"acme.example": "google", "beta.example": "microsoft",
                   "gamma.example": "other"}
        return {e: mapping.get(e.split("@")[-1], "unknown") for e in emails}

    monkeypatch.setattr(campaigns, "detect_email_providers", fake_detect)
    async def fake_mx(emails):
        return {e: "mx" for e in emails}
    monkeypatch.setattr(campaigns, "detect_mx_presence", fake_mx)
    body = LeadImport(leads=[{"email": e} for e in (
        "a@acme.example", "b@beta.example", "c@gamma.example", "d@delta.example")])
    result = asyncio.run(campaigns.import_leads("c1", body, {"id": "u1"}))
    assert result.added == 4
    assert (result.provider_google, result.provider_microsoft,
            result.provider_other, result.provider_unknown) == (1, 1, 1, 1)
    stored = {d["email"]: d["email_provider"] for d in fake.leads.docs}
    assert stored["a@acme.example"] == "google"
    assert stored["d@delta.example"] == "unknown"


# ---------- engine slice behaviour (real queue code, fake Mongo) ----------

import pytest

from lib import engine
from tests.test_engine_fairness import FakeDB, install, make_campaign, make_lead


def _sender(sid, host, auth="smtp", resting=False):
    from datetime import timedelta
    from tests.test_engine_fairness import NOW
    return {"id": sid, "user_id": "u1", "email": f"{sid}@example.com", "status": "active",
            "daily_limit": 15, "auth_type": auth, "smtp_host": host, "signatures": [],
            "next_available_at": NOW + timedelta(hours=1) if resting else None}


async def _run(monkeypatch, campaign, leads, senders):
    fake = FakeDB(campaigns=[campaign], leads=leads, senders=senders,
                  users=[{"id": "u1", "default_signature": ""}])
    sent = []

    async def deliver(sender, to, subject, html, text, in_reply_to, unsubscribe_url=None, plain_only=False):
        sent.append((sender["id"], to))
        return f"<{to}@example.com>"

    install(monkeypatch, fake, deliver)
    await engine.send_tick()
    return fake, sent


@pytest.mark.asyncio
async def test_strict_google_lead_waits_without_google_inbox(monkeypatch):
    campaign = make_campaign("camp-a", ["m1"])
    campaign["provider_matching"] = "strict"
    lead = make_lead("camp-a", 0)
    lead["email_provider"] = "google"
    fake, sent = await _run(monkeypatch, campaign, [lead],
                            [_sender("m1", "smtp.office365.com")])
    assert sent == []
    assert fake.leads.docs[0]["status"] == "pending"


@pytest.mark.asyncio
async def test_prefer_routes_google_lead_to_google_inbox(monkeypatch):
    campaign = make_campaign("camp-a", ["m1", "g1"])
    campaign["provider_matching"] = "prefer"
    lead = make_lead("camp-a", 0)
    lead["email_provider"] = "google"
    fake, sent = await _run(monkeypatch, campaign, [lead],
                            [_sender("m1", "smtp.office365.com"),
                             _sender("g1", "smtp.gmail.com", auth="google_oauth")])
    assert sent == [("g1", lead["email"])]
    assert fake.messages.docs[0]["sender_provider"] == "google"
    assert fake.messages.docs[0]["lead_provider"] == "google"


@pytest.mark.asyncio
async def test_followup_waits_for_original_inbox(monkeypatch):
    campaign = make_campaign("camp-a", ["g1", "m1"])
    campaign["provider_matching"] = "prefer"
    lead = make_lead("camp-a", 0, step=1)
    lead["sender_id"] = "g1"
    lead["email_provider"] = "microsoft"
    fake, sent = await _run(monkeypatch, campaign, [lead],
                            [_sender("g1", "smtp.gmail.com", resting=True),
                             _sender("m1", "smtp.office365.com")])
    assert sent == []  # original resting: wait, never switch mid-thread
    assert fake.leads.docs[0]["current_step"] == 1


@pytest.mark.asyncio
async def test_followup_falls_back_when_original_inbox_removed(monkeypatch):
    campaign = make_campaign("camp-a", ["m1"])
    lead = make_lead("camp-a", 0, step=1)
    lead["sender_id"] = "gone"
    fake, sent = await _run(monkeypatch, campaign, [lead],
                            [_sender("m1", "smtp.office365.com")])
    assert sent == [("m1", lead["email"])]
