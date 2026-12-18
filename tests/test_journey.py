"""Journeys on the card, in its thread and on the page it opens."""
import json
import re
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from PIL import Image

from approvals import cards, cli, config, core, journey, listener, reader, slackapi, store
from samples import SAMPLES
from test_kinds import rec_for, slack


@pytest.fixture
def screens(tmp_path):
    out = []
    for i, color in enumerate(("blue", "green", "red", "orange")):
        path = tmp_path / f"screen-{i}.png"
        Image.new("RGB", (1500, 1000), color).save(path)
        out.append({"image": str(path), "label": f"Screen {i + 1}", "source": "Mock · test fixture"})
    return out


@pytest.fixture
def entry(screens):
    return {"who": "A reader opening the library", "after": "With the search box", "steps": [
        {"today": screens[0], "after": "same", "then": {"today": "Opens the menu", "after": "Taps the library"}},
        {"today": {"ends": "The menu has no search."}, "after": dict(screens[1], new=True), "then": "Searches for a book"},
        {"after": screens[2]},
    ]}


def page_data(folder):
    html = (Path(folder) / "index.html").read_text()
    return json.loads(re.search(r'<script type="application/json" id="journey-data">(.*?)</script>', html)[1])


def big_button(blocks):
    return [e for b in blocks if b.get("block_id") == "journey" for e in b["elements"]]


def test_map_renders_distinct_card_suits(screens, tmp_path, monkeypatch):
    monkeypatch.setattr(journey.tempfile, "tempdir", str(tmp_path))
    shapes = []
    for character in "♠♣♥♦�":
        screen = dict(screens[0], label=character)
        entry = {"who": "A player", "steps": [{"today": screen, "after": screen}]}
        with Image.open(journey.draw_map(entry)) as image:
            # First caption, just below the SCREEN-wide (3:2) screenshot.
            x = journey.PAD + 6
            y = journey.PAD + 60 + round(journey.SCREEN * 1000 / 1500) + 13
            shapes.append(image.crop((x, y, x + 22, y + 28)).tobytes())
    assert len(set(shapes)) == 5


def test_map_renders_distinct_accented_latin_letters(screens, tmp_path, monkeypatch):
    monkeypatch.setattr(journey.tempfile, "tempdir", str(tmp_path))
    shapes = {}
    for character in ("í", "é", "ñ", "ü", "ç", "ó", "á", "ú", "ß", "œ", "\ufffd"):
        screen = dict(screens[0], label=character)
        entry = {"who": "Un jugador", "steps": [{"today": screen, "after": screen}]}
        with Image.open(journey.draw_map(entry)) as image:
            x = journey.PAD + 6
            y = journey.PAD + 60 + round(journey.SCREEN * 1000 / 1500) + 13
            shapes[character] = image.crop((x, y, x + 24, y + 30)).tobytes()
    assert len(set(shapes.values())) == len(shapes)
    # Decomposed NFD (i + combining acute) normalizes to composed NFC í.
    nfd_screen = dict(screens[0], label="i\u0301")
    with Image.open(journey.draw_map({"who": "Un jugador", "steps": [{"today": nfd_screen, "after": nfd_screen}]})) as image:
        x = journey.PAD + 6
        y = journey.PAD + 60 + round(journey.SCREEN * 1000 / 1500) + 13
        assert image.crop((x, y, x + 24, y + 30)).tobytes() == shapes["í"]


@pytest.mark.parametrize("shape", ["steps", "places"])
def test_journey_validates_and_draws_in_the_open_card_and_its_pop_up(shape, entry, screens):
    if shape == "places":
        entry = {"who": entry["who"], "places": [{"name": "Library", "today": screens[0], "after": screens[1]}]}
    card = dict(SAMPLES["creative"], journey=entry)
    card.pop("image", None)
    assert cards.validate(card) == []
    assert card["journey"] == [entry]
    # A gallery can sit below the map on the same card.
    card["gallery"] = [screens[3]]
    rec = rec_for(card)
    rec["versions"][0]["files"].update({"journey:0:map": "FMap", "journey:0:0:today": "FScreen"})
    rec["versions"][0]["journey_url"] = "https://example.com/page"
    for blocks in (cards.card_blocks(rec, 1), cards.see_view(rec, 1)["blocks"]):
        images = [b for b in blocks if b["type"] == "image"]
        assert [b["title"]["text"] for b in images] == [entry["who"], screens[3]["label"]]
        assert images[0]["slack_file"] == {"id": "FMap"}
        assert [b["text"]["text"] for b in big_button(blocks)] == ["See it big"]
        assert len(blocks) <= cards.BLOCKS_MAX
    core.decide(rec, 1, "approved", "UAPPROVER")
    final = cards.card_blocks(rec, 1, "final")
    assert len(final) <= cards.BLOCKS_MAX
    assert any(e.get("value") == "AP-0001|1|see" for b in final if b["type"] == "actions" for e in b["elements"])
    rec["versions"].append({"n": 2, "card": card})
    replaced = cards.card_blocks(rec, 1, "replaced")
    assert len(replaced) == 1 and replaced[0]["accessory"]["value"] == "AP-0001|1|see"
    assert big_button(cards.see_view(rec, 1)["blocks"])[0]["url"] == "https://example.com/page"


@pytest.mark.parametrize("edit, refusal", [
    (lambda j: [], "1 to 4 entries"),
    (lambda j: [j] * 5, "1 to 4 entries"),
    (lambda j: [None], "entry with who"),
    (lambda j: {k: v for k, v in j.items() if k != "who"}, "who takes this path"),
    (lambda j: dict(j, who="x" * 201), "up to 200 characters"),
    (lambda j: dict(j, today="x" * 41), "today a path name"),
    (lambda j: dict(j, after=None), "after a path name"),
    (lambda j: dict(j, places=[]), "either steps"),
    (lambda j: {"who": j["who"]}, "either steps"),
    (lambda j: dict(j, steps=j["steps"] * 3), "1 to 8 steps"),
    (lambda j: dict(j, steps={}), "1 to 8 steps"),
    (lambda j: {"who": j["who"], "places": [{}] * 7}, "1 to 6 places"),
    (lambda j: {"who": j["who"], "places": []}, "1 to 6 places"),
    (lambda j: dict(j, steps=[None, *j["steps"]]), "Write an object"),
    (lambda j: dict(j, steps=[*j["steps"], {}]), "Write today, after, or both"),
    (lambda j: dict(j, steps=[{"after": j["steps"][2]["after"]}]), "when the path doesn't exist today"),
    (lambda j: dict(j, steps=[{"today": j["steps"][0]["today"], "after": "same"}]), "Show the change"),
    (lambda j: dict(j, steps=[dict(j["steps"][0], today={"ends": "Stops here"}), *j["steps"][1:]]), 'before writing "same"'),
    (lambda j: dict(j, steps=[{"today": j["steps"][0]["today"], "after": "same"}, *j["steps"][1:]]), "Write then"),
    (lambda j: dict(j, steps=[dict(j["steps"][0], then=None), *j["steps"][1:]]), "Write then"),
    (lambda j: dict(j, steps=[dict(j["steps"][0], then="x" * 81), *j["steps"][1:]]), "up to 80 characters"),
    (lambda j: dict(j, steps=[dict(j["steps"][0], then={"after": "Tap"}), *j["steps"][1:]]), "today and after"),
    (lambda j: dict(j, steps=[dict(j["steps"][0], then={"today": "Tap", "after": "x" * 81}), *j["steps"][1:]]), "up to 80 characters"),
    (lambda j: dict(j, steps=[*j["steps"][:2], {"after": {"ends": "x" * 201}}]), "where the path ends"),
])
def test_journey_refusals_say_what_to_write(entry, edit, refusal):
    card = dict(SAMPLES["content"], journey=edit(entry))
    assert any(refusal in err for err in cards.validate(card))


@pytest.mark.parametrize("changes, refusal", [
    ({"name": ""}, "place name"),
    ({"name": "x" * 61}, "place name"),
    ({"today": {"ends": "Stops here"}}, "today: Write a screen"),
    ({"after": None}, "after: Write a screen"),
    ({"then": "Taps"}, "Leave then out"),
])
def test_a_place_needs_a_name_and_two_screens_and_takes_no_then(screens, changes, refusal):
    pair = dict({"name": "Library", "today": screens[0], "after": screens[1]}, **changes)
    card = dict(SAMPLES["content"], journey={"who": "A reader", "places": [pair]})
    assert any(refusal in err for err in cards.validate(card))


@pytest.mark.parametrize("changes, refusal", [
    ({"image": ""}, "picture file"),
    ({"image": "missing.png"}, "picture file"),
    ({"label": ""}, "Write a label"),
    ({"label": "x" * 151}, "Write a label"),
    ({"source": None}, "Write a source"),
    ({"source": "x" * 151}, "Write a source"),
    ({"new": "true"}, "Write true for new"),
])
def test_a_screen_refuses_invalid_fields(entry, changes, refusal):
    entry["steps"][1]["after"].update(changes)
    assert any(refusal in err for err in cards.validate(dict(SAMPLES["content"], journey=entry)))


def test_an_existing_file_has_to_be_a_picture(entry, tmp_path):
    path = tmp_path / "text.png"
    path.write_text("This is plain text.")
    entry["steps"][1]["after"]["image"] = str(path)
    assert any("picture file" in err for err in cards.validate(dict(SAMPLES["content"], journey=entry)))


def test_maps_and_the_page_button_count_toward_the_block_limit(entry):
    card = dict(SAMPLES["content"], sections=[])
    available = 49 - len(cards.card_blocks(cards._stub(card), 1))
    card["sections"] = [{"title": "Notes", "lines": ["One line"]} for _ in range(available)]
    assert cards.validate(card) == []
    assert any("51 Slack blocks" in err for err in cards.validate(dict(card, journey=entry)))


def test_map_and_page_keep_the_screens_in_order(entry, screens, tmp_path, monkeypatch):
    monkeypatch.setattr(journey.tempfile, "tempdir", str(tmp_path))
    card = dict(SAMPLES["content"], journey=[entry, {"who": "A returning reader", "places": [
        {"name": "Library", "today": screens[2], "after": dict(screens[3], label='Shows "</script>"')}
    ]}])
    assert cards.validate(card) == []
    for item in card["journey"]:
        path = journey.draw_map(item)
        with Image.open(path) as map_image:
            assert map_image.format == "PNG" and map_image.width > 720
            map_image.verify()

    rec = rec_for(card, link="https://example.com/slack")
    folder = tmp_path / "page"
    journey.write_page(folder, rec, 1)
    html = (folder / "index.html").read_text()
    payload = page_data(folder)
    assert (payload["id"], payload["version"], payload["agent"], payload["link"]) == ("AP-0001", 1, "Tester", rec["link"])
    assert (payload["approves"], payload["why"]) == (card["approves"], card["why"])
    assert html.index('id="approves"') < html.index('id="why"') < html.index('id="journeys"')
    names = ["journey-0-0-today.jpg", "journey-0-1-after.jpg", "journey-0-2-after.jpg", "journey-1-0-after.jpg"]
    assert payload["images"] == names
    assert all(html.count(name) == 1 for name in names)
    assert str(tmp_path) not in html
    assert payload["entries"][0]["steps"][0]["after"] == "same"
    pair = payload["entries"][1]["places"][0]
    assert pair["today"]["image"] == 2 and pair["after"]["label"] == 'Shows "</script>"'
    for size, width in (("s", 1400), ("t", 600)):
        assert sorted(p.name for p in (folder / size).iterdir()) == names
        for name in names:
            with Image.open(folder / size / name) as img:
                assert img.format == "JPEG" and img.width == width


@pytest.mark.parametrize("publish", [True, False])
def test_submit_and_revise_share_the_journey_in_order(publish, entry, screens, tmp_path, monkeypatch, slack):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-journey")
    receipts = tmp_path / "published"
    receipts.mkdir()
    if publish:
        program = tmp_path / "publish.py"
        program.write_text("""
import json
import re
import sys
from pathlib import Path
folder = Path(sys.argv[-1])
page = (folder / 'index.html').read_text()
data = json.loads(re.search(r'<script type="application/json" id="journey-data">(.*?)</script>', page)[1])
assert all((folder / size / name).is_file() for name in data['images'] for size in ('s', 't'))
n = data['version']
(Path(sys.argv[1]) / str(n)).write_text(json.dumps([sys.argv[2:-1], data['link']]))
print(f'URL: https://example.com/journey/{n}')
""")
        config.CONFIG.write_text(json.dumps(dict(config.settings(), page_share_command=[sys.executable, str(program), str(receipts)])))

    card = dict(SAMPLES["content"], journey=[entry, {"who": "A returning reader", "places": [
        {"name": "Library", "today": screens[2], "after": screens[1]}
    ]}], gallery=[screens[3]], about="G-1", agent="Product · designer")
    path = tmp_path / "card.json"
    path.write_text(json.dumps(card))
    upload = slackapi.upload_pictures_to_thread

    def upload_after_publishing(items, ts, comment):
        version = len(store.load("AP-0001")["versions"])
        assert (receipts / str(version)).exists() == publish
        return upload(items, ts, comment)

    monkeypatch.setattr(slackapi, "upload_pictures_to_thread", upload_after_publishing)
    cli.main(["submit", str(path)])
    path.write_text(json.dumps(dict(card, changes="Clearer screen labels.", answers="correction: The Library screen was labeled Home.")))
    cli.main(["revise", "AP-0001", str(path)])
    rec = store.load("AP-0001")
    keys = ["journey:0:map", "journey:1:map", "journey:0:0:today", "journey:0:1:after", "journey:0:2:after", "gallery:0"]
    for n, (version, shared) in enumerate(zip(rec["versions"], [p for p in slack if "pictures" in p], strict=True), 1):
        assert [Path(p).name for p in shared["pictures"]] == ["map.png", "map.png", *(Path(s["image"]).name for s in screens)]
        assert list(version["files"]) == keys
        buttons = big_button(cards.see_view(rec, n)["blocks"])
        if publish:
            assert json.loads((receipts / str(n)).read_text()) == [["--title", card["title"], "--description", card["why"]], rec["link"]]
            assert buttons[0]["url"] == version["journey_url"] == f"https://example.com/journey/{n}"
            assert version["journey_data"]["images"] == [key.replace(":", "-") + ".jpg" for key in keys[2:-1]]
            assert version["journey_data"]["entries"][0]["steps"][1]["after"] == {
                "image": 1, "label": screens[1]["label"], "source": screens[1]["source"], "new": True,
            }
        else:
            assert "journey_url" not in version and "journey_data" not in version and buttons == []
    redrawn = [p["blocks"] for p in slack if p.get("update") == rec["thread_ts"]]
    assert [b["title"]["text"] for b in redrawn[0] if b["type"] == "image"][:2] == [entry["who"], "A returning reader"]
    assert bool(big_button(redrawn[0])) == publish
    downloads = []
    monkeypatch.setattr(slackapi, "download", lambda file_id, folder, name: downloads.append(name))
    cli.main(["pictures", "AP-0001", "--dir", str(tmp_path / "downloads")])
    assert downloads == [k.replace(":", "-") for k in keys]


def test_share_page_raises_if_the_command_does_not_publish(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "settings", lambda: {})
    assert slackapi.share_page(tmp_path, "title", "why") is None
    monkeypatch.setattr(config, "settings", lambda: {"page_share_command": [sys.executable, "-c", "print('No URL')"]})
    with pytest.raises(RuntimeError, match="No URL"):
        slackapi.share_page(tmp_path, "title", "why")


def test_the_reader_gets_each_paths_words_in_order(entry):
    text = reader.card_text(dict(SAMPLES["content"], journey=entry))
    expected = [
        f"JOURNEY ({entry['who']})", "Step 1", "Today: Screen 1 · Mock", "With the search box: same",
        "Then (Today): Opens the menu", "Then (With the search box): Taps the library", "Step 2",
        "Today: The menu has no search.", "With the search box: Screen 2 · Mock", "Then: Searches for a book",
        "Step 3", "With the search box: Screen 3 · Mock",
    ]
    assert [text.index(s) for s in expected] == sorted(text.index(s) for s in expected)
    assert ".png" not in text


def test_a_card_without_a_journey_keeps_its_blocks(monkeypatch):
    rec = rec_for(SAMPLES["content"])
    for mode in ("open", "final", "view"):
        with monkeypatch.context() as patch:
            patch.setattr(cards, "_journey", lambda r, n: [])
            expected = cards.card_blocks(rec, 1, mode)
        assert cards.card_blocks(rec, 1, mode) == expected


@pytest.fixture
def revision_with_media(entry, screens, tmp_path, monkeypatch, slack):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "sid-revision-recovery")
    monkeypatch.setattr(cli, "_card_actor", lambda rec: "test-designer")
    card = dict(SAMPLES["content"], journey=entry, gallery=[screens[3]], about="G-1",
                agent="Product · designer")
    draft = tmp_path / "card.json"
    draft.write_text(json.dumps(card))
    cli.main(["submit", str(draft)])
    draft.write_text(json.dumps(dict(card, changes="Clearer screen labels.",
                                     answers="correction: The Library screen was labeled Home.")))
    return ["revise", "AP-0001", str(draft), "--answer", "The screen labels are corrected."]


def test_revise_recovers_save_with_lost_ack(revision_with_media, monkeypatch, slack):
    update = store.update
    interrupted = False

    def lose_save_ack(rid, fn, media=None, **kwargs):
        nonlocal interrupted
        before = len(store.load(rid)["versions"])
        result = update(rid, fn, media, **kwargs)
        if not interrupted and before == 1 and len(store.load(rid)["versions"]) == 2:
            interrupted = True
            raise store.StoreError("record response timed out")
        return result

    monkeypatch.setattr(store, "update", lose_save_ack)
    cli.main(revision_with_media)
    assert interrupted
    rec = store.load("AP-0001")
    assert len(rec["versions"]) == 2
    assert rec["versions"][-1]["revision_post"]["done"]
    assert len(rec["versions"][-1]["files"]) == 5
    assert len([p for p in slack if "pictures" in p]) == 2
    assert len([e for e in rec["events"] if e["kind"] == "ack"]) == 1


def test_revise_recovers_lost_publication_completion_ack(revision_with_media, monkeypatch, slack):
    update = store.update
    interrupted = False

    def lose_completion_ack(rid, fn, media=None, **kwargs):
        nonlocal interrupted
        result = update(rid, fn, media, **kwargs)
        if not interrupted and store.load(rid)["versions"][-1].get("revision_post", {}).get("done"):
            interrupted = True
            raise store.StoreError("completion response timed out")
        return result

    monkeypatch.setattr(store, "update", lose_completion_ack)
    with pytest.raises(SystemExit):
        cli.main(revision_with_media)
    assert interrupted
    before = len(slack)
    cli.main(revision_with_media)
    assert len(slack) == before
    assert len(store.load("AP-0001")["versions"]) == 2


@pytest.mark.parametrize("persist", [False, True])
def test_revise_recovers_after_pictures_with_lost_record_ack(revision_with_media, monkeypatch, slack, persist):
    update = store.update
    interrupted = False

    def lose_picture_ack(rid, fn, media=None, **kwargs):
        nonlocal interrupted
        if not interrupted and len([p for p in slack if "pictures" in p]) == 2:
            interrupted = True
            if persist:
                update(rid, fn, media, **kwargs)
            raise store.StoreError("record response timed out")
        return update(rid, fn, media, **kwargs)

    monkeypatch.setattr(store, "update", lose_picture_ack)
    with pytest.raises(SystemExit):
        cli.main(revision_with_media)
    assert interrupted
    unfinished = store.load("AP-0001")
    assert len(unfinished["versions"]) == 2
    assert not unfinished["versions"][-1]["revision_post"]["done"]
    cli.main(revision_with_media)
    rec = store.load("AP-0001")
    assert len(rec["versions"]) == 2
    assert rec["versions"][-1]["revision_post"]["done"]
    assert len(rec["versions"][-1]["files"]) == 5
    assert len([p for p in slack if "pictures" in p]) == 2
    assert len([e for e in rec["events"] if e["kind"] == "ack"]) == 1
    assert len([p for p in slack if "The screen labels are corrected." in p.get("text", "")
                and "thread" in p]) == 1
    assert rec["versions"][-1]["actor"] == unfinished["versions"][-1]["actor"]


@pytest.mark.parametrize("replacement", ["changed draft", "same draft", "other author", "other machine"])
def test_revise_never_repeats_an_upload_with_unknown_outcome(revision_with_media, monkeypatch, slack, capsys, replacement):
    upload = slackapi.upload_pictures_to_thread

    def lose_upload_ack(*args, **kwargs):
        upload(*args, **kwargs)
        raise store.StoreError("Slack response timed out")

    monkeypatch.setattr(slackapi, "upload_pictures_to_thread", lose_upload_ack)
    with pytest.raises(SystemExit):
        cli.main(revision_with_media)
    assert len([p for p in slack if "pictures" in p]) == 2
    monkeypatch.setattr(slackapi, "upload_pictures_to_thread", upload)
    with pytest.raises(SystemExit):
        cli.main(revision_with_media)
    assert "unknown outcome" in capsys.readouterr().err
    assert len([p for p in slack if "pictures" in p]) == 2
    assert len(store.load("AP-0001")["versions"]) == 2

    args = list(revision_with_media)
    if replacement == "changed draft":
        draft = Path(args[2])
        card = json.loads(draft.read_text())
        draft.write_text(json.dumps(dict(card, changes="Corrected navigation labels.")))
    elif replacement == "other author":
        monkeypatch.setattr(cli, "_card_actor", lambda rec: "other-author")
    else:
        if replacement == "other machine":
            for receipt in (config.HOME / "pending_revisions").glob("*.json"):
                receipt.unlink()
        args.append("--new-version")
    cli.main(args)
    rec = store.load("AP-0001")
    assert len(rec["versions"]) == 3
    assert not rec["versions"][1]["revision_post"]["done"]
    assert rec["versions"][2]["revision_post"]["done"]
    assert len([p for p in slack if "pictures" in p]) == 3
    if replacement == "other author":
        assert rec["versions"][2]["actor"] == "other-author"


def test_revise_recovery_requires_original_media(revision_with_media, monkeypatch, slack, capsys, screens):
    update = store.update
    interrupted = False

    def lose_ack(rid, fn, media=None, **kwargs):
        nonlocal interrupted
        if not interrupted and len([p for p in slack if "pictures" in p]) == 2:
            interrupted = True
            raise store.StoreError("record response timed out")
        return update(rid, fn, media, **kwargs)

    monkeypatch.setattr(store, "update", lose_ack)
    with pytest.raises(SystemExit):
        cli.main(revision_with_media)
    Image.new("RGB", (1500, 1000), "black").save(screens[3]["image"])
    with pytest.raises(SystemExit):
        cli.main(revision_with_media)
    assert "original media changed" in capsys.readouterr().err
    assert len([p for p in slack if "pictures" in p]) == 2
    assert len(store.load("AP-0001")["versions"]) == 2


def test_revise_retries_failed_journey_publication(revision_with_media, monkeypatch, slack):
    share = slackapi.share_page
    attempts = 0

    def fail_once(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("cf-share failed")
        return share(*args, **kwargs)

    monkeypatch.setattr(slackapi, "share_page", fail_once)
    with pytest.raises(RuntimeError, match="cf-share failed"):
        cli.main(revision_with_media)
    cli.main(revision_with_media)
    rec = store.load("AP-0001")
    assert attempts == 2
    assert len(rec["versions"]) == 2
    assert rec["versions"][-1]["revision_post"]["done"]
    assert len([p for p in slack if "pictures" in p]) == 2


@pytest.mark.parametrize("interrupt,sent", [
    ("before_reply", True), ("after_reply", True), ("uninterrupted", True), ("before_reply", False),
])
def test_revise_publication_keeps_newer_feedback_actionable(revision_with_media, monkeypatch, slack, interrupt, sent):
    rid = "AP-0001"

    def feedback(words, ts, *, sent=True):
        def add(rec):
            core.take_replies(rec, [(ts, words)])
            item = rec["outbox"][-1]
            if sent:
                item["sent_at"] = item["typed_at"] = store.iso()
            return item["ref"]
        return store.update(rid, add)

    original = feedback("Correct the screen labels.", "2.0")
    share = slackapi.share_page
    if interrupt == "uninterrupted":
        refs = []

        def share_with_feedback(*args, **kwargs):
            refs.append(feedback("The search box should move as well.", "3.0"))
            return share(*args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(slackapi, "share_page", share_with_feedback)
            cli.main(revision_with_media)
        later, = refs
    else:
        with monkeypatch.context() as patch:
            if interrupt == "before_reply":
                def fail(*args, **kwargs):
                    raise store.StoreError("page publication interrupted")
                patch.setattr(slackapi, "share_page", fail)
            else:
                update = store.update

                def fail(rid, fn, media=None, **kwargs):
                    if "_post_revision_reply" in fn.__qualname__:
                        raise store.StoreError("record response interrupted before the reply receipt")
                    return update(rid, fn, media, **kwargs)
                patch.setattr(store, "update", fail)
            with pytest.raises(SystemExit):
                cli.main(revision_with_media)
        unfinished = store.load(rid)
        assert len(unfinished["versions"]) == 2
        assert not unfinished["versions"][-1]["revision_post"]["done"]
        assert next(i for i in unfinished["outbox"] if i["ref"] == original)["acked_at"]
        later = feedback("The search box should move as well.", "3.0", sent=sent)
        cli.main(revision_with_media)

    rec = store.load(rid)
    assert len(rec["versions"]) == 2
    assert rec["versions"][-1]["revision_post"]["done"]
    assert rec["status"] == "revising" and rec["decision"] is None
    assert next(i for i in rec["outbox"] if i["ref"] == original)["acked_at"]
    notice = next(i for i in rec["outbox"] if i["ref"] == later)
    assert notice["needs_ack"] and not notice["acked_at"]
    acks = [e for e in rec["events"] if e["kind"] == "ack"]
    answered = [e for e in rec["events"] if e["kind"] == "answered"]
    assert len(acks) == len(answered) == 1 and acks[0]["version"] == 2
    assert acks[0]["ts"] == answered[0]["ts"] and acks[0]["acknowledges"] is None
    assert len([p for p in slack if "The screen labels are corrected." in p.get("text", "")
                and "thread" in p]) == 1
    assert len([p for p in slack if "pictures" in p]) == 2

    # Once delivered, the newer feedback still gets the ordinary warning.
    def deliver(r):
        item = next(i for i in r["outbox"] if i["ref"] == later)
        item["delivered_at"] = store.iso(store.now() - timedelta(minutes=listener.ACK_MINUTES + 1))
    store.update(rid, deliver)
    warnings = []
    monkeypatch.setattr(slackapi, "note", lambda ts, text, **kwargs: warnings.append(text))
    listener.Listener.__new__(listener.Listener).warn_unacknowledged(store.load(rid))
    assert len(warnings) == 1 and "hasn't acknowledged" in warnings[0]

    # A genuine new revision can acknowledge and answer the later notice.
    draft = Path(revision_with_media[2])
    card = json.loads(draft.read_text())
    draft.write_text(json.dumps(dict(card, changes="Moved the search box.", answers="The search box should move as well.")))
    cli.main(["revise", rid, str(draft), "--answer", "Moved the search box."])
    rec = store.load(rid)
    assert len(rec["versions"]) == 3 and rec["status"] == "pending"
    assert next(i for i in rec["outbox"] if i["ref"] == later)["acked_at"]


@pytest.mark.parametrize("command", ["ack", "answer"])
def test_explicit_reply_still_acknowledges_sent_notices(revision_with_media, slack, command):
    rid = "AP-0001"

    def feedback(r):
        for j in range(3):
            core.take_replies(r, [(f"{j + 2}.0", f"Change label {j}.")])
            if j < 2:
                r["outbox"][-1]["sent_at"] = store.iso()
    store.update(rid, feedback)
    cli.main([command, rid, "I read the two label changes."])
    rec = store.load(rid)
    assert [bool(i["acked_at"]) for i in rec["outbox"]] == [True, True, False]
    assert [e["acknowledges"] for e in rec["events"] if e["kind"] == "ack"] == [["feedback", "feedback"]]


@pytest.mark.parametrize("pictures", [False, True])
def test_revision_commits_after_timeout(revision_with_media, monkeypatch, pictures, capsys, slack):
    args = revision_with_media
    if not pictures:
        path = Path(args[2])
        draft = json.loads(path.read_text())
        draft.pop("gallery")
        draft.pop("journey")
        path.write_text(json.dumps(draft))
    original, rev = store.read(args[1])
    pending = []

    def delay(rid, fn, media=None, **kwargs):
        assert kwargs["expected_rev"] == rev
        pending.append(fn(original))
        raise store.StoreError("response timed out")

    with monkeypatch.context() as patch:
        patch.setattr(store, "update", delay)
        with pytest.raises(SystemExit):
            cli.main(args)
    assert "save unconfirmed" in capsys.readouterr().err
    assert len(store.load(args[1])["versions"]) == 1
    delayed, = pending
    assert store.local_put(delayed, rev)
    cli.main(args)
    first, saved = store.load(args[1])["versions"]
    assert saved["revision_post"]["done"]
    assert saved["revision_post"]["key"] == delayed["versions"][-1]["revision_post"]["key"]
    if pictures:
        assert set(saved["files"]) == set(first["files"])
        assert len(saved["files"]) == 5


@pytest.mark.parametrize("field", ["title", "decision"])
def test_revision_cannot_overwrite_concurrent_change(revision_with_media, monkeypatch, field):
    args = revision_with_media
    update = store.update
    change = "Edited" if field == "title" else {"verdict": "approved"}

    def race(rid, fn, media=None, **kwargs):
        update(rid, lambda rec: rec.update({field: change}))
        return update(rid, fn, media, **kwargs)

    monkeypatch.setattr(store, "update", race)
    with pytest.raises(SystemExit):
        cli.main(args)
    current = store.load(args[1])
    assert len(current["versions"]) == 1
    assert current[field] == change
