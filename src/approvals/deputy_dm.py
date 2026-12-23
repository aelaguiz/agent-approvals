"""A card of type `learning` also reaches its leader as a direct message from their deputy's own Slack app.

The hub posts the copy once the card is in Slack and redraws it when what it shows changes, whoever changed the card:
the machine that filed or revised it has no deputy's token, so it can't draw the copy itself. The tokens are one
environment variable, APPROVALS_DEPUTY_SLACK_TOKENS, a JSON object from a card's target ("" for the workspace
approver) to that leader's deputy's bot token. With no token for a target there is no copy. A press on the copy
reaches the record through the deputy's app, as a press on the card does.
"""
import hashlib
import json
import os

from slack_sdk import WebClient

from . import cards, config, core, store


def _app(token):
    return WebClient(token=token, timeout=10)


def _token(target):
    return json.loads(os.environ.get("APPROVALS_DEPUTY_SLACK_TOKENS") or "{}").get(target)


def keep(rec):
    """Make the leader's copy match the card: post it while the card waits, redraw it after that."""
    n = len(rec["versions"])
    if rec["versions"][-1]["card"]["type"] != "learning" or not rec.get("thread_ts"):
        return
    copy = rec.get("deputy_dm")
    if not copy and rec["status"] not in ("pending", "question"):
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
    web = _app(token)
    if copy:
        web.chat_update(channel=copy["channel"], ts=copy["ts"], blocks=blocks, text=text)
    else:
        channel = web.conversations_open(users=config.card_target(rec)["approver"])["channel"]["id"]
        ts = web.chat_postMessage(channel=channel, blocks=blocks, text=text, unfurl_links=False,
                                  unfurl_media=False)["ts"]
        copy = {"target": target, "channel": channel, "ts": ts}
    store.update(rec["id"], lambda r: r.__setitem__("deputy_dm", dict(copy, drawn=drawn)))


def tell(copy, user, words):
    """Words only the presser sees, in the copy's direct message."""
    _app(_token(copy["target"])).chat_postEphemeral(channel=copy["channel"], user=user, text=words)
