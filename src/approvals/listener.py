"""`approvals listen`: Slack buttons over Socket Mode, thread replies, deadlines, and delivery to agents.

On the workspace's hub it does all of that, delivers to the sessions on its own machine, and serves the records
to the other machines. On every other machine it only delivers to the sessions there.

A hub that keeps its cards in the pod dashboard's record doesn't connect to Slack. Slack sends every press and pop-up
answer to the record, which takes it (or refuses it in the presser's thread) before Slack is answered and opens each
pop-up from the ones kept with the card's version. The hub hears each change from the record's stream: it carries out
every answer taken and not carried out, in the order taken on each card, with the same press code a Slack press runs here, and the
write that does names the answer, so the record marks it carried out once. On start it carries out whatever was taken
while it was stopped. Its own deadlines and hand-backs, the deputy's calls and answers an agent records are answers
the record takes too.
"""
import collections
import logging
import logging.handlers
import os
import queue
import re
import ssl
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from slack_sdk.socket_mode import SocketModeClient
from slack_sdk.socket_mode.response import SocketModeResponse

from . import cards, config, core, digest, groups, pods, policy_training, router, slackapi, store, transcripts
from . import reach as reach_of
from .record_outage import RecordOutage

log = logging.getLogger("approvals")

_TLS = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
PROCESS = uuid.uuid4().hex   # this run of the hub, in the marks it leaves on comments it is posting


class Unsettled(Exception):
    """An answer this pass leaves waiting: another pass is carrying it out or got to it first, or whether its post went
    is not known yet. A later pass, or the one that got there, settles it."""


def clear_tls_errors():
    """Empty this thread's OpenSSL error queue.

    When a TLS write fails with a system error such as a broken pipe, Python's ssl module raises it but leaves it
    queued on the thread, and it doesn't clear the queue before reading. On that thread, every later read that has
    to wait for data then fails with the same broken pipe, on any connection. Python clears the queue whenever it
    makes a TLS object, so making a throwaway one empties it.
    """
    _TLS.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="slack.com")


class SlackConnection(SocketModeClient):
    """Slack's built-in Socket Mode client, with each connection read from a clean TLS error queue.

    The client opens connections on one thread and reads all of them on another, answering Slack's pings as it
    reads. On November 8, 2026 a ping went to a connection that had already died, and from then on every new
    connection failed on its first read: the hub reconnected every 5 seconds for 42 minutes and heard no button
    presses until the service restarted.
    """

    def _run_current_session(self):
        clear_tls_errors()
        super()._run_current_session()

WATCH_DAYS = 14          # threads stay watched this long after their last activity
POLL_BUDGET_PER_MIN = 40
DM_POLL_SECONDS = 15
FAILURE_NOTE_AFTER = 3
UNPOSTED_ALARM_MINUTES = 10   # a card saved this long ago and still not in Slack is alarmed
ACK_MINUTES = 10         # a delivered answer the agent hasn't acknowledged by then gets a warning in the thread
FETCH_SECONDS = 5        # how often a machine other than the hub asks it for answers to deliver
WAITING = "hourglass_flowing_sand"   # ⏳ an older build put on a card while it held a decision; cleared where still shown
HAND_WARNING_BATCH = timedelta(minutes=5)
STRAY_SECONDS = 60       # how often a machine looks for answers whose session turned up on it
QUIET = 60               # reconnect when Slack hasn't answered a ping for this long
HELLO = 30               # reconnect when a new connection hasn't heard Slack's hello, which comes within a second or two
CARRY_WORKERS = 4        # cards can make progress independently without flooding the record
REDRAW_WORKERS = 4       # the sweep can redraw other cards while one Slack edit is stalled
CARRY_RETRY_SECONDS = 3  # leave a failed answer in the record and give that card time to recover
CARRY_RECORD_TIMEOUT = 8


def is_approver(msg, rec, *, allow_workspace_team=True):
    """Replies from someone who can answer count, along with a stand-in's "[test reply]" posts on TEST cards."""
    if core.can_answer(rec, msg.get("user"), allow_workspace_team=allow_workspace_team) and not msg.get("bot_id"):
        return True
    tester = config.test_approver()
    return (bool(tester) and bool(rec.get("test")) and msg.get("user") == tester
            and (msg.get("text") or "").startswith("[test reply]"))


def is_ask(msg, target=None):
    """The approver posting in the channel itself, not in a card's thread, asks for a fresh list. The channel is
    only cards, so any such post means it; in a test run, the stand-in's "[test reply]" posts count."""
    return (msg.get("thread_ts") in (None, msg.get("ts")) and not msg.get("subtype")
            and is_approver(msg, {"test": config.is_test_run(), "target": target}, allow_workspace_team=False))


def reply_text(msg):
    t = msg.get("text") or ""
    return t[len("[test reply]"):].strip() if t.startswith("[test reply]") else t



def slack_refusal(rid, e):
    """A failed post's refusal, in Slack's own error where it gave one."""
    resp = getattr(e, "response", None) or {}
    meta = resp.get("response_metadata") if hasattr(resp, "get") else None
    detail = resp.get("errors") if hasattr(resp, "get") else None
    if meta or detail:
        log.warning("%s: Slack rejected comment post (error=%s, errors=%s, meta=%s)", rid, resp.get("error"), detail, meta)
    return (resp.get("error") if hasattr(resp, "get") else None) or str(e)


def sections(text, most=2900):
    """Words in pieces Slack takes as one section each, split between lines; a line longer than that, within it."""
    parts, part = [], ""
    for line in text.split("\n"):
        while len(line) > most:
            if part:
                parts.append(part)
                part = ""
            parts.append(line[:most])
            line = line[most:]
        if part and len(part) + 1 + len(line) > most:
            parts.append(part)
            part = line
        else:
            part = part + "\n" + line if part else line
    return [*parts, part] if part else parts


def process_notice(route):
    return (route or {}).get("process_notice", route)


def job_destination(route):
    return {key: value for key, value in (route or {}).items() if key != "process_notice"}


@dataclass
class CardRedraw:
    only_dirty: bool
    ready_at: float
    pending: bool | None = None  # None means no later request; False means a forced redraw
    direct_pending: bool = False
    retry_at: float | None = None
    failures: int = 0


class Listener:
    def __init__(self):
        # The record-backed hub only takes its alarm and sweep settings from here. Its card operations
        # still look up the record's approvers, while the hub can start even if the record is down.
        self.s = config.require(local=store.record() is not None)
        self.record_outage = None
        self.poke = set()                 # threads to poll right away (from message events)
        self.poke_lock = threading.Lock()
        self.deliveries = queue.Queue()
        self.in_flight = set()
        self.awaiting = {}                # (request id, ref) -> (runtime, session id, monotonic time typed)
        self.next_poll = {}               # thread_ts -> monotonic time it is next due
        self.watched_snapshot = (None, [])  # shared snapshot, sorted thread activity
        self.stop = threading.Event()
        self.me = config.machine()
        self.next_stray_look = 0.0
        self.swept_routes = {}
        self.unposted_alarmed = set()     # cards already alarmed as never reaching Slack, once per run of the hub
        self.answers_waiting = threading.Event()
        self.answer_lock = threading.Condition()
        self.carrying_cards = set()
        self.refresh_lock = threading.Lock()
        self.refreshing_cards = {}       # one queued, active or deferred redraw per card
        self.redraw_jobs = queue.Queue()
        self.record_notice_lock = threading.Condition()
        self.record_notices = set()
        self.outcomes = collections.OrderedDict()   # answer id -> None (carried out) or the refusal's words
        self.deputy_live = None           # auto-approval as last heard from the record

    @staticmethod
    def later(follow_up):
        """What follows an answer carried out (the card and the list redrawn, words in the thread), off the carrier."""
        threading.Thread(target=follow_up, daemon=True).start()

    # ----- buttons -----

    def _run_block_action(self, payload):
        user = (payload.get("user") or {}).get("id")
        acting = store.ACTOR.set(user)
        try:
            follow_up = self.handle_click(payload)
            if follow_up:
                follow_up()
        except Exception:
            log.exception("block_actions failed")
            if user:
                container, message = payload.get("container") or {}, payload.get("message") or {}
                thread_ts = container.get("thread_ts") or message.get("thread_ts") or container.get("message_ts") or message.get("ts")
                channel_id = (payload.get("channel") or {}).get("id") or container.get("channel_id")
                try:
                    slackapi.ephemeral(
                        user,
                        "Could not record that button press (the hub hit a temporary error). Please tap again or reply in the thread.",
                        thread_ts,
                        channel_id=channel_id,
                    )
                except Exception:
                    log.exception("ephemeral error notice failed")
        finally:
            store.ACTOR.reset(acting)

    def on_socket(self, client, req):
        kind = (req.payload or {}).get("type")
        if req.type == "interactive" and kind == "block_actions":
            # Ack Socket Mode immediately (Slack allows only 3s) so slow record round-trips never fail the button.
            client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
            self.later(lambda: self._run_block_action(req.payload))
            return
        if req.type == "interactive" and kind == "view_submission":
            follow_up, answer = None, None
            acting = store.ACTOR.set((req.payload.get("user") or {}).get("id"))
            try:
                answer, follow_up = self.handle_submission(req.payload)
            except Exception:
                log.exception("%s failed", kind)
            finally:
                store.ACTOR.reset(acting)
            client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id, payload=answer))
            if follow_up:
                self.later(follow_up)
            return
        client.send_socket_mode_response(SocketModeResponse(envelope_id=req.envelope_id))
        if req.type == "events_api":
            ev = (req.payload or {}).get("event") or {}
            who = ev.get("user")
            if ev.get("type") != "message" or not ev.get("thread_ts") or not who:
                return
            targets = config.targets().values()
            channel = ev.get("channel")
            # A partner may be replying in the direct thread of a current handoff.
            # poll_once matches the exact channel and thread to the active card version.
            if not channel or (channel not in {t["channel"] for t in targets} and not channel.startswith("D")):
                return
            people = {t["approver"] for t in targets} | {config.test_approver()}
            people.update(p["user"] for p in config.settings()["team"].values())
            if who in people:
                with self.poke_lock:
                    self.poke.add((ev["channel"], ev["thread_ts"]))

    REFUSED = {
        "stale": "That version was replaced; use the newest card's buttons.",
        "already": "This one is already decided.",
        "withdrawn": "The agent withdrew this one, so there's nothing to decide.",
        "removed": "You removed this one from your list, so there's nothing to decide.",
        "reopened": "This card was reopened for a new version. There's nothing to decide until it is posted.",
        "gone": "That button doesn't match the card any more; use the newest card's buttons.",
        "taken": "You already took this one back.",
    }

    @staticmethod
    def hand_back_action(rec, what):
        # Published handoff buttons and open pop-ups used the approver's first name in the action ID.
        if what.startswith("send_to_") and what != "send_to_approver" and cards.ap_handoff(rec):
            first = core.who(rec).lower().split(maxsplit=1)
            if first and what == "send_to_" + first[0]:
                return "send_to_approver"
        return what

    def answer_refusal(self, rec, n, what, user):
        if what in ("send_to_approver", "snooze_handoff"):
            bad = core.check_hand_action(rec, n, user)
            return self.REFUSED[bad] if bad else None
        target = config.card_target(rec)
        if user == target["approver"]:
            return None
        only = f"Only {target['approver_name']} can decide approvals."
        if what in ("remove", "takeback", "mine", "sleep", "wake", "pol_undo", "pol_train") or what.startswith("hand:"):
            return only
        send = cards.also_on(rec, n)
        if n != len(rec["versions"]) and send and send["user"] == user and (send.get("sent_at") or send.get("handed")):
            return self.REFUSED["stale"]
        if not core.can_answer(rec, user, allow_workspace_team=what != "notmine"):
            return only
        bad = core._check(rec, n)
        if bad:
            return self.REFUSED[bad]
        if rec["status"] not in ("pending", "question") and not cards.answers_late(rec):
            return self.REFUSED["already"]
        return None

    def handle_click(self, payload):
        """Save the decision and the agent's message before acking; card and notes follow. A button that opens a
        pop-up opens it right after the ack, inside the 3 seconds Slack allows."""
        user = (payload.get("user") or {}).get("id")
        action = (payload.get("actions") or [{}])[0]
        if (payload.get("view") or {}).get("callback_id") == "approvals" and action.get("action_id") == "items":
            return lambda: self.recount_items(payload)
        try:
            value = action["selected_option"]["value"] if action.get("type") == "overflow" else action.get("value", "")
            rid, n, what = value.split("|", 2)
            n = int(n)
        except ValueError:
            return None   # a link button: Slack opens it
        container, message = payload.get("container") or {}, payload.get("message") or {}
        thread_ts = container.get("thread_ts") or message.get("thread_ts")
        message_ts = container.get("message_ts") or message.get("ts")
        channel_id = (payload.get("channel") or {}).get("id") or container.get("channel_id")
        trigger = payload.get("trigger_id")
        rec = None if rid == "deputy" else store.load(rid)
        if rec is not None:
            what = self.hand_back_action(rec, what)
        target = config.target() if rec is None else config.card_target(rec)
        source_channel = ((rec or {}).get("thread") or {}).get("channel")
        send = cards.also_on(rec, n) if rec else None
        if channel_id and channel_id not in (target["channel"], source_channel, (send or {}).get("channel")):
            return None
        if what == "see" or what.startswith(("read:", "pic:")):
            return lambda: self.open_view(rid, n, what, trigger, user, thread_ts, channel_id)
        if rid == "deputy":
            if user != target["approver"]:
                return lambda: slackapi.ephemeral(user, f"Only {target['approver_name']} can decide approvals.", thread_ts, channel_id=channel_id)
            return self.switch_deputy(what == "live", payload, user)
        refused = self.answer_refusal(rec, n, what, user)
        if refused:
            return lambda: slackapi.ephemeral(user, refused, thread_ts, channel_id=channel_id)
        if what in ("change", "edit", "items", "send_to_approver", "pol_undo", "pol_train") or what.endswith(":change"):
            return lambda: self.open_view(rid, n, what, trigger, user, thread_ts, channel_id, message_ts)
        r, follow_up = self.press(rec, n, what, user)
        if r != "ok":
            return lambda: slackapi.ephemeral(user, self.REFUSED.get(r, r), thread_ts, channel_id=channel_id)
        return self.slack_decision_follow_up(rec, what, user, follow_up, channel_id, thread_ts or message_ts)

    def slack_decision_follow_up(self, rec, what, user, follow_up, channel_id=None, thread_ts=None):
        action, _, rest = what.partition(":")
        row_decision = (action.startswith("p") and action[1:].isdigit()
                        and rest.partition(":")[0] in ("approve", "decline", "pick"))
        if action not in ("approve", "decline", "pick", "all", "edit", "items") and not row_decision:
            return follow_up

        def after():
            try:
                if follow_up:
                    follow_up()
            finally:
                self.remind_open(rec, user, channel_id, thread_ts)
        return after

    def remind_open(self, rec, user, channel_id=None, thread_ts=None):
        """Privately show a teammate the other Slack cards still waiting on them, oldest assignment first."""
        rid = rec["id"]
        try:
            if not any(p["user"] == user and p.get("remind_open") is True for p in config.settings()["team"].values()):
                return
            waiting = []
            for other in store.all_records(shared=True):
                if other["id"] == rid or other["status"] not in ("pending", "question"):
                    continue
                send = cards.also_on(other, len(other["versions"]))
                if not send or send["user"] != user or send.get("returned_at") or send.get("handed_back_at"):
                    continue
                at = send["handed"]["at"] if send.get("handed") else send.get("sent_at")
                if at:
                    waiting.append((store.parse(at), other, send))
            if not waiting:
                return

            now = store.now()
            lines = ["Other cards waiting on you"]
            for at, other, send in sorted(waiting, key=lambda entry: entry[0]):
                if send.get("channel") and send.get("ts"):
                    link = slackapi.permalink(send["ts"], channel_id=send["channel"])
                else:
                    link = slackapi.permalink(other["thread_ts"], channel_id=config.card_target(other)["channel"])
                hours, minutes = divmod(max(0, int((now - at).total_seconds() // 60)), 60)
                days, hours = divmod(hours, 24)
                age = f"{days}d {hours}h" if days else f"{hours}h {minutes}m" if hours else f"{minutes}m"
                title = cards.esc(core.one_line(other["title"]))
                lines.append(f"• <{link}|{other['id']}> {title} · {age}")

            if not channel_id or not thread_ts:
                channel_id, thread_ts = config.card_target(rec)["channel"], rec.get("thread_ts")
            slackapi.ephemeral(user, "\n".join(lines), thread_ts, channel_id=channel_id)
        except Exception as e:
            log.warning("reminder for %s after %s failed: %s", user, rid, e)

    def press(self, rec, n, what, user, words=None, until=None, *, revision=None):
        """A press of one of the card's buttons, saved, as (result, what follows it): the card and the list redrawn,
        and for a hand-back the line in the thread. The pod dashboard's presses come here too (`approvals press`), and
        its yes or no with a note adds his words as a reply in the thread, in the same write: the two things he does
        in Slack for the same result. Sleep and Wake now are the dashboard's own; they redraw nothing."""
        rid = rec["id"]

        def apply(r):
            if what == "sleep":
                return self.answer_refusal(r, n, what, user) or core.sleep(r, n, user, until), None
            if what == "wake":
                return self.answer_refusal(r, n, what, user) or core.wake(r, n, user), None
            return_note = words if what == "send_to_approver" else None
            hand_action = what in ("notmine", "send_to_approver", "snooze_handoff")
            dm = core.conversation_send(r) if words and not hand_action and user == config.card_target(r)["approver"] else None
            result = self.answer_refusal(r, n, what, user) or core.press(r, n, what, by=user, return_note=return_note)
            if result == "ok" and words and not hand_action:
                core.take_replies(r, [(None, words)], react_ts=core.card_ts(r), by=user)
            send = cards.also_on(r, n) if result == "ok" and hand_action else dm
            return result, send
        initial = {"initial": (rec, revision)} if revision is not None else {}
        r, send = store.update(rid, apply, **initial)
        log.info("click %s v%s %s -> %s", rid, n, what, r)
        if r != "ok":
            return r, None
        if what in ("sleep", "wake"):
            return r, None
        if what in ("notmine", "send_to_approver", "snooze_handoff") and send:
            if not send.get("handed"):
                return r, lambda: self.try_refresh(rid)

            def after_hand_action():
                if what != "snooze_handoff":
                    text = f"{cards.esc(send['name'])} handed this back, so it's back with you."
                    if note := send.get("return_note"):
                        text += f"\n{cards.quoted(note)}"
                    self.broadcast_return(rec, text)
                self.try_refresh(rid)
                self.refresh_hand_warning(send)
                self.refresh_list()

            return r, after_hand_action
        if words:
            name = core.answerer(rec, {"by": user, "version": n})
            return r, lambda: (self.after_submission(rid, "note", words, "dashboard:" + store.iso(), name, send),
                               self.refresh_list())
        return r, lambda: (self.try_refresh(rid, only_dirty=True), self.refresh_list())

    def switch_deputy(self, live, payload, user):
        """Turn auto-approval on or pause it, from the morning summary's button: saved before the ack, then the
        summary is redrawn with the other button and who switched it when."""
        d = store.deputy()
        if not d:
            return lambda: slackapi.ephemeral(user, "No session is the deputy now, so there's nothing to switch.")
        store.set_deputy(dict(d, live=live, live_since=store.iso() if live else None))
        log.info("auto-approval %s from the summary", "on" if live else "paused")
        msg = payload.get("message") or {}
        ts = (payload.get("container") or {}).get("message_ts") or msg.get("ts")

        def redraw():
            try:
                slackapi.update(ts, digest.switched(msg.get("blocks") or [], live, store.now()), msg.get("text") or "")
            except Exception as e:
                log.warning("redrawing the deputy's summary failed: %s", e)
        return redraw

    def refresh_list(self):
        """A press, on the card or on the list, crosses its line off the list now rather than at the next sweep, so
        the approver going down the list sees each answer land."""
        try:
            for name in config.targets():
                digest.tick(**({"target": name} if name is not None else {}))
        except Exception as e:
            log.warning("the list's refresh after a press failed, the sweep will retry: %s", e)

    def open_view(self, rid, n, what, trigger, user, thread_ts, channel_id=None, message_ts=None):
        """Open the pop-up a button asks for, unless the card moved on since it was drawn."""
        rec = store.load(rid)
        if what != "see" and not what.startswith(("read:", "pic:")):
            refused = self.answer_refusal(rec, n, what, user)
            if refused:
                return slackapi.ephemeral(user, refused, thread_ts, channel_id=channel_id)
            if what not in ("pol_undo", "pol_train"):
                bad = core._check(rec, n)
                j = int(what[1:].split(":")[0]) if what.startswith("p") else None
                if not bad and j and cards.part_id(rec["versions"][-1]["card"]["parts"][j - 1], j) in (rec.get("answers") or {}):
                    bad = "already"
                if not bad and not j and (rec.get("decision") or {}).get("version") == n and not cards.answers_late(rec):
                    bad = "already"
                if bad:
                    return slackapi.ephemeral(user, self.REFUSED[bad], thread_ts, channel_id=channel_id)
        if what == "see":
            view = cards.see_view(rec, n)
        elif what.startswith("read:"):
            view = cards.read_view(rec, n, int(what.split(":")[1]))
        elif what.startswith("pic:"):
            view = cards.picture_view(rec, n, what[4:])
        elif what == "edit":
            view = cards.edit_view(rec, n)
        elif what == "items":
            view = cards.items_view(rec, n)
        elif what == "send_to_approver":
            view = cards.hand_back_view(rec, n)
        elif what == "pol_undo":
            view = cards.policy_undo_view(rec, n)
        elif what == "pol_train":
            view = cards.policy_train_view(rec, n)
        else:
            view = cards.change_view(rec, n, int(what[1:].split(":")[0]) if what.startswith("p") else None)
        if what in ("edit", "items") and channel_id and (thread_ts or message_ts):
            view["private_metadata"] += f"|{channel_id}|{thread_ts or message_ts}"
        slackapi.views_open(trigger, view)

    def recount_items(self, payload):
        """A tick in the Pick which pop-up: its button says how many it sends."""
        view = payload["view"]
        rid, n, _ = view["private_metadata"].split("|", 2)
        rec = store.load(rid)
        if self.answer_refusal(rec, int(n), "items", payload["user"]["id"]):
            return
        ticked = self._ticked(view)
        counted = cards.items_view(rec, int(n), ticked)
        counted["private_metadata"] = view["private_metadata"]
        slackapi.views_update(view["id"], counted, view.get("hash"))

    @staticmethod
    def _ticked(view):
        return sorted(int(o["value"]) for block in (view.get("state") or {}).get("values", {}).values()
                      for o in (block.get("items") or {}).get("selected_options") or [])

    def handle_submission(self, payload):
        """A pop-up's button: the approver's change, his own words, or the items he ticked. Returns the answer for
        Slack (errors keep the pop-up open) and what to do after the ack."""
        user = (payload.get("user") or {}).get("id")
        view = payload.get("view") or {}
        if view.get("callback_id") != "approvals":
            return None, None
        rid, n, what, *origin = view["private_metadata"].split("|", 4)
        n = int(n)
        values = (view.get("state") or {}).get("values") or {}
        if what == "see" or what.startswith(("read:", "pic:")):
            return None, None
        first = next(iter(values), "words")
        rec = store.load(rid)
        what = self.hand_back_action(rec, what)
        refused = self.answer_refusal(rec, n, what, user)
        if refused:
            return {"response_action": "errors", "errors": {first: refused}}, None
        words = ((values.get("words") or {}).get("words") or {}).get("value") or ""
        ticked = None
        if what == "items":
            ticked = self._ticked(view)
            if not ticked:
                return {"response_action": "errors", "errors": {first: "Tick at least one, or press No on the card."}}, None
        elif what in ("edit", "pol_undo", "pol_train"):
            if not words.strip():
                return {"response_action": "errors", "errors": {"words": "The words can't be empty."}}, None
        r, follow_up = self.submit(rec, n, what, words, user, "view:" + view.get("id", ""), ticked)
        if r != "ok":
            return {"response_action": "errors", "errors": {first: self.REFUSED.get(r, r)}}, None
        return None, self.slack_decision_follow_up(rec, what, user, follow_up, *origin)

    def submit(self, rec, n, what, words, user, key, ticked=None):
        """A pop-up's answer saved, as (result, what follows it): the items he ticked, his own words, or his change,
        then the card redrawn and his words in the thread. The pod dashboard's Change and Edit the words come here
        too (`approvals press`)."""
        if what == "send_to_approver":
            return self.press(rec, n, what, user, words=words)
        rid = rec["id"]
        if what in ("pol_undo", "pol_train"):
            target = config.card_target(rec)
            approver_name = target["approver_name"]
            submission_key = key if what == "pol_train" and key != "view:" else None

            def save_policy(rec):
                if bad := self.answer_refusal(rec, n, what, user):
                    return bad, None, None, None
                if submission_key and any(
                    event["kind"] == "policy_training_requested" and event.get("submission_key") == submission_key
                    for event in rec.get("events", ())
                ):
                    return "ok", None, None, None
                if n != len(rec["versions"]):
                    return "stale", None, None, None
                if what == "pol_undo":
                    decision = rec.get("decision") or {}
                    result = core.undo_auto_approval(rec, approver_name, words, user=user)
                    return result, rec, decision.get("pol_id"), decision.get("pol_version")
                call = cards.call_on(rec, n) or {}
                pol_id, pol_version = call.get("pol_id"), call.get("pol_version")
                stamp = {"pol_id": pol_id, "pol_version": pol_version} if pol_id and pol_version else {}
                source = {"submission_key": submission_key} if submission_key else {}
                store.event(rec, "policy_training_requested", version=n, by=approver_name, reason=words, **stamp, **source)
                return "ok", rec, stamp.get("pol_id"), stamp.get("pol_version")

            r, saved, stamped_pol, stamped_ver = store.update(rid, save_policy)
            log.info("policy %s %s v%s -> %s", what, rid, n, r)
            if saved is None or r != "ok":
                return r, None
            kind = "undo" if what == "pol_undo" else "train"
            return r, lambda: self.after_policy_training(
                saved, n, kind, words, stamped_pol, stamped_ver, user, target["channel"],
            )
        if what == "items":
            apply = lambda rec: core.decide(rec, n, "approved", by=user, where="pop-up", items=ticked)
        elif what == "edit":
            apply = lambda rec: core.decide(rec, n, "approved", by=user, where="pop-up", edited=words)
        else:
            j = int(what[1:].split(":")[0]) if what.startswith("p") else None
            apply = lambda rec: core.ask_change(rec, n, words, by=user, j=j)
        def save(rec):
            # Edited words can close the card. Check who was in the conversation when they were submitted.
            send = (core.conversation_send(rec) if user == config.card_target(rec)["approver"]
                    and (what == "edit" or what.endswith("change")) else None)
            return self.answer_refusal(rec, n, what, user) or apply(rec), send

        r, send = store.update(rid, save)
        log.info("pop-up %s v%s %s -> %s", rid, n, what, r)
        if r != "ok":
            return r, None
        name = core.answerer(rec, {"by": user, "version": n})
        return r, lambda: self.after_submission(rid, what, words, key, name, send)

    def after_policy_training(self, rec, version, kind, words, pol_id, pol_version, user, channel):
        """Post closed-loop deepened POL-* diff + golden-corpus replay + AP-* proposal to the card's Slack thread."""
        rid = rec["id"]
        proposal = policy_training.build_policy_diff_proposal(
            rec, kind=kind, reason=words, pol_id=pol_id, pol_version=pol_version,
        )
        if kind == "undo":
            self.try_refresh(rid)
        thread = rec.get("thread_ts")
        text = f"{rid} v{version}\n{proposal['thread_text']}"
        try:
            if not thread:
                raise ValueError("the card has no Slack thread")
            slackapi.note(thread, text, channel_id=channel)
        except Exception as e:
            log.warning("policy proposal for %s v%s could not be posted: %s", rid, version, e)
            store.update(rid, lambda card: store.event(
                card, "policy_proposal_post_failed", version=version, action=kind, pol_id=pol_id,
                pol_version=pol_version, channel=channel, thread_ts=thread, text=text,
            ))
            try:
                slackapi.ephemeral(user, f"Your action was saved. The proposal could not be posted.\n{text}",
                                   thread, channel_id=channel)
            except Exception:
                log.exception("policy proposal failure notice for %s v%s could not be sent", rid, version)
        return proposal

    def after_submission(self, rid, what, words, key, who, send):
        """Words from a pop-up, or a note on a yes or no from the pod dashboard, go in the thread too, so the thread
        keeps the whole record."""
        self.try_refresh(rid)
        rec = store.load(rid)
        if words and (what in ("edit", "note") or what.endswith("change")):
            self.copy_to_source(rec, words, key, store.now(), who)
        try:
            if what == "note":
                slackapi.note(rec["thread_ts"], f"💬 {cards.esc(who)} replied on the card:\n{cards.quoted(words)}", **config.channel_args(rec))
            elif what == "edit":
                slackapi.note(rec["thread_ts"], f"✍️ {who} approved it with these words:\n{cards.quoted(words)}", **config.channel_args(rec))
            elif what.endswith("change"):
                row = f" to part {what[1:].split(':')[0]}" if what.startswith("p") else ""
                slackapi.note(rec["thread_ts"], f"✏️ {who} asked for a change{row}:\n{cards.quoted(words)}", **config.channel_args(rec))
        except Exception as e:
            log.warning("thread note for %s failed: %s", rid, e)
        if send and words:
            core.post_to_teammate(rid, send, f"💬 {cards.esc(who)} replied on the card:\n{cards.quoted(words)}")

    def copy_to_source(self, rec, words, key, at, name=None):
        source = rec.get("thread") or {}
        if not source.get("small_ts") or key in source.get("copied_keys", []):
            return
        target = config.card_target(rec)
        line = cards.ctx(f"💬 {cards.esc(name or target['approver_name'])}, on the card in <#{target['channel']}> · {cards.when(at)}")
        try:
            # One quote when it fits a section's 3,000 characters once escaped, as nearly every reply does; else in pieces.
            chunks = ([cards.md(cards.quoted(words))] if len(cards.quoted(words)) <= 2900
                      else [cards.md(cards.quoted(words[i:i + 500])) for i in range(0, len(words), 500)])
            ts = slackapi.post([line, *chunks[:49]], words, thread_ts=source["root_ts"], channel_id=source["channel"],
                               sender=rec.get("as"))
            def saved(r):
                r["thread"].setdefault("copied_keys", []).append(key)
                r["thread"].setdefault("copied_ts", []).append(ts)
            store.update(rec["id"], saved)
            # His reply puts the card back with its agent; the card itself isn't redrawn for that, the small card is,
            # so the thread doesn't show buttons above the words that just overtook them.
            now = store.load(rec["id"])
            slackapi.update(source["small_ts"], cards.small_blocks(now), cards.card_text(now, len(now["versions"])),
                            channel_id=source["channel"])
        except Exception as e:
            log.warning("copying reply to source for %s failed: %s", rec["id"], e)

    def start_redraw(self, run):
        self.redraw_jobs.put(run)

    def try_refresh(self, rid, *, only_dirty=False, background=False):
        """One owner per card; followers just request another look at its saved state."""
        with self.refresh_lock:
            if task := self.refreshing_cards.get(rid):
                if task.retry_at is not None:
                    task.only_dirty = task.only_dirty and only_dirty
                else:
                    task.pending = only_dirty if task.pending is None else task.pending and only_dirty
                    task.direct_pending |= not background
                return
            task = self.refreshing_cards[rid] = CardRedraw(only_dirty, time.monotonic())
        if background:
            self.start_redraw(lambda: self.redraw_card(rid, task))
        else:
            self.redraw_card(rid, task)

    def redraw_card(self, rid, task):
        released = False
        try:
            for allow_inline in (True, False):
                if self.stop.is_set():
                    return
                started = time.monotonic()
                queue_seconds = started - task.ready_at
                timing = core.RefreshTiming()
                outcome = "failed after"
                succeeded = True
                try:
                    refreshed = core.refresh_and_clear(rid, only_dirty=task.only_dirty, update=slackapi.redraw_update,
                                                       timing=timing)
                except slackapi.RedrawRetry as error:
                    outcome = "deferred after"
                    with self.refresh_lock:
                        task.failures += 1
                        delay = max(error.delay, self.s["sweep_seconds"] if task.failures > error.quick_retries else 0)
                        if task.pending is not None:
                            task.only_dirty = task.only_dirty and task.pending
                        task.pending = None
                        task.direct_pending = False
                        task.retry_at = time.monotonic() + delay
                        released = True
                    log.warning("card refresh for %s failed, will retry in %.1fs: %s", rid, delay, error)
                    return
                except FileNotFoundError:
                    outcome = "missing after"
                    return
                except Exception as error:
                    succeeded = False
                    log.warning("card refresh for %s failed, will retry: %s", rid, error)
                else:
                    task.failures = 0
                    outcome = "took" if refreshed is not False else "skipped in"
                finally:
                    elapsed = time.monotonic() - started
                    log.info("Slack card refresh for %s %s %.3fs (queue %.3fs, record %.3fs, Slack %.3fs, "
                             "%d edits, %d failed in %.3fs)", rid, outcome, elapsed, queue_seconds,
                             timing.record_seconds, timing.slack_seconds, timing.edits, timing.failed_edits,
                             timing.failed_slack_seconds)
                with self.refresh_lock:
                    if task.pending is None:
                        del self.refreshing_cards[rid]
                        released = True
                        return
                    task.only_dirty = task.pending and (succeeded or task.only_dirty)
                    task.pending = None
                    inline = allow_inline and task.direct_pending
                    task.direct_pending = False
                    task.ready_at = time.monotonic()
                # A press that arrives during a redraw gets one immediate extra turn, even if the sweep is busy.
                # Ordinary background work, and further requests after this turn, join the queue in order.
                if inline:
                    continue
                self.start_redraw(lambda: self.redraw_card(rid, task))
                released = True
                return
        finally:
            if not released:
                with self.refresh_lock:
                    self.refreshing_cards.pop(rid, None)

    def retry_redraws(self):
        now = time.monotonic()
        ready = []
        with self.refresh_lock:
            for rid, task in self.refreshing_cards.items():
                if task.retry_at is not None and task.retry_at <= now:
                    task.retry_at = None
                    task.ready_at = now
                    ready.append((rid, task))
        for rid, task in ready:
            self.start_redraw(lambda rid=rid, task=task: self.redraw_card(rid, task))

    def redraw_worker(self):
        while not self.stop.is_set():
            try:
                run = self.redraw_jobs.get(timeout=1)
            except queue.Empty:
                continue
            try:
                run()
            except Exception:
                log.exception("card redraw worker failed")
            finally:
                self.redraw_jobs.task_done()

    # ----- thread replies -----

    @staticmethod
    def _delegated_thread(rec):
        send = cards.also_on(rec, len(rec["versions"]))
        if (send and send.get("sent_at") and send.get("channel") and send.get("ts")
                and not send.get("skipped") and not send.get("handed_back_at")
                and not rec.get("reopened") and rec["status"] not in core.FINAL):
            return send

    def watched(self, signalled=None):
        """The active rotation, newest first. Match one-off thread signals in the same read."""
        cutoff = store.now() - timedelta(days=WATCH_DAYS)
        out = []
        roots = {ts for _, ts in signalled or ()}
        records = store.all_records(shared=True)
        snapshot, rotation = self.watched_snapshot
        if records is not snapshot:
            rotation = sorted(
                ((max(datetime.fromisoformat(e["at"]) for e in rec.get("events") or [{"at": rec["created"]}]), rec)
                 for rec in records if rec.get("thread_ts")),
                key=lambda pair: pair[0], reverse=True,
            )
            self.watched_snapshot = (records, rotation)
        for last, rec in rotation:
            if last >= cutoff:
                out.append(rec)
            elif signalled:
                # A real new line still belongs to this card after routine polling ends.
                if rec["thread_ts"] in roots:
                    key = (config.card_target(rec)["channel"], rec["thread_ts"])
                    if key in signalled:
                        signalled[key] = (rec, None)
                if rec.get("also") and (send := self._delegated_thread(rec)):
                    key = (send["channel"], send["ts"])
                    if key in signalled:
                        signalled[key] = (rec, send)
        return out

    def poll_once(self):
        with self.poke_lock:
            poked = dict.fromkeys(self.poke)
        recs = {}
        # A rotation can include thousands of cards for the same approver. Read its channel once per pass;
        # the thread read itself still resolves the current configuration.
        channels = {}
        for rec in self.watched(poked):
            target = rec.get("target")
            if target not in channels:
                channels[target] = config.card_target(rec)["channel"]
            recs[channels[target], rec["thread_ts"]] = (rec, None)
            if send := self._delegated_thread(rec):
                recs[send["channel"], send["ts"]] = (rec, send)
        recs.update((key, match) for key, match in poked.items() if match is not None)
        with self.poke_lock:
            # A signal that arrived during the read is for the next pass.
            self.poke.difference_update(poked.keys() - recs.keys())
        if not recs:
            return
        now = time.monotonic()
        interval = max(15.0, len(recs) * 60.0 / POLL_BUDGET_PER_MIN)
        due = [ts for ts in recs if ts in poked or self.next_poll.get(ts, 0) <= now]
        # Message events and due direct messages go ahead of the overdue rotation. The sort keeps watched()'s order
        # among equals, so after a restart, when every thread is due at once, the cards he is talking on are read
        # first, not last: on November 22, 2026 the newest cards waited up to two hours behind 1,500 older ones.
        due.sort(key=lambda ts: (ts not in poked, recs[ts][1] is None, self.next_poll.get(ts, 0)))
        per_cycle = max(1, POLL_BUDGET_PER_MIN * 5 // 60)   # this loop runs every 5 seconds
        for ts in due[:per_cycle]:
            rec, send = recs[ts]
            self.next_poll[ts] = now + (DM_POLL_SECONDS if send else interval)
            with self.poke_lock:
                self.poke.discard(ts)   # a flag that didn't fit this round keeps its place for the next
            try:
                if send:
                    self.poll_thread(rec, send)
                else:
                    self.poll_thread(rec)
            except Exception:
                if poked.get(ts) is not None:
                    # This exact thread is outside the regular rotation. Its
                    # unconsumed signal is the only way to finish the read.
                    with self.poke_lock:
                        self.poke.add(ts)
                log.exception("polling %s failed", rec["id"])

    def poll_thread(self, rec, send=None):
        thread = send["ts"] if send else rec["thread_ts"]
        channel = {"channel_id": send["channel"]} if send else config.channel_args(rec)
        last = (send or rec).get("last_seen") or thread
        msgs = [m for m in slackapi.replies(thread, oldest=last, **channel) if float(m["ts"]) > float(last)]
        if not msgs:
            return
        newest = max(m["ts"] for m in msgs)

        def apply(r):
            if send:
                seen = self._delegated_thread(r)
                if not seen or any(seen.get(k) != send.get(k) for k in ("version", "channel", "ts", "user")):
                    return []
            else:
                seen = r
            cursor = float(seen.get("last_seen") or last)
            if float(newest) <= cursor:
                return []
            seen["last_seen"] = newest
            accepted = []
            for m in msgs:   # each its own message, so a correction reaches the agent too
                ts, words, user = m["ts"], reply_text(m), m.get("user")
                if float(ts) <= cursor or not words.strip() or not is_approver(m, r) or (send and user != seen["user"]):
                    continue
                n = len(r["versions"])
                member = cards.teammate(r, {"by": user, "version": n})
                if member and not send and not config.settings()["team_answers_any"]:
                    current = cards.also_on(r, n)
                    since = store.parse(current["handed"]["at"]).timestamp() if current.get("handed") else float(current["ts"])
                    if float(ts) < since:
                        continue
                dm = core.conversation_send(r) if not send and user == config.card_target(r)["approver"] else None
                kind = core.take_replies(r, [(ts, words)], react_ts=core.card_ts(r) if send else None, by=user)
                name = member or core.who(r)
                accepted.append((ts, words, name, kind, dm))
            return accepted

        accepted = store.update(rec["id"], apply)
        if accepted:
            for ts, words, name, kind, dm in accepted:
                log.info("%s: reply from %s -> %s", rec["id"], name, kind)
                if send:
                    try:
                        copy = slackapi.note(rec["thread_ts"], f"💬 {cards.esc(name)} replied in a direct message:\n{cards.quoted(words)}",
                                             **config.channel_args(rec))
                        # The reply's event keeps its copy's Slack id, so the pod dashboard draws the reply once.
                        def copied(r, ts=ts, kind=kind, copy=copy):
                            for event in r["events"]:
                                if event.get("ts") == ts and event["kind"] == kind:
                                    event["copy_ts"] = copy
                        store.update(rec["id"], copied)
                    except Exception as e:
                        log.warning("direct message reply note for %s failed: %s", rec["id"], e)
                else:
                    self.copy_to_source(store.load(rec["id"]), words, "reply:" + ts,
                                        datetime.fromtimestamp(float(ts), tz=timezone.utc), name)
                    core.post_to_teammate(rec["id"], dm, f"💬 {cards.esc(name)} replied on the card:\n{cards.quoted(words)}")
            if store.load(rec["id"]).get("card_dirty"):
                self.try_refresh(rec["id"], background=True)

    # ----- the list of what waits on the approver -----

    def lists(self):
        for name, target in config.targets().items():
            kw = {"target": name} if name is not None else {}
            st = digest.load_state(**kw)
            asked = bool(st) and any(is_ask(m, name) for m in slackapi.history(st["ts"], **({"channel_id": target["channel"]} if name is not None else {})))
            digest.tick(asked=asked, **kw)

    # ----- deadlines, card refreshes, deliveries -----

    def sweep(self):
        def expire_due(rec):
            if rec["status"] in ("pending", "question") and store.parse(rec["deadline"]) <= store.now():
                core.expire(rec)
                return True

        records = list(store.all_records(shared=True))
        warnings = collections.defaultdict(list)
        for i, rec in enumerate(records):
            if not rec.get("thread_ts"):
                continue
            if rec.get("status") == "pending" and not rec.get("events"):
                if store.update(rec["id"], core.ensure_submitted):
                    log.info("reconciled missing submitted/deputy notification for %s", rec["id"])
                    rec = store.load(rec["id"])
            if core.needs_target_deadline_stretch(rec):
                if store.update(rec["id"], core.stretch_target_deadline_if_needed):
                    rec = store.load(rec["id"])
                    log.info("extended targeted card %s deadline to %s", rec["id"], rec["deadline"])
            if rec["status"] in ("pending", "question") and store.parse(rec["deadline"]) <= store.now():
                if store.record():
                    self.give_own(rec, "expire", f"expire:{rec['id']}:{rec['deadline']}")
                elif store.update(rec["id"], expire_due):
                    log.info("%s expired", rec["id"])
                rec = store.load(rec["id"])
            send = cards.also_on(rec, len(rec["versions"]))
            if (send and not rec.get("reopened") and not any(send.get(k) for k in ("sent_at", "handed_back_at", "skipped"))
                    and (not send.get("send_after") or store.parse(send["send_after"]) <= store.now())):
                self.send_also(rec, send)
                rec = store.load(rec["id"])
            if send := core.awaiting_hand_return(rec):
                now = store.now()
                fixed_due = "hours" in send["handed"]
                if (cards.ap_handoff(rec) and not send.get("warned_at")
                        and not (fixed_due and store.parse(send["return_at"]) <= now)):
                    if core.hand_warning_open(send, now):
                        at = core.hand_warning_at(send)
                        if at <= now or (at <= now + HAND_WARNING_BATCH and core.hand_warning_open(send, at)):
                            warnings[send["user"], send["channel"]].append((at, rec, send))
                elif store.parse(send["return_at"]) <= now:
                    if store.record():
                        key = f"return:{rec['id']}:{send['at']}"
                        self.give_own(rec, "return", f"{key}:{send['return_at']}" if cards.ap_handoff(rec) else key)
                    else:
                        self.return_hand(rec)
                    rec = store.load(rec["id"])
            if rec.get("card_dirty"):
                self.try_refresh(rec["id"], only_dirty=True, background=True)
            self.warn_unacknowledged(rec)
            records[i] = rec

        for (_, channel), entries in warnings.items():
            if min(at for at, _, _ in entries) <= store.now():
                self.warn_hands(channel, sorted(entries, key=lambda entry: entry[0]))

        if config.is_hub():
            for rid in groups.refresh(records):
                self.try_refresh(rid, background=True)

    def send_also(self, rec, send):
        rid, n = rec["id"], send["version"]
        index = rec["also"].index(send)
        try:
            if not core._not_callable(rec, n, send["at"]):
                channel = slackapi.open_dm(send["user"])
                rec = store.load(rid)
                if (n == len(rec["versions"]) and rec["also"][index] is cards.also_on(rec, n)
                        and not core._not_callable(rec, n, send["at"])):
                    sent = {"channel": channel, "sent_at": store.iso()}
                    sent["ts"] = slackapi.post(cards.also_blocks(rec, dict(send, **sent)), cards.card_text(rec, n),
                                              channel_id=channel)

                    def save(r):
                        r["also"][index].update(sent)
                        store.event(r, "also_sent", version=n, name=send["name"], send_after=send.get("send_after"))
                        r["card_dirty"] = True
                    store.update(rid, save)
                    return
            def skip(r):
                r["also"][index]["skipped"] = True
                r["card_dirty"] = True
            store.update(rid, skip)
        except Exception as e:
            log.warning("direct message for %s failed, will retry: %s", rid, e)

    def warn_hands(self, channel, entries):
        """One direct message for the teammate's next warnings, with one action row per card."""
        def current(rec, expected):
            send = core.awaiting_hand_return(rec)
            if send and not send.get("warned_at") and (send["ts"], send["return_at"]) == (expected["ts"], expected["return_at"]):
                return send

        def prepare(rec, expected):
            send = current(rec, expected)
            now = store.now()
            if not send or not core.hand_warning_open(send, now):
                return
            if "hours" not in send["handed"]:
                due = core.work_after(now, 1, *core.hand_schedule(send))
                if due > store.parse(send["return_at"]):
                    core.set_hand_return(rec, send, due)
            return rec, send

        def save(rec, expected, ts, at):
            if send := current(rec, expected):
                shifted = False
                if "hours" not in send["handed"]:
                    due = core.work_after(at, 1, *core.hand_schedule(send))
                    shifted = due > store.parse(send["return_at"])
                    if shifted:
                        core.set_hand_return(rec, send, due)
                send.update(warned_at=store.iso(at), warning_ts=ts)
                rec["card_dirty"] = True
                return shifted
            return True  # the card changed while this warning was going out; drop its old buttons

        size = (cards.BLOCKS_MAX - 1) // 2
        for i in range(0, len(entries), size):
            chunk = entries[i:i + size]
            try:
                batch = [pair for _, rec, send in chunk
                         if (pair := store.update(rec["id"], lambda r: prepare(r, send)))]
                if not batch:
                    continue
                text = "Approvals coming due: " + ", ".join(rec["id"] for rec, _ in batch)
                ts = slackapi.post(cards.hand_warning_blocks(batch), text, channel_id=channel)
                at = store.now().replace(microsecond=0)
                changed = False
                for rec, send in batch:
                    changed = store.update(rec["id"], lambda r: save(r, send, ts, at)) or changed
                if changed:
                    self.refresh_hand_warning(dict(channel=channel, warning_ts=ts))
            except Exception:
                log.exception("hand-off warning for %s failed", ", ".join(rec["id"] for _, rec, _ in chunk))

    def refresh_hand_warning(self, send):
        if not (ts := send.get("warning_ts")):
            return
        channel = send["channel"]
        try:
            entries = []
            for rec in store.all_records(shared=True):
                current = core.awaiting_hand_return(rec)
                if current and (current.get("channel"), current.get("warning_ts")) == (channel, ts):
                    entries.append((rec, current))
            blocks = cards.hand_warning_blocks(entries)
            slackapi.update(ts, blocks, "Approvals coming due" if entries else "These approvals no longer need your attention here.",
                            channel_id=channel)
        except Exception:
            log.exception("refreshing hand-off warning failed")

    def return_hand(self, rec):
        expected = cards.also_on(rec, len(rec["versions"]))

        def apply(r):
            send = core.awaiting_hand_return(r)
            now = store.now()
            if (not send or not expected or send["ts"] != expected.get("ts") or store.parse(send["return_at"]) > now
                    or (cards.ap_handoff(r) and not send.get("warned_at") and "hours" not in send["handed"])):
                return
            send["returned_at"] = store.iso(now)
            name = send["name"]
            due = cards.when(store.parse(send["return_at"]))
            store.event(r, "returned", version=send["version"], name=name)
            r["card_dirty"] = True
            core.tell_deputy(r, f"{name} hadn't answered by {due}, so it is back with {core.who(r)}.")
            return send
        send = store.update(rec["id"], apply)
        if send:
            name = cards.esc(send["name"])
            if cards.ap_handoff(rec):
                self.broadcast_return(rec, f"{name} hadn't answered by {cards.when(store.parse(send['return_at']))}, so it's back with you.")
                receipt = f"Sent back to {core.who(rec)} so work isn't blocked. No action needed unless you want to add context."
                try:
                    slackapi.note(send["ts"], receipt, channel_id=send["channel"])
                except Exception:
                    log.exception("hand-off receipt for %s failed", rec["id"])
                self.refresh_hand_warning(send)
            else:
                hours = send["handed"].get("hours", config.settings()["handoff_hours"])
                self.broadcast_return(rec, f"{name} hasn't answered this in {hours:g} working hours, so it's back with you.")
        return send

    def broadcast_return(self, rec, words):
        approver = config.card_target(rec)["approver"]
        text = f"↩️ <@{approver}> {words}"
        try:
            slackapi.post([cards.md(text)], text, thread_ts=rec["thread_ts"], broadcast=True, **config.channel_args(rec))
        except Exception:
            log.exception("hand-off return for %s failed", rec["id"])

    def due_routes(self, records):
        # A new ref has to be classified before a remote machine can take it.
        # None means a successful sweep found no special route. {} means unknown.
        swept = self.swept_routes
        keys = (f"{item['card']}:{item['ref']}" for item in core.decision_candidates(records))
        return {key: swept.get(key, {}) for key in keys}

    def deliver_due(self):
        """On the hub, every few seconds: what's due for this machine's sessions."""
        records = store.all_records(shared=True)
        deliverable = store.delivery_records(records)
        candidates = core.decision_candidates(deliverable)
        routes = store.decision_routes(candidates)
        keys = (f"{item['card']}:{item['ref']}" for item in candidates)
        self.swept_routes = {key: routes.get(key) for key in keys}
        process_items = [
            item for item in candidates
            if core.process_route_state(process_notice(routes.get(f"{item['card']}:{item['ref']}")))
            in ("ready", "pending-owner")
        ]
        for key, receipt in store.submit_process_notices(process_items).items():
            route = routes.get(key) or {}
            routes[key] = {**route, "process_notice": receipt} if "process_notice" in route else receipt
        waiting = {f"{rec['id']}:{item['ref']}": item["process_route"].get("receipt")
                   for rec in deliverable for item in rec.get("outbox", []) if core.awaiting_reply(rec, item)}
        self.keep_process_receipts(candidates, routes, waiting)
        # A dashboard answer is deliverable even when its card has no Slack post.
        # to_deliver itself skips unposted cards without an outbox.
        deputy = store.deputy() if core.needs_deputy_for_delivery(deliverable) else None
        due, strays = core.to_deliver(deliverable, self.me, store.reviewer(), deputy, routes)
        self.queue(due)
        self.take_strays(strays)
        self.clear_waiting([r for r in records if r.get("waiting_shown")])

    @staticmethod
    def keep_process_receipts(candidates, routes, waiting=None):
        by_card = {}
        for item in candidates:
            card, ref = item["card"], item["ref"]
            route = routes.get(f"{card}:{ref}")
            notice = process_notice(route) or {}
            # A comment still waiting for its reply is asked about every pass. Its card is written only
            # when the record reports the answer to that same receipt.
            if f"{card}:{ref}" in (waiting or {}) and not (
                    notice.get("answered_at") and notice.get("receipt") == waiting[f"{card}:{ref}"]):
                continue
            if core.process_route_state(notice) in ("received", "handled", "resolved"):
                by_card.setdefault(card, {})[ref] = route

        def keep(rec):
            receipts = by_card[rec["id"]]
            for item in rec["outbox"]:
                if route := receipts.get(item["ref"]):
                    notice = dict(process_notice(route))
                    reply = notice.pop("pd_reply", None)
                    original = core.process_comment_event(rec, item)
                    # A named inbox receipt stops redelivery. An answer on
                    # the card is what settles the comment.
                    if notice.get("state") == "handled" and not notice.get("answered_at") and original:
                        notice["state"] = "received"
                    previous = item.get("process_route")
                    saved = item.setdefault("process_route", notice)
                    if (notice.get("answered_at") and notice.get("receipt")
                            and saved.get("receipt") == notice["receipt"]
                            and saved.get("ref") == notice.get("ref") == item["ref"]):
                        if original and reply and (previous is None or core.process_route_state(previous) == "received"):
                            # Pod Base delivered this line already. Keep its event with the settled receipt.
                            store.event(rec, "answered", at=reply["at"], text=reply["text"], ts=None,
                                        receipt=notice["receipt"], pd_line=reply["line"], member=reply["member"],
                                        version=notice.get("version") or original.get("version"))
                        saved.update(state="handled", answered_at=notice["answered_at"])
                    item.pop("process_notice_pending", None)
                    if "process_notice" not in route and not item.get("delivered_at"):
                        item.setdefault("job_decision_obsolete_at", store.iso())

        for card in by_card:
            store.update(card, keep)

    def clear_waiting(self, recs):
        """Answers no longer wait on one another, so a ⏳ an older build left on a card comes off."""
        for rec in recs:
            try:
                for ts in rec["waiting_shown"]:
                    slackapi.unreact(ts, WAITING, **config.channel_args(rec))
            except Exception as e:
                log.warning("taking the waiting mark off %s failed, will retry: %s", rec["id"], e)
                continue
            store.update(rec["id"], lambda r: r.update(waiting_shown=[]))

    # ----- deliveries to this machine's sessions -----

    def queue(self, due):
        for rid, ref in due:
            if (rid, ref) not in self.in_flight and (rid, ref) not in self.awaiting:
                self.in_flight.add((rid, ref))
                self.deliveries.put((rid, ref))

    def take_strays(self, strays, force=False):
        """An answer the card's machine couldn't deliver goes to the machine that has the session's transcript."""
        if not strays or not (force or time.monotonic() >= self.next_stray_look):
            return
        self.next_stray_look = time.monotonic() + STRAY_SECONDS
        for rid, ref, reach in strays:
            if (rid, ref) in self.in_flight or not router.has_transcript_here(reach):
                continue
            if store.update(rid, lambda r, ref=ref: core.claim(r, ref, self.me)):
                log.info("%s %s: its session is on this machine; delivering it here", rid, ref)
                self.queue([[rid, ref]])

    def fetch(self):
        """Off the hub: what's due for this machine's sessions."""
        due, strays = store.hub_client().due(self.me)
        self.queue(due)
        self.take_strays(strays)

    def warn_unacknowledged(self, rec):
        """Delivery only means the message was typed into the session. Say so when the agent never confirms it."""
        def unacknowledged(doc, item):
            return (not item.get("acked_at") and not item.get("ack_warned") and not item.get("job_decision_target")
                    and not ((item.get("process_route") or {}).get("receipt") and core.process_comment_event(doc, item)))

        late = [i for i in rec.get("outbox", []) if i.get("needs_ack") and i.get("delivered_at") and unacknowledged(rec, i)
                and store.now() - datetime.fromisoformat(i["delivered_at"]) >= timedelta(minutes=ACK_MINUTES)]
        if not late:
            return
        rid = rec["id"]
        routes = store.decision_routes([
            {"card": rid, "ref": item["ref"]} for item in late if item["kind"] == "decision"
        ], from_record=True, warnings=True)
        refs = {i["ref"] for i in late if not (routes.get(f"{rid}:{i['ref']}") or {}).get("obsolete")}
        if not refs:
            return

        def mark(r):
            warned = []
            for i in r["outbox"]:
                if i["ref"] in refs and unacknowledged(r, i):
                    i["ack_warned"] = True
                    warned.append(i)
            return warned
        late = store.update(rid, mark)
        if not late:
            return
        first = min(datetime.fromisoformat(i["delivered_at"]) for i in late)
        names = {i.get("answerer") for i in late}
        whose = "your " if names == {None} else f"{late[0]['answerer']}'s " if len(names) == 1 else "the "
        what = whose + ("answer" if len(late) == 1 else f"last {len(late)} answers")
        try:
            slackapi.note(rec["thread_ts"], f"⚠️ {cards.signed(rec)} received {what} at {cards.when(first)} (📨) but hasn't acknowledged "
                                            f"in {ACK_MINUTES} minutes, so nothing confirms it was understood or acted on.", **config.channel_args(rec))
        except Exception as e:
            log.warning("ack warning for %s failed: %s", rec["id"], e)
        log.info("%s: no acknowledgement for %s", rec["id"], ", ".join(sorted(refs)))

    def delivery_worker(self):
        while not self.stop.is_set():
            try:
                rid, ref = self.deliveries.get(timeout=1)
            except queue.Empty:
                continue
            try:
                self.deliver_one(rid, ref)
            except store.StoreError as e:
                # A transient hub/network error (502, timeout) never reached the agent's session.
                # Recording it via _after() pushes next_try out 5 minutes and sets last_error
                # (tripping an alarm right after the hub recovers — CJ-1683, Dec 8, 2026).
                # Leave the item due so the next fetch() pass retries it immediately once the hub is back.
                log.warning("delivery %s %s deferred (hub error): %s", rid, ref, e)
            except Exception as e:
                log.exception("delivery %s %s crashed", rid, ref)
                try:
                    store.update(rid, lambda r: self._after(r, ref, router.Result("retry", f"{type(e).__name__}: {e}")))
                except Exception:
                    # The hub that failed the delivery often fails this write too. Raised here, it ended this
                    # thread, and nothing was typed into any session until the service restarted (Dec 3, 2026:
                    # 53 minutes). The item stays undelivered, so the next pass queues it again.
                    log.exception("recording %s %s's crash failed", rid, ref)
            finally:
                self.in_flight.discard((rid, ref))

    def deliver_one(self, rid, ref):
        rec = store.load(rid)
        item = next(i for i in rec["outbox"] if i["ref"] == ref)
        route = None
        if core.needs_job_route(rec, item) and not item.get("delivered_at"):
            route = self.job_decision_route(rid, ref)
            if core.process_owns_route(route):
                return
        session = item.get("return_receipt")
        if session:
            if item.get("to") == "deputy" and session["machine"] != self.me:
                return
            if item.get("acked_at") or item.get("seen_by_agent") or transcripts.typed(
                    transcripts.transcript(session["runtime"], session["session_id"]), ref):
                self.record(rid, ref, router.Result("delivered", "confirmed by the original session"),
                            item.get("return_owner_revision"))
            return
        if core.needs_job_route(rec, item) and not item.get("delivered_at"):
            if (route or {}).get("registered_asker") and not item.get("job_decision_target"):
                if (item.get("acked_at") or item.get("seen_by_agent")
                        or item.get("sent_at") and router.already_delivered(rec.get("reach") or {}, ref)):
                    self.record(rid, ref, router.Result("delivered", "confirmed on the original route"))
                else:
                    self.wake_registered_asker(rec, item, route)
                return
            if (core.registered_transfer_notice(rec, item) and not item.get("job_decision_target")
                    and (not route or route.get("registered_transfer"))):
                self.wake_registered_asker(rec, item, route)
                return
            if route is not None or item.get("job_decision_target") or item.get("job_decision_obsolete_at"):
                self.deliver_job_decision(rec, item, route or {})
                return
            if core.replies_in_record(rec, item):
                self.deliver_job_decision(rec, item, {"obsolete": True})
                return
        if core.replies_in_record(rec, item):
            return
        if not item.get("delivered_at") and (item.get("acked_at") or item.get("seen_by_agent")):
            # The agent answered it or read it from its inbox, so it reached the agent even if the transcript check
            # missed it. Left undelivered, the hub kept offering it, this skipped it, and the asker's next answer
            # waited behind it: on AP-5872 (Dec 7, 2026) Amir's 7:15 am answer sat 12 minutes, alarm and all.
            self.record(rid, ref, router.Result("delivered", "the agent acknowledged it"))
            return
        if (item.get("delivered_at") or item.get("acked_at") or item.get("seen_by_agent")
                or core.just_typed(item) or item.get("inbox_only") or core.reviewer_offered(item)
                or core.suppressed(rec, item)):
            return
        to = item.get("to")
        owner = None if to else rec.get("owner_revision", 0)
        role = {"reviewer": store.reviewer, "deputy": store.deputy}[to]() if to else None
        if to == "reviewer":
            self.wake_reviewer(rec, item, role)
            return
        if to == "deputy" and core.appointed_deputy(role):
            self.deliver_deputy_notice(rec, item, role)
            return
        reach = ((role or {}).get("reach") if to else rec.get("reach")) or {}
        if owner and (not reach.get("session_id") or core.machine_of(rec) != self.me and config.settings().get("hub")):
            return
        if item.get("sent_at") and transcripts.typed(transcripts.transcript(reach.get("runtime"), reach.get("session_id")), ref):
            # Typed on an earlier pass and taken in after that pass's check had given up: Antigravity takes a message
            # typed during a turn in only when the turn ends. Typing it again would hand the agent a second copy.
            self.record(rid, ref, router.Result("delivered", "seen in the transcript"), owner)
            return
        start = time.monotonic()
        attempt = store.update(rid, lambda r: self._sending(r, ref, owner))
        if not attempt:
            return
        _, first_send = attempt
        saved = time.monotonic()
        try:
            res = router.deliver(reach, item["text"], ref, request_id=rid, resume=False, confirm=False)
        except router.HerdrError as error:
            if error.code != "agent_blocked":
                raise
            res = router.Result("retry", router.STOPPED, before_typing=True)
        log.info("%s %s%s: %s (%s); saving took %.1fs, typing %.1fs", rid, ref, f" ({to})" if to else "", res.status,
                 res.reason, saved - start, time.monotonic() - saved)
        if (res.status == "waiting" and not to and first_send
                and self.follow(dict(rec, reach={**reach, **res.reach}), ref)):
            return
        sid = res.reach.get("session_id")
        if to == "deputy":
            now = store.deputy()
            if sid and sid != reach.get("session_id") and now and now["reach"].get("session_id") == reach.get("session_id"):
                # The role's member runs in a new session in its tab now, so the role is that session's.
                store.set_deputy(dict(now, reach={**reach, **res.reach}))
            res.reach, res.moves = {}, []   # a deputy's session does not change the asker's
        self.record(rid, ref, res, owner, attempt=attempt)
        if res.status == "sent":
            self.awaiting[(rid, ref)] = (reach.get("runtime"), sid, time.monotonic(), owner)
        if res.status in ("sent", "delivered"):
            # The approver's next answer on this card is typed right behind it, not on the next pass, so the agent
            # takes both in at once.
            nxt = core.next_item(store.load(rid), to)
            if nxt and core.due(nxt):
                self.queue([[rid, nxt["ref"]]])

    def wake_reviewer(self, rec, item, role):
        reach = (role or {}).get("reach") or {}
        if not reach or (config.settings().get("hub") and reach.get("machine") != self.me):
            return
        rid, ref = rec["id"], item["ref"]

        def park(doc):
            current = core.next_item(doc, "reviewer")
            if not current or current["ref"] != ref or current.get("seen_by_agent") or current.get("acked_at"):
                return False
            self._after(doc, ref, router.Result("inbox", "awaiting the reviewer’s signed inbox"))
            return True

        # A crash or ambiguous terminal receipt still leaves the notice readable.
        if store.update(rid, park):
            try:
                router.deliver(reach, "[Approvals] A reviewer notice is waiting. Run approvals inbox to read it.",
                               ref, request_id=rid, resume=False, confirm=False, prompt_only=True)
            except router.HerdrError:
                log.warning("%s %s: the reviewer wake was not confirmed", rid, ref)

    def deliver_deputy_notice(self, rec, item, role):
        target = core.deputy_destination(role)
        if rec.get("target") is not None or not target or target["machine"] != self.me or core.deputy_asked(role, rec):
            return
        rid, ref = rec["id"], item["ref"]
        sid = target["provider_session"]
        if core.sent(item):
            # An older listener may have attempted this notice before it pinned the receipt.
            if router.job_decision_seen(target, ref):
                self.record(rid, ref, router.Result("delivered", "seen in the transcript"))
            return
        endpoint = router.registered_tab_sender(target)
        if not endpoint:
            return
        sender, runtime = endpoint
        receipt = core.return_receipt({"machine": self.me, "runtime": runtime, "session_id": sid})
        attempt = store.update(rid, lambda r: self._sending(r, ref, None, receipt=receipt))
        if not attempt:
            return

        def authorized():
            return core.deputy_destination(store.deputy()) == target

        try:
            sent = sender(item["text"], authorized)
        except store.StoreError:
            self.record(rid, ref, router.Result("retry", "could not verify the registered deputy tab", before_typing=True),
                        attempt=attempt)
            raise
        if not sent:
            self.record(rid, ref, router.Result("retry", "the registered deputy tab could not receive the notice",
                                                before_typing=True), attempt=attempt)
            return
        self.record(rid, ref, router.Result("sent", "waiting for the registered deputy's transcript"), attempt=attempt)
        self.awaiting[(rid, ref)] = (runtime, sid, time.monotonic(), None)
        nxt = core.next_item(store.load(rid), "deputy")
        if nxt and core.due(nxt):
            self.queue([[rid, nxt["ref"]]])

    @staticmethod
    def job_decision_route(rid, ref):
        return store.decision_routes([{"card": rid, "ref": ref}]).get(f"{rid}:{ref}")

    def wake_registered_asker(self, rec, item, route):
        rid, ref = rec["id"], item["ref"]
        target = core.registered_destination(rec, item, route)
        if not target or target["machine"] != self.me or item.get("registered_asker_wake") == target:
            return
        sender = router.job_decision_sender(target)
        if not sender:
            return

        def current(doc):
            return next((row for row in doc["outbox"] if row["ref"] == ref), None)

        def authorized():
            fresh = self.job_decision_route(rid, ref)
            doc = store.load(rid)
            row = current(doc)
            return (row is not None and row.get("registered_asker_wake") != target
                    and core.registered_destination(doc, row, fresh) == target)

        def mark_prompted(doc):
            row = current(doc)
            if row is not None and core.registered_destination(doc, row, route) == target:
                row["registered_asker_wake"] = target

        prompt = "[Approvals] An answer is waiting. Run `approvals inbox` to read it."
        if sender(prompt, authorized):
            # The same listener already serializes this ref. If a prompt was sent
            # just before a crash, a second prompt is safer than a missed wake.
            store.update(rid, mark_prompted)
            log.info("%s %s: prompted the current registered asker to check approvals inbox", rid, ref)

    def deliver_job_decision(self, rec, item, route):
        rid, ref = rec["id"], item["ref"]
        if item.get("job_decision_obsolete_at") or core.suppressed(rec, item):
            return
        if route.get("obsolete"):
            def retire(doc):
                current = next(i for i in doc["outbox"] if i["ref"] == ref)
                if not current.get("delivered_at"):
                    current.setdefault("job_decision_obsolete_at", store.iso())
                    if "process_notice" in route and not current.get("process_route"):
                        current["process_notice_pending"] = True
            store.update(rid, retire)
            return
        pinned = item.get("job_decision_target")
        target = job_destination(pinned or route)
        if target.get("registered_transfer") and not pinned and target["owner_revision"] != rec.get("owner_revision"):
            return
        if target.get("machine") != self.me:
            return
        if pinned:
            if router.job_decision_seen(target, ref):
                self.record(rid, ref, router.Result("delivered", "seen in the routed session's transcript"))
            return
        # A possible earlier write stays with its original route. Only an
        # untouched outbox row can be claimed for a different recipient.
        if item.get("sent_at") or item.get("seen_by_agent"):
            return
        sender = router.job_decision_sender(target)
        if not sender:
            return

        def claim(doc):
            current = core.next_item(doc)
            if (not current or current["ref"] != ref or current.get("sent_at") or current.get("job_decision_target")
                    or current.get("seen_by_agent")):
                return False
            if target.get("registered_transfer") and doc.get("owner_revision") != target["owner_revision"]:
                return False
            current.update(job_decision_target=target, sent_at=store.iso())
            if "process_notice" in route and not current.get("process_route"):
                current["process_notice_pending"] = True
            return True

        if not store.update(rid, claim):
            return

        def release(doc):
            current = next(i for i in doc["outbox"] if i["ref"] == ref)
            if current.get("job_decision_target") == target:
                current.pop("job_decision_target")
                current.pop("sent_at")

        text = item["text"] if target.get("registered_transfer") else self.job_decision_prompt(rec, item, target)
        try:
            sent = sender(text, lambda: job_destination(self.job_decision_route(rid, ref)) == target)
        except store.StoreError:
            store.update(rid, release)
            raise
        if not sent:
            store.update(rid, release)
            return
        self.record(rid, ref, router.Result("delivered", "prompt written to the recorded job contact's session"))

    @staticmethod
    def job_decision_prompt(rec, item, target):
        rid, ref = rec["id"], item["ref"]
        parts = target.get("parts")
        subject = ("row " if len(parts) == 1 else "rows ") + ", ".join(map(str, parts)) if parts else "this version"
        if target.get("review_required"):
            return (f"[Approvals] {rid} v{target['version']}: Signed row decisions need review. "
                    f"You lead {target['work']}. Read the original card for the exact rows and decisions. (ref {ref})")
        head = f"[Approvals] {rid} v{target['version']}: {target['signer']}"
        work = (f"You are the continuing contact for {target['work']}."
                if target.get("continuing") else f"You lead {target['work']}.")
        if target.get("late_release"):
            return (f"{head} recorded a release decision after this job ended. {work} "
                    f"This is for the record. Keep the job closed and read the signed decision on the original card. (ref {ref})")
        if item["kind"] in core.REPLIES:
            event = rec["events"][target.get("event_index", item.get("decision_event"))]
            words = event.get("words") or event.get("text")
            detail = f"\n{words}" if words else ""
            if event.get("pictures"):
                detail += "\n" + ", ".join(f"open with `pd picture {p.rsplit('/', 1)[-1]}`" for p in event["pictures"])
            action = {"feedback": f"requested changes to {subject}", "answer": "answered a question",
                      "comment": "commented on the card"}[item["kind"]]
            return f"{head} {action}. {work} Read the original card.{detail} (ref {ref})"
        verb = target["verdict"]
        if verb == "chose" and parts:
            choice = rec["events"][item["decision_event"]].get("choice")
            if choice:
                verb = f'chose "{choice}" for'
        return (f"{head} {verb} {subject}. {work} "
                f"Read the signed decision and its scope on the original card. (ref {ref})")

    def follow(self, rec, ref):
        """The session that asked isn't running. If the same agent has been seen in a newer session (it was started
        again, or its pod moved to another machine), every open card of the old session goes to that one, and this
        answer is typed in there on the next pass of the machine it is on. True when this card moved; False leaves
        the answer waiting for an agent that really is stopped."""
        records = store.all_records(shared=True)
        new = core.successor(rec, records) or core.pod_lead_fallback(rec, records)
        if not new:
            return False
        old = rec["reach"]["session_id"]

        def move(r):
            if not reach_of.take_over(r, old, new):
                return False
            for i in r.get("outbox", []):
                if i["ref"] == ref:
                    core.requeue_return(i)   # nothing was typed
            return True
        moved = [r["id"] for r in records if (r["id"] == rec["id"] or r["status"] in store.OPEN)
                 and (r.get("reach") or {}).get("session_id") == old and store.update(r["id"], move)]
        log.info("%s: %s isn't running as session %s; it runs as %s on %s now, so its cards go there: %s", rec["id"],
                 rec["agent"], old, new["session_id"], new["machine"], ", ".join(moved) or "none")
        return rec["id"] in moved

    def confirm_typed(self):
        """A message typed into a session is delivered once it shows up in the session's transcript, which is when
        the agent takes it in. One that doesn't within TYPED_SECONDS is tried again later, as a failed one is."""
        for key, (runtime, sid, at, *owner) in list(self.awaiting.items()):
            if transcripts.typed(transcripts.transcript(runtime, sid), key[1]):
                res = router.Result("delivered", "seen in the transcript")
            elif time.monotonic() - at >= core.TYPED_SECONDS:
                res = router.Result("retry", "sent, but not seen in the transcript yet")
            else:
                continue
            log.info("%s %s: %s (%s)", *key, res.status, res.reason)
            self.record(*key, res, *owner)
            self.awaiting.pop(key, None)

    def record(self, rid, ref, res, owner=None, *, attempt=None):
        """Save what happened to one message, then 📨 it if it landed, or post the note a failure calls for."""
        saved, note = store.update(rid, lambda r: self._return_result(r, ref, res, owner, attempt))
        if not saved:
            return
        rec = store.load(rid)
        item = next(i for i in rec["outbox"] if i["ref"] == ref)
        if res.status == "delivered" and item.get("react_ts"):
            try:
                slackapi.react(item["react_ts"], "incoming_envelope", **config.channel_args(rec))
            except Exception as e:
                log.warning("reaction failed: %s", e)
        if note and rec.get("thread_ts") and not item.get("to"):
            try:
                slackapi.note(rec["thread_ts"], note, **config.channel_args(rec))
            except Exception as e:
                log.warning("failure note failed: %s", e)

    @staticmethod
    def _sending(r, ref, owner, *, receipt=None):
        if owner is not None and r.get("owner_revision", 0) != owner:
            return False
        item = next(i for i in r["outbox"] if i["ref"] == ref)
        if ("return_owner_revision" in item or item.get("job_decision_obsolete_at") or core.reviewer_offered(item)
                or item.get("delivered_at") or item.get("seen_by_agent") or item.get("acked_at")):
            return False
        first_send = not (item.get("sent_at") or item.get("typed_at"))
        if receipt and (not first_send or r.get("target") is not None or core.next_item(r, "deputy") is not item):
            return False
        item["sent_at"] = store.iso()
        if receipt:
            # The existing receipt stamp keeps issued notices out of the hub's due list for a new destination.
            item["return_owner_revision"] = r.get("owner_revision", 0)
            item["return_receipt"] = receipt
        elif owner is not None and r.get("transferred_from"):
            item["return_owner_revision"] = owner
            item["return_receipt"] = core.return_receipt(r.get("reach") or {})
        return item["sent_at"], first_send

    def _return_result(self, r, ref, res, owner, attempt):
        item = next(i for i in r["outbox"] if i["ref"] == ref)
        if item.get("delivered_at") or item.get("job_decision_obsolete_at"):
            return False, None
        # A failed retry says nothing about an earlier send whose receipt is still missing.
        untouched = ((res.before_typing or res.status in ("waiting", "inbox"))
                     and (attempt is None or attempt == (item.get("sent_at"), True)))
        if item.get("to") == "deputy" and item.get("return_receipt"):
            if res.status == "delivered" or untouched:
                del item["return_owner_revision"]
                del item["return_receipt"]
            elif res.status != "sent":
                return False, None
        elif item.get("return_owner_revision") == owner and "return_owner_revision" in item:
            previous = r.get("owner_revision", 0) != owner
            if res.status == "sent":
                item["typed_at"] = store.iso()
                item["return_receipt"] = core.return_receipt({**item["return_receipt"], **res.reach})
                if previous:
                    return False, None
            elif res.status == "delivered":
                del item["return_owner_revision"]
                item.pop("return_receipt", None)
                if previous:
                    item["delivered_owner_revision"] = owner
                    res = router.Result("delivered", res.reason)
            elif untouched:
                if previous:
                    core.requeue_return(item)
                    return False, None
                del item["return_owner_revision"]
                item.pop("return_receipt", None)
                item.pop("sent_at", None)
            else:
                # A transcript check that timed out cannot prove the prompt was never typed.
                return False, None
        elif owner is not None and r.get("owner_revision", 0) != owner:
            return False, None
        return True, self._after(r, ref, res, untouched=untouched)

    @staticmethod
    def _after(r, ref, res, *, untouched=False):
        item = next(i for i in r["outbox"] if i["ref"] == ref)
        for old, new in res.moves:
            if [old, new] not in r.setdefault("moves", []):
                r["moves"].append([old, new])
                store.event(r, "session_moved", old=old, new=new)
        if res.reach:
            reach = r.get("reach") or {}
            if res.reach.get("session_id") and res.reach["session_id"] != reach.get("session_id"):
                reach.setdefault("earlier_ids", [])
                if reach.get("session_id") and reach["session_id"] not in reach["earlier_ids"]:
                    reach["earlier_ids"].append(reach["session_id"])
            reach.update(res.reach)
            r["reach"] = reach
        if res.status == "sent":
            item["typed_at"] = store.iso()
            return None
        if res.status == "delivered":
            item["delivered_at"] = store.iso()
            store.event(r, "delivered", ref=ref, **({"to": item["to"]} if item.get("to") else {}))
            return None
        if untouched or item.get("sent_at"):
            item.pop("typed_at", None)  # the queue can back off; sent_at still protects against a second copy
        if untouched:
            item.pop("sent_at", None)
        if res.status == "waiting":
            # The approver decides when an agent runs, so a stopped one isn't started for an answer, and isn't
            # typed into when it's back either: it finds the answer itself, with `approvals inbox`.
            already = any(i.get("waiting_for_agent") and not i.get("delivered_at") and i.get("to") == item.get("to")
                          for i in r["outbox"])
            item.update(inbox_only=True, waiting_for_agent=True, next_try=None)
            store.event(r, "waiting_for_agent", ref=ref)
            if already:
                return None
            return (f"💤 {cards.signed(r)} isn't running, so your answer is waiting for it. Nothing will start it; "
                    f"it will see the answer when it's back.")
        if res.status == "inbox":
            item["delivered_at"] = None
            item["next_try"] = None
            item["inbox_only"] = True
            store.event(r, "inbox_only", ref=ref, reason=res.reason)
            if res.elsewhere:
                item["stray"] = True
                return (f"⚠️ Couldn't deliver this to {cards.signed(r)} directly ({res.reason}). Whichever machine has the "
                        f"session will deliver it; until then it's waiting in its `approvals inbox`.")
            return f"⚠️ Couldn't deliver this to {cards.signed(r)} directly ({res.reason}). It's waiting in its `approvals inbox`."
        item["attempts"] += 1
        mins = 5 if item["attempts"] < FAILURE_NOTE_AFTER else 60
        item["next_try"] = store.iso(store.now() + timedelta(minutes=mins))
        item["last_error"] = res.reason
        if item["attempts"] >= FAILURE_NOTE_AFTER and not item.get("noted_failure"):
            item["noted_failure"] = True
            return f"⚠️ Couldn't reach {cards.signed(r)} yet: {res.reason}. Trying again hourly; it's also in its `approvals inbox`."
        return None

    # ----- the answers the record took, when the record keeps the cards -----

    def carry(self, a):
        """One answer the record took, carried out by the press code its button runs here, in a write that names it.
        None once carried out, or the words of this hub's own refusal, which are marked on the answer and, for a press
        in Slack, shown to the presser where the card is."""
        rid, n, what, user, words = a["card"], a["version"], a.get("what"), a.get("slack_user"), a.get("words")
        via = a.get("via")
        acting = store.ACTOR.set(user if via in ("slack", "dashboard") else None)
        where = core.VIA.set(via if via in ("dashboard", "directive") else "Slack")
        answer = store.ANSWER.set(a["id"])
        try:
            def refresh():
                if via == "deputy":
                    self.try_refresh(rid, only_dirty=True)
                else:
                    self.try_refresh(rid)
                self.refresh_list()

            follow_up = refresh
            if via in ("slack", "dashboard"):
                rec, revision = store.read(rid)
                what = self.hand_back_action(rec, what) if isinstance(what, str) else ""
                if what == "comment":
                    detail = a.get("detail") or {}
                    pictures = detail.get("pictures") or []
                    linked = any(key in detail for key in ("reply_to", "unresolved_reply_to", "reply_event"))
                    source = store.record() if via == "dashboard" else None
                    route = source.process_card_route(rid) if source else None
                    if core.process_owns_route(route):
                        def keep_comment(card):
                            if not any(event["kind"] == "comment" and event.get("answer") == a["id"]
                                       for event in card.get("events", [])):
                                core.take_replies(card, [(None, words or "")], by=user,
                                                  pictures=pictures, comment_version=n)
                        store.update(rid, keep_comment)
                        r, follow_up = "ok", self.refresh_list
                    else:
                        r, follow_up = self.comment(rec, user, words or "", a["id"], pictures,
                                                    comment_version=n if linked else None)
                elif what in ("change", "edit", "items", "send_to_approver") or re.fullmatch(r"p[1-9][0-9]*:change", what):
                    r, follow_up = self.submit(rec, n, what, words or "", user, f"answer:{a['id']}", a.get("items"))
                else:
                    r, follow_up = self.press(rec, n, what, user, words=words, until=a.get("until_at"), revision=revision)
            elif via == "deputy":
                if what not in ("call:approve", "call:his", "call:bounce"):
                    r = "gone"
                elif d := store.deputy():
                    detail = a["detail"]
                    def _carry_deputy_call(rec):
                        if len(rec["versions"]) != n:
                            return "stale"
                        if isinstance(detail, dict) and "repair_review" in detail:
                            return core.carry_repair(rec)
                        return core.call(
                            rec, what.split(":")[1], words, d["reach"]["agent"],
                            bool(detail["live"]), detail.get("also"),
                            urgent=bool(detail.get("urgent")),
                            pol_id=detail.get("pol_id"), pol_version=detail.get("pol_version"),
                        )
                    r = store.update(rid, _carry_deputy_call)
                    if what == "call:bounce":
                        # Redraw only existing dirty messages, just as the sweep would after a bounced card.
                        follow_up = lambda: self.try_refresh(rid, only_dirty=True)
                else:
                    r = "Only the deputy's own session can make a call; nobody is the deputy now."
            elif via == "timer":
                if what == "expire":
                    def expire_due(r):
                        if r["status"] not in ("pending", "question") or store.parse(r["deadline"]) > store.now():
                            return "already"
                        core.expire(r)
                        return "ok"
                    r = store.update(rid, expire_due)
                elif what == "return":
                    rec = store.load(rid)
                    r = "ok" if n == len(rec["versions"]) and self.return_hand(rec) else "gone"
                else:
                    r = "gone"
            elif via == "recorded":
                if what == "record":
                    detail = a["detail"]
                    verdict = "approved" if detail.get("choice") else detail["verdict"]
                    r = store.update(rid, lambda r: core.record_answer(r, verdict, words, detail["where"],
                                                                       detail.get("part"), detail.get("choice"),
                                                                       by_owner=detail.get("by_owner", False)))
                else:
                    r = "gone"
            elif via == "directive":
                r, follow_up = self.carry_directive(rid, n, what, a.get("detail") or {})
            else:
                r = "gone"
        finally:
            store.ANSWER.reset(answer)
            core.VIA.reset(where)
            store.ACTOR.reset(acting)
        log.info("answer %s on %s v%s by %s %s -> %s", a["id"], rid, n, via, what, r)
        if r == "ok":
            if via == "slack":
                detail = a.get("detail") or {}
                follow_up = self.slack_decision_follow_up(rec, what, user, follow_up,
                                                         detail.get("channel"), detail.get("thread_ts"))
            if follow_up:
                self.later(follow_up)
            return None
        refused = self.REFUSED.get(r, r)
        self.mark_refused(a["id"], refused)   # a pass that lost the answer to another tells the presser nothing
        if via == "slack":
            # Where the door says he pressed it, else the card's own thread.
            detail = a.get("detail") or {}
            channel = detail.get("channel") or config.card_target(rec)["channel"]
            try:
                slackapi.ephemeral(user, refused, detail.get("thread_ts") or rec.get("thread_ts"), channel_id=channel)
            except Exception as e:
                log.warning("telling %s that answer %s was refused failed: %s", user, a["id"], e)
        return refused

    def carry_directive(self, rid, n, what, detail):
        handing = isinstance(what, str) and what.startswith("hand:")
        if not handing and what != "mine":
            return "gone", None
        if not isinstance(detail, dict):
            return "A directive needs an actor and a reference.", None
        actor, ref = detail.get("actor"), detail.get("where")
        if not isinstance(actor, str) or not actor.strip() or not isinstance(ref, str) or not ref.strip():
            return "A directive needs an actor and a reference.", None
        directive = {"actor": actor, "directive": ref.strip()}
        if "reason" in detail:
            reason = detail["reason"]
            if not isinstance(reason, str) or len(reason) > 500:
                return "The reason must be text of at most 500 characters.", None
            directive["reason"] = reason
        hours = detail.get("hours")
        if "hours" in detail and (not handing or not core.valid_hand_hours(hours)):
            return core.HAND_HOURS_ERROR if handing else "Only a handoff can specify hours.", None

        def apply(rec):
            target = config.card_target(rec)
            by, approver = target["approver"], cards.esc(target["approver_name"])
            prior = cards.also_on(rec, n)
            if handing:
                r = core.hand(rec, n, by, what[5:], hours=hours, directive=directive)
                if r != "ok":
                    return r, None
                send = cards.also_on(rec, n)
                text = f"{approver} handed this card to {cards.esc(send['name'])}{core.directive_suffix(send['handed'])}"
            else:
                r = core.take_mine(rec, n, by, directive=directive)
                if r != "ok":
                    return r, None
                text = f"{approver} took this card back{core.directive_suffix(directive)}"
            return r, (rec, text, prior)

        acting = store.ACTOR.set(actor)
        try:
            r, result = store.update(rid, apply)
        finally:
            store.ACTOR.reset(acting)
        if r != "ok":
            return r, None
        rec, text, prior = result

        def follow_up():
            try:
                if rec.get("thread_ts"):
                    slackapi.note(rec["thread_ts"], text, **config.channel_args(rec))
            except Exception:
                log.exception("directive thread note for %s failed", rid)
            self.try_refresh(rid)
            if prior:
                self.refresh_hand_warning(prior)
            self.refresh_list()

        return r, follow_up

    def comment(self, rec, user, words, answer_id, pictures=(), *, comment_version=None):
        """Keep the dashboard comment, with a copy in the card's Slack thread if it has one. The event uses the
        Slack post's id so the dashboard shows the line once. A signed reply to a message stays on its original
        version and the record addresses it. Other replies follow the card's state.
        Slack refusing the post refuses the comment, in Slack's words. Posted once, however many passes carry the
        answer and across a restart (post_comment), and the post's id is kept in the hub's own folder until the write
        that carries the comment out lands (store.comment_post), so a pass whose write couldn't be made, the record down
        or the hub restarted between the two, writes it on a later pass with that same post and posts nothing again.

        His pictures (the pod dashboard's picture store names, up to 10; its rule 18.12) are fetched from the record,
        sent to Slack as the hub's own files, and shown in the same post under his words; the asker is told to open each
        one with `pd picture <name>` with his reply."""
        rid = rec["id"]
        if not rec.get("thread_ts") and core.VIA.get() == "dashboard":
            # The record already holds the answer and pictures. There is no
            # provider message to post, identify, react to, or copy back.
            store.update(rid, lambda r: core.take_replies(r, [(None, words)], by=user, pictures=pictures,
                                                          comment_version=comment_version))
            return "ok", self.refresh_list
        version = comment_version if comment_version is not None else len(rec["versions"])
        name = core.answerer(rec, {"by": user, "version": version})
        images = [p for p in pictures if not cards.is_video(p)]
        videos = [p for p in pictures if cards.is_video(p)]
        text = f"💬 {cards.esc(name)} replied on the card:" + (f"\n{cards.quoted(words)}" if words else "")
        if videos:
            public_url = (config.settings().get("public_record_url") or store.record().url).rstrip("/")
            label = f"Watch {len(videos)} videos on the card" if len(videos) > 1 else "Watch video on the card"
            text += f"\n▶️ <{public_url}/#/thing/{rid}|{label}>"
        ts, refused = self.post_comment(rec, answer_id, text, images)
        if refused:
            return refused, None
        def apply(r):
            dm = (core.conversation_send(r)
                  if comment_version is None and user == config.card_target(r)["approver"] else None)
            return core.take_replies(r, [(ts, words)], by=user, pictures=pictures, comment_version=comment_version), dm
        try:
            kind, dm = store.update(rid, apply)
        except store.Refused:   # the record refused the write: the answer is refused, and no pass comes back to it
            store.forget_comment_post(answer_id)
            raise
        store.forget_comment_post(answer_id)
        log.info("%s: comment from %s on the pod dashboard -> %s", rid, name, kind)

        def follow_up():
            if comment_version is None:
                self.copy_to_source(store.load(rid), words, f"answer:{answer_id}", store.now(), name)
                core.post_to_teammate(rid, dm, text)
            if store.load(rid).get("card_dirty"):
                self.try_refresh(rid)
            self.refresh_list()
        return "ok", follow_up

    @staticmethod
    def post_comment(rec, answer_id, text, images):
        """The comment's post in the card's thread, made once for its answer: (its Slack id, None), or (None, Slack's
        refusal in its words). Before posting, a pass takes the answer's entry in the hub's folder with a mark naming
        this run of the hub and when; the entry holds the post's id once Slack gives it. A pass that finds the entry
        uses the id kept there, and leaves the answer waiting while this run is posting it. A mark an earlier run left
        (it stopped between the post and keeping the id) or a post Slack gave no answer to is settled from the thread
        itself: the hub's own post of these words since the mark is the comment's post, and with none it is posted."""
        rid = rec["id"]
        since = f"{time.time():.6f}"
        mark = f"posting:{PROCESS}:{since}"
        kept = store.claim_comment_post(answer_id, mark)
        while kept is not None and kept.startswith("posting:"):
            _, run, then = kept.split(":", 2)
            if run == PROCESS:
                raise Unsettled(f"answer {answer_id} is being posted by another pass")
            found = next((m["ts"] for m in slackapi.replies(rec["thread_ts"], oldest=then, **config.channel_args(rec))
                          if m.get("ts") != rec["thread_ts"] and m.get("bot_id") == slackapi.bot_id()
                          and m.get("text") == text), None)
            kept = store.claim_comment_post(answer_id, found or mark, replacing=kept)
            if kept is None and found:
                return found, None
        if kept is not None:
            return kept, None   # posted by an earlier pass whose write didn't land
        try:
            # This pass holds the entry. A pass that carried the answer out lets its entry go once its write lands, so
            # the record says whether that happened after this pass read the waiting answers.
            code, status = store.record().answer_status(answer_id)
            if code != 200 or status.get("carried_at") or status.get("refused"):
                raise Unsettled(f"answer {answer_id} was carried out or refused by another pass")
        except Exception:
            store.forget_comment_post(answer_id, only=mark)
            raise
        try:
            if images:
                files = [slackapi.upload_private_picture(store.record().picture(picture), picture, f"Picture {n}")
                         for n, picture in enumerate(images, 1)]
                blocks = [cards.md(part) for part in sections(text)] + [
                    cards.picture(file, f"Picture {n}") for n, file in enumerate(files, 1)]
                post = lambda: slackapi.post(blocks, text, thread_ts=rec["thread_ts"], **config.channel_args(rec))
            else:
                post = lambda: slackapi.note(rec["thread_ts"], text, **config.channel_args(rec))
        except Exception as e:
            store.forget_comment_post(answer_id, only=mark)
            return None, slack_refusal(rid, e)
        try:
            ts = post()
        except Exception as e:
            if getattr(e, "response", None) is None:   # Slack gave no answer: the post may have gone
                store.claim_comment_post(answer_id, f"posting:ended:{since}", replacing=mark)
                raise Unsettled(f"answer {answer_id}: whether its post reached Slack is not known yet ({e})") from e
            store.forget_comment_post(answer_id, only=mark)
            return None, slack_refusal(rid, e)
        store.claim_comment_post(answer_id, ts, replacing=mark)
        return ts, None

    def mark_refused(self, answer_id, words):
        """Mark the answer refused with these words, or raise Unsettled when the record has it carried out or refused
        already: another pass got to it first, and its outcome stands."""
        try:
            store.record().refuse(answer_id, words)
        except store.Refused as e:
            raise Unsettled(f"answer {answer_id} was carried out or refused by another pass ({e})") from e

    def waiting_cards(self, card=None):
        cards = collections.defaultdict(list)
        timeout = store.ANSWER_RECORD_TIMEOUT.set(CARRY_RECORD_TIMEOUT)
        try:
            waiting = store.record().answers() if card is None else store.record().answers(card)
        finally:
            store.ANSWER_RECORD_TIMEOUT.reset(timeout)
        for answer in waiting:
            cards[answer["card"]].append(answer)
        return cards

    def carry_waiting(self):
        for rid, answers in self.waiting_cards().items():
            self.carry_card(rid, answers)

    def carry_card(self, rid, answers=None, *, through=None):
        """Only one pass handles a card at a time. A giver reads the queue after it gets the card, so it sees all
        earlier answers even if a background pass was already handling the card when the giver's answer was saved."""
        with self.answer_lock:
            if through is not None:
                self.answer_lock.wait_for(lambda: rid not in self.carrying_cards, timeout=5)
            if rid in self.carrying_cards:
                return False
            self.carrying_cards.add(rid)
        timeout = store.ANSWER_RECORD_TIMEOUT.set(CARRY_RECORD_TIMEOUT)
        try:
            if answers is None:
                answers = self.waiting_cards(rid).get(rid, [])
            if through is not None:
                answers = [a for a in answers if a["id"] <= through]
            return self.carry_in_order(answers)
        finally:
            store.ANSWER_RECORD_TIMEOUT.reset(timeout)
            with self.answer_lock:
                self.carrying_cards.remove(rid)
                self.answer_lock.notify_all()

    def carry_in_order(self, answers):
        for a in answers:
            with self.answer_lock:
                settled = a["id"] in self.outcomes
            if settled:
                continue
            started = time.monotonic()
            taken_at = a.get("taken_at")
            log.info("carrying answer %s on %s v%s via %s, saved %s", a["id"], a["card"], a["version"],
                     a["via"], taken_at)
            try:
                try:
                    outcome = self.carry(a)
                except store.Refused as refused:   # the record refused the write that would carry it out
                    outcome = str(refused)
                    self.mark_refused(a["id"], outcome)
                    log.warning("the record refused carrying out answer %s on %s: %s", a["id"], a["card"], refused)
                except FileNotFoundError:   # the card was taken out of the store since
                    outcome = self.REFUSED["gone"]
                    self.mark_refused(a["id"], outcome)
            except Unsettled as unsettled:
                log.info("answer %s on %s left waiting: %s", a["id"], a["card"], unsettled)
                code, status = store.record().answer_status(a["id"])
                if code == 200 and (status.get("carried_at") or status.get("refused")):
                    continue
                return False
            log.info("settled answer %s on %s in %.3fs (%s)", a["id"], a["card"], time.monotonic() - started,
                     "refused" if outcome else "applied")
            with self.answer_lock:
                self.outcomes[a["id"]] = outcome
                while len(self.outcomes) > 1000:
                    self.outcomes.popitem(last=False)
        return True

    def give(self, answer):
        """An answer given on this hub or sent to it (the deputy's call, one an agent records, its own timers): taken by
        the record, then carried out. A directive's caller polls for the outcome separately."""
        taken = store.record().take(answer)
        if answer["via"] == "directive":
            self.answers_waiting.set()
            return taken
        aid = taken["answer"]
        try:
            self.carry_card(answer["card"], through=aid)
        except store.StoreError as error:
            log.warning("answer %s was saved; carrying it now failed: %s", taken["answer"], error)
        with self.answer_lock:
            if aid in self.outcomes:
                if refused := self.outcomes[aid]:
                    raise store.Refused(refused)
                return "ok"
        self.answers_waiting.set()
        timeout = store.ANSWER_RECORD_TIMEOUT.set(CARRY_RECORD_TIMEOUT)
        try:
            code, status = store.record().answer_status(aid)
        except store.StoreError:
            code, status = 0, {}
        finally:
            store.ANSWER_RECORD_TIMEOUT.reset(timeout)
        if code == 200:
            if refused := status.get("refused"):
                raise store.Refused(refused)
            if status.get("carried_at"):
                return "ok"
        waiting = f"Answer {aid} was saved on {answer['card']}."
        raise store.StoreError(f"{waiting} The record has not confirmed that it was applied.")

    def give_own(self, rec, what, key):
        """The hub's own answer on its timer: a deadline passed, or a hand-off not answered in time."""
        try:
            self.give({"card": rec["id"], "version": len(rec["versions"]), "what": what, "via": "timer", "key": key})
        except store.Refused as refused:
            log.info("%s: the record took no %s: %s", rec["id"], what, refused)
        except store.StoreError as error:
            log.warning("%s: could not carry out %s: %s", rec["id"], what, error)

    def carrier(self):
        """Carries out the waiting answers each time the record says a card changed, and at least every sweep, so an
        answer whose carrying out couldn't reach the record is carried out once it can."""
        running = {}
        retry_at = {}
        self.answers_waiting.set()
        with ThreadPoolExecutor(max_workers=CARRY_WORKERS, thread_name_prefix="approval-card") as workers:
            while not self.stop.is_set():
                delay = self.s["sweep_seconds"]
                if retry_at and len(running) < CARRY_WORKERS:
                    delay = min(delay, max(0, min(retry_at.values()) - time.monotonic()))
                self.answers_waiting.wait(delay)
                self.answers_waiting.clear()
                for rid, future in list(running.items()):
                    if not future.done():
                        continue
                    del running[rid]
                    try:
                        if future.result():
                            continue
                    except store.StoreError as error:
                        log.warning("answers on %s left waiting: %s", rid, error)
                    except Exception:
                        log.exception("carrying out answers on %s failed", rid)
                    retry_at[rid] = time.monotonic() + CARRY_RETRY_SECONDS
                if self.stop.is_set() or len(running) == CARRY_WORKERS:
                    continue
                try:
                    cards = self.waiting_cards()
                except Exception as error:
                    if self.record_outage is not None:
                        self.record_outage.observe(error)
                    if isinstance(error, store.StoreError):
                        log.warning("looking for waiting answers: %s", error)
                    else:
                        log.exception("looking for waiting answers failed")
                    self.stop.wait(CARRY_RETRY_SECONDS)
                    self.answers_waiting.set()
                    continue
                if self.record_outage is not None:
                    self.record_outage.observe()
                now = time.monotonic()
                retry_at = {rid: at for rid, at in retry_at.items() if rid in cards and at > now}
                for rid, answers in cards.items():
                    if rid in running or rid in retry_at:
                        continue
                    future = workers.submit(self.carry_card, rid, answers)
                    running[rid] = future
                    future.add_done_callback(lambda _: self.answers_waiting.set())
                    if len(running) == CARRY_WORKERS:
                        break

    def hear(self):
        """The record's stream of changes: a card changed (an answer may be waiting), a line was said in a card's thread
        in Slack (it is read now), or a change to no card (who may answer or the deputy may have changed). A stream
        that is cut comes back from the last change it had."""
        after = None
        while not self.stop.is_set():
            try:
                for event_id, change in store.record().changes(after):
                    after = event_id
                    if change is None:   # the stream's start: what was taken while nobody listened waits too
                        config.forget_lists()
                        self.answers_waiting.set()
                        self.queue_record_notice(None)
                    elif change["thing"] is None:
                        config.forget_lists()
                        self.queue_record_notice(None)
                    elif change["kind"] == "approval":
                        if change.get("what") == "answer taken":
                            log.info("heard answer taken on %s at record event %s", change["thing"], event_id)
                        self.answers_waiting.set()
                        if change.get("what") == "said":
                            self.queue_record_notice(change["thing"])
                    if self.stop.is_set():
                        return
            except store.StoreError as e:
                log.warning("%s; hearing it again", e)
            except Exception:
                log.exception("hearing the record's changes failed")
            self.stop.wait(1)

    def queue_record_notice(self, rid):
        with self.record_notice_lock:
            self.record_notices.add(rid)
            self.record_notice_lock.notify()

    def read_record_notice(self):
        """Read the latest list or thread off the stream so an unrelated lookup cannot delay the next answer wake."""
        with self.record_notice_lock:
            if not self.record_notice_lock.wait_for(lambda: self.record_notices, timeout=1):
                return
            rid = self.record_notices.pop()
        if rid is None:
            self.lists_changed()
        else:
            self.card_thread_changed(rid)

    def card_thread_changed(self, rid):
        """A line was said in a card's Slack thread: the record keeps a card's thread on the card itself, so a new line
        is a change to the card that says "said". The thread is read now rather than in its turn. Until November 21,
        2026 the record kept a card's thread as a thread of its own, and when it folded them into their cards this
        hub, which read a thread at once only on a change to a thread, read his lines in the cards' threads up to two
        hours late."""
        rec = store.load(rid)
        if rec.get("thread_ts"):
            with self.poke_lock:
                self.poke.add((config.card_target(rec)["channel"], rec["thread_ts"]))

    def lists_changed(self):
        """Who may answer is read again; when auto-approval was switched (or the morning summary is stale on
        startup/reconnect), the morning summary shows the saved state."""
        config.forget_lists()
        d = store.deputy()
        live = bool(d and d.get("live"))
        was, self.deputy_live = self.deputy_live, live
        at = store.parse(d["live_since"]) if live and d.get("live_since") else store.now()
        if was is not None and was != live:
            log.info("auto-approval %s in the record", "on" if live else "paused")
            self.redraw_summary(live, at)
        elif was is None and d is not None:
            self.redraw_summary(live, at, only_if_stale=True)

    @staticmethod
    def _summary_live(summary):
        for b in summary.get("blocks") or []:
            if b.get("block_id") == "deputy":
                for el in b.get("elements") or []:
                    val = el.get("value") if isinstance(el, dict) else None
                    if val == "deputy|0|pause":
                        return True
                    if val == "deputy|0|live":
                        return False
        return None

    def redraw_summary(self, live, at, *, only_if_stale=False):
        """The deputy's summary under the newest morning list, with the other button and who switched it when."""
        st = digest.load_state()
        if not st:
            return
        try:
            summary = next((m for m in slackapi.history(st["ts"])
                            if any(b.get("block_id") == "deputy" for b in m.get("blocks") or [])), None)
            if not summary:
                return
            if only_if_stale and self._summary_live(summary) == live:
                return
            if only_if_stale:
                log.info("reconciling stale deputy summary %s to %s", summary["ts"], "on" if live else "paused")
            slackapi.update(summary["ts"], digest.switched(summary["blocks"], live, at), summary.get("text") or "")
        except Exception as e:
            log.warning("redrawing the deputy's summary failed: %s", e)

    def keep_views(self):
        """Every card whose versions aren't yet kept with their pop-ups gets them, once: the write draws them. Newest
        first, since those are the cards still open: on the hub's first start every card lacks them, drawing all
        takes about 20 seconds, and a pop-up button the record keeps nothing for is refused until then."""
        while not self.stop.is_set():
            try:
                store.all_records(shared=True)
                lacking = store.record().without_views()
                break
            except store.StoreError as e:
                log.warning("waiting for the record to check missing pop-ups: %s", e)
                self.stop.wait(30)
        else:
            return
        for rid in sorted(lacking, reverse=True):
            try:
                store.update(rid, lambda r: None)
            except store.StoreError as e:
                log.warning("keeping %s's pop-ups failed: %s", rid, e)
        if lacking:
            log.info("kept the pop-ups of %d cards' versions in the record", len(lacking))

    # ----- run -----

    def alarm(self):
        """The hub, every 30 seconds: an answer this tool has failed to deliver is said in the alarm channel and to the
        agent that owns the tool. From November 12 to 15, 2026 one machine's deliveries all failed; the card threads were
        told "delivery crashed; see the log", which reached the approver and nobody who could fix it."""
        alarm = self.s.get("alarm")
        if not alarm:
            return
        records = store.all_records(shared=True)
        now = store.now()
        record_failure = self.alarm_unposted(alarm, records, now)
        routes = self.due_routes(store.delivery_records(records))
        overdue = core.overdue(records, now, routes)
        decisions = store.decision_routes([
            {"card": rec["id"], "ref": item["ref"]} for rec, item, _ in overdue if item["kind"] == "decision"
        ], from_record=True, warnings=True)
        for rec, item, reason in overdue:
            if rec.get("test") and not config.is_test_run():
                continue
            rid, ref = rec["id"], item["ref"]
            key = f"{rid}:{ref}"
            delivery_route = routes.get(key) or {}
            route = decisions.get(key) or delivery_route
            if (route or {}).get("obsolete"):
                continue
            held = delivery_route.get("reply_contact_needs_correction") is True

            def mark(r):
                i = next(i for i in r["outbox"] if i["ref"] == ref)
                if held:
                    if not core.waiting_for_reply_contact(r, i, delivery_route):
                        return None
                elif (route or {}).get("registered_asker"):
                    target = core.registered_asker_destination(r, i, route)
                    if i.get("alarmed_at") or not target or i.get("registered_asker_wake") == target:
                        return None
                elif (i.get("alarmed_at") or i.get("delivered_at") or i.get("seen_by_agent")
                        or i.get("acked_at") or i.get("waiting_for_agent")
                        or (not i.get("last_error") and not i.get("inbox_only")
                            and (i.get("sent_at") or i.get("typed_at")))):
                    return None
                i["alarmed_at"] = store.iso(now)
                return r, i

            marked = store.update(rid, mark)   # saved before anything is sent, so a crash never repeats an alarm
            if not marked:
                continue
            r, i = marked
            age = int((now - store.parse(i["created"])).total_seconds())
            target = core.registered_asker_destination(r, i, route)
            machine = target["machine"] if target else core.machine_of(r)
            name = i.get("answerer") or core.who(r)
            line = lambda: (f"🚨 {name}'s answer on {rid} ({core.one_line(r['title'])}) hasn't reached "
                            f"{core.one_line(r['agent'])} after {age} seconds: {core.one_line(reason)}."
                            # A card made without a Slack post has no thread to link (AP-1942, November 21, 2026).
                            + (f" {slackapi.message_url(r['thread_ts'], **config.channel_args(r))}" if r.get("thread_ts") else ""))
            paragraph = (f"This is an alarm from the approvals service on the hub, not a person. "
                         f"{name}'s answer on {rid} ({core.one_line(r['title'])}) has not reached "
                         f"{core.one_line(r['agent'])} on {machine}: {core.one_line(reason)}. "
                         f"The answer is safe on the hub and will be typed in as soon as delivery works, "
                         f"or handed over when the agent runs `approvals inbox`. "
                         f"Look at {machine}'s ~/.approvals/logs/listener.log.")
            if held:
                paragraph = (f"{name}'s answer on {rid} ({core.one_line(r['title'])}) is waiting. "
                             f"The card's saved reply contact needs correcting before the answer can reach "
                             f"{core.one_line(r['agent'])}.")
            scope = {} if held else core.alarm_decision_scope(r, i, route)
            failure = self.say_alarm(alarm, rid, ref, line, paragraph, machine, scope)
            if record_failure is None:
                record_failure = failure
        if record_failure is not None:
            raise record_failure

    def alarm_unposted(self, alarm, records, now):
        """A card saved more than UNPOSTED_ALARM_MINUTES ago that never reached Slack, said once. Its submitter was told
        nothing when its own process died mid-submit, and the approver can't see it: AP-6879 to AP-6882 sat that way
        for up to an hour on December 16, 2026. Returns the first failure to raise, as alarm() does."""
        failure = None
        cutoff = now - timedelta(minutes=UNPOSTED_ALARM_MINUTES)
        for r in records:
            rid = r["id"]
            if (r["status"] != "pending" or r.get("thread_ts") or r.get("test") or rid in self.unposted_alarmed
                    or not r.get("created") or store.parse(r["created"]) > cutoff):
                continue
            self.unposted_alarmed.add(rid)
            minutes = int((now - store.parse(r["created"])).total_seconds() // 60)
            machine = core.machine_of(r)
            seat = pods.name((r.get("reach") or {}).get("seat")) or core.one_line(r["agent"])
            about = next((a for v in reversed(r.get("versions") or []) if (a := v.get("card", {}).get("about"))), None)
            who = ", ".join(x for x in (seat, r.get("asker"), f"about {about}" if about else None) if x)
            line = lambda: (f"🚨 {rid} ({core.one_line(r['title'])}) from {who} was created {r['created']} "
                            f"({minutes} minutes ago) and never reached Slack, so the approver can't see it.")
            paragraph = (f"This is an alarm from the approvals service on the hub, not a person. {rid} "
                         f"({core.one_line(r['title'])}) from {who}, on {machine}, was created {r['created']} "
                         f"({minutes} minutes ago) and never reached Slack, so the approver can't see it. From "
                         f"{seat}'s session, `approvals recover {rid}` attaches its Slack post if there is one, or says "
                         f"how to withdraw it and submit the same card again.")
            log.warning("%s never reached Slack after %d minutes (from %s)", rid, minutes, who)
            failure = failure or self.say_alarm(alarm, rid, "unposted", line, paragraph, machine, {})
        return failure

    def say_alarm(self, alarm, rid, ref, line, paragraph, machine, scope):
        """Say one alarm by the hub's alarm route: the alarm channel (line() draws its line), then the record or the wake
        command. Returns the failure for the caller to raise once its pass is done, or None."""
        if alarm.get("channel"):
            try:
                slackapi.post([], line(), channel_id=alarm["channel"])
            except Exception:
                log.exception("alarm post for %s %s failed", rid, ref)
        via = alarm.get("via")
        if via == "record":
            payload = {
                "target_seat": alarm.get("target_seat"),
                "backup_seat": alarm.get("backup_seat"),
                "message": paragraph,
                "card_id": rid,
                "machine": machine,
                **scope,
            }
            try:
                rec_store = store.record()
                if not rec_store:
                    raise store.StoreError("alarm.via is 'record' but record_url is not configured")
                rec_store.alarm(payload)
            except Exception as e:
                log.exception("alarm record post for %s %s failed", rid, ref)
                return e
        elif via is None:
            if alarm.get("wake"):
                try:
                    cmd = [os.path.expanduser(alarm["wake"][0]), *alarm["wake"][1:]]
                    subprocess.run(cmd, input=paragraph, text=True, timeout=60, check=True)
                except Exception:
                    log.exception("alarm wake for %s %s failed", rid, ref)
        else:
            err = config.ConfigError(f"unknown alarm.via: {via!r}")
            log.error("alarm for %s %s failed: %s", rid, ref, err)
            return err
        return None

    def loop(self, every, fn):
        while not self.stop.is_set():
            try:
                fn()
            except store.StoreError as e:
                log.warning("%s: %s", fn.__name__, e)
            except Exception:
                log.exception("%s failed", fn.__name__)
            self.stop.wait(every)

    def quiet(self, client, now=None):
        """Seconds since the last pong, or since this listener first saw the current session."""
        now = time.time() if now is None else now
        cur = client.current_session
        seen, since = getattr(self, "_conn", (None, now))
        if cur is not seen:
            since = now
        self._conn = (cur, since)
        return now - max(since, getattr(cur, "last_ping_pong_time", None) or 0)

    def unheard(self, client, now=None):
        """Seconds the current connection has gone without Slack's hello, or 0 once it has said it.

        Slack says hello on every connection it will send events on. One it never greets is open, answers every
        ping, and carries nothing: on November 14, 2026 another app of ours sat on one for eight hours and heard
        no message. A message can be read back later; a button press on a card cannot."""
        now = time.time() if now is None else now
        cur, since = getattr(self, "_conn", (None, now))   # kept by quiet(), which every pass calls first
        return 0 if getattr(self, "_hello", None) is cur else now - since

    def hub_threads(self):
        return [
            threading.Thread(target=self.loop, args=(5, self.poll_once), daemon=True),
            threading.Thread(target=self.loop, args=(1, self.retry_redraws), daemon=True),
            *(threading.Thread(target=self.redraw_worker, daemon=True) for _ in range(REDRAW_WORKERS)),
            threading.Thread(target=self.loop, args=(self.s["sweep_seconds"], self.sweep), daemon=True),
            threading.Thread(target=self.loop, args=(5, self.deliver_due), daemon=True),
            threading.Thread(target=self.loop, args=(30, self.alarm), daemon=True),
            threading.Thread(target=self.loop, args=(5, self.lists), daemon=True),   # answers an ask within seconds
            threading.Thread(target=self.delivery_worker, daemon=True),
            threading.Thread(target=self.loop, args=(3, self.confirm_typed), daemon=True),
        ]

    def run_from_record(self):
        """The hub of a workspace whose cards the record keeps: no Slack connection; every answer from the record."""
        if config.file_settings().get("hub"):
            from . import hub
            hub.serve(carrier=self.give, due_routes=self.due_routes)
        log.info("hearing answers from the record; not connected to Slack")
        self.record_outage = RecordOutage((self.s.get("alarm") or {}).get("channel"))
        threads = [threading.Thread(target=self.hear, daemon=True), threading.Thread(target=self.carrier, daemon=True),
                   threading.Thread(target=self.loop, args=(0, self.record_outage.process_observation), daemon=True),
                   threading.Thread(target=self.loop, args=(0, self.read_record_notice), daemon=True),
                   threading.Thread(target=self.keep_views, daemon=True), *self.hub_threads()]
        for t in threads:
            t.start()
        try:
            while not self.stop.is_set():
                time.sleep(1)
        finally:
            self.stop.set()

    def run(self):
        if not config.is_hub():
            return self.run_delivery()
        if store.record():
            return self.run_from_record()
        if config.settings().get("hub"):
            from . import hub
            hub.serve()
        sm = SlackConnection(app_token=config.app_token(), web_client=slackapi.client())
        sm.socket_mode_request_listeners.append(self.on_socket)
        sm.on_message_listeners.append(
            lambda raw: '"type":"hello"' in raw[:40] and setattr(self, "_hello", sm.current_session))
        sm.connect()
        log.info("connected to Slack; watching %s", ", ".join(sorted({t["channel"] for t in config.targets().values()})))
        threads = self.hub_threads()
        for t in threads:
            t.start()
        try:
            while not self.stop.is_set():
                time.sleep(1)
                quiet = self.quiet(sm)
                if quiet <= QUIET and self.unheard(sm) <= HELLO:
                    continue
                # Slack's client reconnects a closed connection itself. It never doubts one that has had no pong
                # yet, or one Slack never greeted, so those are replaced here, the client's own way: a new
                # address, under its lock.
                if quiet > QUIET:
                    log.warning("no answer from Slack for %s seconds; reconnecting", int(quiet))
                else:
                    log.warning("no hello from Slack on this connection in %s seconds, so it carries nothing; reconnecting", HELLO)
                try:
                    sm.connect_to_new_endpoint(force=True)
                except Exception:
                    log.exception("reconnecting to Slack failed")
        finally:
            self.stop.set()
            sm.close()

    def run_delivery(self):
        log.info("delivering answers to the sessions on %s; the records and Slack connection are on %s", self.me, config.hub())
        threads = [threading.Thread(target=self.loop, args=(FETCH_SECONDS, self.fetch), daemon=True),
                   threading.Thread(target=self.delivery_worker, daemon=True),
                   threading.Thread(target=self.loop, args=(3, self.confirm_typed), daemon=True)]
        for t in threads:
            t.start()
        try:
            while not self.stop.is_set():
                time.sleep(1)
        finally:
            self.stop.set()


def main():
    config.ensure_dirs()
    handler = logging.handlers.RotatingFileHandler(config.LOGS / "listener.log", maxBytes=5_000_000, backupCount=3)
    logging.basicConfig(level=logging.INFO, handlers=[handler, logging.StreamHandler()],
                        format="%(asctime)s %(levelname)s %(message)s")
    Listener().run()
