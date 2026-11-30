"""Signup OTP verification and existing account authentication."""
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pymongo.errors import DuplicateKeyError

from lib.auth import clear_session, current_user, hash_password, set_session, verify_password, SECRET
from lib.db import db
from lib.util import new_id, now
from models.schemas import AccountProfileUpdate, LoginIn, PasswordUpdate, SignupIn, UserOut, WorkspaceUpdate

router = APIRouter(prefix="/auth", tags=["auth"])
OTP_TTL_MINUTES = 10
OTP_RESEND_SECONDS = 60
OTP_MAX_ATTEMPTS = 5


def _out(u: dict) -> UserOut:
    return UserOut(id=u["id"], name=u["name"], email=u["email"],
                   default_signature=u.get("default_signature", ""), created_at=u["created_at"])


def _otp_digest(email: str, code: str) -> str:
    return hmac.new(SECRET.encode(), f"{email}:{code}".encode(), hashlib.sha256).hexdigest()


async def _send_otp(email: str, name: str, code: str) -> None:
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    from_email = os.environ.get("RESEND_FROM_EMAIL", "").strip()
    if not api_key or not from_email:
        raise HTTPException(status_code=503, detail="Email verification is temporarily unavailable")
    html = (
        f"<p>Hi {name},</p><p>Your OutreachForge verification code is:</p>"
        f"<p style='font-size:28px;font-weight:700;letter-spacing:8px'>{code}</p>"
        f"<p>This code expires in {OTP_TTL_MINUTES} minutes. If you didn't request it, ignore this email.</p>"
    )
    async with httpx.AsyncClient(timeout=12) as client:
        response = await client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={"from": from_email, "to": [email], "subject": "Your OutreachForge verification code",
                  "html": html, "text": f"Your OutreachForge verification code is {code}. It expires in {OTP_TTL_MINUTES} minutes."},
        )
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Could not send verification email. Please try again later.")


@router.post("/signup")
async def signup(body: SignupIn):
    email = str(body.email).lower()
    existing = await db.users.find_one({"email": email}, {"_id": 0, "email_verified": 1})
    if existing and existing.get("email_verified") is not False:
        raise HTTPException(status_code=409, detail="An account with this email already exists")
    code = f"{secrets.randbelow(1_000_000):06d}"
    timestamp = datetime.now(timezone.utc)
    user = {
        "id": new_id(), "name": body.name.strip(), "email": email,
        "password_hash": hash_password(body.password), "created_at": now(),
        "email_verified": False, "verification_otp_hash": _otp_digest(email, code),
        "verification_expires_at": timestamp + timedelta(minutes=OTP_TTL_MINUTES),
        "verification_last_sent_at": timestamp, "verification_attempts": 0,
    }
    # Persist only after the email provider accepts the message.
    await _send_otp(email, user["name"], code)
    try:
        if existing:
            await db.users.replace_one({"email": email, "email_verified": False}, user)
        else:
            await db.users.insert_one(user)
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="An account with this email already exists")
    return {"ok": True, "email": email, "message": "Verification code sent"}


@router.post("/verify-otp", response_model=UserOut)
async def verify_otp(body: dict, request: Request, response: Response):
    email = str(body.get("email", "")).strip().lower()
    code = str(body.get("code", "")).strip()
    if len(code) != 6 or not code.isdigit() or not email:
        raise HTTPException(status_code=422, detail="Enter the 6-digit verification code")
    user = await db.users.find_one({"email": email, "email_verified": False}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=400, detail="Invalid or expired verification request")
    if user.get("verification_attempts", 0) >= OTP_MAX_ATTEMPTS:
        raise HTTPException(status_code=429, detail="Too many incorrect attempts. Request a new code.")
    expiry = user.get("verification_expires_at")
    if not expiry or expiry <= datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="Verification code expired. Request a new one.")
    expected = user.get("verification_otp_hash", "")
    supplied = _otp_digest(email, code)
    if not hmac.compare_digest(expected, supplied):
        await db.users.update_one({"id": user["id"]}, {"$inc": {"verification_attempts": 1}})
        raise HTTPException(status_code=400, detail="Incorrect verification code")
    await db.users.update_one({"id": user["id"]}, {"$set": {"email_verified": True},
        "$unset": {"verification_otp_hash": "", "verification_expires_at": "",
                   "verification_last_sent_at": "", "verification_attempts": ""}})
    user["email_verified"] = True
    set_session(response, request, user["id"])
    return _out(user)


@router.post("/resend-otp")
async def resend_otp(body: dict):
    email = str(body.get("email", "")).strip().lower()
    user = await db.users.find_one({"email": email, "email_verified": False}, {"_id": 0})
    if not user:
        return {"ok": True, "message": "If verification is pending, a new code will be sent"}
    last = user.get("verification_last_sent_at")
    if last and (datetime.now(timezone.utc) - last).total_seconds() < OTP_RESEND_SECONDS:
        raise HTTPException(status_code=429, detail="Please wait before requesting another code")
    code = f"{secrets.randbelow(1_000_000):06d}"
    await _send_otp(email, user["name"], code)
    await db.users.update_one({"id": user["id"], "email_verified": False}, {"$set": {
        "verification_otp_hash": _otp_digest(email, code),
        "verification_expires_at": datetime.now(timezone.utc) + timedelta(minutes=OTP_TTL_MINUTES),
        "verification_last_sent_at": datetime.now(timezone.utc), "verification_attempts": 0,
    }})
    return {"ok": True, "message": "A new verification code has been sent"}


@router.post("/login", response_model=UserOut)
async def login(body: LoginIn, request: Request, response: Response):
    user = await db.users.find_one({"email": str(body.email).lower()}, {"_id": 0})
    if not user or not verify_password(body.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if user.get("email_verified") is False:
        raise HTTPException(status_code=403, detail="Please verify your email before logging in")
    set_session(response, request, user["id"])
    return _out(user)


@router.post("/logout")
async def logout(response: Response):
    clear_session(response)
    return {"ok": True}


@router.get("/me", response_model=UserOut)
async def me(user: dict = Depends(current_user)):
    return _out(user)


@router.patch("/workspace", response_model=UserOut)
async def update_workspace(body: WorkspaceUpdate, user: dict = Depends(current_user)):
    upd: dict = {}
    if body.default_signature is not None:
        upd["default_signature"] = body.default_signature
    if upd:
        await db.users.update_one({"id": user["id"]}, {"$set": upd})
    if body.apply_signature_to_all_inboxes and body.default_signature is not None:
        sig = body.default_signature.strip()
        await db.senders.update_many({"user_id": user["id"]}, {"$set": {"signatures": [sig] if sig else []}})
    fresh = await db.users.find_one({"id": user["id"]}, {"_id": 0}) or user
    return _out(fresh)


@router.patch("/account", response_model=UserOut)
async def update_account(body: AccountProfileUpdate, user: dict = Depends(current_user)):
    if not verify_password(body.current_password, user.get("password_hash", "")):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    email = str(body.email).lower()
    name = body.name.strip()
    if not name:
        raise HTTPException(status_code=422, detail="Name cannot be empty")
    existing = await db.users.find_one({"email": email, "id": {"$ne": user["id"]}}, {"_id": 0, "id": 1})
    if existing:
        raise HTTPException(status_code=409, detail="That email address is already in use")
    try:
        await db.users.update_one({"id": user["id"]}, {"$set": {"name": name, "email": email}})
    except DuplicateKeyError:
        raise HTTPException(status_code=409, detail="That email address is already in use")
    fresh = await db.users.find_one({"id": user["id"]}, {"_id": 0}) or user
    return _out(fresh)


@router.post("/password")
async def update_password(body: PasswordUpdate, user: dict = Depends(current_user)):
    if not verify_password(body.current_password, user.get("password_hash", "")):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    if body.current_password == body.new_password:
        raise HTTPException(status_code=400, detail="Choose a password different from your current password")
    await db.users.update_one({"id": user["id"]}, {"$set": {"password_hash": hash_password(body.new_password)}})
    return {"ok": True}
