import json

import pytest

from approvals import cards, store
from samples import MONEY_REVISION, SAMPLES
from test_cards_store import make_rec


@pytest.mark.parametrize("owner", [None, {"name": "Design & <Feature lead>", "by": "Technical lead"}])
def test_the_same_owner_line_is_drawn_across_versions(owner):
    rec = make_rec(dict(SAMPLES["money"], part_of=None), owner=owner, link="https://example.test/card")
    rec["versions"][0]["sender"] = {"role": "Old role", "effort": "high"}
    rec["versions"].append({"n": 2, "card": dict(MONEY_REVISION, part_of=None)})

    for blocks in (cards.card_blocks(rec, 1, "view"), cards.card_blocks(rec, 2),
                   cards.card_blocks(rec, 2, "final"), cards.card_blocks(rec, 1, "replaced"),
                   cards.small_blocks(rec), cards.root_revised_blocks(rec), cards.new_version_blocks(rec, 2),
                   cards.also_blocks(rec, {"version": 1})):
        rendered = json.dumps(blocks)
        assert "Old role" not in rendered and "Technical lead" not in rendered
        if owner:
            assert "Owner *Design &amp; &lt;Feature lead&gt;*" in rendered
        else:
            assert "Owner " not in rendered
            for block in blocks:
                if block["type"] not in ("context", "section"):
                    continue
                for element in block.get("elements", [block.get("text")]):
                    assert all(line.strip() and not line.startswith(" · ") for line in element["text"].split("\n"))

    for n in (1, 2):
        text = cards.card_text(rec, n)
        if owner:
            assert text.splitlines()[-1] == "Owner Design & <Feature lead>"
        else:
            assert "\n" not in text
    rec["set"] = {"n": 1, "of": 3}
    expected = "Owner *Design &amp; &lt;Feature lead&gt;* · 1 of 3" if owner else "1 of 3"
    assert cards.frame_line(rec, rec["versions"][0]["card"]) == cards.ctx(expected)


@pytest.mark.parametrize("owner,signature", [
    ({"name": "Feature lead", "by": "Technical lead, Feature lead's temporary team"},
     "Technical lead, Feature lead's temporary team"),
    ({"name": "Feature lead"}, "Feature lead"),
    (None, "Tester"),
])
def test_agent_thread_signatures_use_the_record_with_fallbacks(owner, signature):
    rec = make_rec(SAMPLES["money"], owner=owner)
    assert cards.signed(rec) == signature
    blocks = cards.answer_blocks(rec, "Yes.", store.now())
    assert blocks[-1]["elements"][0]["text"].startswith(f"{signature} · answered")
    assert cards.question_blocks(rec, "Which option?")[0]["text"]["text"].startswith(f"❓ *{signature} asks:*")


def test_file_store_does_not_keep_derived_owner_or_change_old_versions():
    rec = make_rec(SAMPLES["money"], owner={"name": "Feature lead"})
    rec["versions"][0]["sender"] = {"role": "Old role"}
    store.save(rec)
    saved = store.load(rec["id"])
    assert "owner" not in saved
    assert saved["versions"][0]["sender"] == {"role": "Old role"}
