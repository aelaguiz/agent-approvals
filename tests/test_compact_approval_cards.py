import json
from copy import deepcopy

from PIL import Image

from approvals import cards, config, core, slackapi, store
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
                sections=[{"title": "Other background", "lines": ["Extra notes"]},
                          {"title": "How it works", "lines": ["What changes"]},
                          {"title": "If you ship it", "lines": ["What happens"]}],
                table={"columns": ["Example"], "rows": [["One"]]},
                yes_label="Ship it", no_label="Not yet")
    rec = make_rec(card, events=[{"kind": "feedback", "text": "Please confirm the date."}])
    rec["versions"][0]["files"] = {"gallery:0": {"id": "F1", "url": "https://slack.test/F1"},
                                  "gallery:1": {"id": "F2", "url": "https://slack.test/F2"}}
    rec["versions"][0]["compact_gallery_file_id"] = "FCOMPARISON"
    enable_compact_layout()
    default = cards.card_blocks(rec, 1)
    assert cards.card_blocks(dict(rec, target="second"), 1) == default

    rec["target"] = "first"
    blocks = cards.card_blocks(rec, 1)
    assert [block["type"] for block in blocks] == ["header", "image", "section", "section", "section",
                                                   "context", "actions", "context"]
    assert blocks[1]["slack_file"] == {"id": "FCOMPARISON"}
    assert [b["text"]["text"].split(":*")[0] for b in blocks[2:5]] == ["*Why", "*How it works", "*If you ship it"]
    assert "Please confirm the date." in blocks[5]["elements"][0]["text"]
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
    assert after["versions"] == [dict(before["versions"][0], compact_gallery_file_id="FCOMPARISON")]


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
