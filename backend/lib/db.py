"""Shared Mongo handle — import `client`/`db` from here (server.py, routers, seed.py)."""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo import ASCENDING, DESCENDING, IndexModel

load_dotenv(Path(__file__).parent.parent / ".env")

mongo_url = os.environ["MONGO_URL"]
client = AsyncIOMotorClient(mongo_url, tz_aware=True)
db = client[os.environ["DB_NAME"]]

logger = logging.getLogger(__name__)

# One entry per collection: every field a route filters, sorts, or dedupes on. Applied by ensure_indexes() at startup.
INDEXES: dict[str, list[IndexModel]] = {
    "users": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("email", ASCENDING)], name="email", unique=True)],
    "api_keys": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("key_hash", ASCENDING)], name="key_hash", unique=True), IndexModel([("user_id", ASCENDING), ("created_at", DESCENDING)], name="user_created")],
    "senders": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("created_at", DESCENDING)], name="user_created"), IndexModel([("user_id", ASCENDING), ("email", ASCENDING)], name="user_email", unique=True)],
    "campaigns": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("created_at", DESCENDING)], name="user_created"), IndexModel([("status", ASCENDING)], name="status")],
    "leads": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("campaign_id", ASCENDING), ("status", ASCENDING), ("next_send_at", ASCENDING)], name="camp_status_next"), IndexModel([("user_id", ASCENDING), ("email", ASCENDING)], name="user_email"), IndexModel([("campaign_id", ASCENDING), ("email", ASCENDING)], name="camp_email", unique=True), IndexModel([("user_id", ASCENDING), ("status", ASCENDING), ("email", ASCENDING)], name="user_status_email"), IndexModel([("campaign_id", ASCENDING), ("status", ASCENDING), ("current_step", ASCENDING), ("next_send_at", ASCENDING)], name="camp_due_queue")],
    "messages": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("campaign_id", ASCENDING), ("sent_at", DESCENDING)], name="camp_sent"), IndexModel([("user_id", ASCENDING), ("sent_at", DESCENDING)], name="user_sent"), IndexModel([("sender_id", ASCENDING), ("sent_at", DESCENDING)], name="sender_sent"), IndexModel([("lead_id", ASCENDING)], name="lead"), IndexModel([("message_id_header", ASCENDING)], name="msgid"), IndexModel([("campaign_id", ASCENDING), ("step_index", ASCENDING), ("variant", ASCENDING)], name="camp_step_variant"), IndexModel([("user_id", ASCENDING), ("to_email", ASCENDING)], name="user_to_email"), IndexModel([("unsub_token", ASCENDING)], name="unsub_token", unique=True, partialFilterExpression={"unsub_token": {"$type": "string"}})],
    "threads": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("last_at", DESCENDING)], name="user_last"), IndexModel([("lead_id", ASCENDING)], name="lead"), IndexModel([("user_id", ASCENDING), ("label", ASCENDING), ("campaign_id", ASCENDING)], name="user_label_campaign")],
    "bounce_suppressions": [IndexModel([("user_id", ASCENDING), ("email", ASCENDING)], name="user_email", unique=True)],
    "bounce_events": [IndexModel([("user_id", ASCENDING), ("event_key", ASCENDING)], name="user_event", unique=True), IndexModel([("user_id", ASCENDING), ("matched_recipients", ASCENDING)], name="user_matched")],
    "dns_checks": [IndexModel([("user_id", ASCENDING), ("domain", ASCENDING)], name="user_domain", unique=True)],
    "integrations": [IndexModel([("user_id", ASCENDING), ("provider", ASCENDING)], name="user_provider", unique=True)],
    "notifications": [IndexModel([("user_id", ASCENDING), ("created_at", DESCENDING)], name="user_created"), IndexModel([("id", ASCENDING)], name="id", unique=True)],
    "unsubscribes": [IndexModel([("user_id", ASCENDING), ("email", ASCENDING)], name="user_email", unique=True)],
    "thread_messages": [IndexModel([("thread_id", ASCENDING), ("at", ASCENDING)], name="thread_at"), IndexModel([("message_id", ASCENDING)], name="msgid")],
    "crm_contacts": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("email", ASCENDING)], name="user_email", unique=True, partialFilterExpression={"email": {"$type": "string"}}), IndexModel([("user_id", ASCENDING), ("updated_at", DESCENDING)], name="user_updated")],
    "crm_companies": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("updated_at", DESCENDING)], name="user_updated")],
    "crm_leads": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("source_lead_id", ASCENDING)], name="user_source_lead", unique=True, partialFilterExpression={"source_lead_id": {"$type": "string"}}), IndexModel([("user_id", ASCENDING), ("stage_id", ASCENDING), ("updated_at", DESCENDING)], name="user_stage_updated")],
    "crm_deals": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("stage_id", ASCENDING), ("updated_at", DESCENDING)], name="user_stage_updated")],
    "crm_tasks": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("due_at", ASCENDING)], name="user_due")],
    "crm_notes": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("updated_at", DESCENDING)], name="user_updated")],
    "crm_activities": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("created_at", DESCENDING)], name="user_created"), IndexModel([("user_id", ASCENDING), ("source_thread_id", ASCENDING), ("source_message_id", ASCENDING)], name="reply_message", unique=True, partialFilterExpression={"source_message_id": {"$type": "string"}})],
    "crm_settings": [IndexModel([("user_id", ASCENDING)], name="user", unique=True)],
    "crm_pipeline_settings": [IndexModel([("user_id", ASCENDING), ("pipeline", ASCENDING)], name="user_pipeline", unique=True)],
    "linkedin_accounts": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("created_at", DESCENDING)], name="user_created")],
    "linkedin_campaigns": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("created_at", DESCENDING)], name="user_created"), IndexModel([("user_id", ASCENDING), ("status", ASCENDING)], name="user_status")],
    "linkedin_enrollments": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("campaign_id", ASCENDING), ("crm_lead_id", ASCENDING)], name="campaign_lead", unique=True)],
    "linkedin_tasks": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("status", ASCENDING), ("due_at", ASCENDING)], name="user_status_due"), IndexModel([("user_id", ASCENDING), ("enrollment_id", ASCENDING)], name="user_enrollment")],
    "seed_inboxes": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("email", ASCENDING)], name="user_email", unique=True)],
    "placement_results": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("sent_at", DESCENDING)], name="user_sent")],
    "linkedin_activities": [IndexModel([("id", ASCENDING)], name="id", unique=True), IndexModel([("user_id", ASCENDING), ("created_at", DESCENDING)], name="user_created")],
}


async def ensure_indexes() -> None:
    for collection, models in INDEXES.items():
        for model in models:  # one at a time so a bad spec skips only itself
            try:
                await db[collection].create_indexes([model])
            except Exception as exc:  # never block boot on an index; the log line names what to fix
                logger.error("ensure_indexes(%s.%s): %s", collection, model.document["name"], exc)
