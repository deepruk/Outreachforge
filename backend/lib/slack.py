"""Slack incoming-webhook notifications for hot inbound replies."""
import asyncio
import logging
import os
from datetime import datetime
from typing import Any

import httpx

log = logging.getLogger(__name__)


def slack_is_configured() -> bool:
    return bool(os.environ.get("SLACK_WEBHOOK_URL", "").strip())


def _frontend_url() -> str:
    return (
        os.environ.get("FRONTEND_URL")
        or os.environ.get("GOOGLE_OAUTH_FRONTEND_URL")
        or "https://outreachforge-1.onrender.com"
    ).rstrip("/")


async def _post(payload: dict[str, Any]) -> tuple[bool, str]:
    webhook = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    if not webhook:
        return False, "Slack webhook is not configured on the backend."
    timeout = httpx.Timeout(10.0, connect=5.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        for attempt in range(3):
            try:
                response = await client.post(webhook, json=payload)
                if response.status_code == 200 and response.text.strip() == "ok":
                    return True, "Slack test message sent successfully."
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < 2:
                        retry_after = response.headers.get("Retry-After")
                        delay = min(float(retry_after), 5.0) if retry_after else (attempt + 1)
                        await asyncio.sleep(max(delay, 0.5))
                        continue
                log.warning("Slack webhook returned HTTP %s", response.status_code)
                return False, f"Slack rejected the notification (HTTP {response.status_code})."
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                if attempt < 2:
                    await asyncio.sleep(attempt + 1)
                    continue
                log.warning("Slack webhook delivery failed after retries: %s", type(exc).__name__)
                return False, "Slack could not be reached after 3 attempts."
            except Exception as exc:  # noqa: BLE001
                log.warning("Unexpected Slack webhook error: %s", type(exc).__name__)
                return False, "Slack notification failed unexpectedly."
    return False, "Slack notification failed."


async def send_slack_test_message() -> tuple[bool, str]:
    return await _post({"text": "✅ Rohence Flow Slack connection is working. Interested-lead notifications are ready."})


async def send_hot_reply_notification(
    *, label: str, thread_id: str, contact_name: str, contact_email: str,
    company: str, campaign_name: str, subject: str, body: str, received_at: datetime,
) -> None:
    """Best-effort alert for interested and meeting-booked replies; never fail inbox sync."""
    title = "🎉 New interested lead" if label == "interested" else "📅 Meeting booked / scheduled"
    thread_url = f"{_frontend_url()}/inbox?t={thread_id}"
    timestamp = received_at.isoformat() if hasattr(received_at, "isoformat") else str(received_at)
    clean_body = " ".join((body or "").split())[:1200] or "(No reply text)"
    payload = {
        "text": f"{title}: {contact_name} ({contact_email})",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": title}},
            {"type": "section", "fields": [
                {"type": "mrkdwn", "text": f"*Contact*\n{contact_name}"},
                {"type": "mrkdwn", "text": f"*Email*\n{contact_email}"},
                {"type": "mrkdwn", "text": f"*Company*\n{company or '—'}"},
                {"type": "mrkdwn", "text": f"*Campaign*\n{campaign_name or '—'}"},
            ]},
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*Subject:* {subject or '(no subject)'}\n>*Reply:* {clean_body}"}},
            {"type": "context", "elements": [{"type": "mrkdwn", "text": f"Received: {timestamp}"}]},
            {"type": "actions", "elements": [{"type": "button", "text": {"type": "plain_text", "text": "Open in Rohence Flow"}, "url": thread_url, "action_id": "open_rohence_thread"}]},
        ],
    }
    try:
        ok, message = await _post(payload)
        if not ok:
            log.warning("Slack hot-reply notification was not delivered: %s", message)
    except Exception as exc:  # noqa: BLE001
        log.warning("Slack hot-reply notification failed safely: %s", type(exc).__name__)
