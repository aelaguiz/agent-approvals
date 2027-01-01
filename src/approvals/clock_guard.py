"""Deterministic guard against fabricated future clock timestamps on approval cards (C-101).

Pure, tenant-agnostic helper called from `cli.py` on `approvals submit` and `approvals revise`
so every agent gets immediate live-clock feedback when it estimates a same-day observation or
check clock time ahead of current time, while carving out explicit future schedules, deadlines,
ranges, other dates, and `--allow-future-time`.
"""
from __future__ import annotations

from datetime import date, datetime
import re
from zoneinfo import ZoneInfo

from . import config, store

DEFAULT_TZ = ZoneInfo("America/Chicago")

TZ_MAP = {
    "ct": ZoneInfo("America/Chicago"),
    "cst": ZoneInfo("America/Chicago"),
    "cdt": ZoneInfo("America/Chicago"),
    "central": ZoneInfo("America/Chicago"),
    "et": ZoneInfo("America/New_York"),
    "est": ZoneInfo("America/New_York"),
    "edt": ZoneInfo("America/New_York"),
    "eastern": ZoneInfo("America/New_York"),
    "mt": ZoneInfo("America/Denver"),
    "mst": ZoneInfo("America/Denver"),
    "mdt": ZoneInfo("America/Denver"),
    "mountain": ZoneInfo("America/Denver"),
    "pt": ZoneInfo("America/Los_Angeles"),
    "pst": ZoneInfo("America/Los_Angeles"),
    "pdt": ZoneInfo("America/Los_Angeles"),
    "pacific": ZoneInfo("America/Los_Angeles"),
    "utc": ZoneInfo("UTC"),
    "gmt": ZoneInfo("UTC"),
}

MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

FENCED_CODE_RE = re.compile(r"```.*?```", re.DOTALL)

CLOCK_RE = re.compile(
    r"(?<![:\d])\b(?P<hour>1[0-2]|0?[1-9]):(?P<minute>[0-5]\d)\s*(?P<ampm>[ap]\.?m\.?)"
    r"(?:\s*(?P<tz>CT|CST|CDT|Central|ET|EST|EDT|Eastern|MT|MST|MDT|Mountain|PT|PST|PDT|Pacific|UTC|GMT)\b)?",
    re.IGNORECASE,
)

ISO_DATE_RE = re.compile(r"\b(?P<y>20\d{2})-(?P<m>0?[1-9]|1[0-2])-(?P<d>0?[1-9]|[12]\d|3[01])\b")
MONTH_DAY_RE = re.compile(
    r"\b(?P<mon>Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|"
    r"Aug(?:ust)?|Sep(?:t|tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?\s+"
    r"(?P<day>3[01]|[12]\d|0?[1-9])(?:st|nd|rd|th)?\b",
    re.IGNORECASE,
)
REL_OTHER_DAY_RE = re.compile(r"\b(?:yesterday|tomorrow)\b", re.IGNORECASE)

RANGE_OR_NEG_PREFIX_RE = re.compile(
    r"(?:[-–—]\s*|\b(?:to|through|thru|not|instead\s+of|rather\s+than)\s+)$",
    re.IGNORECASE,
)

FUTURE_CUE_RE = re.compile(
    r"\b(?:"
    r"by|until|till|before|after|next|due|scheduled?|schedule|fires?|runs?|"
    r"wakes?|resumes?|starts?|opens?|closes?|ends?|expires?|recheck|re-?read|"
    r"check-?back|check\s+back|target|eta|window|repeat(?:s|ing)?|every|"
    r"from|through|thru|pending|waiting|wait|hold|holds?|slot|cut|cutoff|"
    r"deadline|alarm|timer|cron|cadence|will|won't|going\s+to|plan(?:s|ning)?\s+to|"
    r"expect(?:ed|s)?|should|shouldn't|may|might|back\s+at|again\s+at"
    r")\b",
    re.IGNORECASE,
)

TRAILING_SCHEDULE_RE = re.compile(
    r"^\s*(?:check-?back|wake|timer|deadline|cutoff|repeat|run|slot|window|scheduled|due|eta)\b",
    re.IGNORECASE,
)

_SKIP_KEYS = frozenset({
    "type", "id", "about", "part_of", "continues", "thread", "agent",
    "url", "href", "link", "image", "video", "file", "path", "pdf", "journey",
    "recipients", "corrections_seen", "primitive_check", "evidence", "meta_audit",
    "model_audit", "no_funnel_model", "design_run", "no_design_run", "deadline_hours", "reopen_kind", "test",
    "pick", "button", "buttons", "edit", "highlight_row", "place", "handle",
})


def _workspace_tz() -> ZoneInfo:
    try:
        tz_name = config.settings().get("timezone")
        if tz_name:
            return ZoneInfo(tz_name)
    except Exception:
        pass
    return DEFAULT_TZ


def _fmt_local(dt: datetime, tz: ZoneInfo) -> str:
    local = dt.astimezone(tz)
    hour = local.hour % 12 or 12
    ampm = "am" if local.hour < 12 else "pm"
    month = local.strftime("%b")
    tz_abbr = local.tzname() or str(tz)
    return f"{hour}:{local.minute:02d} {ampm} {tz_abbr}, {month} {local.day}"


def _clause_before(text: str, pos: int, max_chars: int = 80) -> str:
    start = max(0, pos - max_chars)
    chunk = text[start:pos]
    for sep in ("\n", ";", ". "):
        idx = chunk.rfind(sep)
        if idx != -1:
            chunk = chunk[idx + len(sep):]
    return chunk


def _clause_after(text: str, pos: int, max_chars: int = 35) -> str:
    chunk = text[pos:pos + max_chars]
    for sep in ("\n", ";", ". "):
        idx = chunk.find(sep)
        if idx != -1:
            chunk = chunk[:idx]
    return chunk


def _adjacent_date_relation(before: str, after: str, today: date) -> str:
    """Return 'other' if an explicit non-today date is adjacent, 'today' if today is named, else 'none'."""
    window = f"{before[-35:]} {after[:25]}"
    if REL_OTHER_DAY_RE.search(window):
        return "other"
    for m in ISO_DATE_RE.finditer(window):
        try:
            d = date(int(m.group("y")), int(m.group("m")), int(m.group("d")))
        except ValueError:
            continue
        return "today" if d == today else "other"
    for m in MONTH_DAY_RE.finditer(window):
        mon = MONTHS[m.group("mon").lower()]
        day = int(m.group("day"))
        return "today" if (mon == today.month and day == today.day) else "other"
    return "none"


def check_future_clock_time(
    words: str | None,
    *,
    now: datetime | None = None,
    default_tz: ZoneInfo | None = None,
    field: str | None = None,
    tolerance_minutes: int = 2,
    undated_max_ahead_minutes: int = 180,
) -> str | None:
    """Return a refusal message if `words` contains a same-day observation clock time ahead of live time."""
    if not words or not isinstance(words, str):
        return None
    base_tz = default_tz or _workspace_tz()
    live = (now or store.now()).astimezone(base_tz)
    cleaned = FENCED_CODE_RE.sub(" ", words)

    for match in CLOCK_RE.finditer(cleaned):
        hour = int(match.group("hour"))
        minute = int(match.group("minute"))
        ampm = match.group("ampm").lower().replace(".", "")
        tz_raw = match.group("tz")
        tz = TZ_MAP.get(tz_raw.lower(), base_tz) if tz_raw else base_tz

        hour24 = (hour % 12) + (12 if ampm == "pm" else 0)
        live_in_tz = live.astimezone(tz)

        before = _clause_before(cleaned, match.start())
        after = _clause_after(cleaned, match.end())

        date_rel = _adjacent_date_relation(before, after, live_in_tz.date())
        if date_rel == "other":
            continue

        candidate = datetime(
            live_in_tz.year, live_in_tz.month, live_in_tz.day,
            hour24, minute, tzinfo=tz,
        ).astimezone(base_tz)
        delta_minutes = (candidate - live).total_seconds() / 60.0
        if delta_minutes <= tolerance_minutes:
            continue
        if date_rel == "none" and delta_minutes > undated_max_ahead_minutes:
            continue

        if RANGE_OR_NEG_PREFIX_RE.search(before):
            continue
        if FUTURE_CUE_RE.search(before):
            continue
        if TRAILING_SCHEDULE_RE.search(after):
            continue

        ahead_min = int(round(delta_minutes))
        where = f" in {field}" if field else ""
        return (
            f'"{match.group(0).strip()}"{where} is {ahead_min} min ahead of live time ({_fmt_local(live, base_tz)}). '
            "Clock times in a card observation or check line must come from `date` read that minute, never estimated from memory. "
            'Replace it with the live time (or omit the clock time); if this is a real future schedule or deadline, '
            'phrase it with "by"/"until"/"next"/"due" or pass --allow-future-time.'
        )
    return None


def _iter_card_texts(obj, path: str = ""):
    """Yield (field_path, text) for human-readable prose fields in a card dict."""
    if isinstance(obj, str):
        if obj.strip():
            yield (path or "card", obj)
        return
    if isinstance(obj, dict):
        for key, val in obj.items():
            if key in _SKIP_KEYS or val is None:
                continue
            child = f"{path}.{key}" if path else key
            if key == "facts" and isinstance(val, list):
                for idx, pair in enumerate(val):
                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                        combined = f"{pair[0]}: {pair[1]}"
                        yield (f"{child}[{idx}]", combined)
                    else:
                        yield from _iter_card_texts(pair, f"{child}[{idx}]")
            elif key == "table" and isinstance(val, dict):
                cols = val.get("columns") or []
                for r_idx, row in enumerate(val.get("rows") or []):
                    if isinstance(row, (list, tuple)):
                        for c_idx, cell in enumerate(row):
                            if isinstance(cell, str) and cell.strip():
                                col_name = cols[c_idx] if c_idx < len(cols) else str(c_idx)
                                yield (f"{child}.rows[{r_idx}][{c_idx}]", f"{col_name}: {cell}")
            else:
                yield from _iter_card_texts(val, child)
        return
    if isinstance(obj, (list, tuple)):
        for idx, item in enumerate(obj):
            yield from _iter_card_texts(item, f"{path}[{idx}]")


def check_card_future_clock_times(
    card: dict,
    *,
    now: datetime | None = None,
    default_tz: ZoneInfo | None = None,
) -> list[str]:
    """Return refusal messages for any fabricated future clock stamps found in `card`."""
    if not isinstance(card, dict):
        return []
    errs: list[str] = []
    for field, text in _iter_card_texts(card):
        err = check_future_clock_time(text, now=now, default_tz=default_tz, field=field)
        if err:
            errs.append(err)
    return errs
