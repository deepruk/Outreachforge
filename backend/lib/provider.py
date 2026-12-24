"""Email-provider detection + sender-provider derivation for provider matching.

Lead provider is detected from the recipient domain's MX records via
DNS-over-HTTPS (same approach as lib.dns_auth): Google Workspace MX hosts
(*.google.com / *.googlemail.com) -> "google", Microsoft 365 MX hosts
(*.mail.protection.outlook.com) -> "microsoft", anything else with MX
records -> "other". A lookup failure or a domain with no MX records is
"unknown" — detection never blocks an import or a send; routing treats
"unknown" as "other".

Results are cached in-process per domain. Each unique domain in an import
batch is looked up once, with bounded concurrency.
"""
from __future__ import annotations

import asyncio
import json
import time
import urllib.parse
import urllib.request

DOH_URL = "https://cloudflare-dns.com/dns-query"
CACHE_TTL_SECONDS = 24 * 3600
LOOKUP_TIMEOUT_SECONDS = 3
MAX_CONCURRENT_LOOKUPS = 10

PROVIDERS = ("google", "microsoft", "other", "unknown")
MATCHING_MODES = ("off", "prefer", "strict")

# Consumer domains whose provider is certain without a DNS lookup.
_KNOWN_DOMAINS = {
    "gmail.com": "google",
    "googlemail.com": "google",
    "outlook.com": "microsoft",
    "hotmail.com": "microsoft",
    "live.com": "microsoft",
    "msn.com": "microsoft",
}

_cache: dict[str, tuple[float, str]] = {}


def email_domain(email: str) -> str:
    email = (email or "").strip().lower()
    return email.rsplit("@", 1)[-1].rstrip(".") if "@" in email else ""


def _mx_host(record: str) -> tuple[int, str]:
    """Parse one MX record string ("10 aspmx.l.google.com.") -> (priority, host)."""
    parts = (record or "").strip().rstrip(".").split()
    if not parts:
        return (10**9, "")
    if len(parts) >= 2 and parts[0].isdigit():
        return (int(parts[0]), parts[-1].lower().rstrip("."))
    return (10**9, parts[-1].lower().rstrip("."))


def classify_mx_records(records: list[str]) -> str:
    """Classify a domain from its MX record strings.

    The lowest-priority (most preferred) MX host decides, since that is
    where mail is delivered first. No records -> "unknown".
    """
    hosts = sorted((_mx_host(r) for r in records or []), key=lambda item: item[0])
    hosts = [host for _, host in hosts if host]
    if not hosts:
        return "unknown"
    host = hosts[0]
    if host == "google.com" or host.endswith(".google.com") or host.endswith(".googlemail.com"):
        return "google"
    if host.endswith(".mail.protection.outlook.com") or host == "mail.protection.outlook.com" \
            or host.endswith(".outlook.com"):
        return "microsoft"
    return "other"


def _doh_mx_query(domain: str, opener=None) -> list[str]:
    url = f"{DOH_URL}?{urllib.parse.urlencode({'name': domain, 'type': 'MX'})}"
    req = urllib.request.Request(url, headers={"accept": "application/dns-json"})
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=LOOKUP_TIMEOUT_SECONDS) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    return [a.get("data", "") for a in payload.get("Answer") or [] if a.get("type") == 15]


def detect_domain_provider(domain: str, query=None) -> str:
    query = query or _doh_mx_query
    """Provider for one domain. Never raises; failure -> "unknown"."""
    domain = (domain or "").strip().lower().rstrip(".")
    if not domain or "." not in domain:
        return "unknown"
    if domain in _KNOWN_DOMAINS:
        return _KNOWN_DOMAINS[domain]
    cached = _cache.get(domain)
    if cached and time.time() - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]
    try:
        provider = classify_mx_records(query(domain))
    except Exception:  # noqa: BLE001 - detection must never block callers
        return "unknown"
    if provider != "unknown":
        _cache[domain] = (time.time(), provider)
    return provider


async def detect_email_providers(emails: list[str]) -> dict[str, str]:
    """Map each email -> provider, looking up each unique domain once."""
    domains = sorted({email_domain(e) for e in emails if email_domain(e)})
    if not domains:
        return {}
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_LOOKUPS)

    async def lookup(domain: str) -> tuple[str, str]:
        async with semaphore:
            return domain, await asyncio.to_thread(detect_domain_provider, domain)

    by_domain = dict(await asyncio.gather(*(lookup(d) for d in domains)))
    return {(e or "").strip().lower(): by_domain.get(email_domain(e), "unknown") for e in emails}


def sender_provider(sender: dict) -> str:
    """Provider a sender inbox sends through: google | microsoft | other."""
    if (sender or {}).get("auth_type") == "google_oauth":
        return "google"
    host = str((sender or {}).get("smtp_host") or "").strip().lower()
    if host in ("smtp.gmail.com", "smtp.googlemail.com"):
        return "google"
    if host in ("smtp.office365.com", "outlook.office365.com", "smtp-mail.outlook.com"):
        return "microsoft"
    return "other"


def routing_bucket(provider: str | None) -> str:
    """Bucket used for routing: unknown/missing counts as other."""
    return provider if provider in ("google", "microsoft", "other") else "other"


def matching_mode(campaign: dict) -> str:
    mode = str((campaign or {}).get("provider_matching") or "off").lower()
    return mode if mode in MATCHING_MODES else "off"


async def detect_mx_presence(emails: list[str]) -> dict[str, str]:
    """Map email -> "mx" | "no_mx" | "unknown" (lookup failed).

    Distinguishes a domain that definitively has no MX records from a
    DNS lookup failure, so free import checks can skip the former and
    only flag the latter. Known consumer domains always have MX.
    """
    domains = sorted({email_domain(e) for e in emails if email_domain(e)})
    semaphore = asyncio.Semaphore(MAX_CONCURRENT_LOOKUPS)

    def lookup(domain: str) -> str:
        if domain in _KNOWN_DOMAINS:
            return "mx"
        try:
            return "mx" if _doh_mx_query(domain) else "no_mx"
        except Exception:  # noqa: BLE001
            return "unknown"

    async def run(domain: str) -> tuple[str, str]:
        async with semaphore:
            return domain, await asyncio.to_thread(lookup, domain)

    by_domain = dict(await asyncio.gather(*(run(d) for d in domains))) if domains else {}
    return {(e or "").strip().lower(): by_domain.get(email_domain(e), "unknown") for e in emails}
