"""Deterministic submission guard for approval cards unlinked to any Pod Base goal or leadership ask (PL-46 / CJ-1906).

When a card either omits `about` / `part_of` or points at a Pod Base record whose `pd open` header prints
"Missing: what it is for." (`line.top = None`), require a 1-line commercial, loss, or obligation rationale via
`--unlinked-reason` (or top-level `"unlinked_reason"` in card JSON). Real P0 incidents (`INC-*`),
goals (`G-*`), people (`PER-*`), and corrections (`C-*`) pass without friction, and Pod Base
outages fail open so urgent escalations are never blocked.
"""
from __future__ import annotations

import re
import shutil
import subprocess

RECORD_ID = re.compile(r"\b([A-Z]+-[0-9]+)\b")
# Older cards can still name a legacy top-level ask. This checks filing only, never permission.
TOP_OR_ESCALATION_PREFIXES = frozenset({"D", "G", "INC", "PER", "C"})
MISSING_FOR_MARKER = "Missing: what it is for."
MIN_RATIONALE_CHARS = 10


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
    and None when `pd` is unavailable or fails (fail-open so outages never block urgent cards).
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
) -> tuple[list[str], list[str]]:
    """Return `(errors, warnings)` for a card's Pod Base goal/leadership-ask link."""
    reason = str(unlinked_reason or card.get("unlinked_reason") or "").strip()
    target_id = _extract_record_id(card.get("about")) or _extract_record_id(card.get("part_of"))

    if not target_id:
        if len(reason) >= MIN_RATIONALE_CHARS:
            return [], [f"Unlinked card rationale noted (no Pod Base `about` record): {reason}"]
        return [
            "Card has no Pod Base `about` record linking it to a revenue goal or leadership ask. "
            'Set `"about": "<G-…|B-…|F-…|ST-…>"` on the card, or—for a genuine active loss, '
            "legal/processor obligation, or P0 escalation with no goal yet—pass "
            f'`--unlinked-reason "<1-line commercial or loss rationale>"` (at least {MIN_RATIONALE_CHARS} chars).'
        ], []

    if _prefix(target_id) in TOP_OR_ESCALATION_PREFIXES:
        return [], []

    checker = query_missing_for or _query_thing_missing_for
    missing = checker(target_id)
    if missing is True:
        if len(reason) >= MIN_RATIONALE_CHARS:
            return [], [f"Unlinked card rationale noted ({target_id} has no linked goal or leadership ask): {reason}"]
        return [
            f"`{target_id}` has no linked revenue goal or leadership ask in Pod Base "
            f"(`{MISSING_FOR_MARKER}`). Link it first (`pd change {target_id} for <goal-or-parent-id> -`), "
            "or—for a genuine active loss, legal/processor obligation, or P0 escalation—pass "
            f'`--unlinked-reason "<1-line commercial or loss rationale>"` (at least {MIN_RATIONALE_CHARS} chars).'
        ], []

    return [], []
