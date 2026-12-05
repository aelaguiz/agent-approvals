from approvals import cli


def test_prep_checks_i330_visual_only_when_visual_attachments_present():
    # Guide (card=None) surfaces PROC-152 for experiment / player_message / feature
    assert any("PROC-152" in line for line in cli._prep_check_lines("experiment"))
    assert any("PROC-152" in line for line in cli._prep_check_lines("player_message"))
    assert any("PROC-152" in line for line in cli._prep_check_lines("feature"))

    # Read (card provided) only fires PROC-152 when visual attachments exist
    text_only_exp = {"type": "experiment", "title": "Flag flip"}
    assert not any("PROC-152" in line for line in cli._prep_check_lines("experiment", card=text_only_exp))

    visual_exp = {"type": "experiment", "title": "New paywall", "image": "/tmp/mock.png"}
    assert any("PROC-152" in line for line in cli._prep_check_lines("experiment", card=visual_exp))

    gallery_msg = {
        "type": "player_message",
        "title": "New modal",
        "gallery": [{"image": "/tmp/modal.png", "label": "Proposed"}],
    }
    assert any("PROC-152" in line for line in cli._prep_check_lines("player_message", card=gallery_msg))


def test_prep_checks_i331_user_voice_scoped_to_player_facing_types():
    for card_type in ("player_message", "email", "reply"):
        lines = cli._prep_check_lines(card_type, card={"type": card_type})
        assert any("PROC-232" in line for line in lines), card_type

    # Zero drag on internal / non-player types
    for card_type in ("budget", "purchase", "money", "account", "price", "meta_action"):
        assert cli._prep_check_lines(card_type) == []
        assert cli._prep_check_lines(card_type, card={"type": card_type, "image": "/tmp/x.png"}) == []
