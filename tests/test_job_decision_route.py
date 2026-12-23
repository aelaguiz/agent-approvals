"""The approvals hub sends one reviewed version to the recorded job lead."""
import pytest

from approvals import config, core, listener, router, slackapi, store
from samples import SAMPLES
from test_cards_store import make_rec


def test_delivered_history_does_not_need_route_lookup(monkeypatch):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-980"))
    core.enqueue(rec, "decision", "Earlier answer")
    old = rec["outbox"][-1]
    old["delivered_at"] = store.iso()
    core.enqueue(rec, "comment", "Next reply")
    new = rec["outbox"][-1]
    checked = []
    original = core.needs_job_route

    def check(card, item):
        checked.append(item["ref"])
        return original(card, item)

    monkeypatch.setattr(core, "needs_job_route", check)
    assert core.decision_candidates([rec]) == [{"card": rec["id"], "ref": new["ref"]}]
    assert checked == [new["ref"]]


@pytest.mark.parametrize("record_only", [False, True])
def test_job_decision_wakes_current_lead_once(monkeypatch, record_only):
    settings = config.settings() | {"hub": "earlier"}
    monkeypatch.setattr(config, "settings", lambda *args, **kwargs: settings)
    monkeypatch.setattr(config, "hub", lambda: "earlier")
    monkeypatch.setattr(store, "hub_client", lambda: None)
    monkeypatch.setattr(slackapi, "react", lambda *args, **kwargs: None)
    reach = {"machine": "earlier", "session_id": "original", "record_only": record_only}
    rec = make_rec(dict(SAMPLES["reply"], about="ST-980"), reach=reach)
    assert core.decide(rec, 1, "approved", "UAPPROVER", words="Use this scope") == "ok"
    item = core.next_item(rec)
    ref = item["ref"]
    decision = rec["events"][item["decision_event"]]
    assert (decision["version"], decision["words"]) == (1, "Use this scope")

    # A local card document and a fake PTY receipt stand in for the hub's store and Herdr.
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, apply: apply(rec))
    target = {"machine": "current", "member": "M-986", "lead_revision": 2, "seat": "fixture-lead",
              "pane": "w1:p2", "terminal": "backup", "provider_session": "current-provider",
              "work": "ST-980", "version": 1, "signer": "Sam", "verdict": "approved"}
    pending = {f"{rec['id']}:{ref}": target}
    assert core.decision_candidates([rec]) == [{"card": rec["id"], "ref": ref}]
    reads = []
    monkeypatch.setattr(store, "decision_routes", lambda candidates: reads.append(candidates) or pending)
    assert core.to_deliver([rec], "earlier", decision_routes=pending) == ([], [])
    assert core.to_deliver([rec], "current", decision_routes=pending) == ([[rec["id"], ref]], [])

    agent = {"name": "fixture-lead", "pane_id": "w1:p2", "terminal_id": "backup",
             "agent": "codex", "agent_session": {"value": "current-provider"}}
    prompts = []

    class HerdrFixture:
        def __init__(self, session):
            assert session == "fixture"

        def call(self, namespace, action, pane, *args, timeout):
            assert (namespace, pane) == ("agent", "w1:p2")
            if action == "get":
                return {"result": {"agent": agent}}
            assert action == "prompt"
            assert reads == [[{"card": rec["id"], "ref": ref}]] * 2
            prompts.append(args[0])
            return {"result": {"type": "agent_prompted", "agent": agent}}

    monkeypatch.setattr(router, "herdr_sessions", lambda: ["fixture"])
    monkeypatch.setattr(router, "Herdr", HerdrFixture)
    worker = object.__new__(listener.Listener)
    worker.me = "current"
    worker.deliver_one(rec["id"], ref)
    worker.deliver_one(rec["id"], ref)
    assert prompts == [f"[Approvals] AP-0001 v1: Sam approved this version. You lead ST-980. "
                       f"Read the signed decision and its scope on the original card. (ref {ref})"]
    assert item["delivered_at"] and item["job_decision_target"] == target
    assert rec["reach"] == reach and rec["events"][item["decision_event"]] == decision

    ordinary = make_rec(SAMPLES["reply"], id="AP-0002", reach={"machine": "earlier", "session_id": "original"})
    core.enqueue(ordinary, "decision", "An ordinary approval")
    assert core.to_deliver([ordinary], "earlier", decision_routes=pending) == (
        [[ordinary["id"], ordinary["outbox"][0]["ref"]]], [])


def test_chat_approval_without_a_job_route_stays_in_the_record(monkeypatch):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-980"),
                   reach={"session_id": "chat", "record_only": True})
    assert core.decide(rec, 1, "approved", "UAPPROVER") == "ok"
    ref = core.next_item(rec)["ref"]
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, apply: apply(rec))
    monkeypatch.setattr(store, "local_all", lambda **kwargs: [rec])
    monkeypatch.setattr(store, "decision_routes", lambda _items: {})
    monkeypatch.setattr(router, "deliver", lambda *args, **kwargs: pytest.fail("The approval stays on the card"))
    assert core.to_deliver([rec], config.hub(), decision_routes={f"{rec['id']}:{ref}": {}}) == ([], [])
    assert store.local_inbox_count("chat") == 0

    worker = object.__new__(listener.Listener)
    worker.me = config.hub()
    assert core.to_deliver([rec], worker.me) == ([[rec["id"], ref]], [])
    worker.deliver_one(rec["id"], ref)
    assert not core.decision_candidates([rec])
    assert rec["decision"]["verdict"] == "approved"


def test_original_asker_inbox_can_take_replies_and_ordinary_decisions(monkeypatch, capsys):
    from types import SimpleNamespace
    from approvals import cli, reach

    original = {"session_id": "original", "machine": "earlier"}
    job = make_rec(dict(SAMPLES["reply"], about="ST-980"), reach=original)
    core.enqueue(job, "decision", "Job decision")
    core.enqueue(job, "feedback", "Outstanding reply to the asker")
    ordinary = make_rec(SAMPLES["reply"], id="AP-0002", reach=original)
    core.enqueue(ordinary, "decision", "Ordinary decision")
    records = {r["id"]: r for r in [job, ordinary]}
    ref = job["outbox"][0]["ref"]
    monkeypatch.setattr(reach, "capture", lambda _agent: original)
    monkeypatch.setattr(store, "waiting_records", lambda: list(records.values()))
    monkeypatch.setattr(store, "update", lambda rid, apply: apply(records[rid]))
    monkeypatch.setattr(store, "decision_routes", lambda items: {
        f"{job['id']}:{ref}": {"machine": "current"} for item in items if item["card"] == job["id"]
    })

    cli.cmd_inbox(SimpleNamespace(agent=None, all=False, peek=False))

    text = capsys.readouterr().out
    assert "Outstanding reply to the asker" in text and "Ordinary decision" in text
    assert "Job decision" not in text
    assert not job["outbox"][0]["delivered_at"] and not job["outbox"][0]["seen_by_agent"]


def test_unavailable_route_keeps_other_lanes_due(monkeypatch):
    settings = config.settings()
    monkeypatch.setattr(config, "settings", lambda: settings)
    source = store.Record("https://fixture.invalid", "fixture")
    monkeypatch.setattr(store, "record", lambda: source)
    monkeypatch.setattr(store, "hub_client", lambda: None)
    monkeypatch.setattr(source, "call", lambda *args, **kwargs: (404, {"error": "no route endpoint"}))

    pending = make_rec(dict(SAMPLES["reply"], about="ST-980"))
    decision = core.enqueue(pending, "decision", "A decision without a current route")
    reviewer = core.enqueue(pending, "review", "For reviewer", to="reviewer")
    deputy = core.enqueue(pending, "deputy", "For deputy", to="deputy")
    other = make_rec(SAMPLES["reply"], id="AP-0002")
    reply = core.enqueue(other, "feedback", "A legacy reply")
    upkeep = make_rec(dict(SAMPLES["reply"], about="upkeep: reports"), id="AP-0003")
    notice = core.enqueue(upkeep, "decision", "An upkeep approval")
    records = [pending, other, upkeep]
    role = {"reach": {"machine": config.machine()}}

    routes = store.decision_routes(core.decision_candidates(records))
    assert routes == {f"{pending['id']}:{decision}": {}}
    due, strays = core.to_deliver(records, config.machine(), role, {None: role}, routes)
    assert due == [[pending["id"], reviewer], [pending["id"], deputy], [other["id"], reply], [upkeep["id"], notice]]
    assert strays == []


def test_row_and_feedback_use_the_original_subject_after_revision(monkeypatch):
    monkeypatch.setattr(core, "tell_reviewer", lambda *_: None)
    monkeypatch.setattr(core, "tell_deputy", lambda *_: None)
    rec = make_rec(dict(SAMPLES["reply"], about="ST-980"))
    rec["versions"].append({"n": 2, "card": dict(SAMPLES["reply"],
                            parts=[{"title": "Recipients"}, {"title": "Schedule"}, {"title": "Details"}])})
    assert core.ask_change(rec, 2, "Keep the existing recipients.", "UAPPROVER", 1) == "ok"
    assert core.answer_part(rec, 2, 2, "chose", "UAPPROVER", choice="Monday") == "ok"
    core.take_replies(rec, [("1.2", "Keep the old title.")], by="UAPPROVER")
    for item, parts, verdict, words in zip(rec["outbox"], ([1], [2], None), ("change", "chose", "change"),
                                           ("Keep the existing recipients.", 'chose "Monday" for row 2',
                                            "Keep the old title."), strict=True):
        assert core.needs_job_route(rec, item)
        assert rec["events"][item["decision_event"]]["version"] == 2
        assert core.decision_candidates([rec]) == [
            {"card": rec["id"], "ref": pending["ref"]} for pending in rec["outbox"] if not pending["delivered_at"]]
        assert core.next_item(rec) == item
        target = dict(signer="Sam", version=2, work="ST-980", verdict=verdict, parts=parts)
        prompt = listener.Listener.job_decision_prompt(rec, item, target)
        assert words in prompt and "You lead ST-980." in prompt and prompt.endswith(f"(ref {item['ref']})")
        item["delivered_at"] = store.iso()
