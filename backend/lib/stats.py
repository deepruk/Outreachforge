"""Campaign/analytics aggregation helpers."""
from datetime import timedelta

from lib.db import db
from lib.util import now, pct

PROJ = {"_id": 0, "campaign_id": 1, "step_index": 1, "sent_at": 1, "opened_at": 1, "open_count": 1, "click_count": 1,
        "clicked_at": 1, "replied_at": 1, "bounced": 1, "lead_id": 1, "unsubscribed": 1, "variant": 1}


def totals_from(msgs: list[dict], leads: int, positive_replied: int = 0) -> dict:
    """Rates: open/click/reply/positive per unique contacted lead;
    bounce per email sent (industry denominator)."""
    sent = len(msgs)
    lead_ids = {m["lead_id"] for m in msgs}
    opened = len({m["lead_id"] for m in msgs if m.get("opened_at") or (m.get("open_count") or 0) > 0})
    clicked = len({m["lead_id"] for m in msgs if m.get("clicked_at") or (m.get("click_count") or 0) > 0})
    replied = len({m["lead_id"] for m in msgs if m.get("replied_at")})
    bounced = sum(1 for m in msgs if m.get("bounced"))
    unsubscribed = len({m["lead_id"] for m in msgs if m.get("unsubscribed")})
    contacted = len(lead_ids)
    followups_sent = sum(1 for m in msgs if (m.get("step_index") or 0) > 0)
    return {
        "leads": leads, "contacted": contacted, "sent": sent, "followups_sent": followups_sent, "opened": opened, "clicked": clicked,
        "replied": replied, "positive_replied": positive_replied, "bounced": bounced, "unsubscribed": unsubscribed,
        "open_rate": pct(opened, contacted), "click_rate": pct(clicked, contacted),
        "reply_rate": pct(replied, contacted), "positive_reply_rate": pct(positive_replied, contacted),
        "bounce_rate": pct(bounced, sent),
    }


async def campaign_totals(user_id: str, campaign_ids: list[str], since=None) -> dict[str, dict]:
    """Per-campaign totals via Mongo aggregation (no 200k-row load).

    Two-stage group: first per (campaign, lead) for unique-lead metrics,
    then per campaign. Positive replies come from thread labels.
    """
    match: dict = {"user_id": user_id, "campaign_id": {"$in": campaign_ids}}
    if since is not None:
        match["sent_at"] = {"$gte": since}
    agg: dict[str, dict] = {}
    async for row in db.messages.aggregate([
        {"$match": match},
        {"$group": {
            "_id": {"campaign_id": "$campaign_id", "lead_id": "$lead_id"},
            "sent": {"$sum": 1},
            "followups": {"$sum": {"$cond": [{"$gt": ["$step_index", 0]}, 1, 0]}},
            "opened": {"$max": {"$cond": [{"$or": [
                {"$ne": [{"$ifNull": ["$opened_at", None]}, None]},
                {"$gt": [{"$ifNull": ["$open_count", 0]}, 0]}]}, 1, 0]}},
            "clicked": {"$max": {"$cond": [{"$or": [
                {"$ne": [{"$ifNull": ["$clicked_at", None]}, None]},
                {"$gt": [{"$ifNull": ["$click_count", 0]}, 0]}]}, 1, 0]}},
            "replied": {"$max": {"$cond": [{"$ne": [{"$ifNull": ["$replied_at", None]}, None]}, 1, 0]}},
            "bounced": {"$sum": {"$cond": [{"$eq": ["$bounced", True]}, 1, 0]}},
            "unsubscribed": {"$max": {"$cond": [{"$eq": ["$unsubscribed", True]}, 1, 0]}},
        }},
        {"$group": {
            "_id": "$_id.campaign_id",
            "contacted": {"$sum": 1}, "sent": {"$sum": "$sent"},
            "followups_sent": {"$sum": "$followups"}, "opened": {"$sum": "$opened"},
            "clicked": {"$sum": "$clicked"}, "replied": {"$sum": "$replied"},
            "bounced": {"$sum": "$bounced"}, "unsubscribed": {"$sum": "$unsubscribed"},
        }},
    ]):
        agg[row["_id"]] = row
    positive: dict[str, int] = {}
    async for row in db.threads.aggregate([
        {"$match": {"user_id": user_id, "campaign_id": {"$in": campaign_ids},
                    "label": {"$in": ["interested", "meeting_booked"]}}},
        {"$group": {"_id": {"campaign_id": "$campaign_id", "lead_id": "$lead_id"}}},
        {"$group": {"_id": "$_id.campaign_id", "n": {"$sum": 1}}},
    ]):
        positive[row["_id"]] = row["n"]
    lead_counts: dict[str, int] = {}
    async for row in db.leads.aggregate([
        {"$match": {"user_id": user_id, "campaign_id": {"$in": campaign_ids}}},
        {"$group": {"_id": "$campaign_id", "n": {"$sum": 1}}},
    ]):
        lead_counts[row["_id"]] = row["n"]
    out = {}
    for cid in campaign_ids:
        row = agg.get(cid, {})
        contacted = row.get("contacted", 0)
        sent = row.get("sent", 0)
        pos = positive.get(cid, 0)
        total_leads = lead_counts.get(cid, 0)
        out[cid] = {
            "leads": total_leads, "contacted": contacted, "sent": sent,
            "followups_sent": row.get("followups_sent", 0),
            "opened": row.get("opened", 0), "clicked": row.get("clicked", 0),
            "replied": row.get("replied", 0), "positive_replied": pos,
            "bounced": row.get("bounced", 0), "unsubscribed": row.get("unsubscribed", 0),
            "open_rate": pct(row.get("opened", 0), contacted),
            "click_rate": pct(row.get("clicked", 0), contacted),
            "reply_rate": pct(row.get("replied", 0), contacted),
            "positive_reply_rate": pct(pos, contacted),
            "bounce_rate": pct(row.get("bounced", 0), sent),
            # Progress = share of leads contacted at least once.
            "_progress": pct(contacted, total_leads),
        }
    return out


def build_series(msgs: list[dict], days: int) -> list[dict]:
    today = now().date()
    keys = [(today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1)]
    series = {k: {"date": k, "sent": 0, "opened": 0, "clicked": 0, "replied": 0} for k in keys}
    for m in msgs:
        for field, key in (("sent_at", "sent"), ("opened_at", "opened"), ("clicked_at", "clicked"), ("replied_at", "replied")):
            dt = m.get(field)
            if dt:
                k = dt.date().isoformat()
                if k in series:
                    series[k][key] += 1
    return list(series.values())


def build_steps(msgs: list[dict], steps: list[dict]) -> list[dict]:
    out = []
    for i, st in enumerate(steps):
        ms = [m for m in msgs if m.get("step_index") == i]
        out.append({
            "step": i + 1, "subject": st.get("subject") or f"Follow-up {i}",
            "sent": len(ms), "opened": sum(1 for m in ms if m.get("opened_at") or (m.get("open_count") or 0) > 0),
            "clicked": sum(1 for m in ms if m.get("clicked_at") or (m.get("click_count") or 0) > 0),
            "replied": len({m["lead_id"] for m in ms if m.get("replied_at")}),
            "ab_winner": st.get("ab_winner"),
            "variants": variant_stats(ms, st) if (st.get("subject_b") or "").strip() or (st.get("body_b") or "").strip() else [],
        })
    return out


def variant_stats(ms: list[dict], st: dict) -> list[dict]:
    out = []
    for v, subj, body in (("a", st.get("subject") or "", st.get("body") or ""),
                          ("b", st.get("subject_b") or st.get("subject") or "",
                           st.get("body_b") if (st.get("body_b") or "").strip() else st.get("body") or "")):
        vm = [m for m in ms if (m.get("variant") or "a") == v]
        opened = sum(1 for m in vm if m.get("opened_at") or (m.get("open_count") or 0) > 0)
        replied = len({m["lead_id"] for m in vm if m.get("replied_at")})
        preview = " ".join((body or "").split())[:120]
        out.append({"variant": v, "subject": subj, "body_preview": preview, "sent": len(vm), "opened": opened,
                    "open_rate": pct(opened, len(vm)), "replied": replied,
                    "reply_rate": pct(replied, len(vm))})
    return out
