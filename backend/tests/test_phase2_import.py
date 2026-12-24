"""Phase 2 import: cross-campaign dedupe, suppression, verification."""
import asyncio

import pytest

import routers.campaigns as campaigns


@pytest.fixture(autouse=True)
def _no_provider_dns(monkeypatch):
    """Keep import tests offline: provider detection is covered separately."""
    async def fake_detect(emails):
        return {e: "unknown" for e in emails}
    monkeypatch.setattr(campaigns, "detect_email_providers", fake_detect)
    async def fake_mx(emails):
        return {e: "mx" for e in emails}
    monkeypatch.setattr(campaigns, "detect_mx_presence", fake_mx)
from models.schemas import LeadImport


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = docs or []

    def _match(self, doc, flt):
        for k, v in flt.items():
            if isinstance(v, dict):
                if "$in" in v and doc.get(k) not in v["$in"]:
                    return False
                if "$ne" in v and doc.get(k) == v["$ne"]:
                    return False
            elif doc.get(k) != v:
                return False
        return True

    async def distinct(self, field, flt):
        return sorted({d[field] for d in self.docs if self._match(d, flt)})

    async def find_one(self, flt, proj=None):
        return next((d for d in self.docs if self._match(d, flt)), None)

    async def update_one(self, flt, upd, upsert=False):
        return None

    async def insert_many(self, docs):
        self.docs.extend(docs)


class FakeDB:
    def __init__(self):
        self.campaigns = FakeCollection([{"id": "c1", "user_id": "u1", "status": "paused"}])
        self.leads = FakeCollection([
            {"id": "l1", "user_id": "u1", "campaign_id": "c1", "email": "dupe@example.com", "status": "pending"},
            {"id": "l2", "user_id": "u1", "campaign_id": "c2", "email": "elsewhere@example.com", "status": "pending"},
            {"id": "l3", "user_id": "u1", "campaign_id": "c2", "email": "replied@example.com", "status": "replied"},
        ])
        self.unsubscribes = FakeCollection([{"user_id": "u1", "email": "unsub@example.com"}])
        self.bounce_suppressions = FakeCollection([{"user_id": "u1", "email": "bounced@example.com"}])


def run_import(monkeypatch, body):
    fake = FakeDB()
    monkeypatch.setattr(campaigns, "db", fake)
    result = asyncio.run(campaigns.import_leads("c1", body, {"id": "u1"}))
    return fake, result


def leads(*emails):
    return LeadImport(leads=[{"email": e} for e in emails])


def test_import_dedupe_and_suppression(monkeypatch):
    fake, r = run_import(monkeypatch, leads(
        "new@example.com", "dupe@example.com", "elsewhere@example.com",
        "replied@example.com", "unsub@example.com", "bounced@example.com",
        "new@example.com"))
    assert r.added == 1
    assert r.skipped_duplicates == 2
    assert r.skipped_cross_campaign == 1
    assert r.skipped_suppressed == 3
    assert [d["email"] for d in fake.leads.docs if d["campaign_id"] == "c1"] == [
        "dupe@example.com", "new@example.com"]


def test_import_allow_cross_campaign(monkeypatch):
    body = leads("elsewhere@example.com")
    body.allow_cross_campaign_duplicates = True
    _, r = run_import(monkeypatch, body)
    assert r.added == 1


def test_import_verification_skips_invalid(monkeypatch):
    async def fake_verify(user_id, emails, provider=None):
        return {"good@example.com": "valid", "bad@example.com": "invalid",
                "risky@example.com": "risky"}
    monkeypatch.setattr(campaigns, "verify_emails", fake_verify)
    body = leads("good@example.com", "bad@example.com", "risky@example.com")
    body.verify_emails = True
    fake, r = run_import(monkeypatch, body)
    assert (r.added, r.skipped_invalid, r.verified, r.risky) == (2, 1, 1, 1)
    statuses = {d["email"]: d.get("email_status","") for d in fake.leads.docs if d["campaign_id"] == "c1"}
    assert statuses["good@example.com"] == "valid"
