"""A retired maker's notices reach the seat that holds its card now, and never the maker's old machine."""
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

from approvals import cli, config, core, listener, reach, router, store
from samples import SAMPLES
from test_cards_store import make_rec

MAKER, OWNER = "M-1", "M-2"
OLD = {"session_id": "maker-session", "machine": "old-mac", "agent": "maker-seat", "runtime": "claude"}
CURRENT = {"machine": "new-mac", "terminal": "t-2", "pane": "p-2", "provider_session": "owner-session"}


@pytest.fixture(autouse=True)
def hub(monkeypatch):
    settings = config.settings() | {"hub": "hub-mac"}
    monkeypatch.setattr(config, "settings", lambda *args, **kwargs: settings)


def bounced_card():
    """Bounced while its maker was retired: the old machine found no session and left it in that inbox."""
    rec = make_rec(SAMPLES["reply"], asker=MAKER, reach=dict(OLD), status="bounced")
    store.event(rec, "bounced", version=1, by="Deputy", why="Missing items")
    core.enqueue(rec, "bounced", "Bounced back")
    item = rec["outbox"][0]
    item.update(inbox_only=True, waiting_for_agent=True, delivered_at=None,
                next_try=store.iso(store.now() + timedelta(days=3650)))
    return rec, item


def owner_route(**destination):
    return {"registered_asker": True, "asker": MAKER, "member": OWNER, "seat": "owner-seat", **destination}


def test_the_bounce_goes_to_the_owners_current_session_not_the_old_machine():
    rec, item = bounced_card()
    routes = {f"{rec['id']}:{item['ref']}": owner_route(**CURRENT)}
    assert core.decision_candidates([rec]) == [{"card": rec["id"], "ref": item["ref"]}]
    assert core.registered_asker_destination(rec, item, routes[f"{rec['id']}:{item['ref']}"]) == {
        "member": OWNER, "seat": "owner-seat", **CURRENT}
    assert core.to_deliver([rec], "new-mac", decision_routes=routes) == ([[rec["id"], item["ref"]]], [])
    assert core.to_deliver([rec], "old-mac", decision_routes=routes) == ([], [])


def test_the_owners_session_is_prompted_once(monkeypatch):
    rec, item = bounced_card()
    route = owner_route(**CURRENT)
    monkeypatch.setattr(store, "load", lambda rid: rec)
    monkeypatch.setattr(store, "update", lambda rid, apply: apply(rec))
    monkeypatch.setattr(store, "decision_routes", lambda items, **kw: {f"{rec['id']}:{item['ref']}": route})
    prompts = []

    def sender(target):
        def send(text, authorized):
            assert authorized()
            prompts.append((target["provider_session"], text))
            return True
        return send

    monkeypatch.setattr(router, "job_decision_sender", sender)
    monkeypatch.setattr(router, "deliver", lambda *a, **kw: pytest.fail("nothing is typed on the old route"))
    worker = object.__new__(listener.Listener)
    worker.me = "new-mac"
    worker.deliver_one(rec["id"], item["ref"])
    worker.deliver_one(rec["id"], item["ref"])
    assert [session for session, _ in prompts] == ["owner-session"]
    assert item["registered_asker_wake"]["member"] == OWNER


@pytest.mark.parametrize("route", [owner_route(), {"registered_asker": True, "asker": MAKER}],
                         ids=["owner offline", "no owner"])
def test_without_an_online_owner_the_notice_waits(route):
    rec, item = bounced_card()
    routes = {f"{rec['id']}:{item['ref']}": route}
    assert core.registered_asker_destination(rec, item, route) is None
    for machine in ("new-mac", "old-mac", "hub-mac"):
        assert core.to_deliver([rec], machine, decision_routes=routes) == ([], [])


def test_a_superseded_or_already_typed_bounce_is_not_sent_again():
    rec, item = bounced_card()
    route = owner_route(**CURRENT)
    rec["status"] = "pending"   # revised since the bounce
    assert core.registered_asker_destination(rec, item, route) is None
    rec["status"] = "bounced"
    item.update(sent_at=store.iso(), typed_at=store.iso())
    assert core.registered_asker_destination(rec, item, route) is None
    assert core.to_deliver([rec], "new-mac", decision_routes={f"{rec['id']}:{item['ref']}": route}) == ([], [])


def test_failed_retry_cannot_hand_an_unconfirmed_send_to_the_owner():
    rec, item = bounced_card()
    item["sent_at"] = store.iso()
    route = owner_route(**CURRENT)
    assert core.registered_asker_destination(rec, item, route) is None
    assert core.to_deliver([rec], "new-mac", decision_routes={f"{rec['id']}:{item['ref']}": route}) == ([], [])


def test_a_route_for_another_maker_does_not_apply():
    rec, item = bounced_card()
    assert core.registered_asker_destination(rec, item, dict(owner_route(**CURRENT), asker="M-9")) is None


@pytest.mark.parametrize("transferred", [False, True], ids=["moved asker", "transferred card"])
@pytest.mark.parametrize("kind", ["answer", "expired"])
@pytest.mark.parametrize("scenario", ["live", "offline", "moved again", "wrong member", "holder changed"])
def test_registered_answer_uses_only_the_current_route(monkeypatch, transferred, kind, scenario):
    rec = make_rec(SAMPLES["reply"], asker=OWNER, reach=dict(OLD), status="approved")
    if transferred:
        rec.update(transferred_from="Old seat", owner_revision=1)
        rec["reach"]["seat"] = {"pod": "area", "copy": "owner", "registry_member": OWNER}
        route = {"registered_transfer": True, "owner_revision": 1, "member": OWNER, "seat": "area-owner"}
    else:
        route = {"registered_asker": True, "member": OWNER, "seat": "area-owner"}
    core.enqueue(rec, kind, "The reply to this test card.")
    item = rec["outbox"][0]
    key = f"{rec['id']}:{item['ref']}"
    worker = object.__new__(listener.Listener)
    worker.me = CURRENT["machine"]
    monkeypatch.setattr(store, "load", lambda rid: rec)
    monkeypatch.setattr(store, "update", lambda rid, change: change(rec))
    monkeypatch.setattr(router, "deliver", lambda *a, **kw: pytest.fail("used the original address"))
    monkeypatch.setattr(store, "decision_routes", lambda *a, **kw: {key: route})
    prompts = []

    def sender(target):
        def send(prompt, authorized):
            if scenario == "moved again":
                route["provider_session"] = "different-session"
            if scenario == "holder changed":
                route.update(member="M-9", seat="area-other", asker=OWNER)
                if transferred:
                    rec["owner_revision"] += 1
            if not authorized():
                return False
            prompts.append((target["provider_session"], prompt))
            return True
        return send

    monkeypatch.setattr(router, "job_decision_sender", sender)
    if scenario == "offline":
        assert core.to_deliver([rec], OLD["machine"], decision_routes={key: route}) == ([], [])
        assert core.to_deliver([rec], worker.me, decision_routes={key: route}) == ([], [])
        assert core.overdue([rec], store.now() + timedelta(minutes=5), {key: route}) == []
        worker.keep_offline_answers([rec], {key: route})
        assert item["registered_inbox"]

    route.update(CURRENT)
    if scenario == "wrong member":
        route["member"] = "M-9"
    assert core.to_deliver([rec], OLD["machine"], decision_routes={key: route}) == ([], [])
    if scenario == "offline":
        assert core.overdue([rec], store.now() + timedelta(minutes=5), {key: route}) == []
    worker.deliver_one(rec["id"], item["ref"])

    if scenario == "live":
        assert prompts == [(CURRENT["provider_session"], item["text"])]
        assert item["delivered_at"]
    elif scenario == "offline":
        worker.deliver_one(rec["id"], item["ref"])
        assert len(prompts) == 1
        assert "has an answer waiting. Run `approvals inbox`" in prompts[0][1]
        assert not item.get("delivered_at")
    else:
        assert not prompts
        assert not item.get("job_decision_target")
        assert not item.get("delivered_at")


def test_a_registered_transfer_cannot_be_claimed_on_the_former_route():
    rec = make_rec(SAMPLES["reply"], asker=OWNER, reach=dict(OLD), status="approved")
    rec.update(transferred_from="Old seat", owner_revision=1)
    rec["reach"]["seat"] = {"pod": "area", "copy": "owner", "registry_member": OWNER}
    core.enqueue(rec, "answer", "The reply to this test card.")
    item = rec["outbox"][0]
    item["stray"] = True
    assert core.to_deliver([rec], OLD["machine"]) == ([], [])
    assert not core.claim(rec, item["ref"], OLD["machine"])


def test_the_current_seat_can_get_the_withdrawal_of_a_queued_approval():
    rec = make_rec(SAMPLES["reply"], asker=OWNER, reach=dict(OLD), status="declined")
    rec["taken_back"] = {"at": store.iso(), "by": "Approver"}
    decision = core.enqueue(rec, "decision", "Deputy approved.")
    withdrawal = core.enqueue(rec, "taken_back", "The approval was withdrawn.")
    route = {"registered_asker": True, "member": OWNER, "seat": "area-owner", **CURRENT}
    routes = {f"{rec['id']}:{ref}": route for ref in (decision, withdrawal)}

    due, _ = core.to_deliver([rec], CURRENT["machine"], decision_routes=routes)
    assert due == [[rec["id"], withdrawal]]
    assert not core.registered_direct(rec, rec["outbox"][1], route)


@pytest.mark.parametrize("changed", ["name", "terminal_id", "agent_session"])
def test_registered_sender_refuses_a_pane_that_changed_after_lookup(monkeypatch, changed):
    target = owner_route(**CURRENT)
    agent = {"name": target["seat"], "terminal_id": target["terminal"], "pane_id": target["pane"],
             "agent": "codex", "agent_session": {"value": target["provider_session"]}}

    class Terminal:
        def __init__(self, _):
            pass

        def call(self, noun, verb, pane, *args, **kwargs):
            assert (noun, verb, pane) == ("agent", "get", target["pane"])
            return {"result": {"agent": agent}}

    monkeypatch.setattr(router, "herdr_sessions", lambda: ["current"])
    monkeypatch.setattr(router, "Herdr", Terminal)
    send = router.job_decision_sender(target)
    assert send is not None
    agent[changed] = {"value": "different-session"} if changed == "agent_session" else "different"
    assert not send("This answer must stay in the inbox.", lambda: True)


def test_a_live_makers_bounce_keeps_its_route():
    rec, item = bounced_card()
    item.pop("inbox_only")
    item["next_try"] = store.iso()
    assert core.to_deliver([rec], "old-mac", decision_routes={}) == ([[rec["id"], item["ref"]]], [])
    assert core.to_deliver([rec], "new-mac", decision_routes={}) == ([], [])


def test_a_decision_the_process_already_handled_is_not_redelivered():
    rec = make_rec(SAMPLES["reply"], asker=MAKER, reach=dict(OLD), status="approved")
    core.enqueue(rec, "decision", "Approved")
    item = rec["outbox"][0]
    route = {"continuing": True, "state": "handled", "member": "M-3"}
    assert core.registered_asker_destination(rec, item, route) is None
    for machine in ("new-mac", "old-mac", "hub-mac"):
        assert core.to_deliver([rec], machine, decision_routes={f"{rec['id']}:{item['ref']}": route}) == ([], [])


@pytest.mark.parametrize("who, reads", [
    ((OWNER, "owner-seat", "t-2", "new-mac", "p-2", "owner-session"), True),
    ((OWNER, "owner-seat", "t-1", "new-mac", "p-1", "earlier-owner-session"), False),
    ((MAKER, "maker-seat", "t-0", "old-mac", "p-0", "maker-session"), False),
    (("M-7", "other-seat", "t-7", "new-mac", "p-7", "other-session"), False),
], ids=["current owner", "owner's old session", "departed maker", "unrelated seat"])
def test_only_the_owners_current_session_reads_it_from_its_inbox(monkeypatch, capsys, who, reads):
    rec, item = bounced_card()
    other = make_rec(SAMPLES["reply"], id="AP-0002", asker="M-5", reach={"session_id": "s-5", "machine": "m-5"})
    core.enqueue(other, "feedback", "Not for this seat")
    records = {r["id"]: r for r in (rec, other)}
    member, actor, terminal, machine, pane, session = who
    me = {"session_id": session, "herdr_pane": pane, "machine": machine, "agent": actor, "runtime": "codex"}
    monkeypatch.setattr(reach, "capture", lambda _agent: me)
    monkeypatch.setattr(cli, "_approval_asker", lambda **kw: {"member": member, "actor": actor, "terminal": terminal})
    monkeypatch.setattr(store, "waiting_records", lambda: list(records.values()))
    opened = []
    monkeypatch.setattr(store, "update", lambda rid, apply: (opened.append(rid), apply(records[rid]))[1])
    monkeypatch.setattr(store, "decision_routes", lambda items: {
        f"{rec['id']}:{item['ref']}": owner_route(**CURRENT),
        f"{other['id']}:{other['outbox'][0]['ref']}": {"registered_asker": True, "member": "M-5", "seat": "seat-5"}})

    cli.cmd_inbox(SimpleNamespace(agent=None, all=False, peek=False))

    assert ("Bounced back" in capsys.readouterr().out) is reads
    assert bool(item.get("delivered_at")) is reads
    assert other["id"] not in opened and not other["outbox"][0].get("delivered_at")


def test_show_names_the_continuing_owner_and_keeps_the_maker(monkeypatch, capsys):
    rec, _ = bounced_card()
    rec["continuing_owner"] = {"member": OWNER, "agent": "Continuing lead", "seat": "owner-seat"}
    monkeypatch.setattr(store, "load", lambda rid: rec)
    cli.cmd_show(SimpleNamespace(id=rec["id"]))
    shown = json.loads(capsys.readouterr().out)
    assert shown["reach"] == {**rec["continuing_owner"], "continuing_owner": True}
    assert shown["asker"] == MAKER and rec["reach"] == OLD
    assert "continuing_owner" not in store.card_document(rec)
