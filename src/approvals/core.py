"""What happens to a request: decisions, replies, deadlines, card refreshes, messages to the agent."""
import contextvars
import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from functools import partial
from time import monotonic
from zoneinfo import ZoneInfo

from . import cards, config, pods, slackapi, store


# Where the answer being handled was given: Slack, or the pod dashboard (`approvals press`). The record is the same
# either way; only the messages that say where it came from name the place.
VIA = contextvars.ContextVar("via", default="Slack")


def said_in():
    return "on the pod dashboard" if VIA.get() == "dashboard" else "in Slack"


def who(rec):
    return config.card_target(rec)["approver_name"]

def can_answer(rec, user, *, allow_workspace_team=True):
    if user == config.card_target(rec)["approver"]:
        return True
    if allow_workspace_team:
        s = config.settings()
        if s["team_answers_any"] and (user == s["approver"] or any(p["user"] == user for p in s["team"].values())):
            return True
    send = cards.also_on(rec, len(rec.get("versions", [])))
    return bool(send and send["user"] == user and (send.get("handed") or send.get("sent_at"))
                and not (send.get("handed_back_at") or send.get("skipped")))


def answerer(rec, answer):
    return cards.teammate(rec, answer) or who(rec)


def _approval_by(rec, answer):
    if answer.get("where") == "deputy":
        return "deputy", answer.get("by") or "the deputy"
    if member := cards.teammate(rec, answer):
        return "teammate", member
    return "approver", who(rec)


def resolved_decision(rec):
    """What this card actually approved, and who gave the approval."""
    d = rec.get("decision") or {}
    if rec.get("taken_back"):
        name = answerer(rec, d)
        return dict(kind="unapproved", name=name, text=f"declined by {name} (took back the auto-approval)")

    status = rec.get("status") or "unknown"
    where = d.get("where") or ""
    verdict = d.get("verdict") or status
    # A 'rows' decision records the last person to answer, who may not have approved anything.
    if not d or (where == "rows" and verdict == "approved"):
        parts = [a for a in (rec.get("answers") or {}).values() if a.get("verdict") in ("approved", "chose")]
        if parts and all(a.get("where") == "deputy" for a in parts):
            name = next((a["by"] for a in parts if a.get("by")), "the deputy")
            return dict(kind="deputy", name=name, text=f"parts approved for {who(rec)} by his deputy, {name} (deputy)")
        approved = dict.fromkeys(_approval_by(rec, a) for a in parts)
        if len(approved) == 1:
            (kind, name), = approved
            return dict(kind=kind, name=name, text=f"parts approved by {name}")
        if approved:
            names = ", ".join(f"{name} (deputy for {who(rec)})" if kind == "deputy" else name
                              for kind, name in approved)
            return dict(kind="several", name=None, text=f"parts approved by {names}")
        if not d:
            return dict(kind="unapproved", name=None, text=status)

    source = f" ({where})" if where else ""
    if verdict == "approved":
        kind, name = _approval_by(rec, d)
        text = (f"approved for {who(rec)} by his deputy, {name} (deputy)" if kind == "deputy"
                else f"approved by {name}{source}")
        return dict(kind=kind, name=name, text=text)
    name = (d.get("by") or "the deputy") if where == "deputy" else answerer(rec, d)
    return dict(kind="unapproved", name=name, text=verdict if verdict == "expired" else f"{verdict} by {name}{source}")


def approved_by_text(rec):
    return resolved_decision(rec)["text"]


def card_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for v in value.values():
            yield from card_strings(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            yield from card_strings(v)


def cited_cards(draft, skip_id=None):
    draft = {k: v for k, v in draft.items() if k != "continues"}
    prefix = config.settings()["id_prefix"]
    pattern = re.compile(rf"\b{re.escape(prefix)}-(\d+)\b", re.I)
    ids = dict.fromkeys(f"{prefix}-{digits}" for value in card_strings(draft) for digits in pattern.findall(value))
    cited = []
    for cid in ids:
        if skip_id and cid.casefold() == skip_id.casefold():
            continue
        try:
            rec = store.load(cid)
        except (store.StoreError, OSError, KeyError) as e:
            cited.append(dict(id=cid, missing=True, error=str(e)))
        else:
            cited.append(dict(id=cid, title=card(rec).get("title") or rec.get("title") or "",
                              status=rec.get("status"), decision=resolved_decision(rec)))
    return cited


FINAL = store.SETTLED
CLOSED = {"approved", "declined", "done", "withdrawn"}   # a reply now is about a settled request
REPLIES = {"feedback", "answer", "comment"}
SKIP_ON_DONE = {"decision", "again", "handed", "expired"}  # never suppresses new human REPLIES
REQUESTER_INBOX_NOTICES = {"taken_back", "expired", "bounced", "again", "handed"}
ASKER_NOTICES = REPLIES | {"decision"} | REQUESTER_INBOX_NOTICES


def one_line(s):
    return " / ".join(part.strip() for part in str(s).splitlines() if part.strip())


def enqueue(rec, kind, text, react_ts=None, to=None, member=None, by=None, decision_event=None):
    """A message for the agent that asked, or with to="reviewer" for the session reviewing the card's type, or
    to="deputy" for the deputy."""
    delivery = {"kind": kind, "to": to}
    if replies_in_record(rec, delivery) and not needs_job_route(rec, delivery):
        return
    ref = secrets.token_hex(3)
    if member:
        send = cards.also_on(rec, len(rec["versions"]))
        if send and send["user"] == by and (send.get("handed") or send.get("sent_at")):
            first = f"{who(rec)} handed this card to {member}" if send.get("handed") else f"The card also went to {member}"
        elif by == config.target()["approver"]:
            first = f"{member} is the workspace's default approver"
        else:
            first = f"{member} is on {who(rec)}'s team"
        text += (f" {first}, and {member}'s answer counts as {who(rec)}'s, "
                 "for this card.")
    if kind not in REPLIES:
        for existing in rec.get("outbox", []):
            if (not existing.get("delivered_at") and not existing.get("seen_by_agent")
                    and existing.get("kind") == kind and existing.get("to") == to
                    and existing.get("decision_event") == decision_event
                    and existing.get("text", "").rsplit(" (ref ", 1)[0] == text):
                return existing["ref"]
    rec.setdefault("outbox", []).append({
        "ref": ref, "kind": kind, "text": f"{text} (ref {ref})", "created": store.iso(),
        "react_ts": react_ts, "attempts": 0, "next_try": store.iso(), "delivered_at": None,
        "noted_failure": False, "seen_by_agent": False,
        "needs_ack": not to and kind not in ("expired", "review", "deputy", "handed", "again"), "acked_at": None, "ack_warned": False,
        **({"to": to} if to else {}),
        **({"answerer": member} if member else {}),
        **({"decision_event": decision_event} if decision_event is not None else {}),
    })
    return ref


def tell_deputy(rec, news, *, kind="deputy"):
    """Every card reaches the deputy, which makes its own call on each: when it's posted, at each new version, with
    everything the approver says or does on it other than a plain yes (which it reads from the record), and when its
    agent withdraws it. Nothing waits on the deputy. TEST cards reach only a deputy set up in a test run, and the
    deputy's own cards don't come back to it."""
    d = store.deputy()
    if rec.get("target") is not None or not d or bool(rec.get("test")) != bool(d.get("test")):
        return
    if deputy_asked(d, rec):
        return
    enqueue(rec, kind, f"{head(rec)} {news}", to="deputy")


def appointed_deputy(role):
    return bool(role and role.get("member") and role.get("actor"))


def deputy_destination(role):
    """The currently registered tab for the record's appointed deputy."""
    if not appointed_deputy(role):
        return None
    address = role["reach"]
    target = {"member": role["member"], "seat": role["actor"], "machine": address.get("machine"),
              "terminal_sha256": address.get("terminal_sha256"), "pane": address.get("herdr_pane"),
              "provider_session": address.get("session_id")}
    return target if all(target.values()) else None


def deputy_asked(role, rec):
    address = role["reach"].get("session_id")
    native = appointed_deputy(role)
    if native and rec.get("asker"):
        return rec["asker"] == role["member"]
    return (bool(address) or not native) and (rec.get("reach") or {}).get("session_id") == address


def ensure_submitted(rec):
    """Idempotently record the initial 'submitted' event and enqueue reviewer + deputy notifications.
    Returns True if anything was added, False if already recorded."""
    if not (rec.get("id") and rec.get("versions") and rec.get("agent") and rec.get("type")):
        return False
    changed = False
    if not any(e.get("kind") == "submitted" for e in rec.get("events") or ()):
        store.event(rec, "submitted")
        changed = True
    if not any(i.get("to") == "reviewer" for i in rec.get("outbox") or ()):
        before = len(rec.get("outbox") or ())
        tell_reviewer(rec, f"{rec['agent']} posted it for {who(rec)}'s answer. Your read goes in its thread with "
                           f"`approvals note {rec['id']} --file <note.md>`; he may answer first, and nothing waits on it.",
                      kind="posted")
        if len(rec.get("outbox") or ()) > before:
            changed = True
    if not any(i.get("to") == "deputy" for i in rec.get("outbox") or ()):
        before = len(rec.get("outbox") or ())
        tell_deputy(rec, f"a {rec['type']} card from {rec['agent']}, posted for {who(rec)}'s answer. {make_your_call(rec)}",
                    kind="posted")
        if len(rec.get("outbox") or ()) > before:
            changed = True
    return changed


def make_your_call(rec):
    rid = rec["id"]
    n = len(rec["versions"])
    send = cards.also_on(rec, n)
    if send and send.get("handed"):
        name = send["name"]
        also = f" {who(rec)} handed this card to {name}, so --his leaves it with {name}; --also is not taken."
    else:
        also = also_instruction(rec.get("target"))
    call = f"approvals call {rid} --version {n}"
    return (f'Read v{n} with `approvals show {rid}` and save its pictures with `approvals pictures {rid}`. '
            f'After reviewing it, use `{call} --approve --pol <POL-id> --pol-version <n> --why "<why>"`, '
            f'`{call} --bounce --why "<what is missing>"`, or `{call} --his --why "<why>"`. '
            f'If the card has moved on, review the current version first.'
            + also + " " + one_line(cards.stands_line(cards.stands_for(rec, card(rec)))))


def also_instruction(target=None):
    team = config.settings()["team"]
    return (" Add `--also <name>` beside `--his` to also send the card to that person "
            f"({', '.join(sorted(team))}). A card sent this way waits for that person's working hours; "
            "add --urgent to send it at once when it can't.") if team and target is None else ""


def tell_reviewer(rec, news, *, kind="review"):
    """A card of a type someone reviews (the CFO, for money) reaches that session too: when it's posted, at each new
    version, and with each of the approver's answers, so its read can be in the thread before he answers. The asker's
    side doesn't change, and nothing waits on the reviewer. TEST cards reach only a reviewer set up in a test run, and
    the reviewer's own cards don't come back to it."""
    rv = store.reviewer()
    if not rv:
        return
    card_type = card(rec).get("type", rec.get("type"))
    if (card_type not in rv["types"] or bool(rec.get("test")) != bool(rv.get("test"))
            or (rec.get("reach") or {}).get("session_id") == rv["reach"].get("session_id")):
        return
    enqueue(rec, kind, f'{head(rec)} a {card_type} card from {rec["agent"]}, which you review: {news} '
                       f'`approvals show {rec["id"]}` reads it.', to="reviewer")


def where_said(where):
    return {"button": f"button {said_in()}", "pop-up": said_in(), "deputy": "auto-approval by his deputy"}.get(where, where)


def quoted_words(words, member=None):
    whose = f"{member}'s" if member else "His"
    return f' {whose} words: "{one_line(words)}".' if words else ""


def ack_step(rec, what):
    return f'First acknowledge it in the thread, in your own words, with what you understood and {what}: `approvals ack {rec["id"]} "<your acknowledgement>"`.'


ACK_LABELS = {"decision": "answer", "feedback": "reply", "answer": "answer to your question", "comment": "reply"}


def sent(item):
    """It has gone to the agent: typed into its session (stamped as typing starts, since agents often acknowledge
    before the service has seen the message in their transcript), or read from its inbox."""
    return bool(item.get("sent_at") or item.get("delivered_at") or item.get("seen_by_agent"))


def mark_acked(rec):
    """Any post of the agent's on the card (an answer, a new version, a status line, a question, a withdrawal, done)
    shows it read what it was sent, so everything sent so far counts as acknowledged. A pending bounce on a bounced
    card is also superseded even if the local listener hadn't typed it yet (CJ-2184, Dec 11, 2026)."""
    kinds = []
    now = store.iso()
    for item in rec.get("outbox", []):
        if item.get("return_owner_revision", rec.get("owner_revision", 0)) != rec.get("owner_revision", 0):
            continue
        unsent_bounce = item.get("kind") == "bounced" and rec.get("status") == "bounced"
        if item.get("needs_ack") and not item.get("acked_at") and (sent(item) or unsent_bounce):
            item["acked_at"] = now
            if actor := store.ACTOR.get():
                item["acked_by"] = actor
            if unsent_bounce and not item.get("delivered_at"):
                item["delivered_at"] = now
            kinds.append(item["kind"])
    return kinds


def acknowledge(rec, text, ts):
    """The agent posted its acknowledgement; every answer it had been sent so far counts as acknowledged. One still
    waiting to go doesn't, so it gets an acknowledgement of its own."""
    kinds = mark_acked(rec)
    store.event(rec, "ack", text=text, ts=ts, acknowledges=kinds)
    return kinds


def head(rec):
    n = len(rec["versions"])
    return f'[Approvals] {rec["id"]} v{n} "{rec["title"]}":'


def card(rec):
    return rec["versions"][-1]["card"]


def done_step(rec):
    return (f'run `approvals done {rec["id"]} "<what you did and how you checked it>"` once it is real, and post each step '
            f'before that on the card with `approvals status {rec["id"]} "<what happened>"`.')


def take_step(what, it="it"):
    """The step an approval lets the agent take. What a yes covers is the base instructions' to say; this line points there."""
    return (f'Then take {what} and the steps needed to finish {it}, as your base instructions say a yes covers '
            f'(what comes after {it} stays yours).')


def _from_note(c):
    if c.get("type") == "email":
        for fact in c.get("facts") or []:
            if isinstance(fact, (list, tuple)) and len(fact) == 2 and str(fact[0]).strip().lower() == "from":
                if value := one_line(fact[1]):
                    return f" Card From: {value} (pass --from explicitly on gws gmail +send/+reply)."
    return ""


def msg_decision(rec, verdict, where, choice=None, items=None, edited=None, member=None):
    t = cards.when(store.now())
    c = card(rec)
    name = member or who(rec)
    if verdict == "approved" and choice is not None:
        o = next(o for o in c["options"] if o["name"] == choice)
        return (f'{head(rec)} {name} picked {choice}' + (f' ("{o["title"]}")' if o.get("title") else "") + f' ({where}, {t}). '
                f'{ack_step(rec, "what you are about to do")} {take_step(f"the step the card describes for {choice}")} Then {done_step(rec)}{_from_note(c)}')
    if verdict == "approved" and items is not None:
        names = [cards.item_name(it) for it in c["items"]]
        keep = "; ".join(f"{i} {names[i - 1]}" for i in items)
        left = [f"{i} {x}" for i, x in enumerate(names, 1) if i not in items]
        what = f'approved all {len(names)} items' if not left else f'approved {len(items)} of the {len(names)} items'
        where = "Pick which in Slack" if where.startswith("picked") else where
        return (f'{head(rec)} {name} {what} ({where}, {t}). Do these: {keep}.' + (f' Leave out: {"; ".join(left)}.' if left else '')
                + f' {ack_step(rec, "what you are about to do")} Then take the steps the card describes for those items only (what comes after them stays yours), and {done_step(rec)}{_from_note(c)}')
    if verdict == "approved" and edited is not None:
        edited_words = f"{member}'s edited words" if member else "his own edited words"
        return (f'{head(rec)} {name} approved it with {edited_words} ({where}, {t}). Use exactly these words, not the card\'s; '
                f'here they are as a JSON string: {json.dumps(edited, ensure_ascii=False)}. {ack_step(rec, "what you are about to do")} '
                f'Then take the step the card describes, with those words (what comes after it stays yours), and {done_step(rec)}{_from_note(c)}')
    if verdict == "approved":
        return (f'{head(rec)} {name} approved it ({where}, {t}). {ack_step(rec, "what you are about to do")} '
                f'{take_step("the step as the card describes it")} Then {done_step(rec)}{_from_note(c)}')
    if verdict == "declined":
        return (f'{head(rec)} {name} declined it ({where}, {t}). {ack_step(rec, "that you are dropping it")} '
                "Then drop this proposal and don't send it again. If what it was for still matters, the next proposal is a "
                "different one, and whether it reaches him as a card depends on where he stands on the thing it belongs to: "
                "find that out before you promise him one.")
    said = f' The card said that with no answer, {c["if_no_answer"]}: do that.' if c.get("if_no_answer") else ""
    return (f'{head(rec)} No answer by the deadline, so it is not approved.{said} '
            f'No answer is not a no — if this still matters, ask again (reopen and revise this card, or a reply in the thread reopens it).')


def late_first(rec, text, name):
    """An answer on a card that had closed with no answer at its deadline: the message says so first, since its
    agent may have gone another way since."""
    h = head(rec)
    deadline, now = cards.when(store.parse(rec["deadline"])), cards.when(store.now())
    return (f"{h} This answer came after the deadline: the card closed with no answer at {deadline}, "
            f"and {name} answered at {now}.{text[len(h):]}")


def msg_removed(rec):
    t = cards.when(store.now())
    kept = (" Parts he had already answered keep those answers." if card(rec).get("parts") and len(cards.open_rows(rec)) < len(card(rec)["parts"]) else "")
    return (f'{head(rec)} {who(rec)} removed it from his list (Remove, on his list of what waits on him {said_in()}, {t}). '
            f'The card is closed and nothing still waiting on it is approved.{kept} {ack_step(rec, "that you are dropping it")} '
            f'Then drop it and don\'t post it again. Removing isn\'t declining: it says this card shouldn\'t be waiting on him, '
            f'not that the idea is wrong. If what it was for still matters, work out why it didn\'t belong in front of him '
            f'(yours to decide, already settled, or out of date) before asking him again.')


def _others(rec, skip):
    """Where the card's other rows stand, so a row's answer can't be read as the whole card's."""
    c = card(rec)
    answers = rec.get("answers") or {}
    groups = {}
    for j, p in enumerate(c["parts"], 1):
        if j in skip:
            continue
        a = answers.get(cards.part_id(p, j))
        word = {None: "waiting", "approved": "approved", "declined": "declined", "chose": "answered",
                "change": "waiting for your next version", "expired": "closed with no answer"}[a and a["verdict"]]
        groups.setdefault(word, []).append(str(j))
    if not groups:
        return "no other parts are open"
    return ", ".join(f'part{"s" if len(js) > 1 else ""} {" and ".join([", ".join(js[:-1]), js[-1]] if len(js) > 1 else js)} '
                     f'{"are" if len(js) > 1 else "is"} {word}' for word, js in groups.items())


def msg_part(rec, j, a):
    c = card(rec)
    p = c["parts"][j - 1]
    n_parts = len(c["parts"])
    t = cards.when(store.now())
    rid = rec["id"]
    where = f"button {said_in()}" if a.get("where") == "button" else a.get("where") or "Slack"
    top = f'{head(rec)} part {j} of {n_parts} "{p["title"]}":'
    scope = f'This answer is for part {j} only; {_others(rec, {j})}.'
    name = answerer(rec, a)
    if a["verdict"] == "approved":
        return (f'{top} {name} approved this part ({where}, {t}). {scope} {ack_step(rec, "what you are about to do")} '
                f'{take_step(f"the step part {j} describes")} Then post its progress with `approvals status {rid} "<what happened>" --part {j}`, '
                f'and run `approvals done {rid} "<what you did and how you checked it>"` once every approved part is real.')
    if a["verdict"] == "chose":
        return (f'{top} {name} chose "{a["choice"]}" for this part ({where}, {t}). {scope} {ack_step(rec, "what you are about to do")} '
                f'{take_step("that step")} Then post its progress with `approvals status {rid} "<what happened>" --part {j}`.')
    if a["verdict"] == "declined":
        return (f'{top} {name} declined this part ({where}, {t}). {scope} {ack_step(rec, "that you are dropping it")} '
                f'Then drop part {j} only, and don\'t send it again.')
    return (f'{top} {name} asked for a change to this part ({where}, {t}): "{one_line(a.get("words") or "")}". {scope} '
            f'{ack_step(rec, "what you will change")} Then post the next version with `approvals revise {rid} <card.json>`, changing part {j} only '
            f'and saying what changed in "changes"; parts you leave exactly as they are keep their answers.')


def msg_all(rec, js, member=None):
    c = card(rec)
    t = cards.when(store.now())
    listed = "; ".join(f'part {j} "{c["parts"][j - 1]["title"]}"' for j in js)
    rest = _others(rec, set(js))
    return (f'{head(rec)} {member or who(rec)} approved {len(js)} parts at once (Approve all in Slack, {t}): {listed}. Any other parts: {rest}. '
            f'{ack_step(rec, "what you are about to do")} {take_step("the steps those parts describe", "them")} Then post progress with '
            f'`approvals status {rec["id"]} "<what happened>" --part <n>`, and run `approvals done {rec["id"]} "<what you did>"` once every approved part is real.')


def msg_offer(rec, choice):
    c = card(rec)
    t = cards.when(store.now())
    if choice == "stop":
        return (f'{head(rec)} {who(rec)} answered your offer ("{c["offer"]}") with "Stop asking for these" ({t}). '
                f'{ack_step(rec, "what you will stop asking for")} Then record it as a standing exception in your own rules, with today\'s date and '
                f'exactly what it covers, and from now on do that kind without a card. Anything outside it still gets a card.')
    return (f'{head(rec)} {who(rec)} answered your offer ("{c["offer"]}") with "Keep asking" ({t}). '
            f'{ack_step(rec, "that you will keep asking")} Keep sending a card for each one.')


def msg_replies(rec, kind, texts, question=None, member=None):
    t = cards.when(store.now())
    said = " / ".join(f'"{one_line(x)}"' for x in texts)
    rid = rec["id"]
    name = member or who(rec)
    one_reply = (f'Your reply is your acknowledgement: post nothing before it, and if it needs more than a few minutes of '
                 f'work, say first in one line what is coming and when, with `approvals ack {rid} "<what and when>"`.')
    if kind == "answer":
        return (f'{head(rec)} {name} answered your question ("{one_line(question)}") {said_in()} at {t}: {said}. '
                f'If it asks for a change, carry on with `approvals revise {rid} <card.json>`, adding `--answer "<the verdict, then the fact it rests on>"` if it also asks something. '
                f'If it approves the card as it stands (a yes, or a detail you asked about settled with no change to the card), '
                f'record it with `approvals record {rid} --approved --words "<their words>" --where "Slack thread"`, do it, then run `approvals done {rid} "<readback>"`. {one_reply}')
    if kind == "comment":
        return (f'{head(rec)} {name} replied {said_in()} at {t}, after the decision: {said}. '
                f'If it asks something, answer it with `approvals answer {rid} "<the answer, verdict first>"`. '
                f'If it changes what you do, say so in one line with `approvals ack {rid} "<what changes>"`. No new card unless asked for one.')
    return (f'{head(rec)} {name} replied {said_in()} at {t}: {said}. '
            f'If it asks a question, answer it with `approvals answer {rid} "<the verdict, then the fact it rests on>"`: that hands the card back as it stands, with no new version. '
            f'First ask what the reply is. If it reopens the design or the plan (he wants other options, another journey, says hold on, '
            f'or sends you to work it out with someone), he isn\'t deciding yet: say so in one line with `approvals ack {rid}`, '
            f'post no new version, and bring the work back once, whole, where he is working it through, with the card taken down if '
            f'nothing on it stands. If it changes only what is on the card (a label, a number, a word), post the next version with '
            f'`approvals revise {rid} <card.json>` (say what changed in "changes"). '
            f'If it asks a question and the answer also changes the card, do both in one: `approvals revise {rid} <card.json> --answer "<the verdict, then the fact it rests on>"`. '
            f'The answer then goes under his reply with one line saying what changed on the card, so keep the answer out of "changes". '
            f'If you truly cannot go on without one fact, ask it with `approvals ask {rid} "<question>"`. {one_reply} '
            f'If the reply plainly approves the card as it stands, record it with `approvals record {rid} --approved --words "<their words>" --where "Slack thread"`, do it, then run `approvals done {rid} "<readback>"`. '
            f'If it plainly declines, record it with `approvals record {rid} --declined --words "<their words>" --where "Slack thread"` and drop it.')


# ---------- decisions and replies (called under the store lock via store.update) ----------

def _check(rec, n):
    if n != len(rec["versions"]):
        return "stale"
    if rec["status"] == "withdrawn":
        return "removed" if cards.removed(rec) else "withdrawn"
    if rec.get("reopened") and rec["status"] == "revising":
        return "reopened"
    return None


def card_ts(rec):
    return rec["versions"][-1].get("copy_ts") or rec["thread_ts"]


def decide(rec, n, verdict, by, where="button", words=None, choice=None, items=None, edited=None, again=False, tell=False):
    """Returns 'ok', 'stale', 'withdrawn' or 'already'. A decision belongs to the version it was made on, so
    a later version can be decided afresh. A pick (choice), a batch picked in a pop-up (items) and a yes with the
    approver's own words (edited) are yeses that say exactly what to do. On a set, a decision answers every open row.
    again: the agent records the approver's answer to a reply on a card he had already decided (status revising),
    such as "sure, schedule it whenever" after a question about a missed hour; it stands as his new decision on
    this version, so the card can be marked done. An answer asking for a change is never recorded: it gets a new
    version."""
    bad = _check(rec, n)
    if bad:
        return bad
    member = cards.teammate(rec, {"by": by, "version": n})
    name = member or who(rec)
    actor = {"by": by} if member else {}
    if card(rec).get("parts"):
        rows = cards.open_rows(rec)
        if not rows:
            if not (again and verdict == "approved" and rec["status"] == "revising" and _rows_decided(rec, n)):
                return "already"
            store.event(rec, "decision", verdict=verdict, version=n, where=where, words=words, **actor)
            news = f'{name} let the card go ahead as its rows were decided ({where_said(where)}).{quoted_words(words, member)}'
            tell_reviewer(rec, news)
            if words or member:
                tell_deputy(rec, news)
            settle(rec)
            return "ok"
        for j, p in rows:
            # The deputy's yes on a row that asks for a pick takes the pick the card names for it.
            pick = p.get("pick") if where == "deputy" and verdict == "approved" and p.get("options") else None
            r = answer_part(rec, n, j, "chose" if pick else verdict, by, where=where, words=words, choice=pick,
                            tell=tell or where == "button", review=False)
        news = f'{name} {verdict} every part still open ({where_said(where)}).{quoted_words(words, member)}'
        tell_reviewer(rec, news)
        if verdict != "approved" or words or member:
            tell_deputy(rec, news)
        return r
    d = rec.get("decision")
    if d and d.get("version") == n and d.get("verdict") in ("approved", "declined") and not (
            again and rec["status"] == "revising"):
        return "already"
    late = cards.answers_late(rec)
    end_sleep(rec)
    rec["decision"] = {"verdict": verdict, "version": n, "by": by, "where": where, "words": words, "at": store.iso()}
    rec["decision"].update({k: v for k, v in (("choice", choice), ("items", items), ("edited", edited)) if v is not None})
    rec["status"] = verdict
    rec["open_question"] = None
    rec["card_dirty"] = True
    store.event(rec, "decision", verdict=verdict, version=n, where=where, words=words, choice=choice, items=items, edited=edited, **actor)
    if tell or where in ("button", "pop-up"):
        how = where_said(where)
        if where == "pop-up":
            how = f"picked in a pop-up {said_in()}" if items is not None else f"Edit the words {said_in()}"
        notice = msg_decision(rec, verdict, how, choice, items, edited, member)
        if tell:
            notice += quoted_words(words, member)
        if late:
            notice = late_first(rec, notice, name)
        enqueue(rec, "decision", notice,
                react_ts=card_ts(rec), member=member, by=by, decision_event=len(rec["events"]) - 1)
    edited_words = f"{member}'s edited words" if member else "his own edited words"
    what = (f"picked {choice}" if choice is not None else
            f'approved items {", ".join(map(str, items))} of {len(card(rec)["items"])}' if items is not None else
            f"approved it with {edited_words}" if edited is not None else f"{verdict} it")
    news = f"{name} {what} ({where_said(where)}, {cards.when(store.now())}).{quoted_words(edited or words, member)}"
    tell_reviewer(rec, news)
    plain = (verdict == "approved" and not words and edited is None and choice is None
             and (items is None or len(items) == len(card(rec).get("items") or [])))
    if (not plain or member) and where != "deputy":   # the deputy isn't told of its own approval
        tell_deputy(rec, news)
    return "ok"


def _rows_decided(rec, n):
    """Every row of the set answered on version n with a decision (none sent back for a change)."""
    answers = rec.get("answers") or {}
    got = [answers.get(cards.part_id(p, j)) for j, p in enumerate(card(rec)["parts"], 1)]
    return all(a and a.get("version") == n and a["verdict"] in ("approved", "declined", "chose") for a in got)


def answer_part(rec, n, j, verdict, by, where="button", words=None, choice=None, tell=True, review=True, again=False):
    """One row of a set answered on its own: approved, declined, chosen ('chose'), or sent back ('change').
    Returns 'ok', 'stale', 'withdrawn', 'already' or 'gone' (no such row). review=False: the caller tells the
    reviewer once for all the rows it answers. again: as in decide(), the approver's answer to a reply on a set
    whose rows were all decided (status revising) is recorded as this row's new answer, so the card can be done."""
    bad = _check(rec, n)
    if bad:
        return bad
    parts = card(rec).get("parts") or []
    if not 1 <= j <= len(parts):
        return "gone"
    pid = cards.part_id(parts[j - 1], j)
    answers = rec.setdefault("answers", {})
    if pid in answers and not (again and verdict != "change" and rec["status"] == "revising" and _rows_decided(rec, n)):
        return "already"
    a = {"verdict": verdict, "version": n, "by": by, "where": where, "at": store.iso()}
    a.update({k: v for k, v in (("words", words), ("choice", choice)) if v is not None})
    answers[pid] = a
    end_sleep(rec)
    member = cards.teammate(rec, a)
    store.event(rec, "part", part=j, verdict=verdict, version=n, where=where, words=words, choice=choice,
                **({"by": by} if member else {}))
    if tell:
        kind = "feedback" if verdict == "change" else "decision"
        enqueue(rec, kind, msg_part(rec, j, a), react_ts=card_ts(rec), member=member, by=by,
                decision_event=len(rec["events"]) - 1)
    if review:
        what = {"approved": "approved", "declined": "declined", "chose": f'chose "{choice}" for',
                "change": "asked for a change to"}[verdict]
        news = f'{member or who(rec)} {what} part {j} "{parts[j - 1]["title"]}" ({where_said(where)}).{quoted_words(words, member)}'
        tell_reviewer(rec, news)
        if verdict != "approved" or words or member:
            tell_deputy(rec, news)
    settle(rec)
    return "ok"


def approve_all(rec, n, by):
    """Approve every plain row still open, except rows that need their own yes. One message names them all."""
    bad = _check(rec, n)
    if bad:
        return bad
    rows = cards.approve_all_rows(rec)
    if not rows:
        return "already"
    for j, _ in rows:
        answer_part(rec, n, j, "approved", by, where="Approve all", tell=False, review=False)
    member = cards.teammate(rec, {"by": by, "version": n})
    enqueue(rec, "decision", msg_all(rec, [j for j, _ in rows], member), react_ts=card_ts(rec), member=member, by=by,
            decision_event=len(rec["events"]) - 1)
    news = f'{member or who(rec)} approved parts {", ".join(str(j) for j, _ in rows)} (Approve all in Slack).'
    tell_reviewer(rec, news)
    if member:
        tell_deputy(rec, news)
    return "ok"


def settle(rec):
    """A set's state follows its rows: waiting while any row is open, back with the agent while a row waits for
    its next version, otherwise approved if anything was, else declined (or closed, if nothing was answered)."""
    c = card(rec)
    if not c.get("parts") or rec["status"] in ("withdrawn", "done"):
        rec["card_dirty"] = True
        return
    answers = rec.get("answers") or {}
    states = [(answers.get(cards.part_id(p, j)) or {}).get("verdict") for j, p in enumerate(c["parts"], 1)]
    rec["card_dirty"] = True
    if None in states:
        rec["decision"] = None
        if rec["status"] != "question":
            rec["status"] = "pending"
        return
    if "change" in states:
        rec["decision"] = None
        rec["status"] = "revising"
        return
    verdict = ("approved" if {"approved", "chose"} & set(states)
               else "expired" if set(states) == {"expired"} else "declined")
    last = max(answers.values(), key=lambda a: a["at"])
    rec["decision"] = {"verdict": verdict, "version": len(rec["versions"]), "by": last.get("by"), "where": "rows", "words": None, "at": last["at"]}
    rec["status"] = verdict
    rec["open_question"] = None


def press(rec, n, what, by, return_note=None):
    """A button press on a card: what it says, applied to the record. Pop-ups are opened elsewhere."""
    if what == "notmine":
        return hand_back(rec, n, by)
    if what == "send_to_approver":
        return hand_back(rec, n, by, note=return_note, require_hand=True)
    if what == "snooze_handoff":
        return snooze_hand(rec, n, by)
    if what == "mine":
        return take_mine(rec, n, by)
    if what.startswith("hand:"):
        return hand(rec, n, by, what[5:])
    c = rec["versions"][n - 1]["card"] if 1 <= n <= len(rec["versions"]) else {}
    if what in ("approve", "decline"):
        return decide(rec, n, "approved" if what == "approve" else "declined", by=by)
    if m := re.fullmatch(r"pick:([0-9]+)", what):
        options = c.get("options") or []
        i = int(m[1])
        return decide(rec, n, "approved", by=by, choice=options[i]["name"]) if i < len(options) else "gone"
    if what == "all":
        return approve_all(rec, n, by)
    if what == "remove":
        return remove(rec, n, by)
    if what == "takeback":
        return take_back(rec, n, by)
    if what in ("offer:stop", "offer:keep"):
        return answer_offer(rec, n, what.split(":")[1], by)
    if m := re.fullmatch(r"p([1-9][0-9]*):(approve|decline|pick:([0-9]+))", what):
        j = int(m[1])
        if m[3] is not None:
            parts = c.get("parts") or []
            options = (parts[j - 1].get("options") or []) if j <= len(parts) else []
            i = int(m[3])
            return answer_part(rec, n, j, "chose", by, choice=options[i]["name"]) if i < len(options) else "gone"
        return answer_part(rec, n, j, "approved" if m[2] == "approve" else "declined", by)
    return "gone"


def row(rec, part):
    """A row of the newest version by its number (1, 2, 3) or its id; 0 when there's no such row."""
    parts = rec["versions"][-1]["card"].get("parts") or []
    if str(part).isdigit():
        return int(part) if 1 <= int(part) <= len(parts) else 0
    return next((j for j, p in enumerate(parts, 1) if cards.part_id(p, j) == part), 0)


def record_answer(rec, verdict, words, where, part=None, choice=None, *, by_owner=False):
    """An answer the approver gave somewhere else, as an agent records it (`approvals record`), on the newest version:
    'ok', or why it wasn't recorded. In a Slack thread or on the pod dashboard, a teammate's newest reply on that
    version is the answer."""
    n = len(rec["versions"])
    by = who(rec)
    where_l = (where or "").strip().lower()
    if where_l == "deputy" or "auto-approv" in where_l:
        return "deputy auto-approvals must go through `approvals call --approve --pol POL-...`, never `approvals record`"
    if where_l in ("slack thread", "pod dashboard", "dashboard"):
        reply = next((e for e in reversed(rec.get("events", [])) if e["kind"] in ("feedback", "answer", "comment")), {})
        if reply.get("version") == n and cards.teammate(rec, reply):
            by = reply["by"]
    # A recorder outside the work cannot acknowledge on its owner's behalf.
    tell = verdict == "approved" and not by_owner
    if part:
        j = row(rec, part)
        if not j:
            return f"there is no row {part}"
        result = answer_part(rec, n, j, "chose" if choice else verdict, by, where=where, words=words, choice=choice,
                             tell=tell, again=True)
        if result == "ok" and not tell:
            mark_acked(rec)
        return result
    if choice and choice not in [o["name"] for o in rec["versions"][-1]["card"].get("options") or []]:
        return f"{choice} isn't one of this card's options"
    result = decide(rec, n, verdict, by=by, where=where, words=words, choice=choice, again=True, tell=tell)
    if result == "ok" and not tell:
        mark_acked(rec)
    return result


def remove(rec, n, by):
    """Remove, on the approver's list: the card comes off it, closed with nothing still waiting on it approved, and
    without a verdict on the idea. Kept as a withdrawn card marked as his, so everything that knows a withdrawn card
    (no buttons, no replies counted as a decision, the agent's own commands refused) treats it as one."""
    bad = _check(rec, n)
    if bad:
        return bad
    if rec["status"] in CLOSED:
        return "already"
    end_sleep(rec)
    rec["status"] = "withdrawn"
    rec["withdrawn"] = {"text": f"{who(rec)} removed it from his list", "at": store.iso(), "by": by}
    rec["open_question"] = None
    rec["card_dirty"] = True
    store.event(rec, "removed", by=by)
    enqueue(rec, "decision", msg_removed(rec), react_ts=card_ts(rec))
    news = f"{who(rec)} removed it from his list, without approving or declining it ({cards.when(store.now())})."
    tell_reviewer(rec, news)
    tell_deputy(rec, news)
    return "ok"


def answer_offer(rec, n, choice, by):
    if rec.get("offer_answer"):
        return "already"
    rec["offer_answer"] = {"choice": choice, "by": by, "at": store.iso()}
    rec["card_dirty"] = True
    store.event(rec, "offer", choice=choice)
    enqueue(rec, "comment", msg_offer(rec, choice), react_ts=card_ts(rec))
    return "ok"


# ---------- the deputy ----------

def _answered_on(rec, n, since=None):
    """An answer on version n, if there is one.
    since: count only what came from then on, for a card sent to a teammate after an earlier reply on it."""
    posted = since or rec["versions"][n - 1].get("posted_at") or rec["created"]
    reply = next((e for e in rec.get("events") or [] if e["kind"] in ("feedback", "answer", "comment")
                  and e.get("version", n) == n and e["at"] >= posted), None)
    decision = rec.get("decision") or {}
    if reply or decision.get("version") == n:
        return reply or decision
    return next((a for a in (rec.get("answers") or {}).values()
                 if a.get("version") == n and (not since or a["at"] >= since)), None)


def _not_callable(rec, n, since=None):
    """Why the deputy can't call version n: it's no longer waiting on the approver's first answer. None when it is."""
    s = rec["status"]
    if s == "withdrawn":
        return "he removed it from his list" if cards.removed(rec) else "its agent withdrew it"
    if s in ("approved", "declined", "done"):
        return f"it is already decided ({s})"
    if s == "expired":
        return "it closed with no answer by its deadline"
    team_answers = config.settings()["team_answers_any"]
    if s == "revising":
        name = answerer(rec, cards.last_reply(rec)) if team_answers else who(rec)
        return f"it is back with its agent after {name}'s reply"
    if answer := _answered_on(rec, n, since):
        name = answerer(rec, answer) if team_answers else who(rec)
        return f"{name} has already answered on v{n}"
    return None


WEEKDAYS = [1, 2, 3, 4, 5]   # ISO, 1 = Monday: a teammate's days when the hub's own settings keep their hours


def _local(dt, zone):
    return dt.astimezone(ZoneInfo(zone)) if zone else cards.local(dt)


def send_after(now, quiet, days=WEEKDAYS, zone=None):
    """When a message to a teammate may go: None now, else the end of their quiet hours on their next day, in their
    zone (the workspace's when none is given)."""
    if not quiet:
        return None
    start, end = (time.fromisoformat(t) for t in quiet)
    local = _local(now, zone)
    clock = local.time()
    overnight = start > end
    in_quiet = (clock >= start or clock < end) if overnight else start <= clock < end
    if local.isoweekday() in days and not in_quiet:
        return None
    day = local.date() + timedelta(days=int(overnight and clock >= start))
    while day.isoweekday() not in days:
        day += timedelta(days=1)
    return store.iso(datetime.combine(day, end, local.tzinfo))


def _work_spans(work, quiet=None):
    opens, closes = (time.fromisoformat(t) for t in work)
    if opens >= closes:
        raise ValueError("work must start before it ends on the same day")
    if not quiet:
        return [(opens, closes)]
    start, end = (time.fromisoformat(t) for t in quiet)
    if start > end:
        spans = [(max(opens, end), min(closes, start))]
    else:
        spans = [(opens, min(closes, start)), (max(opens, end), closes)]
    return [(a, b) for a, b in spans if a < b]


def work_after(start, hours, work, days=WEEKDAYS, zone=None, quiet=None):
    spans = _work_spans(work, quiet)
    if not days or not spans:
        raise ValueError("working hours must include time outside quiet hours")
    local = _local(start, zone)
    left = timedelta(hours=hours)
    while left > timedelta(0):
        if local.isoweekday() in days:
            for opens, closes in spans:
                end = datetime.combine(local.date(), closes, local.tzinfo)
                if local < end:
                    local = max(local, datetime.combine(local.date(), opens, local.tzinfo))
                    if left <= end - local:
                        return local + left
                    left -= end - local
        local = datetime.combine(local.date() + timedelta(days=1), spans[0][0], local.tzinfo)
    return local


def hand_schedule(send):
    person = next((p for p in config.settings()["team"].values() if p["user"] == send["user"]), {})
    return person.get("work", ["09:00", "18:00"]), person.get("days", WEEKDAYS), person.get("zone"), person.get("quiet")


def hand_warning_at(send):
    """Walk back one working hour, counting the previous workday if the return is early in the day."""
    work, days, zone, _ = hand_schedule(send)
    opens, closes = (time.fromisoformat(t) for t in work)
    local = _local(store.parse(send["return_at"]), zone)
    left = timedelta(hours=1)
    while True:
        start = datetime.combine(local.date(), opens, local.tzinfo)
        if local.isoweekday() in days and local > start:
            local = min(local, datetime.combine(local.date(), closes, local.tzinfo))
            if left <= local - start:
                return local - left
            left -= local - start
        local = datetime.combine(local.date() - timedelta(days=1), closes, local.tzinfo)


def hand_warning_open(send, now):
    work, days, zone, quiet = hand_schedule(send)
    local = _local(now, zone)
    return local.isoweekday() in days and any(a <= local.time() < b for a, b in _work_spans(work, quiet))


def extend_card_deadline(rec, due):
    c = card(rec)
    hours = c.get("deadline_hours") or cards.TYPES[c["type"]]["hours"]
    deadline = due.astimezone(store.parse(rec["deadline"]).tzinfo) + timedelta(hours=hours)
    rec["deadline"] = store.iso(max(store.parse(rec["deadline"]), deadline))


def target_schedule(target_name):
    """Return (work, days, zone, quiet) for a targeted approver, or None if no schedule is configured."""
    if not target_name:
        return None
    s = config.settings()
    team = s.get("team") or {}
    person = team.get(target_name)
    if person is None:
        approver_id = (s.get("approvers") or {}).get(target_name, {}).get("approver")
        if approver_id:
            person = next((p for p in team.values() if p.get("user") == approver_id), None)
    if not person:
        return None
    return hand_schedule({"user": person["user"]})


def _snap_to_work_window_end(dt, work, days, zone, quiet):
    """Snap a deadline to the close of the addressee's working window (or next workday's close if outside)."""
    spans = _work_spans(work, quiet)
    if not days or not spans:
        return dt
    local = _local(dt, zone)
    last_close = spans[-1][1]
    if local.isoweekday() in days:
        day_end = datetime.combine(local.date(), last_close, local.tzinfo)
        if local <= day_end:
            return day_end.astimezone(dt.tzinfo)
    next_day = local.date() + timedelta(days=1)
    while next_day.isoweekday() not in days:
        next_day += timedelta(days=1)
    return datetime.combine(next_day, last_close, local.tzinfo).astimezone(dt.tzinfo)


def target_deadline(start, hours, target_name):
    """Stretch a targeted card's deadline through at least the end of the addressee's next full working window."""
    base = start + timedelta(hours=hours)
    sched = target_schedule(target_name)
    if not sched:
        return base
    work, days, zone, quiet = sched
    spans = _work_spans(work, quiet)
    if not days or not spans:
        return base
    day_hours = sum(
        (datetime.combine(date(2000, 1, 1), b) - datetime.combine(date(2000, 1, 1), a)).total_seconds() / 3600.0
        for a, b in spans
    )
    min_due = work_after(start, day_hours, work, days, zone, quiet)
    candidate = max(base, min_due.astimezone(base.tzinfo))
    return _snap_to_work_window_end(candidate, work, days, zone, quiet)


def stretched_target_deadline(rec):
    """Return the stretched deadline for an open targeted card if earlier than its work-window end, else None."""
    target_name = rec.get("target")
    if not target_name or rec.get("status") not in ("pending", "question") or not rec.get("deadline"):
        return None
    sched = target_schedule(target_name)
    if not sched:
        return None
    work, days, zone, quiet = sched
    current = store.parse(rec["deadline"])
    c = card(rec)
    hours = c.get("deadline_hours") or cards.TYPES[c["type"]]["hours"]
    posted_raw = (rec.get("versions") or [{}])[-1].get("posted_at") or rec.get("created")
    from_posted = target_deadline(store.parse(posted_raw), hours, target_name) if posted_raw else current
    snapped_current = _snap_to_work_window_end(current, work, days, zone, quiet)
    stretched = max(from_posted.astimezone(current.tzinfo), snapped_current)
    return stretched if stretched > current else None


def needs_target_deadline_stretch(rec):
    return stretched_target_deadline(rec) is not None


def stretch_target_deadline_if_needed(rec):
    stretched = stretched_target_deadline(rec)
    if stretched is None:
        return False
    rec["deadline"] = store.iso(stretched)
    rec["card_dirty"] = True
    return True


def set_hand_return(rec, send, due):
    send["return_at"] = store.iso(due)
    extend_card_deadline(rec, due)
    rec["card_dirty"] = True


ACTIVITY_EXTENSION_HOURS = 12


def extend_hand_on_activity(rec, send, now=None):
    """Extend an active hand-off's return_at to at least 12 hours after the partner's latest activity."""
    if not send or not send.get("handed") or send.get("returned_at") or send.get("handed_back_at"):
        return False
    at = (now or store.now()).replace(microsecond=0)
    send["last_activity_at"] = store.iso(at)
    current_due = store.parse(send["return_at"])
    extended_due = at.astimezone(current_due.tzinfo) + timedelta(hours=ACTIVITY_EXTENSION_HOURS)
    if extended_due > current_due:
        set_hand_return(rec, send, extended_due)
        send.pop("warned_at", None)
        store.event(rec, "handoff_extended", version=send["version"], name=send["name"],
                    return_at=send["return_at"], reason="partner_activity")
        return True
    return False


def awaiting_hand_return(rec):
    """The current delivered hand-off, while it awaits the partner's decision."""
    if cards.handed(rec):
        send = cards.also_on(rec, len(rec["versions"]))
        if not send.get("sent_at"):
            return None
        if send.get("last_activity_at"):
            return send if rec["status"] in ("pending", "question") else None
        if not _not_callable(rec, send["version"], send["at"]):
            return send


def check_hand_action(rec, n, by):
    if bad := _check(rec, n):
        return bad
    if not cards.ap_handoff(rec) or not cards.handed(rec):
        return "gone"
    send = cards.also_on(rec, n)
    if send["user"] != by or not send.get("sent_at"):
        return "gone"


def snooze_hand(rec, n, by):
    if bad := check_hand_action(rec, n, by):
        return bad
    send = cards.also_on(rec, n)
    if send.get("snoozed_count", 0) >= 1:
        return "This card has already used its extra workday."
    if not awaiting_hand_return(rec):
        return "gone"
    due = work_after(store.parse(send["return_at"]), 8, *hand_schedule(send))
    set_hand_return(rec, send, due)
    send["snoozed_count"] = 1
    send.pop("warned_at", None)
    store.event(rec, "handoff_snoozed", version=n, name=send["name"], return_at=send["return_at"])
    return "ok"


HAND_HOURS_ERROR = "Hours must be a number greater than 0 and at most 40."


def valid_hand_hours(hours):
    return type(hours) in (int, float) and 0 < hours <= 40


def directive_suffix(provenance):
    text = f" (via {cards.esc(provenance['actor'])}, per {cards.esc(provenance['directive'])}"
    if "hours" in provenance:
        text += f", for {provenance['hours']:g}h"
    if provenance.get("reason"):
        text += f" — {cards.esc(provenance['reason'])}"
    return text + ")"


def add_hand(rec, n, by, person, *, hours=None, directive=None):
    if hours is not None and not valid_hand_hours(hours):
        raise ValueError(HAND_HOURS_ERROR)
    provenance = {"via": "directive", **directive} if directive else {}
    if hours is not None:
        provenance["hours"] = hours
    now = store.now()
    days, zone = person.get("days", WEEKDAYS), person.get("zone")
    after = send_after(now, person.get("quiet"), days, zone)
    due = work_after(store.parse(after) if after else now,
                     config.settings()["handoff_hours"] if hours is None else hours,
                     person.get("work", ["09:00", "18:00"]), days, zone)
    at, return_at = store.iso(now), store.iso(due)
    send = {"version": n, "name": person["name"], "user": person["user"], "why": "", "at": at,
            "send_after": after, "handed": {"by": by, "at": at, **provenance}, "return_at": return_at}
    if cards.ap_handoff(rec) and any(old.get("snoozed_count") for old in rec.get("also", [])):
        send["snoozed_count"] = 1
    rec.setdefault("also", []).append(send)
    end_sleep(rec)
    extend_card_deadline(rec, due)
    store.event(rec, "handed", version=n, name=send["name"], return_at=return_at, **provenance)
    rec["card_dirty"] = True
    return send


def hand(rec, n, by, name, *, hours=None, directive=None):
    target = config.card_target(rec)
    if by != target["approver"]:
        return f"Only {target['approver_name']} can decide approvals."
    bad = _check(rec, n)
    if bad:
        return bad
    person = config.settings()["team"].get(name)
    if rec.get("target") is not None or person is None:
        return "gone"
    if rec["status"] == "revising":
        return "It's back with its agent."
    if rec["status"] not in ("pending", "question"):
        return "already"
    if hours is not None and not valid_hand_hours(hours):
        return HAND_HOURS_ERROR
    prior = cards.also_on(rec, n)
    name = person["name"]
    if cards.handed(rec) and prior["user"] == person["user"]:
        return f"{name} already has this one."
    send = add_hand(rec, n, by, person, hours=hours, directive=directive)
    if prior:
        prior.update(closed_at=send["at"], closed_for=name)
    approver = target["approver_name"]
    when = cards.when(store.parse(send["at"]))
    due = cards.when(store.parse(send["return_at"]))
    deadline = cards.when(store.parse(rec["deadline"]))
    enqueue(rec, "handed", f"{head(rec)} {approver} handed this card to {name} to answer ({when}). "
            f"{name}'s answer counts as {approver}'s, for this card. "
            f"If {name} hasn't answered by {due}, it goes back to {approver}. "
            f"With no answer by {deadline}, it closes as before. Nothing to do or acknowledge.")
    attribution = directive_suffix(send["handed"]) if directive else ""
    tell_deputy(rec, f"{approver} handed it to {name}{attribution} ({when}). "
                f"It waits on {name} until {due}; there is nothing to call.")
    return "ok"


def take_mine(rec, n, by, *, directive=None):
    target = config.card_target(rec)
    if by != target["approver"]:
        return f"Only {target['approver_name']} can decide approvals."
    bad = _check(rec, n)
    if bad:
        return bad
    if not cards.handed(rec):
        return "gone"
    send = cards.also_on(rec, n)
    send.update(returned_at=store.iso(), returned_by="approver")
    if not send.get("sent_at"):   # taken back before it reached the teammate, so it never goes out
        send["skipped"] = True
    provenance = {"via": "directive", **directive} if directive else {}
    store.event(rec, "mine", version=n, name=send["name"], **provenance)
    rec["card_dirty"] = True
    if directive:
        tell_deputy(rec, f"{target['approver_name']} took this card back{directive_suffix(provenance)}. "
                    f"It waits on {target['approver_name']}.")
    return "ok"


SLEEP_TIME = "Choose a future time."


def sleep(rec, n, by, until):
    """Sleep, from the pod dashboard: the card leaves his waiting list until `until` (an ISO time), and comes back by
    itself once that time has passed. If `until` is on or after the current deadline, the deadline extends to
    `until + 48 hours` so a deliberately snoozed card never silently expires while asleep. Any answer ends the sleep."""
    target = config.card_target(rec)
    if by != target["approver"]:
        return f"Only {target['approver_name']} can decide approvals."
    bad = _check(rec, n)
    if bad:
        return bad
    if rec["status"] not in ("pending", "question") or cards.handed(rec):
        return "already"
    try:
        wake_at = store.parse(until)
    except (TypeError, ValueError):
        return SLEEP_TIME
    if wake_at.tzinfo is None or wake_at <= store.now():
        return SLEEP_TIME
    at = store.iso()
    rec["sleep"] = {"until": store.iso(wake_at), "by": by, "at": at}
    extended_deadline = None
    if rec.get("deadline") and wake_at >= store.parse(rec["deadline"]):
        extended_deadline = store.iso(wake_at + timedelta(hours=48))
        rec["deadline"] = extended_deadline
    extra = {"deadline": extended_deadline} if extended_deadline else {}
    store.event(rec, "slept", version=n, until=rec["sleep"]["until"], **extra)
    return "ok"


def wake(rec, n, by):
    """Wake now: a sleeping card is back on his waiting list at once."""
    target = config.card_target(rec)
    if by != target["approver"]:
        return f"Only {target['approver_name']} can decide approvals."
    bad = _check(rec, n)
    if bad:
        return bad
    if rec["status"] not in ("pending", "question") or not rec.get("sleep"):
        return "already"
    rec.pop("sleep")
    store.event(rec, "woke", version=n)
    return "ok"


def end_sleep(rec):
    """Any answer on a card ends its sleep."""
    rec.pop("sleep", None)


POL_ID_RE = re.compile(r"^POL-\d+$")


REPAIR_PR = re.compile(r"https://github[.]com/([A-Za-z0-9][A-Za-z0-9-]*)/((?![.]{1,2}/)[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)")
REPAIR_CHECKS = {"code_reviewed", "checks_passed", "broken_case_verified_on_card", "no_exclusions"}
REPAIR_FIELDS = REPAIR_CHECKS | {"decision", "card", "version", "target", "pr", "head", "evidence", "scope"}


def repair_review_error(rec, deputy, review):
    """Check the receipt against the version in hand. The record verifies the grant and the linked PR."""
    prefix = re.escape(rec.get("id", "").partition("-")[0])
    if (not isinstance(review, dict) or review.keys() != REPAIR_FIELDS
            or any(review[k] is not True for k in REPAIR_CHECKS)
            or any(not isinstance(review[k], str) for k in REPAIR_FIELDS - REPAIR_CHECKS - {"version", "target"})
            or (not isinstance(review["target"], str)
                and not (prefix == "CJ" and review["target"] is None and rec.get("target") is None))
            or review["scope"] != "repair_release_only"
            or not re.fullmatch(rf"(?:{prefix}-0*|D-)[1-9][0-9]*", review["decision"])
            or type(review["version"]) is not int):
        return "The repair review needs the exact delegation, release scope and all four verified checks."
    n = len(rec["versions"])
    target = review["target"]
    if (not n or target != rec.get("target") or target == ""
            or review["card"] != rec["id"] or review["version"] != n):
        return "The repair review must name this card, its current version and its named approver."
    reach = deputy.get("reach") or {}
    if (config.is_test_run() or deputy.get("live") is not True or deputy.get("test") is not False
            or rec.get("test") is not False or not rec.get("agent")
            or not reach.get("agent") or not reach.get("session_id") or reach["agent"] == rec.get("agent")
            or reach["session_id"] == (rec.get("reach") or {}).get("session_id")):
        return "Only the live deputy can review another agent's real repair release."
    c = card(rec)
    card_type = rec.get("type")
    if (rec.get("status") != "pending" or card_type not in ("feature", "content") or c.get("type") != card_type
            or any(c.get(k) for k in ("options", "parts", "items", "own_yes", "offer"))
            or rec.get("sleep") or rec.get("offer") or cards.also_on(rec, n) or _not_callable(rec, n)):
        return "A repair review covers a single pending release with no other decision or hold."
    try:
        if store.parse(rec.get("deadline")) <= store.now():
            return "The release deadline has passed."
    except (ValueError, TypeError):
        return "The repair release needs a valid deadline."
    pr, qa = review["pr"], review["evidence"]
    links = [x[1] for x in c.get("links") or [] if isinstance(x, list) and len(x) == 2]
    if (not REPAIR_PR.fullmatch(pr)
            or not re.fullmatch(r"[0-9a-f]{40}", review["head"])
            or not re.fullmatch(r"https://[a-zA-Z0-9.-]+(?:/[^\s<>|]*)?", qa)
            or pr == qa or pr not in links or qa not in links):
        return "Use the full PR head and separate HTTPS links for the PR and the broken-case QA on this card."


def _accepted_repair(rec):
    """Use the pending answer itself, never a review or approval flag supplied by a caller."""
    source = store.record()
    answer_id = store.ANSWER.get()
    if not source or not answer_id:
        return "A repair approval needs an answer accepted by the record."
    a = next((row for row in source.answers() if row["id"] == answer_id), None)
    if (not a or a["card"] != rec["id"] or a["version"] != len(rec["versions"])
            or a.get("via") != "deputy" or a.get("what") != "call:approve"
            or not isinstance(a.get("words"), str) or not a["words"].strip()
            or a.get("items") is not None or a.get("until_at") is not None):
        return "The record has no pending repair approval for this version."
    detail = a.get("detail")
    d = store.deputy() or {}
    if (not isinstance(detail, dict) or detail.keys() != {"repair_review", "deputy_agent", "live"}
            or detail["live"] is not True or detail["deputy_agent"] != (d.get("reach") or {}).get("agent")):
        return "The record must confirm this repair approval came from the current live deputy."
    review = detail["repair_review"]
    if error := repair_review_error(rec, d, review):
        return error
    return a


def call(rec, what, why, by, live, also=None, urgent=False, *, pol_id=None, pol_version=None, idempotency_key=None):
    """The deputy's 3-state call on the newest version:
    - "approve": auto-approve for the approver (live requires verified active_auto POL-* when pol_id is passed)
    - "bounce": BOUNCED_TO_MAKER — return unready card straight to maker without touching the approver's screen
    - "his": NEEDS_HUMAN — leave for the human approver (optionally with --also).
    Returns 'ok', or why nothing was recorded."""
    return _call(rec, what, why, by, live, also, urgent, pol_id=pol_id, pol_version=pol_version,
                 idempotency_key=idempotency_key)


def carry_repair(rec):
    return _call(rec, "approve", None, None, True, from_record=True)


def _call(rec, what, why, by, live, also=None, urgent=False, *, pol_id=None, pol_version=None,
          idempotency_key=None, from_record=False):
    repair_review = None
    if from_record:
        if what != "approve" or not live or any(x is not None for x in (also, pol_id, pol_version, idempotency_key)) or urgent:
            return "The record can only carry a single repair approval."
        accepted = _accepted_repair(rec)
        if isinstance(accepted, str):
            return accepted
        why, by = accepted["words"], accepted["detail"]["deputy_agent"]
        repair_review = accepted["detail"]["repair_review"]
    if idempotency_key:
        if any(c.get("idempotency_key") == idempotency_key for c in rec.get("calls") or ()):
            return "ok"
    n = len(rec["versions"])
    if what not in ("approve", "his", "bounce"):
        return f"unknown deputy call {what!r}; use approve, bounce, or his"
    if urgent and (also is None or what != "his"):
        return "--urgent requires --his and --also <name>"
    if also is not None:
        send = cards.also_on(rec, n)
        if send:
            return f"{who(rec)} handed this card to {send['name']}; call it without --also."
        team = config.settings()["team"]
        names = ", ".join(sorted(team)) or "none"
        if what != "his" or also not in team or rec.get("target") is not None:
            return f"--also takes a team name with --his on a card for {config.settings()['approver_name']}. Configured names: {names}"
    if rec.get("target") is not None and repair_review is None:
        return "this card is for a different approver"
    if pol_id is not None:
        pol_id = str(pol_id).strip()
        if not POL_ID_RE.match(pol_id):
            return f"invalid policy id {pol_id!r}; expected POL-<number>"
        if pol_version is not None:
            try:
                pol_version = int(pol_version)
                if pol_version < 1:
                    raise ValueError
            except (TypeError, ValueError):
                return f"invalid policy version {pol_version!r}; expected a positive integer"
    bad = _not_callable(rec, n)
    if bad:
        return bad
    prior = cards.call_on(rec, n)
    # One call a version, except that a dry-run call can be made again once auto-approval is on: a dry run approved
    # nothing, so the card would otherwise wait on the approver for a call that was only ever shown. The new call
    # stands as the call on that version; the dry-run one stays in the events. A call that also sends the card
    # already took effect in either mode, so it stands. A card left for the approver can still be approved or bounced
    # while nobody else has it: a new policy often covers one that is already waiting.
    left = prior and prior["call"] == "his" and what != "his" and cards.also_on(rec, n) is None
    if prior and not left and (prior["live"] or not live or prior.get("also") is not None or prior.get("call") == "bounce"):
        return f"v{n} already has your call"
    c = card(rec)
    open_rows = cards.open_rows(rec)
    choice = None
    if what == "approve":
        # An approve covers the whole card: every open row, a row marked own_yes included (only the approver's own
        # Approve all skips those). Where the card asks for a pick, at its own level or on a row, the approve takes
        # the pick its agent named; a card that names none leaves nothing for an approval to take.
        if (c.get("options") and not c.get("pick")) or any(p.get("options") and not p.get("pick") for _, p in open_rows):
            return "it asks for a pick and names none, so there is nothing for an approval to take"
        choice = c.get("pick") if c.get("options") else None
        if live and pol_id is not None:
            try:
                proof = store.verify_policy(pol_id, pol_version, card_id=rec.get("id"), card_version=n, deputy_member=by)
            except (store.Refused, store.StoreError) as err:
                return str(err)
            if not isinstance(proof, dict) or proof.get("allowed") is not True:
                return f"The record did not verify policy {pol_id}. The card is still open for the approver."
    now = store.now()
    extra = {"also": also} if also is not None else {}
    if repair_review is not None:
        extra["repair_review"] = repair_review
    if urgent:
        extra["urgent"] = True
    if pol_id is not None:
        extra["pol_id"] = pol_id
    if pol_version is not None:
        extra["pol_version"] = pol_version
    if idempotency_key:
        extra["idempotency_key"] = idempotency_key
    rec.setdefault("calls", []).append({"version": n, "call": what, "why": why, "by": by, "at": store.iso(now), "live": live, **extra})
    store.event(rec, "call", version=n, call=what, why=why, by=by, live=live, **extra)
    if what == "bounce":
        end_sleep(rec)
        rec["status"] = "bounced"
        rec["open_question"] = None
        rec["card_dirty"] = True
        store.event(rec, "bounced", version=n, by=by, why=why)
        enqueue(
            rec,
            "bounced",
            f'{head(rec)} Bounced back by {by} (deputy): "{why}" '
            f'Fix the missing items and resubmit with `approvals revise {rec["id"]} <card.json>`.',
        )
        return "ok"
    if also is not None:
        person = team[also]
        after = send_after(now, person.get("quiet"), person.get("days", WEEKDAYS), person.get("zone"))
        send = {"version": n, "name": person["name"], "user": person["user"], "why": why, "at": store.iso(now)}
        if urgent:
            send["urgent"] = True
            if after:
                send["outside_hours"] = True
        else:
            send["send_after"] = after
        rec.setdefault("also", []).append(send)
    rec["card_dirty"] = True
    if what == "approve" and live:
        r = decide(rec, n, "approved", by=by, where="deputy", choice=choice)
        if r != "ok":   # nothing was approved, so the asker must not be told it was
            rec["calls"].pop()
            rec["events"].pop()
            return f"it could not be approved ({r})"
        rec["decision"] = {
            "verdict": "approved", "version": n, "by": by, "where": "deputy", "approved_by_role": "deputy",
            "why": why, "words": None, "at": store.iso(),
            **({"repair_review": repair_review} if repair_review is not None else {}),
            **({"pol_id": pol_id} if pol_id is not None else {}),
            **({"pol_version": pol_version} if pol_version is not None else {}),
        }
        if choice is not None:
            rec["decision"]["choice"] = choice
        enqueue(rec, "decision", msg_auto(rec, by, why), react_ts=card_ts(rec))
    return "ok"


def undo_auto_approval(rec, by, reason, *, user=None):
    """Synchronous 1-strike founder Undo on a deputy auto-approved card (RQ-1721 A4):
    demotes the stamped POL-* to demoted_paused BEFORE mutating the card, then reverts status to pending
    and notifies the maker to pause."""
    d = rec.get("decision") or {}
    if d.get("where") != "deputy" or d.get("verdict") != "approved":
        return "this card does not have an active deputy auto-approval to undo"
    reason = (reason or "").strip()
    if not reason:
        return "say why this auto-approval is being undone"
    pol_id = d.get("pol_id")
    pol_version = d.get("pol_version")
    if pol_id:
        try:
            receipt = store.demote_policy(
                pol_id, rec["id"], reason, card_version=d.get("version"), pol_version=pol_version,
                by=by, **({"by_user": user} if user else {}),
            )
        except store.Refused as err:
            return str(err)
        except store.StoreError as err:
            return f"The record could not confirm that policy {pol_id} was paused. {err}"
        if not isinstance(receipt, dict) or receipt.get("demoted") is not True:
            return f"The record did not confirm that policy {pol_id} was paused. The approval is still in effect."
    now = store.iso()
    undone = {**d, "undone_at": now, "undone_by": by, "undo_reason": reason}
    rec.setdefault("undone_decisions", []).append(undone)
    rec["decision"] = None
    rec["status"] = "pending"
    rec["card_dirty"] = True
    store.event(rec, "auto_approval_undone", version=d.get("version"), by=by, pol_id=pol_id,
                pol_version=pol_version, reason=reason)
    pol_note = f" Policy {pol_id} has been immediately demoted to demoted_paused." if pol_id else ""
    enqueue(
        rec,
        "feedback",
        f'{head(rec)} Auto-approval UNDONE by {by}: "{reason}".{pol_note} Pause and wait for {who(rec)}\'s explicit decision.',
    )
    return "ok"


def hand_back(rec, n, by, note=None, require_hand=False):
    bad = _check(rec, n)
    if bad:
        return bad
    send = cards.also_on(rec, n)
    if not send or send["user"] != by or not send.get("sent_at") or send.get("handed_back_at"):
        return "gone"
    if rec["status"] not in ("pending", "question"):
        return "already"
    if require_hand and (bad := check_hand_action(rec, n, by)):
        return bad
    note = " ".join(note.split()) if note else ""
    if len(note) > cards.HANDOFF_NOTE_MAX:
        return f"Keep the note to {cards.HANDOFF_NOTE_MAX} characters."
    now = store.now()
    send["handed_back_at"] = store.iso(now)
    if require_hand:
        send["return_note"] = note
    store.event(rec, "also_handed_back", version=n, name=send["name"], **({"text": note} if note else {}))
    rec["card_dirty"] = True
    name = send["name"]
    reason = f" as not {name}'s to answer" if not require_hand else ""
    why = f' Note: "{note}".' if note else ""
    tell_deputy(rec, f"{name} handed it back{reason} (button {said_in()}, {cards.when(now)}).{why} "
                     f"It stays with {who(rec)}; there is nothing to call.")
    return "ok"


def msg_auto(rec, by, why):
    """The deputy's approval, typed to the asker. Where it took a pick the card named, at the card's level or on a
    row, it says which, since that is what the yes covers."""
    c = card(rec)
    n = len(rec["versions"])
    choice = (rec.get("decision") or {}).get("choice")
    took, do = "", take_step("the step as the card describes it")
    if choice is not None:
        o = next(o for o in c["options"] if o["name"] == choice)
        took = f' It took the pick the card names, {choice}' + (f' ("{o["title"]}")' if o.get("title") else "") + "."
        do = take_step(f"the step the card describes for {choice}")
    answers = rec.get("answers") or {}
    rows = [(j, a["choice"]) for j, p in enumerate(c.get("parts") or [], 1)
            for a in [answers.get(cards.part_id(p, j)) or {}]
            if a.get("where") == "deputy" and a.get("version") == n and a.get("verdict") == "chose"]
    if rows:
        took = " " + " ".join(f'On part {j} it took the pick the card names, "{ch}".' for j, ch in rows)
        do = take_step("the step the card describes, with " + ("that pick" if len(rows) == 1 else "those picks"))
    return (f'{head(rec)} approved for {who(rec)} by his deputy, {by} (auto-approval, {cards.when(store.now())}). '
            f'Why: "{one_line(why)}". Act on it as on his yes, for this card; he has not seen it, '
            f"so to him it is 'your deputy approved it', never 'you approved'.{took} "
            f'{ack_step(rec, "what you are about to do")} {do} Then {done_step(rec)}{_from_note(c)}')


def take_back(rec, n, by):
    """Take it back, on an auto-approved card, at any time (after done too): the card becomes the approver's own
    decline, and its agent stops and undoes what it can."""
    if n != len(rec["versions"]):
        return "stale"
    if rec.get("taken_back"):
        return "taken"
    if not cards.auto_approved(rec):
        return "gone"
    at = store.iso()
    rec["taken_back"] = {"by": by, "at": at}
    rec["decision"] = {"verdict": "declined", "version": n, "by": by, "where": "took back the auto-approval", "words": None, "at": at}
    for a in (rec.get("answers") or {}).values():   # a set's rows the deputy approved show as not approved
        if a.get("where") == "deputy" and a.get("version") == n:
            a.update(verdict="declined", where="took back the auto-approval", at=at)
    rec["status"] = "declined"
    rec["open_question"] = None
    rec["card_dirty"] = True
    store.event(rec, "taken_back", by=by)
    enqueue(rec, "taken_back", msg_taken_back(rec), react_ts=card_ts(rec))
    tell_deputy(rec, f"{who(rec)} took back your approval (button {said_in()}, {cards.when(store.now())}), so it is not approved.")
    return "ok"


def msg_taken_back(rec):
    return (f'{head(rec)} {who(rec)} took back the approval his deputy gave (button {said_in()}, {cards.when(store.now())}), '
            f'so it is not approved. {ack_step(rec, "that you are stopping, and what is already done")} '
            f'If you haven\'t acted, don\'t. If you have, undo what can be undone, and say on the card where it stands with '
            f'`approvals status {rec["id"]} "<what>"`. He may say more in the thread.')


def plain_yes(rec, n):
    """His first decision on version n was Approve by the button (no edited words, no partial batch, no pick: a batch
    ticked whole in Pick which counts; on a set, every row he answered approved by its button or Approve all), and no
    reply of his came between the version's posting and that decision. A fact about the record, used only for the morning summary's counts."""
    c = rec["versions"][n - 1]["card"]
    posted = rec["versions"][n - 1].get("posted_at") or rec["created"]
    events = [e for e in rec.get("events") or [] if e["at"] >= posted]
    if c.get("parts"):
        rows = [i for i, e in enumerate(events) if e["kind"] == "part" and e.get("version") == n]
        if not rows or any(events[i]["verdict"] != "approved" or events[i].get("where") not in ("button", "Approve all")
                           or events[i].get("words") or cards.teammate(rec, events[i]) for i in rows):
            return False
        decided = rows[-1]
    else:
        decided = next((i for i, e in enumerate(events) if e["kind"] == "decision" and e.get("version") == n), None)
        d = events[decided] if decided is not None else {}
        if (d.get("verdict") != "approved" or d.get("where") not in ("button", "pop-up") or d.get("words") or d.get("choice") is not None
                or d.get("edited") is not None or cards.teammate(rec, d)
                or (d.get("items") is not None and len(d["items"]) < len(c.get("items") or []))):
            return False
    return not any(e["kind"] in ("feedback", "answer", "comment") for e in events[:decided])


def ask_change(rec, n, words, by, j=None):
    """The Change button's box: on a row, that row goes back to the agent; on the card, it's feedback, exactly
    as a reply in the thread is."""
    bad = _check(rec, n)
    if bad:
        return bad
    if j:
        return answer_part(rec, n, j, "change", by, where="Change button in Slack", words=words)
    if rec["status"] in CLOSED:
        return "already"
    take_replies(rec, [(None, words)], react_ts=card_ts(rec), by=by)
    return "ok"


UNSET = object()


def add_status(rec, text, kind="done", part=None, headline=None, frame=UNSET):
    """Keep a posted card true without a new version: a line saying what happened ('done'), what comes next
    ('next'), a condition only the approver can clear ('on_you'), or the other side's reply to a message sent as
    him ('their_answer'); the answered card's title; or what the card is part of (frame: the initiative, or None
    when it stands alone). The card is redrawn in place, which notifies no one and leaves its answers alone."""
    if text:
        rec.setdefault("timeline", []).append({"text": text, "kind": kind, "part": part, "at": store.iso()})
    if headline:
        rec["headline"] = headline
    if frame is not UNSET:
        rec["frame"] = frame
    rec["card_dirty"] = True
    store.event(rec, "status", text=text, status_kind=kind, part=part, headline=headline,
                **({"frame": frame} if frame is not UNSET else {}))


def add_continuity_line(rec, prior):
    rec.setdefault("timeline", []).append({"kind": "continuity", "continues": prior,
                                          "text": cards.continues_text(prior), "at": store.iso()})


def take_replies(rec, replies, react_ts=None, by=None, pictures=(), comment_version=None):
    """replies: [(ts, text)] from one person who can answer, oldest first; pictures, the picture store names
    that came with them (a comment typed on the pod dashboard), given to the asker as `pd picture <name>` commands.
    A comment_version records the conversation on that version without changing the decision or its open question."""
    texts = [t for _, t in replies]
    last_ts = react_ts or replies[-1][0]
    conversation_only = comment_version is not None
    if conversation_only or rec["status"] in CLOSED:
        kind = "comment"
    elif rec.get("open_question"):
        kind = "answer"
    else:
        kind = "feedback"
    q = (rec.get("open_question") or {}).get("text")
    n = comment_version if conversation_only else len(rec["versions"])
    member = cards.teammate(rec, {"by": by, "version": n})
    name = member or who(rec)
    if not conversation_only:
        end_sleep(rec)
    via = "dashboard" if VIA.get() == "dashboard" else "slack"
    for ts, t in replies:
        store.event(rec, kind, text=t, ts=ts, via=via, version=n,
                    **({"actor": by} if by else {}), **({"by": by} if member else {}),
                    **({"pictures": list(pictures)} if pictures else {}))
    late = kind != "comment" and rec["status"] == "expired"
    if kind != "comment":
        if rec["status"] == "expired":
            rec["decision"] = None
            rec["card_dirty"] = True
        rec["status"] = "revising"
        rec["open_question"] = None
    if not conversation_only and cards.also_on(rec, n):
        rec["card_dirty"] = True
        send = cards.also_on(rec, n)
        if rec["status"] not in FINAL and send.get("handed") and send["user"] == by:
            extend_hand_on_activity(rec, send)
    message = msg_replies(rec, kind, texts, q, member)
    if late:
        message = late_first(rec, message, name)
    if pictures:
        cmds = ", ".join(f"open with `pd picture {p.rsplit('/', 1)[-1]}`" for p in pictures)
        message += f" With it, {len(pictures)} picture{'s' if len(pictures) > 1 else ''} of his: {cmds}"
    enqueue(rec, kind, message, react_ts=last_ts, member=member, by=by,
            decision_event=len(rec["events"]) - 1)
    if conversation_only:
        return kind
    said = " / ".join(f'"{one_line(x)}"' for x in texts)
    tell_reviewer(rec, f"{name} replied in the thread: {said}.")
    tell_deputy(rec, f"{name} replied in the thread" + (" after the decision" if member and kind == "comment"
                else " after his decision" if kind == "comment" else "") + f": {said}.")
    return kind


def expire(rec):
    c = card(rec)
    if c.get("parts"):
        # Rows already answered keep their answers; only the open ones close.
        rows = cards.open_rows(rec)
        n = len(rec["versions"])
        for j, _ in rows:
            answer_part(rec, n, j, "expired", None, where="deadline", tell=False, review=False)
        store.event(rec, "expired", parts=[j for j, _ in rows])
        listed = "; ".join(f'part {j} "{p["title"]}"' for j, p in rows)
        said = f' The card said that with no answer, {c["if_no_answer"]}: do that.' if c.get("if_no_answer") else ""
        enqueue(rec, "expired", f'{head(rec)} No answer by the deadline on {listed}, so {"they are" if len(rows) > 1 else "it is"} not approved.{said} '
                                f'Answers already given on other parts stand. No answer is not a no — if this still matters, ask again (reopen and revise this card, or a reply in the thread reopens it).')
        return
    rec["decision"] = {"verdict": "expired", "version": len(rec["versions"]), "by": None, "where": "deadline", "words": None, "at": store.iso()}
    rec["status"] = "expired"
    rec["card_dirty"] = True
    store.event(rec, "expired")
    enqueue(rec, "expired", msg_decision(rec, "expired", "deadline"))


# ---------- Slack side ----------

def conversation_send(rec):
    """The current direct message that should also show the card's conversation."""
    send = cards.also_on(rec, len(rec["versions"]))
    if (send and send.get("sent_at") and not send.get("handed_back_at") and not rec.get("reopened") and rec["status"] not in FINAL
            and (send.get("handed") or cards.responded(rec, send))):
        return send


def post_to_teammate(rid, send, text, blocks=None):
    if send:
        try:
            slackapi.post(blocks, text, thread_ts=send["ts"], channel_id=send["channel"])
        except Exception:
            logging.getLogger(__name__).exception("direct message reply for %s failed", rid)


def mode_for(rec):
    if rec.get("reopened") and rec["status"] == "revising":
        return "final"
    if cards.handed(rec):
        return "handed"
    return ("final" if rec["status"] in FINAL and (rec.get("decision") or rec["status"] == "withdrawn")
            and not cards.answers_late(rec) else "open")


def refresh_cards(rec, *, update=None):
    """Make every card message match the record. Raises if Slack fails; callers retry."""
    update = update or slackapi.update
    latest = len(rec["versions"])
    mode = mode_for(rec)
    if rec.get("thread_ts"):   # a card made without a Slack post has no message to redraw (AP-1942, November 21, 2026)
        root, root_mode = latest, mode
        if rec["versions"][-1].get("copy_ts") and any(v.get("settled_status") for v in rec["versions"][:-1]):
            # Keep the receipt on the root if the settled version was shown there without its own thread post.
            root = next((v["n"] for v in reversed(rec["versions"][:-1])
                         if v.get("settled_status") and not v.get("copy_ts")), 1)
            root_mode = "replaced"
        update(rec["thread_ts"], cards.card_blocks(rec, root, root_mode), cards.card_text(rec, root),
               **config.channel_args(rec))
    for v in rec["versions"]:
        if not v.get("copy_ts"):
            continue
        m = mode if v["n"] == latest else "replaced"
        update(v["copy_ts"], cards.card_blocks(rec, v["n"], m), cards.card_text(rec, v["n"]), **config.channel_args(rec))
    source = rec.get("thread") or {}
    if source.get("small_ts"):
        try:
            update(source["small_ts"], cards.small_blocks(rec), cards.card_text(rec, latest), channel_id=source["channel"])
        except slackapi.RedrawRetry:
            raise
        except Exception:
            logging.getLogger(__name__).exception("source card refresh for %s failed", rec["id"])
    for send in rec.get("also", []):
        if send.get("sent_at"):
            try:
                update(send["ts"], cards.also_blocks(rec, send), cards.card_text(rec, send["version"]),
                       channel_id=send["channel"])
            except slackapi.RedrawRetry:
                raise
            except Exception:
                logging.getLogger(__name__).exception("direct message refresh for %s failed", rec["id"])


@dataclass
class RefreshTiming:
    record_seconds: float = 0
    slack_seconds: float = 0
    failed_slack_seconds: float = 0
    edits: int = 0
    failed_edits: int = 0

    def record_call(self, call, *args, **kwargs):
        started = monotonic()
        try:
            return call(*args, **kwargs)
        finally:
            self.record_seconds += monotonic() - started

    def slack_call(self, call, *args, **kwargs):
        started = monotonic()
        self.edits += 1
        try:
            return call(*args, **kwargs)
        except Exception:
            self.failed_edits += 1
            self.failed_slack_seconds += monotonic() - started
            raise
        finally:
            self.slack_seconds += monotonic() - started


def refresh_and_clear(rid, *, only_dirty=False, update=None, timing=None):
    read, save = store.read, store.update
    if timing is not None:
        read = partial(timing.record_call, read)
        save = partial(timing.record_call, save)
        update = partial(timing.slack_call, update or slackapi.update)
    refreshed = False
    for _ in range(2):
        rec, revision = read(rid)
        if only_dirty and not rec.get("card_dirty"):
            break
        refresh_cards(rec, update=update)
        refreshed = True

        def clear(r):
            # A stale Slack write can land last. A row answer changes the buttons even while the card stays pending.
            changed = any(r.get(key) != rec.get(key) for key in (
                "group", "status", "versions", "decision", "answers", "calls", "offer_answer",
            ))
            r["card_dirty"] = changed or bool(r.get("also") and r != rec)
            return r["card_dirty"]

        if not save(rid, clear, initial=(rec, revision)):
            break
    return refreshed


def due(item):
    # One the agent acknowledged or read from its inbox is due at once, so the next pass records it delivered: left
    # to its retry time, the answers behind it waited too. On AP-6202 (Dec 10, 2026) the agent acknowledged both of
    # Amir's 5:13 am answers at 5:27 from a new session, while the first's retry, backed off for a usage limit, sat at
    # 6:22, so the second wasn't typed and raised an alarm at 5:42.
    retry = item.get("next_try")
    return not item.get("delivered_at") and (bool(item.get("acked_at") or item.get("seen_by_agent"))
                                             or bool(retry and store.parse(retry) <= store.now()))


# ---------- which machine delivers what ----------

STRAY_DAYS = 14


def machine_of(rec):
    """The machine the asker last ran an approvals command on; the hub's for cards from before machines had names."""
    return (rec.get("reach") or {}).get("machine") or config.hub()


def _folder(cwd):
    """A folder as its path under the user's home: one checkout is /Users/<name>/... on a Mac and /home/<name>/... on Linux."""
    return re.sub(r"^/(?:Users|home)/[^/]+/", "~/", cwd or "")


def successor(rec, records):
    """Where the agent that asked runs now, as reach, once its session is gone: the newest other session seen
    running an approvals command as the same agent and runtime since this card last heard from its asker. None
    when there is none.

    An agent started again (a pod member restarted, a pod restored or moved to another machine) is a new session
    with nothing of the old one's history, so nothing in its transcript ties the two. Until November 15, 2026 only a
    launcher's own `approvals repoint` joined them, and 68 open cards from 34 agents named a session that ran nowhere:
    an answer on one got "isn't running" in Slack while the agent worked on, in its new session.

    A pod member is its tab (pods.py), so a session seen in the same member's tab is it, on any machine, and nothing
    else is: not a chat opened in its folder, not another copy of its role, which shares its folder and its name.
    Another agent is known by the name it typed, from the same folder only. A name nobody gave is the folder's own,
    shared by every session that ever ran there (ten agents had run a command from the repository's root as
    "psbrain"), so it joins nothing. A fork is never the agent it was forked from, as everywhere."""
    old = rec.get("reach") or {}
    seat, name, folder = old.get("seat") or pods.of(old), old.get("agent"), _folder(old.get("cwd"))
    if not old.get("session_id") or not (seat or name):
        return None
    typed = bool(folder) and name != folder.rstrip("/").rsplit("/", 1)[-1]
    families = store.forks()
    known = {old["session_id"], *old.get("earlier_ids", [])}
    best = None
    for r in records:
        seen = [r.get("reach") or {}] + [e["seen"] for e in r.get("events") or []
                                         if e["kind"] == "used_by_other_session" and e.get("seen")]
        for c in seen:
            same = (pods.same(c.get("seat"), seat) if seat else
                    not c.get("seat") and c.get("agent") == name and typed and _folder(c.get("cwd")) == folder)
            if (same and c.get("runtime") == old.get("runtime")
                    and c.get("session_id") and c["session_id"] not in known and c.get("machine")
                    and families.get(c["session_id"]) == families.get(old["session_id"])
                    and (c.get("updated") or "") > max(old.get("updated") or "", (best or {}).get("updated") or "")):
                best = c
    return best


def pod_lead_fallback(rec, records):
    """ST-12379: When a pod specialist/ephemeral seat's session is stopped and has no successor,
    route open card answers to the newest live lead session of the same pod."""
    old = rec.get("reach") or {}
    seat = old.get("seat") or pods.of(old)
    if not seat or not seat.get("pod") or seat.get("copy") == "lead":
        return None
    pod = seat["pod"]
    best = None
    listings = {}
    for r in records:
        seen = [r.get("reach") or {}] + [e["seen"] for e in r.get("events") or []
                                         if e["kind"] == "used_by_other_session" and e.get("seen")]
        for c in seen:
            c_seat = c.get("seat") or pods.of(c, listings)
            if (c_seat and c_seat.get("pod") == pod and c_seat.get("copy") == "lead"
                    and c.get("session_id") and c.get("machine")
                    and (c.get("updated") or "") > ((best or {}).get("updated") or "")):
                best = c
    return best


TYPED_SECONDS = 90   # a message typed into a session should show up in its transcript by then, or it's typed again


def just_typed(item):
    """Typed in a moment ago and waiting to show up in the transcript. Hidden a little longer than the check that
    confirms it waits, so that check and the next pass never both act on it."""
    at = item.get("typed_at")
    return bool(at) and store.now() - datetime.fromisoformat(at) < timedelta(seconds=TYPED_SECONDS + 30)


def requeue_return(item):
    for key in ("return_owner_revision", "return_receipt", "sent_at", "typed_at", "inbox_only", "stray",
                "noted_failure", "waiting_for_agent"):
        item.pop(key, None)
    item.update(attempts=0, next_try=store.iso())


def return_receipt(reach):
    return {key: reach.get(key) for key in ("machine", "runtime", "session_id")}


def reviewer_offered(item):
    return item.get("to") == "reviewer" and bool(item.get("sent_at") or item.get("typed_at"))


def suppressed(rec, item):
    to = item.get("to")
    if to == "deputy" and item["kind"] == "posted":
        # A card posted for a call that no longer waits on one: settled, bounced back to its maker, or its newest
        # version already called. CJ-2446 v1 (Dec 16, 2026) was bounced by the deputy at 6:58 pm and its posting
        # was still being retried into the deputy's session an hour later.
        n = len(rec.get("versions") or ())
        return (rec.get("status") in FINAL or rec.get("status") == "bounced"
                or any(call.get("version") == n for call in rec.get("calls") or ()))
    if to in ("deputy", "reviewer"):
        return item["kind"] == "posted" and rec.get("status") in FINAL
    return not to and item["kind"] in SKIP_ON_DONE and rec.get("status") in ("done", "withdrawn")


def _held_for_role(rec, item, to):
    return (item.get("to") == to
            and not item.get("delivered_at") and not item.get("seen_by_agent") and not item.get("acked_at")
            and not item.get("inbox_only") and not item.get("job_decision_obsolete_at")
            and not reviewer_offered(item)
            and not just_typed(item) and not suppressed(rec, item)
            and (not due(item) or (item.get("attempts") or 0) > 0))


def requeue_role(to):
    """Bring backed-off notices for a role forward when a new session takes over the role."""
    def _requeue(rec):
        for item in rec.get("outbox", []):
            if _held_for_role(rec, item, to):
                item.update(attempts=0, next_try=store.iso())

    for rec in store.local_all(shared=True, fresh=True):
        if any(_held_for_role(rec, item, to) for item in rec.get("outbox", [])):
            try:
                store.update(rec["id"], _requeue)
            except FileNotFoundError:
                pass


def replies_in_record(rec, item):
    return not item.get("to") and (rec.get("reach") or {}).get("record_only")


def next_item(rec, to=None):
    """A request's first message for its asker (to="reviewer": for its reviewer; to="deputy": for the deputy) not
    yet delivered or left in the inbox. Its later ones wait for it, so they arrive in order. One just typed in doesn't
    hold them up: Claude takes a typed message in at its next step, so the next is typed right behind it and the agent
    reads both at once, rather than acting on a yes for a few seconds before the "wait, don't send" behind it. The
    asker's, the reviewer's and the deputy's messages never wait on each other."""
    return next((i for i in rec.get("outbox", []) if i.get("to") == to and not i.get("delivered_at")
                 and not i.get("inbox_only") and not i.get("job_decision_obsolete_at")
                 and "return_owner_revision" not in i and not reviewer_offered(i) and not just_typed(i)
                 and not suppressed(rec, i)), None)


ALARM_SECONDS = 60
MOVING_SECONDS = 180   # a session or machine typed into this recently is still being delivered to


def overdue(records, now, decision_routes=None):
    """Asker messages the tool has failed to deliver, as (record, item, reason). A decision the agent acknowledged
    is one it has, however it got it: three answers acted on weeks before raised an alarm the first time this ran."""
    decision_routes = decision_routes or {}
    # A session whose answers are being typed in one after another is being delivered to, however long its queue:
    # on November 27, 2026 Amir pressed about 40 answers for one agent across three cards in seconds, each was typed
    # within three minutes, and the ones waiting their turn raised 11 alarms that said nothing had typed them.
    moving = set()
    # One listener types into a machine's sessions one answer at a time, and one answer can take minutes to type
    # into a busy machine: on December 8, 2026 AP-6070 waited behind AP-6026's 90 seconds of typing into another
    # session on mini-2 and raised an alarm at 60 s, then took 167 s itself. A machine whose listener is typing is
    # being delivered to, whichever session it is on.
    typing_on = set()
    for rec in records:
        sid = (rec.get("reach") or {}).get("session_id")
        for i in rec.get("outbox", []):
            named = (rec.get("reach") or {}).get("machine")   # only a named machine says which listener types it
            if named and i.get("sent_at") and now - store.parse(i["sent_at"]) < timedelta(seconds=MOVING_SECONDS):
                typing_on.add(named)
            # one being typed in right now counts too: AP-6059's second row raised an alarm at 61 s while its first,
            # sent 47 s before, was still being typed (68 s of typing, December 8, 2026)
            at = i.get("delivered_at") or i.get("sent_at")
            if sid and at and now - store.parse(at) < timedelta(seconds=MOVING_SECONDS):
                moving.add(sid)
    out = []
    for rec in records:
        for item in rec.get("outbox", []):
            route = decision_routes.get(f"{rec['id']}:{item['ref']}")
            if (route or {}).get("obsolete"):
                continue
            if (route or {}).get("reply_contact_needs_correction"):
                if (waiting_for_reply_contact(rec, item, route)
                        and now - store.parse(item["created"]) >= timedelta(seconds=ALARM_SECONDS)):
                    out.append((rec, item, "the card's saved reply contact needs correcting"))
                continue
            if registered_transfer_recipient(rec, item, route):
                continue  # The current signed owner can read the answer while its inbox notice waits.
            if (route or {}).get("registered_asker"):
                target = registered_asker_destination(rec, item, route)
                if (target and item.get("registered_asker_wake") != target and not item.get("alarmed_at")
                        and now - store.parse(item["created"]) >= timedelta(seconds=ALARM_SECONDS)):
                    out.append((rec, item, "the answer is waiting and the current registered session has not been prompted"))
                continue
            if (item.get("to") or replies_in_record(rec, item) and not item.get("job_decision_target")
                    or needs_job_route(rec, item) and process_owns_route(route)
                    or item.get("delivered_at") or item.get("seen_by_agent") or item.get("acked_at")
                    or item.get("waiting_for_agent") or item.get("alarmed_at") or item.get("job_decision_obsolete_at")
                    or now - store.parse(item["created"]) < timedelta(seconds=ALARM_SECONDS)):
                continue
            error = item.get("last_error")
            if error and error != "sent, but not seen in the transcript yet":
                reason = error
            elif item.get("inbox_only"):
                reason = error or "the answer can only be picked up from the agent's inbox"
            elif not item.get("sent_at") and not item.get("typed_at") and not error:
                if (rec.get("reach") or {}).get("session_id") in moving or (rec.get("reach") or {}).get("machine") in typing_on:
                    continue   # waiting its turn behind answers that are reaching the agent, or its machine's others
                reason = "nothing has typed the answer into the agent's session"
            else:
                continue
            out.append((rec, item, reason))
    return out


def alarm_decision_scope(rec, item, route):
    """The decision recipient can differ from the seat that receives the alarm."""
    index = item.get("decision_event")
    events = rec.get("events", [])
    if (item.get("kind") != "decision" or item.get("to") or type(index) is not int
            or not 0 <= index < len(events)):
        return {}
    event = events[index]
    version = event.get("version")
    if event.get("kind") not in ("decision", "part") or type(version) is not int:
        return {}
    destination = (item.get("job_decision_target") or item.get("process_route")
                   or item.get("registered_asker_wake") or route or {})
    recipient = destination.get("member")
    if not recipient and not rec.get("transferred_from"):
        recipient = rec.get("asker")
    if not isinstance(recipient, str) or not re.fullmatch(r"M-[1-9][0-9]*", recipient):
        return {}
    return {"version": version, "decision_event": index, "decision_recipient": recipient}


def needs_job_route(rec, item):
    if item.get("to"):
        return False
    # The registered recipient owns the entire requester queue, including
    # a bounce or unread expiry ahead of the next human comment.
    reach = rec.get("reach") or {}
    if (reach.get("seat") or {}).get("registry_member") or registered_transfer_notice(rec, item):
        return True
    if registered_asker_notice(rec, item):
        return True
    if item["kind"] not in REPLIES and item["kind"] != "decision":
        return False
    # An older machine session can have a recorded successor even when its
    # card predates the subject link. The record decides which route applies.
    return (rec.get("asker") and not reach.get("record_only")
            or process_origin(rec) is not None or store._decision_target(rec) is not None
            or bool(reach.get("machine") and reach.get("session_id") and not reach.get("record_only")))


def process_origin(rec):
    return ((rec.get("from") or {}).get("process") or {}).get("id")


def process_route_state(route):
    if route and route.get("continuing"):
        return route.get("state")


def process_owns_route(route):
    return process_route_state(route) in ("ready", "pending-owner", "unresolved", "received", "handled", "resolved")


def process_comment_event(rec, item):
    """The original conversation line, including Slack replies filed as feedback or answers."""
    kind = item["kind"]
    if item.get("to") or kind not in REPLIES:
        return
    events = rec.get("events", [])
    index = item.get("decision_event")
    if type(index) is int and 0 <= index < len(events):
        event = events[index]
    elif index is None and item.get("react_ts"):
        matches = [e for e in events if e.get("kind") == kind and e.get("ts") == item["react_ts"]]
        event = matches[0] if len(matches) == 1 else {}
    else:
        return
    if event.get("kind") == kind and event.get("via") in ("dashboard", "slack"):
        return event


def registered_asker_notice(rec, item):
    return (bool(rec.get("asker")) and not item.get("to") and item["kind"] in ASKER_NOTICES
            and (item["kind"] != "bounced" or rec.get("status") == "bounced")
            and not rec.get("transferred_from") and not replies_in_record(rec, item))


def registered_asker_unread(rec, item):
    return registered_asker_notice(rec, item) and registered_unread(rec, item)


def registered_unread(rec, item):
    return (not suppressed(rec, item)
            and not (item["kind"] == "decision" and rec.get("taken_back"))
            and not sent(item) and not item.get("acked_at")
            and not item.get("typed_at") and not item.get("job_decision_obsolete_at")
            and not item.get("job_decision_target") and "return_owner_revision" not in item)


def registered_asker_recipient(rec, item, route):
    # A retired maker's route names the card's current owner as member and the maker it was asked for as asker.
    if not ((route or {}).get("registered_asker") and registered_asker_unread(rec, item)
            and route.get("member") and route.get("seat")
            and route.get("asker", route.get("member")) == rec.get("asker")):
        return None
    if "choice_event" in route and (route["choice_event"] != item.get("decision_event")
                                    or route["version"] != len(rec["versions"]) or rec["status"] != "approved"):
        return None
    return route


def registered_asker_destination(rec, item, route):
    if recipient := registered_asker_recipient(rec, item, route):
        return registered_tab(recipient)


def registered_tab(route):
    fields = ("member", "seat", "machine", "terminal", "pane", "provider_session")
    if all(route.get(key) for key in fields):
        return {key: route[key] for key in fields}


def registered_transfer_notice(rec, item):
    seat = (rec.get("reach") or {}).get("seat") or {}
    return bool(not item.get("to") and rec.get("transferred_from")
                and (seat.get("registry_member") or rec.get("asker")))


def waiting_for_reply_contact(rec, item, route):
    return (route.get("reply_contact_needs_correction") is True
            and route.get("owner_revision") == (rec.get("owner_revision") or 0)
            and registered_transfer_notice(rec, item) and registered_unread(rec, item)
            and not item.get("alarmed_at"))


def registered_transfer_recipient(rec, item, route):
    if not (registered_transfer_notice(rec, item) and registered_unread(rec, item)
            and (route or {}).get("registered_transfer")
            and route.get("owner_revision") == rec.get("owner_revision")):
        return None
    seat = (rec.get("reach") or {}).get("seat") or {}
    member = seat.get("registry_member") or rec.get("asker")
    handle = pods.name(seat) if seat.get("registry_member") else rec.get("agent")
    if (route.get("member"), route.get("seat")) == (member, handle):
        return route


def registered_transfer_destination(rec, item, route):
    if recipient := registered_transfer_recipient(rec, item, route):
        return registered_tab(recipient)


def registered_destination(rec, item, route):
    return (registered_transfer_destination(rec, item, route)
            or registered_asker_destination(rec, item, route))


def inbox_choice_ack(rec, item, session):
    """Find a posted explicit ack for the only choice awaiting the verified claimant."""
    if not item.get("needs_ack") or item["kind"] != "decision":
        return
    version = len(rec["versions"])
    decision = rec.get("decision") or {}
    choice = decision.get("choice")
    events = rec.get("events", [])
    index = item.get("decision_event")
    if (rec["status"] != "approved" or rec.get("taken_back") or card(rec).get("parts")
            or decision.get("verdict") != "approved" or decision.get("version") != version or not choice
            or type(index) is not int or not 0 <= index < len(events)):
        return
    picked = events[index]
    if ((picked.get("kind"), picked.get("verdict"), picked.get("version"), picked.get("choice"))
            != ("decision", "approved", version, choice)
            or any(e.get("version") == version and e.get("kind") in ("decision", "part")
                   for j, e in enumerate(events) if j != index)):
        return
    try:
        created = store.parse(item["created"])
        picked_at = store.parse(picked["at"])
        delivered = store.parse(item["delivered_at"])
        if any(dt.tzinfo is None for dt in (created, picked_at, delivered)):
            return
    except (KeyError, TypeError, ValueError):
        return
    for j in range(index + 2, len(events)):
        ack, used = events[j], events[j - 1]
        at = ack.get("at")
        if (ack.get("kind") != "ack" or ack.get("version") is not None or ack.get("acknowledges") != [] or not at
                or used.get("kind") != "used_by_other_session" or used.get("session_id") != session
                or used.get("at") != at):
            continue
        ts = ack.get("ts")
        if not isinstance(ts, str) or not re.fullmatch(r"[0-9]+\.[0-9]{1,6}", ts):
            continue
        try:
            seconds, fraction = ts.split(".")
            posted = datetime.fromtimestamp(int(seconds), tz=timezone.utc) + timedelta(microseconds=int(fraction.ljust(6, "0")))
            recorded = store.parse(at)
            if recorded.tzinfo is None or not created <= recorded <= delivered:
                continue
            # The decision, notice and receipt are recorded to whole seconds.
            if not (posted.replace(microsecond=0) > max(created, picked_at) and posted < delivered):
                continue
        except (ValueError, TypeError, OverflowError, OSError):
            continue
        # `approvals answer` also records an ack, paired with its own answered event.
        after = events[j + 1] if j + 1 < len(events) else {}
        if after.get("kind") == "answered" and after.get("ts") == ack.get("ts"):
            continue
        # A notice in the Slack post's second could also have prompted the ack.
        for sibling in rec.get("outbox", []):
            if sibling is item or sibling.get("to") or not sibling.get("needs_ack"):
                continue
            try:
                sibling_created = store.parse(sibling["created"])
                sibling_acked = store.parse(sibling["acked_at"]) if sibling.get("acked_at") else None
                if sibling_created > posted or sibling_acked and sibling_acked < created:
                    continue
            except (KeyError, TypeError, ValueError):
                pass
            break
        else:
            return at, ack.get("text", "")


def awaiting_reply(rec, item):
    """A comment whose notice was received and whose answer the record has not reported yet. The reply is kept in
    the record, minutes or days after the notice, so the route is asked about until it says answered. On AP-2814
    (Dec 16, 2026) two replies were on the card page within two minutes while both routes read received for good,
    and the asker answered a third time. A comment nobody answers in STRAY_DAYS stops being asked about."""
    route = item.get("process_route") or {}
    return bool(process_route_state(route) == "received" and not route.get("answered_at")
                and process_comment_event(rec, item)
                and datetime.fromisoformat(item["created"]) >= store.now() - timedelta(days=STRAY_DAYS))


def decision_candidates(records):
    """Look up each original notice, including ones left waiting in the old asker's inbox."""
    candidates = []
    for rec in records:
        head = next_item(rec)
        for item in rec.get("outbox", []):
            job = item.get("job_decision_target") or {}
            process_pending = not item.get("process_route") and (
                item.get("process_notice_pending") or job.get("process_notice") or job and process_origin(rec)
            )
            # A delivered notice is still a candidate if its process has to claim it or report a reply.
            # Ordinary delivery history needs no route lookup.
            if item.get("delivered_at") and not (process_pending or item.get("process_route")):
                continue
            reply_timestamp = item["kind"] in REPLIES and item.get("react_ts")
            if needs_job_route(rec, item) and (process_pending or awaiting_reply(rec, item) or (
                not item.get("delivered_at") and not item.get("job_decision_obsolete_at")
                and (registered_asker_notice(rec, item) or registered_transfer_notice(rec, item)
                     or item.get("decision_event") is not None or reply_timestamp or process_origin(rec)
                     or item.get("stray") or item is head and due(item))
            )):
                candidates.append({"card": rec["id"], "ref": item["ref"]})
    return candidates


def needs_deputy_for_delivery(records):
    """A possibly deliverable deputy notice needs the current role, even if its retry time is in the future."""
    return any(
        item.get("to") == "deputy" and not item.get("delivered_at") and not suppressed(rec, item)
        for rec in records if rec.get("target") is None for item in rec.get("outbox", ())
    )


def to_deliver(records, machine, reviewer=None, deputy=None, decision_routes=None, *, inbox_wakes=True):
    """What one machine delivers now: [request id, ref] of each request's next message that is due, for sessions
    on that machine, and its next message for the reviewer (and
    for the deputy) when that session is on that machine; and [request id, ref, reach] of strays, messages the machine
    on the card couldn't deliver because the session wasn't there, for whichever machine has it to take."""
    due_now, strays = [], []
    cutoff = store.now() - timedelta(days=STRAY_DAYS)
    one_machine = not config.settings().get("hub")   # every card is this machine's, whatever name it gave then
    decision_routes = decision_routes or {}
    deputy_target = deputy_destination(deputy)
    for rec in records:
        # An already delivered notice cannot be due, need a return receipt, or be claimed as a stray.
        # Most of the shared snapshot is delivery history, and every remote machine polls this path.
        outbox = rec.get("outbox", [])
        if not any(not item.get("delivered_at") for item in outbox):
            continue
        item = next_item(rec)
        has_route = not rec.get("transferred_from") or (rec.get("reach") or {}).get("session_id")
        if item and due(item):
            route = decision_routes.get(f"{rec['id']}:{item['ref']}")
            target = item.get("job_decision_target") or route
            if needs_job_route(rec, item) and process_owns_route(route):
                destination = None   # The process inbox owns delivery.
            elif route and route.get("obsolete"):
                destination = config.hub()
            elif (route or {}).get("registered_asker") and not item.get("job_decision_target"):
                # Reconcile any answer already offered on the old route. New
                # notices for the registered asker are picked up below.
                destination = machine_of(rec) if sent(item) or item.get("acked_at") else None
            elif (registered_transfer_notice(rec, item) and not item.get("job_decision_target")
                  and (not route or route.get("registered_transfer"))):
                destination = None
            elif target is not None:
                destination = target.get("machine")
            elif replies_in_record(rec, item):
                # The hub can retire a notice without a job route. An unavailable route still queues nothing.
                destination = config.hub()
            else:
                destination = machine if one_machine else machine_of(rec)
                if not has_route:
                    destination = None
            if destination == machine:
                due_now.append([rec["id"], item["ref"]])
        for to, role in (("reviewer", reviewer if inbox_wakes else None),
                         ("deputy", deputy if rec.get("target") is None else None)):
            if not role:
                continue
            item = next_item(rec, to)
            if not item or not due(item):
                continue
            current_deputy = to == "deputy" and appointed_deputy(role)
            here = (deputy_target and deputy_target["machine"] == machine if current_deputy
                    else one_machine or role["reach"].get("machine") == machine)
            if here:
                due_now.append([rec["id"], item["ref"]])
        for i in outbox:
            if i.get("delivered_at"):
                continue
            route = decision_routes.get(f"{rec['id']}:{i['ref']}")
            if needs_job_route(rec, i) and process_owns_route(route):
                continue
            target = (registered_destination(rec, i, route) if inbox_wakes
                      else registered_asker_destination(rec, i, route))
            if target and target["machine"] == machine and i.get("registered_asker_wake") != target:
                due_now.append([rec["id"], i["ref"]])
            # The listener's in-memory confirmation may have timed out or restarted.
            # Only the original machine can check the receipt. Never type a second copy.
            session = i.get("return_receipt")
            if (session and not i.get("delivered_at")
                    and ((one_machine and i.get("to") != "deputy") or (session["machine"] or config.hub()) == machine)):
                if i.get("typed_at") or store.now() - store.parse(i["sent_at"]) >= timedelta(seconds=TYPED_SECONDS):
                    due_now.append([rec["id"], i["ref"]])
                continue
            if (route is None and i.get("stray") and not registered_transfer_notice(rec, i)
                    and not i.get("job_decision_target") and not i.get("job_decision_obsolete_at")
                    and "return_owner_revision" not in i
                    and not i.get("to") and not i.get("delivered_at") and not i.get("seen_by_agent")
                    and not replies_in_record(rec, i)
                    and not suppressed(rec, i)
                    and datetime.fromisoformat(i["created"]) >= cutoff):
                strays.append([rec["id"], i["ref"], rec.get("reach") or {}])
    return due_now, strays


def claim(rec, ref, machine):
    """This machine has the stray's session, so the card's answers go to it from now on. False if another
    machine took it first."""
    item = next((i for i in rec.get("outbox", []) if i["ref"] == ref), None)
    if (not item or not item.get("stray") or item.get("delivered_at") or item.get("seen_by_agent")
            or "return_owner_revision" in item or registered_transfer_notice(rec, item)):
        return False
    item.update(stray=False, inbox_only=False, next_try=store.iso())
    rec["reach"] = dict(rec.get("reach") or {}, machine=machine)
    store.event(rec, "claimed", ref=ref, machine=machine)
    return True
