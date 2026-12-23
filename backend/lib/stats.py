"""Campaign/analytics aggregation helpers."""
from datetime import timedelta

from lib.db import db
from lib.util import now, pct

PROJ = {"_id": 0, "campaign_id": 1, "step_index": 1, "sent_at": 1, "opened_at": 1, "open_count": 1, "click_count": 1,
        "clicked_at": 1, "replied_at": 1, "bounced": 1, "lead_id": 1, "unsubscribed": 1, "variant": 1}


def totals_from(msgs: list[dict], leads: int, positive_replied: int = 0,
                current_lead_ids: set | None = None) -> dict:
    """Rates: open/click/reply/positive per unique contacted lead;
    bounce per email sent (industry denominator).

    Unique-lead metrics (contacted/opened/clicked/replied/unsubscribed)
    count only leads still present when current_lead_ids is given, so
    messages left behind by deleted/removed leads cannot push contacted
    (or any rate) past the current lead count. Message-count metrics
    (sent/followups/bounced) stay historical."""
    sent = len(msgs)
    if current_lead_ids is not None:
        uniq = [m for m in msgs if m["lead_id"] in current_lead_ids]
    else:
        uniq = msgs
    lead_ids = {m["lead_id"] for m in uniq}
    opened = len({m["lead_id"] for m in uniq if m.get("opened_at") or (m.get("open_count") or 0) > 0})
    clicked = len({m["lead_id"] for m in uniq if m.get("clicked_at") or (m.get("click_count") or 0) > 0})
    replied = len({m["lead_id"] for m in uniq if m.get("replied_at")})
    bounced = sum(1 for m in msgs if m.get("bounced"))
    unsubscribed = len({m["lead_id"] for m in uniq if m.get("unsubscribed")})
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

    Messages are grouped per (campaign, lead) in Mongo, then rolled up in
    Python. Unique-lead metrics (contacted/opened/clicked/replied/
    unsubscribed/positive) count only leads still in the campaign, so
    messages left behind by deleted/removed leads cannot push progress
    past 100%. Message-count metrics (sent/followups/bounced) stay
    historical. Per-lead rows are bounded by lead count (~13K worst case).
    """
    match: dict = {"user_id": user_id, "campaign_id": {"$in": campaign_ids}}
    if since is not None:
        match["sent_at"] = {"$gte": since}
    # Current lead ids per campaign (also gives total_leads).
    current: dict[str, set] = {cid: set() for cid in campaign_ids}
    async for row in db.leads.find(
            {"user_id": user_id, "campaign_id": {"$in": campaign_ids}},
            {"_id": 0, "id": 1, "campaign_id": 1}):
        if row.get("campaign_id") in current and row.get("id"):
            current[row["campaign_id"]].add(row["id"])
    agg: dict[str, dict] = {cid: {"contacted": 0, "sent": 0, "followups_sent": 0,
                                   "opened": 0, "clicked": 0, "replied": 0,
                                   "bounced": 0, "unsubscribed": 0}
                            for cid in campaign_ids}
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
    ]):
        cid = row["_id"]["campaign_id"]
        if cid not in agg:
            continue
        a = agg[cid]
        a["sent"] += row.get("sent", 0)
        a["followups_sent"] += row.get("followups", 0)
        a["bounced"] += row.get("bounced", 0)
        if row["_id"].get("lead_id") in current[cid]:  # still in campaign
            a["contacted"] += 1
            a["opened"] += row.get("opened", 0)
            a["clicked"] += row.get("clicked", 0)
            a["replied"] += row.get("replied", 0)
            a["unsubscribed"] += row.get("unsubscribed", 0)
    positive: dict[str, int] = {cid: 0 for cid in campaign_ids}
    async for row in db.threads.aggregate([
        {"$match": {"user_id": user_id, "campaign_id": {"$in": campaign_ids},
                    "label": {"$in": ["interested", "meeting_booked"]}}},
        {"$group": {"_id": {"campaign_id": "$campaign_id", "lead_id": "$lead_id"}}},
    ]):
        cid = row["_id"]["campaign_id"]
        if cid in positive and row["_id"].get("lead_id") in current[cid]:
            positive[cid] += 1
    out = {}
    for cid in campaign_ids:
        row = agg[cid]
        contacted = row["contacted"]
        sent = row["sent"]
        pos = positive[cid]
        total_leads = len(current[cid])
        out[cid] = {
            "leads": total_leads, "contacted": contacted, "sent": sent,
            "followups_sent": row["followups_sent"],
            "opened": row["opened"], "clicked": row["clicked"],
            "replied": row["replied"], "positive_replied": pos,
            "bounced": row["bounced"], "unsubscribed": row["unsubscribed"],
            "open_rate": pct(row["opened"], contacted),
            "click_rate": pct(row["clicked"], contacted),
            "reply_rate": pct(row["replied"], contacted),
            "positive_reply_rate": pct(pos, contacted),
            "bounce_rate": pct(row["bounced"], sent),
            # Progress = share of current leads contacted at least once (0-100).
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
