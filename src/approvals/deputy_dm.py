"""A draft learning reaches its leader as a direct message from their deputy's own Slack app.

The record queues drafts and keeps the address of each sent message. A learning card that follows a queued draft
takes over that message. Cards for older learnings keep the copy they would always have got. Targets are local to the
hub's workspace and APPROVALS_DEPUTY_SLACK_TOKENS maps them to bot tokens ("" for the workspace approver).
"""
import hashlib
import json
import os
import re
import threading
import uuid
from contextlib import contextmanager
from datetime import timedelta

from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError

from . import cards, config, core, store

_sending_lock = threading.Lock()
_sending_ids = set()
_settled_without_copy = set()
_SEND_TIMEOUT = 10


def _app(token):
    return WebClient(token=token, timeout=_SEND_TIMEOUT)


def _token(target):
    return json.loads(os.environ.get("APPROVALS_DEPUTY_SLACK_TOKENS") or "{}").get(target)


def error_message(exc):
    """Slack replies can contain message blocks. The error code is enough for the delivery log."""
    return exc.response.get("error") if isinstance(exc, SlackApiError) else str(exc)


@contextmanager
def _sending(learning):
    """The draft poll and card redraw can run together, but only one writes to this learning's DM."""
    with _sending_lock:
        ready = learning not in _sending_ids
        if ready:
            _sending_ids.add(learning)
    try:
        yield ready
    finally:
        if ready:
            with _sending_lock:
                _sending_ids.remove(learning)


def _draft_message(draft):
    title, words = draft["title"], draft["says"]
    state = draft["state"]
    label = {"proposed": "One new learning for you", "in use": "Learning in use", "dropped": "Learning dropped"}[state]
    blocks = [cards.md(f"*{label}*"), cards.header(title)]
    body = (title + "\n\n" if len(title) > 150 else "") + (words or "")
    chunk_size = cards.SECTION_LENGTH
    limit = (cards.BLOCKS_MAX - 4) * chunk_size
    for start in range(0, min(len(body), limit), chunk_size):
        blocks.append({"type": "section", "text": cards.plain(body[start:start + chunk_size], chunk_size)})
    settings = config.file_settings()
    url = (settings.get("public_record_url") or settings["record_url"]).rstrip("/")
    link = "Read the full learning in Pod Base" if len(body) > limit else f"Open {draft['id']} in Pod Base"
    blocks.append(cards.ctx(f"<{url}/#/learnings/{draft['id']}|{link}>"))
    if state == "proposed":
        value = f"{draft['id']}|{draft['version']}"
        blocks.append({"type": "actions", "block_id": value, "elements": [
            cards.button("Use it", f"{value}|use", "primary"),
            cards.button("Drop it", f"{value}|drop"),
        ]})
    return blocks, cards.plain(cards.esc(f"{label}: {title}\n{words or ''}"), 4000)["text"]


def _recover_post(web, channel, marker, attempted_at):
    # Only look as far back as this attempt. Include a little room for clocks on different servers.
    oldest = str((attempted_at - timedelta(seconds=10)).timestamp())
    bot = web.auth_test()["bot_id"]
    cursor = None
    while True:
        page = web.conversations_history(channel=channel, oldest=oldest, limit=100, cursor=cursor)
        for message in page["messages"]:
            if message.get("bot_id") == bot and any(b.get("block_id") == marker for b in message.get("blocks", [])):
                return message["ts"]
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            return None


def _channel(web, draft):
    channel = web.conversations_open(users=draft["slack_user"])["channel"]["id"]
    if draft.get("channel") and channel != draft["channel"]:
        raise store.StoreError("the learning's saved DM belongs to a different Slack conversation")
    return channel


def _send_new(record, draft, web, blocks, text, *, card=None, allow_post=True):
    user = draft["slack_user"]
    channel = _channel(web, draft)
    claim = record.learning_dm_receipt(draft, channel, None, card=card)
    if not claim.get("ok"):
        return None
    key = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{record.url}/{draft['id']}/{user}/{channel}"))
    marker = f"learning-dm:{key}"
    blocks = [dict(blocks[0], block_id=marker), *blocks[1:]]
    if not claim.get("claimed"):
        if not claim.get("attempted_at"):
            return None  # the other sender already saved its receipt
        attempted = store.parse(claim["attempted_at"])
        if store.now() < attempted + timedelta(seconds=2 * _SEND_TIMEOUT):
            return None  # the process that claimed the first attempt can still be posting it
        if ts := _recover_post(web, channel, marker, attempted):
            web.chat_update(channel=channel, ts=ts, blocks=blocks, text=text)
            return channel, ts
        if not allow_post:
            if not card:
                record.learning_dm_receipt(draft, channel, None, missing=True)
            return (channel, None)  # Slack confirmed no message before the learning was settled
    if not allow_post:
        return None
    # Recover an ambiguous post from Slack before retrying it.
    web.retry_handlers = []
    ts = web.chat_postMessage(channel=channel, blocks=blocks, text=text, client_msg_id=key,
                              unfurl_links=False, unfurl_media=False)["ts"]
    return channel, ts


def keep_draft(record, draft):
    """Post an outstanding draft or bring the message up to date, including after it is settled."""
    with _sending(draft["id"]) as ready:
        if not ready:
            return
        latest = record.learning_dms(draft["id"])
        if not latest or latest[0].get("card"):
            return
        draft = latest[0]
        target = draft["target"] or ""
        if not draft["slack_user"]:
            raise config.ConfigError("the learning's leader has no Slack user in the record")
        if not (token := _token(target)):
            raise config.ConfigError(f"no deputy Slack app configured for {target or 'the workspace approver'}")
        blocks, text = _draft_message(draft)
        web = _app(token)
        if draft.get("ts"):
            if draft["version"] == draft.get("sent_version"):
                return
            address = (_channel(web, draft), draft["ts"])
            web.chat_update(channel=address[0], ts=address[1], blocks=blocks, text=text)
        else:
            address = _send_new(record, draft, web, blocks, text, allow_post=draft["state"] == "proposed")
        if address and address[1]:
            record.learning_dm_receipt(draft, *address)


def keep(rec):
    """Make the leader's copy match the card: post it while the card waits, redraw it after that."""
    card = rec["versions"][-1]["card"]
    if card["type"] != "learning":
        return
    about = card.get("about") or ""
    if not isinstance(about, str) or not re.fullmatch(r"LN-\d+", about) or not (record := store.record()):
        _keep_card(rec)
        return
    with _sending(about) as ready:
        if ready:
            _keep_card(rec, record, about)


def _keep_card(rec, record=None, learning=None):
    n = len(rec["versions"])
    rid = rec["id"]
    terminal = rec["status"] in store.SETTLED
    settled_key = (rid, n, learning)
    copy = rec.get("deputy_dm")
    may_post = bool(rec.get("thread_ts")) and rec["status"] in ("pending", "question")
    if not copy and not may_post and (not record or settled_key in _settled_without_copy):
        return
    target = copy["target"] if copy else rec.get("target") or ""
    token = _token(target)
    if not token:
        return
    blocks = cards.learning_dm_blocks(rec, core.mode_for(rec) != "final")
    text = cards.card_text(rec, n)
    drawn = hashlib.sha256(json.dumps([blocks, text]).encode()).hexdigest()
    if copy and copy["drawn"] == drawn:
        return
    draft = None
    if not copy and record:
        linked = record.learning_dms(learning)
        if linked and linked[0].get("card") == rid:
            draft = linked[0]
            if (draft["target"] or "") != target or draft["slack_user"] != config.target(target or None)["approver"]:
                raise config.ConfigError("the approval card and draft learning have different Slack recipients")
            if draft["ts"]:
                copy = {"target": target, "channel": draft["channel"], "ts": draft["ts"]}
    if not copy and not may_post and not (draft and draft.get("attempted_at")):
        if terminal:
            _settled_without_copy.add(settled_key)
        return
    web = _app(token)
    if copy:
        if draft:
            _channel(web, draft)
        web.chat_update(channel=copy["channel"], ts=copy["ts"], blocks=blocks, text=text)
    elif draft:
        address = _send_new(record, draft, web, blocks, text, card=rid, allow_post=may_post)
        if not address:
            return
        if not address[1]:
            if terminal:
                _settled_without_copy.add(settled_key)
            return
        record.learning_dm_receipt(draft, *address)
        copy = {"target": target, "channel": address[0], "ts": address[1]}
    else:
        channel = web.conversations_open(users=config.card_target(rec)["approver"])["channel"]["id"]
        ts = web.chat_postMessage(channel=channel, blocks=blocks, text=text, unfurl_links=False,
                                  unfurl_media=False)["ts"]
        copy = {"target": target, "channel": channel, "ts": ts}
    store.update(rid, lambda r: r.__setitem__("deputy_dm", dict(copy, drawn=drawn)))


def tell(copy, user, words):
    """Words only the presser sees, in the copy's direct message."""
    _app(_token(copy["target"])).chat_postEphemeral(channel=copy["channel"], user=user, text=words)
