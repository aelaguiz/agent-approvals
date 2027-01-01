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


def test_the_agent_is_given_the_cards_page_before_its_slack_thread(slack, tmp_path, capsys):
    submit(tmp_path)
    assert capsys.readouterr().out.splitlines()[-2:] == [RID, "https://slack.test/p1.1"]   # no record set up
    config.CONFIG.write_text(json.dumps(dict(config.file_settings(), public_record_url="https://pod.test")))
    page = f"https://pod.test/#/thing/{RID}"
    cli.main(["recover", RID])
    assert capsys.readouterr().out.splitlines() == [
        RID, page, "Slack thread, only for replying there: https://slack.test/p1.1"]
    cli.main(["show", RID])
    shown = json.loads(capsys.readouterr().out)
    assert (shown["link"], shown["slack_thread"]) == (page, "https://slack.test/p1.1")
    assert store.load(RID)["link"] == "https://slack.test/p1.1"   # the saved card still knows its thread


def test_show_links_a_card_asked_again_to_its_newest_message(slack, tmp_path, capsys):
    submit(tmp_path)
    config.CONFIG.write_text(json.dumps(dict(config.file_settings(), public_record_url="https://pod.test")))

    def shown():
        capsys.readouterr()
        cli.main(["show", RID])
        return json.loads(capsys.readouterr().out)["slack_thread"]

    first = {"thread_ts": "1.1", "link": "https://slack.test/archives/C1/p11"}
    v2 = {"n": 2, "card": store.load(RID)["versions"][0]["card"], "copy_ts": "2.5"}
    store.update(RID, lambda r: r.update(first, versions=r["versions"] + [v2]))
    assert shown() == first["link"]   # an ordinary new version is drawn in the first message too
    store.update(RID, lambda r: r["versions"][-1].update(reopen_kind="revision"))
    assert shown() == "https://slack.test/archives/C1/p25"


@pytest.mark.parametrize("target", ["F-72", "PL-72", "X-72", "CR-72", "B-72"])
def test_a_different_ask_about_the_same_thing_goes_up_beside_the_open_card(slack, tmp_path, capsys, target):
    submit(tmp_path, about=target)
    same = payload(tmp_path / "again.json", about=target)
    changed = payload(tmp_path / "changed.json", about=target, part_of="A differently titled initiative")
    assert f"already created as {RID}" in refuse(["submit", same], capsys)   # the same ask shows the open card
    assert f"already has {RID} with different card details" in refuse(["submit", changed], capsys)   # a retry
    store.update(RID, lambda r: r.update(created=store.iso(store.now() - timedelta(minutes=20))))
    assert f"already created as {RID}" in refuse(["submit", same], capsys)   # however old the open card is
    cli.main(["submit", changed])   # out of the retry window, changed details are a question of their own
    assert f"already created as {RID}" in refuse(["submit", same], capsys)   # still the original's, not AP-0002's
    other = payload(tmp_path / "other.json", about=target, title="A second question about the same thing")
    cli.main(["submit", other])   # D24: a different question about one thing needs no override
    assert len(store.all_records()) == 3 and config.COUNTER.read_text() == "4"


def test_only_an_explicit_reason_allows_parallel_open_asks(slack, tmp_path, capsys):
    submit(tmp_path, about="PL-72")
    draft = str(tmp_path / "card.json")
    assert "needs the reason" in refuse(["submit", draft, "--allow-parallel", "   "], capsys)
    cli.main(["submit", draft, "--allow-parallel", "The two rollout surfaces can be decided separately."])
    assert store.load("AP-0002")["allow_parallel"] == "The two rollout surfaces can be decided separately."
    assert store.load(RID)["status"] == "pending"


def test_free_form_about_explicit_sets_and_a_single_card_all_go_up(slack, tmp_path, capsys):
    submit(tmp_path, title="Explore F-72 pricing options", about="F-72 and other ideas")
    submit(tmp_path, title="Explore F-72 rollout timing", about="F-72 and other ideas")
    a = payload(tmp_path / "one.json", title="Move $20,000 for F-72 part one", about="F-72")
    b = payload(tmp_path / "two.json", title="Move $20,000 for F-72 part two", about="F-72")
    cli.main(["submit", a, b])
    assert store.load("AP-0003")["set"] == {"n": 1, "of": 2}
    assert store.load("AP-0004")["set"] == {"n": 2, "of": 2}
    c = payload(tmp_path / "three.json", title="Move $20,000 for F-72 standalone follow-up", about="F-72")
    cli.main(["submit", c])
    assert store.load("AP-0005")["status"] == "pending"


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
                               "at": rec["events"][-1]["at"]}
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
    submit(tmp_path, about="G-1")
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
    submit(tmp_path, about="G-1")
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


def test_backfill_survives_a_record_that_protects_the_proposal_json(slack, tmp_path, monkeypatch):
    submit(tmp_path, about="PL-72")
    store.update(RID, lambda r: legacy_continue(r, "AP-1570"))
    saved = store.load(RID)
    immutable = deepcopy(saved["versions"][0]["card"])
    record = store.Record("http://unused.test", "made-up")

    def call(method, path, body=None):
        assert path == f"/api/pod/cards/{RID}"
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




def test_yes_by_is_set_on_submit_revise_and_an_open_card_without_a_version_or_message(slack, tmp_path, capsys):
    _, posts, updates, notes = slack
    submit(tmp_path, "--yes-by", "2026-12-24 12:00", about="PL-72")
    assert store.load(RID)["yes_by"] == "2026-12-24T12:00:00+00:00"   # the test config's timezone is UTC

    before, counts = store.load(RID), (len(posts), len(updates), len(notes))
    cli.main(["status", RID, "--yes-by", "2026-12-23T15:00-06:00"])
    rec = store.load(RID)
    assert rec == dict(before, yes_by="2026-12-23T15:00:00-06:00")    # the closing time, versions, outbox: all as they were
    assert (len(posts), len(updates), len(notes)) == counts
    assert "Dec 23 9:00 pm" in capsys.readouterr().out
    cli.main(["status", RID, "--yes-by", "none"])
    assert store.load(RID) == {k: v for k, v in before.items() if k != "yes_by"}

    assert "takes a date and time" in refuse(["status", RID, "--yes-by", "Thursday noon"], capsys)
    cli.main(["status", RID, "--yes-by", "2026-12-23 15:00"])
    revise(tmp_path)
    assert store.load(RID)["yes_by"] == "2026-12-23T15:00:00+00:00"   # the next version keeps it
    cli.main(["revise", RID, payload(tmp_path / "r3.json", revision=True, title="Another title"), "--yes-by", "2026-12-26 09:00"])
    assert store.load(RID)["yes_by"] == "2026-12-26T09:00:00+00:00"


def test_a_card_reopened_for_another_decision_starts_without_the_old_yes_by(slack, tmp_path):
    submit(tmp_path, "--yes-by", "2026-12-24 12:00", about="PL-72")
    settle("approved")
    revise(tmp_path)
    assert "yes_by" not in store.load(RID)


def test_a_settled_feature_card_needs_its_design_run_to_come_back(slack, tmp_path, capsys):
    small = "A cut-off word put right on one button."
    draft = dict(SAMPLES["content"], type="feature", about="F-72")
    cli.main(["submit", payload(tmp_path / "card.json", **draft, no_design_run=small)])
    waiting = payload(tmp_path / "waiting.json", **draft, answers="correction: the word was wrong", changes="the word")
    cli.main(["revise", RID, waiting])   # a version of a card still waiting isn't asked
    settle("withdrawn")
    with pytest.raises(SystemExit):
        cli.main(["revise", RID, payload(tmp_path / "bare.json", **draft, addressed_changes=["Drawn again"], test=True)])
    assert "no design run" in capsys.readouterr().err
    assert store.load(RID)["status"] == "withdrawn"
    again = "A control put back where it was before."
    del draft["about"]   # a new version may leave it out
    cli.main(["revise", RID, payload(tmp_path / "again.json", **draft, addressed_changes=["Drawn again"], no_design_run=again)])
    rec = store.load(RID)
    assert rec["status"] == "pending" and rec["no_design_run"] == again
    assert "no_design_run" not in rec["versions"][-1]["card"]
