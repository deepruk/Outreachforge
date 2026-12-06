"""Native DNS/MX and SMTP email verification for Rohence Verify.

SMTP checks never send a message. They issue EHLO, MAIL FROM and RCPT TO
commands only. A provider may block or obscure recipient checks; those cases
are reported as unknown/risky rather than being treated as valid.
"""
import asyncio
import logging
import random
import smtplib
import string
from datetime import datetime, timedelta, timezone
from email_validator import EmailNotValidError, validate_email

import dns.exception
import dns.resolver

logger = logging.getLogger(__name__)

DNS_TIMEOUT = 5
SMTP_TIMEOUT = 12
HELO_NAME = "rohence.com"
MAIL_FROM = "postmaster@rohence.com"
CATCH_ALL_TTL = timedelta(hours=1)

ROLE_PREFIXES = {
    "admin", "billing", "contact", "hello", "help", "info", "office",
    "sales", "support", "team", "webmaster", "noreply", "no-reply",
}
DISPOSABLE_DOMAINS = {
    "10minutemail.com", "10minutemail.net", "guerrillamail.com",
    "mailinator.com", "tempmail.com", "temp-mail.org", "throwawaymail.com",
    "yopmail.com", "getnada.com", "dispostable.com", "maildrop.cc",
}

_catch_all_cache: dict[str, tuple[bool, datetime]] = {}
_cache_lock = asyncio.Lock()


def _resolve_mx(domain: str) -> tuple[list[str], dict]:
    resolver = dns.resolver.Resolver()
    resolver.timeout = DNS_TIMEOUT
    resolver.lifetime = DNS_TIMEOUT
    try:
        answers = resolver.resolve(domain, "MX")
        records = sorted(
            ((int(record.preference), str(record.exchange).rstrip(".")) for record in answers),
            key=lambda item: item[0],
        )
        return [host for _, host in records], {"mx_records": [host for _, host in records]}
    except dns.resolver.NXDOMAIN:
        return [], {"dns_error": "domain_not_found"}
    except (dns.resolver.NoNameservers, dns.exception.Timeout):
        return [], {"dns_error": "lookup_failed"}
    except dns.resolver.NoAnswer:
        # RFC 5321 permits implicit MX when the domain itself has address records.
        for record_type in ("A", "AAAA"):
            try:
                dns.resolver.resolve(domain, record_type, lifetime=DNS_TIMEOUT)
                return [domain], {"mx_records": [], "implicit_mx": True}
            except dns.resolver.NXDOMAIN:
                return [], {"dns_error": "domain_not_found"}
            except (dns.resolver.NoNameservers, dns.exception.Timeout):
                return [], {"dns_error": "lookup_failed"}
            except dns.resolver.NoAnswer:
                continue
        return [], {"dns_error": "no_mail_exchange_or_address_record"}
    except Exception as exc:
        logger.info("MX lookup failed for %s: %s", domain, exc)
        return [], {"dns_error": "lookup_failed"}


def _random_probe(domain: str) -> str:
    token = "".join(random.choices(string.ascii_lowercase + string.digits, k=18))
    return f"rohence-probe-{token}@{domain}"


def _smtp_rcpt(host: str, email: str) -> tuple[int, str]:
    with smtplib.SMTP(host=host, port=25, timeout=SMTP_TIMEOUT) as smtp:
        smtp.ehlo(HELO_NAME)
        code, _ = smtp.mail(MAIL_FROM)
        if code >= 400:
            return code, "mail_from_rejected"
        code, message = smtp.rcpt(email)
        return code, message.decode("utf-8", "replace") if isinstance(message, bytes) else str(message)


def _smtp_check_sync(email: str, mx_hosts: list[str], catch_all_probe: str | None) -> dict:
    last_error = None
    for host in mx_hosts:
        try:
            code, message = _smtp_rcpt(host, email)
            result = {"smtp_host": host, "smtp_code": code, "smtp_message": message[:300]}
            if code in (250, 251):
                if catch_all_probe:
                    try:
                        probe_code, _ = _smtp_rcpt(host, catch_all_probe)
                        result["catch_all"] = probe_code in (250, 251)
                    except Exception:
                        result["catch_all"] = None
                return result
            if code in (550, 551, 553):
                lowered = result["smtp_message"].lower()
                mailbox_signals = ("5.1.1", "user unknown", "no such user", "mailbox unavailable",
                                   "recipient not found", "unknown recipient", "does not exist")
                if any(signal in lowered for signal in mailbox_signals):
                    result["mailbox_rejected"] = True
                else:
                    result["temporary_or_policy_rejection"] = True
                return result
            if 400 <= code < 600:
                result["temporary_or_policy_rejection"] = True
                return result
        except (smtplib.SMTPException, OSError, TimeoutError) as exc:
            last_error = type(exc).__name__
            continue
    return {"smtp_error": last_error or "no_mx_host_responded"}


async def _get_catch_all(domain: str, mx_hosts: list[str]) -> bool | None:
    now = datetime.now(timezone.utc)
    async with _cache_lock:
        cached = _catch_all_cache.get(domain)
        if cached and cached[1] > now:
            return cached[0]
    probe = _random_probe(domain)
    try:
        result = await asyncio.to_thread(_smtp_check_sync, probe, mx_hosts, None)
        code = result.get("smtp_code")
        if code in (250, 251):
            is_catch_all = True
        elif result.get("mailbox_rejected"):
            is_catch_all = False
        else:
            return None
        async with _cache_lock:
            _catch_all_cache[domain] = (is_catch_all, now + CATCH_ALL_TTL)
        return is_catch_all
    except Exception:
        return None


async def verify_email(email: str) -> dict:
    """Return safe/invalid/risky/unknown with transparent diagnostic details."""
    value = (email or "").strip()
    try:
        parsed = validate_email(value, check_deliverability=False)
        normalized = parsed.normalized.lower()
    except EmailNotValidError as exc:
        return {"email": value, "status": "invalid", "details": {"stage": "syntax", "reason": str(exc)[:250]}}

    local, domain = normalized.rsplit("@", 1)
    details = {"normalized_email": normalized, "domain": domain}
    role_based = local.split("+", 1)[0].lower() in ROLE_PREFIXES
    disposable = domain in DISPOSABLE_DOMAINS
    details.update({"role_based": role_based, "disposable": disposable})

    mx_hosts, dns_details = await asyncio.to_thread(_resolve_mx, domain)
    details.update(dns_details)
    if not mx_hosts:
        status = "unknown" if details.get("dns_error") == "lookup_failed" else "invalid"
        return {"email": normalized, "status": status, "details": details}

    if disposable or role_based:
        details["smtp_check"] = "skipped_for_risk_classification"
        return {"email": normalized, "status": "risky", "details": details}

    smtp_result = await asyncio.to_thread(_smtp_check_sync, normalized, mx_hosts, None)
    details.update(smtp_result)

    code = smtp_result.get("smtp_code")
    if smtp_result.get("mailbox_rejected"):
        return {"email": normalized, "status": "invalid", "details": details}
    if smtp_result.get("temporary_or_policy_rejection"):
        return {"email": normalized, "status": "risky", "details": details}
    if code not in (250, 251):
        return {"email": normalized, "status": "unknown", "details": details}

    # A second accepted random recipient indicates a catch-all domain. A failed
    # probe is not conclusive if the server timed out or blocked the test.
    catch_all = await _get_catch_all(domain, mx_hosts)
    details["catch_all"] = catch_all
    if catch_all is True:
        return {"email": normalized, "status": "risky", "details": details}
    if catch_all is None:
        return {"email": normalized, "status": "unknown", "details": details}
    return {"email": normalized, "status": "safe", "details": details}
