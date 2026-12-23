"""The guide names what the leaders have taught before it says how to write a card."""
import json

import pytest

from approvals import cli, hub, pods, store
from test_kinds import slack  # noqa: F401

TAUGHT = [{"id": "LN-6", "title": "Say what the money buys", "says": "The last two budget cards said how much.\nNot what for."},
          {"id": "LN-9", "title": "One decision per card", "says": "Split a card that asks two things."}]
CARD = {"type": "experiment", "title": "Show a search hint", "part_of": None,
        "stands": {"whole": "Search hint", "his_latest": "No earlier words or open discussion; checked today with Product.", "state": "new-to-him"},
        "why": "Readers can find the search box.", "facts": [["Place", "Library"]],
        "approves": "The search hint", "does_not_approve": "A new search engine"}


def printed(text):
    return [line for line in text.splitlines() if line]


def test_a_machine_reads_them_through_the_hub(monkeypatch):
    srv = hub.serve(port=0)
    try:
        monkeypatch.setattr(store, "local_learnings", lambda card_type: TAUGHT if card_type == "player_message" else [])
        client = hub.Client.__new__(hub.Client)
        client.url, client.token = f"http://127.0.0.1:{srv.server_address[1]}", srv.token
        assert client.learnings("player_message") == TAUGHT
        assert client.learnings("budget") == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_without_a_record_there_are_none(monkeypatch):
    monkeypatch.setattr(store, "record", lambda: None)
    assert store.local_learnings("experiment") == []


def test_guide_refuses_a_type_there_is_no_card_for(capsys):
    with pytest.raises(SystemExit):
        cli.main(["guide", "tweet"])
    assert "No card type 'tweet'" in capsys.readouterr().err


def test_a_submit_timeout_keeps_one_card_available_for_recovery(monkeypatch, tmp_path, slack, capsys):
    # The timeout cannot establish whether Slack accepted the post. Preserve its ID for recovery.
    from approvals import slackapi
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "fixture")
    monkeypatch.setattr(pods, "here", lambda: {"pod": "product", "copy": "bots"})
    def down(*a, **k):
        raise TimeoutError("The handshake operation timed out")
    monkeypatch.setattr(slackapi, "post", down)
    path = tmp_path / "card.json"
    path.write_text(json.dumps(CARD | {"about": "G-1", "corrections_seen": ["C-6"]}))
    with pytest.raises(TimeoutError):
        cli.main(["submit", str(path)])
    [saved] = store.all_records()
    assert saved["id"] == "AP-0001" and saved["thread_ts"] is None and "corrections_seen" not in saved
    assert saved["post_uncertain"]["error"] == "The handshake operation timed out"
    assert "Do not submit it again: run `approvals recover AP-0001`" in capsys.readouterr().err


def test_the_guide_names_what_was_taught_before_how_to_write_the_card(monkeypatch, capsys):
    monkeypatch.setattr(store, "learnings", lambda card_type: TAUGHT)
    cli.main(["guide", "experiment"])
    out = printed(capsys.readouterr().out)
    assert out[1:4] == ["- LN-6 Say what the money buys", "- LN-9 One decision per card", "## experiment"]
    assert "pd open LN-12" in out[0] and "## page" not in out and "## budget" not in out


def test_the_guide_still_says_how_to_write_the_card_without_them(monkeypatch, capsys):
    def down(card_type):
        raise store.StoreError("the approvals hub on hubbox isn't answering")
    monkeypatch.setattr(store, "learnings", down)
    cli.main(["guide", "budget"])
    out = printed(capsys.readouterr().out)
    assert out[0] == "Cannot read what our leaders have taught: the approvals hub on hubbox isn't answering"
    assert "## budget" in out and "## purchase" not in out

    monkeypatch.setattr(store, "learnings", lambda card_type: [])
    cli.main(["guide", "account"])
    assert printed(capsys.readouterr().out)[0] == "## account"
