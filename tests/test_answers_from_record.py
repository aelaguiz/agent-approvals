"""A hub whose cards the pod dashboard's record keeps works from the record: it carries out each answer the record took
with the press code a Slack press runs, in a write that names the answer, in the order taken; its own deadlines and
hand-backs, the deputy's calls and recorded answers are answers the record takes; each version keeps its pop-ups; who
may answer and the deputy are the record's."""
import copy
import json
import subprocess
import sys
import threading
from datetime import timedelta
from io import StringIO

import pytest

from approvals import cli, config, core, digest, listener, slackapi, store
from test_deputy import DEPUTY, to
from test_hub import hubbox
from test_kinds import press_payload, run, submit_payload
from test_team import DM, NOW, RID, USER, card, click, latest, slack, team


APPROVER = "UAPPROVER"
CHANNEL = "CTEST"


class FakeRecord:
    """The record's card routes as the hub uses them: cards at revisions, the answers it took, and put_card's
    marking of each answer an event names as carried out, once."""

    def __init__(self):
        self.cards, self.rows, self.refused_words, self.changed = {}, [], {}, []
        self.deputy = store._read_role(config.DEPUTY)

    def read(self, rid, *, proxy_timeout=None):
        if rid not in self.cards:
            raise FileNotFoundError(rid)
        rev, doc = self.cards[rid]
        return copy.deepcopy(doc), rev

    def put(self, rec, rev=None, media=None):
        store.Record.keep_views(rec)
        old_rev, old = self.cards.get(rec["id"], (0, {"events": []}))
        if rev is not None and rev != old_rev:
            return None
        for e in rec.get("events", [])[len(old["events"]):]:
            if "answer" in e:
                row = next(a for a in self.rows if a["id"] == e["answer"])
                if row.get("carried") and row["carried"] != old_rev + 1 or row.get("refused"):
                    raise store.Refused(f"put_card: {rec['id']} names answer {e['answer']}, which is not one the record took on it and is waiting.")
                row["carried"] = old_rev + 1
        self.cards[rec["id"]] = (old_rev + 1, copy.deepcopy(rec))
        return old_rev + 1

    def create(self, rec, media=None):
        rec = dict(rec, id=rec.get("id") or f"AP-{len(self.cards) + 1:04d}")
        self.cards[rec["id"]] = (1, copy.deepcopy(rec))
        return self.read(rec["id"])[0]

    def all(self, shared=False):
        return [self.read(rid)[0] for rid in sorted(self.cards)]

    def delete(self, rid):
        self.cards.pop(rid, None)

    def without_views(self):
        return sorted(rid for rid, (_, doc) in self.cards.items() if any("views" not in v for v in doc["versions"]))

    def answers(self, card=None):
        return [dict(a) for a in self.rows if not a.get("carried") and not a.get("refused")
                and (card is None or a["card"] == card)]

    def process_card_route(self, card):
        return None

    def decision_routes(self, items, *, warnings=False):
        return {}

    def process_notices(self, items):
        return {}

    def take(self, answer):
        repeat = next((a for a in self.rows if a["key"] == answer["key"]), None)
        if repeat:
            return {"answer": repeat["id"], "taken": False}
        if answer["card"] not in self.cards:
            raise store.Refused(f"take_answer: {answer['card']} is not in the record.")
        row = {"id": len(self.rows) + 1, "slack_user": answer.get("user"), "items": None, "until_at": None,
               "detail": {}, **{k: v for k, v in answer.items() if k != "user"}}
        if row["via"] == "deputy":
            row["detail"] = dict(row["detail"], live=bool(self.deputy and self.deputy["live"]))
        self.rows.append(row)
        return {"answer": row["id"], "card": row["card"], "version": row["version"], "taken": True}

    def refuse(self, answer_id, words):
        row = next(a for a in self.rows if a["id"] == answer_id)
        if row.get("carried") or row.get("refused"):
            raise store.Refused(f"refuse_taken_answer: answer {answer_id} is not one the record took and is waiting.")
        row["refused"] = words

    def answer_status(self, answer_id):
        row = next((a for a in self.rows if a["id"] == answer_id), None)
        if row is None:
            return 404, {"error": "no such answer"}
        return 200, {"carried_at": row.get("carried") and "now", "refused": row.get("refused")}

    def who(self):
        s = config.file_settings()
        return {"channel": s["channel"], "approver": s["approver"], "approver_name": s["approver_name"],
                "approvers": s.get("approvers") or {}, "team_answers_any": s["team_answers_any"],
                "team": {k: {"user": p["user"], "name": p["name"], "hours": p.get("hours")} for k, p in s["team"].items()},
                "team_order": list(s["team"]), "deputy": self.deputy}

    def set_deputy(self, d):
        self.deputy = d

    url = "http://record.test"

    def picture(self, name):
        return b"picture " + name.encode()


@pytest.fixture
def record(team, slack, monkeypatch):
    fake = FakeRecord()
    monkeypatch.setattr(store, "record", lambda: fake)
    config.forget_lists()
    return fake


@pytest.fixture
def hub(record):
    L = listener.Listener()
    L.later = lambda follow_up: follow_up()
    return L


def taken(fake, what, by=APPROVER, n=1, via="dashboard", rid=RID, **fields):
    return fake.take({"card": rid, "version": n, "what": what, "via": via, "key": f"{via}:{len(fake.rows)}",
                      "user": by if via in ("slack", "dashboard") else None, **fields})["answer"]


def carried(hub, fake, what, **kw):
    """An answer taken and carried out: None, or the hub's refusal."""
    aid = taken(fake, what, **kw)
    hub.carry_waiting()
    return hub.outcomes[aid]


def asker_texts(rid=RID):
    return [m["text"].rsplit(" (ref ", 1)[0] for m in to(rid)]


def without_refs(rec):
    rec = copy.deepcopy(rec)
    for m in rec.get("outbox", []):
        m.pop("ref"), m.pop("text")
    for e in rec.get("events", []):
        e.pop("actor", None), e.pop("answer", None)
    for v in rec.get("versions", []):
        v.pop("views", None)
    return rec


# ---------- answers carried out as Slack presses are ----------

@pytest.mark.parametrize("what", ["approve", "decline", "remove"])
def test_an_answer_from_the_record_saves_and_redraws_what_the_slack_press_does(team, slack, monkeypatch, what):
    card()
    click(what, user=APPROVER, channel=CHANNEL)
    from_slack, slack_updates, slack_said = store.load(RID), list(slack.updates), asker_texts()
    slack.updates.clear()
    fake = FakeRecord()
    monkeypatch.setattr(store, "record", lambda: fake)
    card()
    L = listener.Listener()
    L.later = lambda follow_up: follow_up()
    assert carried(L, fake, what, via="slack") is None
    from_record = store.load(RID)
    assert without_refs(from_record) == without_refs(from_slack)
    assert slack.updates == slack_updates and asker_texts() == slack_said
    # Every event the carrying write added names the answer, so the record marked it carried out, once.
    assert {e.get("answer") for e in from_record["events"] if e.get("actor") == APPROVER} == {1}
    assert fake.rows[0]["carried"] and fake.answers() == []


@pytest.mark.parametrize("what,kind", [("approve", None), ("p1:approve", "set")])
def test_record_press_and_redraw_reuse_each_read(hub, record, monkeypatch, slack, what, kind):
    card(kind=kind)
    calls = []
    read, put = record.read, record.put

    def tracked_read(rid):
        calls.append("read")
        return read(rid)

    def tracked_put(rec, rev=None, media=None):
        calls.append("put")
        return put(rec, rev, media)

    monkeypatch.setattr(record, "read", tracked_read)
    monkeypatch.setattr(record, "put", tracked_put)
    assert carried(hub, record, what, via="slack") is None
    assert calls == ["read", "put", "read", "put"]
    saved, _ = read(RID)
    assert not saved["card_dirty"] and record.rows[0]["carried"]
    [event] = [e for e in saved["events"] if e.get("answer")]
    assert event["actor"] == APPROVER and event["answer"] == 1
    assert len(slack.updates) == 1

    # A sweep holding the pre-refresh dirty snapshot sees the current clean card and skips the duplicate edit.
    hub.try_refresh(RID, only_dirty=True)
    assert calls[-1] == "read" and len(calls) == 5 and len(slack.updates) == 1


@pytest.mark.parametrize("failed_copy", [False, True])
def test_sweep_redraw_coalesces_latest_answer_and_respects_retry(hub, record, monkeypatch, slack, failed_copy):
    rec = card(kind="set")
    rec["versions"].append(dict(rec["versions"][0], n=2, copy_ts="1.2"))
    store.save(rec)
    other = card("AP-0002")
    other["card_dirty"] = True
    store.save(other)
    scheduled = []
    hub.later = scheduled.append
    requester = []
    dispatched = []
    entered, fail, deferred, other_done, third_done, latest_done = (threading.Event() for _ in range(6))
    failed_ts = "1.2" if failed_copy else rec["thread_ts"]
    update = slackapi.update
    rejected = False
    redraw = hub.redraw_card

    def background(run):
        dispatched.append(run)
        hub.redraw_jobs.put(run)

    def finished(rid, task):
        redraw(rid, task)
        if rid == RID:
            (deferred if task.retry_at is not None else latest_done).set()
        elif rid == other["id"]:
            other_done.set()
        else:
            third_done.set()

    def slow_update(ts, blocks, text, **kwargs):
        nonlocal rejected
        if ts == failed_ts and not rejected:
            rejected = True
            entered.set()
            assert fail.wait(5)
            raise slackapi.RedrawRetry(RuntimeError("Slack rate limited the edit"), 60, 5)
        update(ts, blocks, text, **kwargs)

    def receive(reach, text, ref, **kwargs):
        if reach.get("session_id") == "sid-a":
            requester.append((ref, text))
        return listener.router.Result("delivered", "fixture receipt")

    def deliver_waiting():
        hub.deliver_due()
        while not hub.deliveries.empty():
            rid, ref = hub.deliveries.get_nowait()
            hub.deliver_one(rid, ref)
            hub.in_flight.discard((rid, ref))

    monkeypatch.setattr(hub, "start_redraw", background)
    monkeypatch.setattr(hub, "redraw_card", finished)
    monkeypatch.setattr(slackapi, "redraw_update", slow_update)
    monkeypatch.setattr(listener.router, "deliver", receive)
    monkeypatch.setattr(slackapi, "react", lambda *a, **kw: None)
    workers = [threading.Thread(target=hub.redraw_worker) for _ in range(2)]
    for worker in workers:
        worker.start()
    assert carried(hub, record, "p1:approve", n=2, via="slack") is None
    try:
        # Both dirty cards were found by the sweep, with no direct follow-up started.
        hub.sweep()
        assert entered.wait(3) and other_done.wait(3)
        assert len(dispatched) == 2
        assert carried(hub, record, "p2:decline", n=2, via="slack") is None
        deliver_waiting()
        assert len(requester) == 2
        # Both follow-ups return without the stalled edit being released.
        followers = [threading.Thread(target=fn) for fn in scheduled]
        for follower in followers:
            follower.start()
        for follower in followers:
            follower.join(1)
            assert not follower.is_alive()
        assert hub.refreshing_cards[RID].pending is True
        before_failure = listener.time.monotonic()
        fail.set()
        assert deferred.wait(3)
        due = hub.refreshing_cards[RID].retry_at
        assert due >= before_failure + 60
        # A new sweep-only card advances while the first is deferred; both workers
        # are available, and the sweep cannot start the deferred card prematurely.
        third = card("AP-0003")
        third["card_dirty"] = True
        store.save(third)
        hub.sweep()
        assert third_done.wait(3)
        assert not store.load(third["id"])["card_dirty"]
        assert len(dispatched) == 3 and store.load(RID)["card_dirty"]
        with monkeypatch.context() as clock:
            clock.setattr(listener.time, "monotonic", lambda: due - 1)
            hub.retry_redraws()
            assert len(dispatched) == 3
            clock.setattr(listener.time, "monotonic", lambda: due)
            hub.retry_redraws()
            assert len(dispatched) == 4
        assert latest_done.wait(3)
    finally:
        fail.set()
        hub.stop.set()
        for worker in workers:
            worker.join(5)
    assert not any(worker.is_alive() for worker in workers)
    assert not hub.refreshing_cards
    saved = store.load(RID)
    assert [a["verdict"] for a in saved["answers"].values()] == ["approved", "declined"]
    assert not saved["card_dirty"]
    for ts in (rec["thread_ts"], "1.2"):
        latest_blocks = [blocks for edit_ts, blocks, _ in slack.updates if edit_ts == ts][-1]
        assert latest_blocks == core.cards.card_blocks(saved, 2, core.mode_for(saved))
    deliver_waiting()
    notices = [item for item in store.load(RID)["outbox"] if not item.get("to")]
    assert requester == [(item["ref"], item["text"]) for item in notices]
    assert all(item.get("delivered_at") for item in notices)


def test_deferred_redraw_is_recovered_by_a_new_listeners_first_sweep(hub, record, monkeypatch, slack):
    rec = card(kind="set")
    rec["versions"].append(dict(rec["versions"][0], n=2, copy_ts="1.2"))
    store.save(rec)
    hub.later = lambda fn: None
    assert carried(hub, record, "p1:approve", n=2, via="slack") is None
    assert carried(hub, record, "p2:decline", n=2, via="slack") is None
    taken_before = copy.deepcopy(record.rows)
    saved_before = store.load(RID)
    update = slackapi.update

    def rate_limit_copy(ts, blocks, text, **kwargs):
        if ts == "1.2":
            raise slackapi.RedrawRetry(RuntimeError("Rate limited"), 60, 5)
        update(ts, blocks, text, **kwargs)

    monkeypatch.setattr(slackapi, "redraw_update", rate_limit_copy)
    hub.sweep()
    assert hub.refreshing_cards[RID].retry_at is not None
    assert store.load(RID)["card_dirty"]
    hub.stop.set()
    # Restart loses the in-memory retry but the existing persisted dirty card is swept immediately.
    monkeypatch.setattr(slackapi, "redraw_update", update)
    restarted = listener.Listener()
    restarted.sweep()
    after = store.load(RID)
    assert not after["card_dirty"] and not restarted.refreshing_cards
    assert record.rows == taken_before
    assert after["answers"] == saved_before["answers"]
    assert after["events"] == saved_before["events"]
    assert after["outbox"] == saved_before["outbox"]
    for ts in (rec["thread_ts"], "1.2"):
        blocks = [blocks for edit_ts, blocks, _ in slack.updates if edit_ts == ts][-1]
        assert blocks == core.cards.card_blocks(after, 2, core.mode_for(after))


def test_exhausted_quick_redraw_retries_wait_for_the_sweep_interval(hub, record, monkeypatch, slack):
    rec = card(kind="set")
    rec["versions"].append(dict(rec["versions"][0], n=2, copy_ts="1.2"))
    store.save(rec)
    clock = [100.0]
    monkeypatch.setattr(listener.time, "monotonic", lambda: clock[0])
    attempts = []
    update = slackapi.update

    def failing_update(ts, blocks, text, **kwargs):
        attempts.append((ts, clock[0]))
        if len(attempts) <= 2:
            raise slackapi.RedrawRetry(ConnectionResetError("Slack disconnected"), .75, 1)
        update(ts, blocks, text, **kwargs)

    monkeypatch.setattr(slackapi, "redraw_update", failing_update)
    assert hub.s["sweep_seconds"] == 30
    assert carried(hub, record, "p1:approve", n=2, via="slack") is None
    assert hub.refreshing_cards[RID].retry_at == 100.75
    clock[0] = 100.74
    hub.retry_redraws()
    assert attempts == [(rec["thread_ts"], 100.0)]
    clock[0] = 100.75
    hub.retry_redraws()
    assert attempts == [(rec["thread_ts"], 100.0), (rec["thread_ts"], 100.75)]
    due = 100.75 + hub.s["sweep_seconds"]
    assert hub.refreshing_cards[RID].retry_at == due

    # A second saved answer and the regular sweep must respect the exhausted retry budget.
    clock[0] = 101.0
    assert carried(hub, record, "p2:decline", n=2, via="slack") is None
    clock[0] = due - .01
    hub.sweep()
    hub.retry_redraws()
    assert len(attempts) == 2 and store.load(RID)["card_dirty"]
    rows_before = copy.deepcopy(record.rows)
    saved_before = store.load(RID)

    clock[0] = due
    hub.retry_redraws()
    assert attempts[2:] == [(rec["thread_ts"], due), ("1.2", due)]
    after = store.load(RID)
    assert not after["card_dirty"] and not hub.refreshing_cards
    assert record.rows == rows_before
    assert after["answers"] == saved_before["answers"]
    assert after["events"] == saved_before["events"]
    assert after["outbox"] == saved_before["outbox"]
    assert [answer["verdict"] for answer in after["answers"].values()] == ["approved", "declined"]
    for ts in (rec["thread_ts"], "1.2"):
        blocks = [blocks for edit_ts, blocks, _ in slack.updates if edit_ts == ts][-1]
        assert blocks == core.cards.card_blocks(after, 2, core.mode_for(after))


def test_redraw_timing_separates_queue_record_and_failed_slack_work(hub, record, monkeypatch, slack, caplog):
    card()
    hub.later = lambda fn: None
    assert carried(hub, record, "approve", via="slack") is None
    clock = [100.0]
    monkeypatch.setattr(listener.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(core, "monotonic", lambda: clock[0])
    queued = []
    monkeypatch.setattr(hub, "start_redraw", queued.append)
    read, save, update = store.read, store.update, slackapi.update
    failed = False

    def read_card(*args, **kwargs):
        clock[0] += .1
        return read(*args, **kwargs)

    def save_card(*args, **kwargs):
        clock[0] += .2
        return save(*args, **kwargs)

    def edit(*args, **kwargs):
        nonlocal failed
        clock[0] += .3
        if not failed:
            failed = True
            raise slackapi.RedrawRetry(ConnectionResetError("Slack disconnected"), 1, 1)
        return update(*args, **kwargs)

    monkeypatch.setattr(store, "read", read_card)
    monkeypatch.setattr(store, "update", save_card)
    monkeypatch.setattr(slackapi, "redraw_update", edit)
    caplog.set_level("INFO", logger="approvals")
    hub.try_refresh(RID, only_dirty=True, background=True)
    clock[0] = 102.0
    queued.pop(0)()
    assert "deferred after 0.400s (queue 2.000s, record 0.100s, Slack 0.300s, 1 edits, 1 failed in 0.300s)" in caplog.text
    clock[0] = hub.refreshing_cards[RID].retry_at
    hub.retry_redraws()
    clock[0] += .5
    queued.pop(0)()
    assert "took 0.600s (queue 0.500s, record 0.300s, Slack 0.300s, 1 edits, 0 failed in 0.000s)" in caplog.text


def test_busy_redraw_workers_give_the_next_card_a_turn_before_a_follower(hub, monkeypatch):
    rid_list = [f"AP-{j:04d}" for j in range(listener.REDRAW_WORKERS + 1)]
    blocked = {rid: threading.Event() for rid in rid_list[:-1]}
    entered = {rid: threading.Event() for rid in rid_list[:-1]}
    fifth_done = threading.Event()
    repeated = threading.Event()
    order = []
    lock = threading.Lock()

    def redraw(rid, **kwargs):
        with lock:
            order.append(rid)
            first = order.count(rid) == 1
        if rid in blocked and first:
            entered[rid].set()
            assert blocked[rid].wait(5)
        elif rid == rid_list[-1]:
            fifth_done.set()
        else:
            repeated.set()
        return True

    monkeypatch.setattr(core, "refresh_and_clear", redraw)
    monkeypatch.setattr(hub, "start_redraw", hub.redraw_jobs.put)
    workers = [threading.Thread(target=hub.redraw_worker) for _ in range(listener.REDRAW_WORKERS)]
    for worker in workers:
        worker.start()
    try:
        for rid in rid_list[:-1]:
            hub.try_refresh(rid, only_dirty=True, background=True)
        assert all(event.wait(3) for event in entered.values())
        hub.try_refresh(rid_list[-1], only_dirty=True, background=True)
        assert not fifth_done.is_set()
        hub.try_refresh(rid_list[0], only_dirty=True, background=True)
        assert hub.redraw_jobs.qsize() == 1
        blocked[rid_list[0]].set()
        assert fifth_done.wait(3) and repeated.wait(3)
        assert order[-2:] == [rid_list[-1], rid_list[0]]
    finally:
        for event in blocked.values():
            event.set()
        hub.stop.set()
        for worker in workers:
            worker.join(5)
    assert not any(worker.is_alive() for worker in workers)


@pytest.mark.parametrize("background_owner", [False, True])
def test_direct_answer_follow_up_draws_the_latest_row_despite_a_busy_pool(hub, record, monkeypatch, slack,
                                                                         background_owner):
    rec = card(kind="set")
    rec["versions"].append(dict(rec["versions"][0], n=2))
    store.save(rec)
    other_count = listener.REDRAW_WORKERS - int(background_owner)
    others = [f"AP-{number:04d}" for number in range(2, other_count + 2)]
    entered = {rid: threading.Event() for rid in others}
    release = {rid: threading.Event() for rid in others}
    backlog = "AP-0099"
    backlog_entered, backlog_release = threading.Event(), threading.Event()
    edit_entered, edit_release = threading.Event(), threading.Event()
    scheduled, requester = [], []
    root_edits = 0
    redraw = core.refresh_and_clear
    update = slackapi.update

    def held_redraw(rid, **kwargs):
        if rid in entered:
            entered[rid].set()
            assert release[rid].wait(10)
            return True
        if rid == backlog:
            backlog_entered.set()
            assert backlog_release.wait(10)
            return True
        return redraw(rid, **kwargs)

    def edit(ts, blocks, text, **kwargs):
        nonlocal root_edits
        if ts == rec["thread_ts"]:
            root_edits += 1
            if root_edits == 1:
                # A version copy is posted concurrently, so the first dispatch needs its second round.
                store.update(RID, lambda r: r["versions"][-1].update(copy_ts="1.2"))
            elif root_edits == 2:
                # The second answer lands during the last round of the first dispatch.
                edit_entered.set()
                assert edit_release.wait(10)
            elif root_edits == 3:
                # Further direct requests must yield to the backlog after one extra turn.
                hub.try_refresh(RID, only_dirty=False)
        update(ts, blocks, text, **kwargs)

    def receive(reach, text, ref, **kwargs):
        if reach.get("session_id") == "sid-a":
            requester.append((ref, text))
        return listener.router.Result("delivered", "fixture receipt")

    monkeypatch.setattr(core, "refresh_and_clear", held_redraw)
    monkeypatch.setattr(slackapi, "redraw_update", edit)
    monkeypatch.setattr(hub, "start_redraw", hub.redraw_jobs.put)
    monkeypatch.setattr(listener.router, "deliver", receive)
    monkeypatch.setattr(slackapi, "react", lambda *a, **kw: None)
    hub.later = scheduled.append
    workers = [threading.Thread(target=hub.redraw_worker) for _ in range(listener.REDRAW_WORKERS)]
    owner = None
    for worker in workers:
        worker.start()
    try:
        for rid in others:
            hub.try_refresh(rid, only_dirty=True, background=True)
        assert all(event.wait(3) for event in entered.values())
        assert carried(hub, record, "p1:approve", n=2, via="slack") is None
        if background_owner:
            hub.try_refresh(RID, only_dirty=True, background=True)
        else:
            owner = threading.Thread(target=scheduled.pop(0))
            owner.start()
        assert edit_entered.wait(3)
        if background_owner:
            scheduled.pop(0)()
        hub.try_refresh(backlog, only_dirty=True, background=True)
        assert carried(hub, record, "p2:decline", n=2, via="slack") is None
        follower = threading.Thread(target=scheduled.pop(0))
        follower.start()
        follower.join(1)
        assert not follower.is_alive()
        hub.deliver_due()
        while not hub.deliveries.empty():
            rid, ref = hub.deliveries.get_nowait()
            hub.deliver_one(rid, ref)
            hub.in_flight.discard((rid, ref))
        saved_before = store.load(RID)
        rows_before = copy.deepcopy(record.rows)
        notices = [item for item in saved_before["outbox"] if not item.get("to")]
        assert len(notices) == 2 and requester == [(item["ref"], item["text"]) for item in notices]
        assert all(item.get("delivered_at") for item in notices)

        edit_release.set()
        if owner is not None:
            owner.join(3)
            assert not owner.is_alive()
            assert not backlog_entered.is_set()
        else:
            assert backlog_entered.wait(3)
        assert not any(event.is_set() for event in release.values())
        latest = store.load(RID)
        assert not latest["card_dirty"] and root_edits == 3
        assert [answer["verdict"] for answer in latest["answers"].values()] == ["approved", "declined"]
        assert record.rows == rows_before and latest["events"] == saved_before["events"]
        assert latest["outbox"] == saved_before["outbox"]
        for ts in (rec["thread_ts"], "1.2"):
            blocks = [blocks for edit_ts, blocks, _ in slack.updates if edit_ts == ts][-1]
            assert blocks == core.cards.card_blocks(latest, 2, core.mode_for(latest))
        # The additional direct request made during the inline turn is queued after the backlog.
        if owner is not None:
            release[others[0]].set()
            assert backlog_entered.wait(3)
        assert root_edits == 3 and hub.redraw_jobs.qsize() == 1
    finally:
        edit_release.set()
        backlog_release.set()
        for event in release.values():
            event.set()
        hub.stop.set()
        if owner is not None:
            owner.join(5)
        for worker in workers:
            worker.join(5)
    assert not any(worker.is_alive() for worker in workers)


def test_record_press_conflict_rechecks_the_saved_version(hub, record, monkeypatch, slack):
    card()
    put = record.put
    first = True

    def concurrent_revision(rec, rev=None, media=None):
        nonlocal first
        if first:
            first = False
            current, current_rev = record.read(RID)
            current["versions"].append(dict(current["versions"][0], n=2))
            assert put(current, current_rev)
        return put(rec, rev, media)

    monkeypatch.setattr(record, "put", concurrent_revision)
    assert carried(hub, record, "approve", via="slack") == hub.REFUSED["stale"]
    saved = store.load(RID)
    assert len(saved["versions"]) == 2 and saved["decision"] is None
    assert not any(e.get("answer") for e in saved["events"])
    assert record.rows[0]["refused"] and not slack.updates


def test_record_redraw_conflict_keeps_new_row_answer(hub, record, monkeypatch, slack):
    card(kind="set")
    assert carried(hub, record, "p1:approve") is None
    first = True
    update = slackapi.update

    def later_row(ts, blocks, text, **kwargs):
        nonlocal first
        if first:
            first = False
            # A second decision lands while Slack has the previous card rendering.
            assert store.update(RID, lambda r: core.press(r, 1, "p2:decline", APPROVER)) == "ok"
        update(ts, blocks, text, **kwargs)

    monkeypatch.setattr(slackapi, "update", later_row)
    hub.try_refresh(RID)
    saved = store.load(RID)
    assert [a["verdict"] for a in saved["answers"].values()] == ["approved", "declined"]
    assert not saved["card_dirty"]
    assert "p2:decline" not in json.dumps(slack.updates[-1])
    assert "p3:approve" in json.dumps(slack.updates[-1])


def test_open_card_reminder_uses_current_assignments_oldest_first(team, slack, monkeypatch):
    team["team"]["riley"]["remind_open"] = True
    config.CONFIG.write_text(json.dumps(team))

    def stamp(minutes):
        return store.iso(NOW - timedelta(minutes=minutes))

    def add(num, minutes, *, status="pending", version=1, title="Review the card", **send):
        rec = card(f"AP-{num:04d}", status=status, title=title)
        rec["also"] = [{"version": 1, "user": USER, "sent_at": stamp(minutes), **send}]
        if version == 2:
            rec["versions"].append(dict(rec["versions"][0], n=2))
        store.save(rec)
        return rec

    answered = add(1, 600)
    add(2, 95, channel=DM, ts="2.2", at=stamp(3000), title="A & B\n<new>")
    add(3, 0, sent_at=None, handed={"at": stamp(1620)}, status="question", title="Send the draft")
    add(4, 15, channel=DM, ts="4.2", handed={"at": stamp(120)}, title="Review the screen")
    add(5, 600, user="UTEAM2")
    add(6, 600, version=2)
    add(7, 600, closed_at=stamp(5))
    add(8, 600, returned_at=stamp(5), handed={"at": stamp(600)})
    add(9, 600, handed_back_at=stamp(5))
    add(10, 600, status="approved")
    add(11, 0, sent_at=None, at=stamp(600))

    posts = []
    monkeypatch.setattr(slackapi, "permalink", lambda ts, channel_id: f"https://slack.test/{channel_id}/{ts}")
    monkeypatch.setattr(slackapi, "ephemeral", lambda user, text, ts, channel_id: posts.append((user, text, ts, channel_id)))
    listener.Listener().remind_open(answered, USER, DM, "1.3")
    [(user, text, ts, channel)] = posts
    assert (user, ts, channel) == (USER, "1.3", DM)
    assert text.splitlines()[1:] == [
        "• <https://slack.test/CTEST/3.1|AP-0003> Send the draft · 1d 3h",
        "• <https://slack.test/DTEAM1/4.2|AP-0004> Review the screen · 2h 0m",
        "• <https://slack.test/DTEAM1/2.2|AP-0002> A &amp; B / &lt;new&gt; · 1h 35m",
    ]


@pytest.mark.parametrize("route,opt_in", [("approve", True), ("approve", False), ("items", True), ("record", True)])
def test_slack_decision_reminder_uses_the_decision_thread_after_the_redraw(team, slack, monkeypatch, route, opt_in):
    if opt_in:
        team["team"]["riley"]["remind_open"] = True
    config.CONFIG.write_text(json.dumps(team))
    if route == "record":
        fake = FakeRecord()
        monkeypatch.setattr(store, "record", lambda: fake)
        config.forget_lists()

    rec = card(kind="batch" if route == "items" else None)
    send = {"version": 1, "user": USER, "name": "Riley", "sent_at": store.iso(), "channel": DM, "ts": "1.8"}
    rec["also"] = [send]
    store.save(rec)
    waiting = card("AP-0002")
    waiting["also"] = [dict(send, ts="2.8")]
    store.save(waiting)

    L = listener.Listener()
    events = []
    L.try_refresh = lambda rid, **kwargs: events.append("redraw")
    monkeypatch.setattr(slackapi, "permalink", lambda ts, channel_id: "https://slack.test/waiting")
    monkeypatch.setattr(slackapi, "ephemeral", lambda user, text, ts, channel_id: events.append((user, ts, channel_id)))

    if route == "record":
        scheduled = []
        L.later = scheduled.append
        expected_ts = "1.5"
        assert carried(L, fake, "approve", by=USER, via="slack",
                       detail={"channel": DM, "thread_ts": expected_ts}) is None
        [follow_up] = scheduled
    elif route == "items":
        expected_ts = "1.7"
        payload = press_payload(f"{RID}|1|items", user=USER)
        payload.update(channel={"id": DM}, container={"thread_ts": expected_ts, "message_ts": "1.8"})
        run(L.handle_click(payload))
        state = {"items0": {"items": {"selected_options": [{"value": "1"}]}}}
        submission = submit_payload(slack.views[-1]["private_metadata"], state, user=USER)
        run(L.handle_click(dict(submission, actions=[{"action_id": "items"}])))
        submission["view"]["private_metadata"] = slack.views[-1]["private_metadata"]
        response, follow_up = L.handle_submission(submission)
        assert response is None
    else:
        expected_ts = "1.8"
        payload = press_payload(f"{RID}|1|approve", user=USER)
        payload["container"] = {"channel_id": DM, "message_ts": expected_ts}
        follow_up = L.handle_click(payload)

    assert store.load(RID)["status"] == "approved" and not events
    follow_up()
    assert events == ["redraw"] + ([(USER, expected_ts, DM)] if opt_in else [])


def test_the_asker_hears_the_pod_dashboard_named_where_he_answered_there(hub, record):
    card()
    carried(hub, record, "approve")
    [yes] = asker_texts()
    assert "Sam approved it (button on the pod dashboard, Mon 12:00 pm)." in yes and "in Slack" not in yes


def test_answers_taken_while_the_hub_was_stopped_are_carried_out_in_the_order_taken(hub, record, slack):
    card()
    card(rid="AP-0002")
    first = taken(record, "remove")
    second = taken(record, "approve", rid="AP-0002", via="slack")
    third = taken(record, "approve", via="slack")   # after the Remove, nothing is left to decide
    hub.carry_waiting()
    removed = "You removed this one from your list, so there's nothing to decide."
    assert [hub.outcomes[a] for a in (first, second, third)] == [None, None, removed]
    assert store.load(RID)["status"] == "withdrawn" and store.load("AP-0002")["status"] == "approved"
    assert record.rows[2]["refused"] == removed and record.answers() == []
    assert slack.notices[-1] == removed


def test_giving_an_answer_carries_only_its_cards_waiting_answers(hub, record):
    card()
    other = "AP-0002"
    card(rid=other, kind="set")
    waiting_elsewhere = taken(record, "comment", words="A reply on another card")
    earlier_row = taken(record, "p1:approve", rid=other, via="slack")

    assert hub.give({"card": other, "version": 1, "via": "recorded", "what": "record", "key": "own-answer",
                     "detail": {"part": 2, "verdict": "declined", "where": "call"}}) == "ok"

    assert hub.outcomes[earlier_row] is None
    assert [answer["verdict"] for answer in store.load(other)["answers"].values()] == ["approved", "declined"]
    assert [answer["id"] for answer in record.answers()] == [waiting_elsewhere]
    hub.carry_waiting()
    assert not record.answers()


def test_slow_deputy_answer_is_saved_and_applied_by_the_next_pass(hub, hubbox, record, monkeypatch, capsys):
    card()
    hubbox.carrier = hub.give

    def time_out(rec, rev=None, media=None):
        assert rec["events"][-1]["answer"] == record.rows[-1]["id"]
        assert store.ANSWER_RECORD_TIMEOUT.get() == listener.CARRY_RECORD_TIMEOUT
        raise store.StoreError("The card update timed out.")

    with monkeypatch.context() as slow:
        slow.setattr(record, "put", time_out)
        cli.main(["call", RID, "--approve", "--why", "The check passed."])
    assert "Answer saved and being applied." in capsys.readouterr().out
    assert hub.answers_waiting.is_set()
    [answer] = record.answers()
    assert store.load(RID)["status"] == "pending"

    hub.carry_waiting()
    assert store.load(RID)["status"] == "approved"
    assert record.answer_status(answer["id"])[1]["carried_at"]


def test_deputy_answer_still_fails_when_the_record_cannot_save_it(hub, hubbox, record, monkeypatch, capsys):
    card()
    hubbox.carrier = hub.give

    def unavailable(answer):
        raise store.StoreError("The record is unavailable.")

    monkeypatch.setattr(record, "take", unavailable)
    with pytest.raises(SystemExit) as exc:
        cli.main(["call", RID, "--approve", "--why", "The check passed."])
    assert exc.value.code == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert "500" in output.err and "The record is unavailable." in output.err
    assert not record.rows
    assert not hub.answers_waiting.is_set()


def test_slow_card_does_not_block_another_card_or_reorder_its_own_rows(hub, record, monkeypatch):
    other = "AP-0002"
    card(kind="set")
    card(rid=other)
    first = taken(record, "p1:approve", via="slack")
    second = taken(record, "p2:decline", via="slack")
    independent = taken(record, "approve", rid=other)
    started = threading.Event()
    release = threading.Event()
    independent_done = threading.Event()
    second_done = threading.Event()
    carry = hub.carry

    def carry_answer(answer):
        if answer["id"] == first:
            started.set()
            assert release.wait(5)
        result = carry(answer)
        if answer["id"] == independent:
            independent_done.set()
        if answer["id"] == second:
            second_done.set()
        return result

    monkeypatch.setattr(hub, "carry", carry_answer)
    thread = threading.Thread(target=hub.carrier)
    thread.start()
    try:
        assert started.wait(5)
        assert independent_done.wait(3)
        assert [answer["id"] for answer in record.answers()] == [first, second]
        release.set()
        assert second_done.wait(3)
        rec = store.load(RID)
        assert [event["answer"] for event in rec["events"] if event.get("answer")] == [first, second]
        assert [row["verdict"] for row in rec["answers"].values()] == ["approved", "declined"]
    finally:
        release.set()
        hub.stop.set()
        hub.answers_waiting.set()
        thread.join(5)
    assert not thread.is_alive()


def test_failed_first_answer_is_retried_before_the_next_row(hub, record, monkeypatch):
    card(kind="set")
    first = taken(record, "p1:approve")
    second = taken(record, "p2:decline")
    calls = []
    done = threading.Event()
    carry = hub.carry

    def carry_answer(answer):
        aid = answer["id"]
        calls.append(aid)
        if calls == [first]:
            raise store.StoreError("record temporarily unavailable")
        result = carry(answer)
        if aid == second:
            done.set()
        return result

    monkeypatch.setattr(listener, "CARRY_RETRY_SECONDS", 0.05)
    monkeypatch.setattr(hub, "carry", carry_answer)
    thread = threading.Thread(target=hub.carrier)
    thread.start()
    try:
        assert done.wait(3)
        assert calls == [first, first, second]
        assert record.answers() == []
    finally:
        hub.stop.set()
        hub.answers_waiting.set()
        thread.join(5)
    assert not thread.is_alive()


def test_carrier_recovers_when_waiting_answers_read_fails(hub, record, monkeypatch):
    card()
    aid = taken(record, "approve")
    read = record.answers
    reads = 0
    done = threading.Event()
    carry = hub.carry

    def answers(card=None):
        nonlocal reads
        reads += 1
        if reads == 1:
            raise KeyError("answers")
        return read(card)

    def carry_answer(answer):
        result = carry(answer)
        done.set()
        return result

    monkeypatch.setattr(record, "answers", answers)
    monkeypatch.setattr(hub, "carry", carry_answer)
    monkeypatch.setattr(listener, "CARRY_RETRY_SECONDS", 0.05)
    thread = threading.Thread(target=hub.carrier)
    thread.start()
    try:
        assert done.wait(3)
        assert thread.is_alive()
        assert reads >= 2
        assert read() == []
        assert [event["answer"] for event in store.load(RID)["events"] if event.get("answer")] == [aid]
    finally:
        hub.stop.set()
        hub.answers_waiting.set()
        thread.join(5)
    assert not thread.is_alive()


def test_a_saved_old_choice_gets_a_refusal_and_the_new_choice_keeps_its_version(hub, record, slack):
    card(kind="choice")
    first = taken(record, "pick:0", n=1, via="slack")

    def revise(rec):
        latest = copy.deepcopy(rec["versions"][-1])
        latest["n"] = 2
        latest["card"]["options"].reverse()
        rec["versions"].append(latest)

    store.update(RID, revise)
    second = taken(record, "pick:0", n=2)
    hub.carry_waiting()

    assert record.rows[0]["refused"] == listener.Listener.REFUSED["stale"]
    assert slack.notices == [listener.Listener.REFUSED["stale"]]
    assert hub.outcomes[first] == listener.Listener.REFUSED["stale"]
    rec = store.load(RID)
    assert rec["decision"]["version"] == 2
    assert [event["answer"] for event in rec["events"] if event.get("answer")] == [second]


def test_a_refusal_the_records_write_makes_is_marked_on_the_answer(hub, record):
    card()
    aid = taken(record, "approve")
    real_put = record.put

    def refusing(rec, rev=None, media=None):
        raise store.Refused("put_card: AP-0001 asks for a pick; an approval of it must name the option chosen.")
    record.put = refusing
    hub.carry_waiting()
    record.put = real_put
    assert record.rows[0]["refused"].startswith("put_card: AP-0001 asks for a pick") and hub.outcomes[aid]


def test_an_answer_on_a_card_taken_out_of_the_store_is_refused_and_the_next_is_carried_out(hub, record):
    card()
    card(rid="AP-0002")
    gone = taken(record, "approve")
    record.delete(RID)
    taken(record, "approve", rid="AP-0002")
    hub.carry_waiting()
    assert record.rows[0]["refused"] == hub.REFUSED["gone"] and hub.outcomes[gone] == hub.REFUSED["gone"]
    assert store.load("AP-0002")["status"] == "approved"


def test_a_teammates_answer_on_a_handed_card_counts_as_theirs(hub, record):
    card()
    assert carried(hub, record, "hand:riley") is None
    hub.sweep()   # sends the hand-off to Riley
    assert carried(hub, record, "approve", by=USER, via="slack") is None
    rec = store.load(RID)
    assert rec["status"] == "approved" and rec["decision"]["by"] == USER


def test_a_change_writes_what_slacks_change_box_writes_and_posts_the_words(hub, record, slack):
    card()
    assert carried(hub, record, "change", words="Make it $200.") is None
    rec = store.load(RID)
    assert rec["status"] == "revising" and rec["events"][-1]["kind"] == "feedback" and rec["events"][-1]["answer"] == 1
    assert slack.notes[-1] == ("1.1", "✏️ Sam asked for a change:\n> Make it $200.")


def test_a_dashboard_change_matches_slacks_change_box(team, slack, monkeypatch):
    card()
    values = {"words": {"words": {"value": "Make it $200."}}}
    answer, follow = listener.Listener().handle_submission(submit_payload(f"{RID}|1|change", values))
    follow()
    from_slack, said = store.load(RID), asker_texts()
    fake = FakeRecord()
    monkeypatch.setattr(store, "record", lambda: fake)
    card()
    L = listener.Listener()
    L.later = lambda follow_up: follow_up()
    carried(L, fake, "change", words="Make it $200.", via="slack")
    assert without_refs(store.load(RID)) == without_refs(from_slack)
    assert asker_texts() == said


@pytest.mark.parametrize("what,verdict", [("approve", "approved"), ("decline", "declined")])
def test_a_yes_or_no_with_a_note_is_the_press_then_his_reply_in_one_write(hub, record, what, verdict, slack):
    card()
    assert carried(hub, record, what, words="Watch the cap.") is None
    rec = store.load(RID)
    assert rec["status"] == verdict and [e["kind"] for e in rec["events"][-2:]] == ["decision", "comment"]
    assert slack.notes[-1] == ("1.1", "💬 Sam replied on the card:\n> Watch the cap.")


def test_pick_which_takes_the_items_ticked(hub, record):
    card(kind="batch")
    assert carried(hub, record, "items", items=[1, 3]) is None
    assert store.load(RID)["decision"]["items"] == [1, 3]


def test_sleep_and_wake_from_the_record(hub, record, slack):
    before = card()
    until = store.iso(NOW + timedelta(hours=1))
    assert carried(hub, record, "sleep", until_at=until) is None
    rec = store.load(RID)
    assert rec["sleep"]["until"] == until and rec["deadline"] == before["deadline"] and not slack.updates
    assert carried(hub, record, "wake") is None and "sleep" not in store.load(RID)


# ---------- answers the hub gives ----------

def test_a_deadline_passing_is_the_hubs_own_answer_through_the_record(hub, record, monkeypatch):
    card()
    monkeypatch.setattr(store, "now", lambda: NOW + timedelta(days=3))
    hub.sweep()
    [row] = record.rows
    assert (row["via"], row["what"], row["key"]) == ("timer", "expire", f"expire:{RID}:{store.iso(NOW + timedelta(days=2))}")
    rec = store.load(RID)
    assert rec["status"] == "expired" and rec["events"][-1] == dict(rec["events"][-1], kind="expired", answer=row["id"])
    hub.sweep()
    assert len(record.rows) == 1   # the same deadline is one answer


def test_a_hand_off_not_answered_in_time_comes_back_through_the_record(hub, record, monkeypatch):
    card()
    carried(hub, record, "hand:riley")
    hub.sweep()
    _, send = latest()
    monkeypatch.setattr(store, "now", lambda: store.parse(send["return_at"]) - timedelta(hours=1))
    hub.sweep()
    monkeypatch.setattr(store, "now", lambda: store.parse(send["return_at"]) + timedelta(minutes=1))
    hub.sweep()
    row = record.rows[-1]
    assert (row["via"], row["what"]) == ("timer", "return") and row.get("carried")
    assert store.load(RID)["events"][-1]["kind"] == "returned"


@pytest.mark.parametrize("send_action", ["send_to_approver", "send_to_sam"])
def test_handoff_actions_are_carried_out_from_the_record(hub, record, slack, send_action):
    card()
    assert "send_to_approver" not in store.load(RID)["versions"][0]["views"]
    carried(hub, record, "hand:riley")
    hub.sweep()
    rec, send = latest()
    assert rec["versions"][0]["views"]["send_to_approver"]["private_metadata"] == f"{RID}|1|send_to_approver"
    assert carried(hub, record, "snooze_handoff", via="slack", by=USER) is None
    assert record.rows[-1].get("carried") and latest()[1]["snoozed_count"] == 1
    assert carried(hub, record, "snooze_handoff", via="slack", by=USER) == "This card has already used its extra workday."
    assert carried(hub, record, send_action, via="slack", by=USER, words="Check the revised total.") is None
    assert record.rows[-1].get("carried") and latest()[1]["return_note"] == "Check the revised total."


@pytest.mark.parametrize("from_stdin", [False, True])
def test_the_deputys_call_is_taken_by_the_record_and_carried_out_by_the_hub(hub, record, monkeypatch, capsys, from_stdin):
    card()
    monkeypatch.setattr(store, "keeps_answers", lambda: True)
    monkeypatch.setattr(store, "give", hub.give)
    why = "Inside the test's budget."
    if from_stdin:
        monkeypatch.setattr(sys, "stdin", StringIO(f"  {why}\n"))
    cli.main(["call", RID, "--approve", "--why", "-" if from_stdin else why])
    [row] = record.rows
    assert (row["via"], row["what"], row["session"], row["words"]) == ("deputy", "call:approve", "sid-dep", why)
    rec = store.load(RID)
    assert rec["status"] == "approved" and rec["decision"]["where"] == "deputy"
    assert "approved for Sam" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        cli.main(["call", RID, "--his", "--why", "Again."])
    assert "Not recorded: it is already decided (approved)." in capsys.readouterr().err


def test_a_carried_bounce_redraws_existing_messages_without_waiting_for_the_sweep(hub, record, slack):
    rec = card()
    rec["versions"].append(dict(rec["versions"][0], n=2, copy_ts="1.2"))
    store.save(rec)
    scheduled = []
    hub.later = scheduled.append
    assert carried(hub, record, "call:bounce", n=2, via="deputy", words="The proof is missing.") is None
    before = store.load(RID)
    rows = copy.deepcopy(record.rows)
    assert before["status"] == "bounced" and before["card_dirty"] and len(scheduled) == 1
    assert not slack.updates and not slack.posts
    scheduled.pop()()
    after = store.load(RID)
    assert not after["card_dirty"] and not slack.posts
    assert after["events"] == before["events"] and after["outbox"] == before["outbox"] and record.rows == rows
    assert [ts for ts, _, _ in slack.updates] == [rec["thread_ts"], "1.2"]
    for _, blocks, _ in slack.updates:
        assert blocks == core.cards.card_blocks(after, 2, core.mode_for(after))


def test_an_answer_an_agent_records_is_taken_by_the_record(hub, record, monkeypatch, capsys):
    card()
    monkeypatch.setattr(store, "keeps_answers", lambda: True)
    monkeypatch.setattr(store, "give", hub.give)
    cli.main(["record", RID, "--declined", "--words", "No, not this month.", "--where", "agent chat"])
    [row] = record.rows
    assert row["detail"] == {"where": "agent chat", "verdict": "declined"} and row["words"] == "No, not this month."
    assert store.load(RID)["status"] == "declined"
    assert capsys.readouterr().out.strip() == f"{RID} recorded as declined (agent chat)."


def test_a_yes_a_teammate_already_gave_is_recorded_as_theirs(team, hub, record, monkeypatch, capsys):
    monkeypatch.setattr(store, "keeps_answers", lambda: True)
    monkeypatch.setattr(store, "give", hub.give)
    config.CONFIG.write_text(json.dumps(dict(team, team_answers_any=True)))
    config.forget_lists()
    card()
    words = ["--words", "Yes you can send that", "--where", "https://example.com/1"]
    with pytest.raises(SystemExit):
        cli.main(["record", RID, "--approved", "--by", "unknown", *words])
    assert "configured names: morgan, riley, sam" in capsys.readouterr().err
    cli.main(["record", RID, "--approved", "--by", "Riley", *words])
    assert record.rows[-1]["detail"]["said_by"] == USER
    rec = store.load(RID)
    assert (rec["status"], rec["decision"]["by"], rec["decision"]["words"]) == ("approved", USER, "Yes you can send that")
    assert core.answerer(rec, rec["decision"]) == "Riley"


def test_a_teammate_the_deputy_added_is_recorded_before_their_copy_goes_and_never_gets_it(team, hub, record, slack, monkeypatch):
    card()
    carried(hub, record, "call:his", via="deputy", words="Riley's to answer.", detail={"live": True, "also": "riley"})
    assert not latest()[1].get("sent_at")
    rec = store.load(RID)
    assert core.record_answer(rec, "approved", "Yes you can send that", "https://example.com/1", said_by=USER) == "ok"
    store.save(rec)
    assert core.answerer(rec, rec["decision"]) == "Riley" and "Riley" in to(RID)[-1]["text"]
    monkeypatch.setattr(store, "now", lambda: NOW + timedelta(hours=6))
    hub.sweep()
    assert latest()[1].get("skipped") and not slack.opens


def test_a_teammate_who_cant_answer_the_card_cant_be_recorded_as_its_answer(hub):
    rec = card()
    assert core.record_answer(rec, "approved", "Yes", "agent chat", said_by=USER) == "only Sam can answer this card"
    assert rec["status"] == "pending"


def test_auto_approval_is_switched_only_by_the_approver_where_the_record_keeps_it(hub, record, monkeypatch, capsys):
    monkeypatch.setattr(store, "keeps_answers", lambda: True)
    with pytest.raises(SystemExit):
        cli.main(["deputy", "--dry-run"])
    assert "Only Sam switches auto-approval, with the button on the morning summary" in capsys.readouterr().err
    assert record.deputy["live"] is True


# ---------- what the hub hears from the record ----------

def test_the_hub_carries_out_what_waits_when_it_starts_and_as_each_card_changes(hub, record, monkeypatch):
    card()
    taken(record, "approve")
    events = iter([(10, None), (11, {"thing": RID, "kind": "approval", "pod": None})])

    def stream(after=None):
        for item in events:
            yield item
        hub.stop.set()
    record.changes = stream
    hub.hear()
    assert hub.answers_waiting.is_set()
    hub.stop.clear()
    hub.answers_waiting.wait(0)
    hub.carry_waiting()
    assert store.load(RID)["status"] == "approved"


def test_list_change_invalidates_an_inflight_read_without_blocking_the_event_reader(hub, record, monkeypatch):
    who = record.who
    read_started = threading.Event()
    release_read = threading.Event()
    wake_received = threading.Event()
    calls = 0

    def read_who():
        nonlocal calls
        calls += 1
        result = who()
        if calls == 1:
            read_started.set()
            assert release_read.wait(5)
        else:
            result["team"] = {}
            result["team_order"] = []
        return result

    def stream(after=None):
        yield 10, {"thing": None, "kind": "team"}
        yield 11, {"thing": RID, "kind": "approval", "what": "answer taken"}
        wake_received.set()
        hub.stop.set()

    config.forget_lists()
    monkeypatch.setattr(record, "who", read_who)
    monkeypatch.setattr(record, "changes", stream, raising=False)
    reader = threading.Thread(target=config.lists)
    reader.start()
    hearer = threading.Thread(target=hub.hear)
    try:
        assert read_started.wait(3)
        hearer.start()
        assert wake_received.wait(3)
        assert hub.answers_waiting.is_set()
    finally:
        release_read.set()
        hub.stop.set()
        reader.join(5)
        if hearer.ident is not None:
            hearer.join(5)
    assert not reader.is_alive() and not hearer.is_alive()
    assert config.lists()["team"] == {}
    assert calls == 2


def test_a_line_said_in_a_cards_thread_reads_the_thread_now(hub, record):
    """The record keeps a card's Slack thread on the card, so a line there is a change to the card that says "said".
    On November 22, 2026, when the hub read a thread at once only on a change to a thread, five of his lines waited
    up to two hours for the rotation."""
    rec = card()
    events = iter([(10, None), (11, {"thing": RID, "kind": "approval", "pod": None, "what": "new version"}),
                   (12, {"thing": RID, "kind": "approval", "pod": None, "what": "said"})])

    def stream(after=None):
        for event_id, change in events:
            yield event_id, change
            if event_id == 11:
                assert not hub.poke   # a change to the card that is no line reads nothing
        hub.stop.set()
    record.changes = stream
    hub.hear()
    assert not hub.poke   # the event reader never waits on a record read before waking the carrier
    assert hub.record_notices == {None, RID}
    hub.read_record_notice()
    hub.read_record_notice()
    assert hub.poke == {(CHANNEL, rec["thread_ts"])}
    assert hub.answers_waiting.is_set()


def test_after_a_restart_the_most_recently_active_cards_threads_are_read_first(hub, record, slack, monkeypatch):
    """Every thread is due at once when the hub starts; the cards in conversation go first, not in card-number order."""
    for minutes, rid in enumerate(("AP-0001", "AP-0002", "AP-0003", "AP-0004", "AP-0005")):
        card(rid)
        store.update(rid, lambda r: r["events"].append({"kind": "ack", "at": store.iso(NOW + timedelta(minutes=minutes))}))
    store.update("AP-0002", lambda r: r["events"].append({"kind": "comment", "at": store.iso(NOW + timedelta(hours=1))}))
    monkeypatch.setattr(listener, "POLL_BUDGET_PER_MIN", 36)   # three threads a round
    read = []
    monkeypatch.setattr(hub, "poll_thread", lambda rec, send=None: read.append(rec["id"]))
    hub.poll_once()
    assert read == ["AP-0002", "AP-0005", "AP-0004"]


def test_watched_rechecks_cutoff_and_old_thread_signal_on_same_snapshot(hub, monkeypatch):
    rec = card()
    rec["events"] = [{"at": store.iso(NOW - timedelta(days=listener.WATCH_DAYS, seconds=-1))}]
    snapshot = [rec]
    monkeypatch.setattr(store, "all_records", lambda **kw: snapshot)
    assert hub.watched() == [rec]
    monkeypatch.setattr(store, "now", lambda: NOW + timedelta(seconds=2))
    assert hub.watched() == []
    key = (config.card_target(rec)["channel"], rec["thread_ts"])
    signalled = {key: None}
    assert hub.watched(signalled) == []
    assert signalled[key] == (rec, None)


def test_the_summary_shows_the_switch_when_the_record_says_auto_approval_changed(hub, record, monkeypatch, slack):
    digest._save_state({"ts": "5.0", "posted_at": store.iso(NOW), "date": "2026-01-12"})
    blocks = [{"type": "section", "block_id": "s"}, digest._switch(True)]
    monkeypatch.setattr(slackapi, "history", lambda oldest, **kw: [{"ts": "5.1", "blocks": blocks, "text": "summary"}])
    hub.lists_changed()
    assert not slack.updates   # the first look only learns where it stands
    record.deputy = dict(record.deputy, live=False, live_since=None)
    hub.lists_changed()
    [(ts, drawn, _)] = slack.updates
    assert ts == "5.1" and drawn[-1]["elements"][0]["value"] == "deputy|0|live"
    assert drawn[-2]["block_id"] == "deputy-mode" and "paused by Sam" in drawn[-2]["elements"][0]["text"]


def test_startup_reconciles_stale_deputy_summary_without_toggling(hub, record, monkeypatch, slack):
    """ST-20109: if the record saved live=True while the SSE stream was down, the first lists_changed() reconciles
    the stale Slack summary button in place and stays a no-op once it matches."""
    digest._save_state({"ts": "5.0", "posted_at": store.iso(NOW), "date": "2026-01-12"})
    stale_blocks = [{"type": "section", "block_id": "s"}, digest._switch(False)]
    monkeypatch.setattr(slackapi, "history", lambda oldest, **kw: [{"ts": "5.1", "blocks": stale_blocks, "text": "summary"}])
    record.deputy = dict(record.deputy, live=True, live_since=store.iso(NOW))
    hub.lists_changed()
    [(ts, drawn, _)] = slack.updates
    assert ts == "5.1"
    assert drawn[-1]["block_id"] == "deputy" and drawn[-1]["elements"][0]["value"] == "deputy|0|pause"
    assert drawn[-1]["elements"][0]["text"]["text"] == "Pause auto-approval"
    assert drawn[-2]["block_id"] == "deputy-mode" and "turned on by Sam" in drawn[-2]["elements"][0]["text"]


def test_changes_stream_uses_cards_path_and_rejects_html_redirect(monkeypatch):
    """ST-20109: Record.changes() uses /api/pod/cards/changes and fails loudly with StoreError on HTML/Access redirects."""
    seen_urls = []

    class _HtmlResp:
        headers = {"Content-Type": "text/html; charset=UTF-8"}
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return b"<!DOCTYPE html><html><title>Sign in</title></html>"

    def fake_urlopen(req, timeout=60):
        seen_urls.append(req.full_url)
        return _HtmlResp()

    monkeypatch.setattr(store.urllib.request, "urlopen", fake_urlopen)
    rec = store.Record("https://pods.example.invalid", "tok")
    with pytest.raises(store.StoreError, match="HTML"):
        list(rec.changes())
    assert seen_urls == ["https://pods.example.invalid/api/pod/cards/changes"]


# ---------- who may answer, and the pop-ups ----------

def test_who_may_answer_and_each_teammates_hours_come_from_the_record(record, monkeypatch):
    s = config.file_settings()
    s["team"]["justin"] = {"user": USER, "quiet": ["18:00", "05:00"], "remind_open": True}
    s["team"]["joey"] = {"user": "UFORMER", "remind_open": True}
    config.CONFIG.write_text(json.dumps(s))
    hours = {"name": "Justin", "days": [1, 2, 3, 4, 5], "from": "09:00:00", "to": "18:00:00", "zone": "America/Chicago",
             "list_at": "12:00:00", "local_now": "2026-01-12T06:00:00-06:00", "inside": False}
    record.who = lambda: {"channel": "CREC", "approver": "UREC", "approver_name": "Amir", "approvers": {},
                          "team_answers_any": False, "team": {"joey": {"user": "UTEAM2", "name": "Joey", "hours": None},
                                                              "justin": {"user": USER, "name": "Justin", "hours": hours}},
                          "team_order": ["justin", "joey"], "deputy": None}
    config.forget_lists()
    held = config.settings()
    assert (held["channel"], held["approver"], held["approver_name"]) == ("CREC", "UREC", "Amir")
    assert list(held["team"]) == ["justin", "joey"]
    assert held["team"]["justin"] == {"user": USER, "name": "Justin", "work": ["09:00:00", "18:00:00"],
                                      "quiet": ["18:00:00", "09:00:00"], "days": [1, 2, 3, 4, 5],
                                      "zone": "America/Chicago", "remind_open": True}
    assert held["team"]["joey"] == {"user": "UTEAM2", "name": "Joey"}


def test_a_hand_off_waits_by_the_teammates_hours_in_the_record(hub, record, team):
    # Riley works Tuesday to Saturday, 10 to 4 in New York; it is Monday 7 am there.
    team["team"]["riley"]["hours"] = {"days": [2, 3, 4, 5, 6], "from": "10:00", "to": "16:00", "zone": "America/New_York"}
    config.CONFIG.write_text(json.dumps(team))
    config.forget_lists()
    card()
    carried(hub, record, "hand:riley")
    _, send = latest()
    assert send["send_after"] == "2026-01-13T10:00:00-05:00"
    assert send["return_at"] == "2026-01-13T13:00:00-05:00"


def test_startup_rechecks_missing_views_after_record_recovers(hub, record, monkeypatch):
    card()
    record.cards[RID][1]["versions"][0].pop("views")
    waits = []
    original = store.all_records

    def read(**kwargs):
        if not waits:
            raise store.StoreError("record temporarily unavailable")
        return original(**kwargs)

    monkeypatch.setattr(store, "all_records", read)
    monkeypatch.setattr(hub.stop, "wait", waits.append)
    hub.keep_views()
    assert waits == [30]
    assert "views" in record.read(RID)[0]["versions"][0]


def test_each_version_is_kept_with_every_pop_up_its_buttons_open(hub, record):
    card(kind="batch")
    v = record.read(RID)[0]["versions"][0]
    items = len(v["card"]["items"])
    assert {"see", "change", "items", *(f"items:{k}" for k in range(items + 1))} <= set(v["views"])
    assert v["views"]["items:2"]["submit"]["text"].endswith("2")
    assert v["views"]["see"]["private_metadata"] == f"{RID}|1|see"
    record.cards[RID][1]["versions"][0].pop("views")
    hub.keep_views()
    assert "views" in record.read(RID)[0]["versions"][0]


def test_team_lists_the_hand_to_menu_in_its_order(team, capsys):
    cli.main(["team"])
    assert json.loads(capsys.readouterr().out) == [{"user": USER, "name": "Riley"}, {"user": "UTEAM2", "name": "Morgan"}]


def test_a_hub_reaches_its_record_with_the_token_its_own_settings_name():
    """The token is read from this machine's own settings: the full settings ask the record who may answer, which
    needs the token, so reading it through them never ended (the first start of a hub on this branch, November 21)."""
    held = json.loads(config.CONFIG.read_text())
    config.CONFIG.write_text(json.dumps(held | {"hub": "testbox", "hub_url": "http://127.0.0.1:1",
                                                "record_url": "http://127.0.0.1:2", "record_token": "made-up"}))
    store._record.clear()
    assert store.record().token == "made-up"


# ---------- a comment typed on the pod dashboard ----------

def posting(slack, monkeypatch, refuse=None):
    """Slack's note answering with its post's id, as the real one does; or refusing, in Slack's own error."""
    def note(ts, text, **kw):
        if refuse:
            raise slackapi_error(refuse)
        slack.notes.append((ts, text))
        return f"9.{len(slack.notes)}"
    monkeypatch.setattr(slackapi, "note", note)


def reply_item(rec, kind="feedback"):
    return next(i for i in rec["outbox"] if i["kind"] == kind and not i.get("to"))


def deliver_reply(minutes_ago=0):
    at = store.iso(store.now() - timedelta(minutes=minutes_ago))
    store.update(RID, lambda r: reply_item(r).update(delivered_at=at))


def slackapi_error(code):
    from slack_sdk.errors import SlackApiError
    return SlackApiError("The request to the Slack API failed.", {"ok": False, "error": code})


def test_a_comment_is_posted_in_the_thread_and_reaches_the_asker_as_his_reply(hub, record, slack, monkeypatch):
    card()
    posting(slack, monkeypatch)
    assert carried(hub, record, "comment", words="why does this need a backend change?") is None
    rec = store.load(RID)
    assert slack.notes[-1] == ("1.1", "💬 Sam replied on the card:\n> why does this need a backend change?")
    reply = rec["events"][-1]
    assert (reply["kind"], reply["ts"], reply["via"], reply["answer"]) == ("feedback", "9.1", "dashboard", 1)
    assert rec["status"] == "revising" and reply_item(rec)["react_ts"] == "9.1"
    [said] = asker_texts()
    assert "replied on the pod dashboard" in said and "why does this need a backend change?" in said
    assert record.rows[0]["carried"]


@pytest.mark.parametrize("quote,thread", [("reply_to", "1.1"), ("unresolved_reply_to", None), ("reply_event", "1.1")])
def test_a_personal_reply_keeps_the_signed_round_and_open_question(hub, record, slack, monkeypatch, quote, thread):
    card()
    question = {"text": "What budget should we use?"}

    def waiting(rec):
        rec.update(status="question", open_question=question, thread_ts=thread)
        rec["versions"].append({**rec["versions"][0], "n": 2})

    store.update(RID, waiting)
    posting(slack, monkeypatch)
    monkeypatch.setattr(hub, "copy_to_source", lambda *_: pytest.fail("Copied a personal reply to the source thread"))
    monkeypatch.setattr(core, "conversation_send", lambda *_: pytest.fail("Forwarded a personal reply to the delegate"))
    detail = {quote: 42, "recipients": ["M-7"], "named_recipients": ["M-7"]}
    aid = taken(record, "comment", n=1, words="Can you check the dates?", detail=detail)
    hub.carry_waiting()
    hub.carry_waiting()

    rec = store.load(RID)
    assert hub.outcomes[aid] is None and record.rows[0]["carried"] and record.rows[0]["detail"] == detail
    assert rec["status"] == "question" and rec["open_question"] == question and rec["decision"] is None
    [reply] = [event for event in rec["events"] if event.get("answer") == aid]
    assert (reply["kind"], reply["version"], reply["ts"], reply["actor"], reply["text"]) == (
        "comment", 1, "9.1" if thread else None, APPROVER, "Can you check the dates?")
    item = reply_item(rec, "comment")
    assert rec["events"][item["decision_event"]] == reply
    assert slack.notes == ([(thread, "💬 Sam replied on the card:\n> Can you check the dates?")] if thread else [])


def test_an_untargeted_comment_answers_the_open_question(hub, record, slack, monkeypatch):
    card()
    store.update(RID, lambda rec: rec.update(status="question", open_question={"text": "What budget should we use?"}))
    posting(slack, monkeypatch)
    assert carried(hub, record, "comment", words="$500") is None
    rec = store.load(RID)
    assert rec["status"] == "revising" and rec["open_question"] is None
    reply = rec["events"][reply_item(rec, "answer")["decision_event"]]
    assert (reply["kind"], reply["version"], reply["ts"], reply["text"]) == ("answer", 1, "9.1", "$500")


def test_a_comments_pictures_are_posted_under_his_words_and_given_to_the_asker(hub, record, slack, monkeypatch):
    """The pod dashboard's comment with pictures (its rule 18.12): each fetched from the record by its name, sent as
    the hub's own file, shown in the same post under his words; the asker gets each one's address with his reply. A
    comment of pictures alone has no quote."""
    card()
    png, jpg = "a" * 64 + ".png", "b" * 64 + ".jpg"
    uploads, posts = [], []
    monkeypatch.setattr(slackapi, "upload_private_picture",
                        lambda data, name, title: uploads.append((data, name, title)) or f"F{len(uploads)}")

    def post(blocks, text, thread_ts=None, **kw):
        posts.append((thread_ts, text, blocks))
        return f"9.{len(posts)}"
    monkeypatch.setattr(slackapi, "post", post)
    assert carried(hub, record, "comment", words="this screen", detail={"pictures": [png, jpg]}) is None
    assert uploads == [(b"picture " + png.encode(), png, "Picture 1"), (b"picture " + jpg.encode(), jpg, "Picture 2")]
    text = "💬 Sam replied on the card:\n> this screen"
    assert posts == [("1.1", text, [{"type": "section", "text": {"type": "mrkdwn", "text": text}},
                                    {"type": "image", "slack_file": {"id": "F1"}, "alt_text": "Picture 1"},
                                    {"type": "image", "slack_file": {"id": "F2"}, "alt_text": "Picture 2"}])]
    reply = store.load(RID)["events"][-1]
    assert (reply["ts"], reply["text"], reply["answer"]) == ("9.1", "this screen", 1)
    [said] = asker_texts()
    assert f"With it, 2 pictures of his: open with `pd picture {png}`, open with `pd picture {jpg}`" in said
    assert "http://record.test/pictures/" not in said
    assert carried(hub, record, "comment", words="", detail={"pictures": [png]}) is None
    assert posts[-1][1] == "💬 Sam replied on the card:" and len(posts[-1][2]) == 2


def test_a_comments_videos_link_to_the_card_without_uploading_to_slack(hub, record, slack, monkeypatch):
    """A comment with .mp4/.mov attachments uploads only images to Slack and appends a link to the card on
    public_record_url (falling back to store.record().url), never fetching video bytes or calling image upload."""
    card()
    png = "a" * 64 + ".png"
    mp4 = "b" * 64 + ".mp4"
    mov = "c" * 64 + ".mov"
    fetched, uploads, posts = [], [], []
    real_picture = record.picture
    monkeypatch.setattr(record, "picture", lambda name: fetched.append(name) or real_picture(name))
    monkeypatch.setattr(slackapi, "upload_private_picture",
                        lambda data, name, title: uploads.append((name, title)) or f"F{len(uploads)}")

    def post(blocks, text, thread_ts=None, **kw):
        posts.append((thread_ts, text, blocks))
        return f"9.{len(posts)}"
    monkeypatch.setattr(slackapi, "post", post)
    posting(slack, monkeypatch)

    # 1) Mixed image + video, falling back to store.record().url when public_record_url is unset
    assert carried(hub, record, "comment", words="look at this clip", detail={"pictures": [png, mp4]}) is None
    assert fetched == [png] and uploads == [(png, "Picture 1")]
    expected_link = f"▶️ <http://record.test/#/thing/{RID}|Watch video on the card>"
    assert posts[-1][1] == f"💬 Sam replied on the card:\n> look at this clip\n{expected_link}"
    assert [b["type"] for b in posts[-1][2]] == ["section", "image"]
    said_mixed = asker_texts()[-1]
    assert f"open with `pd picture {png}`" in said_mixed and f"open with `pd picture {mp4}`" in said_mixed
    assert "http://record.test/pictures/" not in said_mixed

    # 2) Video-only comment with public_record_url configured: uses slackapi.note, never calls upload_private_picture
    s = json.loads(config.CONFIG.read_text())
    s["public_record_url"] = "https://dashboard.example/"
    config.CONFIG.write_text(json.dumps(s))
    fetched.clear()
    uploads.clear()
    assert carried(hub, record, "comment", words="two clips", detail={"pictures": [mp4, mov]}) is None
    assert fetched == [] and uploads == []
    assert slack.notes[-1] == ("1.1", f"💬 Sam replied on the card:\n> two clips\n▶️ <https://dashboard.example/#/thing/{RID}|Watch 2 videos on the card>")
    said_videos = asker_texts()[-1]
    assert f"open with `pd picture {mp4}`" in said_videos and f"open with `pd picture {mov}`" in said_videos
    assert "http://record.test/pictures/" not in said_videos


def test_long_words_go_in_sections_slack_takes_whole():
    text = "\n".join(["a" * 2000, "b" * 2000, "c" * 7000])
    parts = listener.sections(text)
    assert all(len(part) <= 2900 for part in parts) and "".join(parts).replace("\n", "") == text.replace("\n", "")


class HubKilled(BaseException):
    """The hub's process ending mid-pass (a restart): nothing in the hub catches it, and nothing in its memory lives on."""


def comment_write_fails_once(record, monkeypatch, failure):
    """The record's write fails once, between the comment's post and its write, then works."""
    put = record.put

    def fails(rec, rev=None, media=None):
        monkeypatch.setattr(record, "put", put)
        raise failure
    monkeypatch.setattr(record, "put", fails)


def test_a_comment_whose_write_fails_after_its_post_is_posted_once_and_written_on_the_next_pass(hub, record, slack,
                                                                                               monkeypatch):
    card()
    posting(slack, monkeypatch)
    comment_write_fails_once(record, monkeypatch, store.StoreError("the pod dashboard didn't answer"))
    aid = taken(record, "comment", words="why does this need a backend change?")
    with pytest.raises(store.StoreError):
        hub.carry_waiting()
    assert len(slack.notes) == 1 and not record.rows[0].get("carried") and store.comment_post(aid) == "9.1"
    hub.carry_waiting()
    assert len(slack.notes) == 1 and hub.outcomes[aid] is None and record.rows[0]["carried"]
    assert store.load(RID)["events"][-1]["ts"] == "9.1" and store.comment_post(aid) is None


def test_a_comment_whose_hub_restarts_between_its_post_and_its_write_is_posted_once(record, slack, monkeypatch):
    card()
    png = "a" * 64 + ".png"
    uploads, posts = [], []
    monkeypatch.setattr(slackapi, "upload_private_picture",
                        lambda data, name, title: uploads.append(name) or f"F{len(uploads)}")
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, thread_ts=None, **kw: posts.append(text) or f"9.{len(posts)}")
    comment_write_fails_once(record, monkeypatch, HubKilled())
    aid = taken(record, "comment", words="this screen", detail={"pictures": [png]})
    with pytest.raises(HubKilled):
        listener.Listener().carry_waiting()
    assert len(posts) == 1 and not record.rows[0].get("carried")
    restarted = listener.Listener()   # a new process: nothing of the first one's memory
    restarted.later = lambda follow_up: follow_up()
    restarted.carry_waiting()
    assert len(posts) == 1 and uploads == [png] and restarted.outcomes[aid] is None and record.rows[0]["carried"]
    reply = store.load(RID)["events"][-1]
    assert (reply["ts"], reply["text"], reply["answer"]) == ("9.1", "this screen", aid)
    assert store.comment_post(aid) is None


def test_a_comment_whose_write_the_record_refuses_keeps_no_post_for_later(hub, record, slack, monkeypatch):
    card()
    posting(slack, monkeypatch)
    comment_write_fails_once(record, monkeypatch, store.Refused("put_card: refused"))
    aid = taken(record, "comment", words="hello")
    hub.carry_waiting()
    assert hub.outcomes[aid] == "put_card: refused" and record.rows[0]["refused"] and store.comment_post(aid) is None


def test_a_comment_on_a_decided_card_changes_nothing_about_it(hub, record, slack, monkeypatch):
    card()
    carried(hub, record, "approve")
    posting(slack, monkeypatch)
    assert carried(hub, record, "comment", words="wait, I take that back") is None
    rec = store.load(RID)
    assert rec["status"] == "approved" and rec["events"][-1]["kind"] == "comment"


# ---------- passes at once: each answer carried out once, with no order across them ----------

def test_a_comment_two_passes_carry_at_once_is_posted_once(hub, record, slack, monkeypatch):
    card()
    aid = taken(record, "comment", words="why does this need a backend change?")
    second = []

    def note(ts, text, **kw):   # the carrier's pass starts while this one is posting
        second.append(hub.carry_waiting())
        slack.notes.append((ts, text))
        return f"9.{len(slack.notes)}"
    monkeypatch.setattr(slackapi, "note", note)
    hub.carry_waiting()
    assert len(slack.notes) == 1 and second == [None] and hub.outcomes[aid] is None and record.rows[0]["carried"]
    assert store.load(RID)["events"][-1]["ts"] == "9.1" and store.comment_post(aid) is None


def test_a_pass_that_read_an_answer_before_another_carried_it_posts_nothing(hub, record, slack, monkeypatch):
    card()
    posting(slack, monkeypatch)
    aid = taken(record, "comment", words="hello")
    read_before = record.answers()
    hub.carry_waiting()
    monkeypatch.setattr(record, "answers", lambda: read_before)
    late = listener.Listener()
    late.carry_waiting()
    assert len(slack.notes) == 1 and aid not in late.outcomes and store.comment_post(aid) is None


def test_a_press_two_passes_carry_tells_the_presser_nothing_from_the_one_that_lost(hub, record, slack, monkeypatch):
    card()
    aid = taken(record, "approve", via="slack")
    read_before = record.answers()
    hub.carry_waiting()
    told = []
    monkeypatch.setattr(slackapi, "ephemeral", lambda *args, **kw: told.append(args))
    monkeypatch.setattr(record, "answers", lambda: read_before)
    late = listener.Listener()
    late.carry_waiting()
    assert told == [] and aid not in late.outcomes and hub.outcomes[aid] is None
    assert record.rows[0]["carried"] and not record.rows[0].get("refused")


@pytest.mark.parametrize("posted", [True, False])
def test_a_comment_whose_hub_stopped_before_keeping_its_post_is_settled_from_the_thread(record, slack, monkeypatch,
                                                                                        posted):
    card()
    monkeypatch.setattr(slackapi, "bot_id", lambda: "BHUB")
    text = "💬 Sam replied on the card:\n> this screen"

    def stops(ts, txt, **kw):   # Slack posts it (or not) and the hub stops before keeping its id
        if posted:
            slack.threads["1.1"] = [{"ts": "1.1"}, {"ts": "9.7", "bot_id": "BHUB", "text": txt}]
        raise HubKilled()
    monkeypatch.setattr(slackapi, "note", stops)
    aid = taken(record, "comment", words="this screen")
    with pytest.raises(HubKilled):
        listener.Listener().carry_waiting()
    assert store.comment_post(aid).startswith("posting:")
    posting(slack, monkeypatch)
    monkeypatch.setattr(listener, "PROCESS", "a-new-run")   # a new process: nothing of the first one's memory
    restarted = listener.Listener()
    restarted.later = lambda follow_up: follow_up()
    restarted.carry_waiting()
    assert slack.notes == ([] if posted else [("1.1", text)]) and restarted.outcomes[aid] is None
    assert store.load(RID)["events"][-1]["ts"] == ("9.7" if posted else "9.1") and store.comment_post(aid) is None
    assert slack.reads[-1][1]["oldest"] and record.rows[0]["carried"]


def test_a_comment_whose_post_slack_gave_no_answer_to_is_left_waiting_then_found_in_the_thread(hub, record, slack,
                                                                                               monkeypatch):
    card()
    monkeypatch.setattr(slackapi, "bot_id", lambda: "BHUB")

    def times_out(ts, text, **kw):   # the post went, and its answer never came back
        slack.threads["1.1"] = [{"ts": "1.1"}, {"ts": "9.4", "bot_id": "BHUB", "text": text}]
        raise TimeoutError("The read operation timed out")
    monkeypatch.setattr(slackapi, "note", times_out)
    aid = taken(record, "comment", words="ship it after lunch")
    hub.carry_waiting()
    assert aid not in hub.outcomes and not record.rows[0].get("refused") and not record.rows[0].get("carried")
    posting(slack, monkeypatch)
    hub.carry_waiting()
    assert slack.notes == [] and hub.outcomes[aid] is None and store.load(RID)["events"][-1]["ts"] == "9.4"


def test_slack_refusing_the_post_refuses_the_comment_in_slacks_words(hub, record, slack, monkeypatch):
    card()
    posting(slack, monkeypatch, refuse="not_in_channel")
    assert carried(hub, record, "comment", words="hello") == "not_in_channel"
    assert record.rows[0]["refused"] == "not_in_channel" and store.load(RID)["status"] == "pending"


def test_recording_his_answer_acknowledges_what_was_sent(hub, record, slack, monkeypatch):
    card()
    posting(slack, monkeypatch)
    carried(hub, record, "comment", words="No dude. Don't introduce this complexity right now")
    deliver_reply()
    assert carried(hub, record, "record", via="recorded",
                   detail={"verdict": "declined", "where": "Slack thread"},
                   words="No dude. Don't introduce this complexity right now") is None
    assert reply_item(store.load(RID))["acked_at"]


def test_record_picture_sends_hub_token_header(monkeypatch):
    """Record.picture() authenticates with X-Hub-Token over the private internal network."""
    import io
    import urllib.request

    seen = []

    class FakeResp(io.BytesIO):
        headers = {"Content-Type": "image/png"}

        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        seen.append((req.full_url, dict(req.header_items()), timeout))
        return FakeResp(b"png-bytes")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    rec = store.Record("http://record.internal", "secret-hub-tok")
    assert rec.picture("abc.png") == b"png-bytes"
    assert len(seen) == 1
    url, headers, _ = seen[0]
    assert url == "http://record.internal/api/pod/cards/files/abc.png"
    assert headers.get("X-hub-token") == "secret-hub-tok"


def test_app_token_file_relaxed_under_record_url_in_missing_and_tokens(tmp_path, monkeypatch):
    """Cloud Hub using record_url needs zero Socket Mode app_token_file in BOTH missing() and _tokens()."""
    tok_file = tmp_path / "slack.env"
    tok_file.write_text("SLACK_BOT_TOKEN=xoxb-from-file\n")
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.delenv("SLACK_APP_TOKEN", raising=False)

    # 1) Hub WITH record_url and NO app_token_file: both missing() and _tokens() succeed.
    config.CONFIG.write_text(json.dumps({
        "hub": "testbox",
        "bot_token_file": str(tok_file),
        "record_url": "http://record.internal",
        "record_token": "rec-tok",
    }))
    assert config.is_hub()
    assert config.missing() == []
    assert config._tokens()["bot_token_file"] == str(tok_file)
    assert config.bot_token() == "xoxb-from-file"
    assert config.hub_token()
    with pytest.raises(config.ConfigError, match="app_token_file"):
        config.app_token()

    # 2) Hub WITHOUT record_url and NO app_token_file: BOTH missing() and _tokens() fail.
    config.CONFIG.write_text(json.dumps({
        "hub": "testbox",
        "channel": "CTEST",
        "approver": "UAPPROVER",
        "bot_token_file": str(tok_file),
    }))
    assert "app_token_file" in config.missing()
    with pytest.raises(config.ConfigError, match="app_token_file"):
        config._tokens()

    # 3) Non-hub delivery machine WITHOUT record_url and NO app_token_file: succeeds.
    config.CONFIG.write_text(json.dumps({
        "hub": "other-hub",
        "hub_url": "http://other-hub:8790",
        "bot_token_file": str(tok_file),
    }))
    assert not config.is_hub()
    assert config.missing() == []
    assert config._tokens()["bot_token_file"] == str(tok_file)


def test_alarm_with_record_url_and_no_via_stays_on_local_subprocess_wake(monkeypatch):
    """Critical Studio Poker Skill invariant: record_url alone NEVER switches alarm() to POST /api/pod/cards/alarm."""
    import io
    import urllib.request

    now = store.now()
    monkeypatch.setattr(store, "now", lambda: now)

    alarm_http_calls = []
    who_body = json.dumps({
        "channel": "CTEST", "approver": "UAPPROVER", "approver_name": "Sam",
        "approvers": {}, "team": {}, "team_order": [], "team_answers_any": False,
    }).encode()

    class FakeResp(io.BytesIO):
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        if req.full_url.endswith("/api/pod/cards/who"):
            return FakeResp(who_body)
        alarm_http_calls.append((req.get_method(), req.full_url))
        return FakeResp(b"{}")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    # Give the hub a real Record object so store.record() is truthy (just like live Studio Hub)
    fake_rec_store = store.Record("http://record.internal", "hub-tok")
    monkeypatch.setattr(store, "record", lambda: fake_rec_store)
    config.forget_lists()

    from test_cards_store import make_rec
    from samples import SAMPLES

    rec = make_rec(SAMPLES["money"], reach={"machine": "mini-3"})
    core.enqueue(rec, "feedback", "answer")
    rec["outbox"][0].update(created=store.iso(now - timedelta(seconds=75)), last_error="Herdr down")
    stored = {rec["id"]: rec}
    monkeypatch.setattr(store, "all_records", lambda *, shared=False: [stored[rec["id"]]])
    monkeypatch.setattr(store, "update", lambda rid, fn: fn(stored[rid]))

    slack_posts, sub_wakes = [], []
    monkeypatch.setattr(listener.slackapi, "message_url", lambda ts, **kw: "https://slack.test/p/" + ts)
    monkeypatch.setattr(listener.slackapi, "post", lambda blocks, text, channel_id: slack_posts.append((channel_id, text)))
    monkeypatch.setattr(listener.subprocess, "run", lambda cmd, **kw: sub_wakes.append((cmd, kw)))

    L = listener.Listener()
    L.s["alarm"] = {"channel": "COPS", "wake": ["~/workspace/psbrain/pod", "send", "machine-steward", "-"]}
    L.alarm()

    assert len(slack_posts) == 1 and slack_posts[0][0] == "COPS"
    assert len(sub_wakes) == 1
    assert sub_wakes[0][0][1:] == ["send", "machine-steward", "-"]
    assert alarm_http_calls == []


def test_alarm_via_record_posts_to_record_and_raises_on_http_error(monkeypatch, caplog):
    """Opt-in alarm.via == 'record' POSTs /api/pod/cards/alarm with X-Hub-Token and exact JSON body, failing loud on errors."""
    import io
    import urllib.error
    import urllib.request

    now = store.now()
    monkeypatch.setattr(store, "now", lambda: now)

    from test_cards_store import make_rec
    from samples import SAMPLES

    who_body = json.dumps({
        "channel": "CTEST", "approver": "UAPPROVER", "approver_name": "Sam",
        "approvers": {}, "team": {}, "team_order": [], "team_answers_any": False,
    }).encode()

    def setup_overdue(rid="AP-0001"):
        rec = make_rec(SAMPLES["money"], id=rid, reach={"machine": "mini-4"})
        core.enqueue(rec, "feedback", "answer")
        rec["outbox"][0].update(created=store.iso(now - timedelta(seconds=90)), last_error="Pane closed")
        stored = {rid: rec}
        monkeypatch.setattr(store, "all_records", lambda *, shared=False: [stored[rid]])
        monkeypatch.setattr(store, "update", lambda r_id, fn: fn(stored[r_id]))
        return rec

    real_record = store.Record("http://record.internal", "hub-secret-123")
    monkeypatch.setattr(store, "record", lambda: real_record)
    config.forget_lists()

    slack_posts, sub_wakes, http_reqs = [], [], []
    monkeypatch.setattr(listener.slackapi, "message_url", lambda ts, **kw: "https://slack.test/p/" + ts)
    monkeypatch.setattr(listener.slackapi, "post", lambda blocks, text, channel_id: slack_posts.append((channel_id, text)))
    monkeypatch.setattr(listener.subprocess, "run", lambda cmd, **kw: sub_wakes.append((cmd, kw)))

    class FakeResp(io.BytesIO):
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def ok_urlopen(req, timeout=None):
        if req.full_url.endswith("/api/pod/cards/who"):
            return FakeResp(who_body)
        body = json.loads(req.data.decode()) if req.data else None
        http_reqs.append((req.get_method(), req.full_url, dict(req.header_items()), body))
        return FakeResp(b'{"ok": true}')

    monkeypatch.setattr(urllib.request, "urlopen", ok_urlopen)
    setup_overdue("AP-0101")
    L = listener.Listener()
    L.s["alarm"] = {
        "via": "record",
        "channel": "COPS",
        "target_seat": "exec-watcher",
        "backup_seat": "marketing-watcher",
    }
    L.alarm()

    assert len(slack_posts) == 1
    assert sub_wakes == []
    assert len(http_reqs) == 1
    method, url, headers, body = http_reqs[0]
    assert method == "POST"
    assert url == "http://record.internal/api/pod/cards/alarm"
    assert headers.get("X-hub-token") == "hub-secret-123"
    assert set(body) == {"target_seat", "backup_seat", "message", "card_id", "machine"}
    assert body["target_seat"] == "exec-watcher"
    assert body["backup_seat"] == "marketing-watcher"
    assert body["card_id"] == "AP-0101"
    assert body["machine"] == "mini-4"
    assert "AP-0101" in body["message"] and "Pane closed" in body["message"]

    # Non-2xx (e.g. 500 or 404) MUST log an error and raise StoreError (never fail silently).
    for status_code in (500, 404):
        caplog.clear()
        setup_overdue(f"AP-0{status_code}")

        def err_urlopen(req, timeout=None, code=status_code):
            if req.full_url.endswith("/api/pod/cards/who"):
                return FakeResp(who_body)
            raise urllib.error.HTTPError(req.full_url, code, "err", {}, io.BytesIO(b'{"error": "boom"}'))

        monkeypatch.setattr(urllib.request, "urlopen", err_urlopen)
        with pytest.raises(store.StoreError):
            L.alarm()
        assert "alarm record post" in caplog.text

    # Misconfigured alarm.via == 'record' when store.record() is None MUST also raise StoreError loudly.
    caplog.clear()
    setup_overdue("AP-0999")
    monkeypatch.setattr(store, "record", lambda: None)
    with pytest.raises(store.StoreError, match="record_url"):
        L.alarm()
    assert "alarm record post" in caplog.text


@pytest.mark.parametrize("by_owner", [True, False])
def test_only_the_agent_who_recorded_its_own_approval_already_knows(hub, record, monkeypatch, by_owner):
    card()
    rec = store.load(RID)
    rec["reach"] = {"machine": "last", "session_id": "owner"}
    store.save(rec)
    monkeypatch.setattr(cli.reach, "capture", lambda: {"session_id": "owner" if by_owner else "other"})
    monkeypatch.setattr(store, "keeps_answers", lambda: True)
    monkeypatch.setattr(store, "give", hub.give)
    cli.main(["record", RID, "--approved", "--words", "Yes to the first draft.", "--where", "agent chat"])
    [answer] = record.rows
    assert bool(answer["detail"].get("by_owner")) is by_owner
    hub.carry_waiting()
    saved = store.load(RID)
    assert saved["status"] == "approved"
    assert saved["decision"]["where"] == "agent chat"
    assert saved["decision"]["words"] == "Yes to the first draft."
    notices = [x for x in saved["outbox"] if not x.get("to") and x["kind"] == "decision"]
    assert len(notices) == int(not by_owner)
    if notices:
        [notice] = notices
        assert notice.get("acked_at") is None
        assert saved["events"][notice["decision_event"]]["kind"] == "decision"


@pytest.fixture
def repair(record, hub, monkeypatch, tmp_path):
    card(target="lead")
    pr = "https://github.com/example/project/pull/12"
    review = dict(decision="AP-0011", card=RID, version=1, target="lead", pr=pr, head="a" * 40,
                  evidence=pr + "#issuecomment-345", scope="repair_release_only", code_reviewed=True,
                  checks_passed=True, broken_case_verified_on_card=True, no_exclusions=True)
    def release(rec):
        rec["type"] = "feature"
        core.card(rec).update(type="feature", links=[["Fix", pr], ["QA", review["evidence"]]])
    store.update(RID, release)
    path = tmp_path / "review.json"
    path.write_text(json.dumps(review))
    monkeypatch.setattr(store, "keeps_answers", lambda: True)
    monkeypatch.setattr(store, "give", hub.give)
    def github(args, **kw):
        assert args == ["gh", "api", "--hostname", "github.com", "repos/example/project/pulls/12"]
        assert kw["check"] and not kw.get("shell")
        data = dict(html_url=pr, head=dict(sha="a" * 40), state="open", draft=False)
        return subprocess.CompletedProcess(args, 0, stdout=json.dumps(data))
    monkeypatch.setattr(cli.subprocess, "run", github)
    return review, ["call", RID, "--why", "The missing entry now appears.", "--repair-review", str(path)]


@pytest.mark.parametrize("card_type,version,decision", [("feature", 1, "AP-0011"), ("content", 3, "AP-0012")])
def test_named_repair_needs_record_acceptance_and_shows_who_approved_it(
    repair, record, monkeypatch, capsys, card_type, version, decision,
):
    review, argv = repair
    if version == 3:
        def content_release(rec):
            rec["type"] = card_type
            core.card(rec)["type"] = card_type
            for n in (2, 3):
                rec["versions"].append({**copy.deepcopy(rec["versions"][-1]), "n": n})
        store.update(RID, content_release)
        review.update(version=version, decision=decision)
        with open(argv[-1], "w") as f:
            json.dump(review, f)
    monkeypatch.setenv("PD_OWNER_SEAT", "area-approver")
    take = record.take
    def accept(request):
        assert request["detail"] == {"repair_review": review}
        assert request["session"] == DEPUTY["session_id"] and request["what"] == "call:approve"
        result = take(request)
        record.rows[-1]["detail"]["deputy_agent"] = DEPUTY["agent"]  # stamped only by the record
        return result
    monkeypatch.setattr(record, "take", accept)
    cli.main([*argv, "--approve"])
    rec = store.load(RID)
    assert rec["status"] == "approved" and rec["decision"]["where"] == "deputy"
    assert rec["decision"]["repair_review"] == rec["calls"][-1]["repair_review"] == review
    assert "approved for Team lead" in capsys.readouterr().out
    assert "approved for Team lead" in asker_texts()[-1]
    line = core.cards.decision_line(rec, core.card(rec))
    assert "Approved for Team lead by " + DEPUTY["agent"] in line
    assert review["decision"] in line and review["evidence"] in line
    assert record.rows[-1]["carried"] and not to(RID, "deputy")


@pytest.mark.parametrize("document_type,card_type,parts", [
    ("feature", "content", None),
    ("content", "feature", None),
    ("budget", "budget", None),
    ("content", "content", [{"id": "extra", "title": "Approve a second decision"}]),
])
def test_repair_rejects_mixed_types_and_exclusions_at_submit_and_carry(
    repair, hub, record, document_type, card_type, parts,
):
    review, argv = repair

    def change_card(rec):
        rec["type"] = document_type
        core.card(rec).update(type=card_type, parts=parts)

    store.update(RID, change_card)
    with pytest.raises(SystemExit):
        cli.main([*argv, "--approve"])
    assert not record.rows
    detail = dict(repair_review=review, deputy_agent=DEPUTY["agent"])
    taken(record, "call:approve", via="deputy", detail=detail, words="Reviewed.")
    hub.carry_waiting()
    assert record.rows[-1].get("refused") and store.load(RID)["status"] == "pending"


@pytest.mark.parametrize("args", [["--his"], ["--bounce"], ["--approve", "--pol", "POL-1"],
                                  ["--approve", "--also", "riley"], ["--approve", "--urgent"],
                                  ["--approve", "--pol-version", "1"], ["--approve", "--idempotency-key", "key"]])
def test_repair_review_cannot_be_combined_with_other_calls(repair, record, args):
    _, argv = repair
    with pytest.raises(SystemExit):
        cli.main([*argv, *args])
    assert not record.rows and store.load(RID)["status"] == "pending"


def test_repair_reviews_never_bypass_the_record(repair, record, monkeypatch):
    _, argv = repair
    monkeypatch.setattr(store, "keeps_answers", lambda: False)
    with pytest.raises(SystemExit):
        cli.main([*argv, "--approve"])
    rec = store.load(RID)
    assert core.call(rec, "approve", "Tested.", DEPUTY["agent"], True) == "this card is for a different approver"
    assert core.carry_repair(rec) != "ok" and rec["status"] == "pending"
    assert not record.rows


@pytest.mark.parametrize("change", [dict(version=2), dict(card="AP-0002"), dict(target="other"), dict(target=""),
                                    dict(head="a" * 10), dict(head="A" * 40), dict(code_reviewed=False),
                                    dict(checks_passed=1), dict(broken_case_verified_on_card=False),
                                    dict(no_exclusions=False), dict(scope="batch"), dict(extra=True),
                                    dict(pr="https://github.com/example/project/pull/13"), dict(decision="D-"),
                                    dict(evidence="https://qa.test/other"), dict(version=True)])
def test_repair_review_is_exact_on_input_and_on_delivery(repair, hub, record, change):
    review, argv = repair
    review.update(change)
    with open(argv[-1], "w") as f:
        json.dump(review, f)
    with pytest.raises(SystemExit):
        cli.main([*argv, "--approve"])
    assert not record.rows
    detail = dict(repair_review=review, deputy_agent=DEPUTY["agent"])
    assert carried(hub, record, "call:approve", via="deputy", detail=detail, words="Reviewed.")
    assert store.load(RID)["status"] == "pending"


@pytest.mark.parametrize("prefix,target,review_target,allowed", [
    ("CJ", None, None, True),
    ("CJ", None, "", False),
    ("CJ", None, "lead", False),
    ("CJ", "lead", None, False),
    ("CJ", "lead", "lead", True),
    ("AP", None, None, False),
    ("AP", "lead", "lead", True),
])
def test_repair_review_matches_the_default_or_explicit_approver(repair, prefix, target, review_target, allowed):
    review, _ = repair
    rec = store.load(RID)
    rec.update(id=f"{prefix}-0001", target=target)
    review.update(card=rec["id"], decision=f"{prefix}-0011", target=review_target)

    error = core.repair_review_error(rec, store.deputy(), review)
    assert (error is None) is allowed
    if review_target is None and not allowed:
        assert error == "The repair review needs the exact delegation, release scope and all four verified checks."


@pytest.mark.parametrize("mismatch", ["no stamp", "different deputy", "paused", "stale", "wrong action",
                                      "edited evidence", "batch", "policy", "deadline", "test", "own card"])
def test_record_carry_refuses_changed_or_unverified_repair(repair, hub, record, mismatch):
    review, _ = repair
    detail = dict(repair_review=review, deputy_agent=DEPUTY["agent"])
    what = "call:approve"
    if mismatch == "no stamp":
        del detail["deputy_agent"]
    elif mismatch == "different deputy":
        detail["deputy_agent"] = "other"
    elif mismatch == "policy":
        detail["pol_id"] = "POL-1"
    elif mismatch == "wrong action":
        what = "call:his"
    taken(record, what, via="deputy", detail=detail, words="Reviewed.")
    if mismatch == "paused":
        record.deputy["live"] = False
    elif mismatch == "stale":
        store.update(RID, lambda rec: rec["versions"].append(copy.deepcopy(rec["versions"][0])))
    elif mismatch == "edited evidence":
        store.update(RID, lambda rec: core.card(rec)["links"].pop())
    elif mismatch == "batch":
        store.update(RID, lambda rec: core.card(rec).update(items=["another choice"]))
    elif mismatch == "deadline":
        store.update(RID, lambda rec: rec.update(deadline=store.iso()))
    elif mismatch == "test":
        store.update(RID, lambda rec: rec.update(test=True))
    elif mismatch == "own card":
        store.update(RID, lambda rec: rec.update(agent=DEPUTY["agent"]))
    hub.carry_waiting()
    assert record.rows[-1].get("refused") and store.load(RID)["status"] == "pending"


def test_repair_does_not_trust_an_unrecorded_answer(repair, record):
    rec = store.load(RID)
    answer = store.ANSWER.set(25)
    try:
        assert core.carry_repair(rec) != "ok"
    finally:
        store.ANSWER.reset(answer)
    assert rec["status"] == "pending" and not record.rows


def test_repair_declined_by_record_leaves_card_for_addressee(repair, record, monkeypatch, capsys):
    _, argv = repair
    def refuse(answer):
        raise store.Refused("No active delegation for this approver.")
    monkeypatch.setattr(record, "take", refuse)
    with pytest.raises(SystemExit):
        cli.main([*argv, "--approve"])
    assert "No active delegation" in capsys.readouterr().err
    assert not record.rows and store.load(RID)["status"] == "pending"


@pytest.mark.parametrize("case", ["paused", "wrong session", "default", "test", "missing grant", "bad JSON",
                                  "missing file", "same link", "hold", "offer", "personal", "prior reply"])
def test_review_stops_before_submission(repair, record, monkeypatch, case):
    review, argv = repair
    if case == "paused":
        record.deputy["live"] = False
    elif case == "wrong session":
        record.deputy["reach"]["session_id"] = "restored"
    elif case == "default":
        store.update(RID, lambda rec: rec.pop("target"))
    elif case == "test":
        monkeypatch.setenv("APPROVALS_TEST", "1")
    elif case == "missing grant":
        del review["decision"]
    elif case == "same link":
        review["evidence"] = review["pr"]
    elif case == "hold":
        store.update(RID, lambda rec: rec.update(sleep={"until": rec["deadline"]}))
    elif case == "offer":
        store.update(RID, lambda rec: core.card(rec).update(offer="Allow all future releases?"))
    elif case == "personal":
        store.update(RID, lambda rec: core.card(rec).update(own_yes=True))
    elif case == "prior reply":
        store.update(RID, lambda rec: store.event(rec, "comment", version=1, words="Wait for me."))
    if case == "missing file":
        argv[-1] += ".missing"
    else:
        with open(argv[-1], "w") as f:
            f.write("{" if case == "bad JSON" else json.dumps(review))
    with pytest.raises(SystemExit):
        cli.main([*argv, "--approve"])
    assert not record.rows and store.load(RID)["status"] == "pending"


def test_record_checks_the_live_head(repair, record, monkeypatch, capsys):
    review, argv = repair

    def refuse(answer):
        assert answer["detail"]["repair_review"] == review
        raise store.Refused("The pull request changed after review.")

    monkeypatch.setattr(record, "take", refuse)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **kw: pytest.fail("unexpected local GitHub request"))
    with pytest.raises(SystemExit):
        cli.main([*argv, "--approve"])
    assert "The pull request changed after review." in capsys.readouterr().err
    assert not record.rows and store.load(RID)["status"] == "pending"


@pytest.mark.parametrize("pr", ["https://github.com/example/../pull/12", "https://github.com/./project/pull/12",
                                "https://github.com/example/project/pull/12?ref=x",
                                "https://github.com/example/%2e%2e/pull/12",
                                "https://github.com@other.test/example/project/pull/12"])
def test_repair_head_addresses_must_be_canonical_github_urls(pr):
    assert not core.REPAIR_PR.fullmatch(pr)


def test_carried_answer_wins_race_with_prepared_revision(hub, record, monkeypatch, slack):
    card()
    _, base = store.read(RID)
    put = record.put
    attempts = []

    def answer_first(rec, rev=None, media=None):
        if len(rec["versions"]) == 2:
            attempts.append(rev)
            assert carried(hub, record, "approve", via="slack") is None
        return put(rec, rev, media)

    monkeypatch.setattr(record, "put", answer_first)
    with pytest.raises(store.StoreError, match="changed during the save"):
        store.update(RID, lambda r: r["versions"].append(dict(r["versions"][0], n=2)), expected_rev=base)
    assert attempts == [base]
    saved = store.load(RID)
    assert len(saved["versions"]) == 1
    assert saved["decision"]["version"] == 1
    assert [e["answer"] for e in saved["events"] if e.get("answer")] == [1]


@pytest.mark.parametrize("what", ["call:his", "call:bounce", "call:approve"])
def test_the_hub_carries_a_view_on_a_named_card_it_never_held(hub, record, repair, monkeypatch, what):
    posts = []
    monkeypatch.setattr(slackapi, "post", lambda *a, **kw: posts.append(a) or "9.9")
    outcome = carried(hub, record, what, via="deputy", words="Only the lead can weigh this.", detail={"live": True})
    rec = store.load(RID)
    assert posts == [] and rec["decision"] is None
    if what == "call:approve":
        assert outcome == "this card is for a different approver" and not rec.get("calls") and rec["status"] == "pending"
    else:
        assert outcome is None and rec["calls"][-1]["why"] == "Only the lead can weigh this."
