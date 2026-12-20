"""Send actionable hub alarms to Sentry without attaching approval contents or listener logs."""
import json
import logging
import os
import re
import time
import uuid
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


log = logging.getLogger("approvals")
MESSAGES = {
    "answer_delivery_failed": "Approval answer delivery failed",
    "answer_inbox_only": "Approval answer can only be picked up from the agent's inbox",
    "answer_not_typed": "Approval answer has not been typed into the agent's session",
    "registered_session_not_prompted": "Approval answer is waiting for the registered agent session to be prompted",
    "card_unposted": "Approval card never reached Slack",
    "record_read_outage": "Approvals hub cannot read Pod Base",
}


def enabled():
    return bool(os.environ.get("SENTRY_DSN"))


def send(reason, rid=None):
    """Return the accepted event ID, or None to let the caller use its Slack alarm channel.

    Use the envelope endpoint directly so the alarm knows if ingestion failed. The payload is built
    here from fixed messages and a card number; no automatic exception or context capture is done.
    """
    dsn = os.environ.get("SENTRY_DSN")
    if not dsn:
        return None
    try:
        parsed = urlsplit(dsn)
        path, _, project = parsed.path.rstrip("/").rpartition("/")
        if parsed.scheme not in ("http", "https") or not parsed.username or not parsed.hostname or not project.isdigit():
            raise ValueError("invalid Sentry DSN")
        url = f"{parsed.scheme}://{parsed.netloc.rsplit('@', 1)[-1]}{path}/api/{project}/envelope/"
        event_id = uuid.uuid4().hex
        message = MESSAGES[reason]
        tags = {"component": "approvals", "reason": reason}
        if rid is not None:
            if not re.fullmatch(r"[A-Z][A-Z0-9]*-[0-9]+", rid):
                raise ValueError("invalid approval ID")
            tags["approval_id"] = rid
            message = f"{message} ({rid})"
        event = {
            "event_id": event_id,
            "timestamp": time.time(),
            "platform": "python",
            "level": "error",
            "logger": "approvals",
            "environment": os.environ.get("SENTRY_ENVIRONMENT") or "production",
            "logentry": {"formatted": message},
            "tags": tags,
            # Different cards must alert independently; each sustained outage also needs a new issue.
            "fingerprint": ["approvals", reason, rid or event_id],
        }
        body = b"\n".join(json.dumps(part).encode() for part in (
            {"event_id": event_id, "dsn": dsn}, {"type": "event"}, event,
        )) + b"\n"
        request = Request(url, data=body, headers={"Content-Type": "application/x-sentry-envelope"})
        with urlopen(request, timeout=5) as response:
            if not 200 <= response.status < 300:
                log.warning("Sentry rejected approvals alarm (%s): HTTP %d", reason, response.status)
                return None
    except HTTPError as e:
        log.warning("Sentry rejected approvals alarm (%s): HTTP %d", reason, e.code)
        return None
    except Exception as e:
        # Connection and configuration errors may contain the DSN. Keep only their class in the log.
        log.warning("Sentry approvals alarm failed (%s): %s", reason, type(e).__name__)
        return None
    log.info("Sentry accepted approvals alarm (%s, %s), event %s", reason, rid or "record outage", event_id)
    return event_id
