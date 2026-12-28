"""The morning list: once a day, one message in the approvals channel naming every card that waits on the
approver, kept current all day as they answer. The approver gets a fresh one any time by posting in the channel,
and answers a card from it in one tap: Approve, Deny, or Remove it from the list.

Cards pile up in the channel and the approver loses track of which still wait on them. A line that stops
waiting is struck through with what happened. New cards join the next list, and a settled card with a new
version returns to the current list. Only the newest list is kept current.
"""
import hashlib
import json
import logging
import os
import tempfile
import threading
from datetime import datetime, timedelta

from . import cards, config, core, slackapi, store

log = logging.getLogger("approvals")

HOUR = 8                        # posted at 8:00 am in the workspace's timezone
WAITING = {"pending", "question"}
GROUPS = ["🔴 *Expires today*", "🟡 *Expires tomorrow*", "⚪ *Later*"]


_lock = threading.Lock()        # the sweep and a button press's follow-up both edit the list
_rendered_snapshot = None
_rendered = {}                  # last successful render's settings and state for each target


def _path(target=None):
    if target is None:
        return config.HOME / "digest.json"
    return config.HOME / f"digest-{target}.json"


def load_state(target=None):
    try:
        return json.loads(_path(target).read_text())
    except FileNotFoundError:
        return None


def _save_state(st, target=None):
    fd, tmp = tempfile.mkstemp(dir=config.HOME, prefix=".tmp-digest-", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, _path(target))


def waiting(rec):
    """Waiting on the approver: a card or question he hasn't answered, or a yes with a condition only he can clear."""
    return (not rec.get("reopened") and not cards.handed(rec)
            and ((rec["status"] in WAITING and not cards.waiting_on(rec)) or bool(cards.on_you(rec))))


def held_by(rec):
    """The leader a card was handed to and still waits on, as their list's name (None is the default approver's), with
    the hand-off: (target, send). None when it isn't handed, or went to a teammate with no list of their own."""
    if not cards.handed(rec) or rec.get("reopened") or cards.waiting_on(rec):
        return None
    send = cards.also_on(rec, len(rec["versions"]))
    return next(((name, send) for name, t in config.targets().items()
                 if t["approver"] == send["user"] and name != rec.get("target")), None)


def _put_off(rec, day):
    """The approver put it off until a day after the list's. On the day they chose it's back, from that morning's list,
    and a version posted since is back at once: they put off the one they saw."""
    sleep, revised = rec.get("sleep") or {}, _last(rec, "revised")
    return (bool(sleep.get("until")) and rec["status"] in WAITING and cards.local(store.parse(sleep["until"])).date() > day
            and not (revised and revised > store.parse(sleep["at"])))


def _on_list(rec, day):
    return waiting(rec) and not cards.open_ended(rec) and not _put_off(rec, day)


def by_leader(records):
    """One short row for each card waiting on its approver, by the morning list's own rule and in its order: whichever
    comes first, the time its yes is needed or the time it closes. A card they put off keeps its note, so whoever counts
    can leave it out. An approved card with a step only they can take has neither time, and comes last. A card handed to
    another leader is on that leader's list instead, and closes there when it goes back."""
    day = cards.local(store.now()).date()
    rows = [{"id": r["id"], "title": r["title"], "agent": r["agent"], "for": config.card_target(r)["approver_name"],
             "closes": r["deadline"] if r["status"] in WAITING else None, **({"open_ended": True} if cards.open_ended(r) else {}), **({"yes_by": r["yes_by"]} if r["status"] in WAITING and _yes_by(r) else {}),
             **({"put_off": core.put_off(r) or "put off"} if _put_off(r, day) else {})}
            for r in records if _ours(r) and waiting(r)]
    for r in records:
        if _ours(r) and (held := held_by(r)):
            name, send = held
            rows.append({"id": r["id"], "title": r["title"], "agent": r["agent"], "for": config.target(name)["approver_name"],
                         "closes": store.iso(_goes_back(r, send)), "handed_by": config.card_target(r)["approver_name"]})
    return sorted(rows, key=lambda row: (not row["closes"], row["closes"] and store.parse(row.get("yes_by") or row["closes"])))


def _goes_back(rec, send):
    """When a handed card stops waiting on whoever has it: it goes back to its approver, or closes if that's sooner.
    An assigned card only closes."""
    return min(store.parse(t) for t in (send.get("return_at"), rec["deadline"]) if t)


def _in_workspace(rec):
    """Real cards in a real run; TEST cards only in a test run."""
    return bool(rec.get("test")) == config.is_test_run()


def _ours(rec):
    """Real cards on the real list; a test run's list covers only TEST cards."""
    return bool(rec.get("thread_ts")) and _in_workspace(rec)


def _card_ref(rec):
    """Slack permalink when posted, or plain card ID flagged unlinked when thread_ts is missing."""
    if rec.get("thread_ts"):
        return f"<{slackapi.message_url(rec['thread_ts'], **config.channel_args(rec))}|{rec['id']}>"
    if rec.get("held") and (url := cards.review_url(rec)):   # settled before the approver saw it, so never posted
        return f"<{url}|{rec['id']}>"
    if rec.get("post_uncertain"):
        return f"{rec['id']} _(Slack link unavailable; post uncertain)_"
    return f"{rec['id']} _(Slack link unavailable)_"


def _last(rec, *kinds):
    at = [e["at"] for e in rec.get("events") or [] if e["kind"] in kinds]
    return datetime.fromisoformat(at[-1]) if at else None


def waiting_since(rec):
    """When it last came to the approver: the card, its newest version, or the agent's question."""
    return _last(rec, "revised", "question") or datetime.fromisoformat(rec["created"])


def _at(dt, day):
    """'4:47 pm' on the list's own day, 'Sat 4:47 pm' within the week, 'Nov 9 4:47 pm' beyond it."""
    d = cards.local(dt)
    t = d.strftime("%I:%M %p").lstrip("0").lower()
    if d.date() == day:
        return t
    if abs((d.date() - day).days) < 6:
        return d.strftime("%a ") + t
    return d.strftime("%b ") + str(d.day) + " " + t


def _yes_by(rec):
    """When its maker needs the yes, if that's before the card closes. An answered card keeps it, so its line is crossed
    off where it stood."""
    by = rec.get("yes_by") and store.parse(rec["yes_by"])
    return by if by and by < store.parse(rec["deadline"]) else None


def _due(rec):
    """What the list goes by: the time the yes is needed, else when the card closes."""
    return _yes_by(rec) or store.parse(rec["deadline"])


def _group(rec, day):
    d = cards.local(_due(rec)).date()
    return 0 if d <= day else 1 if d == day + timedelta(days=1) else 2


def _title(rec):
    t = cards.esc(" ".join(str(rec["title"]).split()))
    return t if len(t) <= 140 else t[:137].rstrip() + "…"


def _outcome(rec, day):
    """What happened to a card that no longer waits on the approver."""
    if cards.handed(rec):
        send = cards.also_on(rec, len(rec["versions"]))
        return f"⏳ You {'assigned' if cards.assigned(send) else 'handed'} it to {cards.esc(send['name'])}, {_at(store.parse(send['at']), day)}"
    if _put_off(rec, day):
        until = cards.local(store.parse(rec["sleep"]["until"]))
        return f"💤 You put it off until {until:%b} {until.day}"
    s, d = rec["status"], rec.get("decision") or {}
    if cards.auto_approved(rec):
        return f"🤖 Auto-approved by {cards.esc(d['by'])}, {_at(datetime.fromisoformat(d['at']), day)}"
    member = cards.teammate(rec, d)
    who = cards.esc(member) if member else "You"
    if s in ("approved", "declined", "done") and (kept := cards.recorded(rec, d)):
        verdict = "❌ Declined" if d["verdict"] == "declined" else "✅ Approved"
        return f"{verdict}, {cards.esc(kept)}, {_at(datetime.fromisoformat(d['at']), day)}"
    if s in ("approved", "done"):
        return f"✅ {who} approved it, {_at(datetime.fromisoformat(d['at']), day)}" if d.get("at") else "✅ Approved"
    if s == "declined":
        return f"❌ {who} declined it, {_at(datetime.fromisoformat(d['at']), day)}"
    if s == "revising":
        if rec.get("reopened"):
            return "🔄 Reopened, waiting for a new version"
        reply = cards.last_reply(rec)
        member = cards.teammate(rec, reply)
        who = cards.esc(member) if member else "You"
        at = store.parse(reply["at"]) if member else _last(rec, "feedback", "answer")
        return f"💬 {who} replied {_at(at, day)}; the agent is working on it"
    if s == "expired":
        return f"⌛ No answer by {_at(datetime.fromisoformat(rec['deadline']), day)}, so not approved"
    if s == "withdrawn" and cards.removed(rec):
        return f"🗑️ You removed it, {_at(datetime.fromisoformat(rec['withdrawn']['at']), day)}"
    if s == "withdrawn":
        return f"↩️ The agent withdrew it, {_at(datetime.fromisoformat(rec['withdrawn']['at']), day)}"
    return s


def _buttons(rec):
    """One tap answers a card from the list, as the card's own buttons would: Approve says yes to all of it (every
    plain row of a set, every item of a batch; a choice gets its options instead), Deny says no, and Remove takes it
    off the list without a verdict on the idea. A choice shown in pictures or videos has no pick here: it's decided by
    looking."""
    c = rec["versions"][-1]["card"]
    n = len(rec["versions"])
    base = f"{rec['id']}|{n}"
    menu = cards.hand_menu(rec, n)
    if c.get("parts"):
        # Approve all covers two or more plain rows; every other open row (one that needs its own yes, a pick, or the
        # one plain row left) gets its own button, as on the card, named for its row when the line has several. Without
        # them a release card, whose rows all need their own yes, showed only Deny and Remove here.
        rows, left = cards.approve_all_rows(rec), cards.open_rows(rec)
        yes = [cards.button(f"Approve all {len(rows)}" if len(rows) == len(left) else f"Approve {len(rows)} of {len(left)}",
                            f"{base}|all", "primary")] if len(rows) >= 2 else []
        for j, p in left:
            if len(rows) < 2 or (j, p) not in rows:
                yes += _row_buttons(base, j, p, named=len(left) > 1)
        yes = yes[:cards.ACTIONS_MAX - 2 - bool(menu)]   # the card has the rest
    elif c.get("options"):
        yes = [] if any(o.get("image") or o.get("video") for o in c["options"]) else [
            cards.button(cards.option_button(o), f"{base}|pick:{i}",
                         "primary" if o["name"] == c.get("pick") else None) for i, o in enumerate(c["options"])]
    else:
        yes = [cards.button(f"Approve all {len(c['items'])}" if c.get("items") else "Approve", f"{base}|approve", "primary")]
    return {"type": "actions", "block_id": f"list|{base}",
            "elements": yes + [cards.button("Deny", f"{base}|decline", "danger"), cards.button("Remove", f"{base}|remove")]
            + ([menu] if menu else [])}


def _row_buttons(base, j, p, named):
    """One row's yes on the list, the same press as its own buttons on the card: Approve, or its options."""
    title = " ".join(str(p["title"]).split())
    if p.get("options"):
        return [cards.button(f"{title}: {cards.option_button(o)}" if named else cards.option_button(o), f"{base}|p{j}:pick:{i}",
                             "primary" if o["name"] == p.get("pick") else None) for i, o in enumerate(p["options"])]
    return [cards.button(f"Approve {title}" if named else "Approve", f"{base}|p{j}:approve", "primary")]


def _line(rec, day, detail=None, team=False, *, dashboard_links=False):
    """The card, linked, then one gray line; a card waiting on the approver's answer gets its buttons under them. A
    card no longer waiting is struck through."""
    n = len(rec["versions"])
    emoji = cards.kind_mark(rec["versions"][-1]["card"])
    owner = cards.owner_line(rec, visual=True)
    owner_prefix = f"{owner}\n" if owner else ""
    ts = core.card_ts(rec) if any(v.get("reopen_kind") for v in rec["versions"]) else rec["thread_ts"]
    link = f"<{slackapi.message_url(ts, **config.channel_args(rec))}|{rec['id']}>"
    rlink = cards.review_link(rec) if dashboard_links else None
    rlink_suffix = f" · {rlink}" if rlink else ""
    if team and cards.handed(rec):
        send = cards.also_on(rec, n)
        name = cards.esc(send["name"])
        detail = f"with {name} since {_at(store.parse(send['at']), day)}"
        if by := _yes_by(rec):
            detail += f" · *yes needed by {_at(by, day)}*"
        if response := cards.responded(rec, send):
            detail += f" · {name} responded {_at(store.parse(response['at']), day)}"
        elif not cards.assigned(send):
            detail += f" · back to you {_at(store.parse(send['return_at']), day)}"
        return [cards.md(f"{emoji} {link}  *{_title(rec)}*"), cards.ctx(f"{owner_prefix}{detail}{rlink_suffix}"), _buttons(rec)]
    if team or (detail is None and not _on_list(rec, day)):
        outcome = "↩️ Back with you" if team and _on_list(rec, day) else _outcome(rec, day)
        return [cards.md(f"{emoji} ~{link}  {_title(rec)}~"), cards.ctx(f"{owner_prefix}{outcome}{rlink_suffix}")]
    if detail is None and rec["status"] not in WAITING:
        detail = f"⏳ waiting on you: {cards.esc(cards.on_you(rec)['text'])}"
    buttons, view = [], ""
    if detail is None:
        asked = "❓ asked you a question · " if rec["status"] == "question" else ""
        needed = f" · *yes needed by {_at(by, day)}*" if (by := _yes_by(rec)) else ""
        expires = "" if cards.open_ended(rec) else f" · expires {_at(datetime.fromisoformat(rec['deadline']), day)}"
        detail = f"{asked}since {_at(waiting_since(rec), day)}{needed}{expires}"
        buttons = [_buttons(rec)]
        call = cards.call_on(rec, n) if rec.get("target") is not None else None   # a named approver's list only
        if call and call["call"] == "his" and not config.deputy_quiet(rec.get("target")):
            view = f"\n🤖 {cards.esc(call['by'])} left this for you: {cards.esc(core.one_line(call['why']))}"
    return [cards.md(f"{emoji} {link}  *{_title(rec)}*"), cards.ctx(f"{owner_prefix}{detail}{rlink_suffix}{view}")] + buttons


def _handed_line(rec, target, day):
    """A card another leader handed to this one. It links to the message they got, whose buttons answer it."""
    held, by = held_by(rec), cards.esc(config.card_target(rec)["approver_name"])
    send = next((s for s in reversed(rec.get("also", []))
                 if s["user"] == config.target(target)["approver"] and s.get("handed")), {})
    link = f"<{slackapi.message_url(send['ts'], channel_id=send['channel'])}|{rec['id']}>" if send.get("ts") else rec["id"]
    emoji = cards.kind_mark(rec["versions"][-1]["card"])
    if held and held[0] == target:
        since, ends = _at(store.parse(send["at"]), day), _at(_goes_back(rec, send), day)
        detail = f"from {by} since {since} · expires {ends}" if cards.assigned(send) else f"since {since} · back to {by} {ends}"
        if note := send["handed"].get("note"):
            detail += f"\n{by}'s note: {cards.esc(note)}"
        return [cards.md(f"{emoji} {link}  *{_title(rec)}*"), cards.ctx(detail)]
    return [cards.md(f"{emoji} ~{link}  {_title(rec)}~"), cards.ctx("No longer waiting on you")]


def render(st, records):
    """The list's blocks, its notification text, and a hash of its content that ignores the 'updated' stamp."""
    day = datetime.fromisoformat(st["date"]).date()
    by_id = {r["id"]: r for r in records}
    listed = [by_id[i] for i in st["listed"] if i in by_id]
    team = [by_id[i] for i in st.get("team", []) if i in by_id]
    listed += [r for r in team if _on_list(r, day)]
    closed = [by_id[i] for i in st["closed"] if i in by_id]
    handed = [by_id[i] for i in st.get("handed", []) if i in by_id]
    still = (sum(1 for r in listed if _on_list(r, day))
             + sum(1 for r in handed if (h := held_by(r)) and h[0] == st.get("target")))
    with_team = sum(1 for r in records if cards.handed(r) and r["id"] not in st.get("handed", []))
    n = len(listed) + len(handed)
    if n and still == n:
        headline = f"{n} cards are waiting on you" if n > 1 else "1 card is waiting on you"
    elif still:
        headline = f"{still} of {n} still waiting on you"
    elif with_team:
        headline = f"Nothing is waiting on you · {with_team} with your team"
    elif n:
        headline = f"Nothing left waiting on you: all {n} are answered or closed"
    else:
        headline = "Nothing is waiting on you"
    # A list the approver just asked for needs no ping.
    mention = f"<@{config.target(st.get("target"))['approver']}> " if (listed or handed or team or closed) and not st.get("asked") else ""
    icon = "📋" if st.get("asked") else "☀️"

    qurl = cards.waiting_queue_url() if st.get("dashboard_links") else None
    use_dashboard_links = qurl is not None
    queue_link = f"<{qurl}|Open all waiting on dashboard>" if qurl else None

    # Each line in order, a heading riding with the first line under it so it never shows alone.
    # Cards another leader handed over come first: there are few, and a long list is cut off at the end.
    chunks = []
    for i, r in enumerate(handed):
        chunks.append(("listed", ([cards.md("🤝 *Handed to you* · tap the number to answer")] if i == 0 else [])
                       + _handed_line(r, st.get("target"), day)))
    for g, label in enumerate(GROUPS):
        rows = sorted((r for r in listed if _group(r, day) == g), key=_due)
        if g < 2 and any(_yes_by(r) for r in rows):
            label = label.replace("Expires", "Needed or expires")
        chunks += [("listed", ([cards.md(label)] if i == 0 else []) + _line(r, day, dashboard_links=use_dashboard_links)) for i, r in enumerate(rows)]
    for i, r in enumerate(sorted(team, key=_due)):
        chunks.append(("team", ([cards.md("⏳ *With your team*")] if i == 0 else []) + _line(r, day, team=True, dashboard_links=use_dashboard_links)))
    for i, r in enumerate(sorted(closed, key=lambda r: r["deadline"])):
        head = [{"type": "divider"}, cards.md("⏰ *Closed with no answer since the last list*"),
                cards.ctx("The agent dropped these. A reply in the card's thread reopens it.")] if i == 0 else []
        expired = _last(r, "expired") or datetime.fromisoformat(r["deadline"])
        chunks.append(("closed", head + _line(r, day, None if r["status"] != "expired" else f"closed {_at(expired, day)}",
                                             dashboard_links=use_dashboard_links)))

    top = [cards.ctx("🧪 *TEST list.* It covers TEST cards only and gets deleted after testing.")] if config.is_test_run() else []
    top.append(cards.md(f"{mention}{icon} *{headline}*"))
    room = cards.BLOCKS_MAX - len(top) - 3   # Slack's limit, less the date line, "…and N more" and the last line
    body = []
    for k, (_, chunk) in enumerate(chunks):
        if len(body) + len(chunk) > room:
            rest = [kind for kind, _ in chunks[k:]]
            rem_listed = rest.count("listed")
            rem_team = rest.count("team")
            rem_closed = rest.count("closed")
            extras = []
            if rem_team:
                extras.append(f"{rem_team} with your team")
            if rem_closed:
                extras.append(f"{rem_closed} closed")
            if rem_listed and extras:
                more = f"…and {rem_listed} more waiting on you (plus {', '.join(extras)})."
            elif rem_listed:
                more = f"…and {rem_listed} more."
            else:
                more = f"…and {', '.join(extras)} not shown."
            overflow_tail = f"{queue_link} · " if queue_link and rem_listed else ""
            body.append(cards.ctx(f"{more} {overflow_tail}Answer some, then post in the channel for a fresh list."))
            break
        body += chunk
    if listed or team or closed:
        if use_dashboard_links:
            body.append(cards.ctx("Open on dashboard to review and answer. Tap a card number for its Slack thread."))
        else:
            body.append(cards.ctx("Approve, Deny or Remove answers a card right here; tap its number to read it first. "
                                  "Each line crosses off when you answer it."))
    sub = day.strftime("%A, %b ") + str(day.day) + (" · soonest deadline first" if listed else "")
    if queue_link and listed:
        sub += f" · {queue_link}"
    content = hashlib.sha256(json.dumps(top + [cards.ctx(sub)] + body, sort_keys=True).encode()).hexdigest()
    if st.get("updated_at"):
        sub += " · updated " + _at(datetime.fromisoformat(st["updated_at"]), day)
    return top + [cards.ctx(sub)] + body, f"{mention}{icon} {headline}", content


# ---------- a list in the approver's own groups ----------
#
# An approver whose settings name `list_groups` gets every waiting card under those headings, over as many messages as
# that takes. What each message ("page") lists, and in what order, is settled when the list is posted, so a line never
# moves while they work down it. A page is {"ts", "content", "sections": [[heading, [card ids]], ...]}.

OTHER, TEAM, CLOSED = "Other", "⏳ With your team", "⏰ Closed with no answer since the last list"


def _stays(rec, st, day):
    """Still waiting on the approver whose list this is, whether it's their own card or one handed to them."""
    if rec.get("target") != st.get("target"):
        held = held_by(rec)
        return bool(held) and held[0] == st.get("target")
    return _on_list(rec, day)


def _ends(rec, st):
    """What a card is sorted by: when it's due, or when a card handed to this approver goes back or closes."""
    held = held_by(rec) if rec.get("target") != st.get("target") else None
    return _goes_back(rec, held[1]) if held else _due(rec)


def _short(rec, st, heading, day):
    """A card in two blocks instead of three: its line with its gray line under it, then its buttons."""
    links = bool(st.get("dashboard_links")) and cards.waiting_queue_url() is not None
    if rec.get("target") != st.get("target"):
        line = _handed_line(rec, st.get("target"), day)
    elif heading == TEAM and not _on_list(rec, day):
        line = _line(rec, day, team=True, dashboard_links=links)
    elif heading == CLOSED and rec["status"] == "expired":
        closed = _last(rec, "expired") or store.parse(rec["deadline"])
        line = _line(rec, day, f"closed {_at(closed, day)}", dashboard_links=links)
    else:
        line = _line(rec, day, dashboard_links=links)
    mark = ""
    if _stays(rec, st, day):
        due = cards.local(_ends(rec, st)).date()
        mark = "🔴 " if due <= day else "🟡 " if due == day + timedelta(days=1) else ""
    detail, owner = line[1]["elements"][0]["text"], cards.owner_line(rec, visual=True)
    if owner and detail.startswith(owner + "\n"):   # one line on a phone, not two
        first, *rest = detail[len(owner) + 1:].split("\n")
        detail = "\n".join([f"{first} · {owner}", *rest])
    return [cards.md(f"{line[0]['text']['text']}\n{mark}{detail}")] + line[2:]


def _lay_out(st, records, groups):
    """The pages of a new list: a group stays in one message when it fits in one."""
    by_id = {r["id"]: r for r in records}
    waiting_ids = st["listed"] + st.get("handed", [])
    sections = [(g, sorted((by_id[i] for i in waiting_ids if by_id[i].get("list_group") == g), key=lambda r: _ends(r, st)))
                for g in groups]
    sections.append((OTHER, sorted((by_id[i] for i in waiting_ids if by_id[i].get("list_group") not in groups),
                                   key=lambda r: _ends(r, st))))
    sections += [(TEAM, sorted((by_id[i] for i in st["team"]), key=_due)),
                 (CLOSED, sorted((by_id[i] for i in st["closed"]), key=_due))]
    pages = [{"ts": None, "sections": []}]
    for heading, recs in sections:
        if not recs:
            continue
        here = pages[-1]["sections"]
        if here and not _fits(here + [[heading, recs]]) and _fits([[heading, recs]]):
            here = []
            pages.append({"ts": None, "sections": here})
        here.append([heading, []])
        for r in recs:
            here[-1][1].append(r["id"])
            if not _fits(here):
                here[-1][1].pop()
                if not here[-1][1]:
                    here.pop()
                here = [[heading, [r["id"]]]]
                pages.append({"ts": None, "sections": here})
    return pages


def _fits(sections):
    """Whether these fit in one message, at two blocks a card, since a crossed-off one can come back with its buttons.
    Five blocks are kept for the test line, the headline, its two gray lines and the last line."""
    return sum(1 + 2 * len(some) for _, some in sections) <= cards.BLOCKS_MAX - 5


def _take_back(st, records):
    """Cards under With your team or Closed that wait on the approver again leave those headings: their ids."""
    day = datetime.fromisoformat(st["date"]).date()
    again = {r["id"] for r in records if _stays(r, st, day)}
    back = []
    for page in st["pages"]:
        for heading, ids in page["sections"]:
            if heading in (TEAM, CLOSED):
                back += [i for i in ids if i in again]
                ids[:] = [i for i in ids if i not in again]
        page["sections"] = [s for s in page["sections"] if s[1]]
    return back


def _add_late(st, rec, groups):
    """A card that joins a posted list goes at its end: under its heading if the last message has it."""
    heading = rec.get("list_group") if rec.get("list_group") in groups else OTHER
    here = st["pages"][-1]["sections"]
    ids = next((ids for h, ids in here if h == heading), None)
    if ids is None:
        ids = []
        here.append([heading, ids])
    ids.append(rec["id"])
    if not _fits(here):
        ids.pop()
        if not ids:
            here.pop()
        st["pages"].append({"ts": None, "sections": [[heading, [rec["id"]]]]})


def render_pages(st, records):
    """Each message of a grouped list: its blocks, notification text and content hash, as render gives for one."""
    day = datetime.fromisoformat(st["date"]).date()
    by_id = {r["id"]: r for r in records}
    ids = {}   # each heading's cards, over every message
    for page in st["pages"]:
        for heading, some in page["sections"]:
            ids.setdefault(heading, []).extend(i for i in some if i in by_id)
    left = {h: sum(_stays(by_id[i], st, day) for i in some) for h, some in ids.items()}
    still = sum(left.values())
    asked_for = sum(len(some) for h, some in ids.items() if h not in (TEAM, CLOSED))
    if still:
        headline = f"{still} card{' is' if still == 1 else 's are'} waiting on you"
    elif asked_for:
        headline = f"Nothing left waiting on you: all {asked_for} are answered or closed"
    else:
        headline = "Nothing is waiting on you"
    icon = "📋" if st.get("asked") else "☀️"
    mention = f"<@{config.target(st.get('target'))['approver']}> " if ids and not st.get("asked") else ""
    counts = " · ".join(f"{h} {n}" for h, n in left.items() if n and h not in (TEAM, CLOSED))
    sub = day.strftime("%A, %b ") + str(day.day) + (" · soonest deadline first in each group" if still else "")
    if (qurl := cards.waiting_queue_url() if st.get("dashboard_links") else None) and still:
        sub += f" · <{qurl}|Open all waiting on dashboard>"
    out, seen = [], set()
    for k, page in enumerate(st["pages"]):
        body = []
        for heading, some in page["sections"]:
            n, w = len(ids[heading]), left[heading]
            count = n if heading in (TEAM, CLOSED) or w == n else f"{w} of {n} left" if w else f"all {n} answered or closed"
            body.append(cards.md(f"*{heading}* · {count}" + (" _(continued)_" if heading in seen else "")))
            seen.add(heading)
            for i in some:
                if i in by_id:
                    body += _short(by_id[i], st, heading, day)
        if k and not body:   # Slack refuses a message with nothing in it
            body.append(cards.ctx("These cards are waiting on you again, in the last message."))
        if ids and k == len(st["pages"]) - 1:
            body.append(cards.ctx("Approve, Deny or Remove answers a card right here; tap its number to read it first. "
                                  "Each line crosses off when you answer it."))
        top, stamp, text = [], [], f"{icon} {', '.join(h for h, _ in page['sections'])}"
        if k == 0:
            if config.is_test_run():
                top.append(cards.ctx("🧪 *TEST list.* It covers TEST cards only and gets deleted after testing."))
            top.append(cards.md(f"{mention}{icon} *{headline}*"))
            if counts:
                top.append(cards.ctx(cards.esc(counts)))
            text = f"{mention}{icon} {headline}"
            stamp = [cards.ctx(sub + (f" · updated {_at(store.parse(st['updated_at']), day)}" if st.get("updated_at") else ""))]
        content = hashlib.sha256(json.dumps(top + [sub] + body, sort_keys=True).encode()).hexdigest()
        out.append((top + stamp + body, text, content))
    return out


def _put_pages(st, records, target, sender=None, first_only=False, **kw):
    """Post the messages Slack doesn't have yet and edit those that changed, saving after each so a failure is picked
    up where it stopped."""
    for page, (blocks, text, content) in zip(st["pages"], render_pages(st, records)):
        if page["ts"] is None:
            page["ts"] = slackapi.post(blocks, text, **({"sender": sender} if sender else {}), **kw)
        elif content != page["content"]:
            slackapi.update(page["ts"], blocks, text, **kw)
        else:
            continue
        page["content"] = content
        st["ts"] = st["pages"][0]["ts"]
        _save_state(st, target)
        if first_only:
            return


def tick(now=None, asked=False, target=None):
    """Post the morning list once it's due, or a fresh list when the approver asked for one; otherwise keep the
    newest list current. Called every few seconds, and right after a button press so its line crosses off at once.
    State changes only after Slack accepts the post or edit, so a failure is retried next time."""
    with _lock:
        _tick(now, asked, target)


def _tick(now, asked, target=None):
    global _rendered_snapshot
    now = now or store.now()
    local = cards.local(now)
    selected = config.target(target)
    kw = {"channel_id": selected["channel"]} if target is not None else {}
    st = load_state(target) if target is not None else load_state()
    all_records = store.all_records(shared=True, wait=True)
    eight = local.replace(hour=HOUR, minute=0, second=0, microsecond=0)
    morning = local >= eight and (not st or datetime.fromisoformat(st["posted_at"]) < eight)
    # The list's date determines its time labels. The morning post and explicit
    # requests still run on time, even when no card changed. Read fresh card
    # revisions, current settings and saved list state before skipping a render.
    if all_records is not _rendered_snapshot:
        _rendered_snapshot = all_records
        _rendered.clear()
    key = (config.HOME, target, config.is_test_run())
    settings = config.settings()
    # The hand menu preserves the configured team order, which dict equality ignores.
    settings_key = (settings, tuple(settings.get("team") or ()))
    if not morning and not asked and st and _rendered.get(key) == (settings_key, st):
        return
    records = [r for r in all_records if _ours(r) and r.get("target") == target]
    came = [r for r in all_records if _ours(r) and (held := held_by(r)) and held[0] == target]
    if morning or asked:
        since = datetime.fromisoformat(st["posted_at"]) if st else now - timedelta(days=1)
        new = {
            "date": local.date().isoformat(), "asked": not morning, "target": target,
            "listed": [r["id"] for r in records if _on_list(r, local.date())],
            "team": [r["id"] for r in records if cards.handed(r)],
            "closed": [r["id"] for r in records if r["status"] == "expired" and (_last(r, "expired") or now) >= since],
            "posted_at": store.iso(now), "updated_at": None,
        }
        if came:
            new["handed"] = [r["id"] for r in came]
        if cards.waiting_queue_url() is not None:
            new["dashboard_links"] = True
        sender = config.settings().get("list_as")
        sender = config.sender(sender, "list_as") if sender is not None else None
        if groups := selected.get("list_groups"):
            new["pages"] = _lay_out(new, records + came, groups)
            _put_pages(new, records + came, target, sender, first_only=True, **kw)
        else:
            blocks, text, content = render(new, records + came)
            new["ts"] = slackapi.post(blocks, text, sender=sender, **kw) if sender else slackapi.post(blocks, text, **kw)
            new["content"] = content
            _save_state(new, target) if target is not None else _save_state(new)
            _rendered[key] = (settings_key, new)
        log.info("%s posted: %d waiting, %d closed with no answer", "morning list" if morning else "list asked for",
                 len(new["listed"]), len(new["closed"]))
        if st:
            _retire(st, new, **kw)
        if new.get("pages"):
            try:
                _put_pages(new, records + came, target, sender, **kw)
                _rendered[key] = (settings_key, new)
            except Exception as e:
                log.warning("the rest of the list wasn't posted, the next sweep will retry: %s", e)
        if morning:
            try:
                summary_records = [r for r in all_records if _in_workspace(r) and r.get("target") == target]
                rendered = summary(store.deputy(target), eight - timedelta(days=1), summary_records, until=eight, named=target is not None)
                if rendered:
                    slackapi.post(*rendered, sender=sender, **kw) if sender else slackapi.post(*rendered, **kw)
                    log.info("the deputy's summary posted")
            except Exception as e:
                log.warning("the deputy's summary wasn't posted: %s", e)
        return
    if not st:
        return
    added = [r["id"] for r in records if r["id"] not in st["listed"] and r["id"] not in st.get("team", [])
             and _on_list(r, datetime.fromisoformat(st["date"]).date()) and any(v.get("reopen_kind") for v in r["versions"])]
    if added:
        st["listed"] += added
        st["closed"] = [rid for rid in st["closed"] if rid not in added]
    # A hand-off can be due back the same day, so it joins the current list rather than the next one.
    if new_here := [r["id"] for r in came if r["id"] not in st.get("handed", [])]:
        st["handed"] = st.get("handed", []) + new_here
    records += [r for r in all_records if r["id"] in st.get("handed", []) and r.get("target") != target]
    if st.get("pages"):
        late = added + new_here + _take_back(st, records)
        on = {i for page in st["pages"] for _, ids in page["sections"] for i in ids}
        for r in records:
            if r["id"] in late and r["id"] not in on:
                _add_late(st, r, selected.get("list_groups") or [])
        if any(p["ts"] is None or p["content"] != content for p, (_, _, content) in zip(st["pages"], render_pages(st, records))):
            st["updated_at"] = store.iso(now)
            sender = config.settings().get("list_as")
            _put_pages(st, records, target, config.sender(sender, "list_as") if sender else None, **kw)
            log.info("list of %s updated", st["posted_at"])
        _rendered[key] = (settings_key, st)
        return
    _, _, content = render(st, records)
    if content == st.get("content"):
        _rendered[key] = (settings_key, st)
        return
    st["updated_at"] = store.iso(now)
    blocks, text, content = render(st, records)
    slackapi.update(st["ts"], blocks, text, **kw)
    st["content"] = content
    _save_state(st, target) if target is not None else _save_state(st)
    _rendered[key] = (settings_key, st)
    log.info("list of %s updated", st["posted_at"])


def _retire(old, new, **kw):
    """Shrink the replaced list to a link to the new one, so the channel never shows two lists that disagree."""
    when = _at(datetime.fromisoformat(new["posted_at"]), datetime.fromisoformat(old["date"]).date())
    text = f"Replaced by <{slackapi.message_url(new['ts'], **kw)}|a newer list> posted {when}."
    try:
        slackapi.update(old["ts"], [cards.ctx(text)], text, **kw)
    except Exception as e:
        log.warning("couldn't shrink the replaced list %s: %s", old["ts"], e)
    for page in (old.get("pages") or [])[1:]:   # one line says it for the whole list
        if page["ts"]:
            try:
                slackapi.delete(page["ts"], **kw)
            except Exception as e:
                log.warning("couldn't take down the replaced list's message %s: %s", page["ts"], e)


# ---------- the deputy's summary ----------

SECTION_MAX = 2900   # a section block holds 3,000 characters


def _switch(live):
    """The summary's one button: the approver's own switch for auto-approval."""
    b = (cards.button("Pause auto-approval", "deputy|0|pause") if live else
         cards.button("Turn auto-approval on", "deputy|0|live", "primary"))
    return {"type": "actions", "block_id": "deputy", "elements": [b]}


def switched(blocks, live, at):
    """The summary after its button: the other button, and who switched auto-approval when."""
    keep = [b for b in blocks if b.get("block_id") not in ("deputy", "deputy-mode")]
    line = cards.ctx(f"Auto-approval {'turned on' if live else 'paused'} by {config.settings()['approver_name']}, {cards.when(at)}")
    return keep + [dict(line, block_id="deputy-mode"), _switch(live)]


def _recorded_outcome(rec, e):
    """An answer an agent recorded, naming the part it is about, or None for one given on the card."""
    kept = cards.recorded(rec, e)
    what = f" part {e['part']}" if e.get("part") else ""
    return kept and f"{'❌ declined' if e['verdict'] == 'declined' else '✅ approved'}{what}, {cards.esc(kept)}"


def _what_he_did(rec, n):
    """What the approver did on version n of a card the deputy would have approved, and which count it goes in:
    approved without a word (A), replied on or declined (B), still open or withdrawn (C)."""
    if cards.removed(rec):
        return "🗑️ you removed it", "B"
    if rec["status"] == "withdrawn":
        return "↩️ the agent withdrew it", "C"
    if core.plain_yes(rec, n):
        return "✅ you approved it", "A"
    posted = rec["versions"][n - 1].get("posted_at") or rec["created"]
    his = [e for e in rec.get("events") or [] if e["at"] >= posted and (
        e["kind"] in ("feedback", "answer", "comment")
        or e["kind"] in ("decision", "part") and e.get("version") == n and e.get("verdict") != "expired")]
    if kept := [words for e in his if e.get("version") == n and (words := _recorded_outcome(rec, e))]:
        return "; ".join(kept) + ("; the card is still open" if rec["status"] in ("pending", "question") else ""), "B"
    if config.settings()["team_answers_any"]:
        for e in his:
            if e.get("version") == n and (member := cards.teammate(rec, e)):
                mark, what = {"approved": ("✅", "approved it"), "chose": ("✅", "made a pick"),
                              "declined": ("❌", "declined it")}.get(e.get("verdict"), ("💬", "replied"))
                return f"{mark} {cards.esc(member)} {what}", "B"
    if any(e.get("verdict") == "declined" for e in his):
        return "❌ you declined it", "B"
    if his:
        return "💬 you replied", "B"
    if rec["status"] == "expired":
        return "⌛ no answer by its deadline", "C"
    return "⏳ still open", "C"


def _team_outcome(rec, send):
    if send.get("handed_back_at"):
        return "↩️ handed it back"
    if send.get("returned_at") and not send.get("returned_by"):
        return "↩️ came back to you unanswered"
    n = send["version"]
    since = send["at"] if send.get("handed") else send["sent_at"]
    answers = []
    for e in rec.get("events", []):
        if e["kind"] == "revised" and e["version"] > n:
            break
        if e["at"] < since or e.get("version", n) != n:
            continue
        if e["kind"] in ("feedback", "answer") or (e["kind"] in ("decision", "part") and e["verdict"] != "expired"):
            answers.append(e)
    if answers:
        if answers[0].get("by") != send["user"]:
            if config.settings()["team_answers_any"] and (member := cards.teammate(rec, answers[0])):
                return f"{cards.esc(member)} answered first"
            return "you answered first"
        answer = next((e for e in answers if e.get("by") == send["user"] and "verdict" in e), {})
        return _recorded_outcome(rec, answer) or {
            "approved": "✅ approved it", "chose": "✅ approved it", "declined": "❌ declined it"}.get(
            answer.get("verdict"), "💬 replied")
    if n != len(rec["versions"]):
        return "A newer version replaced this one."
    if cards.removed(rec):
        return "you answered first"
    if rec["status"] == "withdrawn":
        return "withdrawn by its agent"
    if rec["status"] == "expired":
        return "⌛ no answer by its deadline"
    if cards.handed(rec) and cards.also_on(rec, n) is send and not cards.responded(rec, send):
        if cards.assigned(send):
            return f"⏳ with {cards.esc(send['name'])}"
        return f"⏳ with {cards.esc(send['name'])}, back to you {cards.when(store.parse(send['return_at']))}"
    return "⏳ still open"


def _summary_sections(chunks, room):
    body, lines, shown = [], [], 0
    for text in chunks:
        if lines and len("\n".join(lines + [text])) > SECTION_MAX:
            body.append(cards.md("\n".join(lines)))
            lines = []
            if len(body) == room:
                break
        lines.append(text)
        shown += 1
    if lines:
        body.append(cards.md("\n".join(lines)))
    return body, len(chunks) - shown


def summary(d, since, records, until=None, named=False):
    """The deputy's calls since yesterday morning, posted right after the morning list as a snapshot, not kept
    current: (blocks, text), or None when there's no deputy, it's quiet or it made no call. With auto-approval on, every card it
    approved; in a dry run, every card it would have approved and what the approver did instead. Only facts from the
    records, grouped by card owner. When `until` is given, only calls/sends in `[since, until)` are counted.
    A named approver's comes only when their deputy approved something for them, and without the switch, which is the
    default approver's."""
    if not d or d.get("quiet"):
        return None
    latest = {}
    team = {}
    # A named approver has no dry run, so a pause since doesn't hide what was approved for them before it.
    name, live = cards.esc(d["reach"]["agent"]), named or bool(d.get("live"))
    for r in records:
        calls = [c for c in r.get("calls") or []
                 if datetime.fromisoformat(c["at"]) >= since and (until is None or datetime.fromisoformat(c["at"]) < until)]
        if calls:
            latest[r["id"]] = (r, calls[-1])
        if live:
            sends = [s for s in r.get("also", []) if (at := s["at"] if s.get("handed") else s.get("sent_at"))
                     and store.parse(at) >= since and (until is None or store.parse(at) < until) and not s.get("skipped")]
            if sends:
                team[r["id"]] = (r, sends[-1])
    if not latest and not team:
        return None
    yeses = [(r, c) for r, c in latest.values() if c["call"] == "approve" and bool(c["live"]) == live]
    if named and not yeses:
        return None
    groups, counts = {}, {"A": 0, "B": 0, "C": 0}
    for r, c in sorted(yeses, key=lambda x: x[0]["id"]):
        link = _card_ref(r)
        version = c.get("version") or 0
        title = r["versions"][version - 1]["card"]["title"] if 0 < version < len(r["versions"]) else r["title"]
        title = " ".join(str(title).split())
        line = f"{link} {cards.esc(title if len(title) <= 90 else title[:89].rstrip() + '…')} — {cards.esc(core.one_line(c['why']))}"
        pick = (r.get("decision") or {}).get("choice") if live and cards.auto_approved(r) else None
        if pick:
            line += f" · took the card's pick, {cards.esc(pick)}"
        if live and r.get("taken_back"):
            line = f"~{line}~ ↩️ taken back"
        elif not live:
            label, group = _what_he_did(r, c["version"])
            counts[group] += 1
            line += f" · {label}"
        if not r.get("held") and (rlink := cards.review_link(r)):
            line += f" · {rlink}"
        owner = cards.owner_line(r, visual=True)
        groups.setdefault(owner, []).append(f"• {line}")
    n = len(yeses)
    if live:
        left = [(r, c) for r, c in latest.values() if c["call"] == "his"]
        took = sum(1 for r, _ in yeses if r.get("taken_back"))
        plain = sum(1 for r, c in left if core.plain_yes(r, c["version"]))
        headline = f"🤖 *{n} card{'s were' if n != 1 else ' was'} approved for you since yesterday morning*"
        sub = f"By {name} · you took back {took} · it left {len(left)} for you, and you approved {plain} of those without a word"
    else:
        headline = f"🤖 *Dry run: {name} would have approved {n} of the {len(latest)} cards since yesterday morning*"
        answered = (f"{counts['B']} had other answers" if config.settings()["team_answers_any"]
                    else f"replied on or declined {counts['B']}")
        sub = (f"Of those {n}, you approved {counts['A']} without a word, {answered}, "
               f"and {counts['C']} are still open or were withdrawn")
    top = [cards.ctx("🧪 *TEST summary.* It covers TEST cards only.")] if config.is_test_run() else []
    top += [cards.md(headline), cards.ctx(sub)]
    # Each owner's heading rides with its first card.
    chunks = [(f"{owner}\n" if owner and i == 0 else "") + line
              for owner in sorted(groups) for i, line in enumerate(groups[owner])]
    room = cards.BLOCKS_MAX - len(top) - 3   # less "…and N more", the switch's line and its button
    body, more = _summary_sections(chunks, room - bool(team))
    if team:
        count = len(team)
        team_lines = []
        for rid, (r, send) in sorted(team.items()):
            link = _card_ref(r)
            title = cards.esc(" ".join(r["versions"][send["version"] - 1]["card"]["title"].split())[:140])
            handed = " · handed by you" if send.get("handed") else ""
            rlink = cards.review_link(r)
            rlink_suffix = f" · {rlink}" if rlink else ""
            owner = cards.owner_line(r, visual=True)
            detail = f"• {link} {title} · {cards.esc(send['name'])}{handed} · {_team_outcome(r, send)}{rlink_suffix}"
            team_lines.append("\n".join(filter(None, (detail, owner))))
        team_lines[0] = f"👥 *{count} card{'s' if count != 1 else ''} also went to your team since yesterday morning*\n" + team_lines[0]
        part, left = _summary_sections(team_lines, room - len(body))
        body += part
        more += left
    if more:
        body.append(cards.ctx(f"…and {more} more"))
    return top + body + ([] if named else [_switch(live)]), headline.replace("*", "")
