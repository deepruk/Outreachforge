"""Manual-first LinkedIn outreach workspace.

This module prepares tasks for a human operator. It never logs into LinkedIn,
scrapes profiles, or sends connection requests/messages automatically.
"""
from datetime import timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from lib.auth import current_user
from lib.db import db
from lib.util import new_id, now

router = APIRouter(prefix="/linkedin", tags=["linkedin"])

class AccountIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    profile_url: str = Field(min_length=1, max_length=500)
    display_name: str = Field(default="", max_length=120)

class AccountPatch(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    profile_url: str | None = Field(default=None, max_length=500)
    display_name: str | None = Field(default=None, max_length=120)
    status: Literal["active", "paused", "disconnected"] | None = None

class StepIn(BaseModel):
    type: Literal["connection_request", "wait_for_connection", "send_message", "create_task", "end"]
    message: str = Field(default="", max_length=3000)
    delay_days: int = Field(default=0, ge=0, le=90)
    label: str = Field(default="", max_length=120)

class LeadLinkedInPatch(BaseModel):
    linkedin_profile_url: str = Field(min_length=1, max_length=500)

class CampaignIn(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    account_ids: list[str] = Field(min_length=1, max_length=20)
    steps: list[StepIn] = Field(min_length=1, max_length=20)
    stop_on_reply: bool = True

class TaskComplete(BaseModel):
    outcome: Literal["connection_request_sent", "connection_accepted", "connection_declined", "message_sent", "reply_received", "meeting_booked", "not_interested", "still_pending", "skipped"]
    note: str = Field(default="", max_length=2000)
    message: str = Field(default="", max_length=3000)

def clean(row: dict | None):
    if not row:
        return row
    row.pop("_id", None)
    return row

async def owned(collection: str, uid: str, rid: str):
    row = await db[collection].find_one({"id": rid, "user_id": uid}, {"_id": 0})
    if not row:
        raise HTTPException(404, "Record not found")
    return row

async def log_activity(uid: str, lead_id: str, campaign_id: str, account_id: str, task_id: str | None, event: str, details: dict | None = None):
    row = {"id": new_id(), "user_id": uid, "crm_lead_id": lead_id, "campaign_id": campaign_id,
           "linkedin_account_id": account_id, "task_id": task_id, "event": event,
           "source": "manual", "details": details or {}, "created_at": now()}
    await db.linkedin_activities.insert_one(row)
    await db.crm_activities.insert_one({
        "id": new_id(), "user_id": uid, "entity_type": "lead", "entity_id": lead_id,
        "action": "linkedin_" + event, "details": {"campaign_id": campaign_id, **(details or {})},
        "created_at": now(),
    })

@router.get("/dashboard")
async def dashboard(user: dict = Depends(current_user)):
    uid = user["id"]
    async def count(col, query):
        return await db[col].count_documents({"user_id": uid, **query})
    return {
        "accounts": await count("linkedin_accounts", {}),
        "active_campaigns": await count("linkedin_campaigns", {"status": "active"}),
        "enrollments": await count("linkedin_enrollments", {}),
        "pending_tasks": await count("linkedin_tasks", {"status": {"$in": ["queued", "ready", "in_progress"]}}),
        "completed_tasks": await count("linkedin_tasks", {"status": "completed"}),
        "activities": await count("linkedin_activities", {}),
    }

@router.get("/accounts")
async def list_accounts(user: dict = Depends(current_user)):
    return await db.linkedin_accounts.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(200)

@router.post("/accounts", status_code=201)
async def create_account(body: AccountIn, user: dict = Depends(current_user)):
    uid = user["id"]
    row = {"id": new_id(), "user_id": uid, **body.model_dump(), "provider": "manual",
           "connection_mode": "manual", "status": "active", "created_at": now(), "updated_at": now()}
    await db.linkedin_accounts.insert_one(row)
    return clean(row)

@router.patch("/accounts/{account_id}")
async def update_account(account_id: str, body: AccountPatch, user: dict = Depends(current_user)):
    uid = user["id"]
    await owned("linkedin_accounts", uid, account_id)
    changes = body.model_dump(exclude_unset=True)
    changes["updated_at"] = now()
    await db.linkedin_accounts.update_one({"id": account_id, "user_id": uid}, {"$set": changes})
    return await owned("linkedin_accounts", uid, account_id)

@router.delete("/accounts/{account_id}", status_code=204)
async def delete_account(account_id: str, user: dict = Depends(current_user)):
    uid = user["id"]
    await owned("linkedin_accounts", uid, account_id)
    active = await db.linkedin_campaigns.count_documents({"user_id": uid, "account_ids": account_id, "status": "active"})
    if active:
        raise HTTPException(409, "Pause campaigns using this account before deleting it")
    await db.linkedin_accounts.delete_one({"id": account_id, "user_id": uid})

@router.get("/leads")
async def list_leads(q: str = Query("", max_length=120), limit: int = Query(200, ge=1, le=500), user: dict = Depends(current_user)):
    uid = user["id"]
    flt: dict[str, Any] = {"user_id": uid}
    if q.strip():
        import re
        rx = {"$regex": re.escape(q.strip()), "$options": "i"}
        flt["$or"] = [{"name": rx}, {"company_name": rx}, {"title": rx}, {"email": rx}]
    rows = await db.crm_leads.find(flt, {"_id": 0}).sort("updated_at", -1).limit(limit).to_list(limit)
    return rows

@router.patch("/leads/{lead_id}")
async def update_lead_linkedin(lead_id: str, body: LeadLinkedInPatch, user: dict = Depends(current_user)):
    uid = user["id"]
    await owned("crm_leads", uid, lead_id)
    url = body.linkedin_profile_url.strip()
    if not url.startswith("https://www.linkedin.com/"):
        raise HTTPException(400, "Enter a valid LinkedIn profile URL")
    await db.crm_leads.update_one({"id": lead_id, "user_id": uid}, {"$set": {"linkedin_profile_url": url, "updated_at": now()}})
    return await owned("crm_leads", uid, lead_id)

@router.get("/campaigns")
async def list_campaigns(user: dict = Depends(current_user)):
    return await db.linkedin_campaigns.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(200)

@router.post("/campaigns", status_code=201)
async def create_campaign(body: CampaignIn, user: dict = Depends(current_user)):
    uid = user["id"]
    for account_id in body.account_ids:
        await owned("linkedin_accounts", uid, account_id)
    row = {"id": new_id(), "user_id": uid, "name": body.name.strip(), "account_ids": body.account_ids,
           "steps": [s.model_dump() for s in body.steps], "stop_on_reply": body.stop_on_reply,
           "status": "draft", "created_at": now(), "updated_at": now(), "launched_at": None}
    await db.linkedin_campaigns.insert_one(row)
    return clean(row)

@router.post("/campaigns/{campaign_id}/launch")
async def launch_campaign(campaign_id: str, lead_ids: list[str], user: dict = Depends(current_user)):
    uid = user["id"]
    campaign = await owned("linkedin_campaigns", uid, campaign_id)
    if campaign["status"] not in {"draft", "paused"}:
        raise HTTPException(409, "Only draft or paused campaigns can be launched")
    accounts = []
    for account_id in campaign["account_ids"]:
        account = await owned("linkedin_accounts", uid, account_id)
        if account["status"] == "active":
            accounts.append(account)
    if not accounts:
        raise HTTPException(400, "Add or activate at least one LinkedIn account")
    if not lead_ids:
        raise HTTPException(400, "Select at least one CRM lead")
    created = 0
    first_step = campaign["steps"][0]
    for index, lead_id in enumerate(dict.fromkeys(lead_ids)):
        lead = await owned("crm_leads", uid, lead_id)
        existing = await db.linkedin_enrollments.find_one({
            "user_id": uid, "campaign_id": campaign_id, "crm_lead_id": lead_id,
            "status": {"$in": ["queued", "active", "waiting", "paused"]},
        })
        if existing:
            continue
        account = accounts[index % len(accounts)]
        enrollment_id = new_id()
        enrollment = {"id": enrollment_id, "user_id": uid, "campaign_id": campaign_id,
                      "crm_lead_id": lead_id, "linkedin_account_id": account["id"],
                      "status": "active", "current_step_index": 0, "created_at": now(),
                      "updated_at": now(), "last_activity_at": None}
        await db.linkedin_enrollments.insert_one(enrollment)
        if first_step["type"] == "end":
            await db.linkedin_enrollments.update_one({"id": enrollment_id, "user_id": uid}, {"$set": {"status": "completed"}})
            continue
        due = now() + timedelta(days=first_step.get("delay_days", 0))
        task = {"id": new_id(), "user_id": uid, "campaign_id": campaign_id, "enrollment_id": enrollment_id,
                "crm_lead_id": lead_id, "linkedin_account_id": account["id"], "type": first_step["type"],
                "label": first_step.get("label") or first_step["type"].replace("_", " ").title(),
                "message_draft": first_step.get("message", ""), "status": "queued" if due > now() else "ready",
                "due_at": due, "created_at": now(), "updated_at": now(), "outcome": None}
        await db.linkedin_tasks.insert_one(task)
        await log_activity(uid, lead_id, campaign_id, account["id"], task["id"], "enrolled", {"lead_name": lead.get("name", "")})
        created += 1
    await db.linkedin_campaigns.update_one({"id": campaign_id, "user_id": uid},
        {"$set": {"status": "active", "launched_at": now(), "updated_at": now()}})
    return {"enrolled": created, "campaign_id": campaign_id}

@router.post("/campaigns/{campaign_id}/pause")
async def pause_campaign(campaign_id: str, user: dict = Depends(current_user)):
    uid = user["id"]
    await owned("linkedin_campaigns", uid, campaign_id)
    await db.linkedin_campaigns.update_one({"id": campaign_id, "user_id": uid}, {"$set": {"status": "paused", "updated_at": now()}})
    await db.linkedin_tasks.update_many({"user_id": uid, "campaign_id": campaign_id, "status": {"$in": ["queued", "ready"]}},
        {"$set": {"status": "cancelled", "updated_at": now()}})
    await db.linkedin_enrollments.update_many({"user_id": uid, "campaign_id": campaign_id, "status": {"$in": ["active", "waiting"]}},
        {"$set": {"status": "paused", "updated_at": now()}})
    return {"ok": True}

@router.post("/campaigns/{campaign_id}/resume")
async def resume_campaign(campaign_id: str, user: dict = Depends(current_user)):
    uid = user["id"]
    campaign = await owned("linkedin_campaigns", uid, campaign_id)
    if campaign["status"] != "paused":
        raise HTTPException(409, "Only paused campaigns can be resumed")
    resumed = 0
    async for enrollment in db.linkedin_enrollments.find({"user_id": uid, "campaign_id": campaign_id, "status": "paused"}):
        step_index = enrollment.get("current_step_index", 0)
        if step_index >= len(campaign["steps"]):
            await db.linkedin_enrollments.update_one({"id": enrollment["id"], "user_id": uid}, {"$set": {"status": "completed"}})
            continue
        step = campaign["steps"][step_index]
        if step["type"] == "end":
            await db.linkedin_enrollments.update_one({"id": enrollment["id"], "user_id": uid}, {"$set": {"status": "completed"}})
            continue
        due = now() + timedelta(days=step.get("delay_days", 0))
        task = {"id": new_id(), "user_id": uid, "campaign_id": campaign_id, "enrollment_id": enrollment["id"],
                "crm_lead_id": enrollment["crm_lead_id"], "linkedin_account_id": enrollment["linkedin_account_id"],
                "type": step["type"], "label": step.get("label") or step["type"].replace("_", " ").title(),
                "message_draft": step.get("message", ""), "status": "queued" if due > now() else "ready",
                "due_at": due, "created_at": now(), "updated_at": now(), "outcome": None}
        await db.linkedin_tasks.insert_one(task)
        await db.linkedin_enrollments.update_one({"id": enrollment["id"], "user_id": uid}, {"$set": {"status": "active", "updated_at": now()}})
        resumed += 1
    await db.linkedin_campaigns.update_one({"id": campaign_id, "user_id": uid}, {"$set": {"status": "active", "updated_at": now()}})
    return {"ok": True, "resumed": resumed}

@router.get("/tasks")
async def list_tasks(status: str | None = None, user: dict = Depends(current_user)):
    flt: dict[str, Any] = {"user_id": user["id"]}
    if status:
        flt["status"] = status
    return await db.linkedin_tasks.find(flt, {"_id": 0}).sort("due_at", 1).limit(500).to_list(500)

@router.post("/tasks/{task_id}/complete")
async def complete_task(task_id: str, body: TaskComplete, user: dict = Depends(current_user)):
    uid = user["id"]
    task = await owned("linkedin_tasks", uid, task_id)
    if task["status"] not in {"ready", "queued", "in_progress"}:
        raise HTTPException(409, "This task has already been completed or cancelled")
    campaign = await owned("linkedin_campaigns", uid, task["campaign_id"])
    enrollment = await owned("linkedin_enrollments", uid, task["enrollment_id"])
    result = await db.linkedin_tasks.update_one(
        {"id": task_id, "user_id": uid, "status": {"$in": ["ready", "queued", "in_progress"]}},
        {"$set": {"status": "completed" if body.outcome != "skipped" else "skipped",
                  "outcome": body.outcome, "note": body.note, "message_draft": body.message or task.get("message_draft", ""),
                  "completed_at": now(), "updated_at": now()}})
    if result.matched_count != 1:
        raise HTTPException(409, "This task was already updated")
    await log_activity(uid, task["crm_lead_id"], task["campaign_id"], task["linkedin_account_id"], task_id, body.outcome,
                       {"note": body.note, "message": body.message})
    if body.outcome == "still_pending":
        due = now() + timedelta(days=2)
        retry = {**task, "id": new_id(), "status": "queued", "due_at": due, "created_at": now(),
                 "updated_at": now(), "outcome": None, "completed_at": None}
        retry.pop("_id", None)
        await db.linkedin_tasks.insert_one(retry)
        await db.linkedin_enrollments.update_one({"id": enrollment["id"], "user_id": uid},
            {"$set": {"status": "waiting", "updated_at": now(), "last_activity_at": now()}})
        return {"ok": True, "next_step_created": False, "waiting": True}
    terminal = body.outcome in {"reply_received", "meeting_booked", "not_interested", "connection_declined", "skipped"}
    next_index = enrollment["current_step_index"] + 1
    if terminal or campaign["status"] != "active" or next_index >= len(campaign["steps"]):
        await db.linkedin_enrollments.update_one({"id": enrollment["id"], "user_id": uid},
            {"$set": {"status": "stopped" if terminal else "completed", "stop_reason": body.outcome if terminal else "sequence_complete",
                      "updated_at": now(), "last_activity_at": now()}})
    else:
        step = campaign["steps"][next_index]
        if step["type"] == "end":
            await db.linkedin_enrollments.update_one({"id": enrollment["id"], "user_id": uid}, {"$set": {"status": "completed", "updated_at": now()}})
        else:
            due = now() + timedelta(days=step.get("delay_days", 0))
            next_task = {"id": new_id(), "user_id": uid, "campaign_id": campaign["id"], "enrollment_id": enrollment["id"],
                         "crm_lead_id": task["crm_lead_id"], "linkedin_account_id": task["linkedin_account_id"],
                         "type": step["type"], "label": step.get("label") or step["type"].replace("_", " ").title(),
                         "message_draft": step.get("message", ""), "status": "queued" if due > now() else "ready",
                         "due_at": due, "created_at": now(), "updated_at": now(), "outcome": None}
            await db.linkedin_tasks.insert_one(next_task)
            await db.linkedin_enrollments.update_one({"id": enrollment["id"], "user_id": uid},
                {"$set": {"status": "active", "current_step_index": next_index, "updated_at": now(), "last_activity_at": now()}})
    return {"ok": True, "next_step_created": not terminal and next_index < len(campaign["steps"])}

@router.get("/activities")
async def list_activities(limit: int = Query(100, ge=1, le=500), user: dict = Depends(current_user)):
    return await db.linkedin_activities.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(limit)
