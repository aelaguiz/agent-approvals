import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from approvals import cli, config, core, digest, listener, reach, slackapi, store
from samples import SAMPLES
from test_cards_store import make_rec
from test_sets import card_files


@pytest.fixture
def named():
    s = json.loads(config.CONFIG.read_text())
    s["approvers"] = {"alex": {"channel": "CALEX", "approver": "UALEX", "approver_name": "Alex"}}
    config.CONFIG.write_text(json.dumps(s))


def test_submit_set_targets_named_person_and_rejects_unknown(named, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-asker")
    posts = []
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, **kw: posts.append((blocks, kw)) or f"{len(posts)}.0")
    monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/{kw.get('channel_id')}/{ts}")
    paths = card_files(tmp_path, 2)
    with pytest.raises(SystemExit):
        cli.main(["submit", *paths, "--to", "missing"])
    assert "configured names: alex" in capsys.readouterr().err
    assert not posts and not store.all_records()
    cli.main(["submit", *paths, "--to", "alex", "--agent", "Support · lead"])
    records = store.all_records()
    assert len(records) == 2 and all(r["target"] == "alex" for r in records)
    assert all(p[1]["channel_id"] == "CALEX" for p in posts)
    assert all("/CALEX/" in r["link"] for r in records)


def test_card_files_own_to_line_names_the_approver(named, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-asker")
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, **kw: f"{len(store.all_records())}.0")
    monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: f"https://slack.test/{ts}")
    paths = card_files(tmp_path, 2)

    def say(path, to):
        card = json.loads(open(path).read())
        card.pop("to", None)
        open(path, "w").write(json.dumps(card | ({"to": to} if to else {})))

    def refused(*args):
        with pytest.raises(SystemExit):
            cli.main(["submit", *args, "--agent", "Support · lead"])
        assert not store.all_records()
        return capsys.readouterr().err

    default = config.target()["approver_name"]
    say(paths[0], "alex")
    assert "Make them agree" in refused(paths[0], "--to", "other")
    assert "different ones" in refused(*paths)
    say(paths[1], "nobody")
    assert "configured names: alex" in refused(paths[1])
    say(paths[0], "Alex")
    cli.main(["submit", paths[0], "--agent", "Support · lead"])
    say(paths[1], default)
    cli.main(["submit", paths[1], "--agent", "Support · lead"])
    first, second = sorted(store.all_records(), key=lambda r: r["id"])
    assert first["target"] == "alex" and "to" not in first["versions"][0]["card"]
    assert second.get("target") is None


def test_click_popup_and_reply_only_count_named_person(named, monkeypatch):
    rec = make_rec(SAMPLES["money"], target="alex")
    store.save(rec)
    notices = []
    monkeypatch.setattr(slackapi, "ephemeral", lambda user, text, thread_ts=None, **kw: notices.append((text, kw)))
    L = listener.Listener()
    def press(user):
        return L.handle_click({"user": {"id": user}, "actions": [{"value": "AP-0001|1|approve"}],
                               "channel": {"id": "CALEX"}})
    press("UAPPROVER")()
    assert notices[0][0] == "Only Alex can decide approvals."
    assert store.load(rec["id"])["status"] == "pending"
    view = {"callback_id": "approvals", "private_metadata": "AP-0001|1|change", "state": {"values": {"words": {"words": {"value": "fix"}}}}}
    response, _ = L.handle_submission({"user": {"id": "UAPPROVER"}, "view": view})
    assert response["errors"]["words"] == "Only Alex can decide approvals."
    assert not listener.is_approver({"user": "UAPPROVER"}, rec)
    assert listener.is_approver({"user": "UALEX"}, rec)
    response, follow_up = L.handle_submission({"user": {"id": "UALEX"}, "view": view})
    assert response is None and follow_up is not None
    assert store.load(rec["id"])["status"] == "revising"
    store.save(rec)
    assert press("UALEX") is not None
    result = store.load(rec["id"])
    assert result["status"] == "approved" and "Alex approved" in result["outbox"][0]["text"]


def test_legacy_and_missing_target(named, monkeypatch):
    old = make_rec(SAMPLES["money"])
    assert listener.is_approver({"user": "UAPPROVER"}, old)
    channels = []
    client = SimpleNamespace(chat_update=lambda **kw: channels.append(kw["channel"]))
    monkeypatch.setattr(slackapi, "client", lambda: client)
    core.refresh_cards(old)
    assert channels == ["CTEST"]
    missing = dict(old, target="missing")
    with pytest.raises(config.ConfigError, match="Unknown approver"):
        core.refresh_cards(missing)
    assert channels == ["CTEST"]


def test_deputy_does_not_hear_or_call_other_persons_card(named, monkeypatch, capsys):
    deputy = {"reach": {"agent": "Deputy", "session_id": "sid-dep", "machine": "testbox"}, "live": True, "test": False}
    store.set_deputy(deputy)
    monkeypatch.setattr(reach, "capture", lambda *a: {"agent": "Deputy", "session_id": "sid-dep", "machine": "testbox"})
    rec = make_rec(SAMPLES["money"], target="alex", reach={"session_id": "sid-asker"})
    store.save(rec)
    store.update(rec["id"], lambda r: core.tell_deputy(r, "new card"))
    assert not store.load(rec["id"])["outbox"]
    assert core.call(rec, "approve", "ok", "Deputy", True) == "this card is for a different approver"
    cli.main(["show", rec["id"]])
    assert rec["id"] in capsys.readouterr().out
    cli.main(["history"])
    assert rec["id"] in capsys.readouterr().out


@pytest.mark.parametrize("target", ["alex", None])
def test_a_named_approvers_list_shows_the_deputys_view(named, monkeypatch, target):
    now = datetime(2026, 10, 26, 8, tzinfo=timezone.utc)
    call = {"version": 1, "call": "his", "why": "Costs <$40> a month.", "by": "Deputy", "at": store.iso(now), "live": True}
    due = store.iso(now.replace(hour=20))
    store.save(make_rec(SAMPLES["money"], id="AP-0001", target=target, deadline=due, thread_ts="1.0", calls=[call]))
    store.save(make_rec(SAMPLES["money"], id="AP-0002", target=target, deadline=due, thread_ts="2.0"))
    posts = []
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, **kw: posts.append((blocks, kw)) or "9.0")
    monkeypatch.setattr(slackapi, "message_url", lambda ts, **kw: f"https://slack.test/{ts}")
    digest.tick(now, target=target)
    shown = json.dumps(posts[0][0], ensure_ascii=False)
    assert shown.count("Deputy left this for you: Costs &lt;$40&gt; a month.") == (1 if target else 0)


def test_morning_and_requested_lists_are_separate(named, monkeypatch):
    now = datetime(2026, 10, 26, 8, tzinfo=timezone.utc)
    old = make_rec(SAMPLES["money"], id="AP-0001", deadline=store.iso(now))
    new = make_rec(SAMPLES["money"], id="AP-0002", target="alex", deadline=store.iso(now), thread_ts="2.0")
    store.save(old)
    store.save(new)
    posts = []
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, **kw: posts.append((blocks, text, kw)) or f"{len(posts)}.0")
    monkeypatch.setattr(slackapi, "update", lambda *a, **kw: None)
    monkeypatch.setattr(slackapi, "message_url", lambda ts, **kw: f"https://slack.test/{kw.get('channel_id', 'CTEST')}/{ts}")
    digest.tick(now)
    digest.tick(now, target="alex")
    assert len(posts) == 2
    assert "<@UAPPROVER>" in posts[0][1] and "AP-0001" in json.dumps(posts[0][0]) and "AP-0002" not in json.dumps(posts[0][0])
    assert "<@UALEX>" in posts[1][1] and "AP-0002" in json.dumps(posts[1][0]) and "AP-0001" not in json.dumps(posts[1][0])
    assert posts[1][2]["channel_id"] == "CALEX"
    digest.tick(now, asked=True, target="alex")
    assert len(posts) == 3 and "<@UALEX>" not in posts[2][1]
    assert digest.load_state()["ts"] == "1.0" and digest.load_state("alex")["ts"] == "3.0"
    assert (config.HOME / "digest-alex.json").exists()


def test_replies_are_read_from_named_channel_and_only_from_named_person(named, monkeypatch):
    rec = make_rec(SAMPLES["money"], target="alex")
    store.save(rec)
    reads = []
    monkeypatch.setattr(slackapi, "replies", lambda ts, oldest=None, **kw: reads.append(kw) or [
        {"ts": "2.0", "user": "UAPPROVER", "text": "wrong person"},
        {"ts": "3.0", "user": "UALEX", "text": "please revise"}])
    monkeypatch.setattr(listener.Listener, "try_refresh", lambda *a: None)
    listener.Listener().poll_thread(rec)
    out = store.load(rec["id"])["outbox"]
    assert reads == [{"channel_id": "CALEX"}]
    assert len(out) == 1 and "Alex replied" in out[0]["text"] and "wrong person" not in out[0]["text"]


def test_requested_list_uses_approver_and_channel(named, monkeypatch):
    calls = []
    monkeypatch.setattr(digest, "load_state", lambda target=None: {"ts": "1.0"})
    monkeypatch.setattr(slackapi, "history", lambda ts, **kw: [{"user": "UALEX", "ts": "2.0"}])
    monkeypatch.setattr(digest, "tick", lambda **kw: calls.append(kw))
    listener.Listener().lists()
    assert calls == [{"asked": False}, {"asked": True, "target": "alex"}]


def test_named_person_is_recognized_in_source_thread(named, monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-asker")
    posts = []
    monkeypatch.setattr(slackapi, "thread_link", lambda link: {"channel": "CSOURCE", "root_ts": "7.0", "link": link})
    monkeypatch.setattr(slackapi, "read_thread", lambda thread: thread.update(readable=True, user="UALEX", text="My request"))
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, **kw: posts.append((blocks, kw)) or f"{len(posts)}.0")
    monkeypatch.setattr(slackapi, "permalink", lambda ts, **kw: "https://slack.test/card")
    cli.main(["submit", *card_files(tmp_path, 1), "--to", "alex", "--agent", "Support · lead",
              "--thread", "https://slack.test/source"])
    rec = store.all_records()[0]
    assert rec["thread"]["approver"] and "user" not in rec["thread"]
    assert posts[0][1]["channel_id"] == "CALEX" and posts[1][1]["channel_id"] == "CSOURCE"


def test_socket_watches_named_channel_and_keeps_threads_in_each_channel_distinct(named, monkeypatch):
    default = make_rec(SAMPLES["money"], id="AP-0001", thread_ts="1.1")
    other = make_rec(SAMPLES["money"], id="AP-0002", target="alex", thread_ts="1.1")
    store.save(default)
    store.save(other)
    L = listener.Listener()
    client = SimpleNamespace(send_socket_mode_response=lambda response: None)
    def event(channel):
        return SimpleNamespace(type="events_api", envelope_id="event", payload={"event": {
            "type": "message", "channel": channel, "user": "UALEX", "thread_ts": "1.1"}})
    L.on_socket(client, event("CUNSERVED"))
    assert not L.poke
    L.on_socket(client, event("CALEX"))
    assert L.poke == {("CALEX", "1.1")}
    polled = []
    monkeypatch.setattr(L, "poll_thread", lambda rec: polled.append(rec["id"]))
    L.poll_once()
    assert set(polled) == {"AP-0001", "AP-0002"} and polled[0] == "AP-0002"


def test_poll_resolves_each_watched_approver_once_per_pass(named, monkeypatch):
    records = [make_rec(SAMPLES["money"], id=f"AP-{n:04d}", thread_ts=f"{n}.1", target=target)
               for n, target in enumerate([None, None, "alex", "alex"], 1)]
    for rec in records:
        store.save(rec)
    hub = listener.Listener()
    reads = []
    original = config.card_target

    def target(rec):
        reads.append(rec.get("target"))
        return original(rec)

    monkeypatch.setattr(config, "card_target", target)
    monkeypatch.setattr(hub, "poll_thread", lambda rec: None)
    hub.poll_once()
    hub.poll_once()
    assert reads.count(None) == reads.count("alex") == 2


@pytest.mark.parametrize("what", ["his", "bounce"])
def test_deputy_leaves_a_view_on_a_named_card_it_never_held(named, monkeypatch, what):
    """A card posted before the hub held named approvers' cards has no mark; only an approval needs one."""
    now = datetime(2026, 10, 26, 8, tzinfo=timezone.utc)
    rec = make_rec(SAMPLES["money"], id="AP-0002", target="alex", deadline=store.iso(now.replace(hour=20)), thread_ts="2.0",
                   reach={"session_id": "sid-asker"})
    store.save(rec)
    posts, edits = [], []
    client = SimpleNamespace(chat_update=lambda **kw: edits.append(kw))
    monkeypatch.setattr(slackapi, "client", lambda: client)
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, **kw: posts.append((blocks, text, kw)) or "3.0")
    monkeypatch.setattr(slackapi, "message_url", lambda ts, **kw: f"https://slack.test/{ts}")
    asked = lambda *a: store.update(rec["id"], lambda r: core.call(r, *a, "Deputy", True))
    assert asked("approve", "ok") == "this card is for a different approver"
    assert asked(what, "Costs <$40> a month.") == "ok"
    assert asked("approve", "ok") != "ok"
    core.refresh_and_clear(rec["id"], only_dirty=True)
    saved = store.load(rec["id"])
    assert posts == [] and {(e["channel"], e["ts"]) for e in edits} == {("CALEX", "2.0")}   # drawn again in place
    assert "Costs &lt;$40&gt; a month." in json.dumps(edits, default=str)
    assert "deputy_reads" not in saved and not saved.get("held") and not saved.get("to_post") and not saved["decision"]
    assert saved["status"] == ("pending" if what == "his" else "bounced")
    assert [i["kind"] for i in saved["outbox"]] == ([] if what == "his" else ["bounced"])   # its maker only


def test_list_for_one_leader_counts_what_waits_on_them(named, capsys):
    def card(title, to=None, status="pending", closes="2030-01-0{}T18:00:00+00:00", day=2, **more):
        rec = make_rec(dict(SAMPLES["money"]), status=status)
        rec.update({"title": title, "thread_ts": f"{len(store.all_records())}.1", "test": config.is_test_run(),
                    "deadline": closes.format(day)}, **({"target": to} if to else {}), **more)
        return store.create(rec)["id"]
    late, soon = card("late", "alex", day=5), card("soon", "alex", day=3)
    asked = card("asked", "alex", status="question", day=4)
    later = card("later", "alex", sleep={"until": "2029-12-30T15:00:00+00:00", "at": store.iso()})
    urgent = card("urgent", "alex", day=6, yes_by="2030-01-02T18:00:00+00:00")
    slack = card("needed after it closes", "alex", day=4, yes_by="2030-01-07T18:00:00+00:00")
    mine = card("mine")
    for status in ("approved", "expired", "withdrawn", "done", "declined"):
        card(status, "alex", status=status)
    card("never posted", "alex", thread_ts=None)
    step = card("one tap left", "alex", status="approved", day=1,
                timeline=[{"kind": "on_you", "text": "One tap from you.", "at": "2029-12-01T15:00:00+00:00"}])

    cli.main(["list", "--for", "Alex"])
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "6 cards are waiting for Alex"
    assert [line.split()[0] for line in out[1:6]] == [urgent, soon, asked, slack, late]
    assert "yes needed by Jan 2" in out[1] and "closes Jan 6" in out[1] and "closes Jan 3" in out[2]
    assert "needed by" not in out[4]
    assert out[6].startswith(f"{step}  approved, one step left for them  ")
    assert out[7] == "Not counted, because Alex put them off:" and out[8].startswith(later) and len(out) == 9

    cli.main(["list", "--for"])
    out = capsys.readouterr().out
    assert "1 card is waiting for " + config.target()["approver_name"] in out and mine in out and "for Alex" in out
    with pytest.raises(SystemExit):
        cli.main(["list", "--for", "nobody"])
    assert "Alex" in capsys.readouterr().err
