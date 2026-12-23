import io
import json
import urllib.request
from datetime import timedelta
from hashlib import sha256

import pytest

from approvals import cli, config, core, listener, router, slackapi, store
from samples import SAMPLES
from test_cards_store import make_rec


def test_process_notice_inbox_capability_keeps_the_old_record_request_body(monkeypatch):
    class Response(io.BytesIO):
        status = 200

    item = {"card": "AP-0001", "ref": "abc123"}

    def only_legacy_body(request, **kwargs):
        assert request.full_url.endswith("/api/pod/cards/process-notices")
        assert json.loads(request.data) == {"items": [item]}
        assert request.get_header("X-approval-seat-inbox") == "1"
        return Response(b'{"routes": {}}')

    monkeypatch.setattr(urllib.request, "urlopen", only_legacy_body)
    assert store.Record("https://fixture.invalid", "fixture").process_notices([item]) == {}


def test_process_notices_keep_original_refs_and_batch_around_missing_recipients(monkeypatch):
    settings = config.settings()
    monkeypatch.setattr(config, "settings", lambda **_: settings)
    monkeypatch.setattr(config, "hub", lambda: "hub")
    monkeypatch.setattr(store, "hub_client", lambda: None)
    monkeypatch.setattr(store, "reviewer", lambda: None)
    monkeypatch.setattr(store, "deputy", lambda target=None: None)
    monkeypatch.setattr(slackapi, "react", lambda *args, **kwargs: None)
    docs = {}
    for number in range(1, 23):
        rec = make_rec(dict(SAMPLES["reply"], about=f"ST-{number}"), id=f"AP-{number:04}",
                       reach={"machine": "old", "session_id": "old-session"})
        if number == 2:
            assert core.record_answer(rec, "approved", "Existing approval", "agent chat") == "ok"
            assert "Existing approval" in rec["outbox"][0]["text"]
        else:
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
            if route["state"] == "pending-owner":
                saved[key] = route
            else:
                assert route["state"] == "ready"
                saved[key] = handled[key] = {**route, "state": "handled"}
        return saved

    def call(method, path, body, **_):
        assert method == "POST"
        if path == "/api/pod/cards/decision-routes":
            assert body["seat_inbox"] is True
            return 200, {"routes": project(body["items"])}
        assert path == "/api/pod/cards/process-notices" and set(body) == {"items"}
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
    assert len(batches) == 1 and len(batches[0]) == 21 and len(handled) == 20
    assert {item["card"] for item in batches[0]} == set(docs) - {"AP-0021"}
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
    assert [len(batch) for batch in batches] == [21, 6, 0]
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
    monkeypatch.setattr(store, "read", lambda _: (rec, 1))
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
    assert calls == [("POST", "/api/pod/cards/decision-routes", {"items": [], "cards": [rec["id"]]})] * 2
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
    assert core.to_deliver([rec], "job-host", decision_routes=routes) == ([[rec["id"], ref]], [])


def test_process_origin_stays_on_ordinary_delivery_when_the_record_omits_process_routing():
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), reach={"machine": "old", "session_id": "old"})
    rec["from"] = {"process": {"id": "PV-7"}}
    ref = core.enqueue(rec, "decision", "Existing approval")
    assert core.decision_candidates([rec]) == [{"card": rec["id"], "ref": ref}]
    assert core.to_deliver([rec], "old", decision_routes={}) == ([[rec["id"], ref]], [])
    assert core.to_deliver([rec], "old", decision_routes={f"{rec['id']}:{ref}": {}}) == ([], [])


@pytest.mark.parametrize("status, kind", [("approved", "decision"), ("pending", "feedback"), ("done", "comment")])
def test_legacy_session_checks_ownership_without_an_approval_subject(status, kind):
    card = dict(SAMPLES["reply"])
    card.pop("about", None)
    rec = make_rec(card, status=status, reach={"machine": "old", "session_id": "old-session"})
    if kind == "decision":
        ref = core.enqueue(rec, kind, "Existing approval")
    else:
        assert core.take_replies(rec, [("1.2", "What happens next?")], by="UAPPROVER") == kind
        ref = rec["outbox"][0]["ref"]

    assert core.decision_candidates([rec]) == [{"card": rec["id"], "ref": ref}]
    assert core.to_deliver([rec], "old", decision_routes={}) == ([[rec["id"], ref]], [])
    key = f"{rec['id']}:{ref}"
    assert core.to_deliver([rec], "old", decision_routes={key: {}}) == ([], [])
    assert core.to_deliver([rec], "old", decision_routes={
        key: {"continuing": True, "state": "ready", "member": "M-7"},
    }) == ([], [])

    rec["reach"]["record_only"] = True
    assert core.decision_candidates([rec]) == []
    assert core.to_deliver([rec], "old", decision_routes={}) == ([], [])


@pytest.mark.parametrize("job_first", [False, True])
def test_job_and_process_receive_the_same_original_reply_independently(monkeypatch, job_first):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), status="approved",
                   reach={"machine": "old", "session_id": "old"})
    core.take_replies(rec, [("1.2", "The original words")], by="UAPPROVER")
    item = rec["outbox"][0]
    card, ref = rec["id"], item["ref"]
    key = f"{card}:{ref}"
    candidate = {"card": card, "ref": ref}
    native = {"machine": "job-host", "provider_session": "job-lead", "work": "ST-8", "signer": "Sam", "version": 1}
    process = {"continuing": True, "process": "PV-8", "state": "ready"}
    monkeypatch.setattr(store, "all_records", lambda **_: [rec])
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    monkeypatch.setattr(store, "reviewer", lambda: None)
    monkeypatch.setattr(store, "deputy", lambda target=None: None)
    monkeypatch.setattr(slackapi, "react", lambda *args, **kwargs: None)
    monkeypatch.setattr(store, "decision_routes", lambda items, **kw: {
        key: {**native, "process_notice": process}
    } if items else {})
    process_copies = []

    def keep(items):
        if not items:
            return {}
        process_copies.extend(items)
        process["state"] = "handled"
        return {key: process}

    monkeypatch.setattr(store, "submit_process_notices", keep)
    job_copies = []

    def job_sender(target):
        assert target == native

        def send(text, still_current):
            if job_first:
                process["state"] = "pending-owner"
            assert still_current()
            job_copies.append(text)
            return True

        return send

    monkeypatch.setattr(router, "job_decision_sender", job_sender)
    monkeypatch.setattr(router, "deliver", lambda *args, **kwargs: pytest.fail("An obsolete asker received a reply"))
    hub = object.__new__(listener.Listener)
    hub.me = "hub"
    hub.queue = lambda due: not due or pytest.fail("The hub tried to send the job's separate notice")
    hub.take_strays = lambda strays: not strays or pytest.fail("A stale route became deliverable")
    hub.show_waiting = lambda *_: None
    worker = object.__new__(listener.Listener)
    worker.me = "job-host"

    if job_first:
        worker.deliver_one(card, ref)
        assert item["delivered_at"] and core.decision_candidates([rec]) == [candidate]
        process["state"] = "ready"
    hub.deliver_due()
    assert process_copies == [candidate] and item["process_route"]["state"] == "received"
    assert not item.get("job_decision_obsolete_at")
    if not job_first:
        assert core.to_deliver([rec], "job-host", decision_routes=store.decision_routes([candidate])) == ([[card, ref]], [])
        worker.deliver_one(card, ref)

    hub.deliver_due()
    worker.deliver_one(card, ref)
    assert len(job_copies) == 1 and "The original words" in job_copies[0]
    # The process has the comment and has not answered it, so the hub keeps asking the record without sending again.
    assert process_copies == [candidate] and core.decision_candidates([rec]) == [candidate]


def routed_comment(rec, receipt, via):
    token = core.VIA.set(via)
    try:
        core.take_replies(rec, [("1.2" if via == "slack" else None, f"Question {receipt}")],
                          by="UAPPROVER", comment_version=1 if via == "dashboard" else None)
    finally:
        core.VIA.reset(token)
    item = rec["outbox"][-1]
    candidate = {"card": rec["id"], "ref": item["ref"]}
    route = {**candidate, "continuing": True, "receipt": receipt, "member": "M-7", "state": "handled"}
    listener.Listener.keep_process_receipts([candidate], {f"{rec['id']}:{item['ref']}": route})
    assert item["process_route"]["state"] == "received"
    return item


def route_reply_to_record(monkeypatch, *, slack=False):
    settings = config.settings()
    monkeypatch.setattr(config, "settings", lambda **_: settings)
    monkeypatch.setattr(store, "record", lambda: object())
    monkeypatch.setattr(cli, "_approval_asker", lambda *, reply, **_: {
        "member": "M-7", "agent": "Delivery lead", "actor": "delivery-lead",
        "reply": {"card": reply[0], "line": reply[1], "version": 1},
        "slack": {"channel": "CTEST", "thread_ts": "1.1", "message_ts": "1.2"} if slack else None,
    })


@pytest.mark.parametrize("via", ["dashboard", "slack"])
def test_exact_route_is_settled_only_by_its_posted_reply(monkeypatch, capsys, via):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), thread_ts="1.1")
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    first = routed_comment(rec, 41, via)
    second = routed_comment(rec, 42, via)
    route_reply_to_record(monkeypatch)
    unrelated = {"ref": "unrelated", "kind": "decision", "sent_at": store.iso(), "acked_at": None}
    rec["outbox"].append(unrelated)
    posts = []
    author = {"member": "M-8", "agent": "Delivery lead", "actor": "delivery-lead"}

    def sign(*, terminal, reply):
        assert terminal and reply == (rec["id"], 41)
        return author

    monkeypatch.setattr(cli, "_approval_asker", sign)

    def post(blocks, text, **kwargs):
        assert kwargs["verify_thread"]
        posts.append((text, kwargs["channel_id"], kwargs["thread_ts"]))
        return "2.1"

    monkeypatch.setattr(slackapi, "post", post)
    command = ["answer", rec["id"], "--receipt", "41", "--", "The checklist is ready."]
    before = list(rec["events"])
    with pytest.raises(SystemExit):
        cli.main(command)
    assert rec["events"] == before and first["process_route"]["state"] == "received" and not posts

    # The named recipient may have changed after the hub kept its receipt.
    author["reply"] = {"card": rec["id"], "line": 41, "version": 1}
    if via == "dashboard":
        del author["actor"]  # Signed chats have a member and no terminal handle.
        author["slack"] = None
    else:
        author["slack"] = {"team": "TOTHER", "channel": "COTHER", "thread_ts": "4.1", "message_ts": "4.2"}
    rec["versions"].append({**rec["versions"][0], "n": 2})
    cli.main(command)
    cli.main(command)
    success = f"Approval reply posted: {rec['id']} receipt 41\n"
    assert capsys.readouterr().out == success * 2
    assert len(rec["events"]) == len(before) + 1
    answer = rec["events"][-1]
    assert (answer["kind"], answer["receipt"], answer["text"], answer["member"], answer["version"]) == (
        "answered", 41, "The checklist is ready.", "M-8", 1
    )
    assert answer.get("actor") == ("delivery-lead" if via == "slack" else None)
    assert answer["ts"] == ("2.1" if via == "slack" else None)
    assert posts == ([("Delivery lead: The checklist is ready.", "COTHER", "4.1")] if via == "slack" else [])
    assert answer.get("slack") == author["slack"]
    assert first["process_route"]["state"] == "handled" and second["process_route"]["state"] == "received"
    assert first["process_route"]["member"] == second["process_route"]["member"] == "M-7"
    assert unrelated["acked_at"] is None


def test_same_words_signed_by_two_members_have_separate_slack_receipts(monkeypatch):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), thread_ts="1.1")
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    routed_comment(rec, 41, "slack")
    route_reply_to_record(monkeypatch)
    author = {"member": "M-7", "agent": "Delivery lead", "reply": {"card": rec["id"], "line": 41, "version": 1},
              "slack": {"channel": "CTEST", "thread_ts": "1.1", "message_ts": "1.2"}}
    monkeypatch.setattr(cli, "_approval_asker", lambda **_: author)
    posts = []
    monkeypatch.setattr(slackapi, "post", lambda _blocks, text, **_: posts.append(text) or f"2.{len(posts)}")

    def fail_write(*_):
        raise store.StoreError("Card write failed.")

    monkeypatch.setattr(store, "update", fail_write)
    cmd = ["answer", rec["id"], "--receipt", "41", "--", "Ready."]
    with pytest.raises(SystemExit):
        cli.main(cmd)

    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    author.update(member="M-8", agent="Second signer")
    cli.main(cmd)
    author.update(member="M-7", agent="Delivery lead")
    cli.main(cmd)
    assert posts == ["Delivery lead: Ready.", "Second signer: Ready."]
    assert [(e["member"], e["ts"]) for e in rec["events"] if e.get("receipt") == 41] == [("M-8", "2.2"), ("M-7", "2.1")]


@pytest.mark.parametrize("address", ["signed null", "legacy public", "legacy private", "legacy missing"])
def test_slack_copy_requires_a_known_original_thread(monkeypatch, address):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), thread_ts="1.1")
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    item = routed_comment(rec, 41, "slack")
    if address == "legacy private":
        rec["events"][item["decision_event"]]["copy_ts"] = "3.1"
    route_reply_to_record(monkeypatch)
    author = {"member": "M-7", "agent": "Delivery lead", "reply": {"card": rec["id"], "line": 41, "version": 1}}
    if address == "signed null":
        author["slack"] = None
    monkeypatch.setattr(cli, "_approval_asker", lambda **_: author)
    reads, posts = [], []

    def read(thread, ts, channel):
        reads.append((thread, ts, channel))
        if address == "legacy public":
            return {"text": "Question 41"}

    monkeypatch.setattr(slackapi, "thread_reply", read)
    monkeypatch.setattr(slackapi, "post", lambda *_args, **kw: posts.append(kw) or "2.1")
    cli.main(["answer", rec["id"], "--receipt", "41", "--", "Ready."])
    expected_read = address in ("legacy public", "legacy missing")
    assert reads == ([("1.1", "1.2", "CTEST")] if expected_read else [])
    assert bool(posts) == (address == "legacy public")
    assert rec["events"][-1]["text"] == "Ready."
    assert rec["events"][-1]["ts"] == ("2.1" if posts else None)


@pytest.mark.parametrize("earlier", ["confirmed", "absent", "different byline", "different thread"])
def test_older_slack_post_receipt_is_reconciled_without_a_repost(monkeypatch, earlier):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), thread_ts="1.1")
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    routed_comment(rec, 41, "slack")
    route_reply_to_record(monkeypatch, slack=True)
    text = "Ready."
    key = f"reply:{rec['id']}:41:{sha256(text.encode()).hexdigest()}"
    store.keep_comment_post(key, "2.1")

    class Slack:
        def conversations_replies(self, *, channel, ts, oldest, latest, inclusive):
            assert (channel, ts, oldest, latest, inclusive) == ("CTEST", "1.1", "2.1", "2.1", True)
            if earlier == "absent":
                return {"messages": []}
            byline = "Another agent" if earlier == "different byline" else "Delivery lead"
            thread = "3.1" if earlier == "different thread" else "1.1"
            return {"messages": [{"ts": "2.1", "thread_ts": thread, "text": f"{byline}: {text}"}]}

    monkeypatch.setattr(slackapi, "client", Slack)
    monkeypatch.setattr(slackapi, "post", lambda *_args, **_kw: pytest.fail("Repeated the earlier Slack post"))
    cli.main(["answer", rec["id"], "--receipt", "41", "--", text])
    assert rec["events"][-1]["text"] == text
    assert rec["events"][-1]["ts"] == ("2.1" if earlier == "confirmed" else None)
    assert store.comment_post(key) == (None if earlier == "confirmed" else "2.1")


def test_a_received_comment_is_looked_up_until_the_record_says_it_was_answered(monkeypatch):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), thread_ts="1.1")
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    item = routed_comment(rec, 41, "dashboard")
    candidate = {"card": rec["id"], "ref": item["ref"]}
    key = f"{rec['id']}:{item['ref']}"
    assert item["job_decision_obsolete_at"] and core.decision_candidates([rec]) == [candidate]
    waiting = {key: 41}
    # Until the record reports the answer, asking again writes nothing to the card.
    monkeypatch.setattr(store, "update", lambda *_: pytest.fail("Wrote a card that had not changed"))
    listener.Listener.keep_process_receipts([candidate], {key: dict(item["process_route"])}, waiting)
    other = {**item["process_route"], "state": "handled", "receipt": 42, "answered_at": store.iso()}
    listener.Listener.keep_process_receipts([candidate], {key: other}, waiting)
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    route = {**item["process_route"], "state": "handled", "answered_at": store.iso()}
    before = list(rec["events"])
    listener.Listener.keep_process_receipts([candidate], {key: route}, waiting)
    assert item["process_route"] == route and not core.decision_candidates([rec])
    assert rec["events"] == before
    assert core.to_deliver([rec], "hub", decision_routes={key: route}) == ([], [])


@pytest.mark.parametrize("work, via", [("POD-3", "dashboard"), ("PV-7", "slack")])
def test_pd_say_reply_keeps_one_card_event_with_its_receipt(monkeypatch, work, via):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), asker="M-7")
    with monkeypatch.context() as setup:
        setup.setattr(store, "update", lambda _, fn: fn(rec))
        item = routed_comment(rec, 41, via)
    ref = item["ref"]
    candidate = {"card": rec["id"], "ref": ref}
    key = f"{rec['id']}:{ref}"
    item["process_route"].update(work=work, version=1)
    if work == "PV-7":
        item["process_route"]["process"] = work
    rec["versions"].append({**rec["versions"][0], "n": 2})
    store.save(rec)

    notice = dict(item["process_route"])
    monkeypatch.setattr(store, "decision_routes", lambda items, **kw: {key: notice} if items else {})
    monkeypatch.setattr(store, "submit_process_notices", lambda items: {})
    monkeypatch.setattr(slackapi, "post", lambda *a, **kw: pytest.fail("The reply was posted to Slack again"))
    worker = listener.Listener()
    worker.queue = lambda due: not due or pytest.fail("Queued another delivery")
    worker.deliver_due()
    assert store.load(rec["id"])["events"] == rec["events"]
    assert store.load(rec["id"])["outbox"][-1]["process_route"]["state"] == "received"

    at = (store.now() - timedelta(minutes=1)).isoformat()
    notice.update(state="handled", answered_at=at,
                  pd_reply={"line": 73, "member": "M-8", "text": "The staging build is ready.", "at": at})
    with monkeypatch.context() as failed:
        def write_unavailable(_):
            raise store.StoreError("The card write failed")
        failed.setattr(store, "_write", write_unavailable)
        with pytest.raises(store.StoreError, match="The card write failed"):
            worker.deliver_due()
    assert store.load(rec["id"])["outbox"][-1]["process_route"]["state"] == "received"

    worker.deliver_due()
    listener.Listener.keep_process_receipts([candidate], {key: notice}, {key: 41})
    saved = store.load(rec["id"])
    assert saved["events"] == [*rec["events"], {
        "kind": "answered", "at": at, "text": "The staging build is ready.", "ts": None,
        "receipt": 41, "pd_line": 73, "member": "M-8", "version": 1,
    }]
    assert saved["outbox"][-1]["process_route"] == {k: v for k, v in notice.items() if k != "pd_reply"}
    assert not core.decision_candidates([saved])


@pytest.mark.parametrize("already_handled", [False, True])
def test_pd_say_reply_can_precede_the_first_receipt_poll_but_does_not_backfill(monkeypatch, already_handled):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"))
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    item = routed_comment(rec, 41, "dashboard")
    saved = item["process_route"]
    if already_handled:
        saved["state"] = "handled"
    else:
        item.pop("process_route")
    before = list(rec["events"])
    at = store.iso()
    candidate = {"card": rec["id"], "ref": item["ref"]}
    notice = {**saved, "state": "handled", "answered_at": at,
              "pd_reply": {"line": 73, "member": "M-7", "text": "Ready.", "at": at}}
    listener.Listener.keep_process_receipts([candidate], {f"{rec['id']}:{item['ref']}": notice})
    assert rec["events"][:len(before)] == before
    assert [event.get("pd_line") for event in rec["events"][len(before):]] == ([] if already_handled else [73])


def test_a_comment_nobody_answered_in_two_weeks_stops_being_looked_up(monkeypatch):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), thread_ts="1.1")
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    item = routed_comment(rec, 41, "dashboard")
    item["created"] = store.iso(store.now() - timedelta(days=core.STRAY_DAYS, minutes=1))
    assert not core.decision_candidates([rec])


def test_delivered_comment_with_only_a_process_route_remains_in_the_delivery_index(monkeypatch):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"),
                   reach={"machine": "old", "session_id": "old-session"})
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    item = routed_comment(rec, 41, "dashboard")
    item["delivered_at"] = store.iso()
    assert not item.get("process_notice_pending") and not item.get("job_decision_target")
    snapshot = [rec]
    assert store.delivery_records(snapshot) == [rec]
    assert core.decision_candidates(store.delivery_records(snapshot)) == [{"card": rec["id"], "ref": item["ref"]}]


def test_native_answer_marks_the_routed_comment_and_retires_its_hub_warning(monkeypatch):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), thread_ts="1.1")
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    item = routed_comment(rec, 41, "dashboard")
    item["delivered_at"] = store.iso(store.now() - timedelta(days=1))
    candidate = {"card": rec["id"], "ref": item["ref"]}
    route = {**item["process_route"], "state": "handled", "answered_at": store.iso()}
    listener.Listener.keep_process_receipts([candidate], {f"{rec['id']}:{item['ref']}": route})
    assert item["process_route"] == route
    worker = object.__new__(listener.Listener)
    monkeypatch.setattr(slackapi, "note", lambda *_args, **_kw: pytest.fail("Warned the former route"))
    worker.warn_unacknowledged(rec)
    assert not item.get("ack_warned")


def test_slack_must_confirm_the_reply_before_the_route_is_handled(monkeypatch, capsys):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), thread_ts="1.1")
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    item = routed_comment(rec, 41, "slack")
    route_reply_to_record(monkeypatch, slack=True)
    monkeypatch.setattr(slackapi, "post", lambda *args, **kwargs: None)

    with pytest.raises(SystemExit):
        cli.main(["answer", rec["id"], "--receipt", "41", "--", "The checklist is ready."])
    out = capsys.readouterr()
    assert not out.out and "Slack did not confirm the reply" in out.err
    assert rec["events"][-1]["kind"] in core.REPLIES
    assert item["process_route"]["state"] == "received"


@pytest.mark.parametrize("thread_exists", [False, True])
def test_a_top_level_slack_post_cannot_answer_a_thread_receipt(monkeypatch, capsys, thread_exists):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), thread_ts="1.1")
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    item = routed_comment(rec, 41, "slack")
    route_reply_to_record(monkeypatch, slack=True)
    posts = []

    class Slack:
        def conversations_replies(self, **_):
            return {"messages": [{"ts": "1.1"}] if thread_exists else []}

        def chat_postMessage(self, **kw):
            posts.append(kw)
            return {"ts": "2.1", "message": {"ts": "2.1"}}

    monkeypatch.setattr(slackapi, "client", Slack)
    with pytest.raises(SystemExit):
        cli.main(["answer", rec["id"], "--receipt", "41", "--", "The checklist is ready."])
    out = capsys.readouterr()
    assert not out.out and "Slack" in out.err and "thread" in out.err
    assert len(posts) == int(thread_exists)
    assert item["process_route"]["state"] == "received"
    assert rec["events"][-1]["kind"] in core.REPLIES


def test_retry_after_card_write_fails_records_the_same_slack_reply(monkeypatch, capsys):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"), thread_ts="1.1")
    monkeypatch.setattr(store, "load", lambda _: rec)

    def update(_, fn):
        return fn(rec)

    monkeypatch.setattr(store, "update", update)
    item = routed_comment(rec, 41, "slack")
    route_reply_to_record(monkeypatch, slack=True)
    posts = []

    def post(_blocks, text, **_):
        posts.append(text)
        return "2.1"

    def unavailable(*_):
        raise store.StoreError("The approval card could not be written.")

    monkeypatch.setattr(slackapi, "post", post)
    monkeypatch.setattr(store, "update", unavailable)
    cmd = ["answer", rec["id"], "--receipt", "41", "--", "The checklist is ready."]
    with pytest.raises(SystemExit):
        cli.main(cmd)
    assert "could not be written" in capsys.readouterr().err
    assert item["process_route"]["state"] == "received"
    assert rec["events"][-1]["kind"] in core.REPLIES

    monkeypatch.setattr(store, "update", update)
    cli.main(cmd)
    assert capsys.readouterr().out == f"Approval reply posted: {rec['id']} receipt 41\n"
    assert posts == ["Delivery lead: The checklist is ready."]
    assert rec["events"][-1]["kind"] == "answered" and rec["events"][-1]["ts"] == "2.1"
    assert item["process_route"]["state"] == "handled"


def test_a_file_only_card_cannot_confirm_a_reply_to_a_pod_base_receipt(monkeypatch, capsys):
    rec = make_rec(dict(SAMPLES["reply"], about="ST-8"))
    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, fn: fn(rec))
    item = routed_comment(rec, 41, "dashboard")
    monkeypatch.setattr(store, "update", lambda *_: pytest.fail("A local card was changed"))

    with pytest.raises(SystemExit):
        cli.main(["answer", rec["id"], "--receipt", "41", "--", "The checklist is ready."])
    out = capsys.readouterr()
    assert not out.out and "needs the shared approval card record" in out.err
    assert item["process_route"]["state"] == "received"
