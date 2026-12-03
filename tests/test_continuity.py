"""One decision keeps its card when the agent, deadline, or milestone changes."""
import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta

import pytest

from approvals import cards, cli, config, core, listener, pods, reach, reader, router, slackapi, store
from samples import MONEY_REVISION, SAMPLES
from test_hub import hubbox  # noqa: F401 (fixture)


RID = "AP-0001"


def where(copy, machine="testbox", agent=None):
    return {"agent": agent or f"research-{copy}", "runtime": "claude", "session_id": f"sid-{copy}",
            "machine": machine, "cwd": f"/brain/pods/research/{copy}", "herdr_session": "brain",
            "seat": {"pod_command": "/brain/pod", "herdr_session": "brain", "pod": "research", "copy": copy},
            "updated": store.iso()}


@pytest.fixture
def slack(monkeypatch):
    session = where("writer", agent="Research pod · Writer")
    posts, updates, notes = [], [], []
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


@pytest.mark.parametrize("bad", [None, ["AP-1"], "ap-1", "AP-1\n", "AP-12 extra", "F-123"])
def test_submit_rejects_an_invalid_continues(slack, tmp_path, capsys, bad):
    err = refuse(["submit", payload(tmp_path / "bad.json", continues=bad)], capsys)
    assert "continues must be an approval ID" in err
    assert not slack[1] and not store.all_records()


def test_continues_is_visible_at_the_top_and_reader_includes_it(slack, tmp_path):
    settings = json.loads(config.CONFIG.read_text())
    config.CONFIG.write_text(json.dumps(dict(settings, public_record_url="https://pod.test/")))
    submit(tmp_path, about="PL-72", continues="AP-0173")
    rec = store.load(RID)
    card = rec["versions"][0]["card"]
    assert "CONTINUES: AP-0173" in reader.card_text(card)
    assert "Continues <https://pod.test/#/thing/AP-0173|AP-0173>" in json.dumps(slack[1][0][0][2])
    assert "Continues <https://pod.test/#/thing/AP-0173|AP-0173>" == rec["timeline"][0]["text"]


def test_a_continuation_link_is_not_a_claim_about_who_approved_it(slack, tmp_path, capsys):
    submit(tmp_path, about="PL-72")
    store.update(RID, lambda r: core.decide(r, 1, "approved", "Reviewer", where="deputy"))
    capsys.readouterr()
    submit(tmp_path, about="PL-72", continues=RID)
    assert store.load("AP-0002")["versions"][0]["card"]["continues"] == RID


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
    submit(tmp_path, about="F-72 and other ideas")
    submit(tmp_path, about="F-72 and other ideas")
    a = payload(tmp_path / "one.json", about="F-72")
    b = payload(tmp_path / "two.json", about="F-72")
    cli.main(["submit", a, b])
    assert store.load("AP-0003")["set"] == {"n": 1, "of": 2}
    assert store.load("AP-0004")["set"] == {"n": 2, "of": 2}
    assert "already has AP-0003" in refuse(["submit", a], capsys)


@pytest.mark.parametrize("state", ["withdrawn", "expired"])
def test_a_recent_closure_dates_from_closing_and_only_its_link_permits_a_new_milestone(slack, tmp_path, capsys, state):
    submit(tmp_path, about="PL-72")
    store.update(RID, lambda r: r.update(created=store.iso(store.now() - timedelta(days=35))))
    if state == "withdrawn":
        cli.main(["withdraw", RID, "The proposal needs more work."])
    else:
        store.update(RID, core.expire)
    draft = str(tmp_path / "card.json")
    err = refuse(["submit", draft, "--allow-parallel", "New scope"], capsys)
    assert f"{RID} ({state}) in the last 14 days" in err
    assert f"`approvals reopen {RID}`, then `approvals revise {RID} <card.json>`" in err
    assert f'"continues": "{RID}"' in err
    assert "in the last 14 days" in refuse(["submit", payload(tmp_path / "wrong.json", about="PL-72", continues="AP-0123")], capsys)
    submit(tmp_path, about="PL-72", continues=RID)
    assert store.load(RID)["status"] == state and store.load("AP-0002")["versions"][0]["card"]["continues"] == RID


def test_an_old_closed_card_no_longer_blocks_a_new_ask(slack, tmp_path, monkeypatch):
    submit(tmp_path, about="B-72")
    cli.main(["withdraw", RID, "Not going ahead."])
    later = store.now() + timedelta(days=15)
    monkeypatch.setattr(store, "now", lambda: later)
    submit(tmp_path, about="B-72")
    assert len(store.all_records()) == 2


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


@pytest.mark.parametrize("state", ["withdrawn", "expired"])
def test_reopen_keeps_the_old_proposal_and_discussion_and_only_the_next_version_can_be_approved(slack, tmp_path, state):
    submit(tmp_path, about="F-72")
    store.update(RID, lambda r: core.take_replies(r, [("12.1", "Check the full set.")]))
    if state == "withdrawn":
        cli.main(["withdraw", RID, "The premise wasn't ready."])
    else:
        store.update(RID, core.expire)
    before = store.load(RID)
    cli.main(["reopen", RID, "--reason", "We checked the missing case."])
    rec = store.load(RID)
    assert rec["status"] == "revising" and rec["thread_ts"] == before["thread_ts"]
    assert len(rec["versions"]) == len(before["versions"]) == 1
    assert rec["versions"][0]["card"] == before["versions"][0]["card"]
    assert rec["events"][:-1] == before["events"] and rec["events"][-1]["from_status"] == state
    assert rec["events"][-1]["text"] == "We checked the missing case."
    assert core.decide(rec, 1, "approved", "UAPPROVER") == "reopened"
    rendered = json.dumps(slack[2][-1][1])
    assert "Reopened, waiting for a new version" in rendered and "|approve" not in rendered
    revise(tmp_path)
    updated = store.load(RID)
    assert updated["status"] == "pending" and updated["thread_ts"] == before["thread_ts"]
    assert len(updated["versions"]) == 2 and not updated.get("reopened")


def test_a_real_new_seat_can_reopen_and_revive_a_withdrawn_card(slack, tmp_path):
    submit(tmp_path, about="CR-72")
    cli.main(["withdraw", RID, "The proposal wasn't ready."])
    slack[0].update(where("editor"))
    cli.main(["reopen", RID])
    revise(tmp_path)
    rec = store.load(RID)
    assert rec["agent"] == "research-editor" and rec["reach"]["session_id"] == "sid-editor"
    assert rec["versions"][0]["withdrawn"]["text"] == "The proposal wasn't ready."


@pytest.mark.parametrize("state", ["approved", "done", "declined"])
def test_decided_cards_are_not_reopened_and_allow_new_milestones(slack, tmp_path, capsys, state):
    submit(tmp_path, about="CR-72")
    store.update(RID, lambda r: core.decide(r, 1, "declined" if state == "declined" else "approved", "UAPPROVER"))
    if state == "done":
        cli.main(["done", RID, "Checked the first milestone."])
    err = refuse(["reopen", RID], capsys)
    assert f"{RID} is {state}" in err and f'"continues": "{RID}"' in err and "new milestone" in err
    assert "Only an open card" in refuse(["transfer", RID, "--to-agent", "research-editor"], capsys)
    assert "Only pending or revising" in refuse(["status", RID, "--continues", "AP-0213"], capsys)
    submit(tmp_path, about="CR-72")
    assert store.load(RID)["status"] == state and store.load("AP-0002")["status"] == "pending"


def test_remote_submit_is_refused_at_the_file_hub(hubbox, slack, tmp_path, capsys):
    submit(tmp_path, about="B-72")
    assert "already has AP-0001" in refuse(["submit", str(tmp_path / "card.json")], capsys)
    assert config.COUNTER.read_text() == "2" and len(slack[1]) == 1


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
    submit(tmp_path, about="PL-72", continues="AP-1570")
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
