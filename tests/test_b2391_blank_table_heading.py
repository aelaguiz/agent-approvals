"""Regression test for B-2391: a table with a blank corner heading reaches Slack with no empty cell."""

from approvals import cards


def test_blank_table_heading_is_posted_as_a_dash():
    card = {
        "type": next(iter(cards.TYPES)),
        "title": "Move the reminder",
        "decides": "Move the reminder to the evening",
        "why": "Fewer players miss it.",
        "facts": [("Audience", "Everyone with reminders on")],
        "table": {"columns": ["", "Today", "Proposed"], "rows": [["Time", "9 am", "7 pm"]]},
    }
    rec = {"id": "AP-7088", "agent": "feature-designer-13", "deadline": "2026-12-19T18:00:00+00:00",
           "versions": [{"n": 1, "card": card, "at": "2026-12-18T13:10:22+00:00"}]}

    rows = next(b for b in cards.card_blocks(rec, 1) if b["type"] == "table")["rows"]

    assert [[c["text"] for c in r] for r in rows] == [["–", "Today", "Proposed"], ["Time", "9 am", "7 pm"]]
