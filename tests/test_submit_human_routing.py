"""Unit tests for live `pd route` soft-warn + --override-reason in `approvals submit` (I-1360 / PL-1498 Step 2.1)."""
from types import SimpleNamespace
from unittest.mock import patch

from approvals import cli


def _args(override_reason=None):
    return SimpleNamespace(override_reason=override_reason)


def _card():
    return {
        "about": "AP-3978",
        "title": "Design roadmap sign-off for AP-3978",
        "why": "Needs sign-off before engineering starts.",
    }


def test_matching_approver_is_silent(capsys):
    fake_route = {
        "used_fallback": False,
        "matches": [{"id": "HR-3", "title": "Scoped design-roadmap sign-offs", "primary_name": "Joey"}],
    }
    with patch.object(cli, "_query_human_routing", return_value=fake_route):
        cli._check_human_routing(_card(), _args(), {"approver_name": "Joey"})
    assert capsys.readouterr().err == ""


def test_mismatched_approver_soft_warns_without_blocking(capsys):
    fake_route = {
        "used_fallback": False,
        "matches": [{"id": "HR-3", "title": "Scoped design-roadmap sign-offs", "primary_name": "Joey"}],
    }
    with patch.object(cli, "_query_human_routing", return_value=fake_route):
        cli._check_human_routing(_card(), _args(), {"approver_name": "Amir"})
    err = capsys.readouterr().err
    assert "Routing notice" in err
    assert "HR-3" in err
    assert "Joey" in err
    assert "Amir" in err
    assert "--override-reason" in err


def test_mismatched_approver_with_override_reason_logs_override(capsys):
    fake_route = {
        "used_fallback": False,
        "matches": [{"id": "HR-3", "title": "Scoped design-roadmap sign-offs", "primary_name": "Joey"}],
    }
    with patch.object(cli, "_query_human_routing", return_value=fake_route):
        cli._check_human_routing(_card(), _args("Amir asked to review this directly (MC-100)"), {"approver_name": "Amir"})
    err = capsys.readouterr().err
    assert "Routing override noted" in err
    assert "HR-3" in err
    assert "Amir asked to review this directly (MC-100)" in err
    assert "Routing notice" not in err


def test_fallback_match_does_not_warn(capsys):
    fake_route = {
        "used_fallback": True,
        "matches": [{"id": "HR-1", "title": "Founder default", "primary_name": "Amir"}],
    }
    with patch.object(cli, "_query_human_routing", return_value=fake_route):
        cli._check_human_routing(_card(), _args(), {"approver_name": "Joey"})
    assert capsys.readouterr().err == ""


def test_missing_pd_fails_open(capsys):
    with patch.object(cli, "_query_human_routing", return_value=None):
        cli._check_human_routing(_card(), _args(), {"approver_name": "Amir"})
    assert capsys.readouterr().err == ""


_LAID_OUT = {
    "used_fallback": False,
    "matches": [{"id": "HR-6", "title": "Leo: who needs help today", "primary_name": "Leo"}],
    "closest": [
        {"id": "HR-3", "title": "Dan: the money", "primary_name": "Dan"},
        {"id": "HR-6", "title": "Leo: who needs help today", "primary_name": "Leo"},
        {"id": "HR-15", "title": "Nobody's", "primary_name": None},
    ],
}


def test_a_router_that_lays_its_rules_out_suggests_nobody(capsys):
    with patch.object(cli, "_query_human_routing", return_value=_LAID_OUT):
        cli._check_human_routing(_card(), _args(), {"approver_name": "Dan"})
    assert capsys.readouterr().err == ""


def test_reading_a_card_with_no_name_says_who_decides_what():
    with patch.object(cli, "_query_human_routing", return_value=_LAID_OUT), \
         patch.object(cli.config, "target", return_value={"approver_name": "Amir"}):
        said = cli._who_decides(_card())
        assert cli._who_decides({**_card(), "to": "dan"}) is None
    assert "goes to Amir" in said and "- Dan: the money" in said and "Nobody's" not in said


def test_reading_says_nothing_where_the_router_picks_a_match():
    with patch.object(cli, "_query_human_routing", return_value={"matches": _LAID_OUT["matches"]}):
        assert cli._who_decides(_card()) is None
