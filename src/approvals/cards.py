"""Card types, the shapes a card can take, validation, and Block Kit rendering.

A card's `type` says what the action is (its emoji, button words and deadline). On top of that, one card is
answered one way: a yes or no, a pick among `options`, a yes per row of `parts`, or a yes to a list of `items`.
Pictures, sections, links and the rest can go on any card.
"""
import re
import textwrap
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from PIL import Image

from . import config, journey, pictures as picture_ops

TYPES = {
    "creative":       {"emoji": "🎨", "yes": "Run it",        "no": "Don't run",  "hours": 48, "needs": ["media"]},
    "reply":          {"emoji": "💬", "yes": "Post it",       "no": "Skip",       "hours": 8,  "needs": ["quotes2"]},
    "budget":         {"emoji": "💵", "yes": "Approve",       "no": "No",         "hours": 48, "needs": []},
    "meta_action":    {"emoji": "📣", "yes": "Approve",       "no": "No",         "hours": 48, "needs": []},
    "purchase":       {"emoji": "🛒", "yes": "Buy it",        "no": "No",         "hours": 48, "needs": []},
    "money":          {"emoji": "🏦", "yes": "Approve",       "no": "No",         "hours": 48, "needs": []},
    "player_message": {"emoji": "📣", "yes": "Approve",       "no": "No",         "hours": 48, "needs": ["quotes1"]},
    "price":          {"emoji": "🏷️", "yes": "Set it live",   "no": "No",         "hours": 48, "needs": ["table"]},
    "experiment":     {"emoji": "🧪", "yes": "Approve",       "no": "No",         "hours": 48, "needs": []},
    "feature":        {"emoji": "✨", "yes": "Approve",       "no": "No",         "hours": 48, "needs": []},
    "page":           {"emoji": "🏪", "yes": "Approve",       "no": "No",         "hours": 48, "needs": ["table"]},
    "content":        {"emoji": "🃏", "yes": "Put it live",   "no": "No",         "hours": 48, "needs": []},
    "email":          {"emoji": "✉️", "yes": "Send it",       "no": "Don't send", "hours": 48, "needs": ["quotes1"]},
    "account":        {"emoji": "👤", "yes": "Do it",         "no": "No",         "hours": 48, "needs": [], "yes_style": "danger"},
    # One its leader never answers stays proposed and nobody is chased about it, so its deadline is years off and no
    # card or list names it.
    "learning":       {"emoji": "💡", "yes": "Approve",       "no": "Drop it",    "hours": 24 * 3650, "needs": ["quotes1"],
                       "open_ended": True},
}

NEED_TEXT = {
    "media": "an image or a video (the thing being approved)",
    "quotes2": "two quotes: what we're answering, then our exact reply",
    "quotes1": "a quote with the exact words people will see",
    "table": "a table of today beside proposed",
}

# Whom an email or reply card's words go to, set by its asker as a field (`recipients`), so the pod dashboard's record
# can move the person whose route it is when the card is done without reading a word of the card. Each recipient is
# what a person's route holds there, {"place", "handle"}: the place is one of these, and it says what its handle is,
# in the words a refusal gives, with the handle's shape. A player's places hold an id, never their address ("a
# player's address stays off the card and off the row"), so the record tells a player from anyone else by the place
# alone. "other" is the one stated place for what no listed place fits: its handle says where and whom in a few words,
# it never matches a route, and the record counts the cards that use it, so a place that keeps appearing there is
# added here by a person, never guessed. The places were read against every email and reply card of the 30 days to
# November 22, 2026 (pod-dashboard design/notes/card-recipient-2.md). A card put up before this field has none, and
# nothing guesses one from its words (its facts, From line or done line).
RECIPIENT_TYPES = ("email", "reply")
_ADDRESS = r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+"
_SHAPES = {
    "address": re.compile(_ADDRESS),
    "handle": re.compile(r"[@#]?[^@#\s/][^@\s]*"),
    "web": re.compile(r"[^@\s]+\.[^@\s]+"),
    "id": re.compile(r"[^@\s]+"),
    "words": re.compile(r"(?!.*" + _ADDRESS + r")\S(.*\S)?"),
}
_ID = "with no spaces and no @: a player's address and phone stay off the card"
_SOCIAL = ("handle", "their handle there, alone, with no link or spaces (\"@onecardsteve\"; on YouTube the channel's, "
                     "for a comment under its video too; on Reddit \"u/stuckat12\", or \"r/poker\" for a post there; in "
                     "Slack \"#release-discussion\")")
RECIPIENT_PLACES = {
    "email": ("address", "the address alone, exactly as written (\"brantzenpoker@gmail.com\"), with no name or <>, for "
                         "anyone who is not a player (a player is \"email thread\" or \"player account\")"),
    **{place: _SOCIAL for place in ("instagram", "x", "youtube", "tiktok", "facebook", "reddit", "slack")},
    "contact form": ("web", "the form's web address (\"torneos.poker/contacto\"), for a site that publishes no address"),
    "support ticket": ("web", "the ticket's web address, or the support page it is filed on "
                              "(\"fly.io/dashboard/funcountry/support\"), for a provider's own support desk"),
    "forum": ("web", "the thread's web address (\"forumserver.twoplustwo.com/69/…/40nl-quads-1865594/\")"),
    "email thread": ("id", "the thread's id in our mailbox (\"1a2032b7d9e29555\"), for a player who wrote to us by "
                           "email (one who never did is \"player account\", their account's id in our app), " + _ID),
    "player account": ("id", "their account's id in our app, for a player who never wrote to us by email (a new email "
                             "to their account's address, a text to their phone), " + _ID),
    "google play review": ("id", "the review's id (\"97b1cc82-4380-486a-96e6-b2b3e21a292d\"), " + _ID),
    "app store review": ("id", "the review's id (\"11982735410\"), " + _ID),
    "testers' feedback": ("words", "whose note and when, in a few words, or its link (\"Colten's note of Nov 22\"), "
                                   "with no address"),
    "mailing": ("words", "who, in a few words, with no address (\"Saturday's payers who turned renewal off\"), for one "
                         "email to many"),
    "other": ("words", "where and whom, in a few words, with no email address in it (\"Discord, #poker-help, to its "
                       "moderators\"), for what none of the other places fits; never a player's address or phone: it "
                       "moves no one's route, and the record counts it, so a place that keeps coming up is added to these"),
}
RECIPIENTS_MAX, HANDLE_MAX = 100, 200
# Where a card that names recipients sends his words, as its notification line and the daily list say it in place of
# its type's emoji: each place's mark and words. A type's emoji names one channel (✉️ for every `email` card), and an
# asker files a message as him on X as an email card, since no type fits it: AP-2251 read ✉️ for a message on X. The
# place is the asker's own field, so the line says where from that, and a card naming none keeps its type's emoji.
# The pod dashboard's tag uses the same words (its approval_tabs.toml, recipient_place).
PLACE_LABELS = {
    "email": ("✉️", "Email"),
    "email thread": ("✉️", "Email to a player"),
    "player account": ("💬", "To a player's account"),
    "mailing": ("✉️", "Mailing"),
    "instagram": ("💬", "On Instagram"),
    "x": ("💬", "On X"),
    "youtube": ("💬", "On YouTube"),
    "tiktok": ("💬", "On TikTok"),
    "facebook": ("💬", "On Facebook"),
    "reddit": ("💬", "On Reddit"),
    "slack": ("💬", "In Slack"),
    "contact form": ("📝", "Through a site's form"),
    "support ticket": ("🎫", "Support ticket"),
    "forum": ("💬", "On a forum"),
    "google play review": ("⭐", "On Google Play"),
    "app store review": ("⭐", "On the App Store"),
    "testers' feedback": ("💬", "In testers' feedback"),
    "other": ("💬", "Somewhere else"),
}
_EXAMPLE = '[{"place": "email", "handle": "brantzenpoker@gmail.com"}]'


def _places_help():
    """Each place and what its handle is, places that share their words named together."""
    same = {}
    for place, (_, words) in RECIPIENT_PLACES.items():
        same.setdefault(words, []).append(f'"{place}"')
    return "The places, and what each handle is: " + "; ".join(f"{', '.join(ps)}: {w}" for w, ps in same.items())


# Slack's limits: a carousel holds 10 cards; a card's title 150 characters and its body 200; a button 75; a pop-up's
# text box 3,000; a message 50 blocks.
# A set is several cards posted together, each its own decision.
GALLERY_MAX, PARTS_MAX, OPTIONS_MAX, ITEMS_MAX, LINKS_MAX, SET_MAX = 10, 10, 10, 100, 5, 10
LABEL_MAX, NOTE_MAX, BUTTON_MAX, EDIT_MAX, BLOCKS_MAX, WHY_MAX = 150, 200, 75, 3000, 50, 400
ACTIONS_MAX = 25
REOPEN_KINDS = ("revision", "milestone")
ROUND_LABEL_MAX = 60
SHAPES = ("parts", "options", "items")
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp"}
VIDEO_EXTS = {".mp4", ".mov"}

META_ACTIONS = {
    "start_ad": "Start ad", "start_ad_set": "Start ad set", "start_campaign": "Start campaign",
    "stop": "Stop", "scale": "Scale", "change": "Change",
}
META_TILES = ("Duration & Learning", "Optimizes For", "Primary Signal & Meaning", "Why This Signal & Risk")
META_STATUSES = ("STARTING", "STOPPING", "KEEPING")
META_TONES = ("good", "warn", "bad", "neutral")


# ---------- the parts of a card ----------

def part_id(part, j):
    """What a row is known by across versions: its own id, else its place (1, 2, 3)."""
    return str(part.get("id") or j)


# A Process V2 stop's address, as pd prints it under the ask: the process's number and the stop's (PV-29:9).
STOP = re.compile(r"PV-[0-9]+:[0-9]+")

# A choice named by a key ("C", "Option 2") sends him to look up what it stands for, on a card that may not say.
KEY_NAME = re.compile(r"(?:option|choice|plan)?\s*(?:[a-z]|\d{1,2})[.):]?", re.I)

# PROC-230: A single-proposal card already has Decline and Chat/Feedback; a fake second option like
# "Hold or adjust plan first", "Request mock changes first", or "Pause and revise" is not a real alternative.
NON_CHOICE_OPTION = re.compile(
    r"^(?:"
    r"(?:hold|pause|defer)(?:\s+(?:off|for\s+now|first|or\s+(?:adjust|revise|rework|change|tweak)\b.*|and\s+(?:revise|rework|adjust|change|tweak|discuss|refine)\b.*))$"
    r"|(?:adjust|revise|rework|change|tweak|refine|redo|edit|update)\b.*\b(?:first|before\s+\w+)$"
    r"|(?:request|ask\s+for|need|want|give)\b.*\b(?:changes?|revisions?|edits?|feedback|adjustments?|rework)\b.*"
    r"|(?:decline|reject|no,?\s*(?:hold|wait|stop|don'?t\b.*)|don'?t\s+(?:build|ship|proceed|do\s+it|run|send|launch)\b.*|do\s+not\s+(?:build|ship|proceed|do\s+it|run|send|launch)\b.*)"
    r")$",
    re.I,
)


def option_button(o):
    """An option's name is its button, so it says what a tap makes happen ("Keep training")."""
    return o["name"]


def option_lines(options, pick):
    """Name each choice and what it means when its button can't say it all."""
    return md("\n".join(f"• *{esc(o['name'])}*" + (" · our pick" if o["name"] == pick else "")
                        + (f": {esc(o['title'])}" if o.get("title") else "") for o in options))


def item_name(it):
    return it if isinstance(it, str) else it[0]


def editable_quote(card):
    return next((i for i, q in enumerate(card.get("quotes") or []) if q.get("edit")), None)


def is_video(path):
    return bool(path) and Path(str(path)).suffix.lower() in VIDEO_EXTS


def meta_ad_media(ad):
    media = ad.get("media", [])
    return [media] if isinstance(media, str) else media


def _meta_ad_files(card):
    for i, ad in enumerate((card.get("meta_audit") or {}).get("ads_included") or []):
        for m, path in enumerate(meta_ad_media(ad)):
            yield f"meta_ad:{i}:{m}", str(Path(path).expanduser())


def pictures(card):
    """(key, path, mark) for each gallery, row, option and Meta ad picture."""
    out = []
    for i, g in enumerate(card.get("gallery") or []):
        if g.get("image"):
            out.append((f"gallery:{i}", g["image"], g.get("mark")))
    for j, p in enumerate(card.get("parts") or [], 1):
        if p.get("image"):
            out.append((f"part:{j}", p["image"], None))
    for i, o in enumerate(card.get("options") or []):
        if o.get("image"):
            out.append((f"option:{i}", o["image"], None))
    out.extend((key, path, None) for key, path in _meta_ad_files(card) if not is_video(path))
    return out


def in_carousel(card, key):
    """Pictures shown as carousel cards: a gallery of two or more, and options with pictures."""
    return (key.startswith("gallery:") and len(card.get("gallery") or []) > 1) or key.startswith("option:")


def gallery_videos(card):
    return [(f"gallery:{i}", g["video"]) for i, g in enumerate(card.get("gallery") or []) if g.get("video")]


def part_videos(card):
    return [(f"part:{j}", p["video"]) for j, p in enumerate(card.get("parts") or [], 1) if p.get("video")]


def option_videos(card):
    return [(f"option:{i}", o["video"]) for i, o in enumerate(card.get("options") or []) if o.get("video")]


def meta_ad_videos(card):
    return [(f"{key}:video", path) for key, path in _meta_ad_files(card) if is_video(path)]


def embedded_videos(card):
    return gallery_videos(card) + part_videos(card) + option_videos(card) + meta_ad_videos(card)


# ---------- validation ----------

STANDS_QUESTION = """Not posted yet. A new card says where the approver stands on what it is a piece of, in a `stands` field with three parts. Add it to the card, then run this again.

  whole: the feature, plan, test or idea this card is a piece of, in his name for it (or "nothing larger").
  his_latest: his most recent words on that whole, quoted, with when and where he said them; any card, deck or thread on it that is open with him; and which agent is in it with him (the one who told you to card this may be that agent). Look now, however sure you are: the thing in the record, the cards on it, and that agent, asked this minute.
  state: one of four.
    not-on-his-mind: a post, a fix to something live (even one that turned up inside an analysis or a deck he asked for), a release, a step in a plan he approved, or the card he just asked for. Post it.
    new-to-him: he has never met the whole, and he can judge all of it from this card in seconds. Post it. If he would look at it and reshape it, it is a deck, not a card.
    yes-to-the-whole: he said so about the whole, in words you can quote. A go on a goal is not a yes to a design he hasn't seen. His words about another ask are not about this one. Post it, and open the card with that yes. A card that turns a built thing on shows the built thing itself; when it is too big to judge from a card (a tab, a flow, a page he said he would walk), he walks it first.
    still-shaping: he is still shaping the whole (a question, change, hold, or open deck/thread). Allowed when the owner needs Amir's blocking decision or feedback to move development (I-218); if a different agent is shaping the whole with him or another open card already asks the same call, route to that owner instead."""


def _text(v, limit=None):
    return isinstance(v, str) and v.strip() and (limit is None or len(v) <= limit)


def _valid_stands(stands):
    return (isinstance(stands, dict) and set(stands) == {"whole", "his_latest", "state"}
            and _text(stands["whole"], 160) and _text(stands["his_latest"], 600)
            and stands["state"] in ("not-on-his-mind", "new-to-him", "yes-to-the-whole", "still-shaping"))


def _file(path):
    try:
        return bool(path) and Path(str(path)).expanduser().is_file()
    except OSError:
        return False


def _video_error(path, where):
    if not _file(path):
        return f"{where}: no video file at {path}"
    ext = Path(str(path)).suffix.lower()
    if ext not in VIDEO_EXTS:
        got = ext or "no extension"
        return f"{where}: must be an .mp4 or .mov video file (got {got})"
    return None


def _has_media(card):
    if any(card.get(k) for k in ("image", "video", "gallery", "journey")):
        return True
    for key in ("parts", "options"):
        items = card.get(key)
        if isinstance(items, list) and any(isinstance(x, dict) and (x.get("image") or x.get("video")) for x in items):
            return True
    audit = card.get("meta_audit")
    ads = audit.get("ads_included") if isinstance(audit, dict) else None
    return isinstance(ads, list) and any(isinstance(ad, dict) and ad.get("media") for ad in ads)


def _requires_meta_audit(card):
    if (card.get("type") == "meta_action" or card.get("meta_audit") is not None
            or str(card.get("stop", "")).startswith(("PV-28:", "PV-29:"))
            or re.search(r"\bPV-(?:28|29)\b", str(card.get("from", "")), re.I)):
        return True
    if card.get("type") not in ("budget", "spend"):
        return False
    text = "\n".join(str(card.get(key, "")) for key in ("title", "action", "approves"))
    # Keep the platform and the ad together so mentioning Meta elsewhere doesn't turn a different platform's spend into a Meta action.
    meta = r"\bmeta\b(?![- ]+(?:analysis|data|descriptions?|keywords?|tags?)\b)"
    ad = r"\b(?:ads?|ad[- ]?sets?|campaigns?)\b"
    words = r"(?:[ \t]+[\w-]+){0,4}[ \t]+"
    target = rf"{meta}(?:['’]s|:)?{words}{ad}|{ad}{words}(?:on|in|via|through|using)[ \t]+{meta}"
    action = (r"\b(?:start(?:s|ed|ing)?|launch(?:es|ed|ing)?|stop(?:s|ped|ping)?|paus(?:e[sd]?|ing)"
              r"|scal(?:e[sd]?|ing)|swap(?:s|ped|ping)?|spend(?:s|ing)?|spent)\b")
    return bool(re.search(target, text, re.I) and re.search(action, text, re.I))


def _meta_text_errors(obj, where, required, optional=()):
    errs = [f"{where}.{key} needs non-empty text up to {limit} characters"
            for key, limit in required if not _text(obj.get(key), limit)]
    errs += [f"{where}.{key} must be text up to {limit} characters"
             for key, limit in optional if key in obj and not (isinstance(obj[key], str) and len(obj[key]) <= limit)]
    return errs


def _validate_meta_audit(card):
    audit = card.get("meta_audit")
    guide = "Run `approvals guide meta_action` for the five blocks and an example."
    if not isinstance(audit, dict):
        return ["meta_audit must be an object with all five blocks: scope and action, thesis and numeric rule, "
                f"four audit tiles, ads included, and proof table. {guide}"]

    errs = _meta_text_errors(audit, "meta_audit", (
        ("scope_crumb", 220), ("money_badge", 80), ("thesis", 300), ("rule", 240),
    ))
    if not isinstance(audit.get("action"), str) or audit["action"] not in META_ACTIONS:
        errs.append(f"meta_audit.action must be one of {', '.join(META_ACTIONS)}")
    if _text(audit.get("rule"), 240) and not re.search(r"\d", audit["rule"]):
        errs.append("meta_audit.rule needs a numeric threshold")

    tiles = audit.get("tiles")
    if not isinstance(tiles, list) or len(tiles) != len(META_TILES):
        errs.append("meta_audit.tiles must contain exactly 4 tiles")
    else:
        for i, (tile, label) in enumerate(zip(tiles, META_TILES)):
            where = f"meta_audit.tiles[{i}]"
            if not isinstance(tile, dict):
                errs.append(f"{where} must be a {label} tile object")
                continue
            errs += _meta_text_errors(tile, where, (("k", 60), ("v", 120), ("sub", 180), ("why", 220)), (("tag", 40),))
            if tile.get("k") != label:
                errs.append(f"{where}.k must be {label!r}")
            if "tone" in tile and tile["tone"] not in META_TONES:
                errs.append(f"{where}.tone must be one of {', '.join(META_TONES)}")

    ads = audit.get("ads_included")
    if not isinstance(ads, list) or not 1 <= len(ads) <= 12:
        errs.append("meta_audit.ads_included must contain 1 to 12 ads")
    else:
        for i, ad in enumerate(ads):
            errs += _validate_meta_ad(ad, f"meta_audit.ads_included[{i}]")
    errs += _validate_meta_table(audit.get("table"))
    return errs + [guide] if errs else []


def _validate_meta_ad(ad, where):
    if not isinstance(ad, dict):
        return [f"{where} must be an ad object"]
    status = ad.get("status")
    required = [("name", 140), ("ad_set", 140), ("format", 80), ("why_included", 260)]
    optional = [("metrics", 160)]
    (required if status == "STARTING" else optional).append(("copy", 600))
    errs = _meta_text_errors(ad, where, required, optional)
    if status not in META_STATUSES:
        errs.append(f"{where}.status must be one of {', '.join(META_STATUSES)}")
    if status == "STARTING" or "media" in ad:
        media = meta_ad_media(ad)
        if not isinstance(media, list) or not 1 <= len(media) <= 4:
            errs.append(f"{where}.media needs 1 to 4 local image or video paths")
        else:
            for m, path in enumerate(media):
                try:
                    exists = _text(path) and Path(path).suffix.lower() in IMAGE_EXTS | VIDEO_EXTS and _file(path)
                except RuntimeError:   # Path.expanduser cannot resolve the named home.
                    exists = False
                if not exists:
                    errs.append(f"{where}.media[{m}] must be an existing local image (.png, .jpg, .jpeg, .gif, .webp) "
                                "or video (.mp4, .mov)")
    return errs


def _validate_meta_table(table):
    where = "meta_audit.table"
    if not isinstance(table, dict):
        return [f"{where} must be a proof table object with columns and rows"]
    errs = _meta_text_errors(table, where, (), (("caption", 160),))
    columns, rows = table.get("columns"), table.get("rows")
    if not (isinstance(columns, list) and 2 <= len(columns) <= 8 and all(_text(c) for c in columns)):
        errs.append(f"{where}.columns needs 2 to 8 non-empty column names")
    if not isinstance(rows, list) or not rows:
        errs.append(f"{where}.rows needs at least one row")
    elif isinstance(columns, list):
        for i, row in enumerate(rows):
            if not isinstance(row, list) or len(row) != len(columns):
                errs.append(f"{where}.rows[{i}] needs one cell per column")
            elif any(type(c) not in (str, int, float) or not str(c).strip() for c in row):
                errs.append(f"{where}.rows[{i}] cells must be non-empty text or numbers")
    if "highlight_row" in table:
        highlight = table["highlight_row"]
        if type(highlight) is not int or not isinstance(rows, list) or not 0 <= highlight < len(rows):
            errs.append(f"{where}.highlight_row must be the zero-based index of an existing row")
    return errs


def validate(card, revision=False, previous=None, card_id=None, new_round=False):
    errs = _validate_meta_audit(card) if _requires_meta_audit(card) or (previous and _requires_meta_audit(previous)) else []
    t = card.get("type")
    if not isinstance(t, str) or t not in TYPES:
        return errs + [f"type must be one of: {', '.join(TYPES)}"]
    for key in ("title", "approves", "does_not_approve"):
        if not str(card.get(key, "")).strip():
            errs.append(f"{key} is required")
    if len(str(card.get("title", ""))) > LABEL_MAX:
        errs.append(f"title is the card's headline, which Slack cuts at {LABEL_MAX} characters: say the action, and put the rest in facts")
    if not _text(card.get("why"), WHY_MAX):
        errs.append(f"why is required, under {WHY_MAX} characters: the judgment you gained by doing the work, as the skill's "
                    "\"Why is this worth doing?\" says; the title already says what a yes authorizes. For a test, say what its "
                    "result decides. If you "
                    "can't write it, or don't believe it, the card isn't ready to send")
    if "part_of" not in card or not (card["part_of"] is None or _text(card["part_of"], 120)):
        errs.append("part_of is required: the initiative this card belongs to, in the approver's words "
                    "(\"Payers keep using what they paid for\"), or null if it stands alone")
    if "continues" in card and not valid_continues(card["continues"]):
        errs.append('continues must be an approval ID, for example "AP-1234"')
    elif card_id is not None and card.get("continues") == card_id:
        errs.append(f"{card_id} cannot continue itself. Name the earlier approval.")
    if "reopen_kind" in card and card["reopen_kind"] not in REOPEN_KINDS:
        errs.append('reopen_kind must be "revision" or "milestone"')
    if "round_label" in card and not (isinstance(card["round_label"], str) and len(card["round_label"]) <= ROUND_LABEL_MAX):
        errs.append(f"round_label must be text, up to {ROUND_LABEL_MAX} characters")
    if "addressed_changes" in card:
        addressed = card["addressed_changes"]
        if not (isinstance(addressed, list) and 1 <= len(addressed) <= 10 and all(_text(line, 240) for line in addressed)):
            errs.append("addressed_changes must be a list of 1 to 10 non-empty strings, up to 240 characters each")
    if not revision:
        stands = card.get("stands")
        if not _valid_stands(stands):
            errs.append(STANDS_QUESTION)
    facts = card.get("facts") or []
    if not facts or not all(isinstance(f, (list, tuple)) and len(f) == 2 and str(f[0]).strip() and str(f[1]).strip() for f in facts):
        errs.append("facts must be a list of [label, value] pairs, at least one")
    quotes = card.get("quotes") or []
    for need in TYPES[t]["needs"]:
        if need == "media" and not _has_media(card):
            errs.append("needs " + NEED_TEXT[need])
        if need == "quotes2" and len(quotes) < 2:
            errs.append("needs " + NEED_TEXT[need])
        if need == "quotes1" and len(quotes) < 1:
            errs.append("needs " + NEED_TEXT[need])
        if need == "table" and not card.get("table"):
            errs.append("needs " + NEED_TEXT[need])
    table = card.get("table")
    if table:
        cols = table.get("columns") or []
        rows = table.get("rows") or []
        if not cols or not rows:
            errs.append("table needs columns and at least one row")
        for r in rows:
            if len(r) != len(cols):
                errs.append("every table row needs one cell per column")
                break
            if any(not str(c).strip() for c in r):
                errs.append("table cells can't be empty (Slack refuses the whole card); write why a value is missing")
                break
    ev = card.get("evidence")
    if ev is not None and not (isinstance(ev, str) or (isinstance(ev, list) and all(isinstance(x, str) for x in ev))):
        errs.append("evidence must be text, or a list of text items: notes, links, or file paths")
    if ("stop" in card or "action" in card) and not (
            isinstance(card.get("stop"), str) and STOP.fullmatch(card["stop"])
            and type(card.get("action")) is int and card["action"] > 0):
        errs.append('stop and action go together, when the card comes out of a Process V2: the stop\'s address and the '
                    'action\'s number as pd prints them under the ask ("stop": "PV-29:9", "action": 2); a card from no '
                    'process names neither')
    if new_round:
        if not (_text(card.get("changes")) or card.get("addressed_changes") or _text(card.get("answers"), 400)):
            errs.append("Say what changed from the last decision in addressed_changes, changes, or answers.")
    elif revision and not str(card.get("changes", "")).strip():
        errs.append("changes is required on a new version: say what changed from the last one")
    errs += _validate_recipients(card)
    errs += _validate_shapes(card)
    limit = _block_limit(card)
    if not errs:
        stub = _stub(card)
        if new_round:
            version = stub["versions"][0]
            stub["versions"].insert(0, {"n": 1, "card": previous or card, "settled_status": "approved"})
            version["n"] = 2
            version["reopen_kind"] = card.get("reopen_kind") or "revision"
        if (n := len(card_blocks(stub, len(stub["versions"]), "open"))) > limit:
            bound = f"this card can use {limit}" if limit < BLOCKS_MAX else f"a message holds {BLOCKS_MAX}"
            errs.append(f"too much for one card: it needs {n} Slack blocks and {bound}; "
                        "move detail to evidence, or send it as a set of cards, one decision each")
    return errs


def valid_continues(value):
    return isinstance(value, str) and re.fullmatch(r"AP-[0-9]+", value) is not None


def continues(version):
    # An in-place correction belongs to this version, without changing the version's immutable proposal.
    return version.get("continues") or (version.get("card") or {}).get("continues")


def record_address(rid):
    """The card's own page in the work record, or None where no record is set up."""
    settings = config.file_settings()
    url = settings.get("public_record_url") or settings.get("record_url")
    return f"{url.rstrip('/')}/#/thing/{rid}" if url else None


def continues_text(prior):
    url = record_address(prior)
    return f"Continues <{url}|{prior}>" if url else f"Continues {prior}"


_REVIEW_ID_NUM = re.compile(r"[0-9]{1,12}", re.ASCII)


def review_url(rec):
    """Direct authenticated dashboard URL for this approval when opted in and matching instance prefix + ID."""
    rid = rec.get("id")
    if not isinstance(rid, str) or not rid:
        return None
    settings = config.file_settings()
    if settings.get("dashboard_review_links") is not True:
        return None
    url = (settings.get("public_record_url") or "").strip().rstrip("/")
    if not url.startswith("https://"):
        return None
    prefix = (settings.get("id_prefix") or "").strip()
    if not prefix or not rid.startswith(f"{prefix}-"):
        return None
    if not _REVIEW_ID_NUM.fullmatch(rid[len(prefix) + 1:]):
        return None
    return f"{url}/thing/{rid}"


def review_link(rec):
    url = review_url(rec)
    return f"<{url}|Open on dashboard>" if url else None


def waiting_queue_url():
    """Direct authenticated dashboard URL for the unfiltered waiting queue when opted in."""
    settings = config.file_settings()
    if settings.get("dashboard_review_links") is not True:
        return None
    url = (settings.get("public_record_url") or "").strip().rstrip("/")
    if not url.startswith("https://"):
        return None
    if not (settings.get("id_prefix") or "").strip():
        return None
    return f"{url}/approvals/waiting"


def _validate_recipients(card):
    """An email or reply card says whom it goes to; any card that says so says it in the places' shapes. Each refusal
    says what to write instead, so the asker fixes the card in one more try."""
    rs = card.get("recipients")
    if rs is None:
        if card.get("type") not in RECIPIENT_TYPES:
            return []
        return [f"recipients is required on an {card['type']} card: whom it goes to, one entry for each, {_EXAMPLE}, so "
                "its done moves the person whose route it is. " + _places_help()]
    if not isinstance(rs, list) or not rs or len(rs) > RECIPIENTS_MAX:
        return [f"recipients is a list of 1 to {RECIPIENTS_MAX} entries, one for each place it goes, {_EXAMPLE}; "
                'one email to many is one entry, {"place": "mailing", "handle": "<who, in a few words>"}']
    errs = []
    for i, r in enumerate(rs, 1):
        if not isinstance(r, dict) or set(r) != {"place", "handle"}:
            errs.append(f'recipient {i} is {{"place": …, "handle": …}} and nothing else, {_EXAMPLE[1:-1]}')
        elif r["place"] not in RECIPIENT_PLACES:
            errs.append(f"recipient {i}'s place {r['place']!r} isn't a listed place; where none fits, it is "
                        f'"other". ' + _places_help())
        else:
            shape, words = RECIPIENT_PLACES[r["place"]]
            h = r["handle"]
            if not isinstance(h, str) or len(h) > HANDLE_MAX or not _SHAPES[shape].fullmatch(h):
                errs.append(f"recipient {i}'s handle on {r['place']} is {words}"
                            + (f"; up to {HANDLE_MAX} characters, and this one is {len(h)}"
                               if isinstance(h, str) and len(h) > HANDLE_MAX else ""))
    return errs


def kind_mark(card):
    """What a card's one line starts with: where its words go, by its recipients' places (each once, the mark they
    share or 💬 where they differ, then their words; a place not listed as written), else its type's emoji."""
    labels = [PLACE_LABELS.get(p, ("💬", p)) for p in dict.fromkeys(r["place"] for r in card.get("recipients") or [])]
    if not labels:
        return TYPES[card["type"]]["emoji"]
    marks = {mark for mark, _ in labels}
    return f"{marks.pop() if len(marks) == 1 else '💬'} {' · '.join(words for _, words in labels)} ·"


def recipients_line(card):
    """Whom the card goes to, as its asker gave it: each handle and its place."""
    return ", ".join(f"{r['handle']} ({r['place']})" for r in card.get("recipients") or [])


def _validate_shapes(card):
    errs = []
    used = [k for k in SHAPES if card.get(k)]
    if len(used) > 1:
        errs.append(f"a card is answered one way: use one of {', '.join(used)}, not several")
    card_is_creative = card.get("type") in ("creative", "meta_action") or bool(card.get("creative"))
    if card.get("image"):
        if not _file(card["image"]):
            errs.append(f"image: no file at {card['image']}")
        elif not card.get("video"):
            errs += picture_ops.check_image_quality(
                card["image"], "image",
                allow_small_crop=bool(card.get("small_crop") or card.get("allow_small_crop")),
                allow_wide_chart=bool(card.get("wide_chart") or card.get("single_unit") or card.get("allow_wide_chart")),
                is_creative=card_is_creative,
            )
    if card.get("video"):
        if err := _video_error(card["video"], "video"):
            errs.append(err)
    for key in ("if_no_answer", "from", "change_label", "pick_label", "offer"):
        if key in card and not _text(card[key], 300):
            errs.append(f"{key} must be text, under 300 characters")
    for key in ("yes_label", "no_label", "change_label"):
        if card.get(key) and len(card[key]) > BUTTON_MAX:
            errs.append(f"{key} is a button: keep it under {BUTTON_MAX} characters")

    if "journey" in card:
        errs += _validate_journey(card)

    g = card.get("gallery")
    if g is not None:
        if not isinstance(g, list) or not 1 <= len(g) <= GALLERY_MAX:
            errs.append(f"gallery must be a list of 1 to {GALLERY_MAX} items")
        else:
            for i, x in enumerate(g, 1):
                if not isinstance(x, dict):
                    errs.append(f"gallery item {i}: must be an object with image, video, or both")
                    continue
                if not x.get("image") and not x.get("video"):
                    errs.append(f"gallery item {i}: needs image, video, or both")
                    continue
                if x.get("image"):
                    if not _file(x["image"]):
                        errs.append(f"gallery item {i}: image must be the path of a picture file that exists")
                    elif not x.get("video"):
                        errs += picture_ops.check_image_quality(
                            x["image"], f"gallery item {i}",
                            allow_small_crop=bool(x.get("small_crop") or card.get("allow_small_crop")),
                            allow_wide_chart=bool(x.get("wide_chart") or x.get("single_unit") or card.get("allow_wide_chart")),
                            is_creative=bool(x.get("creative") or card_is_creative),
                        )
                if x.get("video"):
                    if err := _video_error(x["video"], f"gallery item {i}"):
                        errs.append(err)
                if not _text(x.get("label"), LABEL_MAX):
                    errs.append(f"gallery item {i}: label is required, under {LABEL_MAX} characters "
                                "(what it is: today or after, real or mock, which phone and build)")
                if x.get("note") is not None and not _text(x["note"], NOTE_MAX):
                    errs.append(f"gallery item {i}: note must be under {NOTE_MAX} characters")
                m = x.get("mark")
                if m is not None:
                    if not x.get("image"):
                        errs.append(f"gallery item {i}: mark requires an image")
                    elif not (isinstance(m, list) and len(m) == 4 and all(isinstance(v, (int, float)) and v >= 0 for v in m)):
                        errs.append(f"gallery item {i}: mark is [x, y, width, height] in the picture's pixels")

    parts = card.get("parts")
    if parts is not None:
        if not isinstance(parts, list) or not 1 <= len(parts) <= PARTS_MAX:
            errs.append(f"parts must be a list of 1 to {PARTS_MAX} rows")
        else:
            ids = [part_id(p, j) for j, p in enumerate(parts, 1) if isinstance(p, dict)]
            if len(set(ids)) != len(ids):
                errs.append("each row needs its own id")
            for j, p in enumerate(parts, 1):
                if not isinstance(p, dict) or not _text(p.get("title"), LABEL_MAX):
                    errs.append(f"row {j}: title is required, under {LABEL_MAX} characters")
                    continue
                if p.get("image"):
                    if not _file(p["image"]):
                        errs.append(f"row {j}: no file at {p['image']}")
                    elif not p.get("video"):
                        errs += picture_ops.check_image_quality(
                            p["image"], f"row {j}",
                            allow_small_crop=bool(p.get("small_crop") or card.get("allow_small_crop")),
                            allow_wide_chart=bool(p.get("wide_chart") or p.get("single_unit") or card.get("allow_wide_chart")),
                            is_creative=bool(p.get("creative") or card_is_creative),
                        )
                if p.get("video"):
                    if err := _video_error(p["video"], f"row {j}"):
                        errs.append(err)
                for key in ("yes_label", "no_label"):
                    if p.get(key) and len(p[key]) > BUTTON_MAX:
                        errs.append(f"row {j}: {key} is a button: keep it under {BUTTON_MAX} characters")
                if p.get("options") is not None:
                    errs += _validate_options(p["options"], p.get("pick"), f"row {j}", pictures=False)
                for q in p.get("quotes") or []:
                    if not (isinstance(q, dict) and _text(q.get("label"), LABEL_MAX) and _text(q.get("text"), EDIT_MAX)):
                        errs.append(f"row {j}: each quote needs a label and its words, under {EDIT_MAX} characters")
                    elif q.get("button") or q.get("edit"):
                        errs.append(f"row {j}: a row's quote is drawn in the row, right above its buttons; it takes no button")
            if any(q.get("button") for q in card.get("quotes") or [] if isinstance(q, dict)):
                errs.append("on a card with rows, words a row is answered on go in that row's own quotes, drawn above its "
                            "buttons, never behind a Read button. Words that need a reading of their own make a card of "
                            "their own: send the cards together as a set (`approvals submit a.json b.json`)")

    if card.get("options") is not None:
        errs += _validate_options(
            card["options"], card.get("pick"), "options", pictures=True,
            allow_small_crop=bool(card.get("allow_small_crop")),
            allow_wide_chart=bool(card.get("allow_wide_chart")),
            is_creative=card_is_creative,
        )

    items = card.get("items")
    if items is not None:
        if not isinstance(items, list) or not 2 <= len(items) <= ITEMS_MAX:
            errs.append(f"items must be a list of 2 to {ITEMS_MAX}")
        elif not all(_text(it, 150) or (isinstance(it, list) and len(it) == 2 and _text(it[0], 150) and _text(it[1], 150)) for it in items):
            errs.append("each item is its name, or [name, what differs], each under 150 characters")

    links = card.get("links")
    if links is not None and not (isinstance(links, list) and len(links) <= LINKS_MAX and all(
            isinstance(x, list) and len(x) == 2 and _text(x[0], BUTTON_MAX) and str(x[1]).startswith("https://") for x in links)):
        errs.append(f"links must be up to {LINKS_MAX} [label, https://…] pairs")

    for i, s in enumerate(card.get("sections") or [], 1):
        if not (isinstance(s, dict) and _text(s.get("title"), 150) and isinstance(s.get("lines"), list) and s["lines"]):
            errs.append(f"section {i}: needs a title and a list of lines")
            continue
        for line in s["lines"]:
            ok = (_text(line) or (isinstance(line, list) and len(line) == 2 and _text(line[0]) and _text(line[1]))
                  or (isinstance(line, dict) and _text(line.get("text")) and (line.get("tag") is None or _text(line["tag"], 40))))
            if not ok:
                errs.append(f"section {i}: each line is text, [label, value], or {{\"text\": …, \"tag\": …}}")
                break

    edits = [q for q in card.get("quotes") or [] if q.get("edit")]
    if len(edits) > 1:
        errs.append("only one quote can be editable: the words that go out")
    if edits and len(str(edits[0].get("text", ""))) > EDIT_MAX:
        errs.append(f"an editable quote must be under {EDIT_MAX} characters, Slack's limit for a text box")
    for q in card.get("quotes") or []:
        if q.get("button") is not None and not _text(q["button"], BUTTON_MAX):
            errs.append(f"a quote's button is its label: under {BUTTON_MAX} characters")
    return errs


def _validate_journey(card):
    entries = journey.entries(card)
    if not isinstance(entries, list) or not 1 <= len(entries) <= 4:
        return ["Write journey as one entry or a list of 1 to 4 entries, one for each kind of user."]
    card["journey"] = entries
    errs = []
    for e, entry in enumerate(entries, 1):
        where = f"journey {e}"
        if not isinstance(entry, dict):
            errs.append(f"{where}: Write an entry with who and either steps or places.")
            continue
        if not _text(entry.get("who"), 200):
            errs.append(f"{where}: Say who takes this path, in up to 200 characters: one kind of user, as the approver "
                        'would picture them ("a trial user who cancelled in the store and opens the app again").')
        for side in journey.SIDES:
            if side in entry and not _text(entry[side], 40):
                errs.append(f"{where}: Give {side} a path name of up to 40 characters or leave it out.")
        shapes = [key for key in ("steps", "places") if key in entry]
        if len(shapes) != 1:
            errs.append(f"{where}: Write either steps, for a path the user walks in order, or places, when the same "
                        "change shows in several places with no order between them.")
            continue
        shape = shapes[0]
        steps = shape == "steps"
        limit = 8 if steps else 6
        rows = entry[shape]
        if not isinstance(rows, list) or not 1 <= len(rows) <= limit:
            errs.append(f"{where}: Write a list of 1 to {limit} {shape}.")
            continue
        shows_today, shows_change = False, False
        for i, row in enumerate(rows, 1):
            at = f"{where} {'step' if steps else 'place'} {i}"
            if not isinstance(row, dict):
                errs.append(f"{at}: Write an object with today's path and what happens after the change.")
                continue
            if steps:
                if not any(side in row for side in journey.SIDES):
                    errs.append(f"{at}: Write today, after, or both.")
                if i < len(rows) or "then" in row:
                    tap = row.get("then")
                    if not (_text(tap, 80) or (isinstance(tap, dict) and set(tap) == set(journey.SIDES)
                                              and all(_text(v, 80) for v in tap.values()))):
                        errs.append(f'{at}: Write then on every step but the last: what the user does to reach the next '
                                    'screen ("Taps Change my plan"), in up to 80 characters, or give today and after '
                                    "their own text when the two paths differ. The tap is what makes it a journey.")
            else:
                if not _text(row.get("name"), 60):
                    errs.append(f"{at}: Write a place name of up to 60 characters.")
                if "then" in row:
                    errs.append(f"{at}: Leave then out of a place, which compares one screen on each path.")
            for side in journey.SIDES:
                if steps and side not in row:
                    continue
                cell = row.get(side)
                if steps and side == "after" and cell == "same":
                    today = row.get("today")
                    if not isinstance(today, dict) or "image" not in today or "ends" in today:
                        errs.append(f'{at}: Give today a screen before writing "same" for after.')
                elif steps and isinstance(cell, dict) and "ends" in cell and "image" not in cell:
                    if not _text(cell["ends"], 200):
                        errs.append(f"{at} {side}: Write where the path ends in up to 200 characters.")
                    shows_today |= side == "today"
                else:
                    errs += _validate_journey_screen(cell, f"{at} {side}")
                    if isinstance(cell, dict) and "image" in cell and "ends" not in cell:
                        shows_today |= side == "today"
                        shows_change |= side == "after"
        if not shows_today:
            errs.append(f'{where}: Show what this user gets today, with a screen, or with {{"ends": "…"}} saying where '
                        "the path stops when the path doesn't exist today. A change with nothing of today beside it "
                        "reads as a new feature.")
        if not shows_change:
            errs.append(f'{where}: Show the change: every after here is "same" or missing, so nothing changes on this '
                        "path. Screens that only give background go in gallery or evidence.")
    return errs


def _validate_journey_screen(screen, where):
    if not isinstance(screen, dict) or "ends" in screen:
        return [f"{where}: Write a screen with an image, label and source."]
    errs = []
    path = screen.get("image")
    try:
        if not _text(path) or not _file(path):
            raise ValueError
        with Image.open(Path(path).expanduser()) as img:
            img.verify()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        errs.append(f"{where}: Give image the path of a picture file that exists.")
    else:
        errs += picture_ops.check_image_quality(
            path, where,
            allow_small_crop=bool(screen.get("small_crop")),
            allow_wide_chart=bool(screen.get("wide_chart") or screen.get("single_unit")),
        )
    if not _text(screen.get("label"), LABEL_MAX):
        errs.append(f"{where}: Write a label of up to {LABEL_MAX} characters saying what the user sees on this screen.")
    if not _text(screen.get("source"), LABEL_MAX):
        errs.append(f"{where}: Write a source of up to {LABEL_MAX} characters saying what this picture is: real or mock, which "
                    "phone and build. He takes a screen for the shipped product unless it says otherwise.")
    if "new" in screen and screen["new"] is not True:
        errs.append(f"{where}: Write true for new on a new or changed screen, or leave it out.")
    return errs


def _validate_options(options, pick, where, pictures, *, allow_small_crop=False, allow_wide_chart=False, is_creative=False):
    errs = []
    if not isinstance(options, list) or not 2 <= len(options) <= OPTIONS_MAX:
        return [f"{where}: options must be a list of 2 to {OPTIONS_MAX}"]
    names = []
    for i, o in enumerate(options, 1):
        if not isinstance(o, dict) or not _text(o.get("name"), BUTTON_MAX):
            errs.append(f"{where}: option {i} needs a name, under {BUTTON_MAX} characters")
            continue
        names.append(o["name"])
        if KEY_NAME.fullmatch(o["name"].strip()):
            errs.append(f'{where}: option {i} is named "{o["name"]}", a key he would have to look up; name it for what '
                        'a tap on it makes happen, like "Keep training"')
        elif NON_CHOICE_OPTION.fullmatch(o["name"].strip()):
            errs.append(
                f'{where}: option {i} ("{o["name"]}") is a hold/revise/decline placeholder, not a second proposal — '
                'every card already has Decline and Chat/Feedback. For a single proposal, omit options so he gets '
                'plain Approve / Decline; only use options when offering 2+ genuinely distinct proposals.'
            )
        if o.get("title") is not None and not _text(o["title"], LABEL_MAX):
            errs.append(f"{where}: option {i}'s title must be under {LABEL_MAX} characters")
        if o.get("image"):
            if not pictures:
                errs.append(f"{where}: a row's options are buttons; put the picture on the row")
            elif not _file(o["image"]):
                errs.append(f"{where}: option {i}: no file at {o['image']}")
            elif not o.get("video"):
                errs += picture_ops.check_image_quality(
                    o["image"], f"{where}: option {i}",
                    allow_small_crop=bool(o.get("small_crop") or allow_small_crop),
                    allow_wide_chart=bool(o.get("wide_chart") or o.get("single_unit") or allow_wide_chart),
                    is_creative=bool(o.get("creative") or is_creative),
                )
        if o.get("video"):
            if not pictures:
                errs.append(f"{where}: a row's options are buttons; put the video on the row")
            elif err := _video_error(o["video"], f"{where}: option {i}"):
                errs.append(err)
        if len(option_button(o)) > BUTTON_MAX:
            errs.append(f"{where}: option {i}'s button must be under {BUTTON_MAX} characters")
    if len(set(names)) != len(names):
        errs.append(f"{where}: each option needs its own name")
    if pick is not None and pick not in names:
        errs.append(f"{where}: pick must be one of the option names: {', '.join(names)}")
    return errs


def _stub(card):
    files = {k: "F0" for k, _, _ in pictures(card)}
    version = {"n": 1, "card": card, "files": files}
    if card.get("video"):
        version["video_url"] = "https://example.com/video"
    videos = {k: "https://example.com/video" for k, _ in embedded_videos(card)}
    if videos:
        version["videos"] = videos
    if entries := journey.entries(card):
        files.update((f"journey:{e}:map", "F0") for e in range(len(entries)))
        version["journey_url"] = "https://example.com/journey"
    return {"id": "AP-0000", "agent": "agent", "deadline": datetime.now(ZoneInfo("UTC")).isoformat(), "status": "pending",
            "versions": [version], "answers": {}}


def evidence_items(evidence):
    """One post per item; a single block of text is one item."""
    if not evidence:
        return []
    return [evidence] if isinstance(evidence, str) else [x for x in evidence if x.strip()]


# ---------- formatting helpers ----------

def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def local(dt):
    return dt.astimezone(ZoneInfo(config.settings()["timezone"]))


def when(dt):
    """'Sun 3:22 pm' in Central."""
    d = local(dt)
    return d.strftime("%a ") + d.strftime("%I:%M %p").lstrip("0").lower()


def clock(dt):
    """'3:22 pm'."""
    return local(dt).strftime("%I:%M %p").lstrip("0").lower()


def header(text):
    text = text if len(text) <= 150 else text[:147] + "..."
    return {"type": "header", "text": {"type": "plain_text", "text": text, "emoji": True}}


SECTION_LENGTH = 2990


def md(text):
    text = text if len(text) <= SECTION_LENGTH else text[:SECTION_LENGTH - 5] + "..."
    return {"type": "section", "text": {"type": "mrkdwn", "text": text}}


def ctx(text):
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


def plain(text, limit=BUTTON_MAX):
    text = str(text)
    return {"type": "plain_text", "text": text if len(text) <= limit else text[:limit - 1] + "…", "emoji": True}


def button(text, value=None, style=None, url=None, action_id=None):
    b = {"type": "button", "text": plain(text), "action_id": action_id or (value or text)[:250]}
    if value:
        b["value"] = value
    if url:
        b["url"] = url
    if style:
        b["style"] = style
    return b


def short_name(name):
    return plain(re.split(r"[:(]", name, maxsplit=1)[0].strip() or name, 40)["text"]


def group_button(rec, n):
    if n == len(rec["versions"]) and (group := rec.get("group")):
        return button(f"All {group['count']} in {short_name(group['name'])}", url=group["url"], action_id="group_page")


def quoted(text):
    return "\n".join("> " + esc(line) if line.strip() else ">" for line in str(text).splitlines())


def quote_block(q):
    label = esc(q.get("label", ""))
    head = f"*{label}:*"
    if q.get("link"):
        head += f" <{q['link']}|{esc(q.get('link_text') or 'open')}>"
    if q.get("note"):
        head += " · " + esc(q["note"])
    return md(head + "\n" + quoted(q.get("text", "")))


def table_block(table):
    cols = table["columns"]
    # Slack refuses the whole card over an empty cell, and a table's corner heading is often left blank.
    rows = [[str(c).strip() or "–" for c in cols]] + table["rows"]
    aligns = table.get("align") or (["left"] + ["right"] * (len(cols) - 1) if len(cols) > 2 else ["left"] * len(cols))
    return {
        "type": "table",
        "column_settings": [{"align": a, "is_wrapped": True} for a in aligns],
        "rows": [[{"type": "raw_text", "text": str(c)} for c in r] for r in rows],
    }


def full_size(text, rec, n, key):
    """A button to one picture at its own resolution. Pictures posted in the thread open there, in Slack's own viewer,
    where they show at full resolution and zoom; a pop-up shrinks every picture to its width (about 500 pixels), so
    a slide or a phone screen in one couldn't be read. An older card's pictures have no link and still open a pop-up."""
    ref = (rec["versions"][n - 1].get("files") or {}).get(key)
    if isinstance(ref, dict) and ref.get("url"):
        return button(text, url=ref["url"], action_id=f"full:{key}")
    return button(text, f"{rec['id']}|{n}|pic:{key}")


def picture(ref, alt, hero=False):
    """An uploaded picture: an older card's file id, or {"id", "url"}. A carousel card's picture only shows when
    named by its URL."""
    f = {"url": ref["url"]} if hero and isinstance(ref, dict) else {"id": ref["id"] if isinstance(ref, dict) else ref}
    return {"type": "image", "slack_file": f, "alt_text": str(alt)[:1900] or "picture"}


def test_tag():
    return ctx("🧪 *TEST card.* Not a real request; it gets deleted after testing.")


def version_label(n):
    return f"v{n}"


def revision_summary(card):
    return card.get("changes") or card.get("answers") or " ".join(card.get("addressed_changes") or [])


# ---------- what happened after the card went up ----------

def answer_line(a, deadline=None, member=None, recorded=None):
    """One row's answer, as the row shows it."""
    at = clock(datetime.fromisoformat(a["at"]))
    where = f" · {esc(a['where'])}" if a.get("where") not in (None, "button", "Approve all", "pop-up") else ""
    if a.get("where") == "deputy":   # the deputy's yes on this row, in the approver's words for it
        where = f" · for you by {esc(a.get('by') or 'your deputy')}"
    if recorded:
        where = f" · {esc(recorded)}{where}"
    elif member:
        where = f" · by {esc(member)}{where}"
    if a["verdict"] == "approved":
        return f"✅ *Approved* {at}{where}"
    if a["verdict"] == "declined":
        return f"❌ *Declined* {at}{where}" + (f": “{esc(a['words'])}”" if a.get("words") else "")
    if a["verdict"] == "chose":
        return f"✅ *{esc(a['choice'])}* · chosen {at}{where}"
    if a["verdict"] == "change":
        by = f" by {esc(member)}" if member else ""
        return f"✏️ *Change asked{by}* {at}: “{esc(a.get('words') or '')}” · the next version comes back here"
    return f"⌛ No answer by {when(deadline) if deadline else at}, so not approved"


def _scope(rec, part):
    return [e for e in rec.get("timeline") or [] if e.get("part") == part]


def pending_lines(rec, part=None):
    """The newest 'next' line and the newest line saying who the card waits on, that nothing has happened after yet.
    It waits on one party at a time, so a 'waiting' line replaces an earlier 'waiting on you' and the other way round.
    And a 'waiting on you' line stops standing once the approver answers after it: his answer is what it waited for.
    Without both, an approved card stayed on his list as waiting on him for a line its agent posted before his yes."""
    version = next((v for v in reversed(rec.get("versions") or []) if "timeline_start" in v), {})
    lines = [e for e in (rec.get("timeline") or [])[version.get("timeline_start", 0):] if e.get("part") == part]
    done_at = rec["done"]["at"] if part is None and rec.get("done") else ""
    answer = ((rec.get("answers") or {}).get(part) if part else rec.get("decision")) or {}
    last_done = max([i for i, e in enumerate(lines) if e["kind"] == "done"] or [-1])
    out = {}
    for i, e in enumerate(lines):
        if i > last_done and e["kind"] in ("next", "on_you", "waiting") and e["at"] > done_at:
            if e["kind"] != "next":
                out.pop("on_you", None)
                out.pop("waiting", None)
            out[e["kind"]] = e
    if "on_you" in out and out["on_you"]["at"] < (answer.get("at") or ""):
        del out["on_you"]
    # A new version puts the card back in front of the approver, so an older "waiting on someone else" line ends.
    revised = max([e["at"] for e in rec.get("events") or [] if e["kind"] == "revised"] or [""])
    if part is None and "waiting" in out and out["waiting"]["at"] < revised:
        del out["waiting"]
    return out


def removed(rec):
    """The approver took the card off his list with Remove: withdrawn, by him rather than its agent."""
    return rec.get("status") == "withdrawn" and bool((rec.get("withdrawn") or {}).get("by"))


def call_on(rec, n):
    """The deputy's call on version n (the newest, where a dry-run call was made again with auto-approval on), or None."""
    return next((c for c in reversed(rec.get("calls") or []) if c["version"] == n), None)


def also_on(rec, n):
    return next((s for s in reversed(rec.get("also", [])) if s["version"] == n and not s.get("closed_at")), None)


def handed(rec):
    send = also_on(rec, len(rec["versions"]))
    return bool(send and send.get("handed") and not (send.get("returned_at") or send.get("handed_back_at"))
                and rec["status"] in ("pending", "question"))


def assigned(send):
    """A hand-off that stays with its person: a named approver's card given to another approver."""
    return bool(send and send.get("handed") and not send.get("return_at"))


def answers_late(rec):
    """A card that closed with no answer at its deadline still takes the approver's answer, as it would have before:
    it keeps its buttons, and its agent is told the answer came late. A set's rows close one by one, each beside rows
    already answered, so a set stays closed."""
    return rec.get("status") == "expired" and not rec["versions"][-1]["card"].get("parts")


def ap_handoff(rec):
    return rec["id"].startswith("AP-")


def responded(rec, send):
    """The teammate's latest response on this version since the hand-off."""
    at = datetime.fromisoformat(send["at"])
    return next((e for e in reversed(rec.get("events", []))
                 if e["kind"] in ("decision", "part", "feedback", "answer", "comment")
                 and e.get("version") == send["version"] and e.get("by") == send["user"]
                 and datetime.fromisoformat(e["at"]) >= at), None)


# How an answer given on the card itself, by its deputy or by the clock says where. Any other place is one an agent
# named when it recorded words said elsewhere, on cards from before `recorded_by` was kept.
GIVEN_HERE = {None, "", "button", "pop-up", "Approve all", "rows", "deputy", "deadline", "Change button in Slack",
              "took back the auto-approval"}
SLACK_LINK = re.compile(r"/archives/[A-Z0-9]+/p([0-9]{10})[0-9]{6}")


def recorded_from(name, whose, where, at):
    """'recorded by Riley from Sam's words at 7:10 am'. A Slack link says when its message was sent."""
    said = ""
    if link := SLACK_LINK.search(where or ""):
        spoken, kept = local(datetime.fromtimestamp(int(link[1]), UTC)), local(datetime.fromisoformat(at))
        day = "" if spoken.date() == kept.date() else f" on {spoken:%b} {spoken.day}"
        said = f"{day} at {clock(spoken)}"
    return f"recorded{f' by {name}' if name else ''} from {whose}'s words{said}"


def recorded(rec, answer):
    """How an answer an agent recorded came to be here, or None for one given on the card, by the deputy or by the
    clock. An answer from before the recorder was kept leaves the name out."""
    answer = answer or {}
    if answer.get("recorded"):
        return answer["recorded"]
    if answer.get("where") in GIVEN_HERE or answer.get("verdict") not in ("approved", "declined", "chose"):
        return None
    return recorded_from(None, teammate(rec, answer) or config.card_target(rec)["approver_name"], None, None)


def teammate(rec, answer):
    """Name another answerer, using the version's saved send name first."""
    n, by, at = answer.get("version"), answer.get("by"), answer.get("at")
    at = datetime.fromisoformat(at) if at else None
    for send in reversed(rec.get("also", [])):
        if send["version"] != n or send["user"] != by:
            continue
        closed = send.get("closed_at")
        if (not at or at >= datetime.fromisoformat(send["at"])) and (
                not closed or at and at <= datetime.fromisoformat(closed)):
            return send["name"]
    if by:
        s = config.settings()
        if s["team_answers_any"] and by != config.card_target(rec)["approver"]:
            if by == s["approver"]:
                return s["approver_name"]
            return next((p["name"] for p in s["team"].values() if p["user"] == by), None)
    return None


def last_reply(rec):
    return next((e for e in reversed(rec.get("events", [])) if e["kind"] in ("feedback", "answer")
                 or e["kind"] == "part" and e["verdict"] == "change"), {})


def auto_approved(rec):
    """Approved for the approver by the deputy, and not taken back."""
    return (rec.get("decision") or {}).get("where") == "deputy" and rec.get("status") in ("approved", "done")


def call_line(rec, n):
    """The deputy's call on a card still waiting on the approver, in one gray line above the footer. A quiet deputy's
    words aren't drawn; where the card went still is."""
    c = call_on(rec, n)
    if not c:
        return None
    quiet = config.deputy_quiet(rec.get("target"))
    if c["call"] == "his":
        said = None if quiet else f"🤖 {esc(c['by'])} left this for you: {esc(c['why'])}"
        sent = None
        send = also_on(rec, n)
        if send and not send.get("handed") and not send.get("skipped"):
            name = esc(send["name"])
            if send.get("handed_back_at"):
                sent = f"{name} handed it back, {clock(datetime.fromisoformat(send['handed_back_at']))}"
            elif send.get("sent_at"):
                sent = f"Also sent to {name}, {clock(datetime.fromisoformat(send['sent_at']))}"
                if send.get("urgent"):
                    sent += ", as urgent"
            elif send.get("send_after"):
                sent = f"Also goes to {name} at {when(datetime.fromisoformat(send['send_after']))}"
            else:
                sent = f"Also goes to {name}"
        line = " · ".join(filter(None, (said, sent)))
        return ctx(line) if line else None
    if c["call"] == "bounce":   # it goes back in either deputy mode, and the line says where the card is
        return ctx(f"↩️ {esc(c['by'])} sent this back to its maker: {esc(c['why'])}")
    if quiet:
        return None
    card = rec["versions"][n - 1]["card"]
    pick = f", taking the card's pick, {esc(card['pick'])}" if card.get("options") and card.get("pick") else ""
    return ctx(f"🤖 Dry run · {esc(c['by'])} would have approved this for you{pick}: {esc(c['why'])}")


def take_back_row(rec, n):
    """The button on an auto-approved card."""
    return {"type": "actions", "block_id": f"ap|{rec['id']}|{n}|takeback",
            "elements": [button("Take it back", f"{rec['id']}|{n}|takeback")]}


def waiting_on(rec):
    """Someone other than the approver the card waits on, until a later line of what happened."""
    if rec.get("status") in ("withdrawn", "done", "declined"):
        return None
    return pending_lines(rec).get("waiting")


def on_you(rec):
    """A condition only the approver can clear, still standing: the card waits on him."""
    if rec.get("status") == "withdrawn":
        return None
    for part in [None] + [e.get("part") for e in rec.get("timeline") or [] if e.get("part")]:
        e = pending_lines(rec, part).get("on_you")
        if e:
            return e
    return None


def status_lines(rec, part=None):
    """The progress lines shown for the card, or for one row: what happened, then what comes next. A row's lines
    sit under its answer, so they carry no check of their own."""
    lines = [status_line(e) for e in _scope(rec, part) if e["kind"] == "done"]
    nxt = pending_lines(rec, part).get("next")
    if nxt:
        lines.append(status_line(nxt))
    return lines


def status_line(entry, *, slack=True):
    kind, text = entry["kind"], entry["text"]
    if kind == "their_answer":
        return f"*Their answer*\n{quoted(text)}" if slack else f"Their answer: {text}"
    label = {"waiting": "Waiting on:", "on_you": "Waiting on you:"}.get(kind)
    if label:
        return f"⏳ *{label}* {esc(text)}" if slack else f"⏳ {label} {text}"
    prefix = "⏳ " if kind == "next" else "" if entry.get("part") else "✅ "
    return prefix + (esc(text) if slack else text)


def their_answer(rec):
    return next((e for e in reversed(rec.get("timeline") or []) if e["kind"] == "their_answer"), None)


# ---------- the card ----------

def hand_menu(rec, n):
    """How a card's approver gives it to someone else: Hand to for the default approver's team, or, on a named
    approver's card, Assign, which opens the pop-up that takes who and a note."""
    if config.assignees(rec):
        return button("Assign", f"{rec['id']}|{n}|assign")
    team = config.settings()["team"]
    if team and rec.get("target") is None:
        base = f"{rec['id']}|{n}|hand"
        return {"type": "overflow", "action_id": base, "options": [
            {"text": plain(f"Hand to {person['name']}", 75), "value": f"{base}:{key}"} for key, person in team.items()]}


def _block_limit(card):
    return BLOCKS_MAX - bool(card.get("meta_audit"))


def card_blocks(rec, n, mode="open"):
    """Blocks for version n of a request.

    mode: "open" (buttons), "final" (answered or closed: the timeline), "replaced" (a later version exists: one line), or
    "handed" (with a teammate), or "view" (the whole card in a pop-up, without buttons).
    """
    v = rec["versions"][n - 1]
    card = v["card"]
    if mode == "final" and (not card.get("parts") or rec.get("reopened")):
        return _final_blocks(rec, n)
    if mode == "replaced":
        return _replaced_blocks(rec, n)
    if mode == "open" and compact_layout(rec):
        blocks = _compact_open_blocks(rec, n)
        if len(blocks) <= _block_limit(card):
            return blocks
    limit = _block_limit(card)
    blocks = _card_blocks(rec, n, mode)
    # Each fact gets a block of its own, for room between them; a card that would pass Slack's limit that way keeps
    # its facts in one block instead.
    if len(blocks) <= limit:
        return blocks
    blocks = _card_blocks(rec, n, mode, origin_quote=False)
    if len(blocks) > limit:
        blocks = _card_blocks(rec, n, mode, compact=True, origin_quote=False)
    if len(blocks) > limit and (card.get("parts") or card.get("meta_audit") or group_button(rec, n)
                                or rec.get("owner") or (mode != "view" and review_link(rec))
                                or (mode in ("open", "handed") and (also_on(rec, n) or call_on(rec, n)))):
        blocks = [b for b in blocks if b["type"] != "divider"]
    if len(blocks) > limit:
        blocks = _fold_adjacent_context(blocks, limit)
    return blocks


def compact_layout(rec):
    return rec.get("target") is not None and config.card_target(rec).get("compact_layout") is True


def _compact_picture(version, comparison):
    card = version["card"]
    files = version.get("files") or {}
    if ref := version.get("image_file_id"):
        return picture(ref, card.get("image_alt") or card["title"])
    if comparison.get("version") == version["n"] and (ref := comparison.get("file")):
        labels = [g["label"] for g in card.get("gallery") or [] if g.get("image")]
        if comparison.get("first_pair"):
            labels = labels[:2]
        return picture(ref, " / ".join(labels))
    for i, entry in enumerate(card.get("gallery") or []):
        if ref := files.get(f"gallery:{i}"):
            return dict(picture(ref, entry["label"]), title=plain(entry["label"], LABEL_MAX))
    for key, ref in files.items():
        if key.startswith("journey:") and key.endswith(":map"):
            return picture(ref, card["title"])


def _section_block(section, *, inline=False):
    lines = [f"*{esc(section['title'])}*"]
    for line in section["lines"]:
        if isinstance(line, str):
            lines.append(esc(line))
        elif isinstance(line, dict):
            lines.append(esc(line["text"]) + (f"  ·  _{esc(line['tag'])}_" if line.get("tag") else ""))
        else:
            lines.append(f"*{esc(line[0])}:* {esc(line[1])}")
    if inline and len(lines) > 1:
        lines[:2] = [f"{lines[0][:-1]}:* {lines[1]}"]
    return md("\n".join(lines))


def _compact_open_blocks(rec, n):
    version = rec["versions"][n - 1]
    card = version["card"]
    blocks = [header(card["title"])]
    if image := _compact_picture(version, rec.get("compact_gallery") or {}):
        blocks.append(image)
    if rec.get("test"):
        blocks.append(test_tag())
    if why := card.get("why"):
        blocks.append(md(f"*Why:* {esc(why)}"))

    summaries = {name_key(section["title"]).rstrip(":?"): section for section in card.get("sections") or []}
    facts = {}
    for label, value in card.get("facts") or []:
        label = str(label)
        key = name_key(label).rstrip(":?")
        fact = {"title": label, "lines": [str(value)]}
        facts.setdefault(key, fact)
        summaries.setdefault(key, fact)
    yes = next((section for label, section in summaries.items()
                if label in ("if you ship it", "if you build it", "if you say yes", "if approved")), None)
    if not yes:
        yes = next((section for label, section in summaries.items() if label.startswith("if you ")
                    and label != "if you say no"), None)
    how_headings = ("how it works", "what changes", "what shoppers see", "what sellers see",
                    "what shoppers would see", "what each tap will do", "what they'll read",
                    "what i'd do", "the new words", "on phones", "what stops a third time")
    how = next((summaries[heading] for heading in how_headings if heading in summaries), None)
    if not how:
        how = next((section for heading, section in summaries.items() if heading.startswith("what changes ")), None)
    if not how:
        first = next(((fact["title"], fact["lines"][0]) for key, fact in facts.items()
                      if key != "if approved" and not key.startswith("if you ")), None)
        if first:
            how = {"lines": [first]}
    if how:
        blocks.append(_section_block(dict(how, title="How it works"), inline=True))
    if yes:
        blocks.append(_section_block(yes, inline=True))
    elif card.get("approves"):
        blocks.append(md(f"*If you say yes:* {esc(card['approves'])}"))

    # The card's quoted words, such as the email a yes sends. One with a button opens from the button row instead.
    blocks += [quote_block(q) for q in card.get("quotes") or [] if not q.get("button")]
    if card.get("items"):
        blocks += _items(card)
    if card.get("parts"):
        blocks += _rows(rec, n, "open", compact=True)
    if opts := card.get("options"):
        if any(o.get("image") or o.get("video") for o in opts):
            blocks += _option_cards(rec, n, "open")
        elif any(o.get("title") for o in opts):
            blocks.append(option_lines(opts, card.get("pick")))
    if waits := waiting_on(rec):
        blocks.append(md(status_line(waits)))
    if reply := last_reply(rec):
        note = textwrap.shorten(reply.get("text") or "", width=150, placeholder="…")
        if note:
            name = teammate(rec, reply)
            label = f"{esc(name)}'s note" if name else "Your note"
            blocks.append(ctx(f"*{label}:* {esc(note)}"))
    elif call := call_line(rec, n):
        note = " ".join(call["elements"][0]["text"].split())
        blocks.append(ctx(textwrap.shorten(note, width=190, placeholder="…")))
    row = _buttons(rec, n)
    if len(row) < ACTIONS_MAX and not answers_late(rec) and (menu := hand_menu(rec, n)):
        row.append(menu)
    if row:
        blocks.append({"type": "actions", "block_id": f"ap|{rec['id']}|{n}", "elements": row})

    footer = _footer(rec, n, "open")
    if link := review_link(rec):
        footer["elements"][0]["text"] += f" · {link}"
    else:
        # A workspace without the dashboard link can still open the complete card.
        blocks.append({"type": "actions", "block_id": "details", "elements": [
            button("See full card", f"{rec['id']}|{n}|see"),
        ]})
    blocks.append(footer)
    return blocks


def _fold_adjacent_context(blocks, limit):
    """Merge trailing single-element context blocks when post-submit notes push a valid card over limit."""
    out = list(blocks)
    i = len(out) - 1
    while len(out) > limit and i > 0:
        if (out[i].get("type") == "context" and out[i - 1].get("type") == "context"
                and len(out[i].get("elements") or ()) == 1 and len(out[i - 1].get("elements") or ()) == 1):
            prev_text = out[i - 1]["elements"][0].get("text", "")
            cur_text = out[i]["elements"][0].get("text", "")
            if len(prev_text) + 1 + len(cur_text) <= EDIT_MAX:
                out[i - 1] = ctx(prev_text + "\n" + cur_text)
                out.pop(i)
                i -= 1
                continue
        i -= 1
    # If an actions row sits between a trailing deputy/handoff context note and the footer
    # context block, fold that trailing context note into the footer while preserving all text and buttons.
    if len(out) > limit and out and out[-1].get("type") == "context" and len(out[-1].get("elements") or ()) == 1:
        actions_idx = max(
            (idx for idx, b in enumerate(out)
             if b.get("type") == "actions"
             and not str(b.get("block_id") or "").endswith("|takeback")),
            default=None,
        )
        if actions_idx is not None:
            for idx in range(len(out) - 2, actions_idx, -1):
                if len(out) <= limit:
                    break
                if out[idx].get("type") == "context" and len(out[idx].get("elements") or ()) == 1:
                    note_text = out[idx]["elements"][0].get("text", "")
                    foot_text = out[-1]["elements"][0].get("text", "")
                    if len(foot_text) + 1 + len(note_text) <= EDIT_MAX:
                        out[-1] = ctx(foot_text + "\n" + note_text)
                        out.pop(idx)
    return out


def _card_blocks(rec, n, mode, compact=False, origin_quote=True, deputy=True):
    card = rec["versions"][n - 1]["card"]
    blocks = [test_tag()] if rec.get("test") else []
    title = card["title"]
    if mode == "handed":
        send = also_on(rec, n)
        blocks.append(header(f"⏳ With {send['name']}: {title}"))
    elif mode == "final":   # a set of rows: the rows are the card, so it stays whole
        blocks.append(header(_final_head(rec, card)))
    else:
        blocks.append(header(title))
    frame = frame_line(rec, card, review=mode != "view")
    request = origin_blocks(rec, include_quote=mode != "final" and origin_quote)
    if frame and request:
        frame["elements"][0]["text"] += "\n" + request[0]["elements"][0]["text"]
    if frame or request:
        blocks.append(frame or request[0])
    if prior := continues(rec["versions"][n - 1]):
        blocks.append(ctx(continues_text(prior)))
    if yes := yes_line(rec, card):
        blocks.append(yes)
    if mode == "handed":
        name = esc(send["name"])
        at = when(datetime.fromisoformat(send["at"]))
        line = f"You {'assigned' if assigned(send) else 'handed'} this to {name}, {at}."
        if assigned(send):
            line += f" It stays with {name}."
            if note := send["handed"].get("note"):
                line += f"\nYour note: {esc(note)}"
        elif response := responded(rec, send):
            at_response = when(datetime.fromisoformat(response["at"]))
            line += f" {name} responded {at_response}, so it stays with {name}."
        else:
            due = when(datetime.fromisoformat(send["return_at"]))
            if send["send_after"] and not send.get("sent_at"):
                at_delivery = when(datetime.fromisoformat(send["send_after"]))
                line += f" It reaches {name} at {at_delivery} and comes back to you {due} if {name} hasn't answered."
            else:
                line += f" It comes back to you {due} if {name} hasn't answered."
        base = f"{rec['id']}|{n}"
        if not config.settings()["team_answers_any"]:
            return blocks + [ctx(line), {"type": "actions", "block_id": f"ap|{base}", "elements": [
                button("Back to me", f"{base}|mine"), button("See the card", f"{base}|see")]}, _footer(rec, n, "open")]
        blocks.append(dict(md(line), accessory=button("Back to me", f"{base}|mine")))
        mode = "open"
    blocks += request[1:]
    if n > 1 and (card.get("changes") or card.get("addressed_changes") or card.get("round_label")
                  or rec["versions"][n - 1].get("reopen_kind")):
        blocks += _version_note(rec, n, card, mode)
    blocks += _proposal(rec, n, mode, compact=compact)
    proposal_end = len(blocks)
    if card.get("why"):
        blocks.append(md(f"*Why:* {esc(card['why'])}"))
    open_ = mode == "open"
    waits = waiting_on(rec)
    if waits and mode != "view":
        blocks.append(md(status_line(waits)))
    blocks += _body(rec, n, mode, compact)
    if mode == "final":
        blocks += _timeline_blocks(rec, card)
    else:
        status = status_lines(rec) if open_ else []
        if status:
            blocks.append(ctx("\n".join(status)))
        if (status or not card.get("parts")) and blocks[-1]["type"] != "divider":
            blocks.append({"type": "divider"})
    links = [button(label, url=url, action_id=f"link{i}") for i, (label, url) in enumerate(card.get("links") or [])] if mode != "final" else []
    if mode != "view" and (group := group_button(rec, n)):
        links.append(group)
    if links:
        blocks.append({"type": "actions", "block_id": "links", "elements": links})
    if open_:
        row = _buttons(rec, n)
        if deputy and len(row) < ACTIONS_MAX and not answers_late(rec) and (menu := hand_menu(rec, n)):
            row.append(menu)
        if row:
            actions = {"type": "actions", "block_id": f"ap|{rec['id']}|{n}", "elements": row}
            opts = card.get("options")
            if opts and not any(o.get("image") or o.get("video") or o.get("title") for o in opts):
                # The buttons are the proposal when the options are just names.
                blocks.insert(proposal_end, actions)
            else:
                blocks.append(actions)
        line = call_line(rec, n) if deputy else None
        if line:
            blocks.append(line)
        send = also_on(rec, n) if deputy else None
        if send and send.get("handed"):
            name = esc(send["name"])
            if send.get("handed_back_at"):
                at = clock(datetime.fromisoformat(send["handed_back_at"]))
                note = f"\n{name}'s note: {esc(send['return_note'])}" if send.get("return_note") else ""
                blocks.append(ctx(f"↩️ {name} handed it back, {at}.{note}"))
            elif send.get("returned_at") and not send.get("returned_by"):
                due = when(datetime.fromisoformat(send["return_at"]))
                blocks.append(ctx("↩️ " + timed_out(rec, name, due)))
    if mode == "final" and auto_approved(rec):
        blocks.append(take_back_row(rec, n))
    blocks.append(_footer(rec, n, mode))
    return blocks


def part_of(rec, card):
    return rec.get("frame", card.get("part_of"))


def stands_for(rec, card):
    return card.get("stands", rec["versions"][0]["card"].get("stands"))


def stands_line(stands):
    stands = stands if isinstance(stands, dict) else {}
    return (f"WHERE HE STANDS (the sender's claim): {stands.get('state', 'not supplied')}; "
            f"whole: {stands.get('whole', 'not supplied')}; his latest: {stands.get('his_latest', 'not supplied')}")


def yes_line(rec, card):
    stands = stands_for(rec, card)
    if _valid_stands(stands) and stands["state"] == "yes-to-the-whole":
        return ctx(_small_trim(f"Your yes: {esc(stands['his_latest'])}"))


def name_key(name):
    return " ".join((name or "").split()).casefold()


def set_pos(rec):
    """ "1 of 3" for a card posted as one of a set, else None."""
    s = rec.get("set")
    return f"{s['n']} of {s['of']}" if s else None


def owner_line(rec, visual=False):
    """Who the card belongs to, as the record names them; nothing when the record names no one."""
    if name := (rec.get("owner") or {}).get("name"):
        return f"Owner *{esc(name)}*" if visual else f"Owner {name}"
    return ""


def signed(rec):
    """How the seat holding the card signs a line it writes in the thread."""
    owner = rec.get("owner") or {}
    return owner.get("by") or owner.get("name") or rec["agent"]


def _subject_link(key, label):
    base = (config.file_settings().get("public_record_url") or "").strip().rstrip("/")
    if base.startswith("https://") and isinstance(key, str) and re.fullmatch(r"[A-Z][A-Z0-9]*-[0-9]+", key):
        return f"<{base}/thing/{key}|{esc(label)}>"
    return esc(label)


def frame_line(rec, card, *, review=False):
    """The owner, decision and process are separate facts."""
    about = card.get("about")
    came = rec.get("from")
    decides = rec.get("decides")
    name = part_of(rec, card)
    identity = " · ".join(filter(None, (owner_line(rec, visual=True), set_pos(rec))))
    head = [identity] if identity else []
    if decides:
        if upkeep := decides.get("upkeep"):
            kinds = {"pay": "pay", "tax": "a tax", "filing": "a filing", "bill": "a bill",
                     "contract": "a contract", "account": "an account"}
            head.append(f"Decides company upkeep · {esc(kinds.get(upkeep, upkeep))}")
        elif decides.get("id"):
            label = f"{decides['title']} · {decides['id']}"
            head.append(f"Decides {_subject_link(decides['id'], label)}")
    elif about:
        label = f"{name} · {about}" if name else about
        head.append(f"Decides {_subject_link(about, label)}")
    elif name:
        head.append(f"Part of {esc(name)}")
    if came:
        process = came["process"]
        label = f"{process['title']} · {process['id']}"
        head.append(f"Process {_subject_link(process['id'], label)} · Stop {came['stop']['place']} · {esc(came['action']['on'])}")
    if review and (link := review_link(rec)):
        if head:
            head[-1] += f" · {link}"
        else:
            head.append(link)
    if head:
        return ctx("\n".join(head))


def origin_blocks(rec, include_quote=True):
    thread = rec.get("thread") or {}
    if not thread.get("link"):
        return []
    requester = thread.get("requester")
    if not requester and thread.get("approver"):
        requester = config.card_target(rec)["approver_name"]
    channel = thread.get("channel_name")
    channel_id = thread.get("channel") or ""
    if requester and channel and channel != channel_id and channel_id[:1] in ("C", "G"):
        label = f"{requester} in #{channel}"
    else:
        label = requester or "Open the thread"
    line = ctx(f"Original request · <{thread['link']}|{esc(label)}>")
    text = thread.get("text")
    if include_quote and text:
        return [line, md(("*You:*\n" if thread.get("approver") else "") + quoted(text))]
    return [line]


def _small_trim(text):
    return text if len(text) <= 1900 else text[:1899] + "…"


def small_blocks(rec):
    n = len(rec["versions"])
    card = rec["versions"][-1]["card"]
    status = rec.get("status")
    waiting = status in ("pending", "question")
    rlink = review_link(rec)
    blocks = [ctx(" · ".join(filter(None, ("Needs your approval", rlink))))] if waiting else []
    blocks.append(md(f"*{esc(card['title'])}*"))
    line = " · ".join(filter(None, (owner_line(rec, visual=True), None if waiting else rlink)))
    if line:
        blocks.append(ctx(line))
    if prior := continues(rec["versions"][-1]):
        blocks.append(ctx(continues_text(prior)))
    if waiting:
        quotes = card.get("quotes") or [q for part in card.get("parts") or [] for q in part.get("quotes") or []]
        quote = next((q for q in quotes if q.get("edit")), None) or (quotes[0] if quotes else None)
        if quote:
            text = quote["text"]
            text = text[:299].rstrip() + "…" if len(text) > 300 else text
            blocks.append(md(quoted(text)))
        blocks.append(ctx(_small_trim(f"Your approval covers {esc(card['approves'])}")))
        if not any(card.get(shape) for shape in SHAPES):
            row = [b for b in _buttons(rec, n) if b.get("value", "").rsplit("|", 1)[-1] in ("approve", "change", "edit", "decline")]
            if row:
                blocks.append({"type": "actions", "block_id": f"ap|{rec['id']}|{n}|small", "elements": row})
    else:
        state = _small_state(rec)
        if state:
            blocks.append(ctx(_small_trim(state)))
        if status != "revising":
            updates = [e for e in rec.get("timeline") or [] if e.get("text")]
            if rec.get("done"):
                updates.append(dict(rec["done"], kind="done"))
            if updates:
                latest = max(updates, key=lambda e: e["at"])
                blocks.append(ctx(_small_trim(esc(latest["text"]))))
    version = f" · version {n}" if n > 1 else ""
    blocks.append(ctx(f"<{rec['link']}|{rec['id']}>{version} · The full card is in #approvals"))
    return blocks


def _small_state(rec):
    d = rec.get("decision") or {}
    who = esc(config.card_target(rec)["approver_name"])
    status = rec.get("status")
    if status == "done" and rec.get("done"):
        return f"✅ Done {when(datetime.fromisoformat(rec['done']['at']))}"
    if rec.get("taken_back"):
        at = when(datetime.fromisoformat(rec["taken_back"]["at"]))
        return f"↩️ Auto-approval taken back by {who}, {at}"
    if auto_approved(rec):
        at = when(datetime.fromisoformat(d["at"]))
        return f"🤖 Approved for you by {esc(d['by'])}, {at}"
    if status in ("approved", "declined"):
        mark, verb = ("✅", "Picked" if d.get("choice") else "Approved") if status == "approved" else ("❌", "Declined")
        at = when(datetime.fromisoformat(d["at"])) if d.get("at") else ""
        member = teammate(rec, d)
        kept = recorded(rec, d)
        line = f"{mark} {verb}{f', {esc(kept)}' if kept else f' by {esc(member) if member else who}'}, {at}"
        items = rec["versions"][-1]["card"].get("items") or []
        if d.get("items") is not None and items:
            held = [item_name(it) for i, it in enumerate(items, 1) if i not in d["items"]]
            line += f" · {len(d['items'])} of {len(items)}" + (f" · held back: {esc(', '.join(held))}" if held else "")
        return line
    if status == "expired":
        return f"⌛ No answer by {when(datetime.fromisoformat(rec['deadline']))}, so not approved."
    if status == "withdrawn":
        w = rec.get("withdrawn") or {}
        at = when(datetime.fromisoformat(w["at"])) if w.get("at") else ""
        return (f"🗑️ Removed from your list by {who}, {at}. Nothing still waiting on it was approved." if removed(rec)
                else f"↩️ Withdrawn {at}: {esc(w.get('text') or '')}")
    if status == "revising":
        e = last_reply(rec)
        line = "A revision is in progress"
        if e:
            member = teammate(rec, e)
            line += f" · {esc(member) if member else who} replied, {when(datetime.fromisoformat(e['at']))}"
        return line
    return esc(status or "")


def hand_actions(rec, send):
    value = f"{rec['id']}|{send['version']}"
    approver = config.card_target(rec)["approver_name"]
    buttons = [button(f"Send to {approver}", value + "|send_to_approver")]
    if not send.get("snoozed_count") and not responded(rec, send):
        buttons.append(button("+1 workday (1 left)", value + "|snooze_handoff"))
    return {"type": "actions", "block_id": f"ap|{value}|handoff", "elements": buttons}


def hand_warning_blocks(entries):
    if not entries:
        return [md("These approvals no longer need your attention here.")]
    approver = esc(config.card_target(entries[0][0])["approver_name"])
    blocks = [md(f"*Approvals coming due*\nThese go back to {approver} at the times below if still unanswered.")]
    for rec, send in entries:
        due = datetime.fromisoformat(send["return_at"])
        local_time = f"<!date^{int(due.timestamp())}^{{date_short_pretty}} at {{time}}|{when(due)}>"
        blocks.extend([md(f"<{rec['link']}|{rec['id']}> · {esc(rec['title'])}\nReturns {local_time}"),
                       hand_actions(rec, send)])
    return blocks


def also_blocks(rec, send):
    n = send["version"]
    owner = owner_line(rec, visual=True)
    approver = esc(config.card_target(rec)["approver_name"])
    rlink = review_link(rec)
    link = ctx(f"<{rec['link']}|Open it in #approvals>" + (f" · {rlink}" if rlink else ""))
    if send.get("closed_at"):
        name = esc(send["closed_for"])
        state = (f"{approver} handed this card to you: it comes as a new message." if send["closed_for"] == send["name"]
                 else f"{approver} handed this card to {name}.")
    elif n != len(rec["versions"]):
        state = "A newer version replaced this one."
    elif send.get("handed_back_at"):
        at = when(datetime.fromisoformat(send["handed_back_at"]))
        if send.get("handed") and ap_handoff(rec) and "return_note" in send:
            blocks = [header(rec["versions"][n - 1]["card"]["title"]),
                      ctx("\n".join(filter(None, (owner, f"↩️ Sent to {approver}, {at}."))))]
            if send["return_note"]:
                blocks.append(ctx(f"Your note: {esc(send['return_note'])}"))
            return [*blocks, link]
        state = f"↩️ You handed it back to {approver}, {at}"
    elif (send.get("handed") or send.get("sent_at")) and rec["status"] in ("pending", "question"):
        last = f"{approver} has this card too. Whoever answers first has answered."
        if send.get("handed"):
            first = ctx(f"{approver} handed you this card. It's yours to answer.")
            end = []
            if assigned(send):
                note = send["handed"].get("note")
                first = md(f"<@{send['user']}> {approver} assigned you this card. It's yours to answer."
                           + (f"\n{quoted(note)}" if note else ""))
                if not send.get("returned_at"):
                    last = "It stays with you."
            elif not send.get("returned_at") and not responded(rec, send):
                due = when(datetime.fromisoformat(send["return_at"]))
                last = f"If it's still waiting at {due}, it goes back to {approver}."
        else:
            intro = f"You can answer this card for {approver} too."
            if send.get("outside_hours"):
                intro += "\nSent outside your working hours because it can't wait for morning."
            first = ctx(intro)
            end = [md(f"*Why you:* {esc(send['why'])}")]
        if send.get("handed") and ap_handoff(rec) and not assigned(send):
            if not send.get("returned_at"):
                end.append(hand_actions(rec, send))
        else:
            end.append({"type": "actions", "block_id": f"ap|{rec['id']}|{n}|notmine", "elements": [
                button("Not mine", f"{rec['id']}|{n}|notmine")]})
        end.append(ctx(f"{last} · <{rec['link']}|Open it in #approvals>"))
        blocks = _card_blocks(rec, n, "open", origin_quote=False, deputy=False)
        room = BLOCKS_MAX - 1 - len(end)
        if len(blocks) > room:
            blocks = _card_blocks(rec, n, "open", compact=True, origin_quote=False, deputy=False)
        if len(blocks) > room:
            blocks = [b for b in blocks if b["type"] != "divider"]
        if len(blocks) > room:
            footer = blocks.pop()["elements"][0]["text"]
            end[-1]["elements"][0]["text"] = footer + "\n" + end[-1]["elements"][0]["text"]
        if len(blocks) > room and not send.get("handed"):
            end[0]["accessory"] = end.pop(1)["elements"][0]
        return [first, *blocks, *end]
    else:
        state = _small_state(rec)
    blocks = [header(rec["versions"][n - 1]["card"]["title"])]
    if receipt := "\n".join(filter(None, (owner, _small_trim(state)))):
        blocks.append(ctx(receipt))
    return blocks + [link]


def learning_dm_blocks(rec, open_):
    """The leader's direct message copy of a learning card: the card's words, its yes and no while it can be answered,
    and what became of it after. A change is a reply there, which its deputy hears, so there is no button for one."""
    n = len(rec["versions"])
    card = rec["versions"][-1]["card"]
    blocks = _card_blocks(rec, n, "view", origin_quote=False, deputy=False)[:-1]   # all but the footer
    if not open_:
        return [header(_final_head(rec, card)), *blocks[1:], *_timeline_blocks(rec, card)]
    row = [b for b in _buttons(rec, n) if b.get("value", "").rsplit("|", 1)[-1] in ("approve", "decline")]
    return [md("*One new learning for you*"), *blocks,
            {"type": "actions", "block_id": f"ap|{rec['id']}|{n}|deputy", "elements": row},
            ctx("Reply here to change it.")]


def _replaced_blocks(rec, n):
    """A version a later one replaced shrinks to one line, so the thread holds one whole card, the newest, and what's
    new is plain to see. The version as it was opens from its button."""
    blocks = [test_tag()] if rec.get("test") else []
    where = "below" if rec["versions"][-1].get("copy_ts") else "at the top"
    v = rec["versions"][n - 1]
    text = (_settled_receipt(v) if v.get("settled_status") else
            f"{version_label(n)}, replaced by {version_label(len(rec['versions']))} {where}.")
    if rlink := review_link(rec):
        text += f" · {rlink}"
    line = md("\n".join(filter(None, (text, owner_line(rec, visual=True)))))
    line["accessory"] = button(f"See {version_label(n)}", f"{rec['id']}|{n}|see")
    return blocks + [line]


def _settled_receipt(version):
    state = version["settled_status"]
    decision = version.get("decision") or {}
    detail = version.get("done") if state == "done" else version.get("withdrawn") if state == "withdrawn" else decision
    at = f" · {when(datetime.fromisoformat(detail['at']))}" if detail and detail.get("at") else ""
    label = version.get("round_label") or version["card"].get("round_label")
    name = f" · {esc(label)}" if label else ""
    outcome = {"approved": "Approved", "done": "Approved and done", "declined": "Declined",
               "withdrawn": "Withdrawn", "expired": "Expired without an answer"}[state]
    pick = f" ({esc(decision['choice'])})" if decision.get("choice") else ""
    return f"*{version_label(version['n'])}*{name} · {outcome}{pick}{at}"


def _version_note(rec, n, card, mode):
    """What changed, the approver's words that led to it, and a button to the version before."""
    v = rec["versions"][n - 1]
    label = v.get("round_label") or card.get("round_label")
    addressed = card.get("addressed_changes")
    if v.get("reopen_kind") or label or addressed:
        head = f"🔄 *Version {n}*" + (f" · {esc(label)}" if label else "")
        note = md(head)
        if mode != "view":
            note["accessory"] = button(f"See {version_label(n - 1)}", f"{rec['id']}|{n - 1}|see")
        lines = [f"• {esc(line.strip())}" for line in addressed] if addressed else [bullets(esc(revision_summary(card)))]
        out = [note]
        section = "*What Changed Since Your Last Note*"
        for line in lines:
            if len(section) + 1 + len(line) > 2990:
                out.append(md(section))
                section = line
            elif line:
                section += "\n" + line
        out.append(md(section))
        prior = [version for version in rec["versions"][:n - 1] if version.get("settled_status")]
        if prior:
            out.append(md("*Prior decisions*\n" + "\n".join(_settled_receipt(version) for version in prior[-3:])))
        return out
    prev_at = rec["versions"][n - 2].get("posted_at") or ""
    said = [e for e in rec.get("events") or [] if e["kind"] in ("feedback", "answer") and e["at"] >= prev_at and e.get("text")]
    note = md(f"🔄 *Version {n}* · {esc(card['changes'])}")
    if mode != "view":   # a pop-up can't open another
        note["accessory"] = button(f"See {version_label(n - 1)}", f"{rec['id']}|{n - 1}|see")
    out = [note]
    if said:
        out.append(md(quoted(said[-1]["text"])))
    return out


def _proposal(rec, n, mode, compact=False):
    card = rec["versions"][n - 1]["card"]
    blocks = []
    if mode != "final":   # A closed set keeps its rows and their answers.
        scope = [f"*{label}:* {esc(card[key])}" for label, key in (
            ("Your yes covers", "approves"), ("It doesn't cover", "does_not_approve")) if card.get(key)]
        if scope:
            blocks.append(md("\n".join(scope)))
    if audit := card.get("meta_audit"):
        blocks.append(md(f"*{META_ACTIONS[audit['action']]} · {esc(audit['money_badge'])}*\n{esc(audit['scope_crumb'])}"))
    head = ([f"👤 *From {esc(card['from'])}*"] if card.get("from") else []) + (
        [f"*To:* {esc(recipients_line(card))}"] if card.get("recipients") else [])
    if head:
        blocks.append(md("\n".join(head)))
    for q in card.get("quotes") or []:
        if not q.get("button"):
            blocks.append(quote_block(q))
    if card.get("table"):
        blocks.append(table_block(card["table"]))
    blocks.extend(_section_block(section) for section in card.get("sections") or [])
    if opts := card.get("options"):
        if any(o.get("image") or o.get("video") for o in opts):
            blocks += _option_cards(rec, n, mode)
        elif mode != "open" or any(o.get("title") for o in opts):
            blocks.append(option_lines(opts, card.get("pick")))
    if card.get("items"):
        decision = rec["versions"][n - 1].get("decision") if mode == "view" else (
            rec.get("decision") if mode == "final" else None)
        blocks += _items(card, decision)
    if card.get("parts"):
        blocks += _rows(rec, n, mode, compact=compact)
    return blocks


def _body(rec, n, mode, compact=False):
    v = rec["versions"][n - 1]
    card = v["card"]
    blocks = _meta_audit_blocks(rec, n, compact) if card.get("meta_audit") else []
    if v.get("image_file_id"):
        label = "The video's first frame: play it below" if card.get("video") else (card.get("image_alt") or card["title"])
        blocks.append(dict(picture(v["image_file_id"], card.get("image_alt") or card["title"]), title=plain(label, 1900)))
    if v.get("video_url"):
        blocks.append(md(f"▶️ *<{v['video_url']}|Play the video>*" + (f" · {esc(card['video_note'])}" if card.get("video_note") else "")))
    blocks += _journey(rec, n)
    blocks += _gallery(rec, n, stacked=mode == "view")
    blocks.append({"type": "divider"})
    facts = [f"*{esc(k)}*\n{bullets(esc(val))}" for k, val in card["facts"]]
    if compact:
        facts = ["\n".join(f"*{esc(k)}:* {esc(val)}" for k, val in card["facts"])]
    for fact in facts:
        # Show every selected step, even on a long or compact withdrawal card.
        if card.get("job_withdrawal") or card.get("if_declined"):
            while len(fact) > SECTION_LENGTH:
                split = fact.rfind(" ", 0, SECTION_LENGTH)
                if split <= 0:
                    split = SECTION_LENGTH
                blocks.append(md(fact[:split]))
                fact = fact[split:].lstrip()
        blocks.append(md(fact))
    return blocks


def _meta_audit_blocks(rec, n, compact):
    version = rec["versions"][n - 1]
    audit = version["card"]["meta_audit"]
    blocks = [
        md(f"*Thesis:* {esc(audit['thesis'])}\n*Rule:* {esc(audit['rule'])}"),
        {"type": "section", "fields": [
            plain(f"{tile['k']}\n{tile['v']}\n{tile['sub']}\n{tile['why']}"
                  + (f" · {tile['tag']}" if tile.get("tag") else ""), 2000)
            for tile in audit["tiles"]
        ]},
        md("*Ads included*"),
    ]
    files, videos = version.get("files") or {}, version.get("videos") or {}
    for i, ad in enumerate(audit["ads_included"]):
        text = (f"*{ad['status']} · {esc(ad['name'])}*\n{esc(ad['ad_set'])} · {esc(ad['format'])}"
                f"\n{esc(ad['why_included'])}")
        if ad.get("metrics"):
            text += f"\n{esc(ad['metrics'])}"
        keys = [f"meta_ad:{i}:{m}" for m in range(len(meta_ad_media(ad)))]
        clips = [f"<{videos[key + ':video']}|Play clip {m}>" for m, key in enumerate(keys, 1) if videos.get(key + ":video")]
        if clips:
            text += "\n" + " · ".join(clips)
        blocks.append(md(text))
        if not compact and (ref := next((files[key] for key in keys if files.get(key)), None)):
            blocks.append(picture(ref, ad["name"]))

    table = audit["table"]
    caption = f" · {esc(table['caption'])}" if table.get("caption") else ""
    rows = [table["columns"], *table["rows"][:2]]
    lines = [" | ".join(esc(plain(cell, 80)["text"]) for cell in row) for row in rows]
    if (highlight := table.get("highlight_row")) is not None and highlight + 1 < len(lines):
        lines[highlight + 1] = f"*{lines[highlight + 1]}*"
    digest = "\n".join(lines)
    settings = config.file_settings()
    url = settings.get("public_record_url") or settings.get("record_url")
    full = "Full proof table on Pod Base"
    if url:
        full = f"<{url.rstrip('/')}/#/thing/{rec['id']}|{full}>"
    blocks.append(md(f"*Proof table*{caption}\n{plain(digest, 1900)['text']}\n{full}"))
    return blocks


def _journey(rec, n):
    """One map per user, followed by a link to the full-size journey."""
    v = rec["versions"][n - 1]
    files = v.get("files") or {}
    out = []
    for e, entry in enumerate(journey.entries(v["card"])):
        if ref := files.get(f"journey:{e}:map"):
            who = entry["who"]
            out.append(dict(picture(ref, who), title=plain(who, 1900)))
    if url := v.get("journey_url"):
        out.append({"type": "actions", "block_id": "journey", "elements": [button("See it big", url=url, action_id="journey_page")]})
    return out


def _gallery(rec, n, stacked=False):
    """One item full width with its label; several as a carousel, each fitted to its card with a button that
    opens it full size. A pop-up can't hold a carousel, so there they stack."""
    v = rec["versions"][n - 1]
    card = v["card"]
    files, videos = v.get("files") or {}, v.get("videos") or {}
    shown = [(i, g) for i, g in enumerate(card.get("gallery") or [])
             if files.get(f"gallery:{i}") or videos.get(f"gallery:{i}")]
    if len(shown) == 1 or (stacked and shown):
        out = []
        for i, g in shown:
            key = f"gallery:{i}"
            if files.get(key):
                out.append(dict(picture(files[key], g["label"]), title=plain(g["label"], 1900)))
                extra = ([esc(g["note"])] if g.get("note") else []) + ([f"▶️ *<{videos[key]}|Play it>*"] if videos.get(key) else [])
                if extra:
                    out.append(ctx(" · ".join(extra)))
            else:
                line = f"*{esc(g['label'])}*\n▶️ *<{videos[key]}|Play it>*" + (f" · {esc(g['note'])}" if g.get("note") else "")
                out.append(md(line))
        return out
    if not shown:
        return []
    slides = []
    for i, g in shown:
        key = f"gallery:{i}"
        # A card's title is cut to one line; its body and subtext wrap, so the label (which says real or mock, which
        # phone and build) goes in the body.
        c = {"type": "card", "block_id": f"g{i}",
             "body": {"type": "mrkdwn", "text": f"*{esc(g['label'])}*"[:NOTE_MAX]}}
        if files.get(key):
            c["hero_image"] = picture(files.get(key + ":card") or files[key], g["label"], hero=True)
        if g.get("note"):
            c["subtext"] = {"type": "mrkdwn", "text": esc(g["note"])[:NOTE_MAX]}
        actions = []
        if files.get(key):
            actions.append(full_size("Full size", rec, n, key))
        if videos.get(key):
            actions.append(button("▶ Play it", url=videos[key], action_id=f"play{i}"))
        if actions:
            c["actions"] = actions
        slides.append(c)
    return [{"type": "carousel", "block_id": "gallery", "elements": slides}]


def _option_cards(rec, n, mode):
    """Options with pictures or videos, side by side, each with its own button and the sender's pick marked."""
    v = rec["versions"][n - 1]
    card, files, videos = v["card"], v.get("files") or {}, v.get("videos") or {}
    slides = []
    for i, o in enumerate(card["options"]):
        key = f"option:{i}"
        c = {"type": "card", "block_id": f"o{i}", "body": {"type": "mrkdwn", "text": (f"*{esc(o['name'])}*" + (f" · {esc(o['title'])}" if o.get("title") else ""))[:NOTE_MAX]}}
        if files.get(key):
            c["hero_image"] = picture(files.get(key + ":card") or files[key], o.get("title") or o["name"], hero=True)
        if o["name"] == card.get("pick"):
            c["subtitle"] = {"type": "mrkdwn", "text": "🔹 *Our pick*"}
        if o.get("note"):
            c["subtext"] = {"type": "mrkdwn", "text": esc(o["note"])[:NOTE_MAX]}
        c["actions"] = [button(option_button(o), f"{rec['id']}|{n}|pick:{i}", "primary" if o["name"] == card.get("pick") else None)] if mode == "open" else []
        if files.get(key):
            c["actions"].append(full_size("Full size", rec, n, key))
        if videos.get(key):
            c["actions"].append(button("▶ Play it", url=videos[key], action_id=f"oplay{i}"))
        if not c["actions"]:
            del c["actions"]
        slides.append(c)
    if mode == "view":   # a pop-up can't hold a carousel
        out = []
        for i, o in enumerate(card["options"]):
            key = f"option:{i}"
            if files.get(key):
                out.append(dict(picture(files[key], o["name"]), title=plain(f"{o['name']} · {o.get('title') or ''}", 1900)))
                if videos.get(key):
                    out.append(ctx(f"▶️ *<{videos[key]}|Play it>*"))
            elif videos.get(key):
                line = (f"*{esc(o['name'])}*" + (" · our pick" if o["name"] == card.get("pick") else "")
                        + (f": {esc(o['title'])}" if o.get("title") else "")
                        + f"\n▶️ *<{videos[key]}|Play it>*" + (f" · {esc(o['note'])}" if o.get("note") else ""))
                out.append(md(line))
            else:
                line = (f"*{esc(o['name'])}*" + (" · our pick" if o["name"] == card.get("pick") else "")
                        + (f": {esc(o['title'])}" if o.get("title") else ""))
                out.append(md(line))
        return out
    return [{"type": "carousel", "block_id": "options", "elements": slides}]


def _items(card, decision=None):
    chosen = set(decision["items"]) if decision and decision.get("items") is not None else None
    lines = []
    for i, it in enumerate(card["items"], 1):
        name, detail = (it, None) if isinstance(it, str) else it
        line = f"{i}. *{esc(name)}*" + (f" · {esc(detail)}" if detail else "")
        lines.append(line if chosen is None or i in chosen else f"~{line}~ · held back")
    return [md("\n".join(lines[k:k + 25])) for k in range(0, len(lines), 25)]


def _rows(rec, n, mode, compact=False):
    """A set: each row with its own answer."""
    v = rec["versions"][n - 1]
    card, files, videos = v["card"], v.get("files") or {}, v.get("videos") or {}
    prev = rec["versions"][n - 2]["card"].get("parts") or [] if n > 1 else []
    prev_by_id = {part_id(p, j): p for j, p in enumerate(prev, 1)}
    current = n == len(rec["versions"]) and not rec.get("reopened")
    answers = (rec.get("answers") if current else v.get("answers")) or {}
    if mode not in ("open", "final", "view"):
        answers = {}
    deadline = datetime.fromisoformat(rec["deadline"])
    out = [] if compact else [{"type": "divider"}]
    for j, p in enumerate(card["parts"], 1):
        pid = part_id(p, j)
        a = answers.get(pid)
        new = n > 1 and prev_by_id.get(pid) != p
        title = re.sub(rf"^{j}\s*[.·:)]\s*", "", p["title"])   # the card numbers its rows; drop a number the agent wrote too
        text = f"{'🆕 ' if new else ''}*{j} · {esc(title)}*" + (f"\n{esc(p['note'])}" if p.get("note") else "")
        if videos.get(f"part:{j}"):
            text += f"\n▶️ *<{videos[f'part:{j}']}|Play video>*"
        under = ([answer_line(a, deadline if current else None, teammate(rec, a), recorded(rec, a))] if a else [])
        if current:
            under += status_lines(rec, pid)
        if compact and under:
            text += "\n" + "\n".join(under)
        sec = md(text)
        if files.get(f"part:{j}"):
            sec["accessory"] = picture(files[f"part:{j}"], p["title"])
        out.append(sec)
        out += [quote_block(q) for q in p.get("quotes") or []]   # the row's own words, right above its buttons
        if p.get("options") and (mode == "view" or any(o.get("title") for o in p["options"])):
            out.append(option_lines(p["options"], p.get("pick")))
        if under and not compact:
            out.append(ctx("\n".join(under)))
        if not a and mode == "open":
            if p.get("options") and p.get("pick"):
                out.append(ctx(f"🔹 *Our pick:* {esc(p['pick'])}"))
            out.append({"type": "actions", "block_id": f"ap|{rec['id']}|{n}|p{j}", "elements": _row_buttons(rec, n, j, p)})
        if not compact:
            out.append({"type": "divider"})
    return out


def _row_buttons(rec, n, j, p):
    v = rec["versions"][n - 1]
    card = v["card"]
    change = card.get("change_label") or ("Request Changes" if v.get("reopen_kind") else None)
    no = p.get("no_label") or ("Decline" if v.get("reopen_kind") else None)
    base = f"{rec['id']}|{n}|p{j}"
    if p.get("options"):
        row = [button(option_button(o), f"{base}:pick:{i}", "primary" if o["name"] == p.get("pick") else None)
               for i, o in enumerate(p["options"])]
        if change and v.get("reopen_kind"):
            row.append(button(change, f"{base}:change"))
        if no:
            row.append(button(no, f"{base}:decline", "danger"))
        return row
    row = [button(p.get("yes_label") or card.get("yes_label") or "Approve", f"{base}:approve", "primary")]
    if change:
        row.append(button(change, f"{base}:change"))
    row.append(button(p.get("no_label") or card.get("no_label") or no or "No", f"{base}:decline", "danger"))
    if (rec["versions"][n - 1].get("files") or {}).get(f"part:{j}"):
        row.append(full_size("See it", rec, n, f"part:{j}"))
    return row


def open_rows(rec, card=None):
    """(j, part) of each row still waiting on an answer."""
    card = card or rec["versions"][-1]["card"]
    answers = rec.get("answers") or {}
    return [(j, p) for j, p in enumerate(card.get("parts") or [], 1) if part_id(p, j) not in answers]


def timed_out(rec, name, due):
    """What the person this was handed to didn't answer in time. On a part-answered card that is only the rows left."""
    parts, left = rec["versions"][-1]["card"].get("parts") or [], open_rows(rec)
    if not 0 < len(left) < len(parts):
        return f"{name} hadn't answered by {due}, so it's back with you."
    names = " and ".join(f"“{esc(p['title'])}”" for _, p in left)
    return f"The rest of this is answered. {name} hadn't answered {names} by {due}, so that's back with you."


def approve_all_rows(rec):
    """The rows Approve all covers: plain yes-or-no rows still open, never a row that needs its own yes."""
    return [(j, p) for j, p in open_rows(rec) if not p.get("options") and not p.get("own_yes")]


def _buttons(rec, n):
    """The card's own buttons: a yes and a no, a pick, or a batch; for a set, Approve all."""
    v = rec["versions"][n - 1]
    card = v["card"]
    t = TYPES[card["type"]]
    base = f"{rec['id']}|{n}"
    reads = [button(q["button"], f"{base}|read:{i}") for i, q in enumerate(card.get("quotes") or []) if q.get("button")]
    if card.get("parts"):
        rows = approve_all_rows(rec)
        return ([button(f"Approve all {len(rows)}", f"{base}|all", "primary")] if len(rows) >= 2 else []) + reads
    row = []
    if card.get("options"):
        if not any(o.get("image") or o.get("video") for o in card["options"]):
            row = [button(option_button(o), f"{base}|pick:{i}", "primary" if o["name"] == card.get("pick") else None)
                   for i, o in enumerate(card["options"])]
    else:
        yes_style = t.get("yes_style", "primary")
        row.append(button(card.get("yes_label") or t["yes"], f"{base}|approve", yes_style))
        if card.get("items"):
            row.append(button("Pick which", f"{base}|items"))
    change = card.get("change_label") or ("Request Changes" if v.get("reopen_kind") else None)
    if change:
        row.append(button(change, f"{base}|change"))
    if editable_quote(card) is not None:
        row.append(button("Edit the words", f"{base}|edit"))
    row += reads
    no = card.get("no_label") or ("Decline" if v.get("reopen_kind") else None if card.get("options") else t["no"])
    if no:
        row.append(button(no, f"{base}|decline", "danger" if t.get("yes_style") != "danger" else None))
    return row


def open_ended(rec):
    """A card of a type that doesn't close on a leader who hasn't answered."""
    return TYPES.get(rec.get("type"), {}).get("open_ended", False)


def _footer(rec, n, mode):
    card = rec["versions"][n - 1]["card"]
    base = f"{rec['id']} · {version_label(n)}"
    if mode == "open":
        by = when(datetime.fromisoformat(rec["deadline"]))
        late = f"With no answer by {by}, {esc(card['if_no_answer'])}" if card.get("if_no_answer") else f"No answer by {by} means no"
        if open_ended(rec):
            late = "It waits for an answer"
        if answers_late(rec):
            late = f"⌛ No answer by {by}, so not approved · An answer now still counts, and its agent hears it came late"
        return ctx(f"{base} · {late} · 💬 Reply in the thread")
    return ctx(f"💬 Reply in the thread with anything else · {base}")


# ---------- the card after it's answered or closed ----------

def _verdict(rec):
    return "withdrawn" if rec.get("status") == "withdrawn" else (rec.get("decision") or {}).get("verdict")


def _final_head(rec, card):
    if rec.get("reopened") and rec["status"] == "revising":
        return f"Reopened, waiting for a new version: {card['title']}"
    verdict = _verdict(rec)
    d = rec.get("decision") or {}
    kept = recorded(rec, d)
    member = None if kept else teammate(rec, d)   # the line under it says who recorded whose words
    if verdict in ("approved", None) and rec.get("headline"):
        return f"✅ {member} approved: {rec['headline']}" if member else f"✅ {rec['headline']}"
    if auto_approved(rec):
        return f"🤖 Auto-approved: {card['title']}"
    if rec.get("taken_back"):
        return f"↩️ You took it back: {card['title']}"
    if verdict == "approved" and d.get("choice"):
        return f"✅ Picked {d['choice']}" if kept else f"✅ {member or 'You'} picked {d['choice']}"
    if verdict == "approved" and d.get("items") is not None and len(d["items"]) < len(card.get("items") or []):
        verb = f"{member} approved" if member else "Approved"
        return f"✅ {verb} {len(d['items'])} of {len(card['items'])}: {card['title']}"
    if removed(rec):
        return f"🗑️ Removed: {card['title']}"
    mark = {"approved": "✅", "declined": "❌", "expired": "⌛", "withdrawn": "↩️"}.get(verdict, "✅")
    prefix = {"approved": "Approved: ", "declined": "Declined: ", "expired": "No answer: ", "withdrawn": "Withdrawn: "}.get(verdict, "")
    if member and verdict in ("approved", "declined"):
        prefix = f"{member} {verdict}: "
    return f"{mark} {prefix}{card['title']}"


def _final_blocks(rec, n):
    """An answered card collapses to what happened and what's next; the card as asked opens from a button."""
    card = rec["versions"][n - 1]["card"]
    blocks = [test_tag()] if rec.get("test") else []
    blocks.append(header(_final_head(rec, card)))
    if frame := frame_line(rec, card, review=True):
        blocks.append(frame)
    if prior := continues(rec["versions"][n - 1]):
        blocks.append(ctx(continues_text(prior)))
    if yes := yes_line(rec, card):
        blocks.append(yes)
    blocks += origin_blocks(rec, include_quote=False)
    if rec.get("reopened") and rec["versions"][n - 1].get("settled_status"):
        blocks.append(md(_settled_receipt(rec["versions"][n - 1])))
    blocks += _timeline_blocks(rec, card)
    if card.get("offer") and _verdict(rec) == "approved":
        blocks += _offer_blocks(rec, n, card)
    see = [button("See the card", f"{rec['id']}|{n}|see")]
    if group := group_button(rec, n):
        see.append(group)
    if auto_approved(rec):
        see += take_back_row(rec, n)["elements"]
    blocks.append({"type": "actions", "block_id": f"ap|{rec['id']}|{n}|see", "elements": see})
    blocks.append(_footer(rec, n, "final"))
    return blocks


def decision_line(rec, card):
    d = rec.get("decision") or {}
    member = teammate(rec, d)
    who = esc(member or config.card_target(rec)["approver_name"])
    where = f" · {esc(d['where'])}" if d.get("where") not in (None, "button", "pop-up", "rows") else ""
    at = when(datetime.fromisoformat(d["at"])) if d.get("at") else ""
    verdict = _verdict(rec)
    kept = recorded(rec, d)
    by = f", {esc(kept)}" if kept else f" by {who}"
    approval = next((c for c in reversed(rec.get("calls") or []) if c["call"] == "approve" and c["live"]), None)
    if rec.get("taken_back") and approval:
        tb = rec["taken_back"]
        return (f"↩️ Auto-approval taken back by {who}, {when(datetime.fromisoformat(tb['at']))}. "
                f"{esc(approval['by'])} had approved it: {esc(approval['why'])}")
    elif auto_approved(rec):
        pick = f", taking the card's pick, {esc(d['choice'])}" if d.get("choice") else ""
        return f"🤖 Approved for you by {esc(d['by'])}{pick}, {at}: {esc(d.get('why') or '')}"
    elif verdict == "approved" and not card.get("parts"):
        verb = "Picked" if d.get("choice") else "Approved"
        line = f"✅ {verb}{by}, {at}{where}"
        if d.get("items") is not None and card.get("items"):
            held = [item_name(it) for i, it in enumerate(card["items"], 1) if i not in d["items"]]
            line += f" · {len(d['items'])} of {len(card['items'])}" + (f" · held back: {esc(', '.join(held))}" if held else "")
        if d.get("edited"):
            line += f", with {who}'s edited words" if member else ", with your edited words"
        return line
    elif verdict == "declined" and not card.get("parts"):
        return f"❌ Declined{by}, {at}{where}"
    elif verdict == "expired":
        return f"⌛ No answer by {when(datetime.fromisoformat(rec['deadline']))}, so not approved. A reply in the thread reopens it."
    elif removed(rec):
        return f"🗑️ Removed from your list by {who}, {when(datetime.fromisoformat(rec['withdrawn']['at']))}. Nothing still waiting on it was approved."
    elif verdict == "withdrawn" and rec.get("withdrawn"):
        w = rec["withdrawn"]
        return f"↩️ Withdrawn {when(datetime.fromisoformat(w['at']))}: {esc(w['text'])}"


def _timeline_blocks(rec, card):
    d = rec.get("decision") or {}
    blocks = []
    # His words on it: what he sent with the yes, else his latest reply in the thread since (a change, a condition).
    after = [e for e in rec.get("events") or [] if e["kind"] == "comment" and e.get("text") and e["at"] >= (d.get("at") or "")]
    words = d.get("edited") or d.get("words") or (after[-1]["text"] if after else None)
    if words:
        word_author = teammate(rec, d if d.get("edited") or d.get("words") else after[-1])
        label = f"*{esc(word_author)}'s words:*\n" if word_author else "*Your words:*\n" if d.get("edited") else ""
        blocks.append(md(label + quoted(words)))
    if wait := on_you(rec):
        blocks.append(md(status_line(wait)))
    line = decision_line(rec, card)
    lines = [line] if line else []
    # What happened, in the order it happened (done included), then what comes next.
    happened = [(e["at"], 1, status_line(e)) for e in _scope(rec, None) if e["kind"] == "done"]
    if rec.get("done"):
        happened.append((rec["done"]["at"], 0, f"✅ *Done, {when(datetime.fromisoformat(rec['done']['at']))}:* {esc(rec['done']['text'])}"))
    lines += [text for *_, text in sorted(happened, key=lambda x: x[:2])]
    nxt = pending_lines(rec).get("next")
    if nxt:
        lines.append(status_line(nxt))
    if lines:
        blocks.append(md("\n".join(lines)))
    if card.get("from") and not card.get("items") and _verdict(rec) == "approved":   # one message sent as him: their reply
        ans = their_answer(rec)
        blocks.append(md(status_line(ans) if ans else "*Their answer*\n_No reply yet. It shows here when they answer._"))
    return blocks


def _offer_blocks(rec, n, card):
    ans = rec.get("offer_answer")
    if ans:
        said = "Stop asking for these" if ans["choice"] == "stop" else "Keep asking"
        return [ctx(f"💡 {esc(card['offer'])}\n*You said:* {said}, {when(datetime.fromisoformat(ans['at']))}")]
    return [md(f"💡 {esc(card['offer'])}"),
            {"type": "actions", "block_id": f"ap|{rec['id']}|{n}|offer", "elements": [
                button("Stop asking for these", f"{rec['id']}|{n}|offer:stop"),
                button("Keep asking", f"{rec['id']}|{n}|offer:keep")]}]


# ---------- pop-ups ----------

HANDOFF_NOTE_MAX = 500


def _modal(title, blocks, meta, submit=None):
    view = {"type": "modal", "callback_id": "approvals", "private_metadata": meta,
            "title": plain(title, 24), "close": plain("Cancel", 24), "blocks": blocks}
    if submit:
        view["submit"] = plain(submit, 24)
    return view


def hand_back_view(rec, n):
    approver = config.card_target(rec)["approver_name"]
    label = f"Send to {approver}"
    return _modal(label, [
        ctx(esc(rec["versions"][n - 1]["card"]["title"])),
        {"type": "input", "block_id": "words", "optional": True, "label": plain("One-line note (optional)"),
         "element": {"type": "plain_text_input", "action_id": "words", "max_length": HANDOFF_NOTE_MAX}},
    ], f"{rec['id']}|{n}|send_to_approver", label)


def assign_view(rec, n):
    """Who a named approver's card goes to, and a short note for them."""
    return _modal("Assign this card", [
        ctx(esc(rec["versions"][n - 1]["card"]["title"])),
        {"type": "input", "block_id": "person", "label": plain("Assign to"),
         "element": {"type": "radio_buttons", "action_id": "person", "options": [
             {"text": plain(person["name"], 75), "value": key} for key, person in config.assignees(rec).items()]}},
        {"type": "input", "block_id": "words", "optional": True, "label": plain("Note (optional)"),
         "element": {"type": "plain_text_input", "action_id": "words", "multiline": True, "max_length": HANDOFF_NOTE_MAX}},
        ctx("It stays with them, and their answer counts as yours."),
    ], f"{rec['id']}|{n}|assign", "Assign")


def lacks_assign_view(rec):
    """An open card whose newest version was kept before its Assign pop-up existed."""
    versions = rec.get("versions") or []
    return bool(versions and rec.get("status") in ("pending", "question", "revising") and "views" in versions[-1]
                and "assign" not in versions[-1]["views"] and config.assignees(rec))


def change_view(rec, n, j=None):
    """A box for what should change, on the card or one row of it."""
    card = rec["versions"][n - 1]["card"]
    what = f"Row {j}: {card['parts'][j - 1]['title']}" if j else card["title"]
    meta = f"{rec['id']}|{n}|" + (f"p{j}:change" if j else "change")
    return _modal("What should change?", [
        ctx(esc(what)),
        {"type": "input", "block_id": "words", "label": plain("What should change", 2000),
         "element": {"type": "plain_text_input", "action_id": "words", "multiline": True}},
        ctx("It goes to the agent, and into the card's thread."),
    ], meta, "Send")


def edit_view(rec, n):
    """The words that go out, in a box to change before they go."""
    card = rec["versions"][n - 1]["card"]
    q = card["quotes"][editable_quote(card)]
    return _modal("Edit before it goes", [
        {"type": "input", "block_id": "words", "label": plain(q.get("label") or "The words", 2000),
         "element": {"type": "plain_text_input", "action_id": "words", "multiline": True, "initial_value": str(q.get("text", ""))[:EDIT_MAX]},
         **({"hint": plain(q["hint"], 2000)} if q.get("hint") else {})},
    ], f"{rec['id']}|{n}|edit", card.get("yes_label") or TYPES[card["type"]]["yes"])


def items_view(rec, n, ticked=None, count=None):
    """Every item, ticked; the button sends the ticked ones and says how many (count, when it says another number
    than the ticks drawn)."""
    card = rec["versions"][n - 1]["card"]
    items = card["items"]
    ticked = set(range(1, len(items) + 1)) if ticked is None else set(ticked)
    blocks = []
    for k in range(0, len(items), 10):
        opts = []
        for i in range(k + 1, min(k + 10, len(items)) + 1):
            it = items[i - 1]
            o = {"text": {"type": "mrkdwn", "text": f"*{esc(item_name(it))}*" + ("" if isinstance(it, str) else f" · {esc(it[1])}")}, "value": str(i)}
            opts.append(o)
        el = {"type": "checkboxes", "action_id": "items", "options": opts}
        chosen = [o for o in opts if int(o["value"]) in ticked]
        if chosen:
            el["initial_options"] = chosen
        blocks.append({"type": "input", "block_id": f"items{k // 10}", "optional": len(items) > 10, "dispatch_action": True,
                       "label": plain("Send these" if k == 0 else "And these", 2000), "element": el})
    label = (card.get("pick_label") or "Approve {n}").replace("{n}", str(len(ticked) if count is None else count))
    return _modal("Pick which", blocks, f"{rec['id']}|{n}|items", label)


def read_view(rec, n, i):
    q = rec["versions"][n - 1]["card"]["quotes"][i]
    text = str(q.get("text", ""))
    return _modal(q.get("button") or q.get("label") or "The words",
                  [md(f"*{esc(q.get('label', ''))}*")] + [md(esc(text[k:k + 2900])) for k in range(0, len(text), 2900)],
                  f"{rec['id']}|{n}|read:{i}")


def picture_view(rec, n, key):
    """One picture full size: a carousel slide, an option or a row's picture."""
    v = rec["versions"][n - 1]
    card = v["card"]
    kind, i = key.split(":")[0], int(key.split(":")[1])
    if kind == "gallery":
        g = card["gallery"][i]
        label, note = g["label"], g.get("note")
    elif kind == "option":
        o = card["options"][i]
        label, note = f"{o['name']} · {o.get('title') or ''}".strip(" ·"), o.get("note")
    else:
        p = card["parts"][i - 1]
        label, note = f"{i} · {p['title']}", p.get("note")
    blocks = [dict(picture(v["files"][key], label), title=plain(label, 1900))] + ([ctx(esc(note))] if note else [])
    return _modal("Full size", blocks, f"{rec['id']}|{n}|pic:{key}")


def see_view(rec, n):
    blocks = [b for b in card_blocks(rec, n, "view") if b["type"] != "header"]
    return _modal("The card as asked", [md(f"*{esc(rec['versions'][n - 1]['card']['title'])}*")] + blocks[:99], f"{rec['id']}|{n}|see")


def views(rec, n):
    """Every pop-up version n's buttons open, keyed by the button's value after the card and the version ("see",
    "change", "p2:change", "edit", "read:0", "pic:option:1", "items"), so they can be opened while the hub is stopped.
    Pick which is kept once for each number of ticks ("items:3"), each with the button saying that number: Slack keeps
    what is ticked when the pop-up is swapped for the one with the count."""
    card = rec["versions"][n - 1]["card"]
    out = {"see": see_view(rec, n), "change": change_view(rec, n)}
    for j, _ in enumerate(card.get("parts") or [], 1):
        out[f"p{j}:change"] = change_view(rec, n, j)
    if editable_quote(card) is not None:
        out["edit"] = edit_view(rec, n)
    if config.assignees(rec):
        out["assign"] = assign_view(rec, n)
    if card.get("items"):
        out["items"] = items_view(rec, n)
        for k in range(len(card["items"]) + 1):
            out[f"items:{k}"] = items_view(rec, n, count=k)
    for i, q in enumerate(card.get("quotes") or []):
        if q.get("button"):
            out[f"read:{i}"] = read_view(rec, n, i)
    for key, ref in (rec["versions"][n - 1].get("files") or {}).items():
        # A picture with a link opens in Slack's own viewer; only one without opens a pop-up.
        if key.split(":")[0] in ("gallery", "option", "part") and not (isinstance(ref, dict) and ref.get("url")):
            out[f"pic:{key}"] = picture_view(rec, n, key)
    return out


# ---------- channel posts ----------

def root_revised_blocks(rec):
    """The first post, once a later version exists in the thread."""
    first = rec["versions"][0]["card"]
    latest = len(rec["versions"])
    blocks = [test_tag()] if rec.get("test") else []
    blocks.append(header(f"💬 Revised: {version_label(latest)} is in the thread"))
    last_fb = next((e for e in reversed(rec.get("events", [])) if e["kind"] in ("feedback", "answer")), None)
    lines = [f"~{esc(first['title'])}~"]
    if last_fb:
        lines.append(f"*Your last reply:* “{esc(last_fb['text'])}”")
    latest_card = rec["versions"][-1]["card"]
    lines.append(f"*{version_label(latest)}:* {esc(latest_card['title'])} · waiting for you in the thread")
    blocks.append(md("\n".join(lines)))
    blocks.append(ctx("\n".join(filter(None, (owner_line(rec, visual=True), f"{rec['id']} · v1's buttons no longer act")))))
    return blocks


def new_version_blocks(rec, n):
    """A short line for the channel: a new version sits in an older thread, where nobody would see it."""
    card = rec["versions"][n - 1]["card"]
    blocks = [test_tag()] if rec.get("test") else []
    title = f"🔄 *{version_label(n)}* · {esc(card['title'])}"
    changes = esc(card['changes']) if card.get("changes") else ""
    blocks.append(md("\n".join(filter(None, (title, owner_line(rec, visual=True), changes)))))
    where = (f"With {esc(also_on(rec, n)['name'])}" if handed(rec) else "Waiting for you in this thread, with its buttons")
    blocks.append(ctx(f"{where} · {rec['id']}"))
    return blocks


def bullets(text):
    """Lines the agent started with "- " or "* " read as Slack's bullets."""
    return re.sub(r"(?m)^[ \t]*[-*][ \t]+", "• ", text)


def answer_blocks(rec, text, at, *, author=None):
    """An answer in the thread: its first sentence, the verdict, in bold, then the facts behind it, and who answered
    in the small line under it."""
    body = bullets(esc(text.strip()))
    first = re.match(r"([^\n]+?[.!?])(\s|$)", body)
    if first and not body.startswith("*"):
        body = f"*{first.group(1)}*" + body[first.end(1):]
    blocks = [test_tag()] if rec.get("test") else []
    byline = esc(author or signed(rec))
    return blocks + [md(body), ctx(f"{byline} · answered · {rec['id']} · {when(at)}")]


def reply_version_blocks(rec, n, answer, at):
    """A new version that answers a reply, as one post under it: the answer, when there is one, drawn as an answer is,
    then one line saying the card at the top now shows this version, with what changed and a link to it."""
    blocks = answer_blocks(rec, answer, at) if answer else ([test_tag()] if rec.get("test") else [])
    line = f"🔄 Card updated at the top ({version_label(n)}): {esc(rec['versions'][n - 1]['card']['changes'])}"
    if not answer:
        line += f"\n{esc(signed(rec))}"
    if rec.get("link"):
        line += f" · <{rec['link']}|See the card>"
    return blocks + [ctx(line[:2990])]


def note_blocks(rec, name, text, at):
    """An agent's note on a card (the CFO's read of a money card, say), in its thread under its name. It asks
    nothing and changes nothing on the card. Markdown's **bold** is Slack's *bold*."""
    blocks = [test_tag()] if rec.get("test") else []
    return blocks + [md(f"💬 *{esc(name)}:*\n{bullets(esc(text.strip().replace('**', '*')))}"),
                     ctx(f"{esc(name)} · a note for {esc(config.card_target(rec)['approver_name'])}; it changes nothing on the card · {rec['id']} · {when(at)}")]


def question_blocks(rec, question):
    blocks = [test_tag()] if rec.get("test") else []
    blocks.append(md(f"❓ *{esc(signed(rec))} asks:*\n{esc(question)}"))
    blocks.append(ctx(f"Reply in the thread · {rec['id']} · it waits on your answer, with no other reminder"))
    return blocks


def posted_ids(root):
    """The approval card IDs in a Slack post's blocks (never free-text mentions)."""
    ids = set()
    for block in root.get("blocks") or []:
        if not isinstance(block, dict):
            continue
        bid = str(block.get("block_id") or "")
        if m := re.match(r"^ap\|([A-Z]+-\d+)\|", bid):
            ids.add(m.group(1))
        if block.get("type") == "actions":
            for el in block.get("elements") or []:
                if not isinstance(el, dict):
                    continue
                for field in (el.get("action_id"), el.get("value")):
                    if m := re.match(r"^([A-Z]+-\d+)\|\d+\|", str(field or "")):
                        ids.add(m.group(1))
                for opt in el.get("options") or []:
                    if isinstance(opt, dict):
                        if m := re.match(r"^([A-Z]+-\d+)\|\d+\|", str(opt.get("value") or "")):
                            ids.add(m.group(1))
        elif block.get("type") == "context":
            for el in block.get("elements") or []:
                if isinstance(el, dict):
                    txt = str(el.get("text") or "").strip()
                    if m := re.match(r"^(?:<[^|>]+\|)?([A-Z]+-\d+)(?:>)?\s*·\s*v\d+\b", txt):
                        ids.add(m.group(1))
    return ids


def mark_post(rec, blocks):
    """The card's blocks for its own post. Other posts can carry a card's number on a button, as the morning summary's
    Undo does, so the hub finds the card's post by this mark alone. Each block that has an id of its own keeps it."""
    at = next(i for i, b in enumerate(blocks) if not b.get("block_id"))
    return [*blocks[:at], dict(blocks[at], block_id=f"ap|{rec['id']}|card"), *blocks[at + 1:]]


def is_post_of(rec, message):
    return any(b.get("block_id") == f"ap|{rec['id']}|card" for b in message.get("blocks") or ())


def card_text(rec, n):
    """The message's own text: the one line an iPhone notification shows."""
    card = rec["versions"][n - 1]["card"]
    text = f"{kind_mark(card)} {card['title']}" + (f" ({version_label(n)})" if n > 1 else "")
    if set_pos(rec):
        text += f" · {set_pos(rec)}"
    if card.get("parts") and (left := len(open_rows(rec, card))) and rec.get("status") not in ("withdrawn", "done"):
        text += f" · {left} to answer"
    if card.get("if_no_answer") and rec.get("status") in ("pending", "question"):
        text += f" · Answer by {when(datetime.fromisoformat(rec['deadline']))}. With no answer, {card['if_no_answer']}"
    return "\n".join(filter(None, (text, owner_line(rec))))
