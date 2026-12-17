"""Tests for PROC-230: refuse fake hold/revise/decline second options in approvals cards."""
import pytest

from approvals.cards import _validate_options


@pytest.mark.parametrize(
    "bad_second",
    [
        "Hold or adjust plan first",
        "Adjust creator list or scope first",
        "Request mock changes first",
        "Pause and revise",
        "Hold off",
        "Hold for now",
        "Revise plan first",
        "Decline",
        "Don't build it",
        "Ask for feedback first",
    ],
)
def test_refuses_fake_hold_revise_or_decline_option(bad_second):
    opts = [{"name": "Build fix (Web + iPhone)"}, {"name": bad_second}]
    errs = _validate_options(opts, pick="Build fix (Web + iPhone)", where="options", pictures=True)
    assert any("hold/revise/decline placeholder" in e for e in errs), errs


@pytest.mark.parametrize(
    "valid_options",
    [
        ["Build it without the keep-Plus line", "Build it with the keep-Plus line"],
        ["Keep paying by place, counting bots", "Move people up past the bots"],
        ["Switch to exception-only alert", "Keep daily full note"],
        ["Build the glass rising with Play", "Build no glass behind Play"],
        ["Build with 2h watcher (0 new daemons)", "Build + 15-min local heal job"],
        ["Run the $1,250 test", "Pay per user instead", "Keep paid deals paused"],
        ["Add it and keep the fourth", "Add it instead of the fourth", "Wait for the fourth"],
        ["Build and test the row countdown", "Build the recap off Home, test its push"],
    ],
)
def test_allows_genuine_multi_option_cards(valid_options):
    opts = [{"name": name} for name in valid_options]
    errs = _validate_options(opts, pick=valid_options[0], where="options", pictures=True)
    assert errs == [], errs
