"""Tests for I-1361 / PL-1500 Step 1.2 (3-state approvals engine,
Undo, idempotency keys, pod-lead fallback,
and confirm_typed delivered_at bookkeeping resilience).
"""
from __future__ import annotations

from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest

from approvals import cli, config, core, listener, pods, reach, router, store
from test_hub import hubbox  # noqa: F401 (a fixture)


def _make_rec(rid="AP-9001", status="pending", *, pod="system", copy="architect", session="sess-maker"):
    return {
        "id": rid,
        "type": "plan",
        "title": "Ship clean feature",
        "agent": f"{pod} pod · {copy}",
        "created": store.iso(),
        "deadline": store.iso(),
        "status": status,
        "test": False,
        "versions": [{"n": 1, "card": {"type": "plan", "title": "Ship clean feature"}, "posted_at": store.iso()}],
        "thread_ts": "1700000000.000100",
        "last_seen": None,
        "open_question": None,
        "decision": None,
        "done": None,
        "events": [],
        "outbox": [],
        "reach": {
            "session_id": session,
            "machine": "mini-4",
            "runtime": "agy",
            "agent": f"{pod} pod · {copy}",
            "updated": "2026-12-06T12:00:00+00:00",
            "seat": {"pod": pod, "copy": copy},
        },
        "moves": [],
        "card_dirty": False,
    }


def test_bounce_to_maker_sets_bounced_and_enqueues_maker_outbox(monkeypatch):
    monkeypatch.setattr(core, "who", lambda rec: "Founder")
    monkeypatch.setattr(core, "tell_reviewer", lambda *a, **k: None)
    monkeypatch.setattr(core, "tell_deputy", lambda *a, **k: None)

    rec = _make_rec()
    res = core.call(rec, "bounce", "Missing rollback plan and live metrics.", by="Deputy", live=True,
                    idempotency_key="bounce-k1")
    assert res == "ok"
    assert rec["status"] == "bounced"
    assert rec["decision"] is None
    assert any(e["kind"] == "bounced" for e in rec["events"])
    assert len(rec["outbox"]) == 1
    assert rec["outbox"][0]["kind"] == "bounced"
    assert rec["outbox"][0]["needs_ack"] is True
    assert "Bounced back by" in rec["outbox"][0]["text"]

    # Idempotency key: duplicate bounce is a clean no-op with zero duplicate events/outbox.
    res2 = core.call(rec, "bounce", "Missing rollback plan and live metrics.", by="Deputy", live=True,
                     idempotency_key="bounce-k1")
    assert res2 == "ok"
    assert len(rec["outbox"]) == 1
    assert sum(1 for c in rec["calls"] if c["call"] == "bounce") == 1


def test_undo_takes_the_deputys_approval_back_to_an_open_card(monkeypatch):
    monkeypatch.setattr(core, "who", lambda rec: "Founder")
    monkeypatch.setattr(core, "tell_reviewer", lambda *a, **k: None)
    monkeypatch.setattr(core, "tell_deputy", lambda *a, **k: None)
    rec = _make_rec()
    assert core.call(rec, "approve", "Safe routine rule.", by="Deputy", live=True) == "ok"
    assert rec["status"] == "approved" and rec["decision"]["where"] == "deputy"
    assert core.undo_auto_approval(rec, by="Founder", reason="I wanted to weigh in") == "ok"
    assert rec["status"] == "pending" and rec["decision"] is None and len(rec["undone_decisions"]) == 1
    assert "Auto-approval UNDONE by Founder" in rec["outbox"][-1]["text"]


def test_confirm_typed_keeps_awaiting_when_record_raises_on_502(monkeypatch):
    L = listener.Listener.__new__(listener.Listener)
    L.awaiting = {("AP-5677", "cdb3e9"): ("agy", "sess-1", 0.0)}

    monkeypatch.setattr(listener.transcripts, "transcript", lambda runtime, sid: "path")
    monkeypatch.setattr(listener.transcripts, "typed", lambda path, ref: True)

    calls = []

    def flaky_record(rid, ref, res):
        calls.append((rid, ref, res.status))
        if len(calls) == 1:
            raise store.StoreError("502 Bad Gateway")

    monkeypatch.setattr(L, "record", flaky_record)

    # First pass hits transient 502: key MUST remain in awaiting for retry!
    with pytest.raises(store.StoreError, match="502"):
        L.confirm_typed()
    assert ("AP-5677", "cdb3e9") in L.awaiting

    # Second pass succeeds: key is now cleanly popped!
    L.confirm_typed()
    assert ("AP-5677", "cdb3e9") not in L.awaiting
    assert calls == [("AP-5677", "cdb3e9", "delivered"), ("AP-5677", "cdb3e9", "delivered")]


@pytest.mark.parametrize("reviewed_version, catch_up, standing", [
    (None, False, False), (1, True, False), (2, False, True),
])
def test_cmd_call_bounce_goes_through_take_answer_when_record_keeps_answers(
    monkeypatch, capsys, reviewed_version, catch_up, standing,
):

    given = []
    rec = _make_rec("AP-5823")
    rec["versions"].append(dict(rec["versions"][0], n=2))
    me = {"session_id": "sess-dep", "machine": "test-host", "herdr_pane": "test-pane"}
    deputy = {"live": True, "reach": {"agent": "executive-approver", "session_id": me["session_id"]}}
    if standing:
        deputy.update(member="M-3", actor="area-approver")
        deputy["reach"].update(machine=me["machine"], herdr_pane=me["herdr_pane"],
                              terminal_sha256=sha256(b"test-terminal").hexdigest())
        monkeypatch.setattr(cli, "_approval_asker", lambda *, terminal: {
            "proof": "signed-current-tab", "member": "M-3", "actor": "area-approver",
            "terminal": "test-terminal", "session": me["session_id"]})
    monkeypatch.setattr(store, "deputy", lambda target=None: deputy)
    monkeypatch.setattr(reach, "capture", lambda: me)
    monkeypatch.setattr(store, "set_deputy", lambda role: pytest.fail("Calling rewrote the appointment"))
    monkeypatch.setattr(store, "keeps_answers", lambda: True)
    monkeypatch.setattr(store, "load", lambda rid: rec)
    monkeypatch.setattr(store, "give", lambda payload: given.append(payload) or {"answer": 42, "taken": True})
    monkeypatch.setattr(store, "update", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not bypass take_answer")))
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Amir"})

    args = SimpleNamespace(
        id="AP-5823", approve=False, bounce=True, his=False,
        why="Missing before/after mock and rollout checklist.",
        also=None, urgent=False, idempotency_key="bounce-ap5823",
        version=reviewed_version, catch_up=catch_up,
    )
    cli.cmd_call(args)
    assert len(given) == 1
    assert given[0]["card"] == "AP-5823"
    assert given[0]["version"] == (reviewed_version or 2)
    assert given[0]["detail"] == ({"catch_up": True} if catch_up else {})
    assert given[0]["what"] == "call:bounce"
    assert given[0]["via"] == "deputy"
    assert given[0].get("proof") == ("signed-current-tab" if standing else None)
    assert given[0]["words"] == "Missing before/after mock and rollout checklist."
    assert "bounced back" in capsys.readouterr().out


def test_standing_deputy_appointment_keeps_only_label_and_does_not_write_on_a_move(monkeypatch):
    saved = {"live": True, "live_since": "2026-01-01T00:00:00Z", "reach": {"session_id": "old"}}
    writes = []
    monkeypatch.setattr(store, "deputy", lambda target=None: saved)
    monkeypatch.setattr(store, "set_deputy", lambda role, target=None: writes.append(role))
    monkeypatch.setattr(pods, "here", lambda: None)
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Founder", "team": []})
    monkeypatch.setattr(config, "is_test_run", lambda: False)
    monkeypatch.setenv("PD_OWNER_SEAT", "area-approver")
    monkeypatch.setenv("APPROVALS_FROM", "Standing Approver")
    monkeypatch.setenv("HERDR_PANE_ID", "first-pane")
    monkeypatch.setenv("CODEX_THREAD_ID", "first-provider-session")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    args = SimpleNamespace(agent="Standing Approver", off=False, live=False, dry_run=False, leader=None)

    cli.cmd_deputy(args)
    appointment, = writes
    assert appointment["actor"] == "area-approver"
    assert appointment["reach"]["agent"] == "Standing Approver"
    assert (appointment["live"], appointment["live_since"], appointment["test"]) == (True, "2026-01-01T00:00:00Z", False)

    saved.update(appointment, member="M-3")
    monkeypatch.setattr(cli, "_approval_asker", lambda *, terminal: {
        "proof": "signed-current-tab", "member": "M-3", "actor": "area-approver",
        "terminal": "test-terminal", "session": reach.capture()["session_id"]})
    for session_id in ("first-provider-session", "restarted-provider-session"):
        monkeypatch.setenv("CODEX_THREAD_ID", session_id)
        me = reach.capture()
        saved["reach"] = dict(appointment["reach"], session_id=session_id, machine=me["machine"],
                              herdr_pane=me["herdr_pane"], terminal_sha256=sha256(b"test-terminal").hexdigest())
        cli.cmd_deputy(args)
    assert writes == [appointment]


def test_deputy_pending_lists_only_current_unreviewed_workspace_versions(monkeypatch, capsys):
    deadline = (store.now() + timedelta(hours=1)).isoformat()
    pending = dict(_make_rec("AP-9010"), deadline=deadline)
    pending["versions"] = [pending["versions"][0], dict(pending["versions"][0], n=2)]
    pending["calls"] = [{"version": 1, "live": False}]
    fixtures = [
        pending,
        dict(pending, id="AP-9011", calls=[{"version": 2, "live": False}]),
        dict(pending, id="AP-9012", target="named-approver"),
        dict(pending, id="AP-9013", deadline="2020-01-01T00:00:00Z"),
        dict(pending, id="AP-9014", status="approved"),
        dict(pending, id="AP-9015", test=True),
        dict(pending, id="AP-9016", answers={"UFIXTURE": {"version": 2, "status": "approved"}}),
    ]
    monkeypatch.setattr(store, "deputy", lambda target=None: {"reach": {"session_id": "deputy-session"}})
    monkeypatch.setattr(reach, "capture", lambda: {"session_id": "deputy-session"})
    monkeypatch.setattr(store, "all_records", lambda *, shared, open_only: fixtures if shared and open_only else [])
    monkeypatch.setattr(core, "who", lambda rec: "Founder")

    cli.cmd_deputy(SimpleNamespace(pending=True, leader=None))

    assert capsys.readouterr().out == "AP-9010 v2  Ship clean feature\n"


@pytest.mark.parametrize("address_change, proof_change, allowed", [
    ({}, {}, True),
    (None, {}, False),
    ({"session_id": "previous-session"}, {}, False),
    ({"herdr_pane": "previous-pane"}, {}, False),
    ({"machine": "previous-machine"}, {}, False),
    ({"terminal_sha256": None}, {}, False),
    ({}, {"member": "M-4"}, False),
    ({}, {"terminal": "other-terminal"}, False),
    ({}, {"session": "previous-session"}, False),
    ({}, {"proof": None}, False),
])
def test_standing_deputy_checks_missed_reviews_from_the_registered_tab(
        monkeypatch, capsys, address_change, proof_change, allowed):
    me = {"agent": "Display name from shell", "session_id": "current-session", "herdr_pane": "current-pane",
          "machine": "current-machine", "runtime": "codex"}
    address = {"agent": "Deputy", "session_id": me["session_id"], "herdr_pane": me["herdr_pane"],
               "machine": me["machine"]}
    if address_change is not None:
        address.update({"terminal_sha256": sha256(b"terminal").hexdigest(), **address_change})
    saved = {"actor": "area-approver", "member": "M-3", "live": True, "test": False,
             "since": "2026-01-01T00:00:00Z", "reach": address}
    proof = {"member": "M-3", "actor": "area-approver", "terminal": "terminal",
             "session": me["session_id"], "proof": "signed-prototype", **proof_change}
    pending = dict(_make_rec(), deadline=(store.now() + timedelta(hours=1)).isoformat())
    core.enqueue(pending, "deputy", "[Approvals] Review", to="deputy")
    pending["outbox"][0].update(sent_at=store.iso(), return_receipt={
        "machine": "previous-machine", "runtime": "codex", "session_id": "previous-session"})
    writes = []
    monkeypatch.setattr(store, "deputy", lambda target=None: saved)
    monkeypatch.setattr(store, "set_deputy", writes.append)
    monkeypatch.setattr(store, "all_records", lambda **kwargs: [pending])
    monkeypatch.setattr(reach, "capture", lambda: me)
    monkeypatch.setattr(cli, "_approval_asker", lambda *, terminal: proof)

    if allowed:
        cli.cmd_deputy(SimpleNamespace(pending=True, leader=None))
        assert capsys.readouterr().out == f"{pending['id']} v1  {pending['title']}\n"
    else:
        with pytest.raises(SystemExit):
            cli.cmd_deputy(SimpleNamespace(pending=True, leader=None))
        assert "deputy's current session" in capsys.readouterr().err
    assert writes == []


@pytest.mark.parametrize("prompted", [False, True])
def test_standing_deputy_notice_keeps_the_original_transcript_until_confirmed(monkeypatch, prompted):
    rec = _make_rec()
    ref = core.enqueue(rec, "deputy", "[Approvals] Review", to="deputy")
    item = rec["outbox"][0]
    deputy = {"member": "M-3", "actor": "area-approver",
              "reach": {"agent": "Deputy", "machine": "old-host", "herdr_pane": "old-pane",
                        "session_id": "old-session", "terminal_sha256": sha256(b"old-tab").hexdigest()}}
    service = listener.Listener.__new__(listener.Listener)
    service.me = "old-host"
    service.awaiting = {}
    prompts = []

    def local_sender(target):
        def send(text, authorized):
            assert authorized()
            assert item["return_receipt"]["session_id"] == target["provider_session"]
            prompts.append(target["provider_session"])
            return prompted
        return send, "codex"

    monkeypatch.setattr(store, "load", lambda rid: rec)
    monkeypatch.setattr(store, "update", lambda rid, fn: fn(rec))
    monkeypatch.setattr(store, "deputy", lambda target=None: deputy)
    monkeypatch.setattr(store, "set_deputy", lambda role: pytest.fail("Delivery rewrote the appointment"))
    monkeypatch.setattr(router, "registered_tab_sender", local_sender)
    old_shape = dict(deputy, reach={k: v for k, v in deputy["reach"].items() if k != "terminal_sha256"})
    offline = dict(deputy, reach={"agent": "Deputy"})
    assert core.to_deliver([rec], service.me, deputies={None: old_shape})[0] == []
    assert core.to_deliver([rec], service.me, deputies={None: offline})[0] == []
    assert core.to_deliver([rec], "new-host", deputies={None: deputy})[0] == []
    assert core.to_deliver([rec], service.me, deputies={None: deputy})[0] == [[rec["id"], ref]]
    service.deliver_one(rec["id"], ref)
    assert prompts == ["old-session"]

    deputy["reach"].update(machine="new-host", herdr_pane="new-pane", session_id="new-session",
                           terminal_sha256=sha256(b"new-tab").hexdigest())
    if prompted:
        assert core.next_item(rec, "deputy") is None
        assert core.to_deliver([rec], "new-host", deputies={None: deputy})[0] == []
        assert item["return_receipt"] == {"machine": "old-host", "runtime": "codex", "session_id": "old-session"}
        monkeypatch.setattr(listener.transcripts, "transcript", lambda runtime, session: (runtime, session))
        monkeypatch.setattr(listener.transcripts, "typed", lambda path, marker: path == ("codex", "old-session"))
        service.me = "new-host"
        service.deliver_one(rec["id"], ref)
        assert not item.get("delivered_at")
        service.me = "old-host"
        service.deliver_one(rec["id"], ref)
        assert item["delivered_at"]
        assert prompts == ["old-session"]
    else:
        assert "return_receipt" not in item
        assert "sent_at" not in item
        assert item["attempts"] == 1
        assert core.next_item(rec, "deputy") is item


def test_listener_carries_deputy_call_bounce_and_schedules_only_a_dirty_refresh(monkeypatch):
    rec = _make_rec("AP-5823")
    later_calls = []

    L = listener.Listener.__new__(listener.Listener)
    L.later = lambda fn: later_calls.append(fn)
    refreshed = []
    L.try_refresh = lambda rid, **kwargs: refreshed.append((rid, kwargs))

    monkeypatch.setattr(core, "who", lambda r: "Founder")
    monkeypatch.setattr(core, "tell_reviewer", lambda *a, **k: None)
    monkeypatch.setattr(core, "tell_deputy", lambda *a, **k: None)
    monkeypatch.setattr(store, "deputy", lambda target=None: {"live": True, "reach": {"agent": "executive-approver"}})
    monkeypatch.setattr(store, "load", lambda rid: rec)
    monkeypatch.setattr(store, "update", lambda rid, fn: fn(rec))

    ans = {
        "id": 99,
        "card": "AP-5823",
        "version": 1,
        "what": "call:bounce",
        "via": "deputy",
        "words": "Missing live metrics and rollback plan.",
        "detail": {"live": True},
    }
    err = L.carry(ans)
    assert err is None
    assert rec["status"] == "bounced"
    assert rec["events"][-1]["kind"] == "bounced"
    assert any(e["kind"] == "call" and e.get("answer") == 99 for e in rec["events"])
    assert len(later_calls) == 1 and not refreshed
    later_calls[0]()
    assert refreshed == [(rec["id"], {"only_dirty": True})]


def test_listener_refuses_stale_deputy_call_when_newer_version_exists(monkeypatch):
    """Regression for AP-5847: a drained v1 deputy call must NOT apply to v2."""
    rec = _make_rec("AP-5847")
    rec["versions"].append({"n": 2, "card": {"type": "plan", "title": "Fixed v2"}, "posted_at": store.iso()})
    refused = []

    L = listener.Listener.__new__(listener.Listener)
    L.later = lambda fn: None
    monkeypatch.setattr(store, "deputy", lambda target=None: {"live": True, "reach": {"agent": "executive-approver"}})
    monkeypatch.setattr(store, "load", lambda rid: rec)
    monkeypatch.setattr(store, "update", lambda rid, fn: fn(rec))
    monkeypatch.setattr(store, "record", lambda: type("R", (), {"refuse": staticmethod(lambda aid, msg: refused.append((aid, msg)))})())

    ans = {
        "id": 105,
        "card": "AP-5847",
        "version": 1,
        "what": "call:bounce",
        "via": "deputy",
        "words": "v1 was missing proof.",
        "detail": {"live": True},
    }
    err = L.carry(ans)
    assert err is not None
    assert rec["status"] == "pending"
    assert rec.get("calls") in (None, [])
    assert len(refused) == 1 and refused[0][0] == 105
