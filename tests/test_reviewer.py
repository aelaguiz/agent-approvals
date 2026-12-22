"""A reviewer (the CFO, for money cards) hears about every card of its types and puts its read in the thread; the
asker's side doesn't change, and with no reviewer nothing does."""
import queue
from datetime import timedelta
from types import SimpleNamespace

import pytest

from approvals import cli, config, core, listener, reach, router, slackapi, store
from samples import SAMPLES
from test_cards_store import make_rec

CFO = {"agent": "CFO", "runtime": "claude", "session_id": "sid-cfo", "machine": "testbox"}


def be_reviewer(**kw):
    store.set_reviewer({"types": ["budget", "purchase", "money"], "reach": dict(CFO, **kw), "test": False})


def card(rid, sample="money", test=False):
    rec = make_rec(SAMPLES[sample], id=rid, thread_ts=f"{rid[-1]}.1", test=test,
                   reach={"agent": "Tester", "runtime": "claude", "session_id": "sid-a", "machine": "testbox"},
                   deadline=store.iso(store.now() + timedelta(hours=5)))
    store.save(rec)


def yes(rid):
    store.update(rid, lambda r: core.decide(r, 1, "approved", by=config.settings()["approver"]))


def to(rid):
    return [i.get("to") for i in store.load(rid)["outbox"]]


def test_only_money_cards_reach_the_reviewer_and_with_none_nothing_changes():
    be_reviewer()
    card("AP-0001")
    card("AP-0002", "creative")
    card("AP-0003", test=True)    # a live test's card stays away from the real reviewer
    for rid in ("AP-0001", "AP-0002", "AP-0003"):
        yes(rid)
    assert to("AP-0001") == [None, "reviewer"] and to("AP-0002") == [None] and to("AP-0003") == [None]
    text = store.load("AP-0001")["outbox"][1]["text"]
    assert "Sam approved it (button in Slack" in text and "approvals show AP-0001" in text
    store.set_reviewer(None)
    card("AP-0004")
    yes("AP-0004")
    assert to("AP-0004") == [None]


def test_the_reviewers_messages_neither_wait_for_nor_unpace_the_askers():
    be_reviewer()
    card("AP-0001")
    card("AP-0002")
    yes("AP-0001")
    yes("AP-0002")
    first, review1 = (i["ref"] for i in store.load("AP-0001")["outbox"])
    second, review2 = (i["ref"] for i in store.load("AP-0002")["outbox"])
    due = core.to_deliver(store.all_records(), config.machine(), store.reviewer())[0]
    assert sorted(due) == sorted([["AP-0001", first], ["AP-0001", review1], ["AP-0002", second], ["AP-0002", review2]])


def test_the_reviewer_gets_a_reminder_and_reads_the_notice_in_the_inbox(monkeypatch, capsys):
    be_reviewer()
    card("AP-0001")
    yes("AP-0001")
    review = store.load("AP-0001")["outbox"][1]["ref"]
    typed, notes = [], []
    monkeypatch.setattr(slackapi, "note", lambda ts, text: notes.append(text))
    def replace_session(r, text, ref, **kw):
        assert kw["prompt_only"]
        be_reviewer(session_id="sid-cfo-2")
        typed.append(("sid-cfo-2", text))
        raise router.HerdrError("agent_prompt_failed")

    monkeypatch.setattr(router, "deliver", replace_session)
    L = listener.Listener.__new__(listener.Listener)
    L.in_flight, L.deliveries = set(), queue.Queue()
    L.deliver_one("AP-0001", review)
    rec = store.load("AP-0001")
    assert typed == [("sid-cfo-2", "[Approvals] A reviewer notice is waiting. Run approvals inbox to read it.")]
    notice = rec["outbox"][1]
    assert notice["inbox_only"] and notice["next_try"] is None and not notice.get("delivered_at")
    L.deliver_one("AP-0001", review)
    assert len(typed) == 1
    me = dict(CFO)
    monkeypatch.setattr(reach, "capture", lambda agent=None: me)
    cli.cmd_inbox(SimpleNamespace(agent="CFO", all=False))
    assert "No approval answers waiting" in capsys.readouterr().out
    me["session_id"] = "sid-cfo-2"
    cli.cmd_inbox(SimpleNamespace(agent="CFO", all=False))
    assert "Sam approved it" in capsys.readouterr().out
    assert rec["reach"]["session_id"] == "sid-a" and rec["moves"] == []
    # A reviewer that isn't running finds it in its inbox; the approver's thread hears nothing about it.
    store.update("AP-0001", lambda r: core.take_replies(r, [("5.0", "make it $200")]))
    monkeypatch.setattr(router, "deliver", lambda r, text, ref, **kw: router.Result("waiting", "its session isn't running"))
    L.deliver_one("AP-0001", store.load("AP-0001")["outbox"][3]["ref"])
    assert store.load("AP-0001")["outbox"][3]["inbox_only"] and notes == []


def test_inbox_hands_the_reviewer_its_messages_and_the_asker_its_own(monkeypatch, capsys):
    be_reviewer()
    card("AP-0001")
    yes("AP-0001")
    me = {}
    monkeypatch.setattr(reach, "capture", lambda agent=None: dict(me))
    me.update(agent="Tester", session_id="sid-a", runtime="claude", cwd="/x")
    cli.cmd_inbox(SimpleNamespace(agent=None, all=False))
    out = capsys.readouterr().out
    assert "First acknowledge" in out and "which you review" not in out
    me.update(agent="CFO", session_id="sid-cfo")
    cli.cmd_inbox(SimpleNamespace(agent=None, all=False))
    out = capsys.readouterr().out
    assert "which you review" in out and "First acknowledge" not in out


def test_review_moves_with_the_session_and_any_named_seat_can_note(monkeypatch, tmp_path):
    posted = []
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, thread_ts=None, broadcast=False:
                        posted.append((thread_ts, blocks)) or "7.0")
    me = {"agent": "CFO", "runtime": "claude", "cwd": "/x", "machine": "testbox"}
    monkeypatch.setattr(reach, "capture", lambda agent=None: dict(me))
    for sid in ("sid-cfo", "sid-cfo-restored"):
        me["session_id"] = sid
        cli.cmd_review(SimpleNamespace(types="budget,purchase,money", agent=None, off=False))
    assert store.reviewer()["reach"]["session_id"] == "sid-cfo-restored"
    card("AP-0001")
    note = tmp_path / "read.md"
    note.write_text("**Worth it** while a trial stays under $25.\n- Runway: 12.9 months before and after.")
    me.update(agent=None, session_id="sid-other")
    with pytest.raises(SystemExit):
        cli.cmd_note(SimpleNamespace(id="AP-0001", file=str(note)))
    assert posted == []
    me["agent"] = "Tester"   # not the reviewer
    cli.cmd_note(SimpleNamespace(id="AP-0001", file=str(note)))
    thread, blocks = posted[0]
    assert "*Tester:*" in blocks[0]["text"]["text"] and store.load("AP-0001")["events"][-1]["by"] == "Tester"
    assert thread == "1.1" and "*Worth it*" in blocks[0]["text"]["text"] and "• Runway" in blocks[0]["text"]["text"]
    rec = store.load("AP-0001")
    assert rec["status"] == "pending" and rec["outbox"] == [] and rec["events"][-1]["kind"] == "review_note"
    cli.cmd_review(SimpleNamespace(types=None, agent=None, off=True))
    assert store.reviewer() is None


def test_replaced_reviewer_reads_a_parked_post_before_touching_other_cards(monkeypatch, capsys):
    be_reviewer()
    waiting = {}
    for n in range(1, 65):
        rid = f"AP-{n:04d}"
        card(rid)
        if n < 64:
            store.update(rid, lambda r: core.enqueue(r, "answer", "Someone else's answer"))
        else:
            store.update(rid, lambda r: core.tell_reviewer(r, "Please read this.", kind="posted"))
            ref = store.load(rid)["outbox"][0]["ref"]
            store.update(rid, lambda r: listener.Listener._after(r, ref, router.Result("waiting")))
        waiting[rid] = store.load(rid)
    item = waiting[rid]["outbox"][0]
    assert item["inbox_only"] and item["next_try"] is None and not core.due(item)
    # Existing parked notices can carry the legacy date until claimed.
    item["next_try"] = store.iso(store.now() + timedelta(days=3650))
    current = dict(CFO, session_id="sid-cfo-restored", machine="replacement")
    monkeypatch.setattr(reach, "capture", lambda agent=None: current)
    cli.cmd_review(SimpleNamespace(types="budget,purchase,money", agent="CFO", off=False))
    capsys.readouterr()
    monkeypatch.setattr(store, "waiting_records", lambda: list(waiting.values()))
    opened = []
    monkeypatch.setattr(store, "update", lambda card_id, apply: (opened.append(card_id), apply(waiting[card_id]))[1])
    cli.cmd_inbox(SimpleNamespace(agent="CFO", all=False))
    assert opened == [rid]
    assert "Please read this." in capsys.readouterr().out
    assert item["claimed_by"] == "sid-cfo-restored" and item["next_try"] is None
    cli.cmd_inbox(SimpleNamespace(agent="CFO", all=False))
    assert opened == [rid]
    assert "No approval answers waiting" in capsys.readouterr().out


def test_any_session_of_the_reviewers_signed_seat_claims_a_notice_once(monkeypatch, capsys, tmp_path):
    me, signed = {}, {}
    monkeypatch.setattr(reach, "capture", lambda agent=None: dict(me))
    monkeypatch.setattr(cli, "_approval_asker", lambda **kw: dict(signed))
    seat = {"member": "M-30", "actor": "area-cfo", "proof": "p"}
    me.update(CFO, cwd="/x")
    signed.update(seat)
    cli.cmd_review(SimpleNamespace(types="budget,purchase,money", agent="Someone else", off=False))
    assert (store.reviewer()["member"], store.reviewer()["actor"]) == ("M-30", "area-cfo")
    # The role's registration has since moved to a session on another machine.
    rv = store.reviewer()
    store.set_reviewer(dict(rv, reach=dict(rv["reach"], machine="replacement", session_id="sid-cfo-new")))
    registered = store.reviewer()
    card("AP-0001")
    yes("AP-0001")
    review = next(i for i in store.load("AP-0001")["outbox"] if i.get("to") == "reviewer")

    # Another signed seat, or no signed seat under the reviewer's name, gets nothing even from the registered session.
    me.update(session_id="sid-cfo-new", machine="replacement")
    for other in ({"member": "M-99", "actor": "area-other", "proof": "p"}, {}):
        signed.clear()
        signed.update(other)
        cli.cmd_inbox(SimpleNamespace(agent="CFO", all=False))
        assert "No approval answers waiting" in capsys.readouterr().out
    assert not store.load("AP-0001")["outbox"][1].get("delivered_at")

    # Both sessions hold the genuine seat and read from the same snapshot; the first claim is the only one.
    signed.update(seat)
    stale = store.waiting_records()
    me.update(session_id="sid-cfo", machine="testbox")
    cli.cmd_inbox(SimpleNamespace(agent="CFO", all=False))
    assert "Sam approved it" in capsys.readouterr().out
    monkeypatch.setattr(store, "waiting_records", lambda: stale)
    me.update(session_id="sid-cfo-new", machine="replacement")
    cli.cmd_inbox(SimpleNamespace(agent="CFO", all=False))
    assert "No approval answers waiting" in capsys.readouterr().out
    claimed = next(i for i in store.load("AP-0001")["outbox"] if i["ref"] == review["ref"])
    assert claimed["claimed_by"] == "sid-cfo" and claimed["delivered_via"] == "inbox"

    # The old session posts its read under the seat; neither reads nor notes move the registration.
    monkeypatch.setattr(slackapi, "post", lambda *a, **kw: "7.0")
    note = tmp_path / "read.md"
    note.write_text("Worth it.")
    me.update(session_id="sid-cfo", machine="testbox")
    cli.cmd_note(SimpleNamespace(id="AP-0001", file=str(note)))
    assert store.reviewer() == registered


@pytest.mark.parametrize("kind", ["posted", "decision"])
def test_replaced_reviewer_cannot_claim_or_retype_an_old_offer(kind, monkeypatch, capsys):
    be_reviewer()
    rid = "AP-0001"
    card(rid)
    if kind == "posted":
        store.update(rid, lambda r: core.tell_reviewer(r, "Please review this.", kind="posted"))
    else:
        yes(rid)
    ref = next(i["ref"] for i in store.load(rid)["outbox"] if i.get("to") == "reviewer")
    L = listener.Listener.__new__(listener.Listener)
    L.me, L.awaiting = "testbox", {}
    checks = []
    monkeypatch.setattr(listener.transcripts, "transcript", lambda runtime, sid: sid)
    monkeypatch.setattr(listener.transcripts, "typed", lambda path, ref: checks.append(path) or False)
    store.update(rid, lambda r: L._sending(r, ref, None))
    store.update(rid, lambda r: L._after(r, ref, router.Result("sent")))

    # An older listener did not record the recipient, so a new session cannot prove receipt.
    L.record(rid, ref, router.Result("retry", "transcript receipt timed out"))
    L.awaiting.clear()
    be_reviewer(session_id="sid-cfo-restored", machine="replacement")
    monkeypatch.setattr(reach, "capture", lambda agent=None: store.reviewer()["reach"])
    cli.cmd_inbox(SimpleNamespace(agent="CFO", all=False))
    assert "No approval answers waiting" in capsys.readouterr().out
    assert [rid, ref] not in core.to_deliver(store.all_records(), "replacement", store.reviewer())[0]
    monkeypatch.setattr(router, "deliver", lambda *a, **kw: pytest.fail("offered a second time"))
    L.deliver_one(rid, ref)
    assert not checks
