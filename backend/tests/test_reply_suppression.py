from datetime import datetime, timedelta, timezone

from lib.engine import classify_reply, reply_suppression_operation


def test_out_of_office_reply_is_classified_for_pause_and_resume():
    assert classify_reply("Automatic reply", "I am out of office until Monday") == "out_of_office"
    # OOO no longer uses the suppression operation (record_reply pauses and
    # resumes instead); the operation below is for genuine replies only.
    query, update = reply_suppression_operation("user-1", "Person@Example.com", datetime.now(timezone.utc))
    assert query == {
        "user_id": "user-1",
        "email": "person@example.com",
        "status": {"$nin": ["bounced", "unsubscribed"]},
    }
    assert update["$set"]["status"] == "replied"
    assert update["$set"]["next_send_at"] is None


def test_all_classified_reply_types_use_the_same_suppression_rule():
    samples = [
        ("Re: interested", "This sounds interesting", "interested"),
        ("Re: no thanks", "Please remove me", "not_interested"),
        ("Re: wrong person", "I'm not the right person", "wrong_person"),
        ("Re: meeting", "Let's meet next Tuesday at 10", "meeting_booked"),
        ("Re: quick question", "Thanks for reaching out", None),
    ]
    for subject, body, expected_label in samples:
        assert classify_reply(subject, body) == expected_label
        # Classified and unclassified replies share exactly the same suppression behavior.
        query, update = reply_suppression_operation("user-1", "person@example.com", datetime.now(timezone.utc))
        assert query["email"] == "person@example.com"
        assert update["$set"]["status"] == "replied"


# --- M5: reply attribution marks only the latest sent message ---

import pytest

from lib import engine


class _Result:
    def __init__(self, modified):
        self.modified_count = modified


class _Cursor:
    def __init__(self, docs):
        self.docs = docs

    def sort(self, key, direction=1):
        self.docs.sort(key=lambda d: d.get(key), reverse=direction < 0)
        return self

    async def to_list(self, n):
        return [dict(d) for d in self.docs[:n]]


class _Messages:
    def __init__(self, docs):
        self.docs = docs

    def find(self, query, projection=None):
        return _Cursor([
            d for d in self.docs
            if d["user_id"] == query["user_id"] and d["lead_id"] == query["lead_id"]
            and d.get("replied_at") is None
        ])

    async def update_one(self, query, update):
        for d in self.docs:
            if d["id"] == query["id"] and d.get("replied_at") is None:
                d.update(update["$set"])
                return _Result(1)
        return _Result(0)


class _DB:
    def __init__(self, docs):
        self.messages = _Messages(docs)


@pytest.mark.asyncio
async def test_reply_marks_only_latest_message(monkeypatch):
    at = datetime.now(timezone.utc)
    docs = [
        {"id": "m1", "user_id": "u1", "lead_id": "l1", "step_index": 0,
         "sent_at": at - timedelta(days=6), "replied_at": None},
        {"id": "m2", "user_id": "u1", "lead_id": "l1", "step_index": 1,
         "sent_at": at - timedelta(days=3), "replied_at": None},
        {"id": "m3", "user_id": "u1", "lead_id": "l1", "step_index": 2,
         "sent_at": at - timedelta(days=1), "replied_at": None},
    ]
    monkeypatch.setattr(engine, "db", _DB(docs))
    assert await engine.mark_latest_message_replied("u1", "l1", at) is True
    assert [d["id"] for d in docs if d["replied_at"] is not None] == ["m3"]
    # A second reply marks the next-latest unreplied message, not all of them.
    assert await engine.mark_latest_message_replied("u1", "l1", at) is True
    assert [d["id"] for d in docs if d["replied_at"] is not None] == ["m2", "m3"]
