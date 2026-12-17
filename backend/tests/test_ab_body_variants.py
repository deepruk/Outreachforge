"""Full body A/B variants: test activation, even split, winner lock, stats, schema default."""
from datetime import datetime, timezone

import pytest

from lib import engine
from lib.stats import build_steps, variant_stats
from models.schemas import Step

AT = datetime(2026, 12, 18, tzinfo=timezone.utc)


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = docs or []

    async def count_documents(self, q):
        def match(d):
            for k, v in q.items():
                if isinstance(v, dict) and "$ne" in v:
                    if d.get(k) == v["$ne"]:
                        return False
                elif d.get(k) != v:
                    return False
            return True
        return sum(1 for d in self.docs if match(d))

    async def update_one(self, q, upd, upsert=False):
        for d in self.docs:
            if all(d.get(k) == v for k, v in q.items() if not isinstance(v, dict)):
                # support dotted $set paths like steps.0.ab_winner
                for path, value in (upd.get("$set") or {}).items():
                    parts = path.split(".")
                    node = d
                    for part in parts[:-1]:
                        node = node[int(part)] if part.isdigit() else node[part]
                    node[parts[-1]] = value
                return type("R", (), {"modified_count": 1})()
        return type("R", (), {"modified_count": 0})()


class FakeDB:
    def __init__(self, messages, campaigns):
        self.messages = FakeCollection(messages)
        self.campaigns = FakeCollection(campaigns)


def _msgs(variant, sent, replied):
    return [{"campaign_id": "c1", "step_index": 0, "variant": variant, "lead_id": f"{variant}{i}",
             "replied_at": AT if i < replied else None} for i in range(sent)]


def test_step_body_b_defaults_empty_for_old_campaigns():
    step = Step(id="s1", subject="Hi", body="Body A")
    assert step.body_b == "" and step.subject_b == ""


@pytest.mark.asyncio
async def test_pick_variant_inactive_without_subject_b_or_body_b(monkeypatch):
    monkeypatch.setattr(engine, "db", FakeDB([], [{"id": "c1", "steps": [{}]}]))
    assert await engine.pick_variant({"id": "c1"}, 0, {"subject": "S", "body": "A"}) == "a"
    assert await engine.pick_variant({"id": "c1"}, 0, {"subject_b": "  ", "body_b": " "}) == "a"


@pytest.mark.asyncio
async def test_pick_variant_active_on_body_b_only_even_split(monkeypatch):
    step = {"subject": "S", "body": "Body A", "body_b": "Body B"}
    # no sends yet -> a; then a ahead -> b; tied -> a (even split by sent counts)
    for sent_a, sent_b, expected in ((0, 0, "a"), (1, 0, "b"), (1, 1, "a"), (3, 5, "a")):
        fake = FakeDB(_msgs("a", sent_a, 0) + _msgs("b", sent_b, 0),
                      [{"id": "c1", "steps": [dict(step)]}])
        monkeypatch.setattr(engine, "db", fake)
        assert await engine.pick_variant({"id": "c1"}, 0, dict(step)) == expected


@pytest.mark.asyncio
async def test_pick_variant_active_on_subject_b_only_unchanged(monkeypatch):
    fake = FakeDB(_msgs("a", 2, 0), [{"id": "c1", "steps": [{}]}])
    monkeypatch.setattr(engine, "db", fake)
    assert await engine.pick_variant({"id": "c1"}, 0, {"subject_b": "Alt"}) == "b"


@pytest.mark.asyncio
async def test_winner_locks_for_body_only_test(monkeypatch):
    step = {"subject": "S", "body": "Body A", "body_b": "Body B"}
    fake = FakeDB(_msgs("a", 100, 1) + _msgs("b", 100, 6),
                  [{"id": "c1", "steps": [dict(step)]}])
    monkeypatch.setattr(engine, "db", fake)
    assert await engine.pick_variant({"id": "c1"}, 0, dict(step)) == "b"
    assert fake.campaigns.docs[0]["steps"][0]["ab_winner"] == "b"


def test_variant_stats_body_only_step():
    ms = [{"lead_id": "l1", "step_index": 0, "variant": "a", "replied_at": AT},
          {"lead_id": "l2", "step_index": 0, "variant": "b"}]
    step = {"subject": "Same subject", "body": "Body A text", "body_b": "Body B text"}
    out = variant_stats(ms, step)
    assert out[0]["subject"] == out[1]["subject"] == "Same subject"  # B falls back to Subject A
    assert out[0]["body_preview"] == "Body A text"
    assert out[1]["body_preview"] == "Body B text"
    # build_steps surfaces variants for a body-only test, and not without any B field
    assert len(build_steps(ms, [step])[0]["variants"]) == 2
    assert build_steps(ms, [{"subject": "S", "body": "A"}])[0]["variants"] == []


def test_variant_stats_subject_only_falls_back_to_shared_body():
    out = variant_stats([], {"subject": "A", "subject_b": "B", "body": "Shared body"})
    assert out[1]["subject"] == "B"
    assert out[0]["body_preview"] == out[1]["body_preview"] == "Shared body"
