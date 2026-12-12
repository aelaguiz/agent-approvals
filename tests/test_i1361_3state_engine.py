"""Tests for I-1361 / PL-1500 Step 1.2 (3-state approvals engine, POL-* gate,
synchronous 1-strike Undo demotion, idempotency keys, pod-lead fallback, side-door gates,
and confirm_typed delivered_at bookkeeping resilience).
"""
from __future__ import annotations

import pytest

from approvals import cards, core, listener, router, store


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
        lambda pid, ver=None, **kw: verified.append((pid, ver, kw.get("card_id"), kw.get("deputy_member")))
        or {"allowed": True, "audit_probe": False, "pol_id": pid, "pol_version": ver},
    )
    res = core.call(rec, "approve", "Matches safe routine rule.", by="Deputy", live=True,
                    pol_id="POL-12", pol_version=3, idempotency_key="appr-k1")
    assert res == "ok"
    assert verified == [("POL-12", 3, "AP-9001", "Deputy")]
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

    # 1. If synchronous demotion fails, card state MUST NOT mutate (fail-loud).
    monkeypatch.setattr(store, "demote_policy", lambda *a, **k: (_ for _ in ()).throw(store.StoreError("db down")))
    with pytest.raises(store.StoreError, match="db down"):
        core.undo_auto_approval(rec, by="Founder", reason="I wanted to weigh in")
    assert rec["status"] == "approved"
    assert rec["decision"]["pol_id"] == "POL-7"

    # 2. When synchronous demotion succeeds, card reverts to pending and notifies maker.
    demoted = []
    monkeypatch.setattr(store, "demote_policy", lambda pid, cid, reason, **kw: demoted.append((pid, cid, reason, kw)))
    res = core.undo_auto_approval(rec, by="Founder", reason="I wanted to weigh in")
    assert res == "ok"
    assert demoted == [("POL-7", "AP-9001", "I wanted to weigh in", {"pol_version": 2, "by": "Founder"})]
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


def test_cmd_call_bounce_goes_through_take_answer_when_record_keeps_answers(monkeypatch, capsys):
    from types import SimpleNamespace
    from approvals import cli, config, reach

    given = []
    rec = _make_rec("AP-5823")
    monkeypatch.setattr(store, "deputy", lambda: {"live": True, "reach": {"agent": "executive-approver", "session_id": "sess-dep"}})
    monkeypatch.setattr(reach, "capture", lambda: {"session_id": "sess-dep"})
    monkeypatch.setattr(cli, "_holds", lambda d, me, fn: True)
    monkeypatch.setattr(store, "keeps_answers", lambda: True)
    monkeypatch.setattr(store, "load", lambda rid: rec)
    monkeypatch.setattr(store, "give", lambda payload: given.append(payload) or {"answer": 42, "taken": True})
    monkeypatch.setattr(store, "update", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not bypass take_answer")))
    monkeypatch.setattr(config, "settings", lambda: {"approver_name": "Amir"})

    args = SimpleNamespace(
        id="AP-5823", approve=False, bounce=True, his=False,
        why="Missing before/after mock and rollout checklist.",
        also=None, urgent=False, pol=None, pol_version=None, idempotency_key="bounce-ap5823",
    )
    cli.cmd_call(args)
    assert len(given) == 1
    assert given[0]["card"] == "AP-5823"
    assert given[0]["what"] == "call:bounce"
    assert given[0]["via"] == "deputy"
    assert given[0]["words"] == "Missing before/after mock and rollout checklist."
    assert "bounced back" in capsys.readouterr().out


def test_listener_carries_deputy_call_bounce_without_slack_refresh(monkeypatch):
    rec = _make_rec("AP-5823")
    later_calls = []

    L = listener.Listener.__new__(listener.Listener)
    L.later = lambda fn: later_calls.append(fn)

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
    assert later_calls == []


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
    assert seen["url"] == "https://pods.example.test/api/agent/policies/verify-auto"
    assert seen["timeout"] == store.HUB_TIMEOUT == 30
    assert seen["hub_token"] == "hub-secret"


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
