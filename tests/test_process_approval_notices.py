from datetime import timedelta

import pytest

from approvals import config, core, listener, router, slackapi, store
from samples import SAMPLES
from test_cards_store import make_rec


def test_process_notices_keep_original_refs_and_batch_around_missing_recipients(monkeypatch):
    settings = config.settings()
    monkeypatch.setattr(config, "settings", lambda **_: settings)
    monkeypatch.setattr(config, "hub", lambda: "hub")
    monkeypatch.setattr(store, "hub_client", lambda: None)
    monkeypatch.setattr(store, "reviewer", lambda: None)
    monkeypatch.setattr(store, "deputy", lambda: None)
    monkeypatch.setattr(slackapi, "react", lambda *args, **kwargs: None)
    docs = {}
    for number in range(1, 23):
        rec = make_rec(dict(SAMPLES["reply"], about=f"ST-{number}"), id=f"AP-{number:04}",
                       reach={"machine": "old", "session_id": "old-session"})
        assert core.decide(rec, 1, "approved", "UAPPROVER", words="Existing approval") == "ok"
        docs[rec["id"]] = rec
    first = docs["AP-0001"]["outbox"][0]
    first.update(sent_at=store.iso(), inbox_only=True, waiting_for_agent=True, stray=True,
                 next_try=store.iso(store.now() + timedelta(days=3650)),
                 return_receipt={"machine": "old", "runtime": "claude", "session_id": "old-session"})
    held_docs = {"AP-0021": "unresolved", "AP-0022": "pending-owner"}
    handled = {}
    batches = []

    def project(items):
        routes = {}
        for item in items:
            card = item["card"]
            key = f"{card}:{item['ref']}"
            routes[key] = handled.get(key, {"continuing": True, "process": "PV-7",
                                           "state": held_docs.get(card, "ready")})
            if card == "AP-0021":
                routes[key].pop("process", None)
        return routes

    def keep(items):
        batches.append(items)
        saved = {}
        for key, route in project(items).items():
            assert route["state"] == "ready"
            saved[key] = handled[key] = {**route, "state": "handled"}
        return saved

    def call(method, path, body, **_):
        assert method == "POST" and set(body) == {"items"}
        if path == "/api/cards/decision-routes":
            return 200, {"routes": project(body["items"])}
        assert path == "/api/cards/process-notices"
        return 200, {"routes": keep(body["items"])}

    monkeypatch.setattr(store, "all_records", lambda **_: list(docs.values()))
    source = store.Record("https://fixture.invalid", "fixture")
    monkeypatch.setattr(source, "call", call)
    monkeypatch.setattr(store, "record", lambda: source)
    monkeypatch.setattr(store, "load", docs.__getitem__)
    monkeypatch.setattr(store, "update", lambda rid, fn: fn(docs[rid]))
    monkeypatch.setattr(router, "deliver", lambda *args, **kwargs: pytest.fail("A stopped asker was contacted"))
    worker = object.__new__(listener.Listener)
    worker.me = "hub"
    worker.queue = lambda due: [worker.deliver_one(card, ref) for card, ref in due]
    worker.take_strays = lambda strays: not strays or pytest.fail("A stale route became deliverable")
    worker.show_waiting = lambda *_: None

    worker.deliver_due()
    assert len(batches) == 1 and len(batches[0]) == 20
    assert first["process_route"]["state"] == "handled" and first["job_decision_obsolete_at"]
    assert first["sent_at"] and first["delivered_at"] is None
    pending = [docs[key] for key in held_docs]
    assert core.to_deliver(pending, "old", decision_routes=project(core.decision_candidates(pending))) == ([], [])
    worker.deliver_one("AP-0022", pending[1]["outbox"][0]["ref"])
    assert not pending[1]["outbox"][0].get("job_decision_obsolete_at")

    held_docs.clear()
    for number in range(1, 5):
        rec = docs[f"AP-{number:04}"]
        core.take_replies(rec, [(None, f"Recorded conversation {number}")], by="UAPPROVER")
    worker.deliver_due()
    worker.deliver_due()
    assert [len(batch) for batch in batches] == [20, 6, 0]
    assert len(handled) == 26
    assert all(item.get("job_decision_obsolete_at") for rec in docs.values() for item in rec["outbox"])
    assert all(rec["decision"]["words"] == "Existing approval" for rec in docs.values())


def test_dashboard_voice_comment_keeps_its_original_actor_version_and_words(monkeypatch):
    settings = config.settings()
    monkeypatch.setattr(config, "settings", lambda **_: settings)
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), status="question")
    rec["open_question"] = {"text": "Should we start?"}
    rec["decision"] = None
    rec["versions"].append({"n": 2, "card": rec["versions"][0]["card"]})
    worker = object.__new__(listener.Listener)
    worker.later = lambda _: None
    worker.comment = lambda *args: pytest.fail("A process chat was copied to the original thread")
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    calls = []

    def call(method, path, body, **_):
        calls.append((method, path, body))
        return 200, {"cards": {rec["id"]: {"continuing": True, "state": "pending-owner", "process": "PV-7"}}}

    source = store.Record("https://fixture.invalid", "fixture")
    monkeypatch.setattr(source, "call", call)
    monkeypatch.setattr(store, "record", lambda: source)
    answer = {"card": rec["id"], "version": 1, "what": "comment", "via": "dashboard",
              "slack_user": "UAPPROVER", "words": "Check the details with me", "id": 4321,
              "detail": {"pictures": ["picture.jpg"]}}
    assert worker.carry(answer) is None
    assert worker.carry(answer) is None
    assert calls == [("POST", "/api/cards/decision-routes", {"items": [], "cards": [rec["id"]]})] * 2
    assert rec["status"] == "question" and rec["open_question"] == {"text": "Should we start?"}
    assert rec["decision"] is None and len(rec["outbox"]) == 1
    event = rec["events"][rec["outbox"][0]["decision_event"]]
    assert (event["kind"], event["version"], event["actor"], event["answer"], event["text"], event["pictures"]) == (
        "comment", 1, "UAPPROVER", 4321, "Check the details with me", ["picture.jpg"])


def test_explicit_current_job_route_still_takes_precedence():
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), reach={"machine": "old", "session_id": "old"})
    rec["from"] = {"process": {"id": "PV-7"}}
    ref = core.enqueue(rec, "decision", "Existing approval")
    routes = {f"{rec['id']}:{ref}": {"continuing": True, "machine": "job-host", "provider_session": "job-lead"}}
    assert core.to_deliver([rec], "old") == ([], [])
    assert core.to_deliver([rec], "job-host", decision_routes=routes) == ([[rec["id"], ref]], [])
