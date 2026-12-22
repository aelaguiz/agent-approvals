"""Who is asking: read from the calling agent's own environment."""
import os
from pathlib import Path
import re

from . import config, pods, router, store, transcripts

# B-586 / PL-396: filename, repo-folder, or placeholder labels that never identify a real sender or pod.
JUNK_AGENT_RE = re.compile(
    r"^(?:@me|card|psbrain|pod-dashboard|psmobile|rustai|lessons_studio|scratch|tmp|"
    r"\d{4}-\d{2}-\d{2}[-_].+|merge-\d+|.+-(?:card|deck)|.+\.(?:json|md|txt))$",
    re.I,
)


def is_junk_agent(name):
    return not name or not str(name).strip() or bool(JUNK_AGENT_RE.fullmatch(str(name).strip()))


def capture(agent_name=None):
    """APPROVALS_FROM is set by whatever starts the agent (a team's launcher) and wins over the name the agent gives,
    so every card and reply says which team and member sent it, however the agent signs itself. It is a name to show,
    never who the agent is: every session in that folder carries it. A pod member is known by its tab (its seat)."""
    env = os.environ
    if env.get("CLAUDE_CODE_SESSION_ID"):
        runtime, sid = "claude", env["CLAUDE_CODE_SESSION_ID"]
    elif env.get("CODEX_THREAD_ID"):
        runtime, sid = "codex", env["CODEX_THREAD_ID"]
    elif env.get("ANTIGRAVITY_CONVERSATION_ID"):
        runtime, sid = "agy", env["ANTIGRAVITY_CONVERSATION_ID"]
    else:
        runtime, sid = None, None
    cwd = os.getcwd()
    seat = pods.here()
    seat_name = pods.name(seat)
    explicit = agent_name if not is_junk_agent(agent_name) else None
    env_from = env.get("APPROVALS_FROM")
    if is_junk_agent(env_from):
        env_from = None
    env_member = env.get("PD_MEMBER")
    if is_junk_agent(env_member):
        env_member = None
    env_agent = env.get("APPROVALS_AGENT")
    if is_junk_agent(env_agent):
        env_agent = None
    agent = (
        env_from
        or seat_name
        or env_member
        or explicit
        or env_agent
    )
    return {
        "agent": agent,
        "runtime": runtime,
        "session_id": sid,
        "cwd": cwd,
        "host": config.hostname(),
        "machine": config.machine(),
        "herdr_session": env.get("HERDR_SESSION"),
        "herdr_workspace": env.get("HERDR_WORKSPACE_ID"),
        "herdr_tab": env.get("HERDR_TAB_ID"),
        "herdr_pane": env.get("HERDR_PANE_ID"),
        "seat": seat,
        "updated": store.iso(),
    }


def is_agent(old, me):
    """True when session `me` is the pod member `old` was recorded from, by its tab: `me` runs in that member's tab now
    (its seat), whatever session `old` named. A record from before seats were kept names the pane, which the member's
    tab still holds. Never across fork families."""
    seat = me.get("seat")
    if not seat or not me.get("session_id") or not store.same_family(old.get("session_id"), me["session_id"]):
        return False
    if old.get("seat"):
        return pods.same(old["seat"], seat)
    if bool(old.get("herdr_pane")) and (old.get("herdr_pane"), old.get("herdr_session")) == (
        me.get("herdr_pane"), me.get("herdr_session")):
        return True
    old_seat = pods.of(old)
    return bool(old_seat and pods.same(old_seat, seat))


def refresh(rec, new, *, owner=False):
    """Keep reach current as the asker moves; remember every earlier session id.

    Only the asker itself, a moved copy of it, or for a pod member whatever session runs in its tab now, may update
    where answers go. Another session running a command on this request (a different agent, a later run of the same
    scheduled agent, a sub-agent, a chat opened in a pod member's folder) is noted on the record but doesn't take over
    its answers while the asker may still be running; once an answer finds the asker gone, the service hands the card
    to the same agent's newer session (core.successor). owner: Pod Base says the card is this session's now, because
    its agent is in the role that asked, so the card is reached there from here on.
    """
    old = rec.get("reach") or {}
    if old.get("record_only"):
        return
    if not new.get("session_id"):
        return
    if old.get("session_id") and new["session_id"] != old["session_id"] and not owner and not is_agent(old, new):
        if new.get("runtime") != old.get("runtime") or not transcripts.is_copy(
                old["runtime"], old["session_id"], new["session_id"], rec.get("id")):
            # Where that session is goes on the record too: if the asker turns out to be gone, this is how its
            # answers find the same agent's new session (core.successor).
            store.event(rec, "used_by_other_session", session_id=new["session_id"], agent=new.get("agent"), seen=new)
            return
    ids = list(old.get("earlier_ids", []))
    if old.get("session_id") and old["session_id"] != new["session_id"] and old["session_id"] not in ids:
        ids.append(old["session_id"])
        if is_agent(old, new):
            store.event(rec, "taken_over", old=old["session_id"], new=new["session_id"], by="its tab")
    merged = dict(new, earlier_ids=ids)
    if not new.get("agent") and old.get("agent"):
        merged["agent"] = old["agent"]
    if not new.get("seat") and old.get("seat") and not owner:
        merged["seat"] = old["seat"]   # never drop an existing seat when revising/refreshing from a non-seat cwd
    rec["reach"] = merged


def _build_running(runtime, pid, sid, cwd):
    loc = router.find_pane_for_pid(pid)
    hs, pane = loc or (None, None)
    found = {"runtime": runtime, "session_id": sid, "cwd": cwd, "host": config.hostname(),
             "machine": config.machine(), "herdr_session": hs, "herdr_pane": pane,
             "herdr_workspace": pane.split(":")[0] if pane else None, "herdr_tab": None,
             "updated": store.iso()}
    if seat := pods.of(found):
        found["seat"] = seat
    return found


def running_many(session_ids):
    """Resolve running reach dicts for multiple session_ids in ONE scan across runtimes."""
    want = {sid for sid in session_ids if sid}
    found = {}
    if not want:
        return found
    for runtime in ("claude", "codex", "agy"):
        for pid, sid, cwd in transcripts.live_sessions(runtime):
            if sid in want and sid not in found:
                found[sid] = _build_running(runtime, pid, sid, cwd)
                if len(found) == len(want):
                    return found
    return found


def running(session_id):
    """Where a session running on this machine is, as reach, or None when it isn't running here: its runtime, folder,
    and Herdr pane when it runs in one."""
    return running_many((session_id,)).get(session_id)


_default_running = running


def take_over(rec, old, new):
    """`new` (running(), above) takes the record's answers from session `old`, which no longer runs: a pod restored
    from a save starts each member in a new session that carries none of the old one's history, so nothing else can
    tell they are the same agent. Returns False when the record's answers don't go to `old`."""
    r = rec.get("reach") or {}
    if r.get("session_id") != old or not store.same_family(old, new["session_id"]):
        return False
    ids = [i for i in r.get("earlier_ids", []) if i != new["session_id"]]
    if old not in ids:
        ids.append(old)
    seat = new.get("seat") or r.get("seat")
    if isinstance(seat, dict) and not new.get("seat") and new.get("herdr_session") is not None:
        seat = {**seat, "herdr_session": new["herdr_session"]}
    rec["reach"] = dict(new, agent=r.get("agent"), cwd=new.get("cwd") or r.get("cwd"), seat=seat,
                        earlier_ids=ids)
    rec.setdefault("moves", []).append([old, new["session_id"]])
    store.event(rec, "taken_over", old=old, new=new["session_id"])
    return True
