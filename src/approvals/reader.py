"""A fresh reader for an approval card, before it is posted."""
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import cards, config, journey
from .launch_evidence import run_direct

def lines(v, pad="  "):
    if isinstance(v, list): return "\n".join(pad + "- " + str(x) for x in v)
    return str(v)

def _media_note(item):
    has_img, has_vid = bool(item.get("image")), bool(item.get("video"))
    if has_img and has_vid:
        return " (with picture and video)"
    if has_vid:
        return " (with video)"
    if has_img:
        return " (with picture)"
    return ""


def _meta_audit_lines(audit):
    out = [
        f"THESIS: {audit.get('thesis')}",
        f"RULE: {audit.get('rule')}",
        "AUDIT TILES:",
    ]
    for tile in audit.get("tiles") or []:
        tag = f" [{tile['tag']}]" if tile.get("tag") else ""
        out.append(f"  {tile.get('k')}{tag}: {tile.get('v')}\n    {tile.get('sub')}\n    {tile.get('why')}")
    out.append("ADS INCLUDED:")
    for ad in audit.get("ads_included") or []:
        out.append(f"  {ad.get('status')} · {ad.get('name')} · {ad.get('ad_set')} · {ad.get('format')}\n"
                   f"    {ad.get('why_included')}")
        if ad.get("copy"):
            out.append(f"    COPY: {ad['copy']}")
        if ad.get("metrics"):
            out.append(f"    METRICS: {ad['metrics']}")
        if media := cards.meta_ad_media(ad):
            out.append("    MEDIA: " + ", ".join(Path(path).name for path in media))
    if table := audit.get("table"):
        caption = f" · {table['caption']}" if table.get("caption") else ""
        out.append(f"PROOF TABLE{caption}\n  " + " | ".join(table.get("columns") or []))
        for i, row in enumerate(table.get("rows") or []):
            mark = "  [highlight] " if i == table.get("highlight_row") else "  "
            out.append(mark + " | ".join(str(cell) for cell in row))
    return out


def card_text(c):
    L = [f"[{c.get('type', '')} card]", f"TITLE: {c.get('title')}"]
    if c.get("part_of"): L.append(f"PART OF: {c['part_of']}")
    if c.get("continues"): L.append(f"CONTINUES: {c['continues']}")
    L.append(cards.stands_line(c.get("stands")))
    if c.get("thread"): L.append("(opens with his own Slack message that it answers)")
    if c.get("changes"): L.append(f"WHAT CHANGED IN THIS VERSION: {c['changes']}")
    L.append(f"A YES COVERS: {lines(c.get('approves'))}")
    L.append(f"A YES DOES NOT COVER: {lines(c.get('does_not_approve'))}")
    audit = c.get("meta_audit")
    if isinstance(audit, dict):
        L.append(f"META ACTION: {audit.get('action')} · {audit.get('money_badge')}\n  {audit.get('scope_crumb')}")
    for q in c.get("quotes") or []:
        L.append(f"SHOWN WORD FOR WORD ({q.get('label') or q.get('who') or ''}):\n{q.get('text')}" + (f"\n  (note: {q['note']})" if q.get("note") else ""))
    t = c.get("table")
    if t:
        L.append("TABLE: " + " | ".join(str(x) for x in t.get("columns", [])))
        for r in t.get("rows", []): L.append("  " + " | ".join(str(x) for x in r))
    for s in c.get("sections") or []:
        section_lines = []
        for line in s.get("lines") or []:
            if isinstance(line, dict):
                section_lines.append(line["text"] + (f" · {line['tag']}" if line.get("tag") else ""))
            elif isinstance(line, list):
                section_lines.append(f"{line[0]}: {line[1]}")
            else:
                section_lines.append(line)
        L.append(f"SECTION {s.get('title')}:\n" + lines(section_lines))
    if options := c.get("options"):
        L.append("OPTIONS:")
        for o in options:
            L.append(f"CHOICE BUTTON: {o.get('name')}" + (" (the writer's pick)" if o.get("name") == c.get("pick") else "")
                     + _media_note(o)
                     + (f"\n  (what it does: {o['title']})" if o.get("title") else ""))
    if items := c.get("items"):
        L.append("ITEMS:")
        for i, item in enumerate(items, 1):
            L.append(f"  {i}. {cards.item_name(item)}" + (f" · {item[1]}" if not isinstance(item, str) else ""))
    for j, p in enumerate(c.get("parts") or [], 1):
        L.append(f"ROW {j}: {p.get('title')}" + (f" ({p['note']})" if p.get("note") else "") + _media_note(p))
        for q in p.get("quotes") or []:
            L.append(f"    SHOWN WORD FOR WORD ({q.get('label') or q.get('who') or ''}):\n{q.get('text')}" + (f"\n      (note: {q['note']})" if q.get("note") else ""))
        for f in p.get("facts") or []: L.append(f"    {f[0]}: {lines(f[1], '      ')}" if isinstance(f, (list, tuple)) and len(f) >= 2 else "    " + str(f))
        for o in p.get("options") or []:
            L.append(f"    CHOICE BUTTON: {o.get('name')}" + (" (the writer's pick)" if o.get("name") == p.get("pick") else "")
                     + (f" ({o['title']})" if o.get("title") else ""))
    if c.get("why"): L.append(f"WHY: {c['why']}")
    if c.get("answers"): L.append(f"ANSWERS: {c['answers']}")
    if isinstance(audit, dict):
        L.extend(_meta_audit_lines(audit))
    for f in c.get("facts") or []:
        if isinstance(f, (list, tuple)) and len(f) >= 2: L.append(f"{f[0]}: {lines(f[1])}")
        else: L.append(str(f))
    for entry in journey.entries(c):
        L.append(f"JOURNEY ({entry['who']})")
        for i, row in enumerate(entry.get("steps") or entry["places"], 1):
            L.append(f"  {row['name']}" if "places" in entry else f"  Step {i}")
            for side in journey.SIDES:
                if side not in row:
                    continue
                cell = row[side]
                if cell == "same":
                    words = "same"
                elif "ends" in cell:
                    words = cell["ends"]
                else:
                    words = f"{cell['label']} · {cell['source']}"
                L.append(f"    {entry.get(side, journey.PATH_NAMES[side])}: {words}")
            if tap := row.get("then"):
                if isinstance(tap, dict):
                    for side in journey.SIDES:
                        L.append(f"    Then ({entry.get(side, journey.PATH_NAMES[side])}): {tap[side]}")
                else:
                    L.append(f"    Then: {tap}")
    for g in c.get("gallery") or []:
        label = g.get("label") or g.get("caption") or ""
        kind = "PICTURE + VIDEO" if g.get("image") and g.get("video") else "VIDEO" if g.get("video") else "PICTURE"
        L.append(f"{kind}: {label}")
    if c.get("image"): L.append("PICTURE (one image)")
    if c.get("video"): L.append("VIDEO (plays on the card)")
    if c.get("if_no_answer"): L.append(f"IF NO ANSWER: {c['if_no_answer']}")
    for k in ("yes_label", "no_label"):
        if c.get(k): L.append(f"BUTTON: {c[k]}")
    return "\n".join(L)


# Mirrors the single prose home in skills/approvals/references/writing-a-card.md
# ("How the approver reads, and how to write for it").
ASK_TEXT = """Read the card once, top to bottom, as him. Then print exactly this, and nothing else:

HE WOULD STOP AT:
1. "<the exact words from the card>": <what he can't tell from the card>
(one numbered line for every place he would have to stop and work something out, in the order he meets them; use "(missing from the card)": <what is missing> when the card omits plain-English background, user/product/team stakes, or a genuine downside or consequential alternative on a non-trivial proposal; the single word "nowhere" if there is none)
WHAT HE'D THINK YOU ARE ASKING: <one sentence in words he would use, or "can't tell">
WHAT HE'D THINK A YES MAKES HAPPEN: <one sentence, or "can't tell">
SHOULD THIS CARD EXIST YET: <yes, or "no: " and why, judged only from the sender's claim: "yes" when the owner needs Amir's blocking decision or feedback (including while he is still shaping a feature or design, I-218); "no" only if another open card already asks him the same call; a third party is bypassing the agent he is actively shaping the whole with; the card asks him to log into, unlock or switch the user or account of one of our machines, or to send or type a machine's password or key, whatever it says about who else holds it (a sign-in code only his phone receives, or an agreement only the account holder can accept, stays "yes" once the card names the routes the team tried); it asks him again about something he already said yes to, only to take in a change that came after his yes (a newer picture, a later launch, a fact that moved), when what he approved can still go as he saw it or the change can wait for the next one; it asks a call the card itself shows is the sender's own (nothing users or customers meet changes, no money he hasn't set, nothing that can't be undone, no standing rule of his, no words of his to anyone outside); or it says it is one of several cards on one thing he judges once (one newsletter, one gallery), unless he asked to see each on its own card. "can't tell" above means the card isn't ready, never a "no">

A stop is: a name or phrase the writer made up, or that only makes sense inside the writer's work; an approval, decision, card number or earlier message he is expected to remember, with no statement of what it was; a sentence where he can't tell who does what, or what is true now; a button whose words don't say what tapping it makes happen, or a choice called by a key (A, B, 2) instead of what it does; a plain-word stand-in where the real engineering or poker term would tell him more; a card that omits plain-English background (what exists today and why this came up), omits why it matters to users, the product, or the team, or skips a genuine downside or consequential alternative on a non-trivial proposal (do not stop for a missing tradeoff on an obvious zero-downside repair, and never ask for a second option button on a plain Approve/No proposal); a title and WHY that, read alone, leave him asking "Which one?", "What happened?" or "Why would I pick that?" (stop at the words where the missing fact belongs). Stop if the card credits him for a cited approval his deputy or a teammate gave, leaves that approval unattributed, or credits the deputy or a teammate for a cited approval he gave. Small roughness he would read past is not a stop. Don't suggest rewrites.

Stop at a condition presented as already required that materially delays the result, narrows it, or adds work when the card gives no applicable decision, real dependency, or concrete failure the condition protects against. Ask what would go wrong if the whole result were delivered another way. A routine copy correction held for another review solely because earlier fixes got one needs correcting. An independent migration check that protects saved progress makes sense, as does a hold the approver actually placed. If the condition is itself a choice he is being asked to make, judge the choice and its cost. A clear reason already on the card is enough. Use HE WOULD STOP AT for unsupported conditions and the existing SHOULD THIS CARD EXIST YET criteria for whether the card belongs here."""

PRIMITIVE_CHECK_TYPES = ("content", "experiment", "feature", "page", "player_message", "price")

PRIMITIVE_CHECK_FIELDS = (
    ("q1_base_today", "What live base or upstream approval exists today (and what you opened that proves it)"),
    ("q2_missing_primitive", "Any unshipped/unapproved Step-1 primitive, upstream design, or foundation this depends on"),
    ("q3_retiring_or_replaced", "Any existing surface, flow, or asset this retires, replaces, or overlaps"),
    ("q4_first_step_without_this_card", "What the first concrete step is if this card waits (or why nothing upstream can move first)"),
)
PRIMITIVE_CHECK_MIN_LEN = 20
_PRIMITIVE_STUB_RE = re.compile(
    r"^(?:n/?a|none|nothing|nil|null|nope|no|yes|ok|okay|fine|good|done|pass|passed|checked|verified|"
    r"tbd|todo|same|see\s+(?:above|card|below|attached)|already\s+(?:done|live|checked)|no\s+issues?|"
    r"not\s+applicable|[-._—–\s]+)$",
    re.IGNORECASE,
)


def validate_primitive_check(card):
    """Validate the non-card-facing primitive_check object (ST-15828 / I-291 / RUN-5043).
    Returns a list of error strings (empty when all 4 answers are concrete and non-stub)."""
    pc = card.get("primitive_check")
    if not isinstance(pc, dict):
        return [
            "missing `primitive_check` object with 4 written answers: "
            + ", ".join(k for k, _ in PRIMITIVE_CHECK_FIELDS)
        ]
    errors = []
    for key, _ in PRIMITIVE_CHECK_FIELDS:
        raw = pc.get(key)
        if not isinstance(raw, str):
            errors.append(f"primitive_check.{key}: missing string answer")
            continue
        val = " ".join(raw.strip().split())
        if not val:
            errors.append(f"primitive_check.{key}: empty answer")
        elif _PRIMITIVE_STUB_RE.match(val):
            errors.append(f"primitive_check.{key}: placeholder/stub answer ({val!r}) is not allowed")
        elif len(val) < PRIMITIVE_CHECK_MIN_LEN:
            errors.append(
                f"primitive_check.{key}: too short ({len(val)} chars; write at least {PRIMITIVE_CHECK_MIN_LEN} chars with concrete specifics)"
            )
    return errors


_PRIMITIVE_AUDIT_PROMPT = (
    "\n\nINTERNAL MAKER PRIMITIVE CHECK AUDIT (not shown on the approver's card): "
    "Below the card is the maker's written `<maker_primitive_check>` answering Q1–Q4. "
    "Audit those 4 answers alongside the card. If any answer dodges or hand-waves an unshipped/unapproved Step-1 "
    "upstream primitive or feature, a retiring/replaced surface, or a missing/open upstream design or art approval "
    "(without proof the upstream base is already approved and live), flag it in `SHOULD THIS CARD EXIST YET: no: ...` "
    "naming the specific upstream base or retiring surface that must move first. "
    "Where all that's missing is his answer on another open card, judge by what a yes to this one would start today. It's a no when nothing could start until he has answered the other, when a no there would end this one even though some work could start, or when that answer decides what he'd be saying yes to here, however plainly the card says so. "
    "If a part of it would stand whatever he answers, the no names the part that can go up by itself. "
    "It isn't a no when its own last day would pass first, when he has to choose between it and the other one, or when the two only share a subject or the same people. "
    "A push or a post for something people don't have yet is still a no, and so is a fallback that will probably never be wanted."
)

FEATURE_PREFLIGHT_PROMPT = (
    "\n\nFEATURE CARD CHECK (I-1397): This is a `feature` card (feature deck, design direction, or build go-ahead). "
    "Check from its words: "
    "(1) a real problem for a player or user, with what shows it, not an invented mechanic; "
    "(2) honest stakes and downsides, and what a yes covers and does not cover; "
    "(3) if a yes starts building software or changing a host, the card names its `PL-…` plan and its `RQ-…` requirements. "
    "How it looks, and whether it is the right design, is judged before the card by someone who can open the pictures, so leave that alone. "
    "Do NOT block clean v1 work: settled premises already decided by the approver, pure design-direction picks "
    "without premature build plans, or a fix to a screen people already have (a cut-off word, a control put back), "
    "or a piece the card says the approver has already seen drawn. "
    "Something new on one screen isn't that fix: if its yes starts a build and the card links no design deck, say so in one line."
)


def _linked_records_block(card):
    """The plans and requirements a feature card names, so the reader can see when a build ask names none."""
    blob = card_text(card) + " " + str(card.get("evidence") or "") + " " + str(card.get("about") or "")
    linked_ids = sorted(set(re.findall(r"\b(?:PL|RQ)-\d+\b", blob)))
    return ("<linked_records>\nLINKED PLAN/REQUIREMENTS: " + (", ".join(linked_ids) if linked_ids else "none named on card")
            + "\n</linked_records>\n\n")


GOOGLE_SHEET_URL_RE = re.compile(r"https://docs\.google\.com/spreadsheets/d/[A-Za-z0-9_-]{10,}")
_EXPERIMENT_STOP_RE = re.compile(
    r"\b(?:stop|end|ending|kill|conclude|wind\s+down|shut\s+down|turn\s+off|pause|roll\s+out\s+(?:the\s+)?winner|"
    r"ship\s+(?:the\s+)?winner|ship\s+to\s+(?:100%|everyone)|graduate|readout\s+call|close\s+(?:the\s+)?(?:test|experiment|split))\b",
    re.IGNORECASE,
)
_EXPERIMENT_START_RE = re.compile(
    r"\b(?:start|launch|open\s+(?:a\s+)?(?:new\s+)?(?:test|experiment|split)|run\s+(?:a\s+)?(?:new\s+)?(?:test|experiment|split)|"
    r"build\s+and\s+test|new\s+(?:test|experiment|split)|50/50\s+(?:test|split|experiment))\b",
    re.IGNORECASE,
)
_MATH_AUDIT_SIGNAL_RE = re.compile(
    r"\b(?:independent\s+math\s+audit|math\s+audit(?:ed|or|\s+stamp|\s+pass|\s*:)?|"
    r"independently\s+audited|audited\s+by\s+[a-z0-9_.-]+|audit\s+stamp|audit\s+pass)\b",
    re.IGNORECASE,
)
EXPERIMENT_NO_MODEL_MIN_LEN = 15


def needs_math_audit():
    """Cratejoy's split procedure asks for a math audit stamp. Poker Skill's takes a second agent's own number instead
    (PROC-1354), and a card that says nobody has checked the number still goes up."""
    try:
        return config.settings().get("id_prefix") == "CJ"
    except config.ConfigError:
        return False


EXPERIMENT_SECOND_AGENT_PROMPT = (
    "\n\nEXPERIMENT MODEL AND SECOND AGENT (PROC-191, PROC-1354): "
    "This is an `experiment` card. Inspect `<experiment_model_check>` alongside the card. "
    "A new experiment-start, build-and-test, or funnel/monetization/product split proposal attaches a live Google Sheet URL "
    "(`https://docs.google.com/spreadsheets/d/...`) with canonical inputs and formula-driven target + top-line company "
    "metrics + break-even sensitivity. If the sheet is missing, flag `SHOULD THIS CARD EXIST YET: no: ...` naming it. "
    "It also says in a line that a second agent worked the number out without hearing the owner's, or that nobody has "
    "checked it. If it says neither, list that under `HE WOULD STOP AT` and nothing more: it never holds the card. "
    "HOLD EDGE: do NOT block experiment stops, endings, rollouts of a finished read, direct-ship fixes, "
    "or pure backend/infra/crash-guard splits making no funnel-lift claim."
)

EXPERIMENT_MODEL_AUDIT_PROMPT = (
    "\n\nEXPERIMENT BOTTOMS-UP MODEL & INDEPENDENT MATH AUDIT CHECK (I-1432 / PROC-71 Step 2): "
    "This is an `experiment` card. Inspect `<experiment_model_check>` alongside the card: "
    "for any new experiment-start, build-and-test, or funnel/monetization/product split proposal, verify BOTH "
    "(1) an attached live Google Sheet URL (`https://docs.google.com/spreadsheets/d/...`) with canonical inputs and "
    "formula-driven target + top-line company metrics + break-even sensitivity, AND "
    "(2) an independent math auditor PASS stamp from a non-proposing analyst/quant. "
    "If either is missing or the expected lift is top-lined in prose without the audited sheet, flag "
    "`SHOULD THIS CARD EXIST YET: no: ...` naming the missing sheet or math audit. "
    "HOLD EDGE: do NOT block experiment stops, endings, rollouts of a finished read, direct-ship fixes, "
    "or pure backend/infra/crash-guard splits making no funnel-lift claim."
)


def _flatten_strings(obj):
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        out = []
        for v in obj.values():
            out.extend(_flatten_strings(v))
        return out
    if isinstance(obj, (list, tuple)):
        out = []
        for v in obj:
            out.extend(_flatten_strings(v))
        return out
    return []


def is_experiment_stop_or_ending(card):
    """True when an experiment card clearly stops, ends, pauses, or ships the winner of an existing test."""
    if not isinstance(card, dict):
        return False
    headline = f"{card.get('title') or ''} {card.get('approves') or ''}".strip()
    if not headline:
        return False
    if _EXPERIMENT_STOP_RE.search(headline) and not _EXPERIMENT_START_RE.search(headline):
        return True
    return False


def _norm_seat_token(value):
    return re.sub(r"[^a-z0-9]+", "-", (value or "").strip().lower()).strip("-")


def extract_experiment_model_evidence(card):
    """Extract live Google Sheet URLs, independent math audit signals, and self-audit checks from an experiment card."""
    blobs = [card_text(card)]
    for key in ("evidence", "model_sheet", "model_audit", "facts", "why", "approves", "options", "parts"):
        if key in card and card[key] is not None:
            blobs.extend(_flatten_strings(card[key]))
    full_text = "\n".join(blobs)
    sheet_urls = sorted(set(GOOGLE_SHEET_URL_RE.findall(full_text)))
    audit_lines = []
    for line in full_text.splitlines():
        s = line.strip()
        if s and _MATH_AUDIT_SIGNAL_RE.search(s):
            if s not in audit_lines:
                audit_lines.append(s)

    self_audit_error = None
    ma = card.get("model_audit")
    proposer_tokens = {
        tok for tok in (
            _norm_seat_token(card.get("agent")),
            _norm_seat_token((card.get("agent") or "").split("·")[-1]),
        )
        if tok
    }
    if isinstance(ma, dict):
        auditor = (ma.get("auditor") or ma.get("by") or "").strip()
        status = (ma.get("status") or ma.get("result") or "").strip()
        if auditor:
            audit_lines.append(f"model_audit: {auditor} ({status or 'PASS'})")
            if proposer_tokens and _norm_seat_token(auditor) in proposer_tokens:
                self_audit_error = (
                    f"independent math auditor ({auditor!r}) must not be the proposing seat ({card.get('agent')!r})"
                )
    elif isinstance(ma, str) and ma.strip():
        audit_lines.append(f"model_audit: {ma.strip()}")
        if proposer_tokens and _norm_seat_token(ma) in proposer_tokens:
            self_audit_error = (
                f"independent math auditor ({ma.strip()!r}) must not be the proposing seat ({card.get('agent')!r})"
            )

    return {
        "sheet_urls": sheet_urls,
        "audit_lines": audit_lines,
        "self_audit_error": self_audit_error,
    }


def validate_experiment_model(card, *, no_funnel_model=None):
    """Validate that an experiment-start card attaches a live Google Sheet URL and, at Cratejoy, a math audit receipt
    (I-1432 / RQ-1867:R2), while passing stops/endings and concrete --no-funnel-model HOLD exemptions (RQ-1867:R5)."""
    if not isinstance(card, dict) or card.get("type") != "experiment":
        return []
    exempt = no_funnel_model if no_funnel_model is not None else card.get("no_funnel_model")
    if exempt is not None:
        val = " ".join(str(exempt).strip().split())
        if not val or _PRIMITIVE_STUB_RE.match(val) or len(val) < EXPERIMENT_NO_MODEL_MIN_LEN:
            return [
                f"no_funnel_model: placeholder or too-short reason ({val!r}); write a concrete reason "
                f"(>={EXPERIMENT_NO_MODEL_MIN_LEN} chars, e.g. experiment stop/ending or pure-infra crash-guard split)"
            ]
        return []
    if is_experiment_stop_or_ending(card):
        return []
    ev = extract_experiment_model_evidence(card)
    errors = []
    if not ev["sheet_urls"]:
        errors.append(
            "missing live Google Sheet URL (https://docs.google.com/spreadsheets/d/...) for the 2-tab "
            "canonical formula-driven bottoms-up experiment model"
        )
    if not needs_math_audit():
        return errors
    if ev["self_audit_error"]:
        errors.append(ev["self_audit_error"])
    elif not ev["audit_lines"]:
        errors.append(
            "missing independent math audit receipt (name the non-proposing analyst/quant and PASS stamp "
            "in facts/Checked or `model_audit`)"
        )
    return errors


def _experiment_model_block(card):
    ev = extract_experiment_model_evidence(card)
    lines_out = [
        "MODEL SHEET URL: " + (", ".join(ev["sheet_urls"]) if ev["sheet_urls"] else "none attached on card.json"),
    ]
    if needs_math_audit():
        lines_out.append("INDEPENDENT MATH AUDIT: "
                         + (ev["audit_lines"][0] if ev["audit_lines"] else "not detected on card.json"))
        if ev["self_audit_error"]:
            lines_out.append("SELF-AUDIT WARNING: " + ev["self_audit_error"])
    if card.get("no_funnel_model"):
        lines_out.append(f"EXEMPT / HOLD SIGNAL: no_funnel_model={card['no_funnel_model']!r}")
    elif is_experiment_stop_or_ending(card):
        lines_out.append("EXEMPT / HOLD SIGNAL: experiment stop/ending/rollout detected (no funnel sheet required)")
    else:
        lines_out.append("EXEMPT / HOLD SIGNAL: none (treated as experiment-start/split proposal)")
    return "<experiment_model_check>\n" + "\n".join(lines_out) + "\n</experiment_model_check>\n\n"

_PRIMITIVE_QUESTIONS_BODY = """1. Name every new thing this would give users or change for them — and any internal or founder-built foundation, upstream feature, or upstream design/art/policy approval it builds on — as nouns, counting what it makes along the way.
2. For each one: for something users meet (including any feature a message, push, or follow-on card promotes), do the users it is for have it live today, working, where they meet it? For an upstream design, art, or policy gate — or an internal or founder-built engine, model, or tool — has the founder's own yes on that upstream piece already landed (with no open redraw or rework order on it) and does it already exist and work today? Say what you opened that shows it, or say that you have not looked.
3. Of the ones not live for those users yet, still waiting on the founder's yes or an open redraw/rework order, or internal foundations not working yet: is there one the others act on, sit inside, belong to, promote, or build on? Count it missing only once you have checked it where it lives (including open upstream cards and threads — never taking a planning card's concept yes or a teammate's pre-built card as proof that the upstream art or feature is approved or live); if you can't check from here, say where you would check, and make the check the first step. If it is missing, hold the downstream card or piece and move the missing base first: built plainly as itself even with little happening in it at first (and the rest after it, each as its own piece); handed to its owner when it isn't yours to build, as the piece your work waits on, and kept moving for as long as your result stands on it (putting your hands on independent work while it is in flight); or waiting on the founder's yes or build when it is theirs — never sending a preemptive push/message card for an unshipped feature or a downstream build card ahead of unapproved upstream art or an open redraw order unless the founder explicitly asked to see it early; a shortcut, temporary stand-in, or parallel copy built so a proof needn't wait for the real thing (including work the founder is building himself) is not that piece. When the one building it is the founder himself, leave him to build it: the piece waits on his work, comes back once it works, and its plan can still be drawn with him. If every upstream approval and base this stands on is already approved and live for those users — and any internal foundation it builds on is working — say so, and it goes up with no stall. Where all that's missing is his answer on another open card, ask what would start if he said yes to this one now. If nothing could until he's answered the other, or a no there would end this one even though some work could start, or that answer decides what he'd be saying yes to here, as when this is drawn in one of two looks he's still choosing between, finish this and have it wait on that card. It goes up the hour he answers, changed for what he decided. Nine cards once went up in a night with something else still to be settled first. Two of them, a sign-up page and a change to what a coach says, said plainly that a no to another open card would stop them. He had all nine taken down. A part that would stand whatever he answers goes up now. So does the whole card when its own last day would pass first, or when he has to choose between it and the other one, saying plainly what the other card asks and what a no there means for this one. A card that only shares a subject or the same people with an open card waits for nothing, and a store review alone holds no card that asks for a build. A push or a post still waits until people have what it promotes, and a fallback that will probably never be wanted, like one for a test that's still winning, waits until it is.
4. Does this change anything for anyone it isn't for? If so, is there a way to do what it is for that leaves them alone?"""

GUIDE_PRIMITIVE_QUESTIONS = (
    "Before writing this card, answer these four questions in writing, opening whatever you need, and shape the card from what you find:\n\n"
    + _PRIMITIVE_QUESTIONS_BODY
)

PRIMITIVE_QUESTIONS = (
    "Before this card goes up, answer these four questions in writing, opening whatever you need, and revise the draft if any answer changes it:\n\n"
    + _PRIMITIVE_QUESTIONS_BODY
)

def brief(card, settings, cited=None):
    name = settings["approver_name"]
    text = (f"You are reading one approval card exactly as its approver, {name}, will: once, cold, on a phone, "
            "between other work. You have none of the context of the agent that wrote it, on purpose. "
            "Use no tools; answer only from what is below.\n\n")
    if settings.get("reader_rules") is not None:
        path, sep, heading = settings["reader_rules"].partition("#")
        path = Path(path).expanduser()
        try:
            rules = path.read_text()
        except OSError as e:
            raise ValueError(f"reader rules {path}: {e}") from e
        if sep:
            lines = rules.splitlines(keepends=True)
            for i, line in enumerate(lines):
                match = re.match(r"^(#{1,6})[ \t]+(.+?)[ \t]*#*[ \t]*$", line.rstrip("\r\n"))
                if match and match.group(2).strip() == heading:
                    level = len(match.group(1))
                    end = i + 1
                    while end < len(lines):
                        next_heading = re.match(r"^(#{1,6})[ \t]+", lines[end])
                        if next_heading and len(next_heading.group(1)) <= level:
                            break
                        end += 1
                    rules = "".join(lines[i:end])
                    break
            else:
                raise ValueError(f"reader rules {path}: heading {heading!r} not found")
        text += f"Who he is and how he reads, in his own instructions to his agents:\n\n<how_he_reads>\n{rules.rstrip()}\n</how_he_reads>\n\n"
    if settings.get("reader_knows") is not None:
        text += f"What he already knows, so never count it: {settings['reader_knows']} "
    text += ("He does not know anything that happened inside the writer's work, and he does not remember approval cards by their numbers.\n\n"
             "The card may show pictures or a video; you can't see them, so never count a missing picture against it.\n\n")
    if cited:
        cited_lines = "\n".join(f"- {c['id']} ({c['status']} · {c['decision']['text']}): {c['title']}" for c in cited)
        text += f"<cited_cards>\n{cited_lines}\n</cited_cards>\n\n"
    out = text + f"<card>\n{card_text(card)}\n</card>\n\n"
    suffix = ASK_TEXT
    pc = card.get("primitive_check")
    if isinstance(pc, dict):
        pc_lines = [f"{k}: {pc.get(k, '')}" for k, _ in PRIMITIVE_CHECK_FIELDS if k in pc]
        if pc_lines:
            out += "<maker_primitive_check>\n" + "\n".join(pc_lines) + "\n</maker_primitive_check>\n\n"
            suffix += _PRIMITIVE_AUDIT_PROMPT
    if card.get("type") == "feature":
        out += _linked_records_block(card)
        suffix += FEATURE_PREFLIGHT_PROMPT
    if card.get("type") == "experiment":
        out += _experiment_model_block(card)
        suffix += EXPERIMENT_MODEL_AUDIT_PROMPT if needs_math_audit() else EXPERIMENT_SECOND_AGENT_PROMPT
    return out + suffix


_NO_DISPATCH = object()


def run(brief_text, reader, company=_NO_DISPATCH):
    if company is _NO_DISPATCH:
        company = config.reader_company()
    env = os.environ.copy()
    env["PD_LAUNCH_KIND"] = "approvals_cold_read"
    parent_company = env.pop("PD_OWNER_COMPANY", None)
    if company:
        env["PD_OWNER_COMPANY"] = company
    # Scope IDs belong to the workspace that commissioned this read.
    if not company or parent_company != company:
        for key in ("PD_OWNER_POD", "PD_OWNER_SEAT", "PD_OWNER_MEMBER", "PD_FOR", "PD_PROCESS"):
            env.pop(key, None)
    else:
        if not env.get("PD_OWNER_SEAT") and env.get("AGENT_ID"):
            env["PD_OWNER_SEAT"] = env["AGENT_ID"]
        # A standalone member's hyphenated seat does not name a pod.
        if not env.get("PD_OWNER_POD") and not env.get("PD_OWNER_MEMBER"):
            if "-" in env.get("PD_OWNER_SEAT", ""):
                env["PD_OWNER_POD"] = env["PD_OWNER_SEAT"].split("-", 1)[0]
    if reader == "claude":
        env.pop("AIMGR_CLAUDE_LAUNCH_SCOPE", None)
        cmd = ["claude", "-p", "--model", "opus", "--effort", "medium", "--tools", "",
               "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
               "--permission-mode", "manual", "--permission-prompts", "none"]
        env.pop("CLAUDE_CODE_REMOTE_MEMORY_DIR", None)
        # A read is one question, so nothing comes back to its stored text. Claude Code stores it for an hour by
        # default on a subscription, at 1.6 times the five-minute price.
        env.setdefault("CLAUDE_CODE_PROMPT_CACHE_TTL", "5m")
    else:
        cmd = ["codex", "exec", "--skip-git-repo-check", "-m", "gpt-6.1-terra",
               "-c", 'model_reasoning_effort="xhigh"', "-"]
    with tempfile.TemporaryDirectory() as directory:
        run_it = lambda command, timeout=300: subprocess.run(command, input=brief_text, text=True, capture_output=True, cwd=directory,
                                                             env=env, timeout=timeout)
        if reader != "claude" and shutil.which("aim"):
            # Where AI Manager is installed it starts Codex on a pooled account with room: a machine's own Codex login
            # can go stale while the pooled accounts still work. It refuses on a machine with a single Codex account,
            # and there the machine's own login is the one to use.
            start = time.monotonic()
            pooled = run_it(["aim", "codex", "run", "--"] + cmd[1:])
            if pooled.returncode == 0:
                return pooled
            remaining = 300 - (time.monotonic() - start)
            if remaining <= 0:
                return pooled
            direct = run_direct(cmd, cwd=directory, input_text=brief_text, env=env, timeout=remaining)
            if direct.returncode:
                direct.stderr = (f"Pooled attempt:\n{pooled.stdout or ''}\n{pooled.stderr or ''}\n"
                                 f"Direct attempt:\n{direct.stdout or ''}\n{direct.stderr or ''}")
            return direct
        return run_direct(cmd, cwd=directory, input_text=brief_text, env=env, timeout=300)
