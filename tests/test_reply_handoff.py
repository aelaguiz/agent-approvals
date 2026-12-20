"""Only local fixtures. A card's existing decision and current owner outlive polling."""
from datetime import timedelta
from types import SimpleNamespace

import pytest

from approvals import cli, core, listener, router, slackapi, store
from test_answers_from_record import APPROVER, RID, card, carried, hub, record, slack, team
from test_continuity import where
from test_handoff import hand
from test_team import NOW, latest, reply


def ordinary_card(*, thread=True, transferred=False):
    rec = card()
    rec["reach"] = where("writer")
    rec["versions"][-1]["card"].pop("about", None)
    if not thread:
        rec["thread_ts"] = rec["last_seen"] = None
        rec["versions"][-1].pop("ts", None)
    if transferred:
        cli._assign(rec, where("editor"), "Carry this request.")
    store.save(rec)


@pytest.mark.parametrize("transferred", [False, True])
def test_dashboard_comment_without_slack_post_reaches_current_asker(hub, record, slack, monkeypatch, transferred):
    ordinary_card(thread=False, transferred=transferred)
    sent = []

    def deliver(reach, text, ref, **kw):
        sent.append((reach["session_id"], ref))
        return router.Result("delivered")

    monkeypatch.setattr(router, "deliver", deliver)

    assert carried(hub, record, "comment", words="Check the chart.", detail={"pictures": ["chart.png"]}) is None
    now = store.load(RID)
    [notice] = [i for i in now["outbox"] if not i.get("to")]
    event = now["events"][notice["decision_event"]]
    assert (event["answer"], event["actor"], event["via"]) == (1, APPROVER, "dashboard")
    assert record.rows[0]["carried"] and "pd picture chart.png" in notice["text"]
    assert not notice["react_ts"] and not event.get("ts")
    assert now.get("owner_revision", 0) == int(transferred)
    hub.deliver_due()
    assert (RID, notice["ref"]) in hub.in_flight
    hub.deliver_one(RID, notice["ref"])
    assert sent == [("sid-editor" if transferred else "sid-writer", notice["ref"])]
    assert not slack.notes and not slack.posts and not slack.updates


def test_signalled_old_thread_only_uses_its_current_asker(hub, record, slack):
    ordinary_card(transferred=True)
    other = card("AP-0002")
    old = store.iso(store.now() - timedelta(days=listener.WATCH_DAYS + 1))

    def age(rec):
        rec["created"] = old
        for e in rec["events"]:
            e["at"] = old

    for rid in (RID, other["id"]):
        store.update(rid, age)
    thread = store.load(RID)["thread_ts"]
    slack.threads[thread] = [{"ts": "10.1", "text": "Please check this.", "user": APPROVER}]
    hub.poke.add(("other-channel", other["thread_ts"]))
    hub.card_thread_changed(RID)
    hub.poll_once()
    assert [ts for ts, _ in slack.reads] == [thread]
    assert not hub.poke
    rec = store.load(RID)
    [notice] = [i for i in rec["outbox"] if not i.get("to")]
    assert notice["react_ts"] == "10.1" and rec["reach"]["session_id"] == "sid-editor"
    assert (rec["owner_revision"], rec["last_seen"]) == (1, "10.1")


@pytest.mark.parametrize("confirm", ["prior", "listener", "inbox"])
def test_confirmed_reply_keeps_actual_recipient_through_two_transfers(hub, record, slack, monkeypatch, confirm):
    ordinary_card()
    monkeypatch.setattr(slackapi, "react", lambda *a, **kw: None)
    store.update(RID, lambda r: core.take_replies(r, [("12.1", "Check the terms.")]))
    ref = next(i["ref"] for i in store.load(RID)["outbox"] if not i.get("to"))
    assert store.update(RID, lambda r: hub._sending(r, ref, 0))
    if confirm == "prior":
        hub.record(RID, ref, router.Result("delivered"), 0)
    store.update(RID, lambda r: cli._assign(r, where("editor"), "Continue."))
    if confirm == "listener":
        hub.record(RID, ref, router.Result("delivered"), 0)
    if confirm == "inbox":
        monkeypatch.setattr(cli.transcripts, "transcript", lambda runtime, sid: sid)
        monkeypatch.setattr(cli.transcripts, "typed", lambda sid, key: (sid, key) == ("sid-writer", ref))
        cli._reconcile_inbox_return(RID)
    store.update(RID, lambda r: cli._assign(r, where("analyst"), "Continue."))
    doc = store.load(RID)
    item = next(i for i in doc["outbox"] if i["ref"] == ref)
    assert doc["owner_revision"] == 2 and item["delivered_owner_revision"] == 0
    assert item["delivered_at"] and "return_owner_revision" not in item
    assert core.next_item(doc) is None


def signal_direct_thread(hub, send):
    event = {"type": "message", "channel": send["channel"], "user": send["user"], "thread_ts": send["ts"]}
    hub.on_socket(SimpleNamespace(send_socket_mode_response=lambda r: None),
                  SimpleNamespace(type="events_api", envelope_id="e", payload={"event": event}))


def test_late_direct_reply_respects_current_hand_and_recovers_a_failed_read(team, slack, monkeypatch):
    card()
    hand()
    worker = listener.Listener()
    worker.sweep()
    rec, send = latest()
    monkeypatch.setattr(store, "now", lambda: NOW + timedelta(days=listener.WATCH_DAYS + 1))
    signal_direct_thread(worker, send)
    slack.threads[send["ts"]] = [reply(send["ts"], "Check this amount before answering.")]
    with monkeypatch.context() as failed:
        def offline(*args, **kw):
            raise OSError("Thread could not be read")
        failed.setattr(slackapi, "replies", offline)
        worker.poll_once()
    assert worker.poke == {(send["channel"], send["ts"])}
    worker.poll_once()
    assert [ts for ts, _ in slack.reads] == [send["ts"]]
    assert not worker.poke
    stored, current = latest()
    [event] = [e for e in stored["events"] if e["kind"] == "feedback"]
    assert event["by"] == send["user"] and event["ts"] == current["last_seen"]
    assert stored["thread_ts"] == rec["thread_ts"] and stored["reach"] == rec["reach"]


def test_late_signal_from_returned_direct_thread_does_not_open_it(team, slack, monkeypatch):
    card()
    hand()
    worker = listener.Listener()
    worker.sweep()
    _, send = latest()
    store.update(RID, lambda r: r["also"][-1].update(handed_back_at=store.iso()))
    monkeypatch.setattr(store, "now", lambda: NOW + timedelta(days=listener.WATCH_DAYS + 1))
    signal_direct_thread(worker, send)
    worker.poll_once()
    assert not worker.poke and not slack.reads


def test_delegation_ending_during_a_late_read_preserves_the_card(team, slack, monkeypatch):
    card()
    hand()
    worker = listener.Listener()
    worker.sweep()
    before, send = latest()
    monkeypatch.setattr(store, "now", lambda: NOW + timedelta(days=listener.WATCH_DAYS + 1))
    signal_direct_thread(worker, send)

    def return_while_reading(thread, **kwargs):
        assert thread == send["ts"] and kwargs["channel_id"] == send["channel"]
        store.update(RID, lambda r: r["also"][-1].update(handed_back_at=store.iso()))
        return [reply(thread, "This direct thread has since closed.")]

    monkeypatch.setattr(slackapi, "replies", return_while_reading)
    worker.poll_once()
    current, closed = latest()
    assert closed["handed_back_at"] and closed.get("last_seen") == send.get("last_seen")
    assert current["events"] == before["events"] and current.get("outbox") == before.get("outbox")
    assert not worker.poke


@pytest.mark.parametrize("command", ["ack", "answer"])
def test_current_asker_can_reply_without_posting_outside_a_missing_thread(hub, record, slack, monkeypatch, command):
    ordinary_card(thread=False, transferred=True)
    assert carried(hub, record, "comment", words="Which sample?") is None
    monkeypatch.setattr(cli.reach, "capture", lambda *args: where("editor"))
    cli.main([command, RID, "All of this week's checks."])
    rec = store.load(RID)
    response = rec["events"][-1]
    assert response["kind"] == ("ack" if command == "ack" else "answered")
    assert response["text"] == "All of this week's checks." and not response.get("ts")
    assert not slack.notes and not slack.posts and not slack.updates


@pytest.mark.parametrize("initially_online", [True, False])
@pytest.mark.parametrize("first", [None, "bounced", "expired", "approved"])
def test_registry_transfer_reaches_current_session(hub, record, slack, monkeypatch, initially_online, first):
    ordinary_card(thread=False)
    handle = "pod-1226-job-eng" if initially_online else "area-growth"
    monkeypatch.setattr(cli.pods, "registry_member", lambda name: {"member": "M-4"})
    rec = store.load(RID)
    if first:
        rec["status"] = first
        core.enqueue(rec, first, "Prior notice")
        assert cli._transferable(rec)
    cli._assign(rec, cli._destination(handle, {}, rec), "Carry this request.")
    store.save(rec)
    routes = {}

    def lookup(batch):
        keys = {f"{item['card']}:{item['ref']}" for item in batch}
        return {key: routes[key] for key in keys if key in routes}

    monkeypatch.setattr(record, "decision_routes", lookup, raising=False)
    assert carried(hub, record, "comment", words="Check the chart.") is None
    notice = next(i for i in store.load(RID)["outbox"] if not i.get("to"))
    target = dict(registered_transfer=True, owner_revision=rec["owner_revision"], machine=hub.me,
                  member="M-4", seat=handle, terminal="term-1", provider_session="sid-recipient", pane="w5:p1")
    sent = []

    class Terminal:
        def __init__(self, server):
            self.server = server

        def call(self, namespace, action, pane, *args, **kwargs):
            agent = dict(name=handle, pane_id=pane, agent="codex", agent_session={"value": "sid-recipient"},
                         terminal_id="term-1" if self.server == "pods" else "another-terminal")
            if action == "prompt":
                sent.append((self.server, pane, args[0]))
            return {"result": {"type": "agent_prompted", "agent": agent}}

    monkeypatch.setattr(router, "Herdr", Terminal)
    monkeypatch.setattr(router, "herdr_sessions", lambda: ["default", "pods"])
    if not initially_online:
        hub.deliver_one(RID, notice["ref"])
        assert not sent
    notices = [i for i in store.load(RID)["outbox"] if not i.get("to")]
    assert len(notices) == (2 if first else 1)
    for item in notices:
        routes[f"{RID}:{item['ref']}"] = target
    waiting = store.load(RID)
    assert core.to_deliver([waiting], hub.me, decision_routes=routes, transfer_wakes=False) == ([], [])
    for item in notices:
        hub.deliver_due()
        assert (RID, item["ref"]) in hub.in_flight
        hub.deliver_one(RID, item["ref"])
    assert sent == [("pods", "w5:p1", "[Approvals] An answer is waiting. Run `approvals inbox` to read it.")
                    for _ in notices]
    assert all(not item.get("delivered_at") and not item.get("job_decision_target")
               for item in store.load(RID)["outbox"] if not item.get("to"))
