"""Submission warning for approval cards unlinked to any Pod Base goal or leadership ask (PL-46 / CJ-1906).

When a card either omits `about` / `part_of` or points at a Pod Base record whose `pd open` header prints
"Missing: what it is for." (`line.top = None`), submit prints a warning and posts the card. A 1-line rationale in
`--unlinked-reason` (or top-level `"unlinked_reason"` in card JSON) is kept with the card. Incidents (`INC-*`),
goals (`G-*`), people (`PER-*`), and corrections (`C-*`) get no warning, and neither does a Pod Base outage.
"""
from __future__ import annotations

import re
import shutil
import subprocess

RECORD_ID = re.compile(r"\b([A-Z]+-[0-9]+)\b")
# This checks filing only, never permission.
TOP_OR_ESCALATION_PREFIXES = frozenset({"G", "INC", "PER", "C"})
MISSING_FOR_MARKER = "Missing: what it is for."


def _extract_record_id(value) -> str | None:
    if not isinstance(value, str):
        return None
    m = RECORD_ID.search(value.strip())
    return m.group(1) if m else None


def _prefix(record_id: str) -> str:
    return record_id.split("-", 1)[0]


def _query_thing_missing_for(record_id: str) -> bool | None:
    """Best-effort live `pd open <id>` check for `Missing: what it is for.` (`line.top = None`).

    Returns True when the record explicitly lacks a goal/ask chain, False when linked or off-line,
    and None when `pd` is unavailable or fails.
    """
    if not record_id or not shutil.which("pd"):
        return None
    try:
        proc = subprocess.run(
            ["pd", "open", record_id],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout:
        return None
    # The `For:` / `Missing: what it is for.` line always appears in the top header block.
    header_lines = proc.stdout.splitlines()[:15]
    return any(line.strip() == MISSING_FOR_MARKER for line in header_lines)


def check_card_goal_link(
    card: dict,
    *,
    unlinked_reason: str | None = None,
    query_missing_for=None,
) -> str | None:
    """The warning for a card with no Pod Base goal or leadership ask behind it, or None."""
    target_id = _extract_record_id(card.get("about")) or _extract_record_id(card.get("part_of"))
    if target_id and (_prefix(target_id) in TOP_OR_ESCALATION_PREFIXES
                      or not (query_missing_for or _query_thing_missing_for)(target_id)):
        return None
    gap = f"{target_id} has no linked goal or leadership ask" if target_id else "no Pod Base `about` record"
    reason = str(unlinked_reason or card.get("unlinked_reason") or "").strip()
    if reason:
        return f"Unlinked card rationale noted ({gap}): {reason}"
    fix = (f"Link it with `pd change {target_id} for <goal-or-parent-id> -`" if target_id
           else 'Set `"about"` to the record it decides')
    return f'Warning: {gap}. {fix}, or say why it matters with `--unlinked-reason "<why>"`.'
