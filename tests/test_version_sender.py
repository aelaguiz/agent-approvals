import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from approvals import cards, cli, core, digest, slackapi, store, transcripts
from samples import MONEY_REVISION, SAMPLES
from test_cards_store import make_rec


def rollout(tmp_path, *rows):
    path = tmp_path / "rollout.jsonl"
    meta = ("session_meta", {"id": "thread", "session_id": "conversation"})
    event_time = "2020-01-01T00:00:01.250Z"
    path.write_text("".join(json.dumps({"type": kind, "payload": payload, "timestamp": event_time}) + "\n"
                            for kind, payload in (meta, *rows)))
    return path


def task(kind, turn):
    return "event_msg", {"type": kind, "turn_id": turn}


def context(turn, model, effort):
    return "turn_context", {"turn_id": turn, "model": model, "effort": effort}


def usage(turn, model, thread="thread"):
    return "token_usage_record", {"turn_id": turn, "thread_id": thread, "session_id": "conversation", "model": model}


def test_exact_tool_use_does_not_inherit_an_earlier_effort(tmp_path):
    path = rollout(tmp_path, task("task_started", "older"), context("older", "gpt-5", "high"),
                   task("task_complete", "older"), task("task_started", "current"),
                   context("current", "gpt-6.3-astra", None),
                   ("response_item", {"type": "function_call", "call_id": "send"}))
    assert transcripts.codex_sending_turn(path, "thread", call="send") == ("current", "gpt-6.3-astra", None)
    assert transcripts.codex_sending_turn(path, "wrong-thread", call="send") is None
    assert transcripts.codex_sending_turn(path, "thread", turn="older") is None
    assert transcripts.codex_sending_turn(path, "thread", call="different-tool") is None


@pytest.mark.parametrize("extra,launch_second,expected", [
    ([], 2, ("current", "gpt-6.3-astra", "medium")),
    ([], 1, None),
    ([usage("current", "gpt-5")], 2, None),
    ([usage("current", "gpt-6.3-astra", "other-thread")], 2, None),
    ([task("task_complete", "current")], 2, None),
    ([task("task_started", "another")], 2, None),
    ([context("current", "gpt-6.3-astra", "high")], 2, None),
])
def test_nested_shell_requires_one_corroborated_turn_spanning_its_launch(tmp_path, extra, launch_second, expected):
    path = rollout(tmp_path, task("task_started", "current"), context("current", "gpt-6.3-astra", "medium"),
                   usage("current", "gpt-6.3-astra"), *extra)
    launch = datetime(2020, 1, 1, tzinfo=timezone.utc).replace(second=launch_second)
    assert transcripts.codex_sending_turn(path, "thread", call="nested", shell_started=launch) == expected


def test_nested_shell_cannot_borrow_new_settings_after_its_tool_turn_ends(tmp_path):
    path = rollout(tmp_path, task("task_started", "older"), context("older", "gpt-5", "high"),
                   ("response_item", {"type": "function_call", "call_id": "old-send"}),
                   task("task_complete", "older"), task("task_started", "current"),
                   context("current", "gpt-6.3-astra", "medium"), usage("current", "gpt-6.3-astra"))
    assert transcripts.codex_sending_turn(path, "thread", call="old-send") is None


def test_signed_sender_stays_with_each_version_after_transfer_and_reopen(tmp_path, monkeypatch):
    caller = {"agent": "raw-job-title-lead", "runtime": "codex", "session_id": "thread",
              "seat": {"pod": "job", "copy": "lead"}}
    identity = {"member": "member-first", "pod": "pod-private", "role": "Tech lead", "mode": "job"}
    receipt = {"agent": "Tech lead", "member": identity["member"], "sender": identity, "sender_proof": "proof",
               "tool": "codex", "session": "thread"}
    path = rollout(tmp_path, task("task_started", "first"), context("first", "gpt-6.3-astra", "medium"),
                   ("response_item", {"type": "function_call", "call_id": "first-send"}))
    monkeypatch.delenv("CODEX_TURN_ID", raising=False)
    monkeypatch.setenv("CODEX_TOOL_CALL_ID", "first-send")
    monkeypatch.setattr(transcripts, "transcript", lambda runtime, session: path)
    monkeypatch.setattr(cli.reach, "capture", lambda *args: dict(caller))
    monkeypatch.setattr(cli, "_approval_asker", lambda **kwargs: receipt if kwargs.get("sender_only") else {})
    posts = []
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, **kwargs: posts.append((blocks, text)) or f"{len(posts)}.0")
    monkeypatch.setattr(slackapi, "permalink", lambda *args, **kwargs: "https://example.test/approval")
    monkeypatch.setattr(slackapi, "note", lambda *args, **kwargs: "1.1")
    monkeypatch.setattr(core, "refresh_and_clear", lambda *args: None)
    args = SimpleNamespace(agent=None, deadline_minutes=None, test=True, sender_team="workspace chat team")

    original = cli._submit_one(dict(SAMPLES["money"]), args, None)
    rid = original["id"]
    first_sender = original["versions"][0]["sender"]
    assert first_sender == {**identity, "team": args.sender_team, "model": "gpt-6.3-astra", "effort": "medium",
                            "evidence": {"runtime": "codex", "session": "thread", "turn": "first"}}
    assert original["reach"] == caller
    assert "Tech lead for the workspace chat team · GPT-6.3 Astra · medium thinking" in posts[0][1]

    path = rollout(tmp_path, task("task_started", "retry"), context("retry", "gpt-6.3-astra", "low"),
                   ("response_item", {"type": "function_call", "call_id": "retry-send"}))
    monkeypatch.setenv("CODEX_TOOL_CALL_ID", "retry-send")
    retried = cli._submit_one(dict(SAMPLES["money"]), args, None)
    assert retried["id"] == rid and retried["versions"][0]["sender"] == first_sender
    assert len(posts) == 1

    replacement = dict(caller, agent="raw-job-title-editor", seat={"pod": "job", "copy": "editor"})
    monkeypatch.setattr(cli, "_destination", lambda *args: replacement)
    cli.cmd_transfer(SimpleNamespace(id=rid, to_agent="job-editor", if_current=None, reason="Take the next decision"))
    assert store.load(rid)["versions"][0]["sender"] == first_sender

    store.update(rid, lambda rec: core.decide(rec, 1, "approved", "UAPPROVER"))
    caller.update(replacement)
    identity.update(member="member-second", role="Editor", team="workspace chat team")
    receipt.update(member=identity["member"], agent="Editor")
    path = rollout(tmp_path, task("task_started", "reopen"), context("reopen", "gpt-6.3-astra", "high"),
                   ("response_item", {"type": "function_call", "call_id": "reopen-send"}))
    monkeypatch.setenv("CODEX_TOOL_CALL_ID", "reopen-send")
    cli.cmd_reopen(SimpleNamespace(id=rid, reason="Follow-up decision", kind=None, round_label=None))
    reopened = store.load(rid)
    assert reopened["versions"][0]["sender"] == first_sender
    assert reopened["reopened"]["sender"]["effort"] == "high"

    path = rollout(tmp_path, task("task_started", "revision"), context("revision", "gpt-6.3-astra", "xhigh"),
                   ("response_item", {"type": "function_call", "call_id": "revision-send"}))
    monkeypatch.setenv("CODEX_TOOL_CALL_ID", "revision-send")
    draft = tmp_path / "revision.json"
    draft.write_text(json.dumps(MONEY_REVISION))
    cli.cmd_revise(SimpleNamespace(id=rid, card=str(draft), answer=None))
    revised = store.load(rid)
    assert revised["versions"][0]["sender"] == first_sender
    assert revised["versions"][1]["sender"]["effort"] == "xhigh"
    assert revised["reach"]["seat"] == replacement["seat"]
    assert core.decide(revised, 1, "approved", "UAPPROVER") == "stale"
    assert any("Editor for the workspace chat team · GPT-6.3 Astra · xhigh thinking" in text for _, text in posts)
    rendered = json.dumps(posts, ensure_ascii=False)
    assert all(private not in rendered for private in ("member-first", "member-second", "pod-private", "raw-job-title",
                                                        "revision-send", '"evidence"'))


def test_sender_override_is_checked_against_the_authenticated_identity():
    asker = {"member": "original", "agent": "Actual agent", "sender": {"member": "original", "role": "Tech lead"}}
    with pytest.raises(store.Refused, match="does not match"):
        cli._sender_snapshot(asker, {}, SimpleNamespace(agent="Someone else"))
    with pytest.raises(store.Refused, match="Remove the sender field"):
        cli._sender_snapshot({}, {}, SimpleNamespace(), {"sender": {"role": "Someone else"}})


@pytest.mark.parametrize("mode,team", [
    ("job", "workspace chat team"), ("release", "workspace chat team"),
    ("standing", "workspace chat team"), (None, "workspace chat team"),
    ("tribunal", "workspace chat team"), ("tribunal", "Sample Tribunal"),
])
def test_slack_displays_only_the_declared_tribunal_and_each_known_fact(mode, team):
    rec = make_rec(dict(SAMPLES["money"]))
    rec["link"] = "https://example.test/approval"
    rec["thread"] = {"link": "https://example.test/request", "requester": "Original requester",
                     "channel": "CREQUEST", "channel_name": "requests"}
    rec["versions"][0]["sender"] = {"role": "Tech lead", "team": team, "mode": mode,
                                    "model": "gpt-6.3-astra", "evidence": {"session": "private-session"}}
    for surface in (cards.card_blocks(rec, 1), cards.card_blocks(rec, 1, "final"), cards.small_blocks(rec),
                    cards.card_text(rec, 1), cards.see_view(rec, 1)):
        rendered = json.dumps(surface, ensure_ascii=False)
        assert rendered.count("Tribunal") == int(mode == "tribunal")
        assert f"Tech lead for the {team}" in rendered and "GPT-6.3 Astra" in rendered
        assert "Thinking level unknown" in rendered and "private-session" not in rendered
    block = json.dumps(cards.card_blocks(rec, 1))
    assert "Original requester in #requests" in block and "https://example.test/request" in block


def test_verified_history_is_only_used_without_a_saved_sender_and_is_never_written(monkeypatch):
    original = make_rec(dict(SAMPLES["money"]))
    historical = {"1": {"role": "Old role", "team": "workspace chat team", "effort": "high", "evidence": "private"}}
    held = store.Record("http://record.invalid", "token")
    rec = held.came_from({"record": original, "sender_evidence": historical})
    text = cards.card_text(rec, 1)
    assert "Old role for the workspace chat team · Model unknown · high thinking" in text
    assert "private" not in text
    rec["versions"][0]["sender"] = {"role": "Tech lead", "model": "gpt-6.3-astra"}
    text = cards.card_text(rec, 1)
    assert "Tech lead · Team unknown · GPT-6.3 Astra · Thinking level unknown" in text
    writes = []
    monkeypatch.setattr(held, "call", lambda _method, _path, body: writes.append(body) or (200, {"rev": 3}))
    held.put(rec, rev=2)
    assert "sender_evidence" not in writes[0]["record"]
    assert writes[0]["record"]["versions"][0]["sender"] == {"role": "Tech lead", "model": "gpt-6.3-astra"}


def test_slack_digest_uses_the_sender_of_the_version_it_names(monkeypatch):
    rec = make_rec(dict(SAMPLES["money"]))
    rec["agent"] = "current-reply-owner"
    rec["versions"][0]["sender"] = {"role": "First sender", "model": "gpt-6.3-astra", "effort": "high"}
    rec["versions"].append({"n": 2, "card": dict(MONEY_REVISION), "sender": {"role": "Revision sender"}})
    rec["title"] = MONEY_REVISION["title"]
    rec["calls"] = [{"version": 1, "at": store.iso(), "call": "approve", "live": False, "why": "Checked"}]
    monkeypatch.setattr(slackapi, "message_url", lambda *args, **kwargs: "https://example.test/approval")
    now = store.now()
    waiting = json.dumps(digest._line(rec, now.date()))
    assert "Revision sender" in waiting and "First sender" not in waiting and "current-reply-owner" not in waiting
    blocks, _ = digest.summary({"live": False, "reach": {"agent": "Deputy"}}, now.replace(year=now.year - 1), [rec])
    summary = json.dumps(blocks)
    assert SAMPLES["money"]["title"] in summary and "First sender" in summary and "high thinking" in summary
    assert "Revision sender" not in summary and "current-reply-owner" not in summary
