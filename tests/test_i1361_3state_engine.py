"""Tests for I-1361 / PL-1500 Step 1.2 (3-state approvals engine, POL-* gate,
synchronous 1-strike Undo demotion, idempotency keys, pod-lead fallback, side-door gates,
and confirm_typed delivered_at bookkeeping resilience).
"""
from __future__ import annotations

from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest

from approvals import cards, cli, config, core, listener, pods, reach, router, store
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
    assert "never sent to Founder" in rec["outbox"][0]["text"]

    # Idempotency key: duplicate bounce is a clean no-op with zero duplicate events/outbox.
    res2 = core.call(rec, "bounce", "Missing rollback plan and live metrics.", by="Deputy", live=True,
                     idempotency_key="bounce-k1")
    assert res2 == "ok"
    assert len(rec["outbox"]) == 1
    assert sum(1 for c in rec["calls"] if c["call"] == "bounce") == 1


def test_approve_verifies_pol_live_and_stamps_deputy_and_pol(monkeypatch):
    monkeypatch.setattr(core, "who", lambda rec: "Founder")
    monkeypatch.setattr(core, "tell_reviewer", lambda *a, **k: None)
    monkeypatch.setattr(core, "tell_deputy", lambda *a, **k: None)

    # 1. Non-active_auto policy is refused synchronously before mutating rec.
    def _refuse(pol_id, pol_version=None, **_kw):
        raise store.Refused(f"Policy {pol_id} is 'shadow_calibrating', not active_auto; auto-approval refused.")

    monkeypatch.setattr(store, "verify_policy", _refuse)
    rec = _make_rec()
    res = core.call(rec, "approve", "Matches safe routine rule.", by="Deputy", live=True,
                    pol_id="POL-12", pol_version=3)
    assert "shadow_calibrating" in res
    assert rec["status"] == "pending"
    assert rec["decision"] is None

    # 2. 10% calibration audit probe refuses auto-approval cleanly so card routes to founder.
    def _probe(pol_id, pol_version=None, **_kw):
        raise store.Refused("10% calibration audit probe — route to founder.")

    monkeypatch.setattr(store, "verify_policy", _probe)
    res_probe = core.call(rec, "approve", "Matches safe routine rule.", by="Deputy", live=True,
                          pol_id="POL-12", pol_version=3)
    assert "audit probe" in res_probe
    assert rec["status"] == "pending"
    assert rec["decision"] is None

    # 3. Invalid POL-* format is refused.
    assert "invalid policy id" in core.call(rec, "approve", "Bad id.", by="Deputy", live=True, pol_id="BAD-1")

    # 4. Verified active_auto policy succeeds and stamps deputy + pol_id + pol_version (never founder).
    verified = []
    monkeypatch.setattr(
        store,
        "verify_policy",
        lambda pid, ver=None, **kw: verified.append((pid, ver, kw.get("card_id"), kw.get("card_version"), kw.get("deputy_member")))
        or {"allowed": True, "audit_probe": False, "pol_id": pid, "pol_version": ver},
    )
    res = core.call(rec, "approve", "Matches safe routine rule.", by="Deputy", live=True,
                    pol_id="POL-12", pol_version=3, idempotency_key="appr-k1")
    assert res == "ok"
    assert verified == [("POL-12", 3, "AP-9001", 1, "Deputy")]
    assert rec["status"] == "approved"
    assert rec["decision"]["where"] == "deputy"
    assert rec["decision"]["approved_by_role"] == "deputy"
    assert rec["decision"]["by"] == "Deputy"
    assert rec["decision"]["pol_id"] == "POL-12"
    assert rec["decision"]["pol_version"] == 3


def test_undo_auto_approval_demotes_synchronously_before_mutation(monkeypatch):
    monkeypatch.setattr(core, "who", lambda rec: "Founder")
    monkeypatch.setattr(core, "tell_reviewer", lambda *a, **k: None)
    monkeypatch.setattr(core, "tell_deputy", lambda *a, **k: None)
    monkeypatch.setattr(store, "verify_policy", lambda pid, ver=None, **kw: {"allowed": True, "pol_id": pid, "pol_version": ver})

    rec = _make_rec()
    assert core.call(rec, "approve", "Safe routine rule.", by="Deputy", live=True, pol_id="POL-7", pol_version=2) == "ok"

    # 1. An unconfirmed demotion leaves the existing approval in place.
    monkeypatch.setattr(store, "demote_policy", lambda *a, **k: (_ for _ in ()).throw(store.StoreError("db down")))
    assert "could not confirm that policy POL-7 was paused. db down" in core.undo_auto_approval(
        rec, by="Founder", reason="I wanted to weigh in",
    )
    assert rec["status"] == "approved"
    assert rec["decision"]["pol_id"] == "POL-7"

    # 2. When synchronous demotion succeeds, card reverts to pending and notifies maker.
    demoted = []
    monkeypatch.setattr(store, "demote_policy", lambda pid, cid, reason, **kw:
                        demoted.append((pid, cid, reason, kw)) or {"demoted": True})
    res = core.undo_auto_approval(rec, by="Founder", reason="I wanted to weigh in")
    assert res == "ok"
    assert demoted == [("POL-7", "AP-9001", "I wanted to weigh in", {"card_version": 1, "pol_version": 2, "by": "Founder"})]
    assert rec["status"] == "pending"
    assert rec["decision"] is None
    assert len(rec["undone_decisions"]) == 1
    assert any("demoted_paused" in item["text"] for item in rec["outbox"])


def test_pod_lead_fallback_routes_stopped_specialist_to_pod_lead():
    specialist = _make_rec("AP-9010", pod="growth", copy="analyst", session="sess-dead")
    lead_card = _make_rec("AP-9011", pod="growth", copy="lead", session="sess-lead-live")
    other_pod_lead = _make_rec("AP-9012", pod="system", copy="lead", session="sess-other-lead")

    fallback = core.pod_lead_fallback(specialist, [specialist, lead_card, other_pod_lead])
    assert fallback is not None
    assert fallback["session_id"] == "sess-lead-live"
    # A lead card itself does not fall back to itself.
    assert core.pod_lead_fallback(lead_card, [specialist, lead_card]) is None


def test_record_answer_blocks_deputy_side_door():
    rec = _make_rec()
    res = core.record_answer(rec, "approved", "looks fine", "deputy")
    assert "never `approvals record`" in res
    assert rec["status"] == "pending"


def test_confirm_typed_keeps_awaiting_when_record_raises_on_502(monkeypatch):
    L = listener.Listener.__new__(listener.Listener)
    L.awaiting = {("AP-5677", "cdb3e9"): ("agy", "sess-1", 0.0, 0)}

    monkeypatch.setattr(listener.transcripts, "transcript", lambda runtime, sid: "path")
    monkeypatch.setattr(listener.transcripts, "typed", lambda path, ref: True)

    calls = []

    def flaky_record(rid, ref, res, owner=None):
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
    monkeypatch.setattr(store, "deputy", lambda: deputy)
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
        also=None, urgent=False, pol=None, pol_version=None, idempotency_key="bounce-ap5823",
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
    monkeypatch.setattr(store, "deputy", lambda: saved)
    monkeypatch.setattr(store, "set_deputy", writes.append)
    monkeypatch.setattr(pods, "here", lambda: None)
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Founder", "team": []})
    monkeypatch.setattr(config, "is_test_run", lambda: False)
    monkeypatch.setenv("PD_OWNER_SEAT", "area-approver")
    monkeypatch.setenv("APPROVALS_FROM", "Standing Approver")
    monkeypatch.setenv("HERDR_PANE_ID", "first-pane")
    monkeypatch.setenv("CODEX_THREAD_ID", "first-provider-session")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    args = SimpleNamespace(agent="Standing Approver", off=False, live=False, dry_run=False)

    cli.cmd_deputy(args)
    appointment, = writes
    assert appointment["actor"] == "area-approver"
    assert appointment["reach"] == {"agent": "Standing Approver"}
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
    monkeypatch.setattr(store, "deputy", lambda: {"reach": {"session_id": "deputy-session"}})
    monkeypatch.setattr(reach, "capture", lambda: {"session_id": "deputy-session"})
    monkeypatch.setattr(store, "all_records", lambda *, shared, open_only: fixtures if shared and open_only else [])
    monkeypatch.setattr(core, "who", lambda rec: "Founder")

    cli.cmd_deputy(SimpleNamespace(pending=True))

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
    monkeypatch.setattr(store, "deputy", lambda: saved)
    monkeypatch.setattr(store, "set_deputy", writes.append)
    monkeypatch.setattr(store, "all_records", lambda **kwargs: [pending])
    monkeypatch.setattr(reach, "capture", lambda: me)
    monkeypatch.setattr(cli, "_approval_asker", lambda *, terminal: proof)

    if allowed:
        cli.cmd_deputy(SimpleNamespace(pending=True))
        assert capsys.readouterr().out == f"{pending['id']} v1  {pending['title']}\n"
    else:
        with pytest.raises(SystemExit):
            cli.cmd_deputy(SimpleNamespace(pending=True))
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
    monkeypatch.setattr(store, "deputy", lambda: deputy)
    monkeypatch.setattr(store, "set_deputy", lambda role: pytest.fail("Delivery rewrote the appointment"))
    monkeypatch.setattr(router, "registered_tab_sender", local_sender)
    old_shape = dict(deputy, reach={k: v for k, v in deputy["reach"].items() if k != "terminal_sha256"})
    offline = dict(deputy, reach={"agent": "Deputy"})
    assert core.to_deliver([rec], service.me, deputy=old_shape)[0] == []
    assert core.to_deliver([rec], service.me, deputy=offline)[0] == []
    assert core.to_deliver([rec], "new-host", deputy=deputy)[0] == []
    assert core.to_deliver([rec], service.me, deputy=deputy)[0] == [[rec["id"], ref]]
    service.deliver_one(rec["id"], ref)
    assert prompts == ["old-session"]

    deputy["reach"].update(machine="new-host", herdr_pane="new-pane", session_id="new-session",
                           terminal_sha256=sha256(b"new-tab").hexdigest())
    if prompted:
        assert core.next_item(rec, "deputy") is None
        assert core.to_deliver([rec], "new-host", deputy=deputy)[0] == []
        assert item["return_receipt"] == {"machine": "old-host", "runtime": "codex", "session_id": "old-session"}
        assert item["return_owner_revision"] == 0
        rec["owner_revision"] = 1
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
        assert "return_owner_revision" not in item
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
    monkeypatch.setattr(store, "deputy", lambda: {"live": True, "reach": {"agent": "executive-approver"}})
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


def test_record_policy_call_uses_defined_hub_timeout(monkeypatch):
    """Regression for AP-5846 500: Record._policy_call must pass defined HUB_TIMEOUT."""
    import io
    import json
    import urllib.request

    seen = {}

    class _FakeResp(io.BytesIO):
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen["url"] = req.full_url
        seen["timeout"] = timeout
        seen["hub_token"] = req.get_header("X-hub-token")
        return _FakeResp(json.dumps({"allowed": True, "pol_id": "POL-2", "pol_version": 2}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    rec = store.Record("https://pods.example.test", "hub-secret")
    body = rec.verify_policy("POL-2", 2, card_id="AP-5846", deputy_member="executive-approver")
    assert body["allowed"] is True
    assert seen["url"] == "https://pods.example.test/api/pod/agent/policies/verify-auto"
    assert seen["timeout"] == store.HUB_TIMEOUT == 30
    assert seen["hub_token"] == "hub-secret"

    monkeypatch.setattr(urllib.request, "urlopen", lambda *_, **__: _FakeResp(b"null"))
    with pytest.raises(store.StoreError, match="invalid response"):
        rec.verify_policy("POL-2", 2, card_id="AP-5846")


def test_listener_refuses_stale_deputy_call_when_newer_version_exists(monkeypatch):
    """Regression for AP-5847: a drained v1 deputy call must NOT apply to v2."""
    rec = _make_rec("AP-5847")
    rec["versions"].append({"n": 2, "card": {"type": "plan", "title": "Fixed v2"}, "posted_at": store.iso()})
    refused = []

    L = listener.Listener.__new__(listener.Listener)
    L.later = lambda fn: None
    monkeypatch.setattr(store, "deputy", lambda: {"live": True, "reach": {"agent": "executive-approver"}})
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


def test_pod_lead_fallback_reads_the_pod_list_once_for_many_seatless_reaches(monkeypatch):
    """Mini 4, Dec 12, 2026: one `pod list` per seatless reach held the delivery worker for hours."""
    from approvals import pods
    calls = []
    monkeypatch.setattr(pods, "command", lambda cwd: ("/x/pod", "sys", "/x/pod-homes/sys/architect") if cwd else None)
    monkeypatch.setattr(pods, "listed", lambda cmd, hs=None: calls.append((cmd, hs)) or {})
    stopped = {"id": "AP-1", "reach": {"seat": {"pod": "sys", "copy": "architect"}, "session_id": "s0"}}
    old = [{"id": f"AP-{n}", "reach": {"cwd": "/x/pod-homes/sys/lead", "herdr_session": "pods",
                                       "herdr_pane": f"w:p{n}", "session_id": f"s{n}", "machine": "m"}}
           for n in range(2, 60)]
    assert core.pod_lead_fallback(stopped, [stopped] + old) is None
    assert calls == [("/x/pod", "pods")]


@pytest.mark.parametrize("policy", [[], ["--pol", "POL-12"], ["--pol-version", "3"]])
def test_managed_live_approval_requires_policy_id_and_version(monkeypatch, capsys, policy):
    monkeypatch.delenv("PD_OWNER_SEAT", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "deputy-session")
    monkeypatch.setattr(store, "deputy", lambda: {
        "actor": "area-approver", "live": True, "reach": {"agent": "Deputy", "session_id": "deputy-session"},
    })

    with pytest.raises(SystemExit):
        cli.main(["call", "AP-9001", "--version", "1", "--approve", "--why", "Routine release.", *policy])
    assert "Give the current active policy" in capsys.readouterr().err


@pytest.mark.parametrize("prefix", ["AP", "CJ"])
def test_local_hub_needs_policy_confirmation_for_live_approval_and_undo(hubbox, monkeypatch, capsys, prefix):
    session = {"agent": "Deputy", "session_id": "deputy-session", "machine": "hubbox"}
    store.set_deputy({"actor": "area-approver", "live": True, "reach": session})
    monkeypatch.setattr(reach, "capture", lambda: session)
    monkeypatch.setattr(core, "refresh_and_clear", lambda _: None)

    def approve(rid):
        cli.cmd_call(SimpleNamespace(id=rid, version=1, approve=True, why="Routine release.",
                                     also=None, urgent=False, pol="POL-12", pol_version=3))

    pending = _make_rec(f"{prefix}-9001")
    manual = _make_rec(f"{prefix}-9002")
    store.save(pending)
    store.save(manual)
    assert store.record() is None
    for card in (pending, manual):
        rid = card["id"]
        with pytest.raises(SystemExit):
            approve(rid)
        assert "did not verify policy POL-12" in capsys.readouterr().err
        saved = store.load(rid)
        assert saved["status"] == "pending" and not saved.get("calls")
        assert all(item["kind"] != "decision" for item in saved["outbox"])
    assert store.update(manual["id"], lambda card: core.decide(card, 1, "approved", by="UAPPROVER")) == "ok"
    assert store.load(manual["id"])["status"] == "approved"

    rid = pending["id"]
    policy = store.Record("http://unused", "fake-token")
    with monkeypatch.context() as available:
        available.setattr(store, "verify_policy", policy.verify_policy)
        for response in ((200, {}), (200, {"allowed": "yes"}), (503, {"error": "Verifier unavailable"})):
            available.setattr(policy, "_policy_call", lambda *_: response)
            with pytest.raises(SystemExit):
                approve(rid)
            saved = store.load(rid)
            assert saved["status"] == "pending" and not saved.get("calls")
            assert all(item["kind"] != "decision" for item in saved["outbox"])
        available.setattr(policy, "_policy_call", lambda *_: (200, {"allowed": True}))
        approve(rid)
    approved = store.load(rid)
    assert approved["status"] == "approved"
    assert len([item for item in approved["outbox"] if item["kind"] == "decision"]) == 1

    def undo():
        worker = listener.Listener.__new__(listener.Listener)
        view = cards.policy_undo_view(store.load(rid), 1)
        view["state"] = {"values": {"words": {"words": {"value": "I wanted to weigh in"}}}}
        return worker.handle_submission({"user": {"id": "UAPPROVER"}, "view": view})

    error, follow_up = undo()
    assert "did not confirm" in error["errors"]["words"] and follow_up is None
    assert store.load(rid) == approved
    with monkeypatch.context() as available:
        available.setattr(store, "demote_policy", policy.demote_policy)
        for response in ((200, {}), (200, {"demoted": False}), (503, {"error": "Verifier unavailable"})):
            available.setattr(policy, "_policy_call", lambda *_: response)
            error, follow_up = undo()
            assert error["response_action"] == "errors" and follow_up is None
            assert store.load(rid) == approved
        available.setattr(policy, "_policy_call", lambda *_: (200, {"demoted": True}))
        error, follow_up = undo()
        assert error is None and follow_up is not None
    saved = store.load(rid)
    assert saved["status"] == "pending" and saved["decision"] is None
    assert len([item for item in saved["outbox"] if item["kind"] == "feedback"]) == 1
