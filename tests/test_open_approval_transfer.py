from copy import deepcopy

import pytest

from approvals import cli, core, reach, store


@pytest.fixture
def bounced_card(monkeypatch):
    requester = {"session_id": "current", "seat": {"pod": "feature", "copy": "lead"}}
    successor = {"session_id": "successor", "seat": {"pod": "feature", "copy": "editor"}}
    card = {
        "id": "AP-100", "status": "bounced", "agent": "feature-lead", "reach": requester,
        "thread_ts": "1700000000.123456", "decides": {"id": "F-100"},
        "versions": [{"n": 1}, {"n": 2}], "calls": [{"version": 2, "call": "bounce"}],
        "events": [{"kind": "bounced", "version": 2, "by": "Reviewer", "why": "Show the result"}],
        "outbox": [{"kind": "bounced", "ref": "336da8", "delivered_at": "2026-12-12T10:03:30+00:00"}],
    }
    sent = []
    monkeypatch.setattr(store, "load", lambda _: deepcopy(card))
    monkeypatch.setattr(store, "update", lambda _, change: change(card))
    monkeypatch.setattr(reach, "capture", lambda: requester)
    monkeypatch.setattr(cli, "_destination", lambda *args: successor)
    monkeypatch.setattr(cli.slackapi, "note", lambda thread, line, **kwargs: sent.append(thread))
    monkeypatch.setattr(core, "refresh_and_clear", lambda _: None)
    return card, sent


def test_bounced_card_transfers_without_changing_its_review(bounced_card):
    card, sent = bounced_card
    before = deepcopy(card)
    cli.main(["transfer", card["id"], "--to-agent", "feature-editor", "--if-current", "2", "0"])

    assert card["agent"] == "feature-editor"
    assert card["owner_revision"] == 1
    assert card["events"][:-1] == before["events"]
    assert card["events"][-1]["kind"] == "transferred"
    for key in ("calls", "versions", "decides", "status", "outbox", "thread_ts"):
        assert card[key] == before[key]
    assert sent == [before["thread_ts"]]


def test_accepted_successor_can_take_one_unread_expiry_notice(bounced_card, monkeypatch):
    card, sent = bounced_card
    monkeypatch.setattr(reach, "capture", lambda: {
        "session_id": "successor", "seat": {"pod": "feature", "copy": "editor"},
    })
    card.update(status="expired", decision={"verdict": "expired", "version": 2}, outbox=[{
        "kind": "expired", "ref": "original-notice", "attempts": 4, "waiting_for_agent": True,
    }])

    cli.main(["transfer", card["id"], "--to-agent", "feature-editor", "--if-current", "2", "0"])

    assert card["agent"] == "feature-editor"
    assert card["status"] == "expired"
    assert card["decision"] == {"verdict": "expired", "version": 2}
    assert [(item["kind"], item["ref"], item["attempts"]) for item in card["outbox"]] == [
        ("expired", "original-notice", 0),
    ]
    assert sent == [card["thread_ts"]]


def test_open_native_card_transfer_does_not_post_to_slack(bounced_card):
    card, sent = bounced_card
    card.update(status="pending", thread_ts=None, outbox=[])

    cli.main(["transfer", card["id"], "--to-agent", "feature-editor", "--if-current", "2", "0"])

    assert card["agent"] == "feature-editor"
    assert card["decides"] == {"id": "F-100"}
    assert card["status"] == "pending"
    assert card["thread_ts"] is None
    assert sent == []


@pytest.mark.parametrize("changed", [{"owner_revision": 1}, {"versions": [{"n": 3}]}])
def test_approval_transfer_checks_snapshot_inside_the_write(bounced_card, monkeypatch, changed):
    card, sent = bounced_card

    def update(_, change):
        card.update(changed)
        return change(card)

    monkeypatch.setattr(store, "update", update)
    with pytest.raises(SystemExit):
        cli.main(["transfer", card["id"], "--to-agent", "feature-editor", "--if-current", "2", "0"])
    assert card["agent"] == "feature-lead"
    assert len(card["events"]) == 1
    assert sent == []


@pytest.mark.parametrize("handle,seat", [
    ("area-growth", {"pod": "area", "copy": "growth"}),
    ("seller-tools-process-v2", None),
])
def test_retired_requester_transfers_to_signed_receiving_seat(bounced_card, monkeypatch, handle, seat):
    card, sent = bounced_card
    card.update(retired_asker=True, status="expired", decision={"verdict": "expired", "version": 2})
    before = deepcopy(card)
    asker = {"actor": handle, "agent": "Receiving owner", "member": "M-4", "session": "current", "proof": "signed"}
    monkeypatch.setattr(reach, "capture", lambda: {"session_id": "current", "seat": seat})
    monkeypatch.setattr(cli, "_approval_asker", lambda **kw: asker)
    monkeypatch.setattr(cli, "_destination", lambda *_: pytest.fail("used the legacy roster"))

    def update(_, change):
        assert store.ASKER_PROOF.get() == "signed"
        assert not store.ASKER_OPTIONAL.get()
        return change(card)

    monkeypatch.setattr(store, "update", update)
    cli.main(["transfer", card["id"], "--to-agent", handle, "--if-current", "2", "0"])

    assert card["agent"] == handle
    assert card["reach"]["seat"]["registry_member"] == "M-4"
    assert card["owner_revision"] == 1
    assert card["events"][:-1] == before["events"]
    assert card["events"][-1]["actor"] == handle
    for key in ("status", "decision", "calls", "versions", "thread_ts"):
        assert card[key] == before[key]
    assert sent == [before["thread_ts"]]


@pytest.mark.parametrize("identity, watched_revision", [
    ({"actor": "some-other-seat", "session": "current"}, "0"),
    ({"actor": "area-growth", "session": "old-run"}, "0"),
    ({"actor": "area-growth", "session": "current"}, "1"),
])
def test_retired_requester_refuses_unrelated_or_stale_session(
        bounced_card, monkeypatch, identity, watched_revision):
    card, sent = bounced_card
    card.update(retired_asker=True, status="expired")
    before = deepcopy(card)
    monkeypatch.setattr(cli, "_approval_asker",
                        lambda **kw: {"agent": "Receiving owner", "member": "M-4", "proof": "signed", **identity})

    with pytest.raises(SystemExit):
        cli.main(["transfer", card["id"], "--to-agent", "area-growth", "--if-current", "2", watched_revision])

    assert card == before
    assert sent == []


@pytest.mark.parametrize("handle", ["area-growth", "pod-1226-job-eng"])
def test_registered_transfer(monkeypatch, handle):
    import json
    from types import SimpleNamespace

    member = {"handle": handle, "member": "M-4", "retired": False, "seat_off": False, "sessions": []}
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout=json.dumps({"agents": [member]})))
    monkeypatch.setattr(cli.pods, "listed", lambda *a: pytest.fail("legacy scan"))
    dest = cli._destination(handle, {}, {})
    assert cli.pods.name(dest["seat"]) == handle
    assert cli.pods.now(dest["seat"]) is None
    rec = {"reach": dest, "transferred_from": "before"}
    for identity, allowed in [("M-4", True), ("M-5", False)]:
        monkeypatch.setattr(cli, "_approval_asker", lambda **kw: {"member": identity, "actor": handle})
        token = store.ACTOR.set(cli._card_actor(rec))
        try:
            assert cli._owns_card(rec, {"session_id": "new"}) is allowed
        finally:
            store.ACTOR.reset(token)
    with pytest.raises(store.Refused):
        cli._destination(handle + "-unknown", {}, {})
    member["retired"] = True
    with pytest.raises(store.Refused):
        cli._destination(handle, {}, {})


@pytest.mark.parametrize("args", [["status", "AP-100", "Updated"],
                                  ["record", "AP-100", "--declined", "--where", "chat", "--words", "no"]])
def test_registered_owner_commands(bounced_card, monkeypatch, args):
    card, _ = bounced_card
    card.update(agent="area-growth", transferred_from="feature-lead", status="pending",
                reach={"seat": {"pod": "area", "copy": "growth", "registry_member": "M-4"}})
    monkeypatch.setattr(cli.pods, "here", lambda: None)
    monkeypatch.setattr(reach, "capture", lambda: {"session_id": "new"})
    monkeypatch.setattr(store, "keeps_answers", lambda: True)
    writes = []
    monkeypatch.setattr(store, "give", lambda *a: writes.append(store.ACTOR.get()))
    monkeypatch.setattr(core, "add_status", lambda *a: writes.append(store.ACTOR.get()))
    for member in ("M-5", "M-4"):
        monkeypatch.setattr(cli, "_approval_asker", lambda **kw: {"member": member, "actor": "area-growth"})
        if member == "M-5":
            with pytest.raises(SystemExit):
                cli.main(args)
        else:
            cli.main(args)
    assert writes == ["area-growth"]
