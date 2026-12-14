"""User-scoped CRM API for Rohence Flow. CRM lifecycle is separate from outreach delivery state."""
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from pymongo import UpdateOne

from lib.auth import current_user
from lib.db import db
from lib.util import new_id, now

router = APIRouter(prefix="/crm", tags=["crm"])

RESOURCES = {
    "contacts": "crm_contacts",
    "companies": "crm_companies",
    "leads": "crm_leads",
    "deals": "crm_deals",
    "tasks": "crm_tasks",
    "notes": "crm_notes",
}
PIPELINES = {
    "leads": [
        {"id": "new", "name": "New", "position": 0, "kind": "open"},
        {"id": "working", "name": "Working", "position": 1, "kind": "open"},
        {"id": "qualified", "name": "Qualified", "position": 2, "kind": "open"},
        {"id": "nurture", "name": "Nurture", "position": 3, "kind": "open"},
        {"id": "disqualified", "name": "Disqualified", "position": 4, "kind": "lost"},
    ],
    "deals": [
        {"id": "discovery", "name": "Discovery", "position": 0, "kind": "open"},
        {"id": "meeting", "name": "Meeting Booked", "position": 1, "kind": "open"},
        {"id": "proposal", "name": "Proposal Sent", "position": 2, "kind": "open"},
        {"id": "negotiation", "name": "Negotiation", "position": 3, "kind": "open"},
        {"id": "won", "name": "Closed Won", "position": 4, "kind": "won"},
        {"id": "lost", "name": "Closed Lost", "position": 5, "kind": "lost"},
    ],
}


def resolve_outreach_stage(stages: list[dict], status: str | None, reply_label: str | None = None) -> dict | None:
    """Map outreach state to a CRM stage; opens/clicks are not sales stages."""
    by_id = {str(s.get("id", "")).lower(): s for s in stages}
    by_name = {str(s.get("name", "")).strip().lower(): s for s in stages}
    if reply_label in {"interested", "meeting_booked"}:
        candidates = ("qualified", "interested", "meeting booked", "working")
    elif reply_label in {"not_interested", "wrong_person"} or status in {"bounced", "unsubscribed"}:
        candidates = ("disqualified", "not interested", "wrong person")
    elif reply_label == "out_of_office":
        candidates = ("nurture", "working")
    elif reply_label:
        candidates = ("working", "new")
    elif status == "in_progress":
        candidates = ("working",)
    elif status == "pending":
        candidates = ("new",)
    else:
        return None  # A completed email sequence is not a sales outcome.
    for candidate in candidates:
        if candidate in by_id:
            return by_id[candidate]
        if candidate in by_name:
            return by_name[candidate]
    return None


async def sync_outreach_lead_to_crm(user_id: str, lead: dict, reply_label: str | None = None, at=None):
    """Sync linked outreach state while preserving CRM stages manually changed by the user."""
    source_id = lead.get("id")
    if not source_id:
        return
    crm_lead = await db.crm_leads.find_one(
        {"user_id": user_id, "source": "outreach_campaign", "source_lead_id": source_id},
        {"_id": 0},
    )
    if not crm_lead:
        return
    stages = await get_pipeline("leads", {"id": user_id})
    timestamp = at or now()
    changes = {
        "outreach_status": lead.get("status"),
        "outreach_reply_label": reply_label or crm_lead.get("outreach_reply_label"),
        "outreach_synced_at": timestamp,
        "updated_at": timestamp,
    }
    stage_source = crm_lead.get("stage_source")
    # Legacy imports had no marker; preserve a non-default stage as user-managed.
    if stage_source is None and stages and crm_lead.get("stage_id") != stages[0].get("id"):
        stage_source = "manual"
        changes["stage_source"] = "manual"
    if stage_source != "manual":
        stage = resolve_outreach_stage(stages, lead.get("status"), reply_label)
        if stage:
            changes.update({
                "stage_id": stage["id"], "stage_name": stage["name"],
                "stage_kind": stage.get("kind", "open"), "stage_source": "outreach_sync",
            })
    await db.crm_leads.update_one({"id": crm_lead["id"], "user_id": user_id}, {"$set": changes})
    if reply_label:
        await activity(user_id, "lead", crm_lead["id"], "outreach_reply_classified", {
            "label": reply_label, "stage": changes.get("stage_name", crm_lead.get("stage_name")),
        })


class RecordBody(BaseModel):
    model_config = ConfigDict(extra="allow")


class StageBody(BaseModel):
    id: str | None = None
    name: str = Field(min_length=1, max_length=60)
    kind: Literal["open", "won", "lost"] = "open"


class CRMSettings(BaseModel):
    auto_create_contacts_from_replies: bool = True
    auto_log_email_activity: bool = True
    auto_create_tasks_for_positive_replies: bool = False


def parse_due_at(value):
    if not value or isinstance(value, datetime):
        return value
    parsed = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


async def activity(uid: str, entity_type: str, entity_id: str, action: str, details: dict | None = None):
    await db.crm_activities.insert_one({
        "id": new_id(), "user_id": uid, "entity_type": entity_type,
        "entity_id": entity_id, "action": action, "details": details or {}, "created_at": now(),
    })


async def owned(collection: str, uid: str, rid: str) -> dict:
    row = await db[collection].find_one({"id": rid, "user_id": uid}, {"_id": 0})
    if not row:
        raise HTTPException(404, "CRM record not found")
    return row


@router.get("/dashboard")
async def dashboard(user: dict = Depends(current_user)):
    uid = user["id"]
    contacts, companies, leads, deals, tasks = await __import__("asyncio").gather(
        db.crm_contacts.count_documents({"user_id": uid}),
        db.crm_companies.count_documents({"user_id": uid}),
        db.crm_leads.count_documents({"user_id": uid}),
        db.crm_deals.find({"user_id": uid}, {"_id": 0, "value": 1, "stage_kind": 1}).to_list(5000),
        db.crm_tasks.find({"user_id": uid, "status": {"$ne": "completed"}}, {"_id": 0, "due_at": 1}).to_list(5000),
    )
    return {
        "contacts": contacts, "companies": companies, "leads": leads,
        "open_deals": sum(1 for d in deals if d.get("stage_kind", "open") == "open"),
        "pipeline_value": sum(float(d.get("value") or 0) for d in deals if d.get("stage_kind", "open") == "open"),
        "won_value": sum(float(d.get("value") or 0) for d in deals if d.get("stage_kind") == "won"),
        "open_tasks": len(tasks),
        "overdue_tasks": sum(1 for t in tasks if t.get("due_at") and t["due_at"] < now()),
    }


@router.get("/settings")
async def get_settings(user: dict = Depends(current_user)):
    row = await db.crm_settings.find_one({"user_id": user["id"]}, {"_id": 0})
    return {**CRMSettings().model_dump(), **(row or {})}


@router.put("/settings")
async def put_settings(body: CRMSettings, user: dict = Depends(current_user)):
    data = body.model_dump()
    await db.crm_settings.update_one({"user_id": user["id"]}, {"$set": {**data, "updated_at": now()}, "$setOnInsert": {"user_id": user["id"]}}, upsert=True)
    return data


@router.get("/pipelines/{pipeline}")
async def get_pipeline(pipeline: str, user: dict = Depends(current_user)):
    if pipeline not in PIPELINES:
        raise HTTPException(404, "Unknown pipeline")
    row = await db.crm_pipeline_settings.find_one({"user_id": user["id"], "pipeline": pipeline}, {"_id": 0})
    return row.get("stages", PIPELINES[pipeline]) if row else PIPELINES[pipeline]


@router.put("/pipelines/{pipeline}")
async def put_pipeline(pipeline: str, stages: list[StageBody], user: dict = Depends(current_user)):
    if pipeline not in PIPELINES or not stages:
        raise HTTPException(400, "Choose a valid pipeline and at least one stage")
    rows = [{"id": s.id or new_id(), "name": s.name.strip(), "position": i, "kind": s.kind} for i, s in enumerate(stages)]
    await db.crm_pipeline_settings.update_one(
        {"user_id": user["id"], "pipeline": pipeline},
        {"$set": {"stages": rows, "updated_at": now()}, "$setOnInsert": {"user_id": user["id"], "pipeline": pipeline}},
        upsert=True,
    )
    return rows


async def sync_new_outreach_leads_to_crm(user_id: str, leads) -> int:
    """Idempotently sync outreach leads to CRM; bulk-write in bounded batches when given a list."""
    pipeline_row = await db.crm_pipeline_settings.find_one(
        {"user_id": user_id, "pipeline": "leads"}, {"_id": 0}
    )
    stages = pipeline_row.get("stages", PIPELINES["leads"]) if pipeline_row else PIPELINES["leads"]
    if not stages:
        stages = PIPELINES["leads"]
    default_stage = stages[0]
    imported = 0

    # CSV imports pass a list. Bulk writes avoid two sequential database round-trips
    # per lead while keeping the same idempotent upsert behavior. Bound each request
    # to 250 records to avoid oversized MongoDB batches and memory spikes.
    if isinstance(leads, (list, tuple)):
        batch_size = 250
        for offset in range(0, len(leads), batch_size):
            batch = leads[offset:offset + batch_size]
            lead_ops = []
            contact_ops_by_email = {}
            for lead in batch:
                source_id = lead.get("id")
                if not source_id:
                    continue
                email = (lead.get("email") or "").strip().lower()
                full_name = f"{lead.get('first_name', '')} {lead.get('last_name', '')}".strip() or email
                timestamp = now()
                row = {
                    "id": new_id(), "user_id": user_id, "name": full_name, "email": email,
                    "company_name": lead.get("company", ""), "title": lead.get("title", ""),
                    "source": "outreach_campaign", "source_lead_id": source_id,
                    "campaign_id": lead.get("campaign_id"), "outreach_status": lead.get("status"),
                    "stage_id": default_stage["id"], "stage_name": default_stage["name"],
                    "stage_kind": default_stage.get("kind", "open"),
                    "stage_source": "outreach_sync", "created_at": timestamp, "updated_at": timestamp,
                }
                lead_ops.append(UpdateOne(
                    {"user_id": user_id, "source": "outreach_campaign", "source_lead_id": source_id},
                    {"$setOnInsert": row}, upsert=True,
                ))
                if email and email not in contact_ops_by_email:
                    contact_ops_by_email[email] = UpdateOne(
                        {"user_id": user_id, "email": email},
                        {"$setOnInsert": {
                            "id": new_id(), "user_id": user_id, "email": email, "name": full_name,
                            "company_name": lead.get("company", ""), "title": lead.get("title", ""),
                            "source": "outreach_campaign", "source_lead_id": source_id,
                            "created_at": timestamp, "updated_at": timestamp,
                        }},
                        upsert=True,
                    )
            if lead_ops:
                result = await db.crm_leads.bulk_write(lead_ops, ordered=False)
                imported += result.upserted_count
            if contact_ops_by_email:
                await db.crm_contacts.bulk_write(list(contact_ops_by_email.values()), ordered=False)
        return imported

    async def sync_one(lead: dict) -> None:
        nonlocal imported
        source_id = lead.get("id")
        if not source_id:
            return
        email = (lead.get("email") or "").strip().lower()
        full_name = f"{lead.get('first_name', '')} {lead.get('last_name', '')}".strip() or email
        timestamp = now()
        row = {
            "id": new_id(), "user_id": user_id, "name": full_name, "email": email,
            "company_name": lead.get("company", ""), "title": lead.get("title", ""),
            "source": "outreach_campaign", "source_lead_id": source_id,
            "campaign_id": lead.get("campaign_id"), "outreach_status": lead.get("status"),
            "stage_id": default_stage["id"], "stage_name": default_stage["name"],
            "stage_kind": default_stage.get("kind", "open"),
            "stage_source": "outreach_sync", "created_at": timestamp, "updated_at": timestamp,
        }
        result = await db.crm_leads.update_one(
            {"user_id": user_id, "source": "outreach_campaign", "source_lead_id": source_id},
            {"$setOnInsert": row}, upsert=True,
        )
        if result.upserted_id:
            imported += 1
        if email:
            await db.crm_contacts.update_one(
                {"user_id": user_id, "email": email},
                {"$setOnInsert": {
                    "id": new_id(), "user_id": user_id, "email": email, "name": full_name,
                    "company_name": lead.get("company", ""), "title": lead.get("title", ""),
                    "source": "outreach_campaign", "source_lead_id": source_id,
                    "created_at": timestamp, "updated_at": timestamp,
                }},
                upsert=True,
            )

    if hasattr(leads, "__aiter__"):
        # Campaign launch passes a Mongo cursor. Collect only a bounded batch,
        # then reuse the same bulk-write path as CSV imports.
        batch = []
        async for lead in leads:
            batch.append(lead)
            if len(batch) >= 250:
                imported += await sync_new_outreach_leads_to_crm(user_id, batch)
                batch = []
        if batch:
            imported += await sync_new_outreach_leads_to_crm(user_id, batch)
    else:
        for lead in leads:
            await sync_one(lead)
    return imported

@router.get("/{resource}")
async def list_records(resource: str, q: str = Query("", max_length=120), limit: int = Query(100, ge=1, le=500), user: dict = Depends(current_user)):
    collection = RESOURCES.get(resource)
    if not collection:
        raise HTTPException(404, "Unknown CRM resource")
    flt: dict[str, Any] = {"user_id": user["id"]}
    if q.strip():
        import re
        rx = {"$regex": re.escape(q.strip()), "$options": "i"}
        fields = {
            "contacts": ["name", "email", "company_name", "title"],
            "companies": ["name", "domain", "industry"],
            "leads": ["name", "email", "company_name", "source"],
            "deals": ["name", "company_name", "contact_name"],
            "tasks": ["title", "description"],
            "notes": ["body"],
        }[resource]
        flt["$or"] = [{field: rx} for field in fields]
    return await db[collection].find(flt, {"_id": 0}).sort("updated_at", -1).limit(limit).to_list(limit)


@router.post("/import-outreach-leads")
async def import_outreach_leads(campaign_id: str | None = None, user: dict = Depends(current_user)):
    """Backfill existing outreach leads into CRM; safe to run repeatedly."""
    uid = user["id"]
    flt: dict[str, Any] = {"user_id": uid}
    if campaign_id:
        flt["campaign_id"] = campaign_id
    leads = db.leads.find(flt, {"_id": 0}).batch_size(250)
    imported = await sync_new_outreach_leads_to_crm(uid, leads)
    return {"imported": imported}


@router.post("/{resource}", status_code=201)
async def create_record(resource: str, body: RecordBody, user: dict = Depends(current_user)):
    collection = RESOURCES.get(resource)
    if not collection:
        raise HTTPException(404, "Unknown CRM resource")
    data = body.model_dump()
    uid = user["id"]
    if resource in {"contacts", "leads"} and data.get("email"):
        data["email"] = data["email"].strip().lower()
    if resource == "contacts" and data.get("email"):
        if await db.crm_contacts.find_one({"user_id": uid, "email": data["email"]}):
            raise HTTPException(409, "A contact with this email already exists")
    if resource in {"leads", "deals"}:
        pipeline = "leads" if resource == "leads" else "deals"
        stages = await get_pipeline(pipeline, user)
        stage = next((s for s in stages if s["id"] == data.get("stage_id")), stages[0])
        data.update({"stage_id": stage["id"], "stage_name": stage["name"], "stage_kind": stage["kind"]})
    if resource == "tasks":
        data.setdefault("status", "open")
        if "due_at" in data:
            data["due_at"] = parse_due_at(data["due_at"])
    row = {"id": new_id(), "user_id": uid, **data, "created_at": now(), "updated_at": now()}
    await db[collection].insert_one(row)
    await activity(uid, resource[:-1] if resource.endswith("s") else resource, row["id"], "created", {"name": row.get("name") or row.get("title") or row.get("email")})
    row.pop("_id", None)
    return row


@router.patch("/{resource}/{rid}")
async def update_record(resource: str, rid: str, body: RecordBody, user: dict = Depends(current_user)):
    collection = RESOURCES.get(resource)
    if not collection:
        raise HTTPException(404, "Unknown CRM resource")
    current = await owned(collection, user["id"], rid)
    changes = body.model_dump(exclude_unset=True)
    if resource == "tasks" and "due_at" in changes:
        changes["due_at"] = parse_due_at(changes["due_at"])
    if resource in {"leads", "deals"} and "stage_id" in changes:
        pipeline = "leads" if resource == "leads" else "deals"
        stages = await get_pipeline(pipeline, user)
        stage = next((s for s in stages if s["id"] == changes["stage_id"]), None)
        if not stage:
            raise HTTPException(400, "Unknown pipeline stage")
        changes.update({"stage_name": stage["name"], "stage_kind": stage["kind"]})
    changes["updated_at"] = now()
    await db[collection].update_one({"id": rid, "user_id": user["id"]}, {"$set": changes})
    if resource == "leads" and "stage_id" in changes:
        await db[collection].update_one({"id": rid, "user_id": user["id"]}, {"$set": {"stage_source": "manual"}})
    if current.get("stage_id") != changes.get("stage_id", current.get("stage_id")):
        await activity(user["id"], resource[:-1], rid, "stage_changed", {"from": current.get("stage_name"), "to": changes.get("stage_name")})
    else:
        await activity(user["id"], resource[:-1], rid, "updated", {"fields": list(changes)})
    return await owned(collection, user["id"], rid)


@router.delete("/{resource}/{rid}", status_code=204)
async def delete_record(resource: str, rid: str, user: dict = Depends(current_user)):
    collection = RESOURCES.get(resource)
    if not collection:
        raise HTTPException(404, "Unknown CRM resource")
    await owned(collection, user["id"], rid)
    await db[collection].delete_one({"id": rid, "user_id": user["id"]})
    await activity(user["id"], resource[:-1], rid, "deleted")


@router.get("/activity/recent")
async def recent_activity(limit: int = Query(100, ge=1, le=300), user: dict = Depends(current_user)):
    return await db.crm_activities.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).limit(limit).to_list(limit)


@router.get("/inbox/{thread_id}/context")
async def inbox_context(thread_id: str, user: dict = Depends(current_user)):
    thread = await db.threads.find_one({"id": thread_id, "user_id": user["id"]}, {"_id": 0})
    if not thread:
        raise HTTPException(404, "Conversation not found")
    email = (thread.get("contact_email") or "").strip().lower()
    contact = await db.crm_contacts.find_one({"user_id": user["id"], "email": email}, {"_id": 0}) if email else None
    deals = await db.crm_deals.find({"user_id": user["id"], "$or": [{"contact_id": contact["id"] if contact else None}, {"contact_email": email}]}, {"_id": 0}).to_list(50)
    tasks = await db.crm_tasks.find({"user_id": user["id"], "$or": [{"contact_id": contact["id"] if contact else None}, {"contact_email": email}]}, {"_id": 0}).to_list(50)
    return {"thread": {"id": thread_id, "email": email, "name": thread.get("contact_name"), "company": thread.get("company")}, "contact": contact, "deals": deals, "tasks": tasks}


async def sync_inbound_reply_to_crm(user_id: str, lead: dict, thread_id: str, subject: str, body: str, at, message_id: str):
    """Idempotently link an inbound campaign reply to a CRM contact and activity."""
    settings = await db.crm_settings.find_one({"user_id": user_id}, {"_id": 0}) or CRMSettings().model_dump()
    email = (lead.get("email") or "").strip().lower()
    if not email:
        return
    contact = await db.crm_contacts.find_one({"user_id": user_id, "email": email}, {"_id": 0})
    if not contact and settings.get("auto_create_contacts_from_replies", True):
        contact = {
            "id": new_id(), "user_id": user_id, "email": email,
            "name": f"{lead.get('first_name', '')} {lead.get('last_name', '')}".strip() or email,
            "company_name": lead.get("company", ""), "title": lead.get("title", ""),
            "source": "campaign_reply", "source_lead_id": lead.get("id"), "created_at": at, "updated_at": at,
        }
        await db.crm_contacts.update_one({"user_id": user_id, "email": email}, {"$setOnInsert": contact}, upsert=True)
        contact = await db.crm_contacts.find_one({"user_id": user_id, "email": email}, {"_id": 0})
    if contact and settings.get("auto_log_email_activity", True):
        exists = await db.crm_activities.find_one({"user_id": user_id, "source_thread_id": thread_id, "source_message_id": message_id, "action": "email_reply_received"}, {"_id": 1})
        if not exists:
            await db.crm_activities.insert_one({
                "id": new_id(), "user_id": user_id, "entity_type": "contact", "entity_id": contact["id"],
                "action": "email_reply_received", "source_thread_id": thread_id, "source_message_id": message_id,
                "details": {"subject": subject, "snippet": " ".join((body or "").split())[:500]},
                "created_at": at,
            })
