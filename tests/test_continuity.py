"""One decision keeps its card when the agent, deadline, or milestone changes."""
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from approvals import cards, cli, config, core, digest, listener, pods, reach, reader, router, slackapi, store
from samples import MONEY_REVISION, SAMPLES
from test_hub import hubbox  # noqa: F401 (fixture)


RID = "AP-0001"
SETTLED = [("approved", "milestone"), ("done", "milestone"), ("declined", "revision"),
           ("withdrawn", "revision"), ("expired", "revision")]


def where(copy, machine="testbox", agent=None):
    return {"agent": agent or f"research-{copy}", "runtime": "claude", "session_id": f"sid-{copy}",
            "machine": machine, "cwd": f"/brain/pods/research/{copy}", "herdr_session": "brain",
            "seat": {"pod_command": "/brain/pod", "herdr_session": "brain", "pod": "research", "copy": copy},
            "updated": store.iso()}


@pytest.fixture
def slack(monkeypatch):
    session = where("writer", agent="Research pod · Writer")
    posts, updates, notes = [], [], []
    monkeypatch.setattr(cli, "_has_local_prep", lambda seat, keys: True)
    monkeypatch.setattr(reach, "capture", lambda agent=None: deepcopy(session))
    monkeypatch.setattr(pods, "here", lambda: session.get("seat"))
    monkeypatch.setattr(pods, "listed", lambda *args: {})
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, **kw: posts.append((blocks, text, kw)) or f"{len(posts)}.1")
    monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/p{ts}")
    monkeypatch.setattr(slackapi, "update", lambda ts, blocks, text, **kw: updates.append((ts, blocks)))
    monkeypatch.setattr(slackapi, "note", lambda ts, text, **kw: notes.append((ts, text)))
    for method in ("delete", "react", "unreact"):
        monkeypatch.setattr(slackapi, method, lambda *args, **kw: None)
    return session, posts, updates, notes


def payload(path, *, revision=False, **kw):
    path.write_text(json.dumps(dict(MONEY_REVISION if revision else SAMPLES["money"], **kw)))
    return str(path)


def submit(tmp, *args, **kw):
    cli.main(["submit", payload(tmp / "card.json", **kw), *args])


def revise(tmp, rid=RID, **kw):
    cli.main(["revise", rid, payload(tmp / "revision.json", revision=True, **kw)])


def refuse(args, capsys):
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(args)
    assert exc.value.code != 0
    return capsys.readouterr().err


@pytest.mark.parametrize("prior", [None, ["AP-1"], "ap-1", "AP-1\n", "AP-12 extra", "F-123", "AP-0173"])
def test_submit_rejects_any_continues_field_even_without_a_target(slack, tmp_path, capsys, prior):
    err = refuse(["submit", payload(tmp_path / "bad.json", continues=prior)], capsys)
    assert "`continues` is only for historical cards" in err and "approvals revise" in err
    assert not slack[1] and not store.all_records()


def legacy_continue(rec, prior):
    rec["versions"][0]["card"]["continues"] = prior
    core.add_continuity_line(rec, prior)


def test_continues_is_visible_at_the_top_and_reader_includes_it(slack, tmp_path):
    settings = json.loads(config.CONFIG.read_text())
    config.CONFIG.write_text(json.dumps(dict(settings, public_record_url="https://pod.test/")))
    submit(tmp_path, about="PL-72")
    store.update(RID, lambda r: legacy_continue(r, "AP-0173"))
    rec = store.load(RID)
    card = rec["versions"][0]["card"]
    assert "CONTINUES: AP-0173" in reader.card_text(card)
    assert "Continues <https://pod.test/#/thing/AP-0173|AP-0173>" in json.dumps(cards.card_blocks(rec, 1))
    assert "Continues <https://pod.test/#/thing/AP-0173|AP-0173>" == rec["timeline"][0]["text"]


@pytest.mark.parametrize("state", ["pending", "revising"])
def test_backfill_updates_the_active_version_without_posting_one(slack, tmp_path, capsys, state):
    submit(tmp_path, about="PL-72")
    store.update(RID, lambda r: r.update(status=state))
    before = store.load(RID)
    cli.main(["status", RID, "--continues", "AP-0173"])
    rec = store.load(RID)
    assert rec["status"] == state and rec["thread_ts"] == before["thread_ts"]
    assert rec["versions"] == [dict(before["versions"][0], continues="AP-0173")]
    assert len(slack[1]) == 1 and not slack[3] and "Continues AP-0173" in json.dumps(slack[2][-1][1])
    capsys.readouterr()
    cli.main(["show", RID])
    assert json.loads(capsys.readouterr().out)["versions"][0]["card"]["continues"] == "AP-0173"
    assert "cannot continue itself" in refuse(["status", RID, "--continues", RID], capsys)
    draft = payload(tmp_path / "self.json", revision=True, continues=RID)
    assert "cannot continue itself" in refuse(["revise", RID, draft], capsys)
    revise(tmp_path)
    assert store.load(RID)["versions"][-1]["card"]["continues"] == "AP-0173"


@pytest.mark.parametrize("target", ["F-72", "PL-72", "X-72", "CR-72", "B-72"])
def test_exact_match_blocks_open_duplicate_before_creating_or_posting(slack, tmp_path, capsys, target):
    submit(tmp_path, about=target)
    draft = payload(tmp_path / "again.json", about=target, part_of="A differently titled initiative")
    err = refuse(["submit", draft], capsys)
    assert f"{target} already has {RID} (pending, owned by research-writer)" in err
    assert f"Use `approvals revise {RID} <card.json>`" in err and "--allow-parallel WHY" in err
    assert len(slack[1]) == len(store.all_records()) == 1
    assert config.COUNTER.read_text() == "2"


@pytest.mark.parametrize("state", ["revising", "question", "handed", "snoozed"])
def test_open_status_and_transfer_then_revise_are_named_for_another_seat(slack, tmp_path, capsys, state):
    submit(tmp_path, about="F-72")
    expected = state
    if state == "handed":
        settings = json.loads(config.CONFIG.read_text())
        config.CONFIG.write_text(json.dumps(dict(settings, team={"riley": {"user": "URILEY", "name": "Riley"}})))
        assert store.update(RID, lambda r: core.hand(r, 1, "UAPPROVER", "riley")) == "ok"
    elif state == "snoozed":
        assert store.update(RID, lambda r: core.sleep(r, 1, "UAPPROVER", store.iso(store.now() + timedelta(days=1)))) == "ok"
    else:
        store.update(RID, lambda r: r.update(status=state))
    slack[0].update(where("editor"))
    err = refuse(["submit", str(tmp_path / "card.json")], capsys)
    assert f"({expected}, owned by research-writer)" in err
    assert f"`approvals transfer {RID} --to-agent research-editor`, then `approvals revise {RID} <card.json>`" in err
    cli.main(["transfer", RID, "--to-agent", "research-editor"])
    assert store.load(RID)["agent"] == "research-editor"
    if state == "handed":
        assert cards.handed(store.load(RID))
    if state == "snoozed":
        assert store.load(RID)["sleep"]


def test_only_an_explicit_reason_allows_parallel_open_asks(slack, tmp_path, capsys):
    submit(tmp_path, about="PL-72")
    draft = str(tmp_path / "card.json")
    assert "needs the reason" in refuse(["submit", draft, "--allow-parallel", "   "], capsys)
    cli.main(["submit", draft, "--allow-parallel", "The two rollout surfaces can be decided separately."])
    assert store.load("AP-0002")["allow_parallel"] == "The two rollout surfaces can be decided separately."
    assert store.load(RID)["status"] == "pending"


def test_free_form_about_and_explicit_sets_do_not_collide_but_a_single_card_does(slack, tmp_path, capsys):
    submit(tmp_path, title="Explore F-72 pricing options", about="F-72 and other ideas")
    submit(tmp_path, title="Explore F-72 rollout timing", about="F-72 and other ideas")
    a = payload(tmp_path / "one.json", title="Move $20,000 for F-72 part one", about="F-72")
    b = payload(tmp_path / "two.json", title="Move $20,000 for F-72 part two", about="F-72")
    cli.main(["submit", a, b])
    assert store.load("AP-0003")["set"] == {"n": 1, "of": 2}
    assert store.load("AP-0004")["set"] == {"n": 2, "of": 2}
    c = payload(tmp_path / "three.json", title="Move $20,000 for F-72 standalone follow-up", about="F-72")
    assert "already has AP-0003" in refuse(["submit", c], capsys)


def test_identical_free_form_retry_reuses_the_card(slack, tmp_path, capsys):
    _, posts, _, _ = slack
    submit(tmp_path, title="Explore F-72 pricing options", about="F-72 and other ideas")
    assert len(posts) == 1
    assert len(store.local_all()) == 1
    capsys.readouterr()
    cli.main(["submit", payload(tmp_path / "retry.json", title="Explore F-72 pricing options",
                               about="F-72 and other ideas")])
    assert "AP-0001" in capsys.readouterr().out
    assert len(posts) == 1
    assert len(store.local_all()) == 1


def settle(state):
    if state == "withdrawn":
        cli.main(["withdraw", RID, "The proposal needs more work."])
    elif state == "expired":
        store.update(RID, core.expire)
    else:
        store.update(RID, lambda r: core.decide(r, len(r["versions"]), "declined" if state == "declined" else "approved",
                                               "UAPPROVER"))
        if state == "done":
            cli.main(["done", RID, "Finished the first milestone."])


@pytest.mark.parametrize("state,_", SETTLED)
def test_a_settled_card_blocks_a_new_submit_regardless_of_age(slack, tmp_path, capsys, monkeypatch, state, _):
    submit(tmp_path, about="PL-72")
    settle(state)
    later = store.now() + timedelta(days=35)
    monkeypatch.setattr(store, "now", lambda: later)
    draft = str(tmp_path / "card.json")
    err = refuse(["submit", draft], capsys)
    assert f"{RID} ({state})" in err and "--allow-parallel WHY" in err
    assert f'`approvals reopen {RID} --reason "..."`, then `approvals revise {RID} <card.json>`' in err
    fork = payload(tmp_path / "fork.json", about="PL-72", continues=RID)
    assert f"approvals revise {RID}" in refuse(["submit", fork, "--allow-parallel", "Independent work"], capsys)
    with pytest.raises(store.Refused, match="historical"):
        store.create({"status": "pending", "versions": [{"card": {"about": "PL-72", "continues": RID}}],
                      "allow_parallel": "Independent work"})
    assert len(store.all_records()) == len(slack[1]) == 1
    cli.main(["submit", draft, "--allow-parallel", "Independent rollout on an unrelated surface"])
    assert store.load("AP-0002")["status"] == "pending"


def test_a_set_cannot_fork_an_existing_settled_card(slack, tmp_path, capsys):
    submit(tmp_path, about="PL-72")
    settle("approved")
    another = payload(tmp_path / "another.json", about="PL-72")
    assert f"{RID} (approved)" in refuse(["submit", str(tmp_path / "card.json"), another], capsys)
    assert len(store.all_records()) == len(slack[1]) == 1


def test_transfer_keeps_thread_history_and_routes_to_the_new_owners_seat(slack, tmp_path, capsys):
    submit(tmp_path, about="PL-72")
    revise(tmp_path, about="PL-72")
    before = store.load(RID)
    store.update(RID, lambda r: core.take_replies(r, [("12.1", "Show me the second case.")]))
    slack[0].update(where("editor"))
    cli.main(["transfer", RID, "--to-agent", "research-editor", "--reason", "The editor owns the comparison."])
    rec = store.load(RID)
    assert rec["agent"] == "research-editor" and rec["reach"]["session_id"] == "sid-editor"
    assert rec["reach"]["seat"]["copy"] == "editor" and rec["reach"]["earlier_ids"] == []
    assert rec["versions"] == before["versions"] and rec["thread_ts"] == before["thread_ts"]
    assert rec["events"][-2]["text"] == "Show me the second case."
    line = "Transferred from Research pod · Writer to research-editor: The editor owns the comparison."
    assert slack[3] == [(before["thread_ts"], line)]
    assert rec["events"][-1]["from_agent"] == rec["timeline"][-1]["from_agent"] == "Research pod · Writer"
    assert core.to_deliver([rec], "testbox")[0] == [[RID, rec["outbox"][-1]["ref"]]]
    capsys.readouterr()
    cli.main(["history"])
    history = capsys.readouterr().out
    assert "Research pod · Writer posted v2" in history and line in history

    slack[0].update(where("writer", agent="Research pod · Writer"))
    for args in (["revise", RID, str(tmp_path / "revision.json")], ["status", RID, "a line"], ["ack", RID, "a line"],
                 ["withdraw", RID, "a line"], ["done", RID, "a line"], ["record", RID, "--approved", "--words", "yes", "--where", "chat"]):
        assert "now belongs to research-editor" in refuse(args, capsys)
    assert "belongs to research-editor" in refuse(["transfer", RID, "--to-agent", "research-writer"], capsys)
    cli.main(["inbox"])
    assert "No approval answers waiting" in capsys.readouterr().out

    slack[0].update(where("editor"))
    cli.main(["inbox"])
    assert "Show me the second case." in capsys.readouterr().out
    cli.main(["ack", RID, "I will show the comparison."])
    cli.main(["status", RID, "The comparison is ready."])
    revise(tmp_path)
    assert store.update(RID, lambda r: core.decide(r, 3, "approved", "UAPPROVER")) == "ok"
    cli.main(["done", RID, "The comparison was used."])
    assert store.load(RID)["status"] == "done"


def test_transfer_clears_the_old_route_when_the_new_seats_session_is_unknown(slack, tmp_path, monkeypatch, capsys):
    submit(tmp_path, about="PL-72")
    store.update(RID, lambda r: core.take_replies(r, [("12.1", "Check the exception.")]))
    monkeypatch.setattr(pods, "listed", lambda *args: {("research", "editor"): (None, "w1:p2")})
    cli.main(["transfer", RID, "--to-agent", "research-editor"])
    rec = store.load(RID)
    assert rec["reach"].get("session_id") is None and rec["reach"].get("machine") is None
    assert core.to_deliver([rec], "testbox")[0] == []
    stale = router.Result("delivered", reach=where("writer"))
    listener.Listener.__new__(listener.Listener).record(RID, rec["outbox"][-1]["ref"], stale, 0)
    assert store.load(RID)["reach"]["seat"]["copy"] == "editor"
    assert not store.load(RID)["outbox"][-1]["delivered_at"]
    slack[0].update(where("editor"))
    capsys.readouterr()
    cli.main(["inbox"])
    assert "Check the exception." in capsys.readouterr().out
    assert store.load(RID)["reach"]["session_id"] == "sid-editor"
    cli.main(["withdraw", RID, "We're not pursuing either path."])
    assert store.load(RID)["status"] == "withdrawn"


def test_transfer_carries_only_unread_expiry_and_keeps_original_thread(slack, tmp_path, capsys):
    submit(tmp_path, about="F-72")
    store.update(RID, core.expire)
    store.update(RID, lambda rec: rec["outbox"][-1].update(delivered_at=store.iso()))
    revise(tmp_path)
    store.update(RID, core.expire)

    def waiting(rec):
        rec["outbox"][-1].update(inbox_only=True, waiting_for_agent=True,
                                  next_try=store.iso(store.now() + timedelta(days=3650)))
    store.update(RID, waiting)
    before = store.load(RID)
    slack[0].update(where("editor"))
    cli.main(["transfer", RID, "--to-agent", "research-editor"])
    rec = store.load(RID)
    assert rec["status"] == "expired"
    assert all(rec[key] == before[key] for key in ("decision", "thread_ts", "versions"))
    assert core.to_deliver([rec], "testbox")[0] == [[RID, before["outbox"][-1]["ref"]]]
    assert rec["outbox"][-2] == before["outbox"][-2]
    assert rec["events"][:-1] == before["events"]

    store.update(RID, lambda r: core.take_replies(r, [("12.1", "Please answer on this thread.")]))
    slack[0].update(where("writer", agent="Research pod · Writer"))
    capsys.readouterr()
    cli.main(["inbox"])
    assert "No approval answers waiting" in capsys.readouterr().out

    slack[0].update(where("editor"))
    cli.main(["inbox"])
    output = capsys.readouterr().out
    assert output.count("No answer by the deadline") == 1
    assert output.count("Please answer on this thread.") == 1
    cli.main(["inbox"])
    assert "No approval answers waiting" in capsys.readouterr().out
    returned = store.load(RID)
    assert returned["thread_ts"] == before["thread_ts"]
    assert returned["outbox"][-2]["claimed_by"] == returned["outbox"][-1]["claimed_by"] == "sid-editor"


@pytest.mark.parametrize("outcome", ["delivered", "waiting"])
def test_in_flight_transfer_preserves_original_claim_until_definite_receipt(slack, tmp_path, capsys, outcome):
    submit(tmp_path, about="F-72")
    store.update(RID, lambda r: core.take_replies(r, [("12.1", "Please check this before sending.")]))
    before = store.load(RID)
    ref = before["outbox"][-1]["ref"]
    worker = listener.Listener.__new__(listener.Listener)
    assert store.update(RID, lambda r: worker._sending(r, ref, 0))
    slack[0].update(where("editor"))
    cli.main(["transfer", RID, "--to-agent", "research-editor"])
    assert core.to_deliver([store.load(RID)], "testbox")[0] == []
    capsys.readouterr()
    cli.main(["inbox"])
    assert "No approval answers waiting" in capsys.readouterr().out

    worker.record(RID, ref, router.Result(outcome, reach=where("writer")), 0)
    rec = store.load(RID)
    assert rec["reach"]["session_id"] == "sid-editor"
    assert rec["thread_ts"] == before["thread_ts"]
    if outcome == "waiting":
        assert core.to_deliver([rec], "testbox")[0] == [[RID, ref]]
        assert store.update(RID, lambda r: worker._sending(r, ref, 1))
        cli.main(["inbox"])
        assert "No approval answers waiting" in capsys.readouterr().out
        worker.record(RID, ref, router.Result("delivered"), 1)
    assert store.load(RID)["outbox"][-1]["delivered_at"]
    cli.main(["inbox"])
    assert "No approval answers waiting" in capsys.readouterr().out


@pytest.mark.parametrize("move_again", [False, True])
def test_late_return_receipt_after_listener_restart(slack, tmp_path, monkeypatch, move_again):
    settings = config.settings() | {"hub": "testbox"}
    monkeypatch.setattr(config, "settings", lambda *args, **kwargs: settings)
    submit(tmp_path, about="F-72")
    slack[0].update(where("editor"))
    cli.main(["transfer", RID, "--to-agent", "research-editor"])
    store.update(RID, lambda r: core.take_replies(r, [("12.1", "Please check this before sending.")]))
    ref = store.load(RID)["outbox"][-1]["ref"]
    typed, seen = [], set()

    def send(reach, text, ref, **kwargs):
        typed.append((reach["session_id"], ref))
        return router.Result("sent", reach={"session_id": "actual-editor"})

    monkeypatch.setattr(router, "deliver", send)
    monkeypatch.setattr(listener.transcripts, "transcript", lambda runtime, sid: (runtime, sid))
    monkeypatch.setattr(listener.transcripts, "typed", lambda path, ref: (path, ref) in seen)
    worker = listener.Listener()
    worker.deliver_one(RID, ref)
    if move_again:
        slack[0].update(where("analyst", machine="otherbox"))
        cli.main(["transfer", RID, "--to-agent", "research-analyst"])
    monkeypatch.setattr(core, "TYPED_SECONDS", 0)
    worker.confirm_typed()
    assert not worker.awaiting and not store.load(RID)["outbox"][-1]["delivered_at"]

    assert core.to_deliver([store.load(RID)], "otherbox")[0] == []
    worker.deliver_due()
    worker.deliver_one(*worker.deliveries.get_nowait())
    assert not store.load(RID)["outbox"][-1]["delivered_at"]
    seen.add((("claude", "actual-editor"), ref))
    restarted = listener.Listener()
    restarted.deliver_due()
    restarted.deliver_one(*restarted.deliveries.get_nowait())
    rec = store.load(RID)
    assert rec["outbox"][-1]["delivered_at"]
    assert rec["reach"]["session_id"] == ("sid-analyst" if move_again else "actual-editor")
    assert typed == [("sid-editor", ref)]
    assert core.to_deliver([rec], "testbox")[0] == []


def test_transfer_recovers_late_receipt_from_exact_session_after_listener_loss(slack, tmp_path, monkeypatch, capsys):
    submit(tmp_path, about="F-72")
    store.update(RID, lambda r: core.take_replies(r, [("12.1", "Check the last example.")]))
    worker = listener.Listener.__new__(listener.Listener)
    ref = store.load(RID)["outbox"][-1]["ref"]
    assert store.update(RID, lambda r: worker._sending(r, ref, 0))
    slack[0].update(where("editor"))
    cli.main(["transfer", RID, "--to-agent", "research-editor"])
    item = store.load(RID)["outbox"][-1]
    assert item["return_receipt"] == dict(machine="testbox", runtime="claude", session_id="sid-writer")
    assert store.update(RID, core.mark_acked) == []
    transcript = tmp_path / "writer.jsonl"
    lookup = []

    def transcript_for(runtime, session_id):
        lookup.append((runtime, session_id))
        return transcript if session_id == "sid-writer" else None

    monkeypatch.setattr(cli.transcripts, "transcript", transcript_for)
    transcript.write_text(f'{{"type":"user","message":{{"content":"Reply (ref {ref}x)"}}}}\n')
    capsys.readouterr()
    cli.main(["inbox", "--reconcile", RID])
    assert "no new delivery receipt" in capsys.readouterr().out
    assert not store.load(RID)["outbox"][-1]["delivered_at"]
    transcript.write_text(f'{{"type":"user","message":{{"content":"Reply (ref {ref})"}}}}\n')

    monkeypatch.setenv("APPROVALS_MACHINE", "different-host")
    cli.main(["inbox", "--reconcile", RID])
    assert lookup == [("claude", "sid-writer")]
    assert not store.load(RID)["outbox"][-1]["delivered_at"]
    monkeypatch.setenv("APPROVALS_MACHINE", "testbox")
    cli.main(["inbox", "--reconcile", RID])
    assert "confirmed delivery in the recorded session" in capsys.readouterr().out
    cli.main(["inbox", "--reconcile", RID])
    assert "no new delivery receipt" in capsys.readouterr().out
    worker.record(RID, ref, router.Result("delivered"), 0)
    after = store.load(RID)
    assert after["reach"]["session_id"] == "sid-editor"
    assert after["outbox"][-1]["delivered_at"]
    assert sum(e["kind"] == "delivered" and e["ref"] == ref for e in after["events"]) == 1
    assert lookup == [("claude", "sid-writer"), ("claude", "sid-writer")]


def test_transferred_inbox_suppresses_acknowledged_notice(slack, tmp_path, capsys):
    submit(tmp_path, about="F-72")
    store.update(RID, lambda r: core.take_replies(r, [("12.1", "Already acknowledged.")]))
    ref = store.load(RID)["outbox"][-1]["ref"]
    assert store.update(RID, lambda r: listener.Listener._sending(r, ref, 0))
    assert store.update(RID, core.mark_acked) == ["feedback"]
    slack[0].update(where("editor"))
    cli.main(["transfer", RID, "--to-agent", "research-editor"])
    item = store.load(RID)["outbox"][-1]
    assert item["acked_at"] and "return_owner_revision" not in item
    capsys.readouterr()
    cli.main(["inbox"])
    assert "No approval answers waiting" in capsys.readouterr().out


@pytest.mark.parametrize("state,kind", SETTLED)
def test_reopen_archives_the_settled_version_and_requires_a_new_one(slack, tmp_path, monkeypatch, state, kind):
    submit(tmp_path, about="F-72")
    store.update(RID, lambda r: core.take_replies(r, [("12.1", "Check the full set.")]))
    settle(state)
    store.update(RID, lambda r: r.update(answers={"first": {"verdict": "approved", "words": "That row stands"}}))
    before = store.load(RID)
    when = store.now()
    monkeypatch.setattr(store, "now", lambda: when)
    cli.main(["reopen", RID, "--reason", "We checked the missing case."])
    rec = store.load(RID)
    assert rec["status"] == "revising" and rec["thread_ts"] == before["thread_ts"]
    assert len(rec["versions"]) == len(before["versions"]) == 1
    assert rec["versions"][0]["card"] == before["versions"][0]["card"]
    for key in ("decision", "answers", "withdrawn", "done"):
        assert rec["versions"][0].get(key) == before.get(key) and key not in rec
    assert rec["reopened"] == {"version": 1, "from_status": state, "kind": kind, "reason": "We checked the missing case.",
                               "at": rec["events"][-1]["at"], "sender": {}}
    assert rec["events"][:-1] == before["events"]
    assert rec["events"][-1]["kind"] == "reopened" and rec["events"][-1]["text"] == "We checked the missing case."
    assert rec["events"][-1]["from_status"] == state and rec["events"][-1]["reopen_kind"] == kind
    assert core.decide(rec, 1, "approved", "UAPPROVER") == "reopened"
    rendered = json.dumps(slack[2][-1][1])
    assert "Reopened, waiting for a new version" in rendered and "|approve" not in rendered
    revise(tmp_path)
    updated = store.load(RID)
    assert updated["status"] == "pending" and updated["thread_ts"] == before["thread_ts"]
    assert len(updated["versions"]) == 2 and not updated.get("reopened")
    assert updated["versions"][1]["reopen_kind"] == kind
    assert updated["versions"][0] == rec["versions"][0] and not updated.get("answers")
    assert core.decide(updated, 1, "approved", "UAPPROVER") == "stale"


def test_a_real_new_seat_can_reopen_and_revive_a_withdrawn_card(slack, tmp_path):
    submit(tmp_path, about="CR-72")
    cli.main(["withdraw", RID, "The proposal wasn't ready."])
    slack[0].update(where("editor"))
    cli.main(["reopen", RID])
    revise(tmp_path)
    rec = store.load(RID)
    assert rec["agent"] == "research-editor" and rec["reach"]["session_id"] == "sid-editor"
    assert rec["versions"][0]["withdrawn"]["text"] == "The proposal wasn't ready."


@pytest.mark.parametrize("state,default_kind", SETTLED)
def test_revise_settled_card_posts_a_new_round_under_the_original_receipt(slack, tmp_path, state, default_kind):
    submit(tmp_path, about="CR-72")
    settle(state)
    before = store.load(RID)
    thread = before["thread_ts"]
    # A reply on the settled card must still result in a full card in its thread.
    if state != "expired":
        store.update(RID, lambda r: core.take_replies(r, [("12.1", "Can we limit this to the first cohort?")]))
    changes = ["Limited to the first cohort", "Added a cap of $200"]
    kind = "revision" if default_kind == "milestone" else "milestone"
    draft = dict(SAMPLES["money"], about="CR-72", round_label="First cohort", reopen_kind=kind, addressed_changes=changes)
    cli.main(["revise", RID, payload(tmp_path / "revision.json", **draft)])
    rec = store.load(RID)
    previous, current = rec["versions"]
    assert rec["status"] == "pending" and rec["thread_ts"] == thread
    assert (current["reopen_kind"], current["round_label"], current["card"]["addressed_changes"]) == (kind, "First cohort", changes)
    assert previous["card"] == before["versions"][0]["card"]
    for key in ("decision", "answers", "withdrawn", "done"):
        assert previous.get(key) == before.get(key) and not rec.get(key)
    reopened, revised = rec["events"][-2:]
    assert (reopened["kind"], reopened["version"], reopened["from_status"], reopened["text"]) == (
        "reopened", 1, state, " ".join(changes))
    assert reopened["reopen_kind"] == kind
    assert (revised["kind"], revised["version"]) == ("revised", 2)
    posts = slack[1]
    blocks, _, options = next(post for i, post in enumerate(posts, 1) if f"{i}.1" == current["copy_ts"])
    assert options["thread_ts"] == thread
    rendered = json.dumps(blocks, ensure_ascii=False)
    assert "First cohort" in rendered and "What Changed Since Your Last Note" in rendered
    assert all(f"• {line}" in rendered for line in changes)
    assert "Prior decisions" in rendered and "*v1*" in rendered
    assert {el["value"] for b in blocks if b["type"] == "actions" for el in b["elements"] if "value" in el} >= {
        f"{RID}|2|approve", f"{RID}|2|change", f"{RID}|2|decline"}
    receipt = [blocks for ts, blocks in slack[2] if ts == thread][-1]
    assert len(receipt) == 1 and receipt[0]["accessory"]["value"] == f"{RID}|1|see"
    assert json.dumps(receipt[0]["text"]["text"], ensure_ascii=False)[1:-1] in rendered
    assert digest.waiting(rec)
    assert core.decide(rec, 2, "approved", "UAPPROVER") == "ok"


def test_two_step_reopen_carries_the_round_label_and_kind(slack, tmp_path):
    submit(tmp_path)
    settle("declined")
    cli.main(["reopen", RID, "--kind", "milestone", "--round-label", "First cohort"])
    assert store.load(RID)["reopened"]["round_label"] == "First cohort"
    revise(tmp_path)
    rec = store.load(RID)
    v = rec["versions"][-1]
    assert v["reopen_kind"] == "milestone" and v["round_label"] == "First cohort"
    assert "First cohort" in json.dumps(cards.card_blocks(rec, 2))


@pytest.mark.parametrize("field,value", [
    ("reopen_kind", "followup"), ("reopen_kind", None), ("round_label", 42), ("round_label", "x" * 61),
    ("addressed_changes", "A change"), ("addressed_changes", []), ("addressed_changes", ["change"] * 11),
    ("addressed_changes", [" "]), ("addressed_changes", [42]), ("addressed_changes", ["x" * 241]),
])
def test_round_metadata_is_validated(field, value):
    assert any(error.startswith(field) for error in cards.validate(dict(MONEY_REVISION, **{field: value}), revision=True))


def test_a_new_round_returns_to_the_current_and_next_morning_list(slack, tmp_path, monkeypatch):
    morning = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
    now = morning - timedelta(hours=2)
    monkeypatch.setattr(store, "now", lambda: now)
    monkeypatch.setattr(slackapi, "message_url", lambda ts, **kw: f"https://slack.test/p{ts}")
    submit(tmp_path)
    settle("done")
    store.update(RID, lambda r: core.add_status(r, "The first cohort needs its report.", "waiting"))
    now = morning
    digest.tick()
    assert not digest.load_state()["listed"]
    now += timedelta(hours=1)
    cli.main(["reopen", RID, "--reason", "The next cohort is ready."])
    digest.tick()
    assert not digest.load_state()["listed"]
    revise(tmp_path)
    rec = store.load(RID)
    digest.tick()
    assert digest.load_state()["listed"] == [RID]
    digest_ts = digest.load_state()["ts"]
    updated = json.dumps([blocks for ts, blocks in slack[2] if ts == digest_ts][-1])
    assert f"https://slack.test/p{rec['versions'][-1]['copy_ts']}|{RID}" in updated
    assert f"{RID}|2|approve" in updated
    digest.tick(morning + timedelta(days=1))
    assert digest.load_state()["listed"] == [RID]


def test_a_second_round_keeps_both_receipts_in_the_thread(slack, tmp_path, monkeypatch):
    submit(tmp_path, about="G-72")
    settle("approved")
    revise(tmp_path, round_label="First cohort")
    first = store.load(RID)
    settle("declined")
    deleted = []
    monkeypatch.setattr(slackapi, "delete", lambda ts, **kw: deleted.append(ts))
    revise(tmp_path, round_label="Second cohort")
    rec = store.load(RID)
    previous, current = rec["versions"][1:]
    assert rec["thread_ts"] == first["thread_ts"] and current["copy_ts"]
    assert previous["copy_ts"] == first["versions"][1]["copy_ts"] and not deleted
    receipt = [blocks for ts, blocks in slack[2] if ts == previous["copy_ts"]][-1]
    assert len(receipt) == 1 and "*v2* · First cohort · Declined" in receipt[0]["text"]["text"]
    root = [blocks for ts, blocks in slack[2] if ts == rec["thread_ts"]][-1]
    assert len(root) == 1 and "*v1* · Approved" in root[0]["text"]["text"]


def test_remote_submit_is_refused_at_the_file_hub(hubbox, slack, tmp_path, capsys):
    submit(tmp_path, about="B-72")
    settle("approved")
    draft = str(tmp_path / "card.json")
    assert f"approvals revise {RID}" in refuse(["submit", draft], capsys)
    assert config.COUNTER.read_text() == "2" and len(slack[1]) == 1
    cli.main(["submit", draft, "--allow-parallel", "Independent rollout on an unrelated surface"])
    assert store.load("AP-0002")["status"] == "pending"


def test_simultaneous_submits_cannot_both_create_the_same_open_card(slack):
    new = {"versions": [{"card": {"about": "B-72"}}], "status": "pending", "agent": "writer", "reach": slack[0]}

    def create(i):
        try:
            return store.create(deepcopy(new))["id"]
        except store.Refused:
            return "refused"

    with ThreadPoolExecutor(max_workers=2) as threads:
        assert sorted(threads.map(create, range(2))) == [RID, "refused"]
    assert config.COUNTER.read_text() == "2"


def test_backfill_survives_a_record_that_protects_the_proposal_json(slack, tmp_path, monkeypatch):
    submit(tmp_path, about="PL-72")
    store.update(RID, lambda r: legacy_continue(r, "AP-1570"))
    saved = store.load(RID)
    immutable = deepcopy(saved["versions"][0]["card"])
    record = store.Record("http://unused.test", "made-up")

    def call(method, path, body=None):
        assert path == f"/api/cards/{RID}"
        if method == "GET":
            return 200, {"record": deepcopy(saved), "rev": 1}
        assert method == "PUT"
        assert body["record"]["versions"][0]["card"] == immutable
        saved.update(deepcopy(body["record"]))
        return 200, {"rev": 2}

    monkeypatch.setattr(record, "call", call)
    monkeypatch.setattr(store, "record", lambda: record)
    monkeypatch.setattr(config, "lists", lambda: None)
    cli.main(["status", RID, "--continues", "AP-1571"])
    assert saved["versions"][0]["continues"] == "AP-1571"
    assert saved["timeline"][-1]["continues"] == "AP-1571"
    assert "Continues AP-1571" in json.dumps(slack[2][-1][1])


def test_transferred_card_follows_its_signed_process_owner(slack, tmp_path, capsys, monkeypatch):
    submit(tmp_path, about="PL-72")
    slack[0].update(where("editor-v2"))
    cli.main(["transfer", RID, "--to-agent", "research-editor-v2"])
    original = store.load(RID)
    home = tmp_path / "jobs" / "example" / "homes" / "process-owners" / "M-42"
    home.mkdir(parents=True)
    monkeypatch.chdir(home)
    monkeypatch.setenv("PD_PROCESS", "PV-1")
    monkeypatch.setenv("PD_OWNER_MEMBER", "M-42")
    monkeypatch.setenv("PD_OWNER_SEAT", "research-editor-v2")
    slack[0].update(cwd=str(home), seat=None, session_id="new-session", agent=None)
    identity = {"member": "M-42", "actor": "research-editor-v2", "agent": "Editor", "proof": "signed"}
    monkeypatch.setattr(cli, "_approval_asker", lambda **kw: identity if kw.get("terminal") else {})
    draft = payload(tmp_path / "revision.json", revision=True, about="PL-72")
    for key, other in [("actor", "research-writer"), ("member", "M-43")]:
        with monkeypatch.context() as m:
            m.setitem(identity, key, other)
            assert "Run this command from that seat" in refuse(["revise", RID, draft], capsys)
    cli.main(["revise", RID, draft])
    current = store.load(RID)
    assert current["reach"]["seat"] == original["reach"]["seat"]
    assert current["reach"]["session_id"] == "new-session"
    assert current["thread_ts"] == original["thread_ts"]
    assert len(current["versions"]) == 2
    monkeypatch.setattr(pods, "listed", lambda *_: {("research", "reviewer"): (None, "p1")})
    cli.main(["transfer", RID, "--to-agent", "research-reviewer"])
    assert store.load(RID)["agent"] == "research-reviewer"
