"""Agents acknowledge answers themselves; a delivery nobody acknowledges is called out, once."""
from datetime import datetime, timedelta, timezone

import pytest

from approvals import cli, core, listener, slackapi, store


def rec_with(*kinds):
    rec = {"id": "AP-0001", "title": "t", "agent": "Pricing", "status": "pending", "versions": [{"n": 1, "card": {"type": "money", "title": "t"}}],
           "events": [], "outbox": [], "open_question": None, "thread_ts": "1.1",
           "deadline": store.iso(store.now() + timedelta(hours=5))}
    for k in kinds:
        if k == "decision":
            core.decide(rec, 1, "approved", "U")
        elif k == "expired":
            core.expire(rec)
        else:
            core.take_replies(rec, [("2.0", "make it shorter")])
    return rec


def test_a_decision_is_acknowledged_first_and_a_reply_is_answered_once():
    text = rec_with("decision")["outbox"][-1]["text"]
    assert "First acknowledge it in the thread" in text and text.index("approvals ack") < text.index("approvals done")
    text = rec_with("feedback")["outbox"][-1]["text"]
    assert "approvals answer AP-0001" in text and "approvals revise AP-0001" in text
    assert "If it reopens the design or the plan" in text and "post no new version" in text
    assert "If it changes only what is on the card (a label, a number, a word), post the next version" in text
    assert "Your reply is your acknowledgement" in text and "First acknowledge" not in text
    assert rec_with("expired")["outbox"][-1]["needs_ack"] is False


def test_any_post_of_the_agents_counts_as_its_acknowledgement():
    rec = rec_with("feedback")
    rec["outbox"][-1]["delivered_at"] = store.iso()
    assert core.mark_acked(rec) == ["feedback"] and rec["outbox"][-1]["acked_at"]
    assert core.mark_acked(rec) == []


def test_acknowledging_marks_every_answer_sent_so_far():
    rec = rec_with("feedback", "feedback", "feedback")
    rec["outbox"][0]["delivered_at"] = store.iso()
    rec["outbox"][1]["sent_at"] = store.iso()   # typed, not yet seen in the transcript: agents often ack first
    kinds = core.acknowledge(rec, "Got it: cutting it to half and dropping the product mention.", "3.0")
    assert kinds == ["feedback", "feedback"] and [bool(i["acked_at"]) for i in rec["outbox"]] == [True, True, False]
    assert rec["events"][-1]["kind"] == "ack"


@pytest.mark.parametrize("post_offset,post_session,expected", [
    (1, "current", True),
    (-2, "current", False),
    (0, "current", False),
    (None, "current", False),
    (1, "earlier", False),
])
def test_inbox_recovers_only_an_ack_posted_after_the_choice_by_the_claimant(
        monkeypatch, post_offset, post_session, expected):
    decision_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(store, "now", lambda: decision_at)
    rec = rec_with()
    core.card(rec)["options"] = [{"name": "first", "title": "First"}, {"name": "second", "title": "Second"}]
    assert core.decide(rec, 1, "approved", "U", choice="first") == "ok"
    item = rec["outbox"][0]

    recorded_at = decision_at + timedelta(seconds=3)
    monkeypatch.setattr(store, "now", lambda: recorded_at)
    store.event(rec, "used_by_other_session", session_id=post_session)
    post_ts = f"{int(decision_at.timestamp()) + post_offset}.500000" if post_offset is not None else None
    assert core.acknowledge(rec, "On it.", post_ts) == []
    item["delivered_at"] = store.iso(recorded_at + timedelta(seconds=2))

    ack = core.inbox_choice_ack(rec, item, "current")
    assert ack == ((store.iso(recorded_at), "On it.") if expected else None)


def test_delayed_revision_reply_is_not_the_claimants_explicit_choice_ack(monkeypatch):
    decision_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(store, "now", lambda: decision_at)
    rec = rec_with()
    # A new version is saved before its Slack publication finishes.
    rec["versions"].append({"n": 2, "card": dict(core.card(rec), options=[
        {"name": "first", "title": "First"}, {"name": "second", "title": "Second"},
    ])})
    store.event(rec, "revised", version=2)
    assert core.decide(rec, 2, "approved", "U", choice="first") == "ok"
    # The new decision is made on the dashboard and a claimant starts reading it.
    recorded_at = decision_at + timedelta(seconds=3)
    monkeypatch.setattr(store, "now", lambda: recorded_at)
    store.event(rec, "used_by_other_session", session_id="current")
    store.save(rec)
    ts = f"{int(decision_at.timestamp()) + 1}.500000"
    monkeypatch.setattr(slackapi, "post", lambda *args, **kwargs: ts)
    cli._post_revision_reply(rec, 2, None, "Updated the card", [])
    rec = store.load("AP-0001")
    item = rec["outbox"][0]
    item["delivered_at"] = store.iso(recorded_at + timedelta(seconds=2))
    ack = rec["events"][-1]
    assert ack["kind"] == "ack" and ack["version"] == 2 and not item["acked_at"]
    assert ack["acknowledges"] is None
    assert core.inbox_choice_ack(rec, item, "current") is None


def test_unacknowledged_delivery_is_called_out_once(monkeypatch):
    notes = []
    monkeypatch.setattr(listener.slackapi, "note", lambda ts, text: notes.append(text))
    rec = rec_with("feedback")
    rec["outbox"][0]["delivered_at"] = store.iso(store.now() - timedelta(minutes=11))
    store.save(rec)
    L = listener.Listener.__new__(listener.Listener)
    L.warn_unacknowledged(store.load("AP-0001"))
    L.warn_unacknowledged(store.load("AP-0001"))
    assert len(notes) == 1 and "Pricing received your answer" in notes[0] and "hasn't acknowledged" in notes[0]


def test_acknowledged_or_recent_deliveries_are_not_called_out(monkeypatch):
    notes = []
    monkeypatch.setattr(listener.slackapi, "note", lambda ts, text: notes.append(text))
    L = listener.Listener.__new__(listener.Listener)
    recent = rec_with("feedback")
    recent["outbox"][0]["delivered_at"] = store.iso(store.now() - timedelta(minutes=3))
    L.warn_unacknowledged(recent)
    acked = rec_with("feedback")
    acked["outbox"][0]["delivered_at"] = store.iso(store.now() - timedelta(minutes=30))
    core.acknowledge(acked, "On it.", "3.0")
    L.warn_unacknowledged(acked)
    assert notes == []


def test_inbox_gives_each_answer_to_one_session(monkeypatch, capsys):
    from types import SimpleNamespace
    from approvals import cli, reach
    rec = rec_with("decision")
    rec["reach"] = {"agent": "Daily", "session_id": "asker", "earlier_ids": []}
    store.save(rec)
    # Today's run of the same agent: the answer is still on its way to the asker, so it's not handed over.
    monkeypatch.setattr(reach, "capture", lambda agent=None: {"agent": "Daily", "session_id": "today"})
    cli.cmd_inbox(SimpleNamespace(agent="Daily", all=False))
    assert "No approval answers waiting" in capsys.readouterr().out
    # Once the service gives up delivering it, today's run gets it, and the service stops trying.
    def give_up(r):
        r["outbox"][0]["noted_failure"] = True
    store.update("AP-0001", give_up)
    cli.cmd_inbox(SimpleNamespace(agent="Daily", all=False))
    assert "approved it" in capsys.readouterr().out
    item = store.load("AP-0001")["outbox"][0]
    assert item["delivered_via"] == "inbox" and item["claimed_by"] == "today" and item["delivered_at"]


def test_an_answer_or_ack_of_only_a_dash_or_nothing_is_refused_before_anything_posts(monkeypatch, capsys):
    from approvals import cli
    posted = []
    monkeypatch.setattr(cli.slackapi, "post", lambda *a, **k: posted.append(a))
    for cmd, text in (("answer", "-"), ("answer", "  "), ("ack", "-"), ("ack", "")):
        with pytest.raises(SystemExit):
            cli.main([cmd, "AP-0001", text])
        assert f"approvals {cmd} AP-0001 '<your line>'" in capsys.readouterr().err
    assert posted == []


def test_a_warning_follows_the_signed_decision_not_the_support_seat():
    rec = rec_with("decision")
    item = rec["outbox"][-1]
    route = {"member": "M-15"}
    assert core.alarm_decision_scope(rec, item, route) == {
        "version": 1, "decision_event": item["decision_event"], "decision_recipient": "M-15",
    }
    assert core.alarm_decision_scope(rec, dict(item, decision_event=999), route) == {}
    assert core.alarm_decision_scope(rec, dict(item, to="a direct message"), route) == {}
    item["delivered_at"] = store.iso()
    actor = store.ACTOR.set("M-15")
    try:
        core.acknowledge(rec, "On it", "3.0")
    finally:
        store.ACTOR.reset(actor)
    assert item["acked_by"] == "M-15"


def test_real_action_quiets_only_that_warning_and_keeps_the_acknowledgment_separate(monkeypatch):
    rec = rec_with("decision")
    item = rec["outbox"][-1]
    item["delivered_at"] = store.iso(store.now() - timedelta(minutes=30))
    store.save(rec)
    key = f"{rec['id']}:{item['ref']}"
    calls, notes = [], []

    def read(items, *, from_record, warnings):
        calls.append((items, from_record, warnings))
        return {key: {"obsolete": len(calls) == 1}}

    monkeypatch.setattr(store, "decision_routes", read)
    monkeypatch.setattr(listener.slackapi, "note", lambda ts, text, **kw: notes.append(text))
    hub = listener.Listener.__new__(listener.Listener)
    hub.warn_unacknowledged(store.load(rec["id"]))
    assert calls == [([{"card": rec["id"], "ref": item["ref"]}], True, True)]
    assert not notes and not store.load(rec["id"])["outbox"][-1].get("acked_at")
    hub.warn_unacknowledged(store.load(rec["id"]))
    assert len(notes) == 1
