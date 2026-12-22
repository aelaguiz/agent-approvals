import re
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from approvals import cli, pods, store


RID, SECOND, THIRD = "REQ-0001", "REQ-0002", "REQ-0003"
DIRECTIVE = ["--by-directive", "DIR-100"]
HAND_TO = ["--to", "bob"]
CARRIED = {"carried_at": "2026-01-01T00:00:00+00:00", "refused": None}
PENDING = {"carried_at": None, "refused": None}


@pytest.fixture
def record_api(monkeypatch):
    records = {
        rid: {"id": rid, "versions": [{"n": n, "card": {"title": "Test request"}}
                                     for n in range(1, version + 1)]}
        for rid, version in [(RID, 3), (SECOND, 2), (THIRD, 1)]
    }
    load = Mock(side_effect=records.__getitem__)
    give = Mock(return_value={"answer": 100, "taken": True})
    answer_status = Mock(return_value=CARRIED)
    monkeypatch.setattr(pods, "name", lambda seat: "alice")
    monkeypatch.setattr(store, "load", load)
    monkeypatch.setattr(store, "give", give)
    monkeypatch.setattr(store, "answer_status", answer_status)
    monkeypatch.setattr(cli, "DIRECTIVE_WAIT_SECONDS", 0)
    return load, give, answer_status


@pytest.mark.parametrize("command,options,what,details", [
    ("hand", [*HAND_TO, "--hours", "2.5", "--reason", "Route this"], "hand:bob", {"hours": 2.5, "reason": "Route this"}),
    ("hand", HAND_TO, "hand:bob", {}),
    ("take-mine", ["--reason", "x" * 500], "mine", {"reason": "x" * 500}),
    ("take-mine", [], "mine", {}),
])
def test_directive_submits_only_the_action_and_its_audit_details(record_api, capsys, command, options, what, details):
    _, give, answer_status = record_api

    assert cli.main([command, RID, *DIRECTIVE, *options]) is None

    [submission] = give.call_args.args
    key = submission["key"]
    assert re.fullmatch(rf"directive:[0-9a-f]{{32}}:{RID}:v3:{what}", key)
    give.assert_called_once_with({"card": RID, "version": 3, "via": "directive", "key": key, "what": what,
                                  "words": None, "items": None, "until": None,
                                  "detail": {"where": "DIR-100", "actor": "alice", **details}})
    answer_status.assert_called_once()
    assert answer_status.call_args.args == (100,)
    assert capsys.readouterr().out.splitlines() == [f"{RID}: ok"]


def test_directive_uses_one_fresh_nonce_per_invocation(record_api):
    _, give, _ = record_api
    argv = ["hand", RID, SECOND, *HAND_TO, *DIRECTIVE]

    cli.main(argv)
    cli.main(argv)

    keys = [entry.args[0]["key"].split(":", 2)[1:] for entry in give.call_args_list]
    assert len(keys) == 4
    first, second, third, fourth = keys
    assert first[0] == second[0] and third[0] == fourth[0] and first[0] != third[0]
    assert [key[1] for key in keys] == [f"{RID}:v3:hand:bob", f"{SECOND}:v2:hand:bob"] * 2


@pytest.mark.parametrize("command,options,planned", [("hand", HAND_TO, "bob"), ("take-mine", [], "mine")])
def test_directive_dry_run_loads_cards_but_never_submits(record_api, capsys, command, options, planned):
    load, give, answer_status = record_api

    assert cli.main([command, RID, SECOND, *options, *DIRECTIVE, "--dry-run"]) is None

    assert load.call_args_list == [call(RID), call(SECOND)]
    out = capsys.readouterr().out.lower()
    assert RID.lower() in out and SECOND.lower() in out and planned in out
    give.assert_not_called()
    answer_status.assert_not_called()


@pytest.mark.parametrize("command,options", [("hand", HAND_TO), ("take-mine", [])])
@pytest.mark.parametrize("reference", [[], ["--by-directive", ""], ["--by-directive", " \t"]])
def test_directive_needs_a_nonblank_reference_even_on_dry_run(record_api, command, options, reference):
    load, give, _ = record_api
    with pytest.raises(SystemExit) as exc:
        cli.main([command, RID, *options, "--dry-run", *reference])
    assert exc.value.code != 0
    load.assert_not_called()
    give.assert_not_called()


@pytest.mark.parametrize("hours", ["0", "-1", "41", "NaN", "inf"])
def test_hand_rejects_invalid_hours_even_on_dry_run(record_api, hours):
    load, give, _ = record_api
    with pytest.raises(SystemExit) as exc:
        cli.main(["hand", RID, *HAND_TO, *DIRECTIVE, "--dry-run", f"--hours={hours}"])
    assert exc.value.code != 0
    load.assert_not_called()
    give.assert_not_called()


@pytest.mark.parametrize("options", [["--reason", "x" * 501], ["--hours", "2"], HAND_TO])
def test_take_mine_rejects_oversize_reason_and_handoff_options(record_api, options):
    load, give, _ = record_api
    with pytest.raises(SystemExit) as exc:
        cli.main(["take-mine", RID, *DIRECTIVE, "--dry-run", *options])
    assert exc.value.code != 0
    load.assert_not_called()
    give.assert_not_called()


@pytest.mark.parametrize("command,options", [("hand", HAND_TO), ("take-mine", [])])
@pytest.mark.parametrize("dry_run", [[], ["--dry-run"]])
def test_directive_needs_an_agent_even_on_dry_run(record_api, monkeypatch, command, options, dry_run):
    _, give, answer_status = record_api
    monkeypatch.setattr(pods, "name", lambda seat: None)
    monkeypatch.setattr(cli, "_approval_asker", lambda **_: {})

    with pytest.raises(SystemExit) as exc:
        cli.main([command, RID, *options, *DIRECTIVE, *dry_run])

    assert exc.value.code != 0
    give.assert_not_called()
    answer_status.assert_not_called()


@pytest.mark.parametrize("command,options", [("hand", HAND_TO), ("take-mine", [])])
def test_directive_accepts_an_agent_only_pod_base_knows(record_api, monkeypatch, command, options):
    _, give, _ = record_api
    monkeypatch.setattr(pods, "name", lambda seat: None)
    monkeypatch.setattr(cli, "_approval_asker", lambda **_: {"actor": "system-lead"})

    cli.main([command, RID, *options, *DIRECTIVE])

    assert give.call_args.args[0]["detail"]["actor"] == "system-lead"


def test_a_directive_still_waiting_to_be_carried_out_is_pending(record_api, capsys):
    _, _, answer_status = record_api
    answer_status.return_value = PENDING

    with pytest.raises(SystemExit) as exc:
        cli.main(["take-mine", RID, *DIRECTIVE])

    assert exc.value.code == 2
    answer_status.assert_called_once()
    assert capsys.readouterr().out.splitlines() == [f"{RID}: pending"]


def test_directive_waits_for_a_taken_answer_to_be_carried_out(record_api, monkeypatch, capsys):
    _, give, answer_status = record_api
    answer_status.side_effect = [PENDING, CARRIED]
    sleep = Mock()
    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: 0, sleep=sleep))
    monkeypatch.setattr(cli, "DIRECTIVE_WAIT_SECONDS", 1)

    assert cli.main(["take-mine", RID, *DIRECTIVE]) is None

    give.assert_called_once()
    assert [entry.args for entry in answer_status.call_args_list] == [(100,), (100,)]
    assert capsys.readouterr().out.splitlines() == [f"{RID}: ok"]


@pytest.mark.parametrize("refused_at_submission", [False, True])
def test_directive_batch_continues_after_refusal_and_refusal_wins_over_pending(record_api, capsys, refused_at_submission):
    _, give, answer_status = record_api
    words = "That version was replaced"
    give.side_effect = [
        store.Refused(words) if refused_at_submission else {"answer": 100, "taken": True},
        {"answer": 101, "taken": True},
        {"answer": 102, "taken": True},
    ]
    answer_status.side_effect = ([] if refused_at_submission else [{"carried_at": None, "refused": words}]) + [PENDING, CARRIED]

    with pytest.raises(SystemExit) as exc:
        cli.main(["hand", RID, SECOND, THIRD, *HAND_TO, *DIRECTIVE])

    assert exc.value.code == 1
    assert [entry.args[0]["card"] for entry in give.call_args_list] == [RID, SECOND, THIRD]
    assert [entry.args[0] for entry in answer_status.call_args_list] == ([101, 102] if refused_at_submission else [100, 101, 102])
    assert capsys.readouterr().out.splitlines() == [f"{RID}: refused: {words}", f"{SECOND}: pending", f"{THIRD}: ok"]
