import asyncio
import re
from typing import Optional

from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends, HTTPException, Query

from lib import mailer
from lib.auth import current_user
from lib.db import db
from lib.engine import decide_winner, in_send_window, zone
from lib.human_sending import classify_email, infer_recipient_timezone, next_holiday
from lib.provider import detect_email_providers, detect_mx_presence
from lib.ramp import effective_daily_limit
from lib.verification import verify_emails
from lib.util import start_of_today
from datetime import datetime, time, timedelta
from lib.stats import PROJ, build_series, build_steps, campaign_totals, totals_from
from lib.util import new_id, now
from models.schemas import (
    AnalyticsOut, CampaignCreate, CampaignLive, CampaignOut, CampaignTestEmailIn, CampaignUpdate, LeadImport, LeadImportResult,
    LeadOut, StatTotals,
)

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


class BulkLeadDelete(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=5000)
    delete_all: bool = False
RESERVED = {"email", "first_name", "last_name", "company", "title", "timezone", "unsubscribe_link"}

DEFAULT_STEPS = [
    {"id": "", "subject": "Quick question, {{first_name}}", "delay_days": 0,
     "body": "Hi {{first_name}},\n\nI noticed {{company}} is growing fast and wanted to reach out.\n\nWould you be open to a quick 15-minute chat next week?\n\nBest,\n"},
    {"id": "", "subject": "", "delay_days": 3,
     "body": "Hi {{first_name}}, just bumping this to the top of your inbox. Worth a quick chat?\n"},
]


def _out(c: dict, t: dict) -> CampaignOut:
    t = dict(t)
    progress = t.pop("_progress", 0)
    country = str(c.get("holiday_country") or "US").upper()
    nxt = ""
    if country in ("US", "UK", "IN"):
        try:
            holiday = next_holiday(country, now().date())
            if holiday:
                nxt = f"{holiday.name} · {holiday.day.isoformat()}"
        except ValueError:
            nxt = ""
    c = {**c, "next_holiday": nxt}
    # Click tracking is removed; never report a stored True back to the UI.
    c = {**c, "track_clicks": False,
         "steps": [{**s, "track_clicks": None} for s in c.get("steps") or []]}
    return CampaignOut(**{k: v for k, v in c.items() if k in CampaignOut.model_fields and k != "stats"},
                       stats=StatTotals(**t), progress=progress)


async def _get(user: dict, cid: str) -> dict:
    c = await db.campaigns.find_one({"id": cid, "user_id": user["id"]}, {"_id": 0})
    if not c:
        raise HTTPException(status_code=404, detail="Campaign not found")
    return c


@router.get("", response_model=list[CampaignOut])
async def list_campaigns(user: dict = Depends(current_user)):
    docs = await db.campaigns.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", -1).to_list(1000)
    totals = await campaign_totals(user["id"], [c["id"] for c in docs])
    return [_out(c, totals[c["id"]]) for c in docs]


@router.post("", response_model=CampaignOut)
async def create_campaign(body: CampaignCreate, user: dict = Depends(current_user)):
    senders = await db.senders.find({"user_id": user["id"], "status": {"$in": ["active", "demo"]}}, {"_id": 0, "id": 1}).to_list(100)
    c = {
        "id": new_id(), "user_id": user["id"], "name": body.name.strip(), "status": "draft",
        "steps": [{**s, "id": new_id()} for s in DEFAULT_STEPS],
        "sender_ids": [s["id"] for s in senders], "daily_limit": 100, "track_opens": False,
        "track_clicks": False, "stop_on_reply": True, "include_unsubscribe": True, "custom_fields": [],
        "send_days": [0, 1, 2, 3, 4], "timezone": "UTC", "use_lead_timezone": True,
        "gap_min_minutes": 10, "gap_max_minutes": 15, "random_start_minutes": 30, "send_start_hour": 0, "send_end_hour": 24,
        "plain_text_only": True, "smart_subject": False, "extra_jitter_minutes": 0, "followup_priority": 50,
        # New campaigns prefer same-provider inboxes; existing campaigns
        # without the field stay "off" until the user enables matching.
        "provider_matching": "prefer",
        "inbox_guardrail_enabled": True, "guardrail_bounce_rate_pct": 5.0,
        "guardrail_complaint_rate_pct": 2.0, "guardrail_min_sent": 50,
        "guardrail_rest_days": 3, "domain_daily_cap": 60,
        "volume_variation_enabled": True, "volume_variation_pct": 30,
        "friday_light_enabled": True, "holiday_country": "US",
        "skip_holidays": True, "positive_draft_enabled": True,
        "created_at": now(), "launched_at": None,
    }
    await db.campaigns.insert_one(c)
    return _out(c, totals_from([], 0))


@router.get("/{cid}", response_model=CampaignOut)
async def get_campaign(cid: str, user: dict = Depends(current_user)):
    c = await _get(user, cid)
    return _out(c, (await campaign_totals(user["id"], [cid]))[cid])


@router.put("/{cid}", response_model=CampaignOut)
async def update_campaign(cid: str, body: CampaignUpdate, user: dict = Depends(current_user)):
    cur = await _get(user, cid)
    upd = body.model_dump(exclude_none=True)
    # Click tracking is removed — a stored/legacy True must not persist.
    if "track_clicks" in upd:
        upd["track_clicks"] = False
    if "steps" in upd:
        old = {s["id"]: s for s in cur.get("steps") or []}
        steps = []
        for s in upd["steps"]:
            prev = old.get(s["id"])
            # any subject/body edit restarts that step's A/B test
            if (not prev or prev.get("subject") != s["subject"] or prev.get("subject_b", "") != s["subject_b"]
                    or prev.get("body", "") != s["body"] or prev.get("body_b", "") != s["body_b"]
                    or (not s["subject_b"].strip() and not s["body_b"].strip())):
                s["ab_winner"] = None
            steps.append({**s, "track_clicks": None, "id": s["id"] if prev else new_id()})
        upd["steps"] = steps
    lo = upd.get("gap_min_minutes", cur.get("gap_min_minutes", 10))
    hi = upd.get("gap_max_minutes", cur.get("gap_max_minutes", 15))
    if "gap_min_minutes" in upd or "gap_max_minutes" in upd:
        upd["gap_min_minutes"], upd["gap_max_minutes"] = min(lo, hi), max(lo, hi)
    if "send_days" in upd:
        upd["send_days"] = sorted({d for d in upd["send_days"] if 0 <= d <= 6})
    if "timezone" in upd and not zone(upd["timezone"]):
        raise HTTPException(status_code=422, detail=f"Unknown timezone: {upd['timezone']}")
    if "sender_ids" in upd:
        owned = await db.senders.find({"user_id": user["id"], "id": {"$in": upd["sender_ids"]}}, {"_id": 0, "id": 1}).to_list(500)
        upd["sender_ids"] = [s["id"] for s in owned]
    if upd:
        await db.campaigns.update_one({"id": cid}, {"$set": upd})
    return await get_campaign(cid, user)


@router.post("/{cid}/test-email")
async def send_campaign_test_email(cid: str, body: CampaignTestEmailIn, user: dict = Depends(current_user)):
    """Send one test copy of the currently edited step without creating campaign activity or starting a campaign."""
    campaign = await _get(user, cid)
    if body.sender_id not in (campaign.get("sender_ids") or []):
        raise HTTPException(status_code=400, detail="Choose a sender assigned to this campaign")
    sender = await db.senders.find_one(
        {"id": body.sender_id, "user_id": user["id"]}, {"_id": 0}
    )
    if not sender:
        raise HTTPException(status_code=404, detail="Sender account not found")
    if sender.get("status") != "active":
        raise HTTPException(status_code=400, detail="Choose an active, real sender account to send a test email")

    # If the user selected a real campaign lead in the preview, render the test
    # with that same lead's fields. Otherwise use safe sample values.
    lead_doc = None
    if body.lead_id:
        lead_doc = await db.leads.find_one(
            {"id": body.lead_id, "campaign_id": cid, "user_id": user["id"]}, {"_id": 0}
        )
        if not lead_doc:
            raise HTTPException(status_code=400, detail="Selected preview lead was not found in this campaign. Refresh the preview and try again.")
    custom = {key: f"[{key}]" for key in (body.custom_fields or campaign.get("custom_fields") or [])}
    if lead_doc:
        custom.update({str(key).lower(): str(value or "") for key, value in (lead_doc.get("custom") or {}).items()})
        # Support custom columns stored directly on the lead record as well.
        for key in (body.custom_fields or campaign.get("custom_fields") or []):
            if key in lead_doc and lead_doc[key] is not None:
                custom[key.lower()] = str(lead_doc[key])
    else:
        custom.update({
            "personalized": "Hi Olivia, I was looking at Northwind and thought it could be worth connecting.",
            "followup_1": "Hi Olivia, just following up on my note about Northwind.",
            "followup_2": "Hi Olivia, should I close the loop for now?",
        })
    lead = {
        "email": str(body.to_email),
        "first_name": (lead_doc or {}).get("first_name") or "Olivia",
        "last_name": (lead_doc or {}).get("last_name") or "Carter",
        "company": (lead_doc or {}).get("company") or "Northwind",
        "title": (lead_doc or {}).get("title") or "VP Sales",
        "custom": custom,
    }
    subject = mailer.spin(mailer.render_vars(body.subject, lead))
    if not subject.strip() and body.step_index > 0:
        first_subject = mailer.spin(mailer.render_vars(body.first_subject or "", lead))
        subject = "Re: " + (first_subject or "Quick question")
    if not subject.strip():
        raise HTTPException(status_code=400, detail="Add a subject before sending a test email")

    # Deliberately disable tracking and avoid writing a messages/leads record for test sends.
    test_unsubscribe = "[unsubscribe link is added to live campaign emails]"
    rendered_body = mailer.spin(mailer.render_vars(
        body.body, lead, {"unsubscribe_link": test_unsubscribe}
    ))
    workspace = await db.users.find_one({"id": user["id"]}, {"_id": 0, "default_signature": 1}) or {}
    signatures = [s.strip() for s in (sender.get("signatures") or []) if (s or "").strip()]
    if not signatures and (workspace.get("default_signature") or "").strip():
        signatures = [workspace["default_signature"].strip()]
    if signatures:
        rendered_body = mailer.append_signature(rendered_body, signatures[0])
    if body.include_unsubscribe and "unsubscribe_link" not in body.body:
        rendered_body += "\n\n--\nTest email: the live campaign unsubscribe footer is omitted in test mode."
    if not rendered_body.strip():
        raise HTTPException(status_code=400, detail="Add an email body before sending a test email")

    html_body = mailer.build_html(
        rendered_body, f"test-{new_id()}", "", False, False,
        preheader=mailer.spin(mailer.render_vars(body.preheader or "", lead))
    )
    try:
        await asyncio.to_thread(
            mailer.send_email, sender, str(body.to_email), subject, html_body, rendered_body,
            plain_only=True,  # test sends: always plain text, no tracking
        )
    except Exception as exc:
        log_message = f"Campaign test email failed for sender {sender.get('email', '')}: {type(exc).__name__}"
        import logging
        logging.getLogger(__name__).warning(log_message)
        raise HTTPException(status_code=502, detail="Test email could not be sent. Check the sender account connection and try again.") from exc
    return {"ok": True, "to_email": str(body.to_email), "sender_email": sender.get("email", ""), "subject": subject}


@router.post("/{cid}/launch", response_model=CampaignOut)
async def launch(cid: str, user: dict = Depends(current_user)):
    c = await _get(user, cid)
    steps = c.get("steps") or []
    if not steps or not (steps[0].get("subject") or "").strip() or not any((s.get("body") or "").strip() for s in steps):
        raise HTTPException(status_code=400, detail="Add at least one email step with a subject and body")
    if not c.get("sender_ids"):
        raise HTTPException(status_code=400, detail="Select at least one sender account")
    if not await db.leads.count_documents({"campaign_id": cid, "status": {"$in": ["pending", "in_progress"]}}):
        raise HTTPException(status_code=400, detail="Add leads before launching")
    await db.leads.update_many({"campaign_id": cid, "status": "pending", "next_send_at": None}, {"$set": {"next_send_at": now()}})
    await db.campaigns.update_one({"id": cid}, {"$set": {"status": "active", "launched_at": c.get("launched_at") or now()}})
    return await get_campaign(cid, user)


@router.post("/{cid}/pause", response_model=CampaignOut)
async def pause(cid: str, user: dict = Depends(current_user)):
    await _get(user, cid)
    await db.campaigns.update_one({"id": cid}, {"$set": {"status": "paused"}})
    return await get_campaign(cid, user)


@router.delete("/{cid}")
async def delete_campaign(cid: str, user: dict = Depends(current_user)):
    await _get(user, cid)
    lead_cursor = db.leads.find(
        {"campaign_id": cid, "user_id": user["id"]}, {"_id": 0, "id": 1}
    ).batch_size(500)
    lead_ids = []
    async for row in lead_cursor:
        lead_ids.append(row["id"])
    for coll in ("leads", "messages", "threads"):
        await db[coll].delete_many({"campaign_id": cid, "user_id": user["id"]})
    await _delete_linked_crm_leads(user["id"], lead_ids)
    await db.campaigns.delete_one({"id": cid, "user_id": user["id"]})
    return {"ok": True}


@router.get("/{cid}/analytics", response_model=AnalyticsOut)
async def campaign_analytics(cid: str, days: int = Query(14, ge=1, le=365), user: dict = Depends(current_user)):
    c = await _get(user, cid)
    for i, st in enumerate(c.get("steps") or []):
        if (st.get("subject_b") or "").strip() or (st.get("body_b") or "").strip():
            await decide_winner(c, i, st)
    msgs = await db.messages.find({"campaign_id": cid}, PROJ).to_list(200000)
    lead_ids = {r["id"] async for r in db.leads.find(
        {"campaign_id": cid}, {"_id": 0, "id": 1}) if r.get("id")}
    return AnalyticsOut(totals=StatTotals(**totals_from(msgs, len(lead_ids), current_lead_ids=lead_ids)),
                        series=build_series(msgs, days),
                        campaigns=[], steps=build_steps(msgs, c.get("steps") or []))


@router.get("/{cid}/live", response_model=CampaignLive)
async def campaign_live(cid: str, user: dict = Depends(current_user)):
    """Live sending status: capacity, active sequences, last-30m volume and when the next email goes out."""
    c = await _get(user, cid)
    n = now()
    senders = await db.senders.find({"id": {"$in": c.get("sender_ids", [])}}, {"_id": 0}).to_list(100)
    usable = [s for s in senders if s["status"] in ("active", "demo")]
    sent_today = await db.messages.count_documents({"campaign_id": cid, "sent_at": {"$gte": start_of_today()}})
    inbox_cap = sum(effective_daily_limit(s) for s in usable)
    cap = min(c.get("daily_limit", 100), inbox_cap) if usable else 0
    active = await db.leads.count_documents({"campaign_id": cid, "status": {"$in": ["pending", "in_progress"]}})
    last30 = await db.messages.count_documents({"campaign_id": cid, "sent_at": {"$gte": n - timedelta(minutes=30)}})
    out = CampaignLive(capacity_used_pct=round(sent_today * 100 / cap, 1) if cap else 0, sent_today=sent_today,
                       daily_capacity=cap, active_sequences=active, sent_last_30m=last30)
    if c["status"] != "active":
        out.next_note = "Campaign is not active"
    elif not usable:
        out.next_note = "No usable sender accounts"
    elif not active:
        out.next_note = "No leads left to email"
    elif sent_today >= c.get("daily_limit", 100):
        out.next_note = "Daily campaign limit reached"
        # Show the next scheduled sending-window start instead of N/A after today's cap.
        tz = zone(c.get("timezone")) or zone("UTC")
        local_now = n.astimezone(tz)
        allowed_days = c.get("send_days")
        allowed_days = set(range(7)) if allowed_days is None else set(allowed_days)
        start_hour = max(0, min(23, int(c.get("send_start_hour", 0))))
        for offset in range(0, 8):
            day = local_now.date() + timedelta(days=offset)
            if day.weekday() not in allowed_days:
                continue
            candidate = datetime.combine(day, time(start_hour, 0), tzinfo=tz)
            if candidate > local_now:
                out.next_email_at = candidate
                break
    else:
        due = await db.leads.find_one({"campaign_id": cid, "status": {"$in": ["pending", "in_progress"]}},
                                      {"_id": 0}, sort=[("next_send_at", 1)])
        lead_at = (due or {}).get("next_send_at") or n
        free = []
        for s in usable:
            if await db.messages.count_documents({"sender_id": s["id"], "sent_at": {"$gte": start_of_today()}}) < effective_daily_limit(s):
                free.append(s.get("next_available_at") or n)
        if not free:
            out.next_note = "All inboxes hit today's limit"
            # Sender capacity resets daily; report the next allowed campaign window.
            tz = zone(c.get("timezone")) or zone("UTC")
            local_now = n.astimezone(tz)
            allowed_days = c.get("send_days")
            allowed_days = set(range(7)) if allowed_days is None else set(allowed_days)
            start_hour = max(0, min(23, int(c.get("send_start_hour", 0))))
            for offset in range(0, 8):
                day = local_now.date() + timedelta(days=offset)
                if day.weekday() not in allowed_days:
                    continue
                candidate = datetime.combine(day, time(start_hour, 0), tzinfo=tz)
                if candidate > local_now:
                    out.next_email_at = candidate
                    break
        else:
            inbox_ready_at = min(free)
            earliest = max(lead_at, inbox_ready_at, n)
            if due and not in_send_window(c, due):
                # Report the next allowed sending-window start instead of "now",
                # which made the UI display "Any moment" while sends were blocked.
                tz = zone(
                    due.get("timezone") if c.get("use_lead_timezone") else c.get("timezone")
                ) or zone("UTC")
                local_now = n.astimezone(tz)
                allowed_days = c.get("send_days")
                allowed_days = set(range(7)) if allowed_days is None else set(allowed_days)
                start_hour = max(0, min(23, int(c.get("send_start_hour", 0))))
                window_start = None
                for offset in range(0, 8):
                    day = local_now.date() + timedelta(days=offset)
                    if day.weekday() not in allowed_days:
                        continue
                    candidate = datetime.combine(day, time(start_hour, 0), tzinfo=tz)
                    if candidate <= local_now:
                        continue
                    window_start = candidate
                    break
                if window_start is not None:
                    earliest = max(earliest, window_start)
                out.next_note = "Waiting for the lead's local sending window" if c.get("use_lead_timezone") and due.get("timezone") else "Waiting for the sending window"
            elif lead_at > max(inbox_ready_at, n):
                out.next_note = "Waiting for the next follow-up"
            elif inbox_ready_at > max(lead_at, n):
                cooldown_minutes = max(1, int((inbox_ready_at - n).total_seconds() // 60) + 1)
                out.next_note = f"Inbox cooldown: about {cooldown_minutes} min"
            else:
                out.next_note = "Ready to send"
            out.next_email_at = earliest
    return out


# ---------- leads ----------
# Engagement pseudo-statuses: "opened" and "clicked" don't live on the lead doc —
# they're derived from the messages collection. We treat them as filters, not stored statuses.
_ENGAGEMENT_STATUSES = {"opened", "clicked", "replied"}


async def _engagement_lead_ids(campaign_id: str, kind: str) -> list[str]:
    if kind == "replied":
        # Reply engagement is based on the actual inbound-reply timestamp,
        # not the lead status (which depends on the campaign's stop_on_reply setting).
        return await db.messages.distinct("lead_id", {
            "campaign_id": campaign_id,
            "replied_at": {"$ne": None},
        })
    key = "opened_at" if kind == "opened" else "clicked_at"
    cnt = "open_count" if kind == "opened" else "click_count"
    return await db.messages.distinct("lead_id", {
        "campaign_id": campaign_id,
        "$or": [{key: {"$ne": None}}, {cnt: {"$gt": 0}}],
    })


@router.get("/{cid}/leads", response_model=list[LeadOut])
async def list_leads(cid: str, q: str = "", status: Optional[str] = None, provider: Optional[str] = None, user: dict = Depends(current_user)):
    await _get(user, cid)
    flt: dict = {"campaign_id": cid}
    if status and status != "all":
        if status in _ENGAGEMENT_STATUSES:
            engaged = await _engagement_lead_ids(cid, status)
            flt["id"] = {"$in": engaged}
        else:
            flt["status"] = status
    if provider and provider != "all":
        flt["email_provider"] = provider
    if q:
        flt["$or"] = [{f: {"$regex": q, "$options": "i"}} for f in ("email", "first_name", "last_name", "company")]
    docs = await db.leads.find(flt, {"_id": 0}).sort("created_at", -1).to_list(5000)
    ids = [d["id"] for d in docs]
    opened = set(await db.messages.distinct("lead_id", {"lead_id": {"$in": ids}, "$or": [{"opened_at": {"$ne": None}}, {"open_count": {"$gt": 0}}]}))
    clicked = set(await db.messages.distinct("lead_id", {"lead_id": {"$in": ids}, "$or": [{"clicked_at": {"$ne": None}}, {"click_count": {"$gt": 0}}]}))
    return [LeadOut(**{k: v for k, v in d.items() if k in LeadOut.model_fields},
                    opened=d["id"] in opened, clicked=d["id"] in clicked) for d in docs]


@router.get("/{cid}/leads/export")
async def export_leads(cid: str, user: dict = Depends(current_user)):
    """Stream all leads as CSV so the user can dedupe against future imports."""
    import csv
    import io
    from fastapi.responses import StreamingResponse

    c = await _get(user, cid)
    docs = await db.leads.find({"campaign_id": cid}, {"_id": 0}).sort("created_at", 1).to_list(50000)
    ids = [d["id"] for d in docs]
    opened = set(await db.messages.distinct("lead_id", {"lead_id": {"$in": ids}, "$or": [{"opened_at": {"$ne": None}}, {"open_count": {"$gt": 0}}]}))
    clicked = set(await db.messages.distinct("lead_id", {"lead_id": {"$in": ids}, "$or": [{"clicked_at": {"$ne": None}}, {"click_count": {"$gt": 0}}]}))
    custom_cols = sorted({k for d in docs for k in (d.get("custom") or {}).keys()})
    base_cols = ["email", "first_name", "last_name", "company", "title", "timezone", "email_provider",
                 "status", "current_step", "opened", "clicked", "last_sent_at", "created_at"]
    cols = base_cols + custom_cols
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for d in docs:
        row: list = [
            d.get("email", ""), d.get("first_name", ""), d.get("last_name", ""),
            d.get("company", ""), d.get("title", ""), d.get("timezone", ""), d.get("email_provider", "unknown"),
            d.get("status", ""), d.get("current_step", 0),
            "yes" if d["id"] in opened else "no",
            "yes" if d["id"] in clicked else "no",
            (d.get("last_sent_at") or "").isoformat() if d.get("last_sent_at") else "",
            (d.get("created_at") or "").isoformat() if d.get("created_at") else "",
        ]
        for k in custom_cols:
            row.append((d.get("custom") or {}).get(k, ""))
        w.writerow(row)
    buf.seek(0)
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in (c.get("name") or "campaign"))[:40]
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="leads-{safe}.csv"'},
    )


@router.get("/{cid}/leads/{lid}/history")
async def lead_history(cid: str, lid: str, user: dict = Depends(current_user)):
    """Every email the engine sent to this lead — subject, body preview, timing, engagement."""
    await _get(user, cid)
    lead = await db.leads.find_one({"id": lid, "campaign_id": cid}, {"_id": 0})
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    msgs = await db.messages.find({"lead_id": lid, "campaign_id": cid}, {"_id": 0}) \
        .sort("sent_at", 1).to_list(500)
    senders = {s["id"]: s for s in await db.senders.find({"user_id": user["id"]}, {"_id": 0}).to_list(500)}
    items = []
    for m in msgs:
        s = senders.get(m.get("sender_id")) or {}
        items.append({
            "id": m["id"],
            "step_index": m.get("step_index", 0),
            "variant": m.get("variant") or "a",
            "subject": m.get("subject", ""),
            "body": m.get("body", ""),
            "sender_email": s.get("email", "removed inbox"),
            "sender_from_name": s.get("from_name", ""),
            "sent_at": m.get("sent_at"),
            "opened_at": m.get("opened_at"),
            "open_count": int(m.get("open_count") or 0),
            "clicked_at": m.get("clicked_at"),
            "click_count": int(m.get("click_count") or 0),
            "replied_at": m.get("replied_at"),
            "bounced": bool(m.get("bounced")),
            "unsubscribed": bool(m.get("unsubscribed")),
        })
    return {
        "lead": {
            "id": lead["id"],
            "email": lead["email"],
            "first_name": lead.get("first_name", ""),
            "last_name": lead.get("last_name", ""),
            "company": lead.get("company", ""),
            "title": lead.get("title", ""),
            "status": lead.get("status", "pending"),
            "current_step": lead.get("current_step", 0),
            "next_send_at": lead.get("next_send_at"),
        },
        "messages": items,
    }


@router.post("/{cid}/leads", response_model=LeadImportResult)
async def import_leads(cid: str, body: LeadImport, user: dict = Depends(current_user)):
    """Import with workspace dedupe + suppression + optional verification.

    Skips (each counted in the result): duplicates in this campaign or the
    file itself, emails already in another campaign (unless allowed), and
    suppressed emails (unsubscribed / hard-bounced / previously replied
    anywhere in the workspace). Verification is opt-in and only runs when a
    NeverBounce/ZeroBounce key is connected; provider failure marks leads
    "unknown" instead of dropping them.
    """
    c = await _get(user, cid)
    emails = [l.email.lower() for l in body.leads]
    existing_here = set(await db.leads.distinct("email", {"campaign_id": cid}))
    existing_elsewhere = set()
    if not body.allow_cross_campaign_duplicates:
        existing_elsewhere = set(await db.leads.distinct(
            "email", {"user_id": user["id"], "campaign_id": {"$ne": cid}, "email": {"$in": emails}}))
    suppressed = set(await db.unsubscribes.distinct("email", {"user_id": user["id"], "email": {"$in": emails}}))
    suppressed |= set(await db.bounce_suppressions.distinct("email", {"user_id": user["id"], "email": {"$in": emails}}))
    suppressed |= set(await db.leads.distinct("email", {
        "user_id": user["id"], "email": {"$in": emails},
        "status": {"$in": ["replied", "bounced", "unsubscribed"]}}))
    counts = {"skipped_duplicates": 0, "skipped_cross_campaign": 0,
              "skipped_suppressed": 0, "skipped_invalid": 0, "verified": 0, "risky": 0,
              "free_checked": 0, "free_risky": 0, "skipped_no_mx": 0, "timezone_inferred": 0}
    candidates = []
    seen: set[str] = set()
    for l in body.leads:
        email = l.email.lower()
        if email in existing_here or email in seen:
            counts["skipped_duplicates"] += 1
            continue
        seen.add(email)
        if email in suppressed:
            counts["skipped_suppressed"] += 1
            continue
        if email in existing_elsewhere:
            counts["skipped_cross_campaign"] += 1
            continue
        candidates.append((l, email))
    verification: dict[str, str] | None = None
    verification_unavailable = False
    if body.verify_emails and candidates:
        verification = await verify_emails(user["id"], [e for _, e in candidates], body.verification_provider)
        verification_unavailable = verification is None
    mx_presence: dict[str, str] = {}
    if body.free_checks and candidates:
        mx_presence = await detect_mx_presence([e for _, e in candidates])
    fields: set[str] = set()
    docs = []
    for l, email in candidates:
        email_status = (verification or {}).get(email, "")
        if email_status == "invalid" and body.skip_invalid:
            counts["skipped_invalid"] += 1
            continue
        if email_status == "valid":
            counts["verified"] += 1
        elif email_status == "risky":
            counts["risky"] += 1
        custom = {re.sub(r"[^a-z0-9_]+", "_", k.strip().lower()).strip("_"): str(v).strip() for k, v in l.custom.items()}
        custom = {k: v for k, v in custom.items() if k and k not in RESERVED}
        fields.update(custom)
        # Free checks (default on): syntax/disposable/role/free-provider/MX.
        # Risky leads are flagged, not silently dropped; only invalid
        # syntax, disposable (when skip_invalid) and definitive no-MX skip.
        risk_flags: list[str] = []
        if body.free_checks:
            counts["free_checked"] += 1
            cls = classify_email(email)
            if not cls.is_valid_format:
                counts["skipped_invalid"] += 1
                continue
            if cls.is_disposable:
                risk_flags.append("disposable")
                if body.skip_invalid:
                    counts["skipped_invalid"] += 1
                    continue
            if cls.is_role_based:
                risk_flags.append("role")
            if cls.is_free_provider:
                risk_flags.append("free_provider")
            mx = mx_presence.get(email, "unknown")
            if mx == "no_mx":
                counts["skipped_no_mx"] += 1
                continue
            if mx == "unknown":
                risk_flags.append("mx_unknown")
            if risk_flags:
                counts["free_risky"] += 1
                if not email_status:
                    email_status = "risky"
        lead_tz = l.timezone.strip() if zone(l.timezone.strip()) else ""
        if not lead_tz:
            inferred = infer_recipient_timezone(custom_fields={**l.custom, **custom})
            if inferred and zone(inferred.timezone):
                lead_tz = inferred.timezone
                counts["timezone_inferred"] += 1
        docs.append({
            "id": new_id(), "user_id": user["id"], "campaign_id": cid, "email": email,
            "first_name": l.first_name.strip(), "last_name": l.last_name.strip(),
            "company": l.company.strip(), "title": l.title.strip(), "custom": custom,
            "timezone": lead_tz,
            "status": "pending", "email_status": email_status,
            "email_risk_flags": risk_flags,
            "current_step": 0, "sender_id": None,
            "next_send_at": now() if c["status"] == "active" else None,
            "last_sent_at": None, "created_at": now(),
        })
    # Provider detection (MX lookup per unique domain, cached). Failure
    # marks the lead "unknown" and never blocks the import.
    provider_counts = {"provider_google": 0, "provider_microsoft": 0,
                       "provider_other": 0, "provider_unknown": 0}
    if docs:
        providers = await detect_email_providers([d["email"] for d in docs])
        for d in docs:
            d["email_provider"] = providers.get(d["email"], "unknown")
            provider_counts[f"provider_{d['email_provider']}"] += 1
    if fields:
        await db.campaigns.update_one({"id": cid}, {"$addToSet": {"custom_fields": {"$each": sorted(fields)}}})
    if docs:
        await db.leads.insert_many(docs)
        if c["status"] == "completed":
            await db.campaigns.update_one({"id": cid}, {"$set": {"status": "paused"}})
    skipped = sum(counts[k] for k in ("skipped_duplicates", "skipped_cross_campaign",
                                      "skipped_suppressed", "skipped_invalid", "skipped_no_mx"))
    return LeadImportResult(added=len(docs), skipped=skipped,
                            verification_unavailable=verification_unavailable,
                            **counts, **provider_counts)


async def _delete_linked_crm_leads(user_id: str, lead_ids: list[str]) -> int:
    """Remove CRM lead mirrors for deleted outreach leads; keep independent CRM contacts intact."""
    if not lead_ids:
        return 0
    result = await db.crm_leads.delete_many({
        "user_id": user_id,
        "source": "outreach_campaign",
        "source_lead_id": {"$in": lead_ids},
    })
    return result.deleted_count


@router.post("/{cid}/leads/bulk-delete")
async def bulk_delete_leads(cid: str, req: BulkLeadDelete, user: dict = Depends(current_user)):
    await _get(user, cid)
    lead_filter = {"user_id": user["id"], "campaign_id": cid}
    if not req.delete_all:
        ids = list(dict.fromkeys(req.ids))
        if not ids:
            raise HTTPException(status_code=400, detail="Select at least one lead to delete.")
        lead_filter["id"] = {"$in": ids}

    # Capture exact source IDs before deleting so only their linked CRM mirrors are removed.
    cursor = db.leads.find(lead_filter, {"_id": 0, "id": 1}).batch_size(500)
    deleted_ids = []
    async for row in cursor:
        deleted_ids.append(row["id"])

    result = await db.leads.delete_many(lead_filter)
    crm_deleted = await _delete_linked_crm_leads(user["id"], deleted_ids)
    return {"ok": True, "deleted": result.deleted_count, "crm_deleted": crm_deleted}


@router.delete("/{cid}/leads/{lid}")
async def delete_lead(cid: str, lid: str, user: dict = Depends(current_user)):
    await _get(user, cid)
    lead = await db.leads.find_one(
        {"id": lid, "campaign_id": cid, "user_id": user["id"]},
        {"_id": 0, "id": 1},
    )
    if not lead:
        raise HTTPException(status_code=404, detail="Lead not found")
    res = await db.leads.delete_one({"id": lid, "campaign_id": cid, "user_id": user["id"]})
    if not res.deleted_count:
        raise HTTPException(status_code=404, detail="Lead not found")
    crm_deleted = await _delete_linked_crm_leads(user["id"], [lid])
    return {"ok": True, "crm_deleted": crm_deleted > 0}
