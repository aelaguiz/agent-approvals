"""Regression test for B-1812: ten-row approval card with per-row status lines stays <= 50 Slack blocks."""

from approvals import cards


def test_ten_row_parts_card_with_status_lines_stays_under_slack_50_block_cap():
    parts = [
        {"id": f"r{i}", "title": f"Sound cue {i}", "note": f"Updated cue {i} after feedback."}
        for i in range(1, 11)
    ]
    v1_card = {
        "type": next(iter(cards.TYPES)),
        "title": "Feature sound pack (10 cues)",
        "decides": "Approve the 10 sound cues for live play",
        "why": "Players hear crisp audio feedback on every key hand event.",
        "facts": [("Scope", "10 sound cues"), ("Loudness", "-14 LUFS")],
        "parts": parts,
        "links": [{"label": "Preview pack", "url": "https://share.fun.country/sound-pack-v3/"}],
    }
    v3_card = {
        **v1_card,
        "changes": "Swapped cues 3 and 7 per v2 notes and re-leveled loudness.",
    }
    rec = {
        "id": "AP-6067",
        "agent": "feature-designer-13",
        "deadline": "2026-12-09T18:00:00+00:00",
        "versions": [
            {"n": 1, "card": v1_card, "at": "2026-12-08T16:00:00+00:00"},
            {"n": 2, "card": v3_card, "at": "2026-12-08T17:00:00+00:00"},
            {"n": 3, "card": v3_card, "at": "2026-12-08T18:00:00+00:00"},
        ],
        "answers": {},
        "timeline": [
            {"kind": "note", "at": "2026-12-08T18:02:00+00:00", "by": "Amir", "text": "Check loudness on cue 3."},
            *[
                {"kind": "done", "part": f"r{i}", "at": "2026-12-08T18:05:00+00:00", "text": f"Cue {i} rendered and normalized"}
                for i in range(1, 11)
            ],
        ],
    }

    blocks_open = cards.card_blocks(rec, 3, "open")
    assert len(blocks_open) <= cards.BLOCKS_MAX, f"got {len(blocks_open)} blocks (> {cards.BLOCKS_MAX})"

    rendered_text = "\n".join(
        str(b.get("text", {}).get("text", ""))
        + "\n".join(str(e.get("text", "")) for e in (b.get("elements") or []) if isinstance(e, dict))
        for b in blocks_open
    )
    for i in range(1, 11):
        assert f"Sound cue {i}" in rendered_text
        assert f"Cue {i} rendered and normalized" in rendered_text

    blocks_final = cards.card_blocks(rec, 3, "final")
    assert len(blocks_final) <= cards.BLOCKS_MAX
