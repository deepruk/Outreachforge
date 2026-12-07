"""LinkedIn OpenID Connect account linking.

This authenticates the member and stores basic profile metadata only. LinkedIn
messaging/invitation APIs are not implied by the sign-in product.
"""
import os
import secrets
from urllib.parse import urlencode

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from lib.auth import current_user
from lib.db import db
from lib.util import new_id, now

router = APIRouter(prefix="/linkedin/oauth", tags=["linkedin-oauth"])
FRONTEND_URL = os.environ.get("FRONTEND_URL", "https://outreachforge-1.onrender.com").rstrip("/")


def _frontend_redirect(query: dict[str, str] | None = None) -> RedirectResponse:
    suffix = "?" + urlencode(query) if query else ""
    return RedirectResponse(FRONTEND_URL + "/linkedin" + suffix, status_code=302)


def _settings():
    client_id = os.environ.get("LINKEDIN_CLIENT_ID", "").strip()
    client_secret = os.environ.get("LINKEDIN_CLIENT_SECRET", "").strip()
    redirect_uri = os.environ.get("LINKEDIN_REDIRECT_URI", "").strip()
    if not client_id or not client_secret or not redirect_uri:
        raise HTTPException(503, "LinkedIn OAuth is not configured. Add the LinkedIn OAuth environment variables.")
    return client_id, client_secret, redirect_uri


@router.get("/start")
async def start(user: dict = Depends(current_user)):
    client_id, _, redirect_uri = _settings()
    state = secrets.token_urlsafe(32)
    await db.linkedin_oauth_states.insert_one({
        "state": state,
        "user_id": user["id"],
        "created_at": now(),
    })
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "state": state,
        "scope": "openid profile email",
    }
    return RedirectResponse("https://www.linkedin.com/oauth/v2/authorization?" + urlencode(params), status_code=302)


@router.get("/callback")
async def callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None):
    if error:
        return _frontend_redirect({"linkedin_error": "authorization_denied"})
    if not code or not state:
        return _frontend_redirect({"linkedin_error": "invalid_callback"})

    # The one-time, unguessable state was created only after an authenticated
    # user initiated the flow. Use its bound user_id here rather than relying
    # on a cross-site session cookie surviving LinkedIn's redirect.
    state_row = await db.linkedin_oauth_states.find_one_and_delete({"state": state})
    if not state_row:
        return _frontend_redirect({"linkedin_error": "state_expired"})

    user = await db.users.find_one({"id": state_row["user_id"]}, {"_id": 0})
    if not user:
        return _frontend_redirect({"linkedin_error": "user_not_found"})

    try:
        client_id, client_secret, redirect_uri = _settings()
        async with httpx.AsyncClient(timeout=20) as client:
            token_response = await client.post(
                "https://www.linkedin.com/oauth/v2/accessToken",
                data={
                    "grant_type": "authorization_code",
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
            token_response.raise_for_status()
            access_token = token_response.json().get("access_token")
            if not access_token:
                raise ValueError("LinkedIn did not return an access token")
            profile_response = await client.get(
                "https://api.linkedin.com/v2/userinfo",
                headers={"Authorization": "Bearer " + access_token},
            )
            profile_response.raise_for_status()
            profile = profile_response.json()

        subject = profile.get("sub")
        if not subject:
            raise ValueError("LinkedIn profile did not include a member identifier")

        existing = await db.linkedin_accounts.find_one({
            "user_id": user["id"], "provider": "linkedin_oauth", "provider_member_id": subject,
        })
        account_data = {
            "name": (profile.get("name") or "LinkedIn account")[:100],
            "display_name": (profile.get("name") or "")[:120],
            "profile_url": "",
            "provider": "linkedin_oauth",
            "connection_mode": "oauth",
            "oauth_connected": True,
            "provider_member_id": subject,
            "email": profile.get("email"),
            "picture": profile.get("picture"),
            "status": "active",
            "updated_at": now(),
        }
        if existing:
            await db.linkedin_accounts.update_one(
                {"id": existing["id"], "user_id": user["id"]},
                {"$set": account_data},
            )
        else:
            await db.linkedin_accounts.insert_one({
                "id": new_id(), "user_id": user["id"], **account_data, "created_at": now(),
            })
        # Access tokens are intentionally not persisted: this feature only links identity.
        return _frontend_redirect({"linkedin_connected": "1"})
    except Exception:
        return _frontend_redirect({"linkedin_error": "connection_failed"})
