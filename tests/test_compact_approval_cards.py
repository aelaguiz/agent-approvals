import json
from copy import deepcopy
from types import SimpleNamespace

from PIL import Image

from approvals import cards, config, core, hub, pictures, slackapi, store
from samples import SAMPLES
from test_cards_store import make_rec


def enable_compact_layout():
    settings = config.file_settings()
    settings.update(
        approvers={
            "first": {"approver": "UFIRST", "channel": "CFIRST", "approver_name": "First", "compact_layout": True},
            "second": {"approver": "USECOND", "channel": "CSECOND", "approver_name": "Second"},
        },
        dashboard_review_links=True, public_record_url="https://record.test",
    )
    config.CONFIG.write_text(json.dumps(settings))


def test_compact_card_reorders_proposal_and_preserves_buttons_and_full_view():
    card = dict(SAMPLES["money"], gallery=[{"label": "Today", "image": "before.png"},
                                         {"label": "With the change", "image": "after.png"}],
                facts=[[1, "One"]],
                sections=[{"title": "Other background", "lines": ["Extra notes"]},
                          {"title": "What changes after the release", "lines": ["What changes"]},
                          {"title": "If you ship it", "lines": ["What happens"]}],
                table={"columns": ["Example"], "rows": [["One"]]},
                yes_label="Ship it", no_label="Not yet")
    rec = make_rec(card, events=[{"kind": "feedback", "text": "Please confirm the date."}])
    rec["versions"][0]["files"] = {"gallery:0": {"id": "F1", "url": "https://slack.test/F1"},
                                  "gallery:1": {"id": "F2", "url": "https://slack.test/F2"}}
    rec["compact_gallery"] = {"version": 1, "file": "FCOMPARISON"}
    enable_compact_layout()
    default = cards.card_blocks(rec, 1)
    second = cards.card_blocks(dict(rec, target="second"), 1)
    row = next(b for b in second if b.get("block_id") == "ap|AP-0001|1")
    assert row["elements"].pop()["value"] == "AP-0001|1|assign"   # only a named approver's card has it
    assert second == default

    rec["target"] = "first"
    blocks = cards.card_blocks(rec, 1)
    assert [block["type"] for block in blocks] == ["header", "image", "section", "section", "section",
                                                   "context", "actions", "context"]
    assert blocks[1]["slack_file"] == {"id": "FCOMPARISON"}
    assert [b["text"]["text"].split(":*")[0] for b in blocks[2:5]] == ["*Why", "*How it works", "*If you ship it"]
    assert "Please confirm the date." in blocks[5]["elements"][0]["text"]
    assert blocks[6]["elements"].pop()["value"] == "AP-0001|1|assign"
    assert blocks[6] == next(b for b in default if b.get("block_id") == "ap|AP-0001|1")
    assert "Open on dashboard" in blocks[-1]["elements"][0]["text"]
    full = cards.card_blocks(rec, 1, "view")
    assert any(block["type"] == "table" for block in full)
    assert "Extra notes" in str(full)
    assert all(detail not in str(blocks) for detail in ("Your yes covers", "Extra notes", "carousel"))


def test_in_place_refresh_uses_full_size_sources_once_and_keeps_reply_and_version(monkeypatch, tmp_path):
    enable_compact_layout()
    card = dict(SAMPLES["money"], gallery=[{"label": "Today", "image": "before.png"},
                                          {"label": "With the change", "image": "after.png"}])
    rec = make_rec(card, target="first", events=[{"kind": "feedback", "text": "My question."}])
    rec["versions"][0]["files"] = {"gallery:0": {"id": "F1"}, "gallery:1": {"id": "F2"},
                                  "gallery:0:card": {"id": "FCROPPED"}}
    store.save(rec)
    downloads = []
    uploads = []
    updates = []

    def download(file_id, folder, name):
        downloads.append(file_id)
        path = tmp_path / f"{name}.png"
        Image.new("RGB", (300, 300), "blue").save(path)
        return path

    def upload(data, name, title):
        assert data.startswith(b"\xff\xd8")
        uploads.append(name)
        return "FCOMPARISON"

    monkeypatch.setattr(slackapi, "download", download)
    monkeypatch.setattr(slackapi, "upload_private_picture", upload)
    before = deepcopy(store.load(rec["id"]))
    for _ in range(2):
        core.refresh_and_clear(rec["id"], update=lambda ts, blocks, text, **kw: updates.append((ts, blocks)))
    assert downloads == ["F1", "F2"]
    assert uploads == ["comparison.jpg"]
    assert len(updates) == 2
    for ts, blocks in updates:
        assert ts == rec["thread_ts"]
        assert blocks[1]["slack_file"] == {"id": "FCOMPARISON"}
    after = store.load(rec["id"])
    assert after["events"] == before["events"]
    assert after["versions"] == before["versions"]
    assert after["compact_gallery"] == {"version": 1, "file": "FCOMPARISON"}


def test_compact_card_keeps_a_custom_explanation_and_yes_consequence():
    enable_compact_layout()
    card = dict(SAMPLES["money"], facts=[["When", "On renewal day."],
                                         ["If you start it", "Stop if orders fall."]])
    rec = make_rec(card, target="first")
    sections = [block["text"]["text"] for block in cards.card_blocks(rec, 1) if block["type"] == "section"]
    assert "*How it works:* *When:* On renewal day." in sections
    assert "*If you start it:* Stop if orders fall." in sections


def test_compact_card_shows_the_quoted_words_right_above_the_buttons():
    enable_compact_layout()
    reply = "Hi Sam,\n\n" + "Your refund is on its way. " * 40
    card = dict(SAMPLES["reply"], quotes=[{"label": "Sam wrote", "text": "Where is my refund?"},
                                          {"label": "Our reply", "text": reply}])
    blocks = cards.card_blocks(make_rec(card, target="first"), 1)
    buttons = next(i for i, b in enumerate(blocks) if b.get("block_id") == "ap|AP-0001|1")
    assert blocks[buttons - 2:buttons] == [cards.quote_block(q) for q in card["quotes"]]
    assert reply.splitlines()[-1].strip() in blocks[buttons - 1]["text"]["text"]

    card["quotes"][0]["button"] = "Read Sam's message"   # opens from the button row instead
    blocks = cards.card_blocks(make_rec(card, target="first"), 1)
    assert cards.quote_block(card["quotes"][0]) not in blocks
    assert "Read Sam's message" in str(blocks)


def test_optional_comparison_failure_does_not_hold_the_card(monkeypatch):
    enable_compact_layout()
    card = dict(SAMPLES["money"], gallery=[{"label": "Today", "image": "before.png"},
                                          {"label": "With the change", "image": "after.png"}])
    rec = make_rec(card, target="first")
    rec["versions"][0]["files"] = {"gallery:0": {"id": "F1"}, "gallery:1": {"id": "F2"}}
    store.save(rec)

    def unavailable(*args):
        raise OSError("File unavailable")

    monkeypatch.setattr(slackapi, "download", unavailable)
    updates = []
    assert core.refresh_and_clear(rec["id"], update=lambda ts, blocks, text, **kw: updates.extend(blocks))
    assert updates[1]["slack_file"] == {"id": "F1"}
    assert any(b.get("block_id") == "ap|AP-0001|1" for b in updates)
    assert store.load(rec["id"])["status"] == "pending"


def test_redraw_can_use_archived_full_size_pictures(monkeypatch, tmp_path):
    enable_compact_layout()
    card = dict(SAMPLES["money"], gallery=[{"label": "Today", "image": "before.png"},
                                          {"label": "With the change", "image": "after.png"}])
    rec = make_rec(card, target="first")
    rec["versions"][0]["media"] = {"gallery:0": "before.png", "gallery:1": "after.png"}
    store.save(rec)
    original = tmp_path / "photo.png"
    Image.new("RGB", (100, 100), "blue").save(original)
    reads = []

    def get_media(name):
        reads.append(name)
        return original.read_bytes()

    monkeypatch.setattr(store, "get_media", get_media)
    monkeypatch.setattr(slackapi, "upload_private_picture", lambda *_: "FCOMPARISON")
    assert core.prepare_compact_gallery(rec)
    assert reads == ["before.png", "after.png"]
    assert store.load(rec["id"])["compact_gallery"] == {"version": 1, "file": "FCOMPARISON"}


def test_record_backed_hub_exposes_the_opt_in_only_for_the_configured_identity(monkeypatch):
    enable_compact_layout()
    settings = config.file_settings()
    approvers = deepcopy(settings["approvers"])
    for person in approvers.values():
        person.pop("compact_layout", None)
    held = {"approvers": approvers, "team": {}}
    monkeypatch.setattr(store, "record", lambda: SimpleNamespace(who=lambda: deepcopy(held)))

    config.forget_lists()
    assert config.lists()["approvers"]["first"]["compact_layout"] is True
    assert "compact_layout" not in config.lists()["approvers"]["second"]
    held["approvers"]["first"]["approver"] = "UNEW"
    config.forget_lists()
    assert "compact_layout" not in config.lists()["approvers"]["first"]

    held["approvers"]["first"]["approver"] = "UFIRST"
    config.forget_lists()
    remote = config.lists()
    monkeypatch.setattr(store, "record", lambda: None)
    monkeypatch.setattr(config, "is_hub", lambda: False)
    monkeypatch.setattr(hub, "Client", lambda: SimpleNamespace(who=lambda: remote))
    config.forget_lists()
    assert config.lists() == remote


def test_comparison_keeps_the_full_label_including_mock_disclosure(monkeypatch, tmp_path):
    original = tmp_path / "photo.png"
    Image.new("RGB", (100, 100), "blue").save(original)
    drawn = []
    draw_text = pictures.ImageDraw.ImageDraw.text

    def record_text(draw, position, words, *args, **kwargs):
        drawn.append(words)
        return draw_text(draw, position, words, *args, **kwargs)

    monkeypatch.setattr(pictures.ImageDraw.ImageDraw, "text", record_text)
    pictures.gallery_comparison([(original, "Before: live site", None),
                                 (original, "After: mock", None)], tmp_path / "comparison.jpg")
    assert drawn == ["Before: live site", "After: mock"]
