"""A-242 v2 approval scenarios with illustrative budgets and local test media."""
import json
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace

import pytest

from approvals import cards, cli, config, reader, slackapi, store
from kinds import KINDS
from samples import BASE, SCREEN
from test_cards_store import make_rec
from test_hub import hubbox
from test_kinds import slack


def ad(name, ad_set, status, why):
    row = {"name": name, "ad_set": ad_set, "format": "9:16 Video · 27s", "status": status, "why_included": why}
    if status == "STARTING":
        row.update(copy="Headline: Play your first game. Primary text: Practice with a coach.", media=SCREEN)
    return row


def meta_card(action="stop", title="Pause the US Android Meta ad set", ads=None):
    return dict(BASE, type="meta_action", title=title, facts=[["Market", "US only"]], meta_audit={
        "action": action,
        "scope_crumb": f"US acquisition campaign · {title}",
        "money_badge": "$200 cap",
        "thesis": "Read the acquisition test at the cap and put the remaining budget behind ads that pay back.",
        "rule": "Pause at $200 if cost per trial is above $20.",
        "tiles": [
            {"k": "Duration & Learning", "v": "4 days", "sub": "5 trials counted", "why": "Read at the spend cap."},
            {"k": "Optimizes For", "v": "Trial start", "sub": "US only", "why": "Trials predict payer volume."},
            {"k": "Primary Signal & Meaning", "v": "$40 per trial", "sub": "Against a $20 bar", "why": "Twice the bar."},
            {"k": "Why This Signal & Risk", "v": "Trial read", "sub": "Payers still maturing", "why": "Trial data is ready.",
             "tag": "Early read", "tone": "warn"},
        ],
        "ads_included": ads if ads is not None else [ad("Garage", "Broad US Android", "STOPPING", "It reached the cap.")],
        "table": {"columns": ["Ad set", "Trials", "Spend"], "rows": [["Broad US", 5, "$200"], ["Control", 12, "$190"],
                                                                    ["Holdout", 0, "$0"]],
                  "caption": "Acquisition test", "highlight_row": 2},
    })


@pytest.mark.parametrize(("action", "title", "rule", "ads"), [
    pytest.param("start_ad_set", "Start the US iPhone SKAN ad set", "Scale if day-9 ROAS reaches $0.80 per dollar.",
                 [ad("Garage", "US iPhone SKAN", "STARTING", "Hold the control creative constant.")], id="AP-2593"),
    pytest.param("stop", "Stop three US Android test ad sets at the cap", "Pause each at $200 if it misses the $20 trial bar.",
                 [ad(name, ad_set, "STOPPING", "This cell reached the cap without hitting the return bar.")
                  for ad_set in ("Next-day open", "Android test B", "Plus ending test")
                  for name in ("Garage", "Fix Your Leaks")], id="AP-3110"),
    pytest.param("start_ad", "Start the Poker Night beginner video ad", "Pause at $200 if fewer than 10 beginners activate.",
                 [ad("Poker Night Friday", "US iPhone creative test", "STARTING", "Test the beginner hook on its own budget.")],
                 id="AP-3552"),
    pytest.param("change", "Swap the Garage cut, keep it, or pause the ad set", "Swap if the new cut has 0 layout shifts.",
                 [ad("Clean Garage cut", "US iPhone SKAN", "STARTING", "Trim the layout shift."),
                  ad("Live Garage cut", "US iPhone SKAN", "STOPPING", "Show the current cut for comparison.")], id="AP-3612"),
])
def test_a242_scenarios_validate_and_render(action, title, rule, ads):
    card = meta_card(action, title, ads)
    card["meta_audit"]["rule"] = rule
    if action == "change":
        card.update(options=[{"name": name} for name in ("Swap clean cut", "Keep current", "Pause ad set")],
                    pick="Swap clean cut")
    settings = json.loads(config.CONFIG.read_text())
    config.CONFIG.write_text(json.dumps(dict(settings, public_record_url="https://pod.example.test")))
    assert cards.validate(card) == []
    rec = cards._stub(card)
    for mode in ("open", "view", "final"):
        blocks = cards.card_blocks(rec, 1, mode)
        assert len(blocks) < cards.BLOCKS_MAX
    blocks = cards.card_blocks(rec, 1)
    tiles, = [b["fields"] for b in blocks if "fields" in b]
    assert [tile["text"].splitlines()[0] for tile in tiles] == list(cards.META_TILES)
    text = json.dumps(blocks)
    assert "*Thesis:*" in text and rule in text and "$200 cap" in text
    assert all(row["status"] in text and row["name"] in text and row["why_included"] in text for row in ads)
    assert "https://pod.example.test/#/thing/AP-0000|Full proof table on Pod Base" in text
    assert "Holdout" not in text  # displayed on Pod Base, beyond the first two preview rows
    assert sum(b["type"] == "image" for b in blocks) == sum("media" in row for row in ads)
    if action == "change":
        assert all(f"AP-0000|1|pick:{i}" in text for i in range(3))


@pytest.mark.parametrize("ad_count", [4, 12])
def test_dense_meta_card_limits_slack_previews(ad_count):
    rows = [dict(ad(f"Creative {i}", "US iPhone", "STARTING", "Run the revised hook."), media=[SCREEN] * 4)
            for i in range(ad_count)]
    card = meta_card("start_campaign", "Launch an iPhone Meta campaign", rows)
    assert cards.validate(card) == []
    rec = cards._stub(card)
    assert len(rec["versions"][0]["files"]) == 4 * ad_count
    blocks = cards.card_blocks(rec, 1)
    assert len(blocks) < cards.BLOCKS_MAX
    assert sum(b["type"] == "image" for b in blocks) == ad_count


def test_compact_slack_card_keeps_every_audit_block():
    ads = [ad(f"Creative {i}", "US iPhone", "STARTING", "Run the revised hook.") for i in range(4)]
    card = meta_card("start_campaign", "Launch an iPhone Meta campaign", ads)
    card["facts"] = [[f"Fact {i}", "A supporting detail"] for i in range(40)]
    assert cards.validate(card) == []
    blocks = cards.card_blocks(cards._stub(card), 1)
    assert len(blocks) < cards.BLOCKS_MAX
    assert not any(block["type"] == "image" for block in blocks)
    text = json.dumps(blocks)
    assert all(value in text for value in ("$200 cap", "*Thesis:*", "*Rule:*", "*Ads included*", "*Proof table*"))
    assert len(next(block["fields"] for block in blocks if "fields" in block)) == 4
    assert all(row["name"] in text for row in ads)


@pytest.mark.parametrize("trigger", [
    {"type": "meta_action"},
    {"type": "spend", "stop": "PV-28:1", "action": 1},
    {"type": "spend", "stop": "PV-29:2", "action": 1},
    {"type": "content", "from": "Creative testing (PV-29)"},
    {"type": "budget", "from": "Meta operations · PV-28"},
    {"type": "spend", "title": "Launch a Meta campaign"},
    {"type": "budget", "title": "Start a prospecting ad set on Meta"},
    {"type": "budget", "approves": "Scaling Meta ad sets for US Android"},
    {"type": "budget", "title": "Meta Ads", "approves": "Pause the US Android test"},
    {"type": "experiment", "meta_audit": []},
])
def test_triggered_cards_refuse_to_post_without_the_five_blocks(trigger, tmp_path, capsys):
    card = dict(BASE, type="budget", title="Approve the acquisition test", facts=[["Market", "US only"]]) | trigger
    draft = tmp_path / "card.json"
    draft.write_text(json.dumps(card))
    with pytest.raises(SystemExit):
        cli.main(["submit", str(draft)])
    refusal = capsys.readouterr().err
    assert "meta_audit" in refusal and "four audit tiles" in refusal and "proof table" in refusal
    assert "approvals guide meta_action" in refusal
    assert store.all_records() == []


def test_revision_cannot_leave_off_an_existing_meta_audit(tmp_path, capsys):
    store.save(make_rec(meta_card()))
    revision = dict(KINDS["spend"], changes="Clarify the cap.", answers="correction: the earlier cap was wrong.")
    draft = tmp_path / "revision.json"
    draft.write_text(json.dumps(revision))
    with pytest.raises(SystemExit):
        cli.main(["revise", "AP-0001", str(draft)])
    assert "approvals guide meta_action" in capsys.readouterr().err
    assert len(store.load("AP-0001")["versions"]) == 1


@pytest.mark.parametrize(("mutate", "field"), [
    (lambda a: a.update(action=[]), "meta_audit.action"),
    (lambda a: a.update(scope_crumb=" "), "scope_crumb"),
    (lambda a: a.update(money_badge="x" * 81), "money_badge"),
    (lambda a: a.update(thesis="x" * 301), "thesis"),
    (lambda a: a.update(rule="Pause when the cost is too high."), "numeric threshold"),
    (lambda a: a["tiles"].pop(), "exactly 4 tiles"),
    (lambda a: a["tiles"].append(a["tiles"][0]), "exactly 4 tiles"),
    (lambda a: a["tiles"].reverse(), "tiles[0].k"),
    (lambda a: a["tiles"][0].update(why=" "), "tiles[0].why"),
    (lambda a: a["tiles"][0].update(tone="blue"), "tiles[0].tone"),
    (lambda a: a["tiles"][0].update(tag="x" * 41), "tiles[0].tag"),
    (lambda a: a.update(ads_included=[]), "1 to 12 ads"),
    (lambda a: a.update(ads_included=a["ads_included"] * 13), "1 to 12 ads"),
    (lambda a: a["ads_included"][0].update(status="LIVE"), "ads_included[0].status"),
    (lambda a: a["ads_included"][0].pop("media"), "ads_included[0].media"),
    (lambda a: a["ads_included"][0].pop("copy"), "ads_included[0].copy"),
    (lambda a: a["ads_included"][0].update(media=[SCREEN, "does-not-exist.mp4"]), "ads_included[0].media[1]"),
    (lambda a: a["ads_included"][0].update(media=[SCREEN] * 5), "ads_included[0].media"),
    (lambda a: a.pop("table"), "proof table object"),
    (lambda a: a["table"].update(rows=[]), "table.rows"),
    (lambda a: a["table"].update(columns=["No second column"]), "table.columns"),
    (lambda a: a["table"]["rows"][0].pop(), "one cell per column"),
    (lambda a: a["table"]["rows"][0].__setitem__(1, ""), "non-empty text or numbers"),
    (lambda a: a["table"]["rows"][0].__setitem__(1, None), "non-empty text or numbers"),
    (lambda a: a["table"].update(highlight_row=3), "table.highlight_row"),
])
def test_invalid_blocks_name_the_field_and_guide(mutate, field):
    card = meta_card("start_ad", ads=[ad("Poker Night", "US iPhone", "STARTING", "Try the beginner hook.")])
    mutate(card["meta_audit"])
    errors = "\n".join(cards.validate(card))
    assert field in errors
    assert "approvals guide meta_action" in errors


def test_optional_media_paths_are_validated_when_present(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_text("Not a preview")
    card = meta_card()
    card["meta_audit"]["ads_included"][0]["media"] = str(path)
    assert any("existing local image" in error for error in cards.validate(card))


def test_slack_uploads_every_preview_on_a_dense_card(slack):
    ads = [dict(ad(f"Creative {i}", "US iPhone", "STARTING", "Run the revised hook."), media=[SCREEN] * 4)
           for i in range(4)]
    card = meta_card("start_campaign", "Launch an iPhone Meta campaign", ads)
    store.save(make_rec(card))
    cli._share_pictures("AP-0001", 1)
    assert [len(post["pictures"]) for post in slack] == [10, 6]
    refs = store.load("AP-0001")["versions"][0]["files"]
    assert list(refs) == [f"meta_ad:{i}:{m}" for i in range(4) for m in range(4)]
    assert len({ref["id"] for ref in refs.values()}) == 16


def test_meta_media_use_the_existing_slack_and_pod_base_upload_paths(tmp_path, monkeypatch, hubbox, slack):
    clip = tmp_path / "ad.MP4"
    clip.write_bytes(b"mock clip")
    ads = [dict(ad("New cut", "US iPhone", "STARTING", "Fix the layout shift."), media=[SCREEN, str(clip)]),
           dict(ad("Control", "US iPhone", "KEEPING", "Keep the control running."), media=SCREEN)]
    card = meta_card("change", ads=ads)
    assert cards.pictures(card) == [("meta_ad:0:0", SCREEN, None), ("meta_ad:1:0", SCREEN, None)]
    assert cards.meta_ad_videos(card) == [("meta_ad:0:1:video", str(clip))]
    with ExitStack() as maps:
        assert cli._picture_files(card, maps) == [("meta_ad:0:0", SCREEN), ("meta_ad:1:0", SCREEN)]

    uploaded = {}
    writes = []

    def put_file(name, stream, size):
        uploaded[name] = stream.read(size)
        return True

    def create(rec, media):
        writes.extend(media)
        return dict(rec, id="AP-0001")

    monkeypatch.setattr(store, "record", lambda: SimpleNamespace(put_file=put_file, create=create))
    monkeypatch.setattr(config, "lists", lambda: None)
    media = cli._media(card, 1, None)
    rec = store.create(make_rec(card), media)
    assert writes == media
    files = {item["key"]: uploaded[item["address"]] for item in writes}
    assert files == {"meta_ad:0:1:video": b"mock clip",
                     "meta_ad:0:0": Path(SCREEN).read_bytes(), "meta_ad:1:0": Path(SCREEN).read_bytes()}

    monkeypatch.setattr(store, "load", lambda _: rec)
    monkeypatch.setattr(store, "update", lambda _, change: change(rec))
    monkeypatch.setattr(cli.core, "refresh_and_clear", lambda _: None)
    monkeypatch.setattr(config, "channel_args", lambda _: {})
    cli._share_pictures(rec["id"], 1)
    assert slack[-1]["pictures"] == [SCREEN, SCREEN]
    assert set(rec["versions"][0]["files"]) == {"meta_ad:0:0", "meta_ad:1:0"}

    monkeypatch.setattr(slackapi, "share_video", lambda *args: "https://example.test/shared")
    version = {}
    cli._prepare_media(card, version)
    assert version["videos"] == {"meta_ad:0:1:video": "https://example.test/shared"}
    clips = []
    monkeypatch.setattr(slackapi, "upload_to_thread", lambda path, *args: clips.append(path) or "https://example.test/video")
    cli._video_in_thread(rec["id"], 1)
    assert clips == [str(clip)]
    assert rec["versions"][0]["videos"] == {"meta_ad:0:1:video": "https://example.test/video"}


def test_guide_prints_schema_and_a_valid_example(capsys):
    cli.main(["guide", "meta_action"])
    guide = capsys.readouterr().out
    assert "## meta_action" in guide
    for field in ("scope_crumb", "money_badge", "rule", "tiles", "ads_included", "media", "highlight_row"):
        assert field in guide
    example = guide.split("```json\n", 1)[1].split("\n```", 1)[0]
    assert cards.validate(json.loads(example)) == []


def test_reader_gets_complete_audit_including_copy_and_proof_beyond_slack_preview():
    card = meta_card("start_ad", ads=[ad("Poker Night", "US iPhone", "STARTING", "Try the beginner hook.")])
    draft = reader.brief(card, {"approver_name": "Sam"})
    assert all(label in draft for label in cards.META_TILES)
    assert "Trials predict payer volume." in draft and "RULE: Pause at $200" in draft
    assert "STARTING · Poker Night · US iPhone" in draft
    assert "COPY: Headline: Play your first game" in draft and "MEDIA: screen.png" in draft
    assert "PROOF TABLE · Acquisition test" in draft and "[highlight] Holdout | 0 | $0" in draft


@pytest.mark.parametrize("card", [
    KINDS["spend"], KINDS["choice"], KINDS["release"],
    dict(KINDS["spend"], title="Start a Google Ads campaign", approves="Update the campaign's meta tags.", stop="PV-290:1", action=1),
    dict(KINDS["spend"], title="Renew the Meta API subscription", approves="Spend $25/month for access."),
    dict(KINDS["spend"], title="Launch a Google Ads campaign", approves="Keep Meta at the current budget."),
])
def test_non_meta_spend_decisions_and_publishing_validate_as_before(card):
    assert cards.validate(card) == []
    assert "Proof table" not in json.dumps(cards.card_blocks(cards._stub(card), 1))
