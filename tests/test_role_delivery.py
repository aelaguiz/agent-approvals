"""Stale deputy/reviewer postings are dropped once a card is decided, withdrawn or expired,
and backed-off role notices drain immediately when a new session takes over the role."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from approvals import cli, config, core, hub, listener, reach, router, store
from samples import SAMPLES
from test_answers_from_record import FakeRecord
from test_cards_store import make_rec
from test_hub import hubbox  # noqa: F401 (pytest fixture)

APPROVER = "UAPPROVER"
DEPUTY = {"agent": "Approver", "runtime": "claude", "session_id": "sid-dep-1", "machine": "worker"}
REVIEWER = {"agent": "CFO", "runtime": "claude", "session_id": "sid-rev-1", "machine": "worker"}
ASKER = {"agent": "Pricing", "runtime": "claude", "session_id": "sid-asker", "machine": "asker-box"}


def _set_roles(machine="worker"):
    store.set_deputy({"reach": dict(DEPUTY, machine=machine), "live": True, "test": False, "since": store.iso()})
    store.set_reviewer({"types": ["money", "budget", "purchase"], "reach": dict(REVIEWER, machine=machine), "test": False, "since": store.iso()})


def _posted_card(rid="AP-0001", sample="money", status="pending"):
    rec = make_rec(SAMPLES[sample], id=rid, thread_ts=f"{rid[-1]}.1", reach=dict(ASKER), status="pending")
    core.ensure_submitted(rec)
    rec["status"] = status
    store.save(rec)
    return store.load(rid)


def _role_due(rec):
    role_refs = {i["ref"] for i in rec["outbox"] if i.get("to") in ("deputy", "reviewer")}
    due, _ = core.to_deliver([rec], "worker", store.reviewer(), {None: store.deputy()})
    return [[rid, ref] for rid, ref in due if ref in role_refs]


@pytest.mark.parametrize("status", ["approved", "declined", "done", "withdrawn", "expired"])
def test_held_deputy_and_reviewer_postings_are_suppressed_once_card_is_settled(tmp_home, monkeypatch, capsys, status):
    _set_roles()
    rec = _posted_card("AP-0001", status="pending")
    dep_ref = next(i["ref"] for i in rec["outbox"] if i.get("to") == "deputy")
    rev_ref = next(i["ref"] for i in rec["outbox"] if i.get("to") == "reviewer")
    assert all(i["kind"] == "posted" and not i["needs_ack"] for i in rec["outbox"])

    # While open, both postings are due.
    assert sorted(_role_due(rec)) == sorted([["AP-0001", dep_ref], ["AP-0001", rev_ref]])

    # Once decided, withdrawn or expired, neither posting is offered, typed, or handed out by inbox.
    store.update("AP-0001", lambda r: r.update(status=status))
    rec = store.load("AP-0001")
    assert _role_due(rec) == []

    typed = []
    monkeypatch.setattr(router, "deliver", lambda *a, **kw: typed.append(a))
    svc = listener.Listener()
    svc.deliver_one("AP-0001", dep_ref)
    svc.deliver_one("AP-0001", rev_ref)
    assert typed == []

    assert store.local_inbox_count("sid-dep-1") == 0
    assert store.local_inbox_count("sid-rev-1") == 0
    for sid, agent in (("sid-dep-1", "Approver"), ("sid-rev-1", "CFO")):
        monkeypatch.setattr(
            reach, "capture",
            lambda _=None, sid=sid, agent=agent: {
                "agent": agent, "session_id": sid, "runtime": "claude", "cwd": "/x", "machine": "worker",
            },
        )
        cli.cmd_inbox(SimpleNamespace(agent=None, all=False, peek=False))
        assert "No approval answers waiting" in capsys.readouterr().out


def test_human_replies_decisions_withdrawals_and_takebacks_still_deliver_behind_suppressed_posting(tmp_home):
    _set_roles()

    # 1. Human reply after approval: v1 posting is suppressed, reply/decision deliver.
    _posted_card("AP-0001")
    store.update("AP-0001", lambda r: (
        core.decide(r, 1, "approved", by=APPROVER),
        core.take_replies(r, [("9.1", "actually hold off until Friday")], by=APPROVER),
    ))
    rec1 = store.load("AP-0001")
    dep_reply = next(i["ref"] for i in rec1["outbox"] if i.get("to") == "deputy" and "hold off" in i["text"])
    rev_decision = next(i["ref"] for i in rec1["outbox"] if i.get("to") == "reviewer" and "approved it" in i["text"])
    assert sorted(_role_due(rec1)) == sorted([["AP-0001", dep_reply], ["AP-0001", rev_decision]])

    # 2. Decline: v1 posting suppressed, decline notice delivers to deputy and reviewer.
    _posted_card("AP-0002")
    store.update("AP-0002", lambda r: core.decide(r, 1, "declined", by=APPROVER))
    rec2 = store.load("AP-0002")
    dep_dec = next(i["ref"] for i in rec2["outbox"] if i.get("to") == "deputy" and "declined it" in i["text"])
    rev_dec = next(i["ref"] for i in rec2["outbox"] if i.get("to") == "reviewer" and "declined it" in i["text"])
    assert sorted(_role_due(rec2)) == sorted([["AP-0002", dep_dec], ["AP-0002", rev_dec]])

    # 3. Remove from list (status=withdrawn): v1 posting suppressed, removal notice delivers.
    _posted_card("AP-0003")
    store.update("AP-0003", lambda r: core.remove(r, 1, by=APPROVER))
    rec3 = store.load("AP-0003")
    dep_rem = next(i["ref"] for i in rec3["outbox"] if i.get("to") == "deputy" and "removed it" in i["text"])
    rev_rem = next(i["ref"] for i in rec3["outbox"] if i.get("to") == "reviewer" and "removed it" in i["text"])
    assert sorted(_role_due(rec3)) == sorted([["AP-0003", dep_rem], ["AP-0003", rev_rem]])

    # 4. Take-back on auto-approved card: v1 posting suppressed, take-back notice delivers to deputy.
    _posted_card("AP-0004")
    store.update("AP-0004", lambda r: (
        core.call(r, "approve", "Routine.", "Approver", True),
        core.take_back(r, 1, by=APPROVER),
    ))
    rec4 = store.load("AP-0004")
    dep_tb = next(i["ref"] for i in rec4["outbox"] if i.get("to") == "deputy" and "took back your approval" in i["text"])
    assert ["AP-0004", dep_tb] in _role_due(rec4)

    # 5. Agent withdrawal: v1 posting suppressed, withdrawal reason delivers to deputy.
    _posted_card("AP-0005")
    store.update("AP-0005", lambda r: (
        r.update(status="withdrawn", withdrawn={"text": "No longer needed", "at": store.iso()}),
        core.tell_deputy(r, 'Pricing withdrew it: "No longer needed".'),
    ))
    rec5 = store.load("AP-0005")
    dep_wd = next(i["ref"] for i in rec5["outbox"] if i.get("to") == "deputy" and "withdrew it" in i["text"])
    assert _role_due(rec5) == [["AP-0005", dep_wd]]


def test_new_deputy_session_drains_backed_off_notices_immediately_over_hub(hubbox, monkeypatch):
    """Backed-off notices become due at once on PUT /deputy when session changes,
    while decided postings, inbox_only items, and asker backoffs stay untouched."""
    store.set_deputy({"reach": dict(DEPUTY, machine="laptop"), "live": True, "test": False, "since": store.iso()})
    future = store.iso(store.now() + timedelta(minutes=60))

    def make_held(status="pending", *, inbox_only=False, asker_backoff=False):
        rec = make_rec(SAMPLES["money"], thread_ts="1.1", reach=dict(ASKER, machine="laptop"))
        rec.pop("id")
        created = store.create(rec)

        def setup(r):
            core.ensure_submitted(r)
            dep = next(i for i in r["outbox"] if i.get("to") == "deputy")
            dep.update(attempts=3, next_try=future, last_error="the agent's session is stopped at its usage limit")
            if inbox_only:
                dep.update(inbox_only=True, waiting_for_agent=True)
            if asker_backoff:
                ref = core.enqueue(r, "decision", "Approved")
                asker_item = next(i for i in r["outbox"] if i["ref"] == ref)
                asker_item.update(attempts=3, next_try=future, last_error="usage limit")
            r["status"] = status

        store.update(created["id"], setup)
        return store.load(created["id"])

    pending = make_held("pending")
    decided = make_held("approved")
    parked = make_held("pending", inbox_only=True)
    with_asker = make_held("pending", asker_backoff=True)

    client = store.hub_client()
    assert client.due("laptop")[0] == []

    # Re-registering the SAME session (e.g. toggling live/dry-run) does NOT defeat backoff.
    store.set_deputy({"reach": dict(DEPUTY, machine="laptop"), "live": False, "test": False, "since": store.iso()})
    assert client.due("laptop")[0] == []

    # A NEW deputy session registers: backed-off open deputy notices drain immediately,
    # and the hub writes locally via store.update without looping back over HTTP.
    http_calls = []
    orig_call = hub.Client.call

    def spy_call(self, method, path, *args, **kwargs):
        http_calls.append((method, path))
        return orig_call(self, method, path, *args, **kwargs)

    monkeypatch.setattr(hub.Client, "call", spy_call)
    store.set_deputy({"reach": dict(DEPUTY, session_id="sid-dep-2", machine="laptop"), "live": True, "test": False, "since": store.iso()})
    assert http_calls == [("PUT", "/deputy")]
    due_now = client.due("laptop")[0]
    p_ref = next(i["ref"] for i in store.load(pending["id"])["outbox"] if i.get("to") == "deputy")
    a_dep_ref = next(i["ref"] for i in store.load(with_asker["id"])["outbox"] if i.get("to") == "deputy")
    assert sorted(due_now) == sorted([[pending["id"], p_ref], [with_asker["id"], a_dep_ref]])

    drained = next(i for i in store.load(pending["id"])["outbox"] if i["ref"] == p_ref)
    assert drained["attempts"] == 0 and core.due(drained)

    decided_item = next(i for i in store.load(decided["id"])["outbox"] if i.get("to") == "deputy")
    assert decided_item["attempts"] == 3 and decided_item["next_try"] == future

    parked_item = next(i for i in store.load(parked["id"])["outbox"] if i.get("to") == "deputy")
    assert parked_item["inbox_only"] is True and parked_item["next_try"] == future

    asker_item = next(i for i in store.load(with_asker["id"])["outbox"] if not i.get("to"))
    assert asker_item["attempts"] == 3 and asker_item["next_try"] == future


def test_new_reviewer_session_and_record_backed_deputy_drain_immediately(tmp_home, monkeypatch):
    # Reviewer over local store (e.g. `approvals review` or `approvals repoint`).
    _set_roles()
    future = store.iso(store.now() + timedelta(minutes=60))
    _posted_card("AP-0001")
    store.update("AP-0001", lambda r: [
        i.update(attempts=4, next_try=future, last_error="usage limit")
        for i in r["outbox"] if i.get("to") == "reviewer"
    ])
    rev_ref = next(i["ref"] for i in store.load("AP-0001")["outbox"] if i.get("to") == "reviewer")
    assert core.to_deliver([store.load("AP-0001")], "worker", store.reviewer(), None)[0] == []

    store.set_reviewer({
        "types": ["money", "budget", "purchase"],
        "reach": dict(REVIEWER, session_id="sid-rev-2"),
        "test": False,
        "since": store.iso(),
    })
    assert core.to_deliver([store.load("AP-0001")], "worker", store.reviewer(), None)[0] == [["AP-0001", rev_ref]]

    # Record-backed hub drains via store.update -> _RecordAsHub.
    fake = FakeRecord()
    monkeypatch.setattr(store, "record", lambda: fake)
    config.forget_lists()
    store.set_deputy({"reach": dict(DEPUTY, session_id="sid-rec-1"), "live": True, "test": False, "since": store.iso()})
    rec2 = make_rec(SAMPLES["money"], id="AP-0002", thread_ts="2.1", reach=dict(ASKER))
    core.ensure_submitted(rec2)
    dep2 = next(i for i in rec2["outbox"] if i.get("to") == "deputy")
    dep2.update(attempts=3, next_try=future, last_error="usage limit")
    fake.create(rec2)
    assert core.to_deliver(store.local_all(shared=True), "worker", None, {None: store.local_deputy()})[0] == []

    store.set_deputy({"reach": dict(DEPUTY, session_id="sid-rec-2"), "live": True, "test": False, "since": store.iso()})
    assert core.to_deliver(store.local_all(shared=True), "worker", None, {None: store.local_deputy()})[0] == [["AP-0002", dep2["ref"]]]
