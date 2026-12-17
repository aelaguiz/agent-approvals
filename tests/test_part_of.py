"""A card's line names what it decides and what that serves."""
import json

import pytest


from approvals import cards, cli, slackapi, store
from samples import SAMPLES


@pytest.fixture
def posts(monkeypatch):
    # submit refuses a shell that is no agent's session, so these tests are the session they post from: they pass
    # in a plain shell as in an agent's, and what submit refuses stays as it is.
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-part-of")
    posted = []
    monkeypatch.setattr(slackapi, "post", lambda blocks, text, thread_ts=None, broadcast=False:
                        posted.append(blocks) or f"{100 + len(posted)}.0")
    monkeypatch.setattr(slackapi, "permalink", lambda ts: f"https://slack.example/p{ts}")
    for name in ("update", "react", "unreact", "note"):
        monkeypatch.setattr(slackapi, name, lambda *a, **k: None)
    return posted


def submit(tmp_path, *flags, **card):
    p = tmp_path / "card.json"
    p.write_text(json.dumps(dict(SAMPLES["money"], part_of="Pay the bills on time", **card)))
    cli.main(["submit", str(p), "--agent", "CFO", *flags])
    return store.all_records()[-1]["id"]


def test_part_of_names_the_thing_the_card_decides(posts, tmp_path):
    submit(tmp_path, about="T-12")
    assert "Decides Pay the bills on time · T-12" in json.dumps(posts[0], ensure_ascii=False)


def test_old_card_uses_dashboard_thing_when_redrawn(posts, tmp_path):
    rid = submit(tmp_path, about="T-12")
    store.update(rid, lambda r: r.update(basecamp=[{"url": "https://example.com/old-card"}]))
    rec = store.load(rid)
    assert "Decides Pay the bills on time · T-12" in json.dumps(cards.card_blocks(rec, 1, "final"), ensure_ascii=False)
    assert "https://example.com/old-card" not in json.dumps(cards.card_blocks(rec, 1, "final"))


def test_a_record_refusal_reaches_the_asker_whole_and_posts_no_card(posts, tmp_path, capsys, monkeypatch):
    refusal = "put_card: a card names the one thing it decides.\nAdd about, or name the company's upkeep."
    def refuse(*args, **kwargs):
        raise store.Refused(refusal)
    monkeypatch.setattr(store, "create", refuse)
    with pytest.raises(SystemExit) as exited:
        submit(tmp_path, about="G-1")
    assert exited.value.code == 1
    assert capsys.readouterr().err == refusal + "\n"
    assert not posts and not store.all_records()


def line(decides, came=None):
    body = {"record": {"agent": "CFO"}, "decides": decides}
    if came:
        body["from"] = came
    rec = store.Record.came_from(body)
    return cards.frame_line(rec, {"part_of": "Pay the bills on time", "about": "T-12"})["elements"][0]["text"]


def subject(**line):
    return {"id": "T-12", "title": "Pay this bill", "line":
            {"missing": False, "ask": None, "upkeep": None, "steps": [], **line}}


@pytest.mark.parametrize("lineage", [
    {"steps": [{"id": "G-1", "title": "Keep the lights on"}]},
    {"ask": {"id": "A-1", "words": "Pay on time"}},
    {"upkeep": "tax"},
    {"missing": True},
])
def test_decision_line_names_its_subject_without_repeating_its_lineage(lineage):
    assert line(subject(**lineage)).splitlines()[-1] == "Decides Pay this bill · T-12"


def test_company_upkeep_as_subject():
    assert line({"upkeep": "filing"}).splitlines()[-1] == "Decides company upkeep · a filing"


def test_older_card_without_decides_keeps_part_of():
    assert line(None).splitlines()[-1] == "Decides Pay the bills on time · T-12"


def test_process_stop_and_decision_are_independent():
    came = {"process": {"title": "Pay bills", "id": "PV-29"}, "stop": {"place": 4},
            "action": {"on": "Pay this bill"}}
    assert line(subject(steps=[{"id": "G-1", "title": "Keep the lights on"}]), came).splitlines() == [
        "Decides Pay this bill · T-12", "Process Pay bills · PV-29 · Stop 4 · Pay this bill"]


def test_record_put_does_not_write_frame_line_facts(monkeypatch):
    record = store.Record("http://record.invalid", "token")
    writes = []
    monkeypatch.setattr(record, "call", lambda method, path, body: writes.append(body) or (200, {"rev": 2}))
    rec = store.Record.came_from({"record": {"id": "AP-1", "title": "Pay", "versions": []},
                                  "from": {"process": "P"}, "decides": subject()})
    assert record.put(rec, rev=1) == 2
    assert writes[0]["record"] == {"id": "AP-1", "title": "Pay", "versions": []}
    assert "from" in rec and "decides" in rec
