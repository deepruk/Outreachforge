"""Placement seed tests.

Seeds are addresses the user owns. A test is sent only when the user
explicitly runs one; results are marked manually (inbox/spam/missing)
because external seed mailboxes cannot be read by RohenceFlow. Nothing
here fabricates a result: unmarked tests stay "pending".
"""
from fastapi import APIRouter, Depends, HTTPException

from lib import mailer
from lib.auth import current_user
from lib.db import db
from lib.engine import deliver
from lib.provider import detect_email_providers, sender_provider
from lib.util import new_id, now
from models.schemas import PlacementMarkIn, PlacementRunIn, SeedInboxIn, SeedInboxOut

router = APIRouter(prefix="/placement", tags=["placement"])


def _seed_out(doc: dict) -> SeedInboxOut:
    return SeedInboxOut(**{k: v for k, v in doc.items() if k in SeedInboxOut.model_fields})


@router.get("/seeds", response_model=list[SeedInboxOut])
async def list_seeds(user: dict = Depends(current_user)):
    docs = await db.seed_inboxes.find({"user_id": user["id"]}, {"_id": 0}).sort("created_at", 1).to_list(200)
    return [_seed_out(d) for d in docs]


@router.post("/seeds", response_model=SeedInboxOut)
async def add_seed(body: SeedInboxIn, user: dict = Depends(current_user)):
    email = str(body.email).strip().lower()
    if await db.seed_inboxes.find_one({"user_id": user["id"], "email": email}):
        raise HTTPException(status_code=409, detail="Seed already added")
    provider = (await detect_email_providers([email])).get(email, "unknown")
    doc = {"id": new_id(), "user_id": user["id"], "email": email,
           "label": body.label.strip(), "provider": provider, "created_at": now()}
    await db.seed_inboxes.insert_one(doc)
    return _seed_out(doc)


@router.delete("/seeds/{seed_id}")
async def delete_seed(seed_id: str, user: dict = Depends(current_user)):
    res = await db.seed_inboxes.delete_one({"id": seed_id, "user_id": user["id"]})
    if not res.deleted_count:
        raise HTTPException(status_code=404, detail="Seed not found")
    return {"ok": True}


@router.post("/run")
async def run_placement(body: PlacementRunIn, user: dict = Depends(current_user)):
    """Send one plain-text test from the chosen sender to each seed.

    Only ever runs on an explicit user click. Each send is recorded as a
    pending result for manual inbox/spam marking.
    """
    sender = await db.senders.find_one(
        {"id": body.sender_id, "user_id": user["id"], "status": "active"}, {"_id": 0})
    if not sender:
        raise HTTPException(status_code=400, detail="Choose an active sender inbox")
    query: dict = {"user_id": user["id"]}
    if body.seed_ids:
        query["id"] = {"$in": body.seed_ids}
    seeds = await db.seed_inboxes.find(query, {"_id": 0}).to_list(50)
    if not seeds:
        raise HTTPException(status_code=400, detail="Add at least one seed inbox first")
    run_id = new_id()
    results = []
    for seed in seeds:
        subject = f"Placement check {run_id[:6]}"
        text = ("Hi,\n\nQuick placement check from my inbox — please ignore, "
                "just confirming this lands where it should.\n\nBest,\n"
                f"{sender.get('from_name') or sender['email'].split('@')[0]}")
        html = mailer.build_html(text, new_id(), "", False, False)
        status, error = "pending", ""
        try:
            await deliver(sender, seed["email"], subject, html, text, None,
                          plain_only=True)
        except Exception as exc:  # noqa: BLE001 - recorded, not hidden
            status, error = "missing", f"Send failed: {type(exc).__name__}"
        doc = {
            "id": new_id(), "user_id": user["id"], "run_id": run_id,
            "sender_id": sender["id"], "sender_email": sender["email"],
            "sender_domain": sender["email"].split("@")[-1].lower(),
            "sender_provider": sender_provider(sender),
            "seed_id": seed["id"], "seed_email": seed["email"],
            "seed_provider": seed.get("provider", "unknown"),
            "subject": subject, "result": status, "error": error,
            "sent_at": now(), "marked_at": None,
        }
        await db.placement_results.insert_one(doc)
        results.append({k: v for k, v in doc.items() if k != "user_id"})
    return {"run_id": run_id, "results": results}


@router.get("/results")
async def list_results(limit: int = 100, user: dict = Depends(current_user)):
    rows = await db.placement_results.find(
        {"user_id": user["id"]}, {"_id": 0}).sort("sent_at", -1).to_list(max(1, min(limit, 500)))
    summary: dict[str, dict] = {}
    for row in rows:
        key = f"{row.get('sender_domain', '')} → {row.get('seed_provider', 'unknown')}"
        bucket = summary.setdefault(key, {"inbox": 0, "spam": 0, "missing": 0, "pending": 0})
        bucket[row.get("result", "pending")] = bucket.get(row.get("result", "pending"), 0) + 1
    return {"results": rows, "summary": summary}


@router.patch("/results/{result_id}")
async def mark_result(result_id: str, body: PlacementMarkIn, user: dict = Depends(current_user)):
    res = await db.placement_results.update_one(
        {"id": result_id, "user_id": user["id"]},
        {"$set": {"result": body.result, "marked_at": now() if body.result != "pending" else None}})
    if not res.matched_count:
        raise HTTPException(status_code=404, detail="Result not found")
    return {"ok": True, "result": body.result}
