"""DNS authentication checks (SPF/DKIM/DMARC/MX) via DNS-over-HTTPS.

Stdlib only. Never raises to callers: a checker failure returns status
"unknown" so sending is never blocked by the checker itself. Results are
cached in-process per domain (TTL) and optionally persisted by callers.
"""
from __future__ import annotations

import json
import re
import time
import urllib.parse
import urllib.request

DOH_URL = "https://cloudflare-dns.com/dns-query"
CACHE_TTL_SECONDS = 6 * 3600
DKIM_SELECTORS = ("google", "default", "selector1", "selector2", "k1", "mail", "dkim", "s1", "s2")
_cache: dict[str, tuple[float, dict]] = {}


def _doh_query(name: str, rtype: str, opener=None) -> list[str]:
    """Return record data strings for name/rtype, [] on NXDOMAIN/no data."""
    url = f"{DOH_URL}?{urllib.parse.urlencode({'name': name, 'type': rtype})}"
    req = urllib.request.Request(url, headers={"accept": "application/dns-json"})
    open_fn = opener or urllib.request.urlopen
    with open_fn(req, timeout=8) as resp:
        payload = json.loads(resp.read().decode("utf-8", "replace"))
    answers = payload.get("Answer") or []
    type_num = {"TXT": 16, "MX": 15}.get(rtype)
    return [a.get("data", "") for a in answers if a.get("type") == type_num]


def _clean_txt(data: str) -> str:
    # DoH returns TXT as quoted chunks: "v=spf1 ..." "more"
    parts = re.findall(r'"([^"]*)"', data)
    return "".join(parts) if parts else data.strip()


def evaluate_domain(domain: str, query=_doh_query) -> dict:
    """Pure evaluation given a query(name, rtype)->list[str] function."""
    domain = (domain or "").strip().lower().rstrip(".")
    result = {"domain": domain, "spf": "unknown", "dkim": "unknown",
              "dmarc": "unknown", "mx": "unknown", "details": {}}
    if not domain or "." not in domain:
        result["details"]["error"] = "invalid domain"
        return result
    try:
        txts = [_clean_txt(t) for t in query(domain, "TXT")]
        spf = [t for t in txts if t.lower().startswith("v=spf1")]
        if not spf:
            result["spf"] = "fail"
            result["details"]["spf"] = "no SPF record"
        elif "+all" in spf[0].lower():
            result["spf"] = "warn"
            result["details"]["spf"] = "SPF uses +all (anyone may send)"
        elif len(spf) > 1:
            result["spf"] = "warn"
            result["details"]["spf"] = "multiple SPF records"
        else:
            result["spf"] = "pass"
            result["details"]["spf"] = spf[0][:200]
    except Exception as exc:  # noqa: BLE001 - checker must never break callers
        result["details"]["spf"] = f"lookup failed: {type(exc).__name__}"
    try:
        dmarc = [_clean_txt(t) for t in query(f"_dmarc.{domain}", "TXT")]
        rec = next((t for t in dmarc if t.lower().startswith("v=dmarc1")), None)
        if not rec:
            result["dmarc"] = "fail"
            result["details"]["dmarc"] = "no DMARC record"
        else:
            policy = re.search(r"\bp\s*=\s*(none|quarantine|reject)\b", rec, re.I)
            result["dmarc"] = "pass" if policy and policy.group(1).lower() in ("quarantine", "reject") else "warn"
            result["details"]["dmarc"] = rec[:200]
    except Exception as exc:  # noqa: BLE001
        result["details"]["dmarc"] = f"lookup failed: {type(exc).__name__}"
    try:
        found = None
        for selector in DKIM_SELECTORS:
            txts = [_clean_txt(t) for t in query(f"{selector}._domainkey.{domain}", "TXT")]
            rec = next((t for t in txts if "v=dkim1" in t.lower() or re.search(r"\bp\s*=\s*[A-Za-z0-9+/=]{20,}", t)), None)
            if rec:
                found = selector
                break
        result["dkim"] = "pass" if found else "fail"
        result["details"]["dkim"] = f"selector {found}" if found else "no DKIM key at common selectors"
    except Exception as exc:  # noqa: BLE001
        result["details"]["dkim"] = f"lookup failed: {type(exc).__name__}"
    try:
        mx = query(domain, "MX")
        result["mx"] = "pass" if mx else "fail"
        result["details"]["mx"] = ", ".join(mx)[:200] if mx else "no MX records"
    except Exception as exc:  # noqa: BLE001
        result["details"]["mx"] = f"lookup failed: {type(exc).__name__}"
    statuses = [result[k] for k in ("spf", "dkim", "dmarc", "mx")]
    result["overall"] = ("fail" if "fail" in statuses else
                         "warn" if ("warn" in statuses or "unknown" in statuses) else "pass")
    return result


def check_domain(domain: str, force: bool = False) -> dict:
    domain = (domain or "").strip().lower()
    cached = _cache.get(domain)
    if cached and not force and time.time() - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]
    result = evaluate_domain(domain)
    _cache[domain] = (time.time(), result)
    return result
