from approvals import cli, core, store
from test_kinds import rec_for


def test_history_reads_removed_rows_from_the_answered_version(capsys):
    card = {"type": "feature", "title": "Move signs in the library", "parts": [
        {"id": "entry", "title": "Move the entry sign", "yes_label": "Move it", "no_label": "Keep it here"},
        {"id": "stairs", "title": "Move the stair sign", "yes_label": "Move it", "no_label": "Keep it here"},
        {"id": "desk", "title": "Move the desk sign", "yes_label": "Move it", "no_label": "Keep it here"},
    ]}
    rec = rec_for(card)
    assert core.press(rec, 1, "p1:decline", "U") == "ok"
    assert core.press(rec, 1, "p2:approve", "U") == "ok"
    assert core.record_answer(rec, "declined", "The desk sign belongs here.", "button", part="desk") == "ok"
    rec["versions"].append({"n": 2, "card": dict(card, parts=[{
        "id": "window", "title": "Move the window sign", "no_label": "Try it later",
    }])})
    store.save(rec)

    cli.main(["history"])

    out = capsys.readouterr().out
    assert ('part 1 [entry] "Move the entry sign" on v1 · Sam selected "Keep it here" '
            '(stored as declined, exact button label unavailable)') in out
    assert ('part 2 [stairs] "Move the stair sign" on v1 · Sam selected "Move it" '
            '(stored as approved, exact button label unavailable)') in out
    assert 'part 3 [desk] "Move the desk sign" on v1 · declined (recorded answer), recorded from Sam\'s words' in out
    assert '"The desk sign belongs here."' in out
    assert "Try it later" not in out
    assert store.load(rec["id"]) == rec


def test_history_shows_a_named_pick_and_the_card_version_it_answered(capsys):
    card = {"type": "feature", "title": "Choose a spot for the sign", "options": [{"name": "Beside the door"}]}
    rec = rec_for(card)
    assert core.press(rec, 1, "pick:0", "U") == "ok"
    latest = dict(card, title="Choose a colour for the sign", options=[{"name": "Blue"}])
    rec["versions"].append({"n": 2, "card": latest})
    rec["title"] = latest["title"]
    store.save(rec)

    cli.main(["history"])

    out = capsys.readouterr().out
    assert ('v1 "Choose a spot for the sign" · Sam selected "Beside the door" '
            '(stored as approved, exact button label unavailable)') in out
    assert "Blue" not in out


def test_history_reports_unknown_labels_for_approve_all_and_missing_versions(capsys):
    card = {"type": "feature", "title": "Move two signs", "parts": [
        {"id": "left", "title": "Move the left sign", "yes_label": "Move left sign"},
        {"id": "right", "title": "Move the right sign", "yes_label": "Move right sign"},
    ]}
    rec = rec_for(card)
    assert core.press(rec, 1, "all", "U") == "ok"
    store.event(rec, "part", version=0, part=1, verdict="declined", where="button")
    store.save(rec)

    cli.main(["history"])

    out = capsys.readouterr().out
    assert out.count("Sam approved it (Approve all, exact button label unavailable)") == 2
    assert 'selected "Move' not in out
    assert "part 1 (row title unavailable) on v0 · Sam declined it (exact button label unavailable)" in out

    expired = rec_for(card, id="AP-0002")
    core.expire(expired)
    assert any('part 1 [left] "Move the left sign" on v1 · expired at the deadline' in line
               for line in cli._happened(expired))


def test_history_uses_the_old_card_label_and_quotes_the_note_separately(capsys):
    card = {"type": "feature", "title": "Move the library sign", "yes_label": "Move it", "no_label": "Keep it here"}
    rec = rec_for(card)
    assert core.press(rec, 1, "decline", "U") == "ok"
    latest = dict(card, title="Replace the library sign", no_label="Use the old one")
    rec["versions"].append({"n": 2, "card": latest})
    rec["title"] = latest["title"]
    answer = store.ANSWER.set(1)
    try:
        assert core.press(rec, 2, "decline", "U") == "ok"
        core.take_replies(rec, [(None, "It is still legible.")], by="U")
    finally:
        store.ANSWER.reset(answer)
    store.save(rec)

    cli.main(["history"])

    out = capsys.readouterr().out
    assert ('v1 "Move the library sign" · Sam selected "Keep it here" '
            '(stored as declined, exact button label unavailable)') in out
    assert 'v2 · Sam selected "Use the old one" (stored as declined, exact button label unavailable)' in out
    assert 'Sam replied: "It is still legible."' in out
