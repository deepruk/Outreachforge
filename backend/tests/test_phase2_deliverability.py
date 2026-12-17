"""Phase 2: DNS auth, slow ramp, verification parsing (offline, mocked)."""
import asyncio
from datetime import datetime, timedelta, timezone

from lib.dns_auth import evaluate_domain
from lib.ramp import effective_daily_limit
from lib.verification import parse_neverbounce, parse_zerobounce, verify_emails


def fake_query(records):
    def query(name, rtype):
        return records.get((name, rtype), [])
    return query


def test_dns_all_pass():
    q = fake_query({
        ("example.com", "TXT"): ['"v=spf1 include:_spf.google.com ~all"'],
        ("_dmarc.example.com", "TXT"): ['"v=DMARC1; p=reject; rua=mailto:d@example.com"'],
        ("google._domainkey.example.com", "TXT"): ['"v=DKIM1; k=rsa; p=MIGfMA0GCSqGSIb3DQEBAQUAA4GNADCBiQ"'],
        ("example.com", "MX"): ["10 mail.example.com."],
    })
    r = evaluate_domain("example.com", q)
    assert (r["spf"], r["dkim"], r["dmarc"], r["mx"], r["overall"]) == ("pass",) * 5


def test_dns_failures_and_warnings():
    q = fake_query({
        ("bad.com", "TXT"): ['"v=spf1 +all"'],
        ("_dmarc.bad.com", "TXT"): ['"v=DMARC1; p=none"'],
    })
    r = evaluate_domain("bad.com", q)
    assert r["spf"] == "warn" and r["dmarc"] == "warn"
    assert r["dkim"] == "fail" and r["mx"] == "fail" and r["overall"] == "fail"


def test_dns_lookup_failure_is_unknown_not_exception():
    def boom(name, rtype):
        raise OSError("no network")
    r = evaluate_domain("example.com", boom)
    assert r["overall"] == "warn"  # unknowns, never raises / blocks sending


def test_ramp_only_when_enabled_and_established_unaffected():
    now = datetime(2026, 12, 17, tzinfo=timezone.utc)
    base = {"daily_limit": 15, "created_at": now - timedelta(days=1)}
    assert effective_daily_limit(base, at=now) == 15  # existing inbox, no flag
    assert effective_daily_limit({**base, "ramp_enabled": True}, at=now) == 7
    assert effective_daily_limit({**base, "ramp_enabled": True}, sent_total=500, at=now) == 15
    old = {**base, "ramp_enabled": True, "created_at": now - timedelta(days=30)}
    assert effective_daily_limit(old, at=now) == 15


def test_verification_parsers():
    assert parse_neverbounce({"result": "valid"}) == "valid"
    assert parse_neverbounce({"result": "invalid"}) == "invalid"
    assert parse_neverbounce({"result": "catchall"}) == "risky"
    assert parse_zerobounce({"status": "valid"}) == "valid"
    assert parse_zerobounce({"status": "spamtrap"}) == "invalid"
    assert parse_zerobounce({"status": "catch-all"}) == "risky"
    assert parse_zerobounce({}) == "unknown"


def test_verify_emails_no_key_returns_none(monkeypatch):
    import lib.verification as verification

    class Empty:
        async def find_one(self, *a, **k):
            return None

    class FakeDB:
        integrations = Empty()

    monkeypatch.setattr(verification, "db", FakeDB())
    assert asyncio.run(verify_emails("u1", ["a@example.com"])) is None
