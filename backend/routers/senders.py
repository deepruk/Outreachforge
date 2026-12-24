import asyncio
import logging
import os
import secrets
from datetime import timedelta
from urllib.parse import urlencode

import requests
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from lib import mailer
from lib.google_gmail import encrypt_refresh_token, encrypt_sender_password
from lib.auth import current_user
from lib.db import db
from lib.dns_auth import check_domain
from lib.provider import sender_provider
from lib.ramp import effective_daily_limit
from lib.sender_health import compute_health
from lib.util import new_id, now, start_of_today
from models.schemas import ConnectionTestOut, SenderIn, SenderOut, SenderUpdate

router = APIRouter(prefix="/senders", tags=["senders"])
log = logging.getLogger(__name__)

GOOGLE_SCOPES = (
    "openid email https://www.googleapis.com/auth/gmail.send "
    "https://www.googleapis.com/auth/gmail.readonly"
)


def _google_config() -> tuple[str, str, str]:
    client_id = os.environ.get("GOOGLE_CLIENT_ID", "")
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "")
    redirect_uri = os.environ.get("GOOGLE_REDIRECT_URI", "")
    if not client_id or not client_secret or not redirect_uri:
        raise HTTPException(status_code=503, detail="Google OAuth is not configured on the server")
    return client_id, client_secret, redirect_uri


def _google_frontend_url() -> str:
    value = os.environ.get("GOOGLE_OAUTH_FRONTEND_URL", "").strip().rstrip("/")
    if not value:
        raise HTTPException(status_code=503, detail="GOOGLE_OAUTH_FRONTEND_URL is not configured")
    return value


@router.get("/google/oauth/start")
async def google_oauth_start(user: dict = Depends(current_user)):
    """Start Gmail sender authorization for the currently signed-in OutreachForge user."""
    client_id, _, redirect_uri = _google_config()
    try:
        # Remove stale one-time states as part of normal traffic; state is consumed at callback.
        await db.google_oauth_states.delete_many({"expires_at": {"$lte": now()}})
    except Exception:
        pass
    state = secrets.token_urlsafe(32)
    await db.google_oauth_states.insert_one({
        "state": state,
        "user_id": user["id"],
        "created_at": now(),
        "expires_at": now() + timedelta(minutes=10),
    })
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": GOOGLE_SCOPES,
        "access_type": "offline",
        "include_granted_scopes": "true",
        "prompt": "consent",
        "state": state,
    }
    return RedirectResponse("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(params), status_code=302)


@router.get("/google/oauth/callback")
async def google_oauth_callback(request: Request):
    """Exchange Google's one-time code and attach the Gmail sender to the user saved in OAuth state."""
    frontend = _google_frontend_url()
    state = request.query_params.get("state", "")
    code = request.query_params.get("code", "")
    if request.query_params.get("error"):
        return RedirectResponse(frontend + "/senders?google_oauth=error&reason=consent_denied", status_code=303)
    if not state or not code:
        return RedirectResponse(frontend + "/senders?google_oauth=error&reason=invalid_callback", status_code=303)

    state_doc = await db.google_oauth_states.find_one_and_delete({"state": state, "expires_at": {"$gt": now()}})
    if not state_doc:
        return RedirectResponse(frontend + "/senders?google_oauth=error&reason=state_expired", status_code=303)

    try:
        client_id, client_secret, redirect_uri = _google_config()
        token_response = await asyncio.to_thread(
            requests.post,
            "https://oauth2.googleapis.com/token",
            data={
                "code": code,
                "client_id": client_id,
                "client_secret": client_secret,
                "redirect_uri": redirect_uri,
                "grant_type": "authorization_code",
            },
            timeout=20,
        )
        token_data = token_response.json()
        if token_response.status_code != 200 or not token_data.get("access_token"):
            raise RuntimeError("Google token exchange failed")
        refresh_token = token_data.get("refresh_token")
        profile_response = await asyncio.to_thread(
            requests.get,
            "https://openidconnect.googleapis.com/v1/userinfo",
            headers={"Authorization": f"Bearer {token_data['access_token']}"},
            timeout=20,
        )
        profile = profile_response.json()
        email = str(profile.get("email", "")).strip().lower()
        if profile_response.status_code != 200 or not email or not profile.get("email_verified", False):
            raise RuntimeError("Google did not return a verified email address")
        user_id = state_doc["user_id"]
        existing = await db.senders.find_one({"user_id": user_id, "email": email}, {"_id": 0})
        encrypted_refresh = (
            encrypt_refresh_token(refresh_token) if refresh_token else
            (existing.get("google_refresh_token_enc") if existing and existing.get("auth_type") == "google_oauth" else None)
        )
        if not encrypted_refresh:
            raise RuntimeError("Google did not return a refresh token; reconnect and grant consent")
        fields = {
            "auth_type": "google_oauth",
            "google_refresh_token_enc": encrypted_refresh,
            "smtp_host": "smtp.gmail.com",
            "smtp_port": 587,
            "smtp_security": "starttls",
            "smtp_user": email,
            "smtp_pass": "",
            "imap_host": "imap.gmail.com",
            "imap_port": 993,
            "imap_user": email,
            "imap_pass": "",
            "status": "active",
            "last_error": "",
            "last_uid": existing.get("last_uid", 0) if existing and existing.get("auth_type") == "google_oauth" else 0,
            "last_synced_at": existing.get("last_synced_at") if existing and existing.get("auth_type") == "google_oauth" else None,
        }
        if existing:
            await db.senders.update_one({"id": existing["id"], "user_id": user_id}, {"$set": fields})
        else:
            doc = {
                **fields,
                "id": new_id(),
                "user_id": user_id,
                "email": email,
                "from_name": profile.get("name") or email.split("@")[0],
                "daily_limit": 10, "ramp_enabled": True,
                "signatures": [],
                "last_uid": 0,
                "last_synced_at": None,
                "created_at": now(),
                "next_available_at": None,
            }
            await db.senders.insert_one(doc)
        return RedirectResponse(frontend + "/senders?google_oauth=connected", status_code=303)
    except Exception as exc:
        # Log only the exception class; provider bodies and credentials can contain sensitive data.
        log.warning("Google OAuth callback failed (%s)", type(exc).__name__)
        return RedirectResponse(frontend + "/senders?google_oauth=error&reason=authorization_failed", status_code=303)



async def _out(s: dict) -> SenderOut:
    sent_today = await db.messages.count_documents({"sender_id": s["id"], "sent_at": {"$gte": start_of_today()}})
    sent_total = await db.messages.count_documents({"sender_id": s["id"]})
    replies = await db.threads.count_documents({"sender_id": s["id"]})
    limit = effective_daily_limit(s, sent_total)
    health = await compute_health(db, s)
    payload = {k: v for k, v in s.items() if k in SenderOut.model_fields and k not in ("effective_limit", "provider")}
    return SenderOut(**payload, provider=sender_provider(s), sent_today=sent_today, sent_total=sent_total, reply_count=replies,
                     effective_limit=limit, **health)


async def _get(user: dict, sid: str) -> dict:
    s = await db.senders.find_one({"id": sid, "user_id": user["id"]}, {"_id": 0})
    if not s:
        raise HTTPException(status_code=404, detail="Sender not found")
    return s


@router.get("/dns-auth")
async def dns_auth(user: dict = Depends(current_user), force: bool = False):
    """SPF/DKIM/DMARC/MX status per sending domain. Cached; never blocks sending."""
    docs = await db.senders.find({"user_id": user["id"]}, {"_id": 0, "email": 1}).to_list(500)
    domains = sorted({d["email"].split("@")[-1].lower() for d in docs if "@" in d.get("email", "")})
    results = []
    for domain in domains:
        result = await asyncio.to_thread(check_domain, domain, force)
        results.append({**result, "inboxes": sum(1 for d in docs if d["email"].lower().endswith("@" + domain))})
        await db.dns_checks.update_one(
            {"user_id": user["id"], "domain": domain},
            {"$set": {**result, "user_id": user["id"], "checked_at": now()}}, upsert=True)
    return {"domains": results}


@router.get("", response_model=list[SenderOut])
async def list_senders(user: dict = Depends(current_user)):
    """Return sender accounts with batched stats to avoid N+1 MongoDB round trips."""
    docs = await db.senders.find(
        {"user_id": user["id"]}, {"_id": 0}
    ).sort("created_at", -1).to_list(500)
    if not docs:
        return []

    sender_ids = [s["id"] for s in docs]
    current = now()
    today = start_of_today()
    since = current - timedelta(days=14)

    # One aggregation for all message metrics instead of several queries per sender.
    message_rows = await db.messages.aggregate([
        {"$match": {"sender_id": {"$in": sender_ids}}},
        {"$group": {
            "_id": "$sender_id",
            "sent_total": {"$sum": 1},
            "sent_today": {"$sum": {"$cond": [{"$gte": ["$sent_at", today]}, 1, 0]}},
            "sent_14d": {"$sum": {"$cond": [{"$gte": ["$sent_at", since]}, 1, 0]}},
            "bounced_14d": {"$sum": {"$cond": [{"$and": [
                {"$gte": ["$sent_at", since]}, {"$eq": ["$bounced", True]}
            ]}, 1, 0]}},
            "replied_14d": {"$sum": {"$cond": [{"$and": [
                {"$gte": ["$sent_at", since]},
                {"$ne": [{"$ifNull": ["$replied_at", None]}, None]}
            ]}, 1, 0]}},
        }},
    ]).to_list(length=None)
    thread_rows = await db.threads.aggregate([
        {"$match": {"sender_id": {"$in": sender_ids}}},
        {"$group": {"_id": "$sender_id", "reply_count": {"$sum": 1}}},
    ]).to_list(length=None)

    message_stats = {row["_id"]: row for row in message_rows}
    thread_stats = {row["_id"]: row["reply_count"] for row in thread_rows}
    result = []
    for sender in docs:
        stats = message_stats.get(sender["id"], {})
        sent_14d = int(stats.get("sent_14d", 0))
        bounced = int(stats.get("bounced_14d", 0))
        replied = int(stats.get("replied_14d", 0))
        if sent_14d:
            bounce_rate = round(bounced * 100.0 / sent_14d, 1)
            reply_rate = round(replied * 100.0 / sent_14d, 1)
            health = round(100 - (bounced / sent_14d) * 400 + (replied / sent_14d) * 30)
            if sender.get("status") == "error":
                health -= 10
            health = max(0, min(100, health))
        else:
            bounce_rate = reply_rate = 0.0
            health = 100
        payload = {
            k: v for k, v in sender.items()
            if k in SenderOut.model_fields and k not in {
                "provider", "effective_limit", "sent_today", "sent_total", "reply_count",
                "sending_health", "bounce_rate_14d", "reply_rate_14d", "sent_14d"
            }
        }
        result.append(SenderOut(
            **payload,
            provider=sender_provider(sender),
            effective_limit=effective_daily_limit(sender, int(stats.get("sent_total", 0))),
            sent_today=int(stats.get("sent_today", 0)),
            sent_total=int(stats.get("sent_total", 0)),
            reply_count=int(thread_stats.get(sender["id"], 0)),
            sending_health=health,
            bounce_rate_14d=bounce_rate,
            reply_rate_14d=reply_rate,
            sent_14d=sent_14d,
        ))
    return result


@router.post("/test", response_model=ConnectionTestOut)
async def test_new(body: SenderIn, user: dict = Depends(current_user)):
    return ConnectionTestOut(**await asyncio.to_thread(mailer.test_connection, body.model_dump()))


@router.post("", response_model=SenderOut)
async def create_sender(body: SenderIn, user: dict = Depends(current_user)):
    email = body.email.lower()
    if await db.senders.find_one({"user_id": user["id"], "email": email}):
        raise HTTPException(status_code=409, detail="This sender is already connected")
    doc = body.model_dump()
    doc.update(id=new_id(), user_id=user["id"], email=email, auth_type="smtp", status="active", last_error="", ramp_enabled=True,
               last_uid=0, last_synced_at=None, created_at=now())
    if not doc["imap_user"]:
        doc["imap_user"] = doc["smtp_user"]
    if not doc["imap_pass"]:
        doc["imap_pass"] = doc["smtp_pass"]
    # Store App Passwords encrypted at rest. The same stable Fernet key used for
    # Google refresh tokens is reused; plaintext fields remain empty for new records.
    if doc.get("smtp_pass"):
        doc["smtp_pass_enc"] = encrypt_sender_password(doc["smtp_pass"])
        doc["smtp_pass"] = ""
    if doc.get("imap_pass"):
        doc["imap_pass_enc"] = encrypt_sender_password(doc["imap_pass"])
        doc["imap_pass"] = ""
    await db.senders.insert_one(doc)
    return await _out(doc)


@router.patch("/{sid}", response_model=SenderOut)
async def update_sender(sid: str, body: SenderUpdate, user: dict = Depends(current_user)):
    s = await _get(user, sid)
    upd = body.model_dump(exclude_none=True)
    if upd.get("smtp_pass"):
        upd["smtp_pass_enc"] = encrypt_sender_password(upd["smtp_pass"])
        upd["smtp_pass"] = ""
    if upd.get("imap_pass"):
        upd["imap_pass_enc"] = encrypt_sender_password(upd["imap_pass"])
        upd["imap_pass"] = ""
    if s["status"] == "demo":
        upd.pop("status", None)
    if upd.get("status") == "active":
        upd["last_error"] = ""
        upd.update(guardrail_status="ok", guardrail_reason="",
                   guardrail_rest_until=None, guardrail_ramp_started_at=None,
                   imap_auth_failures=0, imap_next_retry_at=None)
    if upd:
        await db.senders.update_one({"id": sid}, {"$set": upd})
    return await _out(await _get(user, sid))


@router.post("/{sid}/guardrail/resume", response_model=SenderOut)
async def resume_guardrail(sid: str, user: dict = Depends(current_user)):
    """Manual override: end an inbox rest/ramp immediately."""
    await _get(user, sid)
    await db.senders.update_one({"id": sid, "user_id": user["id"]}, {"$set": {
        "guardrail_status": "ok", "guardrail_reason": "",
        "guardrail_rest_until": None, "guardrail_ramp_started_at": None}})
    return await _out(await _get(user, sid))


@router.post("/{sid}/test", response_model=ConnectionTestOut)
async def test_existing(sid: str, user: dict = Depends(current_user)):
    s = await _get(user, sid)
    if s["status"] == "demo":
        return ConnectionTestOut(smtp_ok=True, imap_ok=True, smtp_error="Demo account (simulated)")
    try:
        res = await asyncio.to_thread(mailer.test_connection, s)
    except Exception as exc:
        message = str(exc)[:200]
        auth_failed = s.get("auth_type") == "google_oauth" and any(
            phrase in message.lower() for phrase in (
                "authorization expired", "revoked", "reconnect this gmail",
                "authorization was rejected", "stored google authorization is unreadable",
            )
        )
        if auth_failed:
            await db.senders.update_one(
                {"id": sid, "user_id": user["id"]},
                {"$set": {"status": "error", "last_error": "Google authorization expired or was revoked. Reconnect this Google account."}},
            )
            message = "Google authorization expired or was revoked. Reconnect this Google account."
            return ConnectionTestOut(smtp_ok=False, smtp_error=message, imap_ok=False, imap_error=message)
        raise HTTPException(status_code=502, detail=message)
    if res["smtp_ok"] and s["status"] == "error":
        await db.senders.update_one({"id": sid}, {"$set": {"status": "active", "last_error": ""}})
    return ConnectionTestOut(**res)


@router.delete("/{sid}")
async def delete_sender(sid: str, user: dict = Depends(current_user)):
    await _get(user, sid)
    await db.senders.delete_one({"id": sid})
    await db.campaigns.update_many({"user_id": user["id"]}, {"$pull": {"sender_ids": sid}})
    return {"ok": True}
