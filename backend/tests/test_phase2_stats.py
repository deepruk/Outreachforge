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
