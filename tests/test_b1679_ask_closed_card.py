"""Regression tests for B-1679: settled cards need a new version to return to Waiting."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from approvals import cli, core, slackapi, store


@pytest.mark.parametrize("status", sorted(core.FINAL))
def test_cmd_ask_refuses_closed_cards_without_posting_to_slack(status, capsys):
    rec = {
        "id": "AP-5617",
        "status": status,
        "agent": "System · lead",
        "thread_ts": "1796560000.000100",
        "versions": [{"n": 1, "card": {"type": "content", "title": "Closed card"}}],
        "events": [],
    }
    with patch.object(store, "load", return_value=rec), \
         patch("approvals.config.card_target", return_value={"approver_name": "Amir", "channel": "C1"}), \
         patch.object(slackapi, "post") as mock_post:
        with pytest.raises(SystemExit) as exc:
            cli.cmd_ask(SimpleNamespace(id="AP-5617", question="Can we also ship X?"))
    assert exc.value.code == 1
    mock_post.assert_not_called()
    err = capsys.readouterr().err
    assert "Refused (B-1679)" in err
    assert status in err
    assert 'approvals reopen AP-5617 --reason "..."' in err
    assert "approvals revise AP-5617 <card.json>" in err and "pd say" in err
