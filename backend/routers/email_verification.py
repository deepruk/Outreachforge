"""User-scoped bulk email verification for CRM leads, powered by Reacher."""
import asyncio
import csv
import io
import logging
import os
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from gridfs.errors import NoFile
from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from lib.auth import current_user
from lib.db import db
from lib.util import new_id, now

router = APIRouter(prefix="/crm/email-verification", tags=["crm-email-verification"])
logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 15 * 1024 * 1024
MAX_EMAILS = 25_000
BATCH_SIZE = 50
CONCURRENCY = 5
ALLOWED_STATES = {"safe", "invalid", "risky", "unknown"}
bucket = AsyncIOMotorGridFSBucket(db, bucket_name="email_verification_uploads")


def _normalise_email(value: str) -> str:
    return (value or "").strip().lower()


def _email_column(headers: list[str]) -> str | None:
    aliases = {"email", "emailaddress", "workemail", "business email", "e-mail"}
    for header in headers:
        key = "".join(ch for ch in header.lower() if ch.isalnum())
        if key in { "email", "emailaddress", "workemail", "businessemail", "e-mail" }:
            return header
    return None


async def _reacher_check(client: httpx.AsyncClient, email: str, semaphore: asyncio.Semaphore) -> dict[str, Any]:
    base = os.getenv("REACHER_BASE_URL", "").strip().rstrip("/")
    if not base:
        raise RuntimeError("Reacher is not configured. Set REACHER_BASE_URL on the backend.")
    version = os.getenv("REACHER_API_VERSION", "v1").strip().strip("/")
    headers = {}
    api_key = os.getenv("REACHER_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = api_key
    async with semaphore:
        response = await client.post(
            f"{base}/{version}/check_email",
            json={"to_email": email},
            headers=headers,
            timeout=httpx.Timeout(90.0, connect=15.0),
        )
        response.raise_for_status()
        payload = response.json()
    status = str(payload.get("is_reachable", "unknown")).lower()
    if status not in ALLOWED_STATES:
        status = "unknown"
    return {"email": email, "status": status, "details": payload}


async def _run_job(job: dict[str, Any]) -> None:
    uid, job_id = job["user_id"], job["id"]
    try:
        if not os.getenv("REACHER_BASE_URL", "").strip():
            raise RuntimeError("Reacher is not configured. Set REACHER_BASE_URL on the backend.")
        file_stream = await bucket.open_download_stream(job["file_id"])
        raw = await file_stream.read()
        text = raw.decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
        if not reader.fieldnames:
            raise ValueError("The uploaded CSV has no header row.")
        email_field = _email_column(reader.fieldnames)
        if not email_field:
            raise ValueError("CSV needs an Email column.")
        emails = []
        seen = set()
        for row in reader:
            email = _normalise_email(row.get(email_field, ""))
            if email and email not in seen:
                seen.add(email)
                emails.append(email)
        if not emails:
            raise ValueError("No email addresses were found in the CSV.")
        if len(emails) > MAX_EMAILS:
            raise ValueError(f"CSV contains more than {MAX_EMAILS:,} unique email addresses.")
        await db.email_verification_jobs.update_one(
            {"id": job_id, "user_id": uid},
            {"$set": {"total": len(emails), "status": "running", "started_at": now(), "updated_at": now()}},
        )
        semaphore = asyncio.Semaphore(CONCURRENCY)
        async with httpx.AsyncClient() as client:
            for offset in range(0, len(emails), BATCH_SIZE):
                batch = emails[offset:offset + BATCH_SIZE]
                checked = await asyncio.gather(
                    *[_reacher_check(client, email, semaphore) for email in batch],
                    return_exceptions=True,
                )
                for email, result in zip(batch, checked):
                    if isinstance(result, Exception):
                        logger.warning("Reacher check failed for job %s: %s", job_id, result)
                        status, details = "unknown", {"error": str(result)[:300]}
                    else:
                        status, details = result["status"], result["details"]
                    await db.email_verification_results.update_one(
                        {"user_id": uid, "job_id": job_id, "email": email},
                        {"$set": {"user_id": uid, "job_id": job_id, "email": email,
                                  "status": status, "details": details, "checked_at": now()}},
                        upsert=True,
                    )
                    await db.crm_leads.update_many(
                        {"user_id": uid, "email": email},
                        {"$set": {"email_validation_status": status,
                                  "email_validation_checked_at": now(),
                                  "email_validation_job_id": job_id, "updated_at": now()}},
                    )
                processed = min(offset + len(batch), len(emails))
                await db.email_verification_jobs.update_one(
                    {"id": job_id, "user_id": uid},
                    {"$set": {"processed": processed, "updated_at": now()}},
                )
        counts = await db.email_verification_results.aggregate([
            {"$match": {"user_id": uid, "job_id": job_id}},
            {"$group": {"_id": "$status", "count": {"$sum": 1}}},
        ]).to_list(10)
        summary = {item["_id"]: item["count"] for item in counts}
        await db.email_verification_jobs.update_one(
            {"id": job_id, "user_id": uid},
            {"$set": {"status": "completed", "processed": len(emails), "summary": summary,
                      "finished_at": now(), "updated_at": now()}},
        )
    except Exception as exc:
        logger.exception("Email verification job %s failed", job_id)
        await db.email_verification_jobs.update_one(
            {"id": job_id, "user_id": uid},
            {"$set": {"status": "failed", "error": str(exc)[:500], "updated_at": now()}},
        )


async def resume_queued_jobs() -> None:
    """Resume persisted queued/running jobs after a backend restart."""
    from datetime import timedelta
    stale_before = datetime.now(timezone.utc) - timedelta(minutes=15)
    await db.email_verification_jobs.update_many(
        {"status": "running", "updated_at": {"$lt": stale_before}},
        {"$set": {"status": "queued", "updated_at": now()}},
    )
    while True:
        stale_before = datetime.now(timezone.utc) - timedelta(minutes=15)
        await db.email_verification_jobs.update_many(
            {"status": "running", "updated_at": {"$lt": stale_before}},
            {"$set": {"status": "queued", "updated_at": now()}},
        )
        job = await db.email_verification_jobs.find_one_and_update(
            {"status": "queued"},
            {"$set": {"status": "running", "updated_at": now()}},
            sort=[("created_at", 1)],
            return_document=True,
        )
        if job:
            await _run_job(job)
        else:
            await asyncio.sleep(3)


@router.post("/jobs", status_code=202)
async def create_job(file: UploadFile = File(...), user: dict = Depends(current_user)):
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(400, "Upload a CSV file.")
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "CSV file is too large. Maximum size is 15 MB.")
    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(400, "CSV must be UTF-8 encoded.")
    reader = csv.DictReader(io.StringIO(decoded))
    if not reader.fieldnames or not _email_column(reader.fieldnames):
        raise HTTPException(400, "CSV needs an Email column.")
    emails = {_normalise_email(row.get(_email_column(reader.fieldnames) or "", "")) for row in reader}
    emails.discard("")
    if not emails:
        raise HTTPException(400, "No email addresses found in the CSV.")
    if len(emails) > MAX_EMAILS:
        raise HTTPException(400, f"Maximum {MAX_EMAILS:,} unique email addresses per upload.")
    file_id = await bucket.upload_from_stream(
        file.filename, raw, metadata={"user_id": user["id"], "content_type": "text/csv"}
    )
    job = {
        "id": new_id(), "user_id": user["id"], "filename": file.filename,
        "file_id": file_id, "file_retained": True, "status": "queued",
        "total": len(emails), "processed": 0, "summary": {}, "created_at": now(), "updated_at": now(),
    }
    await db.email_verification_jobs.insert_one(job)
    job.pop("_id", None)
    job.pop("file_id", None)
    return job


@router.get("/jobs")
async def list_jobs(user: dict = Depends(current_user)):
    return await db.email_verification_jobs.find(
        {"user_id": user["id"]}, {"_id": 0, "file_id": 0}
    ).sort("created_at", -1).limit(50).to_list(50)


@router.get("/jobs/{job_id}")
async def get_job(job_id: str, user: dict = Depends(current_user)):
    job = await db.email_verification_jobs.find_one(
        {"id": job_id, "user_id": user["id"]}, {"_id": 0, "file_id": 0}
    )
    if not job:
        raise HTTPException(404, "Verification job not found.")
    return job


@router.get("/jobs/{job_id}/results")
async def get_results(job_id: str, offset: int = 0, limit: int = 100, user: dict = Depends(current_user)):
    job = await db.email_verification_jobs.find_one({"id": job_id, "user_id": user["id"]}, {"_id": 1})
    if not job:
        raise HTTPException(404, "Verification job not found.")
    limit = max(1, min(limit, 500))
    results = await db.email_verification_results.find(
        {"user_id": user["id"], "job_id": job_id}, {"_id": 0, "details": 0}
    ).sort("email", 1).skip(max(0, offset)).limit(limit).to_list(limit)
    return results


@router.get("/jobs/{job_id}/export")
async def export_results(job_id: str, user: dict = Depends(current_user)):
    job = await db.email_verification_jobs.find_one({"id": job_id, "user_id": user["id"]}, {"_id": 0})
    if not job:
        raise HTTPException(404, "Verification job not found.")
    results = await db.email_verification_results.find(
        {"user_id": user["id"], "job_id": job_id}, {"_id": 0}
    ).sort("email", 1).to_list(MAX_EMAILS)
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Email", "Validation status", "Checked at"])
    for row in results:
        writer.writerow([row["email"], row["status"], row.get("checked_at", "")])
    output.seek(0)
    filename = f"email-verification-{job_id}.csv"
    return StreamingResponse(iter([output.getvalue()]), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.delete("/jobs/{job_id}/file", status_code=204)
async def delete_uploaded_file(job_id: str, user: dict = Depends(current_user)):
    job = await db.email_verification_jobs.find_one(
        {"id": job_id, "user_id": user["id"]}, {"_id": 0}
    )
    if not job:
        raise HTTPException(404, "Verification job not found.")
    if not job.get("file_id"):
        return
    try:
        await bucket.delete(job["file_id"])
    except NoFile:
        pass
    await db.email_verification_jobs.update_one(
        {"id": job_id, "user_id": user["id"]},
        {"$unset": {"file_id": ""}, "$set": {"file_retained": False, "file_deleted_at": now(), "updated_at": now()}},
    )
