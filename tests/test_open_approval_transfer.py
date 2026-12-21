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
    ({"actor": "", "session": "current"}, "0"),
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


@pytest.mark.parametrize("status", ["approved", "done", "declined", "withdrawn", "expired"])
@pytest.mark.parametrize("target_handle,target_member,target_copy", [
    ("area-product", "M-10", "product"),
    ("area-finance", "M-20", "finance"),
])
def test_retired_settled_card_transfers_to_continuing_owner_or_another_active_seat(
        bounced_card, monkeypatch, status, target_handle, target_member, target_copy):
    card, sent = bounced_card
    card.update(retired_asker=True, status=status, decision={"verdict": "approved", "version": 2})
    before = deepcopy(card)
    asker = {"actor": "area-product", "agent": "Product lead", "member": "M-10",
             "session": "current", "proof": "signed-product"}
    monkeypatch.setattr(reach, "capture", lambda: {"session_id": "current", "seat": None})
    monkeypatch.setattr(cli, "_approval_asker", lambda **kw: asker)
    monkeypatch.setattr(cli.pods, "registry_member",
                        lambda name: {"handle": name, "member": target_member, "retired": False, "seat_off": False})
    monkeypatch.setattr(cli, "_destination", lambda *_: pytest.fail("used the legacy roster"))

    def update(_, change):
        assert store.ASKER_PROOF.get() == "signed-product"
        return change(card)

    monkeypatch.setattr(store, "update", update)
    cli.main(["transfer", card["id"], "--to-agent", target_handle, "--reason", "Bring back for revision"])

    assert card["agent"] == target_handle
    assert card["reach"]["seat"] == {"pod": "area", "copy": target_copy, "registry_member": target_member}
    assert card["owner_revision"] == 1
    assert card["events"][:-1] == before["events"]
    assert card["events"][-1]["kind"] == "transferred"
    assert card["events"][-1]["actor"] == "area-product"
    assert card["events"][-1]["to_agent"] == target_handle
    for key in ("status", "decision", "calls", "versions", "thread_ts"):
        assert card[key] == before[key]
    assert sent == [before["thread_ts"]]


@pytest.mark.parametrize("status", ["approved", "done", "declined", "withdrawn", "expired"])
def test_retired_settled_card_reopens_directly_from_continuing_owner(bounced_card, monkeypatch, status):
    card, sent = bounced_card
    card.update(retired_asker=True, status=status, decision={"verdict": "approved", "version": 2})
    if status == "done":
        card["done"] = {"text": "Shipped", "at": "2026-12-11T10:00:00+00:00"}
    elif status == "withdrawn":
        card["withdrawn"] = {"text": "Paused", "at": "2026-12-11T10:00:00+00:00"}
    before = deepcopy(card)
    asker = {"actor": "area-product", "agent": "Product lead", "member": "M-10",
             "session": "current", "proof": "signed-product"}
    monkeypatch.setattr(reach, "capture", lambda: {"session_id": "current", "seat": None})
    monkeypatch.setattr(cli, "_approval_asker", lambda **kw: asker)

    def update(_, change):
        assert store.ASKER_PROOF.get() == "signed-product"
        return change(card)

    monkeypatch.setattr(store, "update", update)
    cli.main(["reopen", card["id"], "--kind", "revision", "--reason", "Budget changed"])

    assert card["agent"] == "area-product"
    assert card["reach"]["seat"] == {"pod": "area", "copy": "product", "registry_member": "M-10"}
    assert card["owner_revision"] == 1
    assert card["status"] == "revising"
    assert card["reopened"]["from_status"] == status
    assert card["reopened"]["kind"] == "revision"
    assert card["reopened"]["version"] == 2
    assert card["versions"][-1]["settled_status"] == status
    assert "decision" not in card and card["versions"][-1]["decision"] == before["decision"]
    assert card["events"][:-2] == before["events"]
    assert card["events"][-2]["kind"] == "transferred" and card["events"][-2]["actor"] == "area-product"
    assert card["events"][-1]["kind"] == "reopened" and card["events"][-1]["actor"] == "area-product"
    assert card["thread_ts"] == before["thread_ts"]
    assert sent == [before["thread_ts"]]


def test_retired_card_refuses_retired_target_and_server_rejected_unrelated_seat(bounced_card, monkeypatch):
    card, sent = bounced_card
    card.update(retired_asker=True, status="approved", decision={"verdict": "approved", "version": 2})
    before = deepcopy(card)
    asker = {"actor": "area-other", "agent": "Other lead", "member": "M-99",
             "session": "current", "proof": "signed-other"}
    monkeypatch.setattr(reach, "capture", lambda: {"session_id": "current", "seat": None})
    monkeypatch.setattr(cli, "_approval_asker", lambda **kw: asker)
    monkeypatch.setattr(cli.pods, "registry_member", lambda name: (_ for _ in ()).throw(cli.pods.Unreadable("retired")))

    with pytest.raises(SystemExit):
        cli.main(["transfer", card["id"], "--to-agent", "area-retired"])
    assert card == before and sent == []

    monkeypatch.setattr(cli.pods, "registry_member",
                        lambda name: {"handle": name, "member": "M-20", "retired": False, "seat_off": False})
    monkeypatch.setattr(store, "update",
                        lambda *a, **kw: (_ for _ in ()).throw(store.Refused("Receive this approval from the signed Pod Base session that holds it.")))
    for args in (
        ["transfer", card["id"], "--to-agent", "area-finance"],
        ["reopen", card["id"], "--kind", "revision"],
    ):
        with pytest.raises(SystemExit):
            cli.main(args)
    assert card == before and sent == []


@pytest.mark.parametrize("status", ["approved", "expired"])
def test_active_settled_card_allows_owner_transfer_and_refuses_non_owner(bounced_card, monkeypatch, status):
    card, sent = bounced_card
    card.update(
        asker="M-10", retired_asker=False, status=status, agent="area-product",
        reach={"session_id": "owner-sess", "seat": None},
        decision={"verdict": status, "version": 2},
    )
    monkeypatch.setattr(cli.pods, "here", lambda: None)
    monkeypatch.setattr(cli.pods, "registry_member",
                        lambda name: {"handle": name, "member": "M-20", "retired": False, "seat_off": False})
    monkeypatch.setattr(cli, "_destination", lambda name, me, rec: cli._registered_seat(name, "M-20"))

    # Unrelated active seat with no claim cannot transfer or reopen an active owner's settled card (including expired).
    monkeypatch.setattr(reach, "capture",
                        lambda: {"session_id": "other-sess", "seat": {"pod": "other", "copy": "lead"}})
    monkeypatch.setattr(cli, "_approval_asker",
                        lambda **kw: {"member": "M-99", "actor": "other-lead", "session": "other-sess", "proof": "p"})
    before = deepcopy(card)
    for args in (
        ["transfer", card["id"], "--to-agent", "other-lead"],
        ["reopen", card["id"], "--kind", "revision"],
    ):
        with pytest.raises(SystemExit):
            cli.main(args)
    assert card == before and sent == []

    # Current active owner (even after a session restart) can transfer its settled card to area-finance.
    monkeypatch.setattr(reach, "capture", lambda: {"session_id": "owner-sess-2", "seat": None})
    monkeypatch.setattr(cli, "_approval_asker",
                        lambda **kw: {"member": "M-10", "actor": "area-product", "session": "owner-sess-2", "proof": "p"})
    cli.main(["transfer", card["id"], "--to-agent", "area-finance", "--reason", "Finance will revise"])
    assert card["agent"] == "area-finance"
    assert card["reach"]["seat"] == {"pod": "area", "copy": "finance", "registry_member": "M-20"}

    # Previous owner can no longer transfer or reopen after transfer.
    for args in (
        ["transfer", card["id"], "--to-agent", "area-product"],
        ["reopen", card["id"], "--kind", "revision"],
    ):
        with pytest.raises(SystemExit):
            cli.main(args)
    assert card["status"] == status

    # New owner (area-finance) can reopen in the same thread.
    monkeypatch.setattr(reach, "capture", lambda: {"session_id": "fin-sess", "seat": None})
    monkeypatch.setattr(cli, "_approval_asker",
                        lambda **kw: {"member": "M-20", "actor": "area-finance", "session": "fin-sess", "proof": "p"})
    cli.main(["reopen", card["id"], "--kind", "revision", "--reason", "New budget"])
    assert card["status"] == "revising"
    assert card["reach"]["seat"] == {"pod": "area", "copy": "finance", "registry_member": "M-20"}
    assert card["thread_ts"] == before["thread_ts"]


@pytest.mark.parametrize("kind", ["decision", "expired", "taken_back", "bounced", "again", "handed"])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("route_mode", ["verified", "old_record", "held", "lookup_failed", "held_on_repeat"])
def test_transferred_registered_seat_claims_answer_via_inbox_and_blocks_non_owner(
        monkeypatch, capsys, kind, legacy, route_mode):
    card = {
        "id": "AP-200", "status": "approved", "agent": "area-finance",
        "transferred_from": "Product pod · designer", "owner_revision": 1, "asker": "M-20",
        "reach": {"seat": {"pod": "area", "copy": "finance", "registry_member": "M-20"}, "agent": "area-finance", "earlier_ids": []},
        "versions": [{"n": 1}, {"n": 2}],
        "events": [],
        "outbox": [{"kind": kind, "ref": "abc123", "text": "[Approvals] AP-200 notice.", "created": store.iso()}],
    }
    if kind == "bounced":
        card["status"] = "bounced"
    if legacy:
        del card["reach"]["seat"]["registry_member"]
    key = "AP-200:abc123"
    verified = {key: {"registered_transfer": True, "member": "M-20", "seat": "area-finance", "owner_revision": 1}}
    held = {key: {"registered_transfer": True, "reply_contact_needs_correction": True, "owner_revision": 1}}
    routes = {"verified": verified, "old_record": {}, "held": held, "lookup_failed": {key: {}}, "held_on_repeat": {}}
    monkeypatch.setattr(store, "waiting_records", lambda: [deepcopy(card)])
    monkeypatch.setattr(store, "decision_routes", lambda items: routes[route_mode])
    monkeypatch.setattr(store, "update", lambda _, change: change(card))
    monkeypatch.setattr(store, "reviewer", lambda: None)
    monkeypatch.setattr(store, "deputy", lambda: None)
    monkeypatch.setattr(cli.pods, "here", lambda: None)

    # Another seat cannot see or claim the transferred card's answer.
    monkeypatch.setattr(reach, "capture", lambda agent=None: {
        "agent": "Other", "machine": "box-1", "herdr_pane": "w2:p1", "session_id": "sid-other", "seat": None,
    })
    monkeypatch.setattr(cli, "_approval_asker", lambda **kw: {
        "member": "M-99", "actor": "area-other", "terminal": "term-other", "session": "sid-other", "proof": "p",
    })
    capsys.readouterr()
    cli.main(["inbox"])
    assert "No approval answers waiting" in capsys.readouterr().out
    assert not card["outbox"][0].get("delivered_at")

    # The recorded owner can claim in a new session. A legacy row without a member also needs the existing seat match.
    monkeypatch.setattr(reach, "capture", lambda agent=None: {
        "agent": "Finance", "machine": "box-2", "session_id": "sid-fin-2",
        "seat": card["reach"]["seat"] if legacy and route_mode != "verified" else None,
    })
    monkeypatch.setattr(cli, "_approval_asker", lambda **kw: {"member": "M-20", "actor": "area-finance", "proof": "p"})
    if route_mode == "held_on_repeat":
        assert routes[route_mode] == {}
        repeat = iter(({}, held))
        monkeypatch.setattr(store, "decision_routes", lambda items: next(repeat))
    before = deepcopy(card["reach"])
    cli.main(["inbox"])
    printed = capsys.readouterr().out
    if route_mode != "verified" and not (route_mode == "old_record" and kind != "decision"):
        assert "No approval answers waiting" in printed
        assert not card["outbox"][0].get("delivered_at")
        return
    assert "[Approvals] AP-200 notice." in printed
    assert card["outbox"][0]["delivered_via"] == "inbox"
    assert card["outbox"][0]["claimed_by"] == "sid-fin-2"
    assert card["reach"] == before
    # The seat's other session reads after it and gets nothing a second time.
    monkeypatch.setattr(store, "waiting_records", lambda: [deepcopy(card)])
    cli.main(["inbox"])
    assert "No approval answers waiting" in capsys.readouterr().out


def test_store_and_hub_strip_continuing_owner_on_write(monkeypatch):
    from approvals import hub

    rec = {
        "id": "AP-201", "status": "approved", "retired_asker": True,
        "continuing_owner": {"member": "M-10", "agent": "Product lead", "seat": "area-product"},
    }
    assert "continuing_owner" in store.RECORD_READ_FIELDS
    assert "continuing_owner" not in store.card_document(rec)
    sent_bodies = []
    client = hub.Client.__new__(hub.Client)
    monkeypatch.setattr(client, "call", lambda method, path, body=None: (sent_bodies.append(body) or (200, {"owner": None})))
    assert client.put(rec, rev=1) is True
    assert "continuing_owner" not in sent_bodies[0]["record"]
    assert "retired_asker" not in sent_bodies[0]["record"]


@pytest.mark.parametrize("handle", ["area-growth", "area-feature", "pod-1226-job-eng"])
def test_registered_transfer(monkeypatch, handle):
    import json
    from types import SimpleNamespace

    member = {"handle": handle, "member": "M-4", "retired": False, "seat_off": False, "sessions": []}

    def show(command, **kwargs):
        assert command[:3] == ["pd", "registry", "show"]
        return SimpleNamespace(stdout=json.dumps(member))

    monkeypatch.setattr(cli.subprocess, "run", show)
    monkeypatch.setattr(cli.pods, "listed", lambda *a: pytest.fail("legacy scan"))
    monkeypatch.setattr(store, "all_records", lambda *a: pytest.fail("full record scan"))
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
    member.update(retired=False, seat_off=True)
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


@pytest.mark.parametrize("display_name", ["Feature lead", "Feature", "area-Feature lead"])
def test_transfer_rejects_display_name_before_discovery(monkeypatch, capsys, display_name):
    monkeypatch.setattr(store, "load", lambda *a: pytest.fail("card read"))
    monkeypatch.setattr(cli.pods, "command", lambda *a: pytest.fail("legacy discovery"))
    monkeypatch.setattr(cli.pods, "registry_member", lambda *a: pytest.fail("ambiguous registry lookup"))
    monkeypatch.setattr(store, "all_records", lambda *a: pytest.fail("full record scan"))
    with pytest.raises(SystemExit) as error:
        cli.main(["transfer", "AP-100", "--to-agent", display_name])
    assert error.value.code == 2
    assert "exact pod-and-copy handle" in capsys.readouterr().err


def test_transfer_preserves_legacy_copy_with_hyphen(monkeypatch):
    legacy = {"seat": {"pod": "research", "copy": "editor-v2"}, "updated": "2026-12-18"}
    monkeypatch.setattr(cli.pods, "command", lambda *a: None)
    monkeypatch.setattr(store, "all_records", lambda: [{"reach": legacy}])
    assert cli._destination("research-editor-v2", {}, {}) == legacy
