"""Phase 2 metrics: denominators, unique step replies, variant reply rate."""
from lib.stats import build_steps, totals_from, variant_stats


def msg(lead, step=0, variant="a", **kw):
    return {"lead_id": lead, "step_index": step, "variant": variant, **kw}


def test_totals_denominators_and_positive():
    msgs = [
        msg("l1", opened_at=1, replied_at=1),
        msg("l1", step=1, replied_at=1),  # historical double-mark
        msg("l2", bounced=True),
        msg("l3"),
    ]
    t = totals_from(msgs, leads=10, positive_replied=1)
    assert t["sent"] == 4 and t["contacted"] == 3
    assert t["replied"] == 1  # unique lead
    assert t["reply_rate"] == round(100 / 3, 1)
    assert t["positive_reply_rate"] == round(100 / 3, 1)
    assert t["bounce_rate"] == 25.0  # per sent, not per contacted


def test_step_replies_unique_per_lead():
    steps = [{"subject": "s1"}, {"subject": "s2"}]
    msgs = [msg("l1", replied_at=1), msg("l1", replied_at=1), msg("l2", step=1, replied_at=1)]
    out = build_steps(msgs, steps)
    assert out[0]["replied"] == 1 and out[1]["replied"] == 1


def test_variant_reply_rate():
    ms = [msg("l1", variant="a", replied_at=1), msg("l2", variant="a"),
          msg("l3", variant="b", replied_at=1), msg("l4", variant="b", replied_at=1)]
    out = variant_stats(ms, {"subject": "A", "subject_b": "B"})
    assert out[0]["reply_rate"] == 50.0 and out[1]["reply_rate"] == 100.0


def test_pct_clamped_0_100():
    from lib.util import pct
    assert pct(2330, 2217) == 100.0  # was 105.1
    assert pct(1, 2) == 50.0
    assert pct(5, 0) == 0.0
    assert pct(-1, 10) == 0.0


def test_totals_from_ignores_deleted_leads_for_unique_metrics():
    # 2 current leads, but messages also exist for a deleted lead.
    msgs = [msg("l1", opened_at=1, replied_at=1), msg("l2"),
            msg("deleted", opened_at=1, replied_at=1, unsubscribed=True),
            msg("deleted", step=1, bounced=True)]
    t = totals_from(msgs, leads=2, positive_replied=1, current_lead_ids={"l1", "l2"})
    assert t["contacted"] == 2  # not 3
    assert t["opened"] == 1 and t["replied"] == 1 and t["unsubscribed"] == 0
    assert t["sent"] == 4 and t["bounced"] == 1  # message counts stay historical
    assert t["open_rate"] == 50.0 and t["reply_rate"] == 50.0


def test_campaign_totals_progress_never_over_100_with_deleted_leads(monkeypatch):
    import asyncio

    import lib.stats as stats

    async def agen(rows):
        for r in rows:
            yield r

    class FakeLeads:
        def find(self, *a, **k):
            return agen([{"id": "l1", "campaign_id": "c1"}, {"id": "l2", "campaign_id": "c1"},
                         {"id": "l3", "campaign_id": "c2"}, {"id": "l4", "campaign_id": "c2"}])

    class FakeAgg:
        def __init__(self, rows):
            self.rows = rows

        def aggregate(self, pipeline):
            return agen(self.rows)

    def row(cid, lead, **kw):
        base = {"sent": 1, "followups": 0, "opened": 0, "clicked": 0,
                "replied": 0, "bounced": 0, "unsubscribed": 0}
        return {"_id": {"campaign_id": cid, "lead_id": lead}, **base, **kw}

    fake = type("DB", (), {})()
    fake.leads = FakeLeads()
    # c1: both current leads contacted + 1 deleted lead (old bug: 3/2 = 150%)
    # c2: 1 of 2 current leads contacted
    fake.messages = FakeAgg([
        row("c1", "l1", opened=1, replied=1), row("c1", "l2"),
        row("c1", "deleted", opened=1, replied=1, unsubscribed=1, sent=2, bounced=1),
        row("c2", "l3"),
    ])
    fake.threads = FakeAgg([
        {"_id": {"campaign_id": "c1", "lead_id": "l1"}},
        {"_id": {"campaign_id": "c1", "lead_id": "deleted"}},
    ])
    monkeypatch.setattr(stats, "db", fake)
    out = asyncio.run(stats.campaign_totals("u1", ["c1", "c2"]))
    assert out["c1"]["leads"] == 2 and out["c1"]["contacted"] == 2
    assert out["c1"]["_progress"] == 100.0
    assert out["c1"]["opened"] == 1 and out["c1"]["replied"] == 1
    assert out["c1"]["positive_replied"] == 1 and out["c1"]["unsubscribed"] == 0
    assert out["c1"]["sent"] == 4 and out["c1"]["bounced"] == 1  # historical
    assert out["c2"]["contacted"] == 1 and out["c2"]["_progress"] == 50.0
