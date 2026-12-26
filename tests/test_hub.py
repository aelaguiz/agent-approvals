"""One machine holds the records; the others reach them over HTTP and deliver to their own sessions.

Each test runs a real hub on localhost and calls it as another machine would: this process says it is the
machine "laptop", the settings name "hubbox" as the hub, and the hub's handlers write the files of the test's
own folder.
"""
import io
import json
import threading
from datetime import timedelta
from contextlib import redirect_stdout
from types import SimpleNamespace

import pytest

from approvals import cli, config, core, hub, listener, reach, router, slackapi, store, transcripts
from samples import SAMPLES
from test_cards_store import make_rec


@pytest.fixture
def hubbox(tmp_home, monkeypatch):
    srv = hub.serve(port=0)
    port = srv.server_address[1]
    s = json.loads(config.CONFIG.read_text())
    s.update(hub="hubbox", hub_url=f"http://127.0.0.1:{port}")
    config.CONFIG.write_text(json.dumps(s))
    monkeypatch.setenv("APPROVALS_MACHINE", "laptop")
    in_hub = threading.local()
    orig_handle = hub.Handler._handle
    orig_machine = config.machine

    def handle_as_hub(self, method):
        in_hub.active = True
        try:
            return orig_handle(self, method)
        finally:
            in_hub.active = False

    monkeypatch.setattr(hub.Handler, "_handle", handle_as_hub)
    monkeypatch.setattr(config, "machine", lambda: "hubbox" if getattr(in_hub, "active", False) else orig_machine())
    yield srv
    srv.shutdown()
    srv.server_close()


def as_hub(monkeypatch):
    monkeypatch.setenv("APPROVALS_MACHINE", "hubbox")


def card_rec(machine=None, **kw):
    rec = make_rec(SAMPLES["money"], **kw)
    rec.pop("id")
    rec["reach"] = {"runtime": "claude", "session_id": f"sid-{machine}", "agent": "Tester"}
    if machine:
        rec["reach"]["machine"] = machine
    core.enqueue(rec, "decision", "approved", react_ts="1.1")
    return store.create(rec)


def test_machine_polls_share_swept_routes_but_delivery_checks_the_exact_ref(hubbox, monkeypatch):
    worker = listener.Listener()
    hubbox.due_routes = worker.due_routes
    worker.queue = worker.take_strays = lambda _: None
    worker.show_waiting = lambda *_: None
    records = []
    lookups = []
    process = {"continuing": True, "state": "pending-owner"}
    job = {"machine": "laptop", "work": "W-1"}

    def approved(card):
        rec = make_rec(dict(SAMPLES["reply"], about="ST-1"), id=card,
                       reach={"machine": "laptop", "session_id": "old"})
        assert core.decide(rec, 1, "approved", "UAPPROVER") == "ok"
        records.append(rec)
        return {"card": card, "ref": rec["outbox"][0]["ref"]}

    def project(items, *, from_record=False):
        lookups.append(items)
        return {f"{item['card']}:{item['ref']}": process if item == first else job for item in items}

    first, second = approved("AP-0001"), approved("AP-0002")
    monkeypatch.setattr(store, "local_all", lambda **_: records)
    monkeypatch.setattr(store, "all_records", lambda **_: records)
    monkeypatch.setattr(store, "decision_routes", project)
    monkeypatch.setattr(store, "submit_process_notices", lambda _: {})
    client = hub.Client()
    assert client.due("laptop") == ([], [])
    worker.deliver_due()
    assert client.due("laptop") == ([[second["card"], second["ref"]]], [])
    assert client.due("desktop") == ([], [])
    third = approved("AP-0003")
    assert client.due("laptop") == ([[second["card"], second["ref"]]], [])
    assert lookups == [[first, second]]
    assert client.decision_routes([third]) == {f"{third['card']}:{third['ref']}": job}
    assert lookups == [[first, second], [third]]


def test_shared_delivery_index_rechecks_time_without_a_new_snapshot(hubbox, monkeypatch):
    now = store.now()
    current = [now]
    monkeypatch.setattr(store, "now", lambda: current[0])
    rec = make_rec(SAMPLES["money"], reach={"machine": "laptop", "session_id": "asker"})
    first = core.enqueue(rec, "decision", "An answer")
    deputy_ref = core.enqueue(rec, "posted", "Deputy notice", to="deputy")
    for item in rec["outbox"]:
        item["next_try"] = store.iso(now + timedelta(seconds=4))
    historical = make_rec(SAMPLES["money"], id="AP-0002")
    core.enqueue(historical, "decision", "Previously received")
    historical["outbox"][0]["delivered_at"] = store.iso(now)
    snapshot = [rec, historical]
    monkeypatch.setattr(store, "local_all", lambda **kw: snapshot)
    monkeypatch.setattr(store, "local_deputy", lambda target=None: {"reach": {"machine": "laptop", "session_id": "deputy"}})
    client = hub.Client()
    assert client.due("laptop") == ([], [])
    current[0] += timedelta(seconds=5)
    assert client.due("laptop") == ([[rec["id"], first], [rec["id"], deputy_ref]], [])
    assert store.delivery_records(snapshot) == [rec]


def test_records_made_on_another_machine_are_kept_on_the_hub(hubbox):
    rec = store.create(make_rec(SAMPLES["money"]) | {"id": None})
    assert rec["id"] == "AP-0001"
    assert (config.REQUESTS / "AP-0001.json").exists()      # the hub's file
    assert store.load("AP-0001")["title"] == rec["title"]
    assert [r["id"] for r in store.all_records()] == ["AP-0001"]
    store.delete("AP-0001")
    assert store.all_records() == []
    with pytest.raises(FileNotFoundError):
        store.load("AP-0001")


def test_single_card_read_has_one_upstream_attempt_under_the_client_timeout(hubbox, monkeypatch):
    record = store.Record("https://pod-base.invalid", "test-hub-token")
    monkeypatch.setattr(store, "record", lambda: record)
    open_url = store.urllib.request.urlopen
    upstream_attempts = []
    monkeypatch.setattr(store, "RECORD_CONNECT_DELAYS", (0,))

    def urlopen(request, *, timeout):
        if request.host != "pod-base.invalid":
            return open_url(request, timeout=timeout)
        upstream_attempts.append((request.method, request.selector, timeout))
        raise TimeoutError("read timed out")

    monkeypatch.setattr(store.urllib.request, "urlopen", urlopen)
    with pytest.raises(store.StoreError, match="read timed out"):
        hub.Client().read("AP-0001")
    assert upstream_attempts == [("GET", "/api/pod/cards/AP-0001", hub.RECORD_READ_TIMEOUT)]
    assert hub.RECORD_READ_TIMEOUT < hub.TIMEOUT


def test_chat_asker_proof_crosses_the_hub_and_record_write_only(hubbox, monkeypatch):
    record = store.Record("https://pod-base.invalid", "test-hub-token")
    monkeypatch.setattr(store, "record", lambda: record)
    monkeypatch.setattr(config, "settings", lambda: {"id_prefix": "AP"})
    requests = []
    writes = []
    old_urlopen = store.urllib.request.urlopen
    saved = make_rec(SAMPLES["money"]) | {"id": "AP-0001", "thread_ts": None, "reach": {"record_only": True}}
    owner = {"name": "Feature lead"}
    next_owner = {"name": "Process owner", "by": "Technical lead"}

    class Reply(io.BytesIO):
        status = 200

    def urlopen(request, **kwargs):
        if request.host != "pod-base.invalid":
            return old_urlopen(request, **kwargs)
        proof = {name.lower(): value for name, value in request.header_items()}.get(store.ASKER_HEADER.lower())
        requests.append((request.method, request.selector, proof))
        if request.data:
            writes.append(json.loads(request.data)["record"])
        reply = {"record": saved, "rev": 1, "owner": owner, "sender_evidence": {"1": {"role": "Old role"}}}
        if request.method == "PUT":
            reply = {"rev": 2, "owner": next_owner if proof else None}
        return Reply(json.dumps(reply).encode())

    monkeypatch.setattr(store.urllib.request, "urlopen", urlopen)
    client = hub.Client()
    with store.approval_asker("short-lived-proof"):
        assert client.create(make_rec(SAMPLES["money"])) == dict(saved, owner=owner)
        rec, rev = client.read(saved["id"])
        assert (rec, rev) == (dict(saved, owner=owner), 1)
        assert client.put(rec, rev)
        assert rec["owner"] == next_owner
        assert "Owner *Feature lead*" in json.dumps(writes[-1]["versions"][0]["views"]["see"])
    assert client.put(rec, 2)
    assert rec["owner"] is None
    assert all("owner" not in doc and "sender_evidence" not in doc for doc in writes)
    assert requests == [
        ("POST", "/api/pod/cards", "short-lived-proof"),
        ("GET", "/api/pod/cards/AP-0001", None),
        ("PUT", "/api/pod/cards/AP-0001", "short-lived-proof"),
        ("PUT", "/api/pod/cards/AP-0001", None),
    ]

    monkeypatch.setattr(cli, "_approval_asker", lambda *, terminal: {
        "member": "M-44", "actor": "feature-lead", "proof": "withdrawal-terminal-proof",
    })
    monkeypatch.setattr(config, "card_target", lambda _: {})
    monkeypatch.setattr(core, "tell_deputy", lambda *_: None)
    monkeypatch.setattr(core, "refresh_and_clear", lambda _: None)
    cli.main(["withdraw", saved["id"], "The request is obsolete."])

    assert requests[-1] == ("PUT", "/api/pod/cards/AP-0001", "withdrawal-terminal-proof")
    assert writes[-1]["status"] == "withdrawn"
    assert writes[-1]["events"][-1]["kind"] == "withdrawn"
    assert store.ASKER_PROOF.get() is None


def test_chat_answers_stay_on_the_card_while_reviewer_still_gets_messages():
    rec = make_rec(SAMPLES["money"])
    rec["reach"] = {"record_only": True, "session_id": "chat"}
    core.enqueue(rec, "decision", "The card was approved.")
    core.enqueue(rec, "review", "The card was approved.", to="reviewer")
    assert [item["to"] for item in rec["outbox"]] == ["reviewer"]


def test_two_machines_changing_one_record_both_land(hubbox):
    rid = store.create(make_rec(SAMPLES["money"]))["id"]
    calls = []

    def mine(rec):
        calls.append(1)
        if len(calls) == 1:   # another machine writes in between this one's read and its write
            store.update(rid, lambda r: r.__setitem__("title", "changed elsewhere"))
        rec["status"] = "approved"
        return "ok"
    assert store.update(rid, mine) == "ok"
    saved = store.load(rid)
    assert len(calls) == 2 and saved["title"] == "changed elsewhere" and saved["status"] == "approved"


def test_a_machine_without_the_bot_token_is_refused(hubbox, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-someone-else")
    with pytest.raises(store.StoreError, match="refused"):
        store.all_records()


def test_a_hub_that_is_down_says_so(hubbox):
    s = json.loads(config.CONFIG.read_text())
    s["hub_url"] = "http://127.0.0.1:9"
    config.CONFIG.write_text(json.dumps(s))
    with pytest.raises(store.StoreError, match="isn't answering"):
        store.load("AP-0001")


def test_each_machine_is_given_only_its_own_sessions_answers(hubbox):
    a = card_rec("laptop")["id"]
    b = card_rec("hubbox")["id"]
    c = card_rec(None)["id"]      # a card from before machines had names: the hub's
    client = store.hub_client()
    assert [x[0] for x in client.due("laptop")[0]] == [a]
    assert sorted(x[0] for x in client.due("hubbox")[0]) == sorted([b, c])
    assert client.due("elsewhere") == ([], [])


def test_confirm_decision_route_through_the_same_delivery_endpoint(hubbox, monkeypatch):
    client = store.hub_client()
    as_hub(monkeypatch)
    rec = make_rec(dict(SAMPLES["reply"], about="ST-980"), reach={"machine": "previous"})
    ref = core.enqueue(rec, "decision", "Use this scope")
    candidates = [{"card": rec["id"], "ref": ref}]
    routes = {f"{rec['id']}:{ref}": {"machine": "current", "provider_session": "leader"}}
    monkeypatch.setattr(store, "local_all", lambda **kw: [rec])
    monkeypatch.setattr(store, "decision_routes", lambda items, **_: routes if items == candidates else {})
    assert client.due("previous") == ([], [])
    assert client.due("current") == ([[rec["id"], ref]], [])
    assert client.call("POST", "/due", {"items": candidates}) == (200, {"routes": routes})
    assert client.decision_routes(candidates) == routes
    client.token = "not-the-hub-token"
    with pytest.raises(store.StoreError, match="401"):
        client.decision_routes(candidates)


def test_dispatch_leaves_a_registered_seat_notice_for_the_records_delivery_queue(monkeypatch):
    record = store.Record("http://127.0.0.1", "test")
    rec = make_rec(SAMPLES["reply"], reach={"session_id": "old", "machine": "old-host"}, asker="M-3")
    ref = core.enqueue(rec, "decision", "An answer that stays in the approvals inbox.")
    candidates = [{"card": rec["id"], "ref": ref}]
    routes = {f"{rec['id']}:{ref}": {"registered_asker": True, "member": "M-3", "seat": "area-finance"}}
    payloads = []

    def request(method, path, body, **kwargs):
        assert (method, path) == ("POST", "/api/pod/cards/decision-routes")
        payloads.append(body)
        return 200, {"routes": routes}

    monkeypatch.setattr(record, "call", request)
    monkeypatch.setattr(config, "settings", lambda: {"hub": "hubbox"})
    monkeypatch.setattr(store, "record", lambda: record)
    monkeypatch.setattr(store, "hub_client", lambda: None)
    monkeypatch.setattr(store, "all_records", lambda **kw: [rec])
    monkeypatch.setattr(store, "submit_process_notices", lambda items: {})
    worker = listener.Listener()

    assert store.decision_routes(candidates) == routes
    worker.deliver_due()
    assert payloads == [
        {"items": candidates, "seat_inbox": True},
        {"items": candidates, "seat_inbox": True},
    ]
    assert worker.due_routes([rec]) == routes
    assert worker.deliveries.empty()
    assert not rec["outbox"][0].get("sent_at")


def test_the_reviewer_is_kept_on_the_hub_and_hears_on_its_own_machine(hubbox):
    """The CFO reviews from the laptop; a money card asked from the hub machine is answered to its asker there."""
    store.set_reviewer({"types": ["money"], "reach": {"runtime": "claude", "session_id": "sid-cfo", "machine": "laptop"}})
    assert config.REVIEWER.exists() and store.reviewer()["reach"]["session_id"] == "sid-cfo"
    rid = card_rec("hubbox")["id"]
    store.update(rid, lambda r: core.decide(r, 1, "approved", by="UAPPROVER"))
    review = store.load(rid)["outbox"][-1]
    client = store.hub_client()
    assert review["to"] == "reviewer" and client.due("laptop")[0] == [[rid, review["ref"]]]
    assert client.call("GET", "/due?machine=laptop") == (200, {"due": [], "strays": []})
    assert [x[1] for x in client.due("hubbox")[0]] == [store.load(rid)["outbox"][0]["ref"]]


def test_on_one_machine_every_card_is_its_own_whatever_name_the_mac_gave(monkeypatch):
    """Without a hub there is one machine, and a Mac's own name follows its network."""
    monkeypatch.setenv("APPROVALS_MACHINE", "Sams-Laptop")
    rid = card_rec("Mac")["id"]
    assert core.to_deliver(store.all_records(), config.machine())[0] == [[rid, store.load(rid)["outbox"][0]["ref"]]]


def test_a_card_names_the_machine_it_was_asked_from(monkeypatch):
    monkeypatch.setenv("APPROVALS_MACHINE", "laptop")
    assert reach.capture()["machine"] == "laptop"


def test_off_the_hub_the_service_delivers_to_its_own_sessions(hubbox, monkeypatch):
    rid = card_rec("laptop")["id"]
    sent, reacted = [], []
    monkeypatch.setattr(router, "deliver", lambda r, text, ref, request_id=None, **kw: sent.append((r["session_id"], ref))
                        or router.Result("delivered", "seen in the transcript"))
    monkeypatch.setattr(slackapi, "react", lambda ts, name: reacted.append(name))
    L = listener.Listener()
    L.fetch()
    L.deliver_one(*L.deliveries.get_nowait())
    assert sent == [("sid-laptop", store.load(rid)["outbox"][0]["ref"])]
    assert store.load(rid)["outbox"][0]["delivered_at"] and reacted == ["incoming_envelope"]
    L.in_flight.clear()
    L.fetch()
    assert L.deliveries.empty()      # delivered once


def test_an_answer_whose_session_moved_is_delivered_where_the_session_is(hubbox, monkeypatch):
    """The card says hubbox, but the session is now on laptop: hubbox can't deliver it, laptop can."""
    rid = card_rec("hubbox")["id"]
    notes, sent = [], []
    monkeypatch.setattr(slackapi, "note", lambda ts, text: notes.append(text))
    monkeypatch.setattr(slackapi, "react", lambda ts, name: None)

    as_hub(monkeypatch)
    monkeypatch.setattr(transcripts, "transcript", lambda runtime, sid: None)
    H = listener.Listener()
    H.deliver_due()
    H.deliver_one(*H.deliveries.get_nowait())
    item = store.load(rid)["outbox"][0]
    assert item["stray"] and item["inbox_only"] and not item["delivered_at"]
    assert "Whichever machine has the session will deliver it" in notes[0]

    monkeypatch.setenv("APPROVALS_MACHINE", "laptop")
    monkeypatch.setattr(transcripts, "transcript", lambda runtime, sid: f"/t/{sid}.jsonl" if sid == "sid-hubbox" else None)
    monkeypatch.setattr(router, "deliver", lambda r, text, ref, request_id=None, **kw: sent.append(ref) or router.Result("delivered"))
    L = listener.Listener()
    L.fetch()
    L.deliver_one(*L.deliveries.get_nowait())
    rec = store.load(rid)
    assert sent == [item["ref"]] and rec["outbox"][0]["delivered_at"] and rec["reach"]["machine"] == "laptop"
    assert [e["kind"] for e in rec["events"]][-2:] == ["claimed", "delivered"]


def test_inbox_prints_each_answer_once_when_the_record_changed_meanwhile(hubbox, monkeypatch):
    rid = card_rec("laptop")["id"]
    put = hub.Client.put
    raced = []

    def racing_put(self, rec, rev=None, media=None):
        if not raced:     # the hub's service touches the record between this read and write
            raced.append(1)
            store.update(rid, lambda r: r.__setitem__("last_seen", "9.9"))
        return put(self, rec, rev, media)
    monkeypatch.setattr(hub.Client, "put", racing_put)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-laptop")
    out = io.StringIO()
    with redirect_stdout(out):
        cli.main(["inbox"])
    assert out.getvalue().count("(ref ") == 1
    assert store.load(rid)["outbox"][0]["delivered_via"] == "inbox" and store.load(rid)["last_seen"] == "9.9"


def test_a_machine_that_cannot_post_to_the_workspace_saves_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("SLACK_BOT_TOKEN")
    card = tmp_path / "card.json"
    card.write_text(json.dumps(SAMPLES["money"]))
    with pytest.raises(SystemExit):
        cli.main(["submit", str(card)])
    assert "can't post" in capsys.readouterr().err and store.all_records() == []


def test_a_card_from_a_shell_with_no_session_is_refused(hubbox, monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    card = tmp_path / "card.json"
    card.write_text(json.dumps(dict(SAMPLES["money"], about="ST-980")))
    with pytest.raises(SystemExit):
        cli.main(["submit", str(card)])
    assert "own session" in capsys.readouterr().err and store.all_records() == []


def test_role_says_what_the_service_does_here(hubbox, monkeypatch, capsys):
    cli.main(["role"])
    as_hub(monkeypatch)
    cli.main(["role"])
    monkeypatch.delenv("SLACK_BOT_TOKEN")
    cli.main(["role"])
    lines = capsys.readouterr().out.splitlines()
    assert lines[:2] == ["delivery", "hub"] and lines[2].startswith("none: token file not found")


def test_history_is_filtered_on_the_hub_so_only_matching_cards_cross(hubbox):
    """The deputy looks at a few cards many times a day; the hub sends only what was asked for, newest first."""
    for agent, kind in (("Ads", "money"), ("Social", "money"), ("Ads", "money")):
        rec = make_rec(SAMPLES[kind], agent=agent)
        rec.pop("id")
        store.create(rec)
    got = store.history_records(agent="ads", limit=5)
    assert [r["id"] for r in got] == ["AP-0003", "AP-0001"]
    assert [r["id"] for r in store.history_records(limit=1)] == ["AP-0003"]
    assert store.history_records(calls=True) == []


def test_fork_families_survive_a_hub_round_trip(hubbox, capsys):
    cli.main(["fork", "fork"])
    before = config.FORKS.read_bytes()
    cli.main(["fork", "fork", "--same-as", "missing"])
    assert config.FORKS.read_bytes() == before
    store.add_fork("another-fork", "fork")
    assert store.forks() == {"fork": "fork", "another-fork": "fork"}
    assert json.loads(config.FORKS.read_text()) == store.forks()
    capsys.readouterr()
    cli.main(["fork"])
    assert capsys.readouterr().out.splitlines() == ["another-fork fork", "fork fork"]


def test_fork_reads_from_the_hub_are_cached_for_15_seconds(hubbox, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(store.time, "monotonic", lambda: now[0])
    calls, call = [], hub.Client.call
    def counted(self, method, path, body=None):
        calls.append((method, path))
        return call(self, method, path, body)
    monkeypatch.setattr(hub.Client, "call", counted)
    assert store.forks() == store.forks() == {}
    assert calls == [("GET", "/forks")]
    store.add_fork("fork")
    assert store.forks() == {"fork": "fork"}
    assert calls == [("GET", "/forks"), ("PUT", "/forks")]
    now[0] += 15
    assert store.forks() == {"fork": "fork"}
    assert calls[-1] == ("GET", "/forks") and len(calls) == 3


def test_peek_counts_on_the_hub_in_one_call_without_handing_answers_out(hubbox, monkeypatch, capsys):
    store.add_fork("fork")
    store.add_fork("earlier-fork", "fork")
    rec = make_rec(SAMPLES["money"], reach={"session_id": "fork", "earlier_ids": ["earlier-fork", "lead"]})
    for text in ("waiting", "delivered", "seen"):
        core.enqueue(rec, "feedback", text)
    rec["outbox"][1]["delivered_at"] = store.iso()
    rec["outbox"][2]["seen_by_agent"] = True
    core.enqueue(rec, "feedback", "review this", to="reviewer")
    core.enqueue(rec, "feedback", "make a call", to="deputy")
    store.save(rec)
    store.set_reviewer({"reach": {"session_id": "reviewer"}})
    store.set_deputy({"reach": {"session_id": "deputy"}})
    before = config.REQUESTS.joinpath(rec["id"] + ".json").read_bytes()
    calls, call = [], hub.Client.call

    def counted(self, method, path, body=None):
        calls.append((method, path))
        return call(self, method, path, body)
    monkeypatch.setattr(hub.Client, "call", counted)
    monkeypatch.setattr(reach, "capture", lambda *a: pytest.fail("peek captured the caller instead of the named session"))
    for sid, count in (("fork", 1), ("earlier-fork", 1), ("lead", 0), ("reviewer", 1), ("deputy", 1), ("absent", 0)):
        calls.clear()
        cli.main(["inbox", "--peek", "--session", sid])
        assert capsys.readouterr().out == f"{count}\n"
        assert calls == [("GET", f"/inbox?session={sid}")]
        assert config.REQUESTS.joinpath(rec["id"] + ".json").read_bytes() == before


def test_a_cards_pictures_and_videos_go_from_its_machine_through_the_hub_into_the_record(hubbox, monkeypatch, tmp_path):
    import hashlib
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    files, writes = {}, []

    class Dashboard(BaseHTTPRequestHandler):
        """The pod dashboard's card routes, as far as this needs: it keeps the files and each card write it is sent."""
        def do_PUT(self):
            data = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.startswith("/api/pod/cards/files/"):
                name = self.path.rsplit("/", 1)[1]
                ok = name.endswith(".mp4") and hashlib.sha256(data).hexdigest() == name.split(".")[0]
                files.update({name: data} if ok else {})
                return self.answer(200 if ok else 400, {})
            body = json.loads(data)
            writes.append(body)
            return self.answer(200, {"rev": body["rev"] + 1})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            writes.append(body)
            return self.answer(200, {"record": dict(body["record"], id="AP-0001"), "rev": 1})

        def do_GET(self):
            if self.path == "/api/pod/cards/who":
                return self.answer(200, {"channel": "CTEST", "approver": "UAPPROVER", "approver_name": "Sam",
                                         "approvers": {}, "team": {}, "team_order": [], "team_answers_any": False,
                                         "deputies": {}})
            return self.answer(200, {"record": dict(writes[-1]["record"], id="AP-0001"), "rev": len(writes)})

        def answer(self, code, obj):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    dashboard = ThreadingHTTPServer(("127.0.0.1", 0), Dashboard)
    threading.Thread(target=dashboard.serve_forever, daemon=True).start()
    # The hub's handlers run in this same process, which says it is another machine, so they are given the record.
    record = store.Record(f"http://127.0.0.1:{dashboard.server_address[1]}", "hub-token")
    monkeypatch.setattr(store, "record", lambda: record)
    clip, frame = tmp_path / "clip.MP4", tmp_path / "frame.png"
    clip.write_bytes(b"the clip")
    frame.write_bytes(b"a frame")
    try:
        media = store.send_media(1, [("video", clip), ("gallery:0", frame), ("gallery:1", clip)])
        rid = store.create(make_rec(SAMPLES["money"]) | {"id": None}, media)["id"]
        store.update(rid, lambda r: r.update(title="Changed"), store.send_media(2, [("video", clip)]))
    finally:
        dashboard.shutdown()
        dashboard.server_close()

    name = hashlib.sha256(b"the clip").hexdigest() + ".mp4"
    assert files == {name: b"the clip"}   # the frame the record refused is left off the card, not the card refused
    assert writes[0]["media"] == [{"version": 1, "key": "video", "address": name},
                                  {"version": 1, "key": "gallery:1", "address": name}]
    assert writes[1]["media"] == [{"version": 2, "key": "video", "address": name}] and writes[1]["record"]["title"] == "Changed"


def test_a_card_names_what_it_decides_and_the_records_refusal_reaches_its_machine_whole(hubbox, monkeypatch):
    """about, the record thing a card decides, goes with the card as any field does; the record checks it, and its
    refusal reaches the agent's own machine in the record's words, however long."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    writes = []
    refusal = "put_card: AP-0002 names F-999, which is not in the record. " + "Every word of it. " * 30

    class Dashboard(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/api/pod/cards"
            return self.answer(200, {"cards": []})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            writes.append(body)
            if body["record"]["versions"][0]["card"]["about"] == "F-999":
                return self.answer(422, {"error": refusal})
            return self.answer(200, {"record": dict(body["record"], id="AP-0001"), "rev": 1})

        def answer(self, code, obj):
            data = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    dashboard = ThreadingHTTPServer(("127.0.0.1", 0), Dashboard)
    threading.Thread(target=dashboard.serve_forever, daemon=True).start()
    record = store.Record(f"http://127.0.0.1:{dashboard.server_address[1]}", "hub-token")
    monkeypatch.setattr(store, "record", lambda: record)
    rec = make_rec(dict(SAMPLES["money"])) | {"id": None}   # a copy: the about set below must not reach other tests
    try:
        rec["versions"][0]["card"]["about"] = "X-346"
        assert store.create(rec)["id"] == "AP-0001"
        rec["versions"][0]["card"]["about"] = "F-999"
        with pytest.raises(store.Refused) as refused:
            store.create(rec)
    finally:
        dashboard.shutdown()
        dashboard.server_close()
    assert writes[0]["record"]["versions"][0]["card"]["about"] == "X-346"
    assert str(refused.value) == refusal


def test_each_teammates_hours_travel_with_the_team_to_every_machine(hubbox):
    s = json.loads(config.CONFIG.read_text())
    s["team"] = {"riley": {"user": "UTEAM1", "name": "Riley", "quiet": ["18:00", "09:00"], "work": ["09:00", "18:00"],
                           "days": [1, 2, 3, 4, 5], "zone": "America/Chicago"},
                 "morgan": {"user": "UTEAM2", "name": "Morgan"}}
    s.setdefault("approvers", {})
    config.CONFIG.write_text(json.dumps(s))
    team = hub.Client().who()["team"]
    assert team["riley"] == s["team"]["riley"] and team["morgan"] == s["team"]["morgan"]


def test_another_machine_is_told_which_deputy_is_quiet(hubbox, monkeypatch):
    s = config.file_settings()
    held = {**{k: s.get(k) for k in config.LISTS}, "approvers": {}, "deputies": {"lee": {"quiet": True}}}
    monkeypatch.setattr(store, "record", lambda: SimpleNamespace(who=lambda: dict(held)))
    config.forget_lists()
    assert hub.Client().who()["deputies"] == {"lee": {"quiet": True}}


def test_asks_for_every_card_that_arrive_together_share_one_look_and_a_write_ends_it(monkeypatch):
    # November 26, 6:20 to 6:40 am: each machine's listener asked for every card every few seconds, each ask made its
    # own look at the record, the looks queued, every ask timed out and the next round added more.
    import threading, time as t
    record = store.Record("http://record.invalid", "token")
    lists = []

    def call(method, path, body=None):
        if method == "GET" and path == "/api/pod/cards":
            lists.append(1)
            t.sleep(0.2)
            return 200, {"cards": [{"id": "AP-1", "rev": 1}]}
        if path == "/api/pod/cards/read":
            return 200, {"cards": [{"rev": 1, "record": {"id": "AP-1", "versions": []}}]}
        record.writes += 1
        record.fresh = None
        return 200, {"rev": 2}

    monkeypatch.setattr(record, "call", call)
    seen = []
    threads = [threading.Thread(target=lambda: seen.append(record.all())) for _ in range(20)]
    [th.start() for th in threads]
    [th.join() for th in threads]
    assert len(seen) == 20 and all(s == [{"id": "AP-1", "versions": []}] for s in seen)
    assert len(lists) == 1
    record.all()
    assert len(lists) == 1   # still fresh
    call("PUT", "/api/pod/cards/AP-1", {})
    record.all()
    assert len(lists) == 2   # a write ends the shared look
    a = record.all(shared=True)
    assert record.all(shared=True) is a and record.all() is not a   # readers share one copy; others get their own
    call("PUT", "/api/pod/cards/AP-1", {})
    assert record.all(shared=True) is not a   # a write ends the shared copy too


def test_sending_notices_and_alarms_leaves_the_readers_copy_alone(monkeypatch):
    record = store.Record("http://record.invalid", "token")

    def urlopen(req, timeout):
        card = {"rev": 1, "record": {"id": "AP-1", "versions": []}}
        path = req.full_url.removeprefix("http://record.invalid").split("?")[0]
        body = {"/api/pod/cards": {"cards": [{"id": "AP-1", "rev": 1}], "at": "now"},
                "/api/pod/cards/read": {"cards": [card]}}.get(path, {})
        answer = io.BytesIO(json.dumps(body).encode())
        answer.status = 200
        return answer

    monkeypatch.setattr(store.urllib.request, "urlopen", urlopen)
    first = record.all(shared=True)
    record.call("POST", "/api/pod/cards/process-notices", {"items": []})
    record.alarm({"target_seat": "system", "message": "x"})
    assert first == [{"id": "AP-1", "versions": []}] and record.all(shared=True) is first
    record.call("PUT", "/api/pod/cards/deputy", {})
    assert record.all(shared=True) is not first


def test_a_look_after_the_first_asks_only_for_cards_written_since(monkeypatch):
    record = store.Record("http://record.invalid", "token")
    kept = {"AP-1": 1, "AP-2": 1, "AP-3": 1}
    listed = {}
    asked = []
    cut = []

    def call(method, path, body=None):
        asked.append((path, body and body["ids"]))
        if path == "/api/pod/cards/read":
            if cut:
                raise store.StoreError(cut.pop())
            return 200, {"cards": [{"rev": kept[i], "record": {"id": i, "versions": []}} for i in body["ids"]]}
        if path == "/api/pod/cards":
            return 200, {"at": "2026-12-22T07:00:00+00:00", "cards": [{"id": i, "rev": r} for i, r in kept.items()]}
        return 200, {"at": "2026-12-22T07:05:00+00:00", "cards": list(listed.values())}

    monkeypatch.setattr(record, "call", call)
    ids = lambda: [r["id"] for r in record.all(shared=True, fresh=True)]
    assert ids() == ["AP-1", "AP-2", "AP-3"]
    asked.clear()

    kept.update({"AP-2": 2, "AP-4": 1})
    listed.update({"AP-2": {"id": "AP-2", "rev": 2, "retired": False}, "AP-3": {"id": "AP-3", "rev": 1, "retired": True},
                   "AP-4": {"id": "AP-4", "rev": 1, "retired": False}})
    cut.append("the record was slow")
    with pytest.raises(store.StoreError):
        record.all(shared=True, fresh=True)
    since = "/api/pod/cards?since=2026-12-22T07%3A00%3A00%2B00%3A00"
    assert ids() == ["AP-1", "AP-2", "AP-4"]   # a look that was cut is asked for again from the same time
    assert asked == [(since, None), ("/api/pod/cards/read", ["AP-2", "AP-4"])] * 2
    asked.clear()
    assert ids() == ["AP-1", "AP-2", "AP-4"]   # a card listed again at the revision kept isn't read again
    assert asked == [("/api/pod/cards?since=2026-12-22T07%3A05%3A00%2B00%3A00", None)]


def test_streaming_file_upload_validates_names_and_reuses_keep_alive_connection(hubbox, monkeypatch, tmp_path):
    """PUT /files/<name> validates the sha256.ext name, streams multi-chunk files without full buffering, and uses a
    Content-Length-bounded reader so HTTP/1.1 keep-alive connections never hang on subsequent requests."""
    import hashlib
    import http.client
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    received = {}

    class Dashboard(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/api/pod/cards/who":
                body = json.dumps({"channel": "CTEST", "approver": "UAPPROVER", "approver_name": "Sam",
                                   "approvers": {}, "team": {}, "team_order": [], "team_answers_any": False,
                                   "deputies": {}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def do_PUT(self):
            name = self.path.rsplit("/", 1)[1]
            length = int(self.headers["Content-Length"])
            data = self.rfile.read(length)
            received[name] = data
            body = b"{}"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    dashboard = ThreadingHTTPServer(("127.0.0.1", 0), Dashboard)
    threading.Thread(target=dashboard.serve_forever, daemon=True).start()
    record = store.Record(f"http://127.0.0.1:{dashboard.server_address[1]}", "hub-token")
    monkeypatch.setattr(store, "record", lambda: record)

    # Multi-chunk payload (> 2 * 256 KB) streamed via send_media without read_bytes()
    payload = b"0123456789abcdef" * 40_000   # 640,000 bytes
    clip = tmp_path / "big.mp4"
    clip.write_bytes(payload)
    name = hashlib.sha256(payload).hexdigest() + ".mp4"
    port = hubbox.server_address[1]
    auth = {"Authorization": f"Bearer {config.hub_token()}"}

    real_read_bytes = type(clip).read_bytes
    def no_read_bytes(self):
        if self == clip:
            raise AssertionError("send_media buffered the whole file via read_bytes()")
        return real_read_bytes(self)
    monkeypatch.setattr(type(clip), "read_bytes", no_read_bytes)

    try:
        media = store.send_media(1, [("video", clip)])
        assert media == [{"version": 1, "key": "video", "address": name}]
        assert received[name] == payload

        # Reused HTTP/1.1 keep-alive connection: PUT a file, immediately GET /health, then PUT another file
        payload2 = b"second-clip-" * 30_000   # 360,000 bytes
        name2 = hashlib.sha256(payload2).hexdigest() + ".mov"
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.request("PUT", f"/files/{name}", body=payload,
                         headers={**auth, "Content-Type": "application/octet-stream", "Content-Length": str(len(payload))})
            first = conn.getresponse()
            first.read()
            assert first.status == 200

            conn.request("GET", "/health", headers=auth)
            second = conn.getresponse()
            health = json.loads(second.read())
            assert second.status == 200 and health["files"] is True

            conn.request("PUT", f"/files/{name2}", body=payload2,
                         headers={**auth, "Content-Type": "application/octet-stream", "Content-Length": str(len(payload2))})
            third = conn.getresponse()
            third.read()
            assert third.status == 200 and received[name2] == payload2
        finally:
            conn.close()

        # Invalid filename rejected with 400 (uppercase hex, wrong length, missing ext)
        for bad in ("not-a-hash.mp4", "A" * 64 + ".mp4", "a" * 63 + ".mp4", "a" * 64):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("PUT", f"/files/{bad}", body=b"hi",
                             headers={**auth, "Content-Type": "application/octet-stream", "Content-Length": "2"})
                resp = conn.getresponse()
                resp.read()
                assert resp.status == 400
            finally:
                conn.close()

        # Missing Content-Length rejected with 400
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest("PUT", f"/files/{name}")
            for k, v in auth.items():
                conn.putheader(k, v)
            conn.endheaders()
            resp = conn.getresponse()
            resp.read()
            assert resp.status == 400
        finally:
            conn.close()
    finally:
        dashboard.shutdown()
        dashboard.server_close()


def test_list_records_filters_open_and_projects_summary_on_hub(hubbox):
    """B-634: GET /records?open=1&summary=1 filters closed cards and strips full card bodies server-side."""
    open_rec = make_rec(dict(SAMPLES["money"]), status="pending")
    done_rec = make_rec(dict(SAMPLES["money"]), status="done")
    open_id = store.create(open_rec)["id"]
    done_id = store.create(done_rec)["id"]

    all_rows = hub.Client().list_records(open_only=False)
    assert {r["id"] for r in all_rows} >= {open_id, done_id}
    row = next(r for r in all_rows if r["id"] == open_id)
    assert set(row.keys()) == {"id", "status", "versions", "agent", "title"}
    assert row["versions"] == len(open_rec["versions"])

    open_rows = hub.Client().list_records(open_only=True)
    open_ids = {r["id"] for r in open_rows}
    assert open_id in open_ids and done_id not in open_ids


def test_list_for_a_leader_reads_short_rows_and_still_works_with_an_older_hub(hubbox, monkeypatch):
    rec = make_rec(dict(SAMPLES["money"]), status="pending")
    rec.update(thread_ts="1.1", test=config.is_test_run())
    rid = store.create(rec)["id"]
    store.create(make_rec(dict(SAMPLES["money"]), status="done"))
    rows = hub.Client().by_leader()
    assert [r["id"] for r in rows] == [rid] and set(rows[0]) == {"id", "title", "agent", "for", "closes"}
    monkeypatch.setattr(hub.Client, "by_leader", lambda self: None)
    assert store.by_leader() == rows


def test_create_refuses_duplicate_submit_key_within_15_minutes(hubbox):
    """TL-412: retrying a submit after a hub timeout must not create a second duplicate card."""
    first = make_rec(dict(SAMPLES["money"]), status="pending")
    first["submit_key"] = "deadbeef01234567"
    created = hub.Client().create(first)

    dup = make_rec(dict(SAMPLES["money"]), status="pending")
    dup["submit_key"] = "deadbeef01234567"
    with pytest.raises(store.Refused) as exc:
        hub.Client().create(dup)
    assert created["id"] in str(exc.value)
    assert "approvals list --open" in str(exc.value)
