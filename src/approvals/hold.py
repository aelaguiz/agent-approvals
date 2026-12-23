"""A new card stays out of the approver's sight until his deputy has left it for him.

Every card used to go in his channel as it was filed, and the deputy read it afterwards. On December 22, 2026 the deputy
had settled 36 of that morning's 70 cards without him, and he had already been pinged for all 70. Where the hub's
settings give `hold_minutes`, the hub marks a new card `held` as it is made: nothing is posted, and the pod dashboard
leaves it off his waiting list. What its thread will need is uploaded privately and kept as `parked`.

The hub lets the card go when the deputy leaves it for him, when a person answers it from the dashboard, or when
`hold_minutes` have passed with no call, so a deputy that is away never hides one. It then has a `to_post`, and the hub
posts the whole card. A card the deputy approves or sends back keeps `held`, and is never posted.
"""
import logging
import tempfile
from datetime import timedelta
from pathlib import Path

from slack_sdk.errors import SlackApiError

from . import cards, config, core, slackapi, store

log = logging.getLogger("approvals")


def _until(minutes, deadline):
    """Never past half the time the card has, so one that closes soon still reaches him with time to answer."""
    now = store.now()
    return store.iso(min(now + timedelta(minutes=minutes), now + (store.parse(deadline) - now) / 2))


def start(rec):
    """Hold a card about to be made. The deputy's own card goes straight to its approver, and so does one a named
    approver asked for: in the Slack conversation it comes out of, or as its agent says (`--they-asked`)."""
    they_asked = rec.pop("they_asked", False)
    for key in ("held", "deputy_reads"):
        rec.pop(key, None)   # the hub's to set, whatever a command sent
    if not rec.pop("hub_posts", False):
        return   # an older command posts the card itself
    minutes = config.file_settings()["hold_minutes"]
    named, thread = rec.get("target") is not None, rec.get("thread")
    asked = named and (they_asked or thread and thread.get("approver") is not False)   # False: the message was somebody else's
    d = store.deputy() if minutes and not asked else None
    if d and not core.deputy_asked(d, rec):
        if named:
            rec["deputy_reads"] = True
        rec["held"] = {"minutes": minutes, "until": _until(minutes, rec["deadline"])}


def restart(rec):
    """A new version of a card still held gets a wait of its own."""
    if held := rec.get("held"):
        held["until"] = _until(held["minutes"], rec["deadline"])


def unposted(rec):
    """Held, or let go and about to be posted: the hub posts it, never the agent's command."""
    return not rec.get("thread_ts") and bool(rec.get("held") or rec.get("to_post"))


def due(rec):
    """Why a held card goes to the approver now, or None."""
    if not rec.get("held"):
        return None
    if rec.get("thread_ts"):
        return "already in Slack"   # an agent's command from before holds posted it itself
    if rec.get("reopened"):
        return None
    n = len(rec["versions"])
    if rec["status"] in ("pending", "question"):
        if cards.call_on(rec, n) or cards.also_on(rec, n):
            return "left for the approver"
        if store.parse(rec["held"]["until"]) <= store.now():
            return "no call in time"
    if rec["status"] in ("pending", "question", "revising") and core._answered_on(rec, n):
        return "answered from the pod dashboard"
    return None


def let_go(rec, reason=None):
    """End the hold inside store.update(). Without a reason, only when one is due."""
    reason = reason or due(rec)
    if not rec.get("held") or not reason:
        return None
    held = rec.pop("held")
    if not rec.get("thread_ts"):
        rec["to_post"] = {"at": store.iso(), "reason": reason, "held": held}
    return reason


def park_post(rec, blocks, text, event, *, broadcast=False):
    """A line for the thread of a card that has none yet; event: its place in the record's events."""
    rec.setdefault("parked", {}).setdefault("posts", []).append(
        {"blocks": blocks, "text": text, "event": event, "broadcast": broadcast, "as": slackapi.POST_AS})


def park(rec, pictures, evidence):
    """The newest version's pictures and evidence replace an earlier one's; lines people wrote stay."""
    posts = (rec.get("parked") or {}).get("posts") or []
    rec["parked"] = {"version": len(rec["versions"]), "pictures": pictures, "evidence": evidence, "posts": posts}


def take_back(rec):
    """A card withdrawn after it was let go and before it was posted stays off his channel."""
    if rec["status"] == "withdrawn" and rec.get("to_post") and not rec.get("thread_ts"):
        rec["held"] = rec.pop("to_post")["held"]
        return True
    return False


def ready(rec):
    """Something the hub still has to post."""
    return bool(rec.get("to_post") or rec.get("parked") and rec.get("thread_ts"))


def _already_posted(rec):
    """The card's post, made by a pass that stopped before saving it."""
    oldest = f"{store.parse(rec['created']).timestamp() - 5:.6f}"
    return next((m["ts"] for m in slackapi.history(oldest, **config.channel_args(rec))
                 if cards.is_post_of(rec, m)), None)


def send_back(rec, n, reason):
    """Slack won't take version n as it is, so its agent gets Slack's reason and the hub stops trying that version.
    A newer version saved meanwhile is still posted."""
    if len(rec["versions"]) != n or rec.get("thread_ts") or not rec.get("to_post"):
        return
    rec["held"] = rec.pop("to_post")["held"]
    text = f"{core.head(rec)} Slack refused this card, so {core.who(rec)} never saw it there. Slack's reason: {reason}."
    if rec["status"] in ("pending", "question", "revising"):
        core.end_sleep(rec)
        rec["status"] = "bounced"
        rec["open_question"] = None
        store.event(rec, "bounced", version=n, by="Slack", why=reason)
        text += f" Fix what it names and resubmit with `approvals revise {rec['id']} <card.json>`."
    else:
        text += " The answer already on it stands."
    core.enqueue(rec, "bounced", text)


def _post_root(rec):
    rid, n = rec["id"], len(rec["versions"])
    ts = _already_posted(rec)
    if not ts:
        if store.update(rid, take_back):
            return
        blocks = cards.mark_post(rec, cards.card_blocks(rec, n, core.mode_for(rec)))
        send = lambda: slackapi.post(blocks, cards.card_text(rec, n), sender=rec.get("as"), once=True, **config.channel_args(rec))
        try:
            try:
                ts = send()
            except SlackApiError as e:
                pictures = slackapi.picture_ids(blocks)
                if not pictures or not slackapi.card_refusal(e) or not slackapi.pictures_ready(pictures):
                    raise
                pictures = None
                ts = send()   # the last picture may have become ready just after that try
        except SlackApiError as e:
            reason = slackapi.card_refusal(e)
            if not reason or pictures:   # a picture Slack is still processing is refused as invalid_blocks too
                raise
            store.update(rid, lambda r: send_back(r, n, reason))
            log.warning("%s v%d was refused by Slack and went back to its agent: %s", rid, n, reason)
            return
    try:
        link = slackapi.permalink(ts, **config.channel_args(rec))
    except Exception:
        link = slackapi.message_url(ts, **config.channel_args(rec))

    def save(r):
        r.pop("to_post", None)
        r["thread_ts"] = r["last_seen"] = ts
        r["link"] = link
        r["versions"][n - 1]["ts"] = ts
        r["card_dirty"] = True   # what changed while it was being posted
        return r
    rec = store.update(rid, save)
    log.info("%s posted for %s", rid, core.who(rec))
    source = rec.get("thread") or {}
    if source.get("readable"):
        try:
            small = slackapi.post(cards.small_blocks(rec), cards.card_text(rec, n), thread_ts=source["root_ts"],
                                  channel_id=source["channel"], sender=rec.get("as"))
            store.update(rid, lambda r: r["thread"].__setitem__("small_ts", small))
        except Exception as e:
            log.warning("%s could not be shown in the conversation it came from: %s", rid, e)


def _share(rec, folder):
    """Post what was parked, each piece taken off the card once it is in the thread."""
    rid, thread, args = rec["id"], rec["thread_ts"], config.channel_args(rec)
    parked = rec["parked"]
    n = parked.get("version")
    if n == len(rec["versions"]):
        if pictures := parked.get("pictures"):
            card = rec["versions"][n - 1]["card"]
            paths = [(slackapi.download(file_id, folder, f"{i}-{key.replace(':', '-')}"), card["title"])
                     for i, (key, file_id) in enumerate(pictures)]
            what = "The pictures on this card" if n == 1 else f"The pictures on {cards.version_label(n)}"
            size = 10 if card.get("meta_audit") else len(paths)
            refs = []
            for start_at in range(0, len(paths), size):
                refs += slackapi.upload_pictures_to_thread(paths[start_at:start_at + size], thread, f"🖼 {what}, full size.", **args)

            def shown(r):
                r["versions"][n - 1]["files"] = {key: ref for (key, _), ref in zip(pictures, refs)}
                r["card_dirty"] = True
                r["parked"]["pictures"] = []
            store.update(rid, shown)
        for item in parked.get("evidence") or []:
            if "file" in item:
                path = slackapi.download(item["file"], folder, Path(item["name"]).stem)
                slackapi.upload_to_thread(path, thread, item["title"], item.get("comment"), **args)
            else:
                slackapi.note(thread, item["text"], sender=rec.get("as"), **args)
            store.update(rid, lambda r: r["parked"]["evidence"].pop(0))
    for line in parked.get("posts") or []:
        ts = slackapi.post(line["blocks"], line["text"], thread_ts=thread, broadcast=line["broadcast"],
                           sender=line.get("as"), **args)

        def posted(r):
            r["parked"]["posts"].pop(0)
            if line["event"] is not None:
                event = r["events"][line["event"]]
                event["ts"] = ts
                if event["kind"] == "question" and r.get("open_question"):
                    r["open_question"]["ts"] = ts
        store.update(rid, posted)

    def finish(r):
        if r["parked"].get("version") == n and not r["parked"].get("posts"):   # nothing came while this was posting
            r.pop("parked")
    store.update(rid, finish)


def publish(rid):
    """Post a card the hub let go: the card first, then its pictures, evidence and what was said on it."""
    rec = store.load(rid)
    if rec.get("to_post"):
        _post_root(rec)
        rec = store.load(rid)
    if rec.get("parked") and rec.get("thread_ts"):
        with tempfile.TemporaryDirectory(prefix="approvals-") as folder:
            _share(rec, folder)
