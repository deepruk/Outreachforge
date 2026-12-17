"""Activity "Up next" display ordering: due follow-ups before new leads."""
from datetime import datetime, timedelta, timezone

from routers.activity import sort_upcoming

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)


def lead(id_, step, due):
    return {"id": id_, "current_step": step, "next_send_at": due}


def test_due_followups_before_due_new_leads():
    leads = [
        lead("new-oldest", 0, NOW - timedelta(days=3)),
        lead("fu-recent", 1, NOW - timedelta(hours=1)),
        lead("new-recent", 0, NOW - timedelta(hours=2)),
        lead("fu-oldest", 2, NOW - timedelta(days=1)),
    ]
    assert [l["id"] for l in sort_upcoming(leads, NOW)] == [
        "fu-oldest", "fu-recent", "new-oldest", "new-recent",
    ]


def test_due_new_before_future_followup():
    leads = [
        lead("fu-future", 1, NOW + timedelta(days=2)),
        lead("new-due", 0, NOW - timedelta(hours=1)),
        lead("fu-due", 1, NOW - timedelta(hours=1)),
        lead("new-future", 0, NOW + timedelta(days=1)),
    ]
    assert [l["id"] for l in sort_upcoming(leads, NOW)] == [
        "fu-due", "new-due", "fu-future", "new-future",
    ]


def test_limit_and_missing_due_date():
    leads = [lead(f"n{i}", 0, NOW - timedelta(hours=i)) for i in range(15)]
    leads.append({"id": "no-date", "current_step": 1, "next_send_at": None})
    ordered = sort_upcoming(leads, NOW, limit=10)
    assert len(ordered) == 10
    assert "no-date" not in [l["id"] for l in ordered]
