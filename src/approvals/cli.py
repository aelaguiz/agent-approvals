"""The `approvals` command: what agents use, plus `listen` for the service."""
import argparse
import fcntl
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sys
import tempfile
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta
from pathlib import Path
from uuid import uuid4

from . import cards, clock_guard, config, core, goal_guard, journey, pictures, pods, reach, reader, slackapi, store, transcripts


log = logging.getLogger(__name__)


def _load_card(path, *, about=None):
    text = sys.stdin.read() if path == "-" else Path(path).read_text()
    card = json.loads(text)
    if not isinstance(card, dict):
        raise ValueError("expected a JSON object")
    choices = (
        ("job_withdrawal", "If approved", {"cancelled": "Cancel", "superseded": "Replace"}),
        ("if_declined", "If declined", {"declined": "Withdraw"}),
    )
    # A revision can copy the last displayed facts and remove one or both choices.
    facts = card.get("facts") or []
    if isinstance(facts, list):
        for _, label, _ in choices:
            labels = {label + suffix for suffix in (" · Work", " · Plan", " · Steps", " · Successor")}
            if any(isinstance(pair, list) and len(pair) == 2 and pair[0] == label + " · Work" for pair in facts):
                facts = [pair for pair in facts if not (isinstance(pair, list) and len(pair) == 2
                         and isinstance(pair[0], str) and pair[0] in labels | {label})]
                card["facts"] = facts
    if not any(card.get(field) is not None for field, _, _ in choices):
        return card

    work = about or card.get("about")
    shown = []
    for field, when, actions in choices:
        scope = card.get(field)
        if scope is None:
            continue
        if not isinstance(scope, dict) or not isinstance(scope.get("outcome"), str) or scope["outcome"] not in actions:
            raise store.Refused(f"{field} needs a valid withdrawal outcome.")
        plan, steps, successor = (scope.get(key) for key in ("plan", "steps", "successor"))
        ids = (work, plan) if successor is None else (work, plan, successor)
        if not all(isinstance(value, str) and store.RECORD_TARGET.fullmatch(value) for value in ids):
            raise store.Refused(f"{field} needs the work and plan IDs and the successor ID when there is one.")
        if (scope["outcome"] == "superseded") != (successor is not None):
            raise store.Refused(f"{field} needs a successor only when replacing work.")
        if steps == "all":
            steps = "All remaining steps"
        elif isinstance(steps, list) and steps and all(
            isinstance(step, dict) and all(type(step.get(key)) is int for key in ("k", "j", "revision"))
            for step in steps
        ):
            steps = ", ".join(f"{step['k']}.{step['j']} (revision {step['revision']})" for step in steps)
        else:
            raise store.Refused(f"{field} needs all remaining steps or exact step addresses and revisions.")
        shown.extend([[when, actions[scope["outcome"]]], [f"{when} · Work", work],
                      [f"{when} · Plan", plan], [f"{when} · Steps", steps]])
        if successor is not None:
            shown.append([f"{when} · Successor", successor])

    facts = card.get("facts") or []
    if not isinstance(facts, list):
        raise store.Refused("facts must be a list of [label, value] pairs.")
    card["about"] = work
    reserved = {label for label, _ in shown}
    card["facts"] = shown + [fact for fact in facts if not (
        isinstance(fact, list) and len(fact) == 2 and isinstance(fact[0], str) and fact[0] in reserved
    )]
    return card


def _die(msg):
    print(msg, file=sys.stderr)
    sys.exit(1)


def _approval_asker(*, required=False, terminal=False, reply=None):
    home = Path(os.environ.get("POD_INTERACT_DIR") or "~/pod-interact").expanduser().resolve()
    if not (required or terminal or os.environ.get("POD_INTERACTIVE_OUTBOUND") == "1"
            or Path.cwd().resolve().is_relative_to(home)):
        return {}
    try:
        command = ["pd", "_approval-asker"]
        if reply is not None:
            command.extend((reply[0], str(reply[1])))
        run = subprocess.run(command, capture_output=True, text=True, timeout=30)
        asker = json.loads(run.stdout) if run.returncode == 0 else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        asker = None
    if terminal and isinstance(asker, dict) and all(asker.get(k) for k in ("proof", "member", "agent", "actor")):
        return asker
    if not isinstance(asker, dict) or not all(asker.get(key) for key in ("proof", "member", "agent", "tool", "session")):
        if required:
            raise store.Refused("Pod Base could not verify the chat asking for this approval. Sign in from this chat and retry.")
        return {}
    return asker


def _card_version(n, card, *, actor=None, author=None):
    version = {"n": n, "card": card, "posted_at": store.iso()}
    if actor:
        version["actor"] = actor
    if author:
        version["author"] = author
    return version


def _name_line(summary):
    count = summary["count"]
    agents = ", ".join(summary["agents"])
    return f'{summary["name"]} · {count} {"card" if count == 1 else "cards"} · {core.one_line(agents)} · {core.one_line(summary["title"])}'


def _suggest_names(name, rid=None, **where):
    """When no other recent card carries this card's Part of line, show the lines in use. Only a hint: a hub that
    can't list them never fails a read, or a submit that has already posted."""
    try:
        recent = store.names(3, exclude=rid, **where)
    except store.StoreError:
        return
    if not recent or any(cards.name_key(item["name"]) == cards.name_key(name) for item in recent):
        return
    print("No other card from the last 3 days carries this card's Part of line. A card that comes out of the same ask "
          "or work as cards already sent takes their Part of line, word for word. In use, newest first:", file=sys.stderr)
    for item in recent[:30]:
        print(_name_line(item), file=sys.stderr)
    if rid:
        print(f'To move this card: approvals status {rid} --part-of "<name>"', file=sys.stderr)


# A card that sends our words to someone outside the company moves that person's last word and turn in the pod
# dashboard's record when it is done (approvals done), for each person it names: its "about", a person tied to it, or a
# person whose route is one of its recipients' handles exactly (never one under "other", which matches no route).
_PERSON_ASKED = ("{id} goes to {to}. When it is done, the record moves the person whose route is that handle (one under "
                 "\"other\" matches no route); one we "
                 "carry under another route, or none, is named on the card: \"about\": \"PER-…\" when its yes is that "
                 "word to them, else pd tie PER-… {id} (pd search <name> --kind person finds them; pd person new makes one).")


def _print_corrections(card_type, open_ones):
    print(f"Open corrections for {card_type} cards")
    for c in open_ones:
        print(f"\n{c['id']} {c['title']}\n  " + c["says"].strip().replace("\n", "\n  "))
        line = c.get("line")
        if line:
            at = cards.local(datetime.fromisoformat(line["at"]))
            said = at.strftime("%b ") + str(at.day) + ", " + at.strftime("%I:%M %p").lstrip("0").lower()
            print(f"  {line['by']}, {said} on {line['card']}: " + line["words"].strip().replace("\n", "\n  "))


# The skill's reference for writing each type of card. The installed command carries its own copy (pyproject.toml);
# run from a checkout, it reads the skill's.
_CARDS_GUIDE = [Path(__file__).with_name("cards.md"),
                Path(__file__).resolve().parents[2] / "skills" / "approvals" / "references" / "cards.md"]


def _type_section(card_type):
    """cards.md's section for one type: its '## <type>' heading to the next '## '."""
    text = next(p for p in _CARDS_GUIDE if p.exists()).read_text()
    start = text.index(f"\n## {card_type}\n") + 1
    end = text.find("\n## ", start)
    return text[start:end if end != -1 else None].rstrip() + "\n"


def _prep_seat(explicit=None):
    try:
        return reach.capture(explicit).get("agent") or ""
    except Exception:
        return ""


_PREP_TTL_SECONDS = 24 * 60 * 60


def _prep_ledger_path():
    override = os.environ.get("APPROVALS_PREP_FILE")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".cache" / "approvals" / "prep_runs.json"


def _read_local_prep():
    path = _prep_ledger_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _record_local_prep(kind, seat, key):
    if not key:
        return
    now = time.time()
    data = {k: v for k, v in _read_local_prep().items() if isinstance(v, (int, float)) and now - v <= _PREP_TTL_SECONDS}
    data[f"{kind}:{seat or ''}:{key}"] = now
    path = _prep_ledger_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except Exception:
        pass


def _card_prep_keys(card):
    """Per-card hash bound to the substantive core (type, title, approves, primitive_check) so fixing a small
    wording stop in why/facts does not force an endless re-read loop, while any change to primitive_check or
    what is approved still requires a fresh `approvals read` (ST-15828 / RUN-5043)."""
    core_payload = {
        "type": card.get("type"),
        "title": card.get("title"),
        "approves": card.get("approves"),
        "primitive_check": card.get("primitive_check"),
    }
    return [hashlib.sha256(json.dumps(core_payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]]


def _has_local_prep(seat, card_keys):
    now = time.time()
    data = _read_local_prep()
    s = seat or ""
    for key in card_keys:
        ts = data.get(f"read:{s}:{key}")
        if isinstance(ts, (int, float)) and now - ts <= _PREP_TTL_SECONDS:
            return True
    return False


def _enforce_submit_prep_gate(card, a):
    """Hard-block submit for PRIMITIVE_CHECK_TYPES until the card carries 4 concrete non-stub primitive_check
    answers AND this seat ran `approvals read` on the substantive core hash (ST-15828 / RUN-5043 / I-291)."""
    if getattr(a, "test", False):
        return
    card_type = card.get("type") or ""
    if card_type not in reader.PRIMITIVE_CHECK_TYPES:
        return
    pc_errors = reader.validate_primitive_check(card)
    if pc_errors:
        _die(
            f"Card not posted yet: {card_type} card failed `primitive_check` gate:\n- "
            + "\n- ".join(pc_errors)
            + "\n\nAdd a non-card-facing `primitive_check` object (stripped before posting; never shown to Amir) "
            "with concrete written answers (>=20 chars each) to `q1_base_today`, `q2_missing_primitive`, "
            "`q3_retiring_or_replaced`, and `q4_first_step_without_this_card`, then run `approvals read <card>` "
            "before `approvals submit`.\n\n"
            + reader.PRIMITIVE_QUESTIONS
        )
    em_errors = reader.validate_experiment_model(
        card, no_funnel_model=getattr(a, "no_funnel_model", None)
    )
    if em_errors:
        _die(
            "Card not posted yet: experiment card failed bottoms-up funnel model gate:\n- "
            + "\n- ".join(em_errors)
            + "\n\nAttach a live 2-tab formula-driven Google Sheet URL "
            "(https://docs.google.com/spreadsheets/d/...) with canonical inputs and an independent math "
            "auditor PASS stamp (auditor distinct from the proposing seat), or pass "
            '`--no-funnel-model "<reason>"` if this is an experiment stop/ending or pure-infra/crash-guard '
            "split making no funnel-lift claim."
        )
    outage_reason = (getattr(a, "reader_unavailable", None) or "").strip()
    if outage_reason:
        if len(outage_reason) < 10:
            _die("`--reader-unavailable` requires a concrete outage reason (>=10 chars).")
        return
    seat = _prep_seat(card.get("agent") or getattr(a, "agent", None))
    card_keys = _card_prep_keys(card)
    if _has_local_prep(seat, card_keys):
        return
    _die(
        f"Card not posted yet: this seat has not run `approvals read` on this {card_type} card + "
        f"`primitive_check` answers before submitting. Run `approvals read <card>` so the cold reader audits "
        f"both the card and your written `primitive_check` answers, then re-run `approvals submit` "
        f'(if both cold-reader backends are down during an outage, pass `--reader-unavailable "<reason>"`).'
    )


_VISUAL_CHECK_TYPES = ("feature", "experiment", "player_message")
_VOICE_CHECK_TYPES = ("player_message", "email", "reply")


def _has_visual_attachments(card):
    """True when a card carries visual attachments (image, video, gallery/options/parts pictures, or journey screens)."""
    return bool(
        card.get("image")
        or card.get("video")
        or cards.pictures(card)
        or cards.embedded_videos(card)
        or journey.entries(card)
    )


def _prep_check_lines(card_type, *, card=None):
    """Lightweight 1-line prep checks for I-330 (PROC-152 visual surfaces) and I-331 (PROC-232 user voice).
    Advisory prep reminders only — never a hard-block in submit, and zero output for unrelated card types."""
    lines = []
    if card_type in _VISUAL_CHECK_TYPES and (card is None or _has_visual_attachments(card)):
        lines.append(
            "Visual surface check (PROC-152): for a new or redesigned visual surface, link the designer's PROC-152 "
            "run on the card; otherwise confirm this is a text-only/parameter edit inside an already-approved locked "
            "template (or non-visual change)."
        )
    if card_type in _VOICE_CHECK_TYPES:
        lines.append(
            "User voice check (PROC-232): check user-facing copy against `pd open PROC-232 steps` before sending "
            "(skip for internal/team or non-user-facing messages)."
        )
    if card_type == "experiment" and (card is None or not reader.is_experiment_stop_or_ending(card)):
        lines.append(
            "Experiment model check (PROC-191 Step 2): for new experiment-start/build cards, attach the live "
            "2-tab formula-driven Google Sheet URL (https://docs.google.com/spreadsheets/d/...) and a non-proposing "
            "independent math auditor PASS stamp (skip for experiment stops/endings, direct-ship fixes, or "
            "pure-infra/crash-guard splits via `--no-funnel-model`)."
        )
    return lines


def cmd_guide(a):
    """What to read before writing a card of one type: his open corrections for that type first, since they are
    the judgments earlier cards got wrong, then how to write that type."""
    if a.type not in cards.TYPES:
        _die(f"No card type {a.type!r}. The types: {', '.join(cards.TYPES)}")
    seat = _prep_seat()
    _record_local_prep("guide", seat, a.type)
    try:
        store.record_prep_run("guide", a.type, seat)
    except Exception:
        pass
    try:
        open_ones = store.corrections(a.type)
    except store.StoreError as e:
        print(f"Cannot read the open corrections for {a.type} cards: {e}\n`approvals read` shows them once the "
              f"record answers. How to write the card is below.\n")
    else:
        if open_ones:
            _print_corrections(a.type, open_ones)
        else:
            print(f"No open corrections for {a.type} cards.")
        print()
    print(_type_section(a.type), end="")
    print("\nThe fields, and the kinds of card (a journey, a row each, a pick, a batch), are in the skill's "
          "references/cards.md.")
    if a.type in reader.PRIMITIVE_CHECK_TYPES:
        print()
        print(reader.GUIDE_PRIMITIVE_QUESTIONS)
    for line in _prep_check_lines(a.type):
        print()
        print(line)


def _found_citations(card, skip_id=None):
    found = []
    for cited in core.cited_cards(card, skip_id=skip_id):
        if cited.get("missing"):
            print(f"Warning: cannot read cited card {cited['id']}: {core.one_line(cited['error'])}", file=sys.stderr)
        else:
            found.append(cited)
    return found


def _check_cited_attribution(card, skip_id=None):
    card = {k: v for k, v in card.items() if k not in ("corrections_seen", "continues")}
    cited = _found_citations(card, skip_id=skip_id)
    if not cited:
        return

    text = "\n".join(core.card_strings(card))

    def mentions(word, in_text):
        return re.search(rf"\b{re.escape(word)}\b", in_text, re.I)

    deputies = [c["id"] for c in cited if c["decision"]["kind"] == "deputy"]
    sentences = [sentence for line in text.splitlines() for sentence in re.split(r"(?<=[.!?])\s+", line)]
    # Keep semicolons inside a sentence, including in a parenthetical about a cited card.
    deputy_claims = [sentence for sentence in sentences
                     if re.search(r"\b(deputy|has not seen|hasn't seen|did not see|didn't see|never saw)\b", sentence, re.I)
                     and not any(mentions(cid, sentence) for cid in deputies)]
    # C-33: never call a deputy- or teammate-approved card "you approved" / "your approval" / "your card" / "your yes".
    you_claim = re.compile(
        r"\b(?:you\s+(?:approved|said\s+yes|okayed|ok'd|greenlit|signed\s+off)|"
        r"your\s+(?:yes|approval|approved|card|go-ahead|sign-off))\b",
        re.I,
    )
    not_you_negation = re.compile(r"\b(?:not\s+your|didn't|did\s+not|hasn't|has\s+not|never)\b", re.I)
    you_claims = [sentence for sentence in sentences
                  if you_claim.search(sentence) and not not_you_negation.search(sentence)]
    errors, fixes = [], []
    for c in cited:
        cid, d = c["id"], c["decision"]
        kind, name = d["kind"], d["name"]
        if kind != "approver" and any(mentions(cid, sentence) for sentence in you_claims):
            if kind == "deputy":
                error = 'the card calls a deputy-approved card "you approved"/"your approval"/"your card"'
                fix = f"credit {name} as deputy instead of 'you'"
            elif kind == "teammate" and name:
                error = 'the card calls a teammate-approved card "you approved"/"your approval"/"your card"'
                fix = f"credit {name} by name instead of 'you'"
            else:
                error = 'the card says "you approved"/"your approval"/"your card" for a card the approver did not approve'
                fix = f"state {cid}'s actual approver or status ({d['text']})"
        elif kind == "deputy" and not (mentions("deputy", text) or mentions(name, text)):
            error, fix = "the card doesn't credit the deputy", f"credit {name} as deputy"
        elif kind == "teammate" and name and not mentions(name, text):
            error, fix = "the card doesn't name the teammate who approved it", f"credit {name} by name"
        elif kind == "approver" and any(mentions(cid, sentence) for sentence in deputy_claims):
            error, fix = "the card credits a deputy or says the approver did not see it", f"credit {name} directly"
        else:
            continue
        errors.append(f"{cid}: {d['text']}, but {error}.")
        fixes.append(f"{cid}: {fix}.")
    if errors:
        _die("Card refused:\n- " + "\n- ".join(errors) + "\nFix cited approvals: " + " ".join(fixes))


def cmd_read(a):
    loaded = []
    override_type = getattr(a, "card_type", None)
    for path in a.card:
        try:
            card = _load_card(path)
            if override_type:
                card["type"] = override_type
            loaded.append(card)
        except (OSError, UnicodeError, ValueError, store.Refused) as e:
            print(f"{path}: {e}", file=sys.stderr)
            raise SystemExit(2)
    for card in loaded:
        if card.get("type"):
            seat = _prep_seat(card.get("agent"))
            try:
                store.record_prep_run("read", card["type"], seat,
                                      card_id=card.get("id") or card.get("continues"))
            except Exception:
                pass
    open_by_type = {}
    try:
        for card in loaded:
            card_type = card.get("type")
            if card_type in cards.TYPES and card_type not in open_by_type:
                open_by_type[card_type] = store.corrections(card_type)
    except store.StoreError as e:
        _die(f"Cannot read the open corrections: {e}")
    try:
        settings = config.settings()
        cited_per_card = [_found_citations(card) for card in loaded]
        briefs = [reader.brief(card, settings, cited=cited) for card, cited in zip(loaded, cited_per_card)]
    except (OSError, UnicodeError, ValueError, TypeError, KeyError, AttributeError) as e:
        print(f"Cannot prepare reader: {e}", file=sys.stderr)
        raise SystemExit(2)
    which = a.reader or ("claude" if "CLAUDECODE" in os.environ else "codex")
    fallback = None if a.reader else ("codex" if which == "claude" else "claude")
    company = config.reader_company(settings)

    def _run_with_fallback(brief):
        try:
            res = reader.run(brief, which, company)
            if res.returncode == 0 or not fallback:
                return res
            first_err = f"{which} exited {res.returncode}"
        except (OSError, subprocess.SubprocessError) as e:
            if not fallback:
                raise
            first_err = str(e)
        print(f"Reader fallback: {which} failed ({first_err}); retrying with {fallback}.", file=sys.stderr)
        return reader.run(brief, fallback, company)

    with ThreadPoolExecutor(max_workers=len(briefs)) as pool:
        futures = [pool.submit(_run_with_fallback, brief) for brief in briefs]
        failed = False
        needs_newline = False
        for path, card, future in zip(a.card, loaded, futures):
            try:
                result = future.result()
                if result.returncode:
                    raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
                reader_blocked = bool(re.search(r"(?im)^\s*SHOULD THIS CARD EXIST YET:\s*no\b", result.stdout or ""))
                if len(briefs) > 1:
                    if needs_newline:
                        print()
                    print(f"{path}:")
                print(result.stdout, end="")
                needs_newline = bool(result.stdout) and not result.stdout.endswith("\n")
                if reader_blocked:
                    failed = True
                    print(
                        f"{path}: submit receipt withheld because the cold reader flagged "
                        "'SHOULD THIS CARD EXIST YET: no' — address the finding before submitting.",
                        file=sys.stderr,
                    )
                elif card.get("type") and not reader.validate_primitive_check(card):
                    em_errors = reader.validate_experiment_model(card)
                    if em_errors:
                        print(
                            f"{path}: submit receipt withheld because the experiment card failed the bottoms-up "
                            f"funnel model check:\n- " + "\n- ".join(em_errors),
                            file=sys.stderr,
                        )
                    else:
                        seat = _prep_seat(card.get("agent"))
                        for key in _card_prep_keys(card):
                            _record_local_prep("read", seat, key)
            except (OSError, subprocess.SubprocessError) as e:
                failed = True
                if isinstance(e, subprocess.TimeoutExpired):
                    reason = "timed out after 5 minutes"
                else:
                    reason = str(e)
                output = getattr(e, "stdout", None) or getattr(e, "output", None) or ""
                stderr = getattr(e, "stderr", None) or ""
                if isinstance(output, bytes):
                    output = output.decode(errors="replace")
                if isinstance(stderr, bytes):
                    stderr = stderr.decode(errors="replace")
                tail = "\n".join((output + "\n" + stderr).strip().splitlines()[-20:])
                print(f"{path}: reader {reason}" + (f"\n{tail}" if tail else ""), file=sys.stderr)
    for path, card, cited in zip(a.card, loaded, cited_per_card):
        open_ones = open_by_type.get(card.get("type"), [])
        needs_primitives = card.get("type") in reader.PRIMITIVE_CHECK_TYPES
        prep_lines = _prep_check_lines(card.get("type"), card=card)
        if open_ones or cited or needs_primitives or prep_lines:
            print(f"\n{path}:" if len(loaded) > 1 else "")
        if open_ones:
            _print_corrections(card["type"], open_ones)
        if cited:
            print("Cited cards:")
            for c in cited:
                print(f"- {c['id']}: {c['decision']['text']} — {c['title']}")
        if needs_primitives:
            if open_ones or cited:
                print()
            print(reader.PRIMITIVE_QUESTIONS)
        if prep_lines:
            if open_ones or cited or needs_primitives:
                print()
            for line in prep_lines:
                print(line)
    if failed:
        raise SystemExit(1)
    channel = settings.get("channel")
    for card in loaded:
        _suggest_names(card.get("part_of"), channel=channel, test=bool(card.get("test") or config.is_test_run()))


def _prepare_media(card, version):
    """Upload the pictures privately and publish any videos; store the handles on the version. A video's first
    frame gets a play mark, and a picture with a `mark` gets an outline round what changed. Returns the card's picture
    as uploaded, or None."""
    image = None
    if card.get("image"):
        image = pictures.with_play_mark(card["image"]) if card.get("video") else card["image"]
        version["image_file_id"] = slackapi.upload_private_image(image, card["title"])
    if card.get("video"):
        version["video_url"] = slackapi.share_video(card["video"], card["title"], card.get("video_note") or "A video waiting for approval.")
    videos = {}
    for key, path in cards.embedded_videos(card):
        url = slackapi.share_video(path, card["title"], "A clip waiting for approval.")
        if url:
            videos[key] = url
    if videos:
        version["videos"] = videos
    return image


def _picture_files(card, maps):
    """(key, path) for every picture the card's thread shows: journey maps and screens, gallery, rows, options,
    and Meta ads. A carousel picture also comes fitted to the card's frame, keyed ":card".
    The maps are drawn into folders that maps (an ExitStack) removes."""
    todo = []
    entries = journey.entries(card)
    for e, entry in enumerate(entries):
        path = journey.draw_map(entry)
        maps.callback(shutil.rmtree, path.parent)
        todo.append((f"journey:{e}:map", path))
    todo.extend((key, path) for path, key in journey.screen_files(entries).items())
    for key, path, mark in cards.pictures(card):
        if cards.in_carousel(card, key):
            todo.append((key + ":card", pictures.card_frame(path, mark)))
        todo.append((key, pictures.outlined(path, mark) if mark else path))
    return todo


def _media(card, n, image):
    """Send version n's pictures and videos from this machine to where the cards are kept, so the write that puts up
    the version carries them (store.send_media). image: the picture as uploaded; skipped here when card.video is set
    because the dashboard generates its own poster and plays the video inline."""
    files = [("video", card["video"])] if card.get("video") else ([("image", image)] if image else [])
    files += [(key if key.endswith(":video") else f"{key}:video", path) for key, path in cards.embedded_videos(card)]
    with ExitStack() as maps:
        files += [(key, path) for key, path in _picture_files(card, maps) if not key.endswith(":card")]
        return store.send_media(n, files)


def _publish_journey(rec, n, post_once=None):
    """Publish the version's page once it can link back to the Slack card."""
    card = rec["versions"][n - 1]["card"]
    if not card.get("journey"):
        return
    with tempfile.TemporaryDirectory(prefix="approvals-") as folder:
        data = journey.write_page(folder, rec, n)
        share = lambda: slackapi.share_page(folder, card["title"], card["why"])
        url = post_once("journey", share, retryable=True) if post_once else share()
    if url:
        store.update(rec["id"], lambda r: r["versions"][n - 1].update(journey_url=url, journey_data=data))


def _share_pictures(rid, n, post_once=None):
    """The card's pictures go in its thread, full size; Slack then shows them in the card too, which is
    redrawn with them. A carousel picture is fitted to the card's landscape frame (zoomed onto what changed when
    it's marked) and also posted whole, at its own resolution, for its Full size button."""
    rec = store.load(rid)
    card = rec["versions"][n - 1]["card"]
    with ExitStack() as maps:
        todo = _picture_files(card, maps)
        if not todo:
            return
        what = "The pictures on this card" if n == 1 else f"The pictures on {cards.version_label(n)}"
        batch_size = 10 if card.get("meta_audit") else len(todo)
        files = {}
        for start in range(0, len(todo), batch_size):
            batch = todo[start:start + batch_size]
            def share():
                return slackapi.upload_pictures_to_thread([(path, card["title"]) for _, path in batch], rec["thread_ts"],
                                                          f"🖼 {what}, full size.", **config.channel_args(rec))
            refs = post_once(f"pictures:{start}", share) if post_once else share()
            files.update((key, ref) for (key, _), ref in zip(batch, refs))
    store.update(rid, lambda r: r["versions"][n - 1].__setitem__("files", files))


def _video_in_thread(rid, n, post_once=None):
    """No share command configured: put the videos in the thread, where Slack plays them, and link the card to them."""
    rec = store.load(rid)
    v = rec["versions"][n - 1]
    card = v["card"]
    todo = [("video", card["video"])] if card.get("video") and not v.get("video_url") else []
    todo += [(k, path) for k, path in cards.embedded_videos(card) if not (v.get("videos") or {}).get(k)]
    if not todo:
        return
    links = {}
    for key, path in todo:
        def share():
            return slackapi.upload_to_thread(path, rec["thread_ts"], card["title"], "The video, to play here.", **config.channel_args(rec))
        links[key] = post_once(f"video:{key}", share) if post_once else share()

    def put(r):
        ver = r["versions"][n - 1]
        if "video" in links:
            ver["video_url"] = links.pop("video")
        ver.setdefault("videos", {}).update(links)
    store.update(rid, put)
    core.refresh_and_clear(rid)


def _evidence_file(item):
    """A file on this Mac that an evidence line names, alone or after a label ("Recipe: /path/recipe.json"),
    with that label. Relative paths are from the agent's folder. A path posted as text can't be opened
    from Slack, so these get uploaded instead."""
    label, path = None, item.strip()
    m = re.match(r"^(.{1,200}?):\s+(\S+)$", path)
    if m:
        label, path = m.group(1).strip(), m.group(2)
    try:
        p = Path(path).expanduser()
        p = p if p.is_absolute() else Path.cwd() / p
        return (p, label) if p.is_file() else (None, None)
    except OSError:
        return None, None


def _post_evidence(rec, evidence):
    for item in cards.evidence_items(evidence):
        path, label = _evidence_file(item)
        if path:
            slackapi.upload_to_thread(path, rec["thread_ts"], label or path.name, label, **config.channel_args(rec))
        else:
            slackapi.note(rec["thread_ts"], item, **config.channel_args(rec))


def _query_human_routing(query: str) -> dict | None:
    """Best-effort live `pd route` lookup for approval-card target surfacing (I-1360 / PL-1498)."""
    q = (query or "").strip()
    if not q or not shutil.which("pd"):
        return None
    try:
        proc = subprocess.run(
            ["pd", "route", q[:300], "--lane", "approvals", "--json"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _check_human_routing(card: dict, a, target: dict) -> None:
    """Soft-warn when live `pd route` suggests a different approver than the card target (honoring MC-100)."""
    parts = [str(card.get(k) or "").strip() for k in ("about", "title", "why")]
    query = " ".join(p for p in parts if p)
    if not query:
        return
    data = _query_human_routing(query)
    if not data or data.get("used_fallback"):
        return
    matches = data.get("matches") or []
    if not matches:
        return
    top = matches[0]
    primary_name = (top.get("primary_name") or "").strip()
    target_name = (target.get("approver_name") or "").strip()
    if not primary_name or not target_name or primary_name.lower() == target_name.lower():
        return
    rule_id = top.get("id") or "HR-?"
    rule_title = top.get("title") or ""
    override = (getattr(a, "override_reason", None) or "").strip()
    if override:
        print(
            f"Routing override noted ({rule_id} suggests {primary_name}, targeting {target_name}): {override}",
            file=sys.stderr,
        )
        return
    print(
        f"Routing notice: live `pd route` matched {rule_id} ({rule_title}) -> {primary_name}, "
        f"but this card targets {target_name}. Pass --override-reason \"<1-line reason>\" when intentionally "
        f"overriding (e.g., Amir explicitly named {target_name}, MC-100).",
        file=sys.stderr,
    )


def cmd_submit(a):
    """One card, or several as a set: each its own decision, posted one after another, each showing "1 of 3"."""
    try:
        target = config.target(getattr(a, "to", None))
        channel = target["channel"]
    except config.ConfigError as e:
        _die(str(e))
    if len(a.card) > 1 and "-" in a.card:
        _die("A set is read from files, one per card.")
    if len(a.card) > cards.SET_MAX:
        _die(f"A set holds up to {cards.SET_MAX} cards; more than that won't be read as one piece of work.")
    loaded = [_load_card(p) for p in a.card]
    threads = []
    for i, card in enumerate(loaded, 1):
        store.check_submit_card(card)
        errs = cards.validate(card)
        if not getattr(a, "allow_future_time", False):
            errs.extend(clock_guard.check_card_future_clock_times(card))
        goal_warns = []
        if not (getattr(a, "test", False) or card.get("test") or config.is_test_run()):
            goal_errs, goal_warns = goal_guard.check_card_goal_link(
                card, unlinked_reason=getattr(a, "unlinked_reason", None)
            )
            errs.extend(goal_errs)
        link = getattr(a, "thread", None) or card.get("thread")
        thread = None
        if link is not None:
            try:
                thread = slackapi.thread_link(link)
            except ValueError as e:
                errs.append(str(e))
        threads.append(thread)
        if errs:
            which = f"Card {i} of {len(loaded)} ({a.card[i - 1]}) refused; nothing was posted" if len(loaded) > 1 else "Card refused"
            _die(which + ":\n- " + "\n- ".join(errs))
        for warn in goal_warns:
            print(warn, file=sys.stderr)
        _check_cited_attribution(card)
        _enforce_submit_prep_gate(card, a)
        _check_human_routing(card, a, target)
    for thread in threads:
        if thread:
            try:
                slackapi.read_thread(thread)
            except Exception as e:
                print(f"The linked thread won't show the card: {core.one_line(e)}; link the approval card there yourself.", file=sys.stderr)
    posted = []
    if len(loaded) > 1:
        if not getattr(a, "set_id", None):
            set_fingerprint = json.dumps(
                [{"type": c["type"], "title": c["title"], "about": c.get("about"), "why": c.get("why")} for c in loaded],
                sort_keys=True, ensure_ascii=False,
            )
            a.set_id = hashlib.sha256(set_fingerprint.encode()).hexdigest()[:32]
    for i, card in enumerate(loaded, 1):
        try:
            posted.append(_submit_one(card, a, {"n": i, "of": len(loaded)} if len(loaded) > 1 else None, threads[i - 1]))
        except Exception:
            if posted:
                done_ids = ", ".join(r["id"] for r in posted)
                print(
                    f"Set partially posted before card {i} of {len(loaded)} failed (already posted: {done_ids}; "
                    f"set_id={getattr(a, 'set_id', '')}). Do not re-submit already-posted cards; "
                    f"recover any unlinked card by its ID with `approvals recover <id>`.",
                    file=sys.stderr,
                )
            raise
        if card.get("type") in ("email", "reply") and not str(card.get("about") or "").startswith("PER-"):
            print(_PERSON_ASKED.format(id=posted[-1]["id"], to=cards.recipients_line(card)), file=sys.stderr)
    for rec in posted:
        _suggest_names(cards.part_of(rec, rec["versions"][-1]["card"]), rec["id"], channel=channel, test=rec["test"])


def _submit_one(card, a, set_pos, thread=None):
    who = reach.capture(card.get("agent") or a.agent)
    # A managed owner can run outside a roster directory. The environment
    # selects the signed lookup; only the record identifies the member.
    managed = not who.get("seat") and any(os.environ.get(k) for k in ("PD_OWNER_MEMBER", "PD_OWNER_SEAT", "AGENT_ID"))
    asker = _approval_asker(terminal=managed)
    if asker.get("actor"):
        who.update(agent=asker["agent"])
    elif asker:
        who.update(agent=asker["agent"], session_id=asker["session"], runtime=asker["tool"], seat=None)
    if not who["session_id"]:
        # A card with no asker can never have its answer typed back: every reply would wait in an inbox. The way
        # this happened was posting over ssh from another machine, whose shell carries no session.
        _die("This shell isn't a Claude, Codex or Antigravity session, so the answer to this card could never reach you. "
             "Run `approvals submit` in your own session, on the machine you run on; every machine has the command.")
    if reach.is_junk_agent(who.get("agent")):
        _die(
            f'Refusing card with sender "{who.get("agent")}" — a filename, repo folder, or "@me" does not tell the '
            'approver which pod or agent sent this card. Run from your pod seat (or set APPROVALS_FROM / --agent '
            '"<Pod · role>" for a non-pod session).'
        )
    hours = card.get("deadline_hours") or cards.TYPES[card["type"]]["hours"]
    if a.deadline_minutes:
        deadline = store.now() + timedelta(minutes=a.deadline_minutes)
    else:
        deadline = core.target_deadline(store.now(), hours, getattr(a, "to", None))
    # Keep any correction references on the record alongside the version's actor.
    card = dict(card)
    seen = card.pop("corrections_seen", None)
    primitive_check = card.pop("primitive_check", None)
    no_funnel_model = card.pop("no_funnel_model", None) or getattr(a, "no_funnel_model", None)
    unlinked_reason = card.pop("unlinked_reason", None) or getattr(a, "unlinked_reason", None)
    model_audit = card.pop("model_audit", None)
    actor = asker.get("actor") or store.ACTOR.get()
    version = _card_version(1, card, actor=actor)
    media = _media(card, 1, _prepare_media(card, version))
    explicit_key = (getattr(a, "idempotency_key", None) or "").strip()
    submit_key = explicit_key or hashlib.sha256(json.dumps(
        {"agent": who["agent"], "type": card["type"], "title": card["title"],
         "about": card.get("about"), "why": card.get("why"),
         **({"allow_parallel": a.allow_parallel} if getattr(a, "allow_parallel", None) else {})},
        sort_keys=True, ensure_ascii=False,
    ).encode()).hexdigest()[:16]
    if asker:
        submit_key = hashlib.sha256(f"{asker['member']}:{submit_key}".encode()).hexdigest()[:16]
    rec = {
        "type": card["type"], "title": card["title"], "agent": who["agent"],
        "created": store.iso(), "deadline": store.iso(deadline), "status": "pending",
        "test": bool(a.test or card.get("test") or config.is_test_run()), "versions": [version], "thread_ts": None,
        "last_seen": None, "open_question": None, "decision": None, "done": None,
        "events": [], "outbox": [], "reach": who, "moves": [], "card_dirty": False,
        "submit_key": submit_key,
    }
    if getattr(a, "allow_parallel", None):
        rec["allow_parallel"] = a.allow_parallel
    if seen is not None:
        rec["corrections_seen"] = seen
    if primitive_check is not None:
        rec["primitive_check"] = primitive_check
    if no_funnel_model:
        rec["no_funnel_model"] = str(no_funnel_model).strip()
    if unlinked_reason:
        rec["unlinked_reason"] = str(unlinked_reason).strip()
    if model_audit is not None:
        rec["model_audit"] = model_audit
    if getattr(a, "reader_unavailable", None):
        rec["reader_unavailable"] = a.reader_unavailable.strip()
    if getattr(a, "to", None) is not None:
        rec["target"] = a.to
    if thread and thread.get("readable") and "user" in thread:
        thread["approver"] = thread.pop("user") == config.card_target(rec)["approver"]
    if slackapi.POST_AS:
        rec["as"] = slackapi.POST_AS
    if thread:
        rec["thread"] = thread
    if set_pos:
        rec["set"] = set_pos
        rec["set_id"] = a.set_id
    try:
        with store.approval_asker(asker.get("proof")):
            rec = store.create(rec, media)
    except store.ExistingSubmission as existing:
        return cmd_recover(argparse.Namespace(id=existing.record["id"]))
    except (store.Refused, store.GaveUp):
        raise
    except store.StoreError as e:
        raise store.StoreError(
            f"{e} — the hub may still have saved the card. Submit the same card again once: if it was saved, "
            f"that finds it and says how to get it to Slack."
        ) from e
    try:
        ts = slackapi.post(cards.card_blocks(rec, 1, "open"), cards.card_text(rec, 1), **config.channel_args(rec))
    except Exception as exc:
        resp = getattr(exc, "response", None)
        status = getattr(resp, "status_code", None) if resp is not None else None
        definite_rejection = False
        if resp is not None and (status is None or status < 500):
            try:
                definite_rejection = resp.get("ok") is False
            except Exception:
                definite_rejection = False
        if definite_rejection:
            # Slack explicitly rejected the request: never hard-delete unconditionally (which can race with a
            # concurrent deputy approval or fail open on read error). Use atomic CAS store.update so an untouched
            # draft is cleanly withdrawn (allowing a fresh retry) while any concurrent decision/call is preserved.
            err_msg = str(exc)[:300]
            try:
                withdrawn = store.update(rec["id"], lambda r: store.withdraw_untouched(r, f"Slack rejected post: {err_msg}"))
            except Exception:
                withdrawn = False
            print(f"{rec['id']} was not posted: Slack rejected it ({core.one_line(err_msg)}). "
                  + ("It was withdrawn; correct the error and submit the same card again." if withdrawn
                     else f"Run `approvals recover {rec['id']}`."), file=sys.stderr)
        else:
            # Ambiguous failure (timeout, network error, 5xx): Slack may have accepted the post.
            # Keep the record intact and mark post_uncertain so retries do not post a duplicate.
            err_msg = str(exc)[:300]
            try:
                store.update(
                    rec["id"],
                    lambda r: r.update(post_uncertain={"at": store.iso(), "error": err_msg})
                    if not r.get("thread_ts") else None,
                )
            except Exception:
                pass
            print(f"{rec['id']} is saved, but Slack may not have it ({core.one_line(err_msg)}). "
                  f"Do not submit it again: run `approvals recover {rec['id']}`.", file=sys.stderr)
        raise
    try:
        link = slackapi.permalink(ts, **config.channel_args(rec))
    except Exception:
        link = None
    _save_pending_receipt(
        rec["id"],
        ts=ts,
        link=link,
        channel_id=config.channel_args(rec).get("channel_id"),
        set_id=rec.get("set_id"),
        set_pos=rec.get("set"),
    )
    rec = _attach_slack_receipt(rec["id"], ts, link)
    if thread and thread.get("readable"):
        try:
            small_ts = slackapi.post(cards.small_blocks(rec), cards.card_text(rec, 1), thread_ts=thread["root_ts"], channel_id=thread["channel"])
            store.update(rec["id"], lambda r: r["thread"].__setitem__("small_ts", small_ts))
        except Exception as e:
            print(f"Could not post in the linked Slack conversation ({e}); link the approval card there yourself.", file=sys.stderr)
    _publish_journey(rec, 1)
    if card.get("journey") or cards.pictures(card):
        _share_pictures(rec["id"], 1)
    if rec.get("card_dirty") or card.get("journey") or cards.pictures(card):
        core.refresh_and_clear(rec["id"])
    _video_in_thread(rec["id"], 1)
    _post_evidence(rec, card.get("evidence"))
    print(rec["id"])
    print(link)
    return rec


def _pending_receipt_path(rid):
    return config.HOME / "pending_receipts" / f"{rid}.json"


def _save_pending_receipt(rid, *, ts, link=None, channel_id=None, set_id=None, set_pos=None):
    path = _pending_receipt_path(rid)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"id": rid, "ts": ts, "link": link, "saved_at": store.iso()}
        if channel_id:
            payload["channel_id"] = channel_id
        if set_id:
            payload["set_id"] = set_id
        if set_pos:
            payload["set"] = set_pos
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2))
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError:
        pass


def _load_pending_receipt(rid):
    path = _pending_receipt_path(rid)
    try:
        return json.loads(path.read_text()) if path.is_file() else None
    except Exception:
        return None


def _clear_pending_receipt(rid):
    try:
        _pending_receipt_path(rid).unlink(missing_ok=True)
    except OSError:
        pass


def _attach_slack_receipt(rid, ts, link=None):
    def _attach_slack_post(r):
        if r.get("thread_ts") and r["thread_ts"] != ts:
            raise store.Refused(
                f"{r['id']} already has Slack receipt {r['thread_ts']}; refusing to overwrite with {ts}."
            )
        r.pop("post_uncertain", None)
        r["thread_ts"] = ts
        if not r.get("last_seen"):
            r["last_seen"] = ts
        if link and not r.get("link"):
            r["link"] = link
        if r.get("versions") and not r["versions"][0].get("ts"):
            r["versions"][0]["ts"] = ts
        core.ensure_submitted(r)
        return r

    last_err = None
    for attempt in range(3):
        try:
            rec = store.update(rid, _attach_slack_post)
            _clear_pending_receipt(rid)
            return rec
        except store.Refused:
            raise
        except store.StoreError as err:
            last_err = err
            if attempt < 2:
                time.sleep(attempt + 1)
    link_note = f" ({link})" if link else ""
    raise store.StoreError(
        f"{last_err} — Slack already posted {rid} at ts={ts}{link_note}, but saving the receipt failed after 3 attempts. "
        f"Do NOT re-submit (that would risk a duplicate). Recover by original ID without posting again: "
        f"`approvals recover {rid}`"
    ) from last_err


def _extract_slack_card_ids(root):
    """Extract structured approval card IDs from Slack Block Kit metadata (never free-text mentions)."""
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


def _verify_slack_root_for_card(rec, ts):
    """Verify via Slack that `ts` is a root message in `rec`'s expected channel and structurally belongs to `rec['id']`."""
    rid = rec["id"]
    ch_args = config.channel_args(rec)
    expected_channel = ch_args.get("channel_id")
    try:
        msgs = slackapi.replies(ts, **ch_args)
    except Exception as exc:
        raise store.Refused(
            f"Could not verify Slack root ts={ts} for {rid} in the card's expected channel ({exc}); "
            f"refusing to attach an unverified timestamp."
        ) from exc
    if not msgs:
        raise store.Refused(
            f"Slack returned no root message for ts={ts} in {rid}'s expected channel; refusing to attach."
        )
    root = msgs[0]
    if root.get("ts") != ts or root.get("thread_ts") not in (None, "", ts):
        raise store.Refused(
            f"Slack message ts={ts} is not a thread root (root ts={root.get('ts')}, thread_ts={root.get('thread_ts')}); "
            f"refusing to attach."
        )
    msg_channel = root.get("channel")
    if msg_channel and expected_channel and msg_channel != expected_channel:
        raise store.Refused(
            f"Slack message ts={ts} is in channel {msg_channel}, expected {expected_channel} for {rid}; refusing to attach."
        )
    found_ids = _extract_slack_card_ids(root)
    if found_ids != {rid}:
        raise store.Refused(
            f"Slack message ts={ts} does not structurally belong to {rid} (found card IDs: {sorted(found_ids) or 'none'}); "
            f"refusing to attach an unrelated or ambiguous message."
        )


def cmd_recover(a):
    """Attach a missing Slack receipt to an existing request by original ID without posting a second Slack card."""
    rid = a.id
    rec = store.load(rid)
    saved = _load_pending_receipt(rid) or {}
    explicit_ts = (getattr(a, "ts", None) or "").strip() or None

    if rec.get("thread_ts"):
        if explicit_ts and rec["thread_ts"] != explicit_ts:
            raise store.Refused(
                f"{rid} already has Slack receipt {rec['thread_ts']}; refusing to overwrite with {explicit_ts}."
            )
        _clear_pending_receipt(rid)
        print(rec["id"])
        print(rec.get("link") or "")
        return rec

    saved_ts = saved.get("ts")
    if saved_ts and explicit_ts and explicit_ts != saved_ts:
        raise store.Refused(
            f"{rid} has a local pending receipt for ts={saved_ts}, which conflicts with --ts {explicit_ts}; "
            f"refusing to overwrite and keeping the saved receipt intact."
        )

    ts = explicit_ts or saved_ts
    if not ts:
        raise store.Refused(
            f"{rid} has no saved Slack receipt locally or on the hub. Independently check the target Slack channel "
            f"and confirm no submit is still in flight first: "
            f"if {rid} is already in Slack, run `approvals recover {rid} --ts <slack_ts>`; "
            f"if you verified nothing was posted and no submit is running, run `approvals withdraw {rid} \"<why>\"`, "
            f"verify `approvals show {rid}` reads `withdrawn`, then submit the same card once."
        )

    if saved_ts and ts == saved_ts:
        link = saved.get("link")
    else:
        # No matching local pending receipt: verify the Slack root, card ID, and channel before attaching.
        _verify_slack_root_for_card(rec, ts)
        link = None

    if not link:
        try:
            link = slackapi.permalink(ts, **config.channel_args(rec))
        except Exception:
            link = None

    rec = _attach_slack_receipt(rid, ts, link)
    card = (rec.get("versions") or [{}])[0].get("card") or {}
    _publish_journey(rec, 1)
    if card.get("journey") or cards.pictures(card):
        _share_pictures(rid, 1)
    if rec.get("card_dirty") or card.get("journey") or cards.pictures(card):
        core.refresh_and_clear(rid)
    _video_in_thread(rid, 1)
    print(rec["id"])
    print(rec.get("link") or link or "")
    return rec


def _card_actor(rec, *, asker=None):
    """A process or registered owner works outside the roster. Pod Base identifies its current terminal."""
    actor = pods.name(pods.here())
    seat = (rec.get("reach") or {}).get("seat") or {}
    if seat.get("registry_member"):
        asker = _approval_asker(terminal=True) if asker is None else asker
        return asker.get("actor") if asker.get("member") == seat["registry_member"] else None
    if actor:
        return actor
    if rec.get("asker") and not rec.get("transferred_from") and not rec.get("retired_asker"):
        asker = _approval_asker(terminal=True) if asker is None else asker
        if asker.get("member") == rec["asker"]:
            return asker.get("actor")
    if not os.environ.get("PD_PROCESS") or not seat:
        return None
    asker = _approval_asker(terminal=True) if asker is None else asker
    if asker.get("member") == os.environ.get("PD_OWNER_MEMBER"):
        return asker.get("actor")
    return None


def _bind_process_seat(rec, me):
    old = rec.get("reach") or {}
    # Keep the exact seat already on the card, including hyphens in either
    # part of its name. A signed process owner has no legacy pod directory.
    if (old.get("seat") or {}).get("registry_member"):
        if store.ACTOR.get() == pods.name(old["seat"]):
            me.update(seat=old["seat"], agent=store.ACTOR.get())
        else:
            me["seat"] = None
        return
    if (not me.get("seat") and old.get("seat") and os.environ.get("PD_PROCESS")
            and store.ACTOR.get() == pods.name(old["seat"])):
        me.update(seat=old["seat"], agent=store.ACTOR.get())


def _owns_card(rec, me):
    old = rec.get("reach") or {}
    if old.get("record_only"):
        return bool(me.get("session_id") and me["session_id"] == old.get("session_id"))
    _bind_process_seat(rec, me)
    if rec.get("transferred_from"):
        return bool(me.get("session_id") and pods.same(old.get("seat"), me.get("seat"))
                    and (not old.get("session_id") or store.same_family(old["session_id"], me["session_id"])))
    if me.get("session_id") and (old.get("session_id") == me["session_id"] or reach.is_agent(old, me)):
        return True
    if (me.get("session_id") and rec.get("asker") and not rec.get("retired_asker")
            and not (old.get("seat") or {}).get("pod_command")
            and (not old.get("session_id") or store.same_family(old["session_id"], me["session_id"]))):
        asker = _approval_asker(terminal=True)
        if asker.get("member") == rec["asker"] and asker.get("session") == me["session_id"]:
            return True
    return False


def _check_owner(rec, me):
    if rec.get("transferred_from") and not _owns_card(rec, me):
        raise store.Refused(f"{rec['id']} now belongs to {rec['agent']}. Run this command from that seat.")


def _refresh_owner(rec, me):
    _check_owner(rec, me)
    reach.refresh(rec, me)


def _check_revision(rec, previous=None):
    if previous is not None and rec["versions"][-1]["n"] != previous:
        raise store.Refused(f"{rec['id']} already has a newer version. Read it before revising.")
    return rec["status"] in core.FINAL or bool(rec.get("reopened"))


def _archive_settlement(rec, state):
    v = rec["versions"][-1]
    v.setdefault("settled_status", state)
    for key in ("decision", "answers", "withdrawn", "done", "taken_back", "offer_answer", "headline"):
        if (value := rec.pop(key, None)) is not None:
            v.setdefault(key, value)
    return v


def _round_kind(state):
    return "milestone" if state in ("approved", "done") else "revision"


def _reopen_round(rec, kind, reason, round_label):
    state = rec["status"]
    v = _archive_settlement(rec, state)
    kind = kind or _round_kind(state)
    rec["status"] = "revising"
    rec["open_question"] = None
    core.end_sleep(rec)
    rec["reopened"] = {"version": v["n"], "from_status": state, "kind": kind, "reason": reason, "at": store.iso(),
                       **({"round_label": round_label} if round_label else {})}
    rec["card_dirty"] = True
    store.event(rec, "reopened", version=v["n"], from_status=state, reopen_kind=kind, text=reason)


def cmd_ask(a):
    def check(rec):
        if rec["status"] in core.FINAL:
            approver = config.card_target(rec)["approver_name"]
            _die(f"Refused (B-1679): {a.id} is already {rec['status']}. A new version will put it in {approver}'s Waiting "
                 f"queue and morning list. {store.continue_ask(a.id)} For an unblocked FYI, use `pd say`.")

    check(store.load(a.id))

    def fn(rec):
        check(rec)
        send = core.conversation_send(rec)
        _refresh_owner(rec, reach.capture())
        rec["open_question"] = {"text": a.question, "at": store.iso()}
        if not rec.get("reopened"):
            rec["status"] = "question"
        if (cards.also_on(rec, len(rec["versions"])) or {}).get("sent_at"):
            rec["card_dirty"] = True
        core.mark_acked(rec)
        store.event(rec, "question", text=a.question)
        return rec, send, len(rec["events"]) - 1
    rec, send, asked = store.update(a.id, fn)
    blocks = cards.question_blocks(rec, a.question)
    text = f"{cards.signed(rec)} asks: {a.question}"
    ts = slackapi.post(blocks, text, thread_ts=rec["thread_ts"], broadcast=True, **config.channel_args(rec))

    def posted(r):
        # The post is the question's line in the thread, so the event carries its Slack id, as an ack's does: the pod
        # dashboard draws the two as one line by that id.
        r["open_question"]["ts"] = ts
        r["events"][asked]["ts"] = ts
    store.update(a.id, posted)
    core.post_to_teammate(a.id, send, text, blocks)
    print(f"Asked in the thread of {a.id}. The answer will arrive as an [Approvals] message.")


def _answers_a_reply(rec):
    """Whether a reply on the card (his, or a teammate's) came after the version on screen went up: a new version
    then answers it."""
    since = rec["versions"][-1].get("posted_at") or rec.get("created") or ""
    return any(e.get("kind") in ("feedback", "answer", "comment") and e.get("at", "") >= since for e in rec.get("events") or [])


def _revise_as_reply(rid, n, prev, answer, post_once=None):
    """A version that answers a reply goes under it as the agent's answer and one line saying the card changed; the
    card at the top shows the new version. A whole card there buries the answer he came back for (Amir, November 22,
    2026: "I can't get a giant blob as a response because I can't actually find the answer to my ... question in it")."""
    rec = store.load(rid)
    blocks = cards.reply_version_blocks(rec, n, answer, store.now())
    changes = rec["versions"][n - 1]["card"]["changes"]
    author = cards.signed(rec)
    text = f"{author}: {answer}" if answer else f"{author} updated the card ({cards.version_label(n)}): {changes}"
    _post_revision_reply(rec, n, answer, text, blocks, post_once)
    _share_pictures(rid, n, post_once)
    core.refresh_and_clear(rid)
    _video_in_thread(rid, n, post_once)
    if prev.get("line_ts"):   # the channel line announcing the version before is out of date
        try:
            slackapi.delete(prev["line_ts"], **config.channel_args(rec))
        except Exception as e:
            print(f"(couldn't take down v{prev['n']}'s line in the channel: {e})", file=sys.stderr)
    said = "your answer and one line saying the card changed are" if answer else "one line saying the card changed is"
    print(f"{rid} v{n}: {said} in the thread under the reply; the first post now shows v{n}.")


def _post_revision_reply(rec, n, answer, text, blocks, post_once=None):
    post = lambda: slackapi.post(blocks, text, thread_ts=rec["thread_ts"], **config.channel_args(rec))
    ts = post_once("reply", post) if post_once else post()

    def fn(r):
        send = core.conversation_send(r)
        if not any(e.get("kind") == "ack" and e.get("ts") == ts for e in r.get("events", [])):
            # Saving this version already acknowledged the notices sent at that point.
            # Its delayed publication must not acknowledge feedback on the saved version.
            # JSON null denotes no notice acknowledgement; [] (and a missing field in
            # older records) can be read as an explicit answer to a waiting notice.
            store.event(r, "ack", text=answer or text, ts=ts, acknowledges=None, version=n)
            if answer:
                store.event(r, "answered", text=answer, ts=ts, back=False)
        return send
    send = store.update(rec["id"], fn)
    copy = lambda: core.post_to_teammate(rec["id"], send, text, blocks)
    if post_once:
        post_once("teammate_reply", copy)
    else:
        copy()


_REVISE_ANSWERS_REQUIRED = """Not posted yet. A new version of a card he is reading says what it answers, in an `answers` field: either his reply that asked for this change, quoted, or "correction:" and the fact on the card that was wrong. Add it, then run this again.

  If this version adds to or changes what you are asking (more money, another split, another piece stacked on it), it is a new ask, and a new ask is never a new version: it waits for his answer on this card, or goes to the agent he is working it through with.
  If his reply reopened the design or the plan (other options, another journey, "hold on", "work it out with someone"), he isn't deciding yet: post no version, do the work, and bring it back once, whole, where he is working it through."""


class RevisionPublication:
    """Receipts for the non-idempotent Slack operations of one saved version.

    A timed-out record write can be read back; a timed-out Slack post cannot
    safely be sent again. Keep its returned receipt on the original machine
    before asking the hub to save it, and leave an unresolved attempt alone.
    """

    def __init__(self, rid, n, key, *, card=None):
        if not re.fullmatch(r"[A-Z]+-\d+", rid) or not re.fullmatch(r"[0-9a-f]{32}", key):
            raise store.Refused("Invalid saved revision publication receipt.")
        self.label = f"{rid} v{n}"
        self.path = config.HOME / "pending_revisions" / f"{rid}-v{n}-{key}.json"
        self.card = card

    def __enter__(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.lock = self.path.with_suffix(".lock").open("a")
        try:
            try:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise store.Refused(f"{self.label} is already being published.") from error
            if self.card is not None:
                self.receipts = {}
                self.assets = self.asset_hashes(self.card)
                self.save()
            elif self.path.is_file():
                saved = json.loads(self.path.read_text())
                self.receipts, self.assets = saved["receipts"], saved["assets"]
                if any(self.file_hash(path) != digest for path, digest in self.assets.items()):
                    raise store.Refused(f"{self.label}: the original media changed. Restore the saved version's files first.")
            else:
                raise store.Refused(f"{self.label} is saved, but its local publication receipts are missing. "
                                    "Return to the original machine to resume, or check the Slack thread and "
                                    "use revise --new-version to deliberately replace it.")
        except BaseException:
            self.lock.close()
            raise
        return self

    def __exit__(self, *exc):
        self.lock.close()

    @staticmethod
    def file_hash(path):
        try:
            with Path(path).expanduser().open("rb") as file:
                return hashlib.file_digest(file, "sha256").hexdigest()
        except OSError:
            return None

    @classmethod
    def asset_hashes(cls, card):
        paths = [p for _, p, _ in cards.pictures(card)]
        paths.extend(journey.screen_files(journey.entries(card)))
        paths.extend(p for _, p in cards.embedded_videos(card))
        paths.extend(card[k] for k in ("image", "video") if card.get(k))
        return {str(path): cls.file_hash(path) for path in paths}

    def save(self):
        with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as file:
            tmp = Path(file.name)
            try:
                json.dump({"receipts": self.receipts, "assets": self.assets}, file)
                file.flush()
                os.fsync(file.fileno())
                os.replace(tmp, self.path)
            finally:
                tmp.unlink(missing_ok=True)

    def once(self, step, perform, *, retryable=False):
        if step in self.receipts:
            receipt = self.receipts[step]
            if "result" in receipt:
                return receipt["result"]
            if not retryable:
                raise store.Refused(f"{self.label}: the {step} publication has an unknown outcome. "
                                    "Check the existing Slack content. To deliberately replace this version, "
                                    "run revise with --new-version.")
        if not retryable:
            self.receipts[step] = {"started": True}
            self.save()
        result = perform()
        self.receipts[step] = {"result": result}
        self.save()
        return result


def _finish_saved_revision(rec, publication):
    rid, n = rec["id"], len(rec["versions"])
    saved = rec["versions"][-1]["revision_post"]
    _post_saved_revision(rec, n, saved, publication.once)

    def complete(r):
        _check_revision(r, n)
        current = r["versions"][-1]["revision_post"]
        if current["key"] != saved["key"]:
            raise store.Refused(f"{rid} v{n} changed while it was being published.")
        current["done"] = True

    store.update(rid, complete)
    publication.path.unlink(missing_ok=True)


def cmd_revise(a):
    rec, base_rev = store.read(a.id)
    about = (rec.get("decides") or {}).get("id") or store._decision_target(rec)
    card = _load_card(a.card, about=about)
    draft_hash = hashlib.sha256(json.dumps({k: v for k, v in card.items() if k != "about"},
                                          ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    me = reach.capture()
    record_only = bool((rec.get("reach") or {}).get("record_only"))
    same_session = _owns_card(rec, me) if record_only else False
    managed = not me.get("seat") and any(os.environ.get(k) for k in ("PD_OWNER_MEMBER", "PD_OWNER_SEAT", "AGENT_ID"))
    asker = _approval_asker(required=record_only and not same_session, terminal=managed and not record_only)
    if asker.get("actor"):
        me.update(agent=asker["agent"])
    elif asker:
        me.update(agent=asker["agent"], session_id=asker["session"], runtime=asker["tool"], seat=None)
    if not record_only:
        _check_owner(rec, me)
    prev = rec["versions"][-1]
    if "continues" not in card and (prior := cards.continues(prev)):
        card["continues"] = prior
    if "recipients" not in card and "recipients" in prev["card"]:
        card["recipients"] = prev["card"]["recipients"]   # a new version keeps whom it goes to
    new_round = _check_revision(rec)
    if (prior_post := prev.get("revision_post")) and not getattr(a, "new_version", False):
        same = draft_hash == prior_post["draft_hash"] and a.answer == prior_post["answer"]
        original_author = not prev.get("actor") or prev["actor"] == (asker.get("actor") or store.ACTOR.get())
        if not prior_post["done"] and same and original_author:
            with RevisionPublication(a.id, prev["n"], prior_post["key"]) as publication:
                current = store.load(a.id)
                _check_revision(current, prev["n"])
                latest = current["versions"][-1]["revision_post"]
                if latest["key"] != prior_post["key"]:
                    raise store.Refused(f"{a.id} v{prev['n']} changed while recovering its publication.")
                if not latest["done"]:
                    _finish_saved_revision(current, publication)
            return
        if prior_post["done"] and same and original_author:
            # If the final receipt was saved but its acknowledgement was lost,
            # the original machine still has its journal. Ordinary subsequent
            # revisions keep their existing behavior, even with the same draft.
            publication = RevisionPublication(a.id, prev["n"], prior_post["key"])
            if publication.path.is_file():
                with publication:
                    publication.path.unlink(missing_ok=True)
                print(f"{a.id} v{prev['n']} is already posted.")
                return
    answers = card.get("answers")
    if isinstance(answers, str) and len(answers) > 400:
        _die(f"Not posted yet. The `answers` field is {len(answers)} characters long. Shorten it to at most 400 characters and run this again.")
    if (not new_round or "answers" in card) and not cards._text(answers, 400):
        _die(_REVISE_ANSWERS_REQUIRED)
    errs = cards.validate(dict(card, stands=cards.stands_for(rec, card)), revision=True, previous=prev["card"],
                          card_id=a.id, new_round=new_round)
    if not getattr(a, "allow_future_time", False):
        errs.extend(clock_guard.check_card_future_clock_times(card))
    if errs:
        _die("Card refused:\n- " + "\n- ".join(errs))
    _check_cited_attribution(card, skip_id=a.id)
    n = len(rec["versions"]) + 1
    version = _card_version(n, card, actor=asker.get("actor") or store.ACTOR.get(),
                            author=asker.get("agent"))
    media = _media(card, n, _prepare_media(card, version))
    reply = bool(a.answer) or _answers_a_reply(rec)
    publication_key = uuid4().hex
    version["revision_post"] = {"key": publication_key, "draft_hash": draft_hash, "answer": a.answer, "reply": reply,
                                "new_round": new_round, "had_thread": bool(rec.get("thread_ts")), "done": False}

    def add(r):
        if _check_revision(r, prev["n"]) != new_round:
            raise store.Refused(f"{a.id} changed state while this version was being prepared. Run the revision again.")
        if not record_only:
            _refresh_owner(r, me)
        core.mark_acked(r)
        previous = r["versions"][-1]
        if card.get("continues") and card["continues"] != cards.continues(previous):
            core.add_continuity_line(r, card["continues"])
        next_version = dict(version)
        if r["status"] in core.FINAL:
            _reopen_round(r, card.get("reopen_kind"), cards.revision_summary(card), card.get("round_label"))
        if reopened := r.pop("reopened", None):
            if not previous.get("settled_status"):
                _archive_settlement(r, reopened["from_status"])
            next_version["reopen_kind"] = reopened.get("kind") or card.get("reopen_kind") or _round_kind(reopened["from_status"])
            if label := reopened.get("round_label") or card.get("round_label"):
                next_version["round_label"] = label
            next_version["timeline_start"] = len(r.get("timeline") or [])
        r["versions"].append(next_version)
        r["status"] = "pending"
        r["open_question"] = None
        if r.get("decision"):
            # The answer was to the earlier version; this one gets its own.
            previous["decision"] = r["decision"]
        r["decision"] = None
        if r.get("answers"):
            # A row left exactly as it was keeps its answer; a changed row, or one that closed unanswered, is asked again.
            previous["answers"] = r["answers"]
            before = {cards.part_id(p, j): p for j, p in enumerate(prev["card"].get("parts") or [], 1)}
            r["answers"] = {pid: a for j, p in enumerate(card.get("parts") or [], 1)
                            if (pid := cards.part_id(p, j)) in r["answers"] and before.get(pid) == p
                            and (a := r["answers"][pid])["verdict"] in ("approved", "declined", "chose")}
        core.settle(r)
        hours = card.get("deadline_hours") or cards.TYPES[card["type"]]["hours"]
        r["deadline"] = store.iso(core.target_deadline(store.now(), hours, r.get("target")))
        r["title"] = card["title"]
        r["card_dirty"] = True
        store.event(r, "revised", version=n)
        send = cards.also_on(r, n - 1)
        if not new_round and send and send.get("handed") and not (send.get("returned_at") or send.get("handed_back_at")):
            person = next(p for p in config.settings()["team"].values() if p["user"] == send["user"])
            handed = send["handed"]
            directive = {k: handed[k] for k in ("actor", "directive", "reason") if k in handed}
            core.add_hand(r, n, handed["by"], person, hours=handed.get("hours"), directive=directive)
        author = r["versions"][n - 1].get("author") or r["agent"]
        core.tell_reviewer(r, f"{author} posted v{n}" + (f' ("{core.one_line(card["changes"])}")' if card.get("changes") else "")
                              + f". If it changes your read, post it with `approvals note {r['id']} --file <note.md>`.",
                           kind="posted")
        core.tell_deputy(r, f"{author} posted v{n}" + (f' ("{core.one_line(card["changes"])}")' if card.get("changes") else "")
                            + f". Your call on v{n - 1}, if you made one, doesn't carry to this version. {core.make_your_call(r)}",
                         kind="posted")
        return r
    with RevisionPublication(a.id, n, publication_key, card=card) as publication:
        with store.approval_asker(asker.get("proof")):
            try:
                rec = store.update(a.id, add, media, expected_rev=base_rev)
            except store.Refused:
                raise
            except store.StoreError as error:
                # A transport timeout is not a refusal. The hub may have
                # committed the exact version before the caller lost its reply.
                uncertain = store.StoreError(
                    f"{a.id} v{n} save unconfirmed ({publication_key}). Keep the original request. "
                    "Check the saved version and answers before continuing. Do not submit another version. "
                    f"{error}")
                try:
                    rec = store.load(a.id)
                except store.StoreError as read_error:
                    raise uncertain from read_error
                if (rec["id"] != a.id or len(rec["versions"]) != n or rec["versions"][-1]["n"] != n
                        or rec["versions"][-1].get("revision_post", {}).get("key") != publication_key):
                    raise uncertain from error
        _finish_saved_revision(rec, publication)


def _post_saved_revision(rec, n, saved, post_once):
    rid = rec["id"]
    prev = rec["versions"][n - 2]
    card = rec["versions"][n - 1]["card"]
    answer = saved["answer"]
    _publish_journey(rec, n, post_once)
    if rec.get("thread_ts"):
        if saved["had_thread"] and saved["reply"] and not any(v.get("settled_status") for v in rec["versions"][:-1]):
            _revise_as_reply(rid, n, prev, answer, post_once)
            return
        if saved["had_thread"] and answer:
            author = cards.signed(rec)
            _post_revision_reply(rec, n, answer, f"{author}: {answer}",
                                 cards.answer_blocks(rec, answer, store.now()), post_once)
    # A version posted on its own goes at the bottom of the thread, where he reads; an earlier copy there shrinks to a line.
    rec = store.load(rid)
    if not saved["had_thread"]:
        if not rec.get("thread_ts") and (rec.get("post_uncertain") or rec.get("submit_key") or _load_pending_receipt(rid)):
            print(f"{rid} v{n} is saved in the record only. It was not posted: {rid} has never reached Slack, "
                  f"and posting here could duplicate a submit still in flight. Run `approvals recover {rid}` to get "
                  f"it there; its Slack card shows v{n} once it has one.", file=sys.stderr)
            return
        # Card was orphaned before its initial Slack post: post v{n} as the root message and heal thread_ts + events.
        ts_root = rec.get("thread_ts") or post_once("root", lambda: slackapi.post(
            cards.card_blocks(rec, n, "open"), cards.card_text(rec, n), **config.channel_args(rec)))
        link = slackapi.permalink(ts_root, **config.channel_args(rec))

        def _heal(r):
            if r.get("thread_ts") and r["thread_ts"] != ts_root:
                raise store.Refused(f"{rid} has another Slack root receipt. Check the original thread.")
            r["thread_ts"] = ts_root
            if not r.get("last_seen"):
                r["last_seen"] = ts_root
            r["link"] = link
            r["versions"][n - 1]["ts"] = ts_root
            core.ensure_submitted(r)

        store.update(rid, _heal)
        _share_pictures(rid, n, post_once)
        core.refresh_and_clear(rid)
        _video_in_thread(rid, n, post_once)
        print(f"{rid} v{n} posted to Slack (card had no prior Slack thread): {link}")
        return
    _share_pictures(rid, n, post_once)
    rec = store.load(rid)
    ts_new = post_once("copy", lambda: slackapi.post(cards.card_blocks(rec, n, core.mode_for(rec)), cards.card_text(rec, n),
                                                   thread_ts=rec["thread_ts"], **config.channel_args(rec)))
    store.update(rid, lambda r: r["versions"][n - 1].__setitem__("copy_ts", ts_new))
    core.refresh_and_clear(rid)
    _video_in_thread(rid, n, post_once)
    text = f"{cards.signed(rec)} posted {cards.version_label(n)}: {card['title']}"
    ts_line = post_once("line", lambda: slackapi.post(cards.new_version_blocks(rec, n), text,
                                                   thread_ts=rec["thread_ts"], broadcast=True, **config.channel_args(rec)))
    store.update(rid, lambda r: r["versions"][n - 1].__setitem__("line_ts", ts_line))
    if prev.get("line_ts") and not saved["new_round"]:
        try:
            slackapi.delete(prev["line_ts"], **config.channel_args(rec))
        except Exception as e:
            print(f"(couldn't take down v{prev['n']}'s line in the channel: {e})", file=sys.stderr)
    print(f"{rid} v{n} posted in the original thread, with a line in the channel.")


def cmd_ack(a):
    rec = store.load(a.id)
    me = reach.capture(a.agent)
    _check_owner(rec, me)
    name = cards.signed(rec)
    blocks = [cards.md(f"🤖 *{cards.esc(name)}:* {cards.esc(a.text)}"),
              cards.ctx(f"Acknowledged by the agent · {rec['id']} · {cards.when(store.now())}")]
    text = f"{name}: {a.text}"
    ts = None
    if rec.get("thread_ts"):
        ts = slackapi.post(blocks, text, thread_ts=rec["thread_ts"], **config.channel_args(rec))

    def fn(r):
        _refresh_owner(r, me)
        return core.acknowledge(r, a.text, ts), core.conversation_send(r)
    kinds, send = store.update(a.id, fn)
    core.post_to_teammate(a.id, send, text, blocks)
    message = f"Acknowledged in the thread of {a.id}" if ts else f"Acknowledged on {a.id}"
    print(message + (f" ({', '.join(kinds)})." if kinds else "."))


def cmd_done(a):
    def fn(rec):
        _refresh_owner(rec, reach.capture())
        if rec["status"] != "approved":
            return rec["status"] + (f" with {len(cards.open_rows(rec))} part(s) still open" if cards.open_rows(rec) else "")
        rec["done"] = {"text": a.readback, "at": store.iso()}
        rec["status"] = "done"
        core.mark_acked(rec)
        store.event(rec, "done", text=a.readback)
        return "ok"
    r = store.update(a.id, fn)
    if r != "ok":
        _die(f"{a.id} is {r}, not approved; nothing marked done.")
    core.refresh_and_clear(a.id)
    print(f"{a.id} marked Done on its card.")


def cmd_withdraw(a):
    def fn(rec):
        _refresh_owner(rec, reach.capture())
        if rec["status"] in ("done", "declined", "withdrawn"):
            return rec["status"]
        rec["status"] = "withdrawn"
        rec["withdrawn"] = {"text": a.why, "at": store.iso()}
        core.mark_acked(rec)
        rec["open_question"] = None
        rec["card_dirty"] = True
        store.event(rec, "withdrawn", text=a.why)
        core.tell_deputy(rec, f'{rec["agent"]} withdrew it: "{core.one_line(a.why)}".')
        return "ok"
    asker = a.asker or {}
    with store.approval_asker(asker.get("proof") if asker.get("actor") else None):
        r = store.update(a.id, fn)
    if r != "ok":
        _die(f"{a.id} is {r}; nothing to withdraw.")
    core.refresh_and_clear(a.id)
    print(f"{a.id} withdrawn; its card says why and has no buttons.")


def _seat_parts(handle):
    managed = re.fullmatch(r"(area|pod-[0-9]+)-(.+)", handle or "")
    if managed:
        return managed.groups()
    pod, sep, copy = (handle or "").rpartition("-")
    return (pod, copy) if sep and pod and copy else (None, None)


def _registered_seat(handle, member):
    pod, copy = _seat_parts(handle)
    if not pod or not copy or not member:
        return None
    return {"seat": {"pod": pod, "copy": copy, "registry_member": member}}


def _signed_continuing_owner(card_id, me):
    asker = _approval_asker(terminal=True)
    if (not asker.get("actor") or not asker.get("member") or not asker.get("proof")
            or not asker.get("session") or asker["session"] != me.get("session_id")):
        raise store.Refused(f"Receive {card_id} from the signed Pod Base session that holds it.")
    return asker


def _destination(name, me, rec):
    if pods.name(me.get("seat")) == name:
        return me
    if re.fullmatch(r"(area|pod-[0-9]+)-(.+)", name):
        try:
            member = pods.registry_member(name)
        except pods.Unreadable as error:
            raise store.Refused(str(error)) from error
        return _registered_seat(name, member["member"])
    old = rec.get("reach") or {}
    here = me.get("seat") or {}
    found = pods.command(me.get("cwd"))
    cmd = here.get("pod_command") or (found[0] if found else config.file_settings().get("pod_command"))
    hs = here.get("herdr_session") or me.get("herdr_session")
    if cmd:
        try:
            rows = pods.listed(cmd, hs)
        except pods.Unreadable:
            rows = {}
        for (pod, copy), (sid, _) in rows.items():
            if f"{pod}-{copy}" == name:
                seat = {"pod_command": cmd, "herdr_session": hs, "pod": pod, "copy": copy}
                return dict((reach.running(sid) if sid else None) or {}, seat=seat)
    candidates = [r.get("reach") or {} for r in store.all_records()]
    matching = [candidate for candidate in candidates if pods.name(candidate.get("seat")) == name]
    if matching:
        return max(matching, key=lambda r: r.get("updated") or "")
    if pods.name(old.get("seat")) == name:
        return old
    raise store.Refused(f"Can't find pod seat {name}. Use its exact pod-and-copy name, or run the transfer from that seat.")


def _assign(rec, dest, reason):
    old = rec.get("reach") or {}
    before, after = rec["agent"], pods.name(dest["seat"])
    from_seat = pods.name(old.get("seat"))
    rec["agent"] = after
    rec["reach"] = dict(dest, agent=after, earlier_ids=[])
    rec["transferred_from"] = before
    previous_revision = rec.get("owner_revision", 0)
    rec["owner_revision"] = previous_revision + 1
    for item in rec.get("outbox", []):
        if item.get("to") or item.get("job_decision_target"):
            continue
        if item.get("delivered_at") or item.get("seen_by_agent") or item.get("acked_at"):
            # Keep the original recipient of a reply without rewriting older expiry notices.
            if item.get("kind") in core.REPLIES:
                item.setdefault("delivered_owner_revision", previous_revision)
        elif item.get("sent_at") or item.get("typed_at"):
            # The old session may have received it while the card changed hands.
            item.setdefault("return_owner_revision", previous_revision)
            item.setdefault("return_receipt", core.return_receipt(old))
        else:
            core.requeue_return(item)
    line = f"Transferred from {before} to {after}" + (f": {reason}" if reason else "")
    detail = {"from_agent": before, "from_seat": from_seat, "to_agent": after, "reason": reason}
    rec.setdefault("timeline", []).append(dict(detail, kind="transfer", text=line, at=store.iso()))
    store.event(rec, "transferred", text=line, **detail)
    rec["card_dirty"] = True
    return line


def _post_transfer(rec, line):
    if rec.get("thread_ts"):
        slackapi.note(rec["thread_ts"], cards.esc(line), **config.channel_args(rec))


def _transferable(rec):
    # The deputy returned a bounced card to its requester for revision; settled cards can also change owners
    # before being reopened in the same thread (e.g. when a retired seat's continuing owner hands it off).
    return rec["status"] in store.IN_PROGRESS or rec["status"] in ("bounced", *store.SETTLED)


def cmd_transfer(a):
    me = reach.capture()
    rec = store.load(a.id)
    _bind_process_seat(rec, me)
    receiving = bool(rec.get("retired_asker"))
    expected = getattr(a, "if_current", None)
    asker = {}
    dest = None
    if _transferable(rec):
        if receiving:
            asker = _signed_continuing_owner(a.id, me)
            if a.to_agent == asker["actor"]:
                dest = _registered_seat(a.to_agent, asker["member"])
                if not dest:
                    raise store.Refused(f"Receive {a.id} from the signed Pod Base session that holds it.")
            else:
                try:
                    target = pods.registry_member(a.to_agent)
                except pods.Unreadable as error:
                    raise store.Refused(str(error)) from error
                dest = _registered_seat(a.to_agent, target["member"])
                if not dest:
                    raise store.Refused(f"Can't find pod seat {a.to_agent}. Use its exact pod-and-copy name.")
            if expected is None:
                expected = (rec["versions"][-1]["n"], rec.get("owner_revision", 0))
        else:
            dest = _destination(a.to_agent, me, rec)

    def transfer(r):
        if not _transferable(r):
            raise store.Refused(f"{a.id} is {r['status']}. A transfer needs an open or settled card.")
        if expected is not None and tuple(expected) != (r["versions"][-1]["n"], r.get("owner_revision", 0)):
            raise store.Refused(f"{a.id} changed version or requester. Read the current card before transferring it.")
        if dest is None or bool(r.get("retired_asker")) != receiving:
            raise store.Refused(f"{a.id} changed while finding its new owner. Try the transfer again.")
        mine = bool(me.get("session_id") and pods.name(me.get("seat")) == a.to_agent)
        former = any(e["kind"] == "transferred" and e.get("from_seat") == a.to_agent for e in r.get("events", []))
        settled_active = r["status"] in store.SETTLED and (r["status"] != "expired" or bool(r.get("asker")))
        if not receiving:
            if settled_active and not _owns_card(r, me):
                raise store.Refused(f"{a.id} belongs to {r['agent']}. Transfer a settled card from the current owner's seat.")
            if not settled_active and not (_owns_card(r, me) or (mine and not former)):
                raise store.Refused(f"{a.id} belongs to {r['agent']}. Transfer it from the current owner's or the new owner's seat.")
        if pods.same((r.get("reach") or {}).get("seat"), dest["seat"]):
            raise store.Refused(f"{a.id} already belongs to {a.to_agent}.")
        return r, _assign(r, dest, a.reason)

    if receiving and dest:
        token = store.ACTOR.set(asker["actor"])
        try:
            with store.approval_asker(asker["proof"]):
                rec, line = store.update(a.id, transfer)
        finally:
            store.ACTOR.reset(token)
    else:
        rec, line = store.update(a.id, transfer)
    _post_transfer(rec, line)
    core.refresh_and_clear(a.id)
    print(f"{a.id}: {line}. The same card and thread stay with it.")


def cmd_reopen(a):
    me = reach.capture()
    rec = store.load(a.id)
    _bind_process_seat(rec, me)
    receiving = bool(rec.get("retired_asker"))
    expected = None
    asker = {}
    dest = None
    if receiving and rec["status"] in core.FINAL:
        asker = _signed_continuing_owner(a.id, me)
        dest = _registered_seat(asker["actor"], asker["member"])
        if not dest:
            raise store.Refused(f"Receive {a.id} from the signed Pod Base session that holds it.")
        expected = (rec["versions"][-1]["n"], rec.get("owner_revision", 0))

    def reopen(r):
        state = r["status"]
        if state not in core.FINAL:
            raise store.Refused(f"{a.id} is {state}. Use `approvals revise {a.id} <card.json>` to post the next version.")
        if bool(r.get("retired_asker")) != receiving:
            raise store.Refused(f"{a.id} changed while checking its owner. Try reopening it again.")
        line = None
        if receiving:
            if expected is not None and tuple(expected) != (r["versions"][-1]["n"], r.get("owner_revision", 0)):
                raise store.Refused(f"{a.id} changed version or requester. Read the current card before reopening it.")
            if dest is None:
                raise store.Refused(f"Receive {a.id} from the signed Pod Base session that holds it.")
            line = _assign(r, dest, a.reason)
        elif _owns_card(r, me):
            _refresh_owner(r, me)
        elif (me.get("session_id") and me.get("seat") and not r.get("transferred_from")
                and not r.get("asker")):
            line = _assign(r, me, a.reason)
        else:
            raise store.Refused(f"{a.id} belongs to {r['agent']}. Reopen it from the owner's seat.")
        _reopen_round(r, a.kind, a.reason, a.round_label)
        return r, line

    if receiving and dest:
        token = store.ACTOR.set(asker["actor"])
        try:
            with store.approval_asker(asker["proof"]):
                rec, line = store.update(a.id, reopen)
        finally:
            store.ACTOR.reset(token)
    else:
        rec, line = store.update(a.id, reopen)
    if line:
        _post_transfer(rec, line)
    core.refresh_and_clear(a.id)
    print(f"{a.id} reopened in its original thread. Use `approvals revise {a.id} <card.json>` to post the next version.")


def cmd_record(a):
    if not (a.approved or a.declined or a.choice):
        _die("Say what they answered: --approved, --declined, or --choice <option>.")
    where_l = (a.where or "").strip().lower()
    if where_l == "deputy" or "auto-approv" in where_l:
        _die("Deputy auto-approvals must go through `approvals call --approve --pol POL-...`, never `approvals record`.")
    rec, me = store.load(a.id), reach.capture()
    _check_owner(rec, me)
    if rec.get("reopened") and rec["status"] == "revising":
        _die(f"{a.id} was reopened for a new version. Use `approvals revise {a.id} <card.json>`.")
    verdict = "approved" if a.approved or a.choice else "declined"
    by_owner = _owns_card(rec, me)
    what = f"part {a.part} " if a.part else ""
    said = f"{a.id} {what}recorded as {'picked ' + a.choice if a.choice else verdict} ({a.where})."
    if store.keeps_answers():
        # The record takes it, and the hub carries it out as it does every answer.
        detail = {"where": a.where, **({"choice": a.choice} if a.choice else {"verdict": verdict}),
                  **({"part": a.part} if a.part else {})}
        if by_owner and verdict == "approved":
            detail["by_owner"] = True
        try:
            store.give({"card": a.id, "version": len(rec["versions"]), "what": "record",
                        "via": "recorded", "key": f"record:{a.id}:{secrets.token_hex(8)}", "words": a.words,
                        "detail": detail})
        except store.Refused as refused:
            _die(f"Not recorded: {refused}.")
        print(said)
        return
    def record(r):
        _check_owner(r, me)
        return core.record_answer(r, verdict, a.words, a.where, a.part, a.choice, by_owner=by_owner)
    r = store.update(a.id, record)
    if r != "ok":
        _die(f"Not recorded: {r}.")
    core.refresh_and_clear(a.id)
    print(said)


def cmd_status(a):
    prior = getattr(a, "continues", None)
    if prior is not None and not cards.valid_continues(prior):
        _die('--continues must name an approval ID, for example AP-1234.')
    if prior == a.id:
        _die(f"{a.id} cannot continue itself. Name the earlier approval.")
    if a.text == "-":
        a.text = sys.stdin.read().strip()
    if not a.text and not a.headline and a.part_of is None and not a.stands_alone and not prior:
        _die("Say what happened, or give a --headline, --part-of, --stands-alone or --continues.")
    frame = a.part_of if a.part_of is not None else (None if a.stands_alone else core.UNSET)
    kind = ("next" if a.next else "on_you" if a.on_you else "waiting" if a.waiting_on else
            "their_answer" if a.their_answer else "done")
    reporting = a.text or a.headline or frame is not core.UNSET

    def fn(rec):
        me = reach.capture()
        _check_owner(rec, me)
        if prior and rec["status"] not in ("pending", "revising"):
            raise store.Refused(f"{a.id} is {rec['status']}. Only pending or revising cards can be backfilled with --continues.")
        if rec["status"] == "withdrawn":
            return "withdrawn"
        part = None
        if a.part:
            j = _row(rec, a.part)
            if not j:
                return f"has no part {a.part}"
            part = cards.part_id(rec["versions"][-1]["card"]["parts"][j - 1], j)
        if prior and prior != cards.continues(rec["versions"][-1]):
            rec["versions"][-1]["continues"] = prior
            core.add_continuity_line(rec, prior)
            store.event(rec, "continued", continues=prior, version=len(rec["versions"]))
            rec["card_dirty"] = True
        if reporting:
            reach.refresh(rec, me)
            core.mark_acked(rec)
            core.add_status(rec, a.text, kind, part, a.headline, frame)
        return "ok"
    r = store.update(a.id, fn)
    if r != "ok":
        _die(f"{a.id} {r}; nothing added.")
    core.refresh_and_clear(a.id)
    rec = store.load(a.id)
    if a.text and kind == "on_you":
        # It waits on the approver: the thread says so, as a question would.
        slackapi.note(rec["thread_ts"], f"⏳ {cards.signed(rec)} is waiting on you: {a.text}", **config.channel_args(rec))
    print(f"{a.id}: the card shows it" + (" and the morning list counts it as waiting on the approver." if a.text and kind == "on_you" else
                                          " and keeps it off the approver's morning list until a later line." if a.text and kind == "waiting" else "."))


def _row(rec, part):
    return core.row(rec, part)


def cmd_answer(a):
    """An answer in the thread, with the verdict first. It counts as the acknowledgement and reopens a card
    that was waiting on its agent, with no new version."""
    rec = store.load(a.id)
    if a.receipt is not None:
        return _answer_process_comment(a, rec)
    me = reach.capture(a.agent)
    _check_owner(rec, me)
    if rec.get("reopened") and rec["status"] == "revising":
        _die(f"{a.id} was reopened for a new version. Use `approvals revise {a.id} <card.json>`.")
    blocks = cards.answer_blocks(rec, a.text, store.now())
    text = f"{cards.signed(rec)}: {a.text}"
    ts = None
    if rec.get("thread_ts"):
        ts = slackapi.post(blocks, text, thread_ts=rec["thread_ts"], **config.channel_args(rec))

    def fn(r):
        send = core.conversation_send(r)
        _refresh_owner(r, me)
        kinds = core.acknowledge(r, a.text, ts)
        back = r["status"] == "revising"
        if back:
            r["status"] = "pending"
            r["card_dirty"] = True
        store.event(r, "answered", text=a.text, ts=ts, back=back)
        return back, back and cards.handed(r), send
    back, handed, send = store.update(a.id, fn)
    core.post_to_teammate(a.id, send, text, blocks)
    message = f"Answered in the thread of {a.id}" if ts else f"Answered on {a.id}"
    if back:
        core.refresh_and_clear(a.id)
        message += (". The card stays with the teammate" if handed else "; the card is back with the approver as it stands")
    print(message + ".")


def _answer_process_comment(a, rec):
    hub = store.hub_client()
    if not (hub.call("GET", "/health")[1].get("record") if hub else store.record()):
        raise store.Refused(f"Receipt {a.receipt} needs the shared approval card record.")
    if not any((item.get("process_route") or {}).get("receipt") == a.receipt for item in rec["outbox"]):
        raise store.Refused(f"{a.id} has no comment received on line {a.receipt}. --receipt takes the Pod Base line "
                            "the comment arrived on (the --to line of its pd say reply), not the press number.")
    asker = _approval_asker(terminal=True, reply=(a.id, a.receipt))
    target = asker.get("reply") or {}
    member = asker.get("member")
    if not member or (target.get("card"), target.get("line")) != (a.id, a.receipt):
        raise store.Refused(f"Reply to receipt {a.receipt} from its signed Pod Base seat.")

    def source(doc):
        matches = []
        for item in doc["outbox"]:
            route = item.get("process_route") or {}
            if (route.get("receipt") != a.receipt or route.get("ref") != item["ref"]
                    or core.process_route_state(route) not in ("received", "handled")):
                continue
            if original := core.process_comment_event(doc, item):
                matches.append((route, original))
        if len(matches) != 1:
            raise store.Refused(f"{a.id} has no matching comment for receipt {a.receipt}.")
        return matches[0]

    route, original = source(rec)
    version = route.get("version") or original.get("version") or target.get("version")

    def recorded(doc):
        return any(event.get("kind") == "answered" and event.get("receipt") == a.receipt
                   and event.get("member") == member and event.get("text") == a.text
                   for event in doc.get("events", []))

    if route["state"] == "handled" and recorded(rec):
        print(f"Approval reply posted: {a.id} receipt {a.receipt}")
        return

    def find_slack_reply(address, ts):
        try:
            return slackapi.thread_reply(address["thread_ts"], ts, address["channel"])
        except Exception as error:
            log.warning("Could not verify Slack message %s for %s receipt %s: %s", ts, a.id, a.receipt, error)
            return None

    slack = asker.get("slack")
    if ("slack" not in asker and original["via"] == "slack" and not original.get("copy_ts")
            and rec.get("thread_ts") and original.get("ts")):
        possible = {"channel": config.card_target(rec)["channel"], "thread_ts": rec["thread_ts"],
                    "message_ts": original["ts"]}
        if find_slack_reply(possible, original["ts"]):
            slack = possible

    ts = post_key = recovered_key = None
    if slack:
        thread, channel = slack["thread_ts"], slack["channel"]
        digest = hashlib.sha256(a.text.encode()).hexdigest()
        post_key = f"reply:{a.id}:{a.receipt}:{member}:{channel}:{thread}:{digest}"
        if not (ts := store.comment_post(post_key)):
            text = f"{asker['agent']}: {a.text}"
            legacy_key = f"reply:{a.id}:{a.receipt}:{digest}"
            if legacy_ts := store.comment_post(legacy_key):
                existing = find_slack_reply(slack, legacy_ts) if route.get("member") == member else None
                if existing and existing.get("text") == text:
                    ts, recovered_key = legacy_ts, legacy_key
                else:
                    log.warning("Unconfirmed earlier Slack post for %s receipt %s; keeping the answer on the card",
                                a.id, a.receipt)
            else:
                blocks = cards.answer_blocks(rec, a.text, store.now(), author=asker["agent"])
                try:
                    ts = slackapi.post(blocks, text, thread_ts=thread, channel_id=channel, verify_thread=True)
                except Exception as error:
                    raise store.Refused(f"Could not post the reply in the Slack thread of {a.id}: {error}") from error
                if not isinstance(ts, str) or not re.fullmatch(r"[0-9]+\.[0-9]{1,6}", ts):
                    raise store.Refused(f"Slack did not confirm the reply in the thread of {a.id}.")
                # Keep the confirmed post if the card write fails.
                try:
                    store.keep_comment_post(post_key, ts)
                except OSError:
                    log.exception("Saving the Slack posting receipt for %s receipt %s failed", a.id, a.receipt)

    def finish(doc):
        current, _ = source(doc)
        if not recorded(doc):
            store.event(doc, "answered", text=a.text, ts=ts, receipt=a.receipt, member=member,
                        **({"version": version} if version is not None else {}),
                        **({"slack": slack} if ts and slack else {}),
                        **({"actor": asker["actor"]} if asker.get("actor") else {}))
        current["state"] = "handled"

    store.update(a.id, finish)
    if ts:
        try:
            store.forget_comment_post(recovered_key or post_key)
        except OSError:
            log.exception("Removing the Slack posting receipt for %s receipt %s failed", a.id, a.receipt)
    print(f"Approval reply posted: {a.id} receipt {a.receipt}")


def cmd_repoint(a):
    """Every open request whose answers go to session OLD goes to session NEW instead, in every Slack workspace this
    machine serves. For a launcher that starts an agent again in a new session with nothing of the old one's history,
    as a pod restore does; a moved copy or a continuation is found by itself."""
    if reach.running is reach._default_running:
        live = reach.running_many((a.new, a.old))
        new, old_live = live.get(a.new), live.get(a.old)
    else:
        new, old_live = reach.running(a.new), reach.running(a.old)
    if not new:
        _die(f"Session {a.new} isn't running on this machine, so nothing was changed.")
    if old_live:
        _die(f"Session {a.old} is still running, so its answers stay with it; nothing was changed.")
    homes = [config.HOME] if os.environ.get("APPROVALS_HOME") else config.homes()
    moved, blocked = [], []
    for home in homes:
        config.use(home)
        try:
            config.require()
            config.bot_token()
        except config.ConfigError:
            continue   # a workspace this machine can't serve has no cards from it
        if not store.same_family(a.old, a.new):
            blocked.append(str(home))
            continue
        for rec in store.open_records(session_id=a.old):
            if store.update(rec["id"], lambda r: r.get("status") in store.OPEN and reach.take_over(r, a.old, new)):
                moved.append(rec["id"])
        rv = store.reviewer()
        if rv and rv["reach"].get("session_id") == a.old:   # the reviewer's role moves with it too
            store.set_reviewer(dict(rv, reach=dict(new, agent=rv["reach"].get("agent"))))
            moved.append(f"the {', '.join(rv['types'])} cards it reviews")
        d = store.deputy()
        if d and d["reach"].get("session_id") == a.old:   # and the deputy's
            store.set_deputy(dict(d, reach=dict(new, agent=d["reach"].get("agent"))))
            moved.append("the deputy's role")
    if moved:
        print(f"Answers to {', '.join(moved)} now go to session {a.new}.")
    elif not blocked:
        print(f"No open request was waiting on session {a.old}.")
    if blocked:
        print(f"Sessions {a.old} and {a.new} belong to different fork families in {', '.join(blocked)}; nothing there was changed.")


def cmd_review(a):
    """This session becomes the one reviewer of the workspace's cards of some types; running it again from another
    session moves the role there. --off: nobody reviews. Neither: say who does."""
    if a.off:
        store.set_reviewer(None)
        print("No session reviews cards now.")
        return
    if not a.types:
        rv = store.reviewer()
        print(f"{rv['reach']['agent']} reviews {', '.join(rv['types'])} cards, from session {rv['reach']['session_id']} "
              f"on {rv['reach']['machine']}." if rv else "No session reviews cards.")
        return
    types = [t.strip() for t in a.types.split(",") if t.strip()]
    unknown = [t for t in types if t not in cards.TYPES]
    if unknown:
        _die(f"Not a card type: {', '.join(unknown)}. The types are {', '.join(cards.TYPES)}.")
    who = reach.capture(a.agent)
    if not who["session_id"]:
        _die("This shell isn't a Claude, Codex or Antigravity session, so nothing could reach you. Run `approvals review` in your own session.")
    role = {"types": types, "reach": who, "test": config.is_test_run(), "since": store.iso()}
    signed = _approval_asker(terminal=True)
    if all(signed.get(key) for key in ("proof", "member", "actor")):
        role.update(member=signed["member"], actor=signed["actor"])
    store.set_reviewer(role)
    print(f"You now review every {', '.join(types)} card as {who['agent']}. "
          f"Run `approvals inbox` to read new cards, versions and answers. "
          f"Post your read with `approvals note <id> --file <note.md>`.")


def cmd_note(a):
    """The reviewer's read of a card, in its thread under the reviewer's name. It changes nothing on the card, and
    the approver may answer before it lands."""
    rv = store.reviewer()
    me = reach.capture()
    if not rv or not _reviewer_here(rv, me, _approval_asker(terminal=True) if _reviewer_signed(rv) else {}):
        _die("Only the reviewer can post a note" + (f", and the reviewer is {rv['reach']['agent']}. If this "
             f"session has taken over its work, run `approvals review --types {','.join(rv['types'])}` here first." if rv else
             "; no session reviews cards now."))
    text = Path(a.file).read_text().strip()
    if not text:
        _die(f"{a.file} is empty.")
    if len(text) > 2900:
        _die(f"The note is {len(text)} characters; one Slack post shows about 2,900, so cut it.")
    rec = store.load(a.id)
    name = rv["reach"]["agent"]
    ts = slackapi.post(cards.note_blocks(rec, name, text, store.now()), f"{name}: {text}", thread_ts=rec["thread_ts"], **config.channel_args(rec))
    store.update(a.id, lambda r: store.event(r, "review_note", by=name, text=text, ts=ts))
    print(f"Your read is in the thread of {a.id}.")


def _mode(d):
    return "auto-approval is on" if d.get("live") else "it runs as a dry run"


def _print_deputy(d):
    if not d:
        print("Nobody is the deputy.")
        return
    address = d["reach"]
    if address.get("session_id") and address.get("machine"):
        print(f"{address['agent']} is the deputy, from session {address['session_id']} on {address['machine']}, and {_mode(d)}.")
    else:
        print(f"{address['agent']} is the deputy and {_mode(d)}. The deputy has no active session.")


def cmd_deputy(a):
    """The deputy hears every card and makes its own call. An appointed deputy uses its registered tab.
    For an independent deputy, running this again from another session moves the role there, keeping its mode.
    --live and --dry-run switch the mode, from any session,
    where the hub keeps its own settings; where the record keeps them, only the approver switches it, with the button
    on the morning summary. --off: nobody is the deputy. None of these: say who is."""
    d = store.deputy()
    if getattr(a, "pending", False):
        me = reach.capture()
        if not d or not me["session_id"] or not _holds(d, me, store.set_deputy, deputy=True):
            _die("Read missed reviews from the deputy's current session.")
        for rec in store.all_records(shared=True, open_only=True):
            n = len(rec["versions"])
            if (not n or rec["status"] not in ("pending", "question") or not rec.get("thread_ts")
                    or rec.get("target") is not None or bool(rec.get("test")) != bool(d.get("test"))
                    or (core.deputy_asked(d, rec) if core.appointed_deputy(d)
                        else (rec.get("reach") or {}).get("session_id") == me["session_id"])
                    or not rec.get("deadline") or store.parse(rec["deadline"]) <= store.now()
                    or any(call["version"] == n for call in (rec.get("calls") or ()))
                    or core._not_callable(rec, n)):
                continue
            print(f"{rec['id']} v{n}  {rec['title']}")
        return
    if a.off:
        store.set_deputy(None)
        print("Nobody is the deputy now.")
        return
    if a.live or a.dry_run:
        if store.keeps_answers():
            _die(f"Only {config.settings()['approver_name']} switches auto-approval, with the button on the morning "
                 f"summary; it is {_mode(d) if d else 'off, as nobody is the deputy'}.")
        if not d:
            _die("No session is the deputy, so there's no auto-approval to switch.")
        if bool(d.get("live")) == bool(a.live):
            print(f"Nothing changed: {_mode(d)} for {d['reach']['agent']}.")
            return
        store.set_deputy(dict(d, live=bool(a.live), live_since=store.iso() if a.live else None))
        print(f"Auto-approval is on now: {d['reach']['agent']}'s approve reaches the asking agent as "
              f"{config.settings()['approver_name']}'s yes." if a.live else
              f"Auto-approval is paused: {d['reach']['agent']}'s calls are recorded and shown, and nothing is approved.")
        return
    if not a.agent:
        _print_deputy(d)
        return
    who = reach.capture(a.agent)
    test = config.is_test_run()
    actor = os.environ.get("PD_OWNER_SEAT")
    standing = actor == "area-approver"
    if core.appointed_deputy(d):
        asker = _approval_asker(terminal=True)
        if asker.get("member") == d["member"] or who["agent"] == d["reach"]["agent"]:
            if not _appointed_deputy_proof(d, who, asker):
                _die("The appointed deputy uses its active registered tab.")
            if who["agent"] == d["reach"]["agent"] and test == bool(d.get("test")):
                _print_deputy(d)
                return
            actor = d["actor"]
            standing = True
    if not who["session_id"]:
        _die("This shell isn't a Claude, Codex or Antigravity session, so nothing could reach you. Run `approvals deputy` in your own session.")
    live = bool(d and d.get("live"))   # a restored session picks up where the old one stood
    if not actor and d and d["reach"]["agent"] == who["agent"]:
        actor = d.get("actor")
    address = {"agent": who["agent"]} if standing else who
    deputy = {"reach": address, "live": live, "test": test, "since": store.iso(),
              "live_since": d.get("live_since") if live else None}
    if actor:
        deputy["actor"] = actor
    store.set_deputy(deputy)
    print(f"This session is now the deputy, as {who['agent']}, and {_mode({'live': live})}: every new card, each new "
          f"version and everything {config.settings()['approver_name']} says on a card other than a plain yes reaches "
          f"you here as an [Approvals] message. Make your call on the version you read with "
          f"`approvals call <id> --version <n> --approve|--bounce|--his --why \"<why>\"`."
          + core.also_instruction())


WHY_MAX = 300


def cmd_call(a):
    """The deputy's call on a card's newest version: approve it for the approver, or leave it for him. Recorded and
    shown on the card either way; an approve is his yes only when auto-approval is on."""
    repair = getattr(a, "repair_review", None)
    reviewed_version = getattr(a, "version", None)
    catch_up = getattr(a, "catch_up", False)
    if reviewed_version is not None and reviewed_version < 1:
        _die("--version must be a positive card version.")
    if catch_up and reviewed_version is None:
        _die("--catch-up requires the --version you reviewed.")
    if repair is not None and (not a.approve or a.also is not None or a.urgent or a.pol is not None
                               or a.pol_version is not None or a.idempotency_key is not None
                               or reviewed_version is not None):
        _die("Use --repair-review only with --approve and --why.")
    d = store.deputy()
    me = reach.capture()
    if core.appointed_deputy(d):
        proof = _appointed_deputy_proof(d, me)
        if not proof:
            _die("Make this call from the appointed deputy's active registered tab.")
    elif not d or not me["session_id"] or not _holds(d, me, store.set_deputy, deputy=True):
        _die("Only the deputy's own session can make a call" + (f", and that is {d['reach']['agent']}'s session. If this "
             f"session has taken over its work, run `approvals deputy --agent \"{d['reach']['agent']}\"` here first." if d else
             "; nobody is the deputy now."))
    else:
        proof = None
    managed = d.get("actor") == "area-approver"
    if managed and repair is None and reviewed_version is None:
        _die("Give the version you reviewed with --version <n>. Use approvals show to read the current version.")
    why = sys.stdin.read() if a.why == "-" else a.why
    why = (why or "").strip()
    if not why:
        _die("Say why, in one or two sentences for the approver: he reads it on the card and in the morning summary.")
    if len(why) > WHY_MAX:
        _die(f"The why is {len(why)} characters; keep it under {WHY_MAX}, one or two sentences.")
    name, live = d["reach"]["agent"], bool(d.get("live"))
    what = "approve" if a.approve else ("bounce" if getattr(a, "bounce", False) else "his")
    pol_id = getattr(a, "pol", None)
    pol_version = getattr(a, "pol_version", None)
    if managed and repair is None and live and what == "approve" and (
        not pol_id or not core.POL_ID_RE.fullmatch(pol_id) or pol_version is None or pol_version < 1
    ):
        _die("Give the current active policy with --pol POL-<id> and --pol-version <n>, or leave the card with the approver.")
    idem_key = (getattr(a, "idempotency_key", None) or "").strip() or None
    if store.keeps_answers():
        # The record takes the call, and the hub carries it out as it does every answer.
        detail = {
            **({"also": a.also} if a.also is not None else {}),
            **({"urgent": True} if a.urgent else {}),
            **({"pol_id": pol_id} if pol_id else {}),
            **({"pol_version": pol_version} if pol_version is not None else {}),
            **({"catch_up": True} if catch_up else {}),
        }
        rec = store.load(a.id)
        if repair is not None:
            try:
                review = json.loads(Path(repair).read_text(encoding="utf-8"))
            except (OSError, ValueError) as error:
                _die(f"Cannot read the repair review: {error}")
            if error := core.repair_review_error(rec, d, review):
                _die(error)
            who = core.who(rec)
            detail["repair_review"] = review
            reviewed_version = review["version"]
        try:
            store.give({"card": a.id, "version": reviewed_version or len(rec["versions"]), "what": f"call:{what}",
                        "via": "deputy", "key": idem_key or f"call:{a.id}:{secrets.token_hex(8)}", "words": why,
                        "session": me["session_id"], "detail": detail, **({"proof": proof} if proof else {})})
        except store.Refused as refused:
            _die(f"Not recorded: {refused}.")
    else:
        if repair is not None:
            _die("A repair review requires a workspace where the record takes answers.")

        def call_current(rec):
            if reviewed_version is not None and reviewed_version != len(rec["versions"]):
                return "that version was replaced; read the newest version"
            if catch_up:
                if not rec.get("deadline") or store.parse(rec["deadline"]) <= store.now():
                    return "it closed with no answer by its deadline"
                if any(call["version"] == reviewed_version for call in (rec.get("calls") or ())):
                    return "that version already has a deputy call"
            return core.call(
                rec, what, why, name, live, a.also, urgent=a.urgent,
                pol_id=pol_id, pol_version=pol_version, idempotency_key=idem_key,
            )

        r = store.update(a.id, call_current)
        if r != "ok":
            _die(f"Not recorded: {r}.")
        if what != "bounce":
            core.refresh_and_clear(a.id)
    if repair is not None:
        print(f"{a.id}: approved for {who} by {name} under {review['decision']}.")
        return
    who = config.settings()["approver_name"]
    if what == "bounce":
        print(f"{a.id}: bounced back to {store.load(a.id)['agent']} (never sent to {who}).")
        return
    if a.also is not None:
        rec = store.load(a.id)
        send = rec["also"][-1]
        name = send["name"]
        if send.get("sent_at"):
            delivery = f"also sent to {name}"
        elif send.get("send_after"):
            delivery = (f"goes to {name} at {cards.when(store.parse(send['send_after']))}, "
                        f"when {name}'s working hours start")
        else:
            delivery = f"goes to {name} as a direct message within a minute"
        if send.get("urgent"):
            delivery += ", as urgent"
        print(f"{a.id}: left for {who} and {delivery}.")
        return
    print(f"{a.id}: left for {who}; the card shows your why." if what == "his" else
          f"{a.id}: approved for {who}; its agent has his yes, and the card shows your why." if live else
          f"{a.id}: a dry run, so nothing was approved and its agent heard nothing; the card shows you would have approved it.")


def cmd_undo(a):
    """Synchronously undo a deputy auto-approval and demote its POL-* to demoted_paused (RQ-1721 A4)."""
    me = reach.capture()
    by = a.by or me.get("agent") or config.settings()["approver_name"]
    r = store.update(a.id, lambda rec: core.undo_auto_approval(rec, by, a.why))
    if r != "ok":
        _die(f"Not undone: {r}.")
    core.refresh_and_clear(a.id)
    print(f"{a.id} auto-approval undone and policy demoted (if stamped).")


def _stamp(iso):
    """'Nov 9 4:47 pm', in the workspace's time zone."""
    d = cards.local(datetime.fromisoformat(iso))
    return d.strftime("%b ") + str(d.day) + " " + cards.clock(d)


def _took(start, end):
    mins = int((datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() // 60)
    return f"{mins // 1440}d {mins % 1440 // 60}h" if mins >= 1440 else f"{mins // 60}h {mins % 60}m" if mins >= 60 else f"{mins}m"


def _history_button_answer(event, card_or_part):
    """What was selected, when the answered version establishes it. The submit control is not saved."""
    where = event.get("where")
    if where not in ("button", "Approve all") or any(event.get(key) is not None for key in ("words", "items", "edited")):
        return None
    label = None
    verdict = event["verdict"]
    choice = event.get("choice")
    if where == "button" and not card_or_part.get("parts"):
        options = card_or_part.get("options") or []
        if choice is not None:
            if verdict in ("approved", "chose") and any(option.get("name") == choice for option in options):
                label = choice
        elif verdict == "approved" and not options:
            label = card_or_part.get("yes_label")
        elif verdict == "declined":
            label = card_or_part.get("no_label")
    if label:
        return f'selected {json.dumps(label, ensure_ascii=False)} (stored as {verdict}, exact button label unavailable)'
    source = "Approve all, " if where == "Approve all" else ""
    return f'recorded as {verdict} ({source}exact button label unavailable)'


def _happened(rec):
    """What happened on a card, in order, one line each: facts from its record."""
    who = config.card_target(rec)["approver_name"]
    versions = {v["n"]: v for v in rec["versions"]}
    events = rec.get("events") or []
    out = []
    agent = next((e["from_agent"] for e in events if e["kind"] == "transferred"), rec["agent"])
    for e in events:
        k, at = e["kind"], _stamp(e["at"])
        said = f': "{core.one_line(e["text"])}"' if e.get("text") else ""
        if k == "call":
            mode = "" if e.get("call") == "his" else " (auto-approval)" if e.get("live") else " (dry run)"
            send = None
            if e.get("also") is not None:
                send = next((s for s in rec.get("also", []) if s["version"] == e["version"] and not s.get("handed")), None)
            also = f", also to {send['name']}" if send else ""
            urgent = ", urgent" if e.get("urgent") else ""
            out.append(f"{at}  {e['by']} on v{e['version']}: " + ("approve" if e["call"] == "approve" else "left it for him")
                       + f"{mode}{also}{urgent}. Why: \"{core.one_line(e['why'])}\"")
        elif k == "also_sent":
            held = f", held until {_stamp(e['send_after'])} for quiet hours" if e.get("send_after") else ""
            out.append(f"{at}  sent v{e['version']} to {e['name']} in a direct message{held}")
        elif k == "also_handed_back":
            out.append(f"{at}  {e['name']} handed v{e['version']} back to {who}")
        elif k == "handed":
            out.append(f"{at}  {who} handed v{e['version']} to {e['name']}, back to him {_stamp(e['return_at'])} if unanswered")
        elif k == "returned":
            out.append(f"{at}  back with {who}: {e['name']} hadn't answered")
        elif k == "mine":
            out.append(f"{at}  {who} took v{e['version']} back from {e['name']}")
        elif k in ("feedback", "answer", "comment"):
            out.append(f"{at}  {core.answerer(rec, e)} replied{said}")
        elif k in ("decision", "part"):
            version = versions.get(e["version"], {})
            card = version.get("card") or {}
            member = cards.teammate(rec, e)
            by = "his deputy" if e.get("where") == "deputy" else member or who
            subject = f"v{e['version']}"
            target = card
            if k == "part":
                n = e["part"]
                parts = card.get("parts") or []
                target = parts[n - 1] if 1 <= n <= len(parts) else {}
                row = f"part {n}"
                if target.get("id"):
                    row += f" [{target['id']}]"
                title = target.get("title")
                row += f' {json.dumps(title, ensure_ascii=False)}' if title else " (row title unavailable)"
                subject = f"{row} on {subject}"
            elif card.get("title") and card["title"] != rec["title"]:
                subject += f' {json.dumps(card["title"], ensure_ascii=False)}'
            answer = _history_button_answer(e, target)
            if answer is None:
                where = e.get("where")
                where = "recorded answer" if where in ("button", "Approve all") else core.where_said(where)
                whose = f"{member}'s" if member else "his own"
                extra = (f", picked {e['choice']}" if e.get("choice") else f", items {e['items']}" if e.get("items") is not None
                         else f", with {whose} edited words" if e.get("edited") else "")
                answer = f"{e['verdict']} ({where}{extra})"
            result = "expired at the deadline" if e.get("where") == "deadline" else f"{by} {answer}"
            out.append(f"{at}  {subject} · {result}, "
                       f"{_took(version.get('posted_at') or rec['created'], e['at'])} after posting"
                       + (f': "{core.one_line(e["words"])}"' if e.get("words") else ""))
        elif k == "taken_back":
            out.append(f"{at}  {who} took back the auto-approval")
        elif k == "removed":
            out.append(f"{at}  {who} removed it from his list")
        elif k == "withdrawn":
            out.append(f"{at}  {agent} withdrew it{said}")
        elif k == "revised":
            out.append(f"{at}  {agent} posted v{e['version']}")
        elif k == "question":
            out.append(f"{at}  {agent} asked{said}")
        elif k == "transferred":
            agent = e["to_agent"]
            out.append(f"{at}  {e['text']}")
        elif k == "reopened":
            out.append(f"{at}  {agent} reopened it from {e['from_status']}{said}")
        elif k == "continued":
            out.append(f"{at}  Continues {e['continues']}")
        elif k == "expired":
            out.append(f"{at}  no answer by the deadline")
        elif k == "done":
            out.append(f"{at}  done{said}")
    return out


def cmd_history(a):
    """Cards newest first, each with what happened on it in order: for the deputy to see how an asker's recent cards
    of a kind went, and how its own calls compare with what the approver did. Facts only, no ranking."""
    since = store.iso(store.now() - timedelta(days=a.days)) if a.days else None
    shown = 0
    for rec in store.history_records(a.agent, a.type, since, a.limit, a.calls):
        print(f"{rec['id']}  {_stamp(rec['created'])}  {rec['type']}  {rec['agent']}: {rec['title']}")
        for line in _happened(rec):
            print(f"    {line}")
        print()
        shown += 1
    if not shown:
        print("No cards match.")


def cmd_names(a):
    for summary in store.names(a.days, test=config.is_test_run()):
        print(_name_line(summary))


def cmd_pictures(a):
    """Save the newest version's pictures, as the card uploaded them to Slack or the record, so an agent session can look at them."""
    rec = store.load(a.id)
    v = rec["versions"][-1]
    files = ([("image", v["image_file_id"])] if v.get("image_file_id") else []) + [
        (key, ref) for key, ref in (v.get("files") or {}).items() if not key.endswith(":card")]   # skip the carousel's fitted copies
    seen = {key for key, _ in files}
    media_files = [
        (key, name) for key, name in (v.get("media") or {}).items()
        if key not in seen and key != "video" and not key.endswith(":video") and not key.endswith(":card")
    ]
    videos = ([v["video_url"]] if v.get("video_url") else []) + list((v.get("videos") or {}).values())
    if not files and not media_files and not videos:
        print(f"{a.id} v{v['n']} has no pictures.")
        return
    folder = Path(a.dir).expanduser() if a.dir else Path(tempfile.mkdtemp(prefix=f"{a.id}-"))
    folder.mkdir(parents=True, exist_ok=True)
    for key, ref in files:
        print(slackapi.download(ref["id"] if isinstance(ref, dict) else ref, folder, key.replace(":", "-")))
    for key, name in media_files:
        ext = Path(name).suffix.lower() or ".png"
        dest = folder / f"{key.replace(':', '-')}{ext}"
        dest.write_bytes(store.get_media(name))
        print(dest)
    for url in videos:
        print(f"video: {url}")


def cmd_fork(a):
    if a.fork:
        store.add_fork(a.fork, a.same_as)
    families = store.forks()
    for fork, family in sorted(families.items()):
        print(f"{fork} {family}")
    if not families:
        print("No forks registered.")


def _reconcile_inbox_return(rid):
    rec = store.load(rid)
    matches = {}
    for item in rec.get("outbox", []):
        target = item.get("return_receipt") or {}
        if ("return_owner_revision" not in item or item.get("delivered_at") or item.get("acked_at")
                or target.get("machine") != config.machine() or not target.get("session_id")):
            continue
        if transcripts.typed(transcripts.transcript(target.get("runtime"), target["session_id"]), item["ref"]):
            matches[item["ref"]] = (item["return_owner_revision"], target)

    def confirm(doc):
        confirmed = []
        for item in doc.get("outbox", []):
            ref = item["ref"]
            if (item.get("delivered_at") or item.get("acked_at") or ref not in matches
                    or matches[ref] != (item.get("return_owner_revision"), item.get("return_receipt"))):
                continue
            item["delivered_at"] = store.iso()
            owner = item.pop("return_owner_revision")
            if owner != doc.get("owner_revision", 0):
                item["delivered_owner_revision"] = owner
            item.pop("return_receipt")
            store.event(doc, "delivered", ref=ref, source="original session transcript")
            confirmed.append(ref)
        return confirmed

    confirmed = store.update(rid, confirm) if matches else []
    for ref in confirmed:
        print(f"{rid}: confirmed delivery in the recorded session (ref {ref}).")
    if not confirmed:
        print(f"{rid}: no new delivery receipt in the recorded session on this machine.")


def cmd_inbox(a):
    """Answers not typed into their asker's session: ones that came while it wasn't running, and ones the
    service can't type in. Each answer goes to exactly one session: the asker gets anything not yet delivered;
    another run of the same agent gets only answers the service isn't delivering, and taking one here stops the
    service from delivering it too."""
    if getattr(a, "peek", False):
        print(store.inbox_count(a.session))
        return
    if getattr(a, "reconcile", None):
        return _reconcile_inbox_return(a.reconcile)
    me = reach.capture(a.agent)
    # The signed seat decides which registered notices are this caller's. Any session of that seat, on any machine
    # or tab, may claim one; the session captured here only attributes the claim and serves unregistered cards.
    asker = _approval_asker(terminal=True)
    seat_signed = ((asker["member"], asker["actor"])
                   if all(asker.get(key) for key in ("proof", "member", "actor")) else None)
    shown = 0
    deputy = store.deputy()
    appointed = core.appointed_deputy(deputy)
    roles = {"reviewer": _reviewer_here(store.reviewer(), me, asker),
             "deputy": bool(deputy) and _deputy_here(deputy, me, asker)}

    def signed_as(target):
        return bool(target and seat_signed and (target.get("member"), target.get("seat")) == seat_signed)

    def registered_here(rec, item, route):
        return signed_as(core.registered_asker_recipient(rec, item, route))

    def owns_transferred(rec):
        seat = (rec.get("reach") or {}).get("seat") or {}
        if seat.get("registry_member"):
            return seat_signed == (seat["registry_member"], pods.name(seat))
        return _owns_card(rec, me)

    def registered_transfer_here(rec, item, route):
        if route is not None:
            return signed_as(core.registered_transfer_recipient(rec, item, route))
        # Older records omit inbox routes. Keep the signed owner's manual read
        # available while an explicit hold or an unavailable lookup stays closed.
        if not (seat_signed and core.registered_transfer_notice(rec, item)
                and item["kind"] in core.REQUESTER_INBOX_NOTICES and core.registered_unread(rec, item)):
            return False
        seat = (rec.get("reach") or {}).get("seat")
        return (seat_signed[1] == (pods.name(seat) or rec.get("agent")) and owns_transferred(rec))

    def route_refs(rec, theirs):
        # A retired maker's notices route to another seat, so a signed session asks about every card's unread ones.
        # Only the record's route says which are this session's; the card list's own facts can be out of date.
        if not (theirs or asker.get("member")):
            return set()
        return {item["ref"] for item in rec.get("outbox", []) if core.needs_job_route(rec, item)
                and not item.get("delivered_at") and not item.get("seen_by_agent")
                and (theirs or core.registered_asker_unread(rec, item)
                     or core.registered_transfer_notice(rec, item) and core.registered_unread(rec, item))}

    def can_take(rec, item, own, theirs, ordinary, routes, role_here):
        if (item.get("delivered_at") or item.get("seen_by_agent") or item.get("acked_at")
                or item.get("job_decision_obsolete_at") or core.replies_in_record(rec, item)
                or core.suppressed(rec, item) or "return_owner_revision" in item or core.reviewer_offered(item)):
            return False
        to = item.get("to")
        if appointed and to == "deputy" and (core.sent(item) or core.deputy_asked(deputy, rec)):
            return False
        route = routes.get(f"{rec['id']}:{item['ref']}")
        if (route or {}).get("registered_asker"):
            return registered_here(rec, item, route)
        if core.registered_transfer_notice(rec, item):
            return registered_transfer_here(rec, item, route)
        if item.get("job_decision_target") or (core.needs_job_route(rec, item) and item["ref"] not in ordinary):
            return False
        if to:
            return role_here.get(to, False)
        return theirs and (own or item.get("inbox_only") or item.get("noted_failure"))

    def take(rec, own, theirs, ordinary, routes, role_here):
        """Claim notices for this caller and return them after the record saves."""
        taken = []
        if rec.get("transferred_from") and not a.all:
            own = theirs = owns_transferred(rec)
            # Standalone transfers still use their saved session for future delivery.
            if own and not (rec.get("asker") or ((rec.get("reach") or {}).get("seat") or {}).get("registry_member")):
                reach.refresh(rec, me)
        for item in rec.get("outbox", []):
            if not can_take(rec, item, own, theirs, ordinary, routes, role_here):
                continue
            route = routes.get(f"{rec['id']}:{item['ref']}")
            item["seen_by_agent"] = True
            item["delivered_at"] = store.iso()
            item["delivered_via"] = "inbox"
            item["claimed_by"] = me.get("session_id")
            if item.get("inbox_only"):
                item["next_try"] = None
            text = item["text"]
            prior_ack = (core.inbox_choice_ack(rec, item, me["session_id"])
                         if (route or {}).get("registered_asker") and "choice_event" in route else None)
            if prior_ack:
                acked_at, ack_text = prior_ack
                item["acked_at"] = acked_at
                decision = rec["decision"]
                text = (f'{core.head(rec)} {core.answerer(rec, decision)} picked {decision["choice"]}. '
                        f'You already acknowledged this choice: "{ack_text}" (ref {item["ref"]})')
            taken.append((text, item.get("react_ts")))
        return taken

    waiting_cards = []
    candidates = []
    for rec in store.waiting_records():
        r = rec.get("reach") or {}
        same_family = store.same_family(r.get("session_id"), me.get("session_id"))
        own = bool(me.get("session_id")) and same_family and (me["session_id"] in [r.get("session_id"), *r.get("earlier_ids", [])]
                                                             or reach.is_agent(r, me))
        waiting = any(not i.get("delivered_at") and not i.get("seen_by_agent") for i in rec.get("outbox", []))
        if not own and waiting and me.get("session_id") and me.get("runtime") == r.get("runtime") and me.get("cwd") == r.get("cwd"):
            own = transcripts.is_copy(r.get("runtime"), r.get("session_id"), me["session_id"], rec["id"])   # it continues the asker
        theirs = a.all or (same_family and (own or not (r.get("seat") or me.get("seat")) and r.get("agent") == me["agent"]))
        if rec.get("transferred_from") and not a.all:
            own = theirs = owns_transferred(rec)
        refs = route_refs(rec, theirs)
        candidates.extend({"card": rec["id"], "ref": ref} for ref in refs)
        if theirs or refs or any(roles.values()):
            waiting_cards.append((rec, own or a.all, theirs, refs))
    routes = store.decision_routes(candidates)
    def ordinary_refs(rid, refs, routes):
        return {ref for ref in refs if f"{rid}:{ref}" not in routes}

    def claim(rid, own, theirs, refs):
        first = True

        def apply(doc):
            nonlocal first
            card_refs, card_routes = refs, routes
            # Assignments can change outside the card. Resolve the recipient again before a
            # registered claim and whenever the card write conflicts.
            if not first or any(registered_here(doc, item, routes.get(f"{rid}:{item['ref']}"))
                                or registered_transfer_here(doc, item, routes.get(f"{rid}:{item['ref']}"))
                                for item in doc.get("outbox", [])):
                card_refs = route_refs(doc, theirs)
                card_routes = store.decision_routes([{"card": rid, "ref": ref} for ref in card_refs])
            first = False
            ordinary = ordinary_refs(rid, card_refs, card_routes)
            role_here = roles.copy()
            if roles["reviewer"] and any(
                    item.get("to") == "reviewer" and can_take(doc, item, own, theirs, ordinary, card_routes, roles)
                    for item in doc.get("outbox", [])):
                role_here["reviewer"] = _reviewer_here(store.reviewer(), me, asker)
            if roles["deputy"] and appointed and any(
                    i.get("to") == "deputy" and not core.sent(i) and not i.get("acked_at")
                    and not core.suppressed(doc, i)
                    for i in doc.get("outbox", [])):
                role_here["deputy"] = bool(_appointed_deputy_proof(store.deputy(), me, asker))
            return take(doc, own, theirs, ordinary, card_routes, role_here)

        return store.update(rid, apply)

    for rec, own, theirs, refs in waiting_cards:
        ordinary = ordinary_refs(rec["id"], refs, routes)
        if not any(can_take(rec, item, own, theirs, ordinary, routes, roles) for item in rec.get("outbox", [])):
            continue
        taken = claim(rec["id"], own, theirs, refs)
        for text, react_ts in taken:
            print(text, flush=True)
            shown += 1
            if react_ts:   # 📨, as when the service types an answer in: the agent has it
                try:
                    slackapi.react(react_ts, "incoming_envelope", **config.channel_args(rec))
                except Exception as e:
                    print(f"(couldn't mark {rec['id']} as received in Slack: {e})", file=sys.stderr)
    if not shown:
        print("No approval answers waiting for you.")


def cmd_show(a):
    rec = store.load(a.id)
    v = (rec.get("versions") or [{}])[-1]
    if prior := cards.continues(v):
        v["card"] = dict(v.get("card") or {}, continues=prior)
    out = {"id": rec["id"], "approved_by": core.approved_by_text(rec)}
    out.update((k, v) for k, v in rec.items() if k not in out)
    if owner := rec.get("continuing_owner"):
        # A retired maker's card is reached through the owner its notices go to. The record keeps the maker's reach.
        out["reach"] = {**owner, "continuing_owner": True}
    print(json.dumps(out, indent=1, ensure_ascii=False))


def cmd_list(a):
    for rec in store.list_records(open_only=a.open):
        v = rec["versions"] if isinstance(rec["versions"], int) else len(rec["versions"])
        print(f'{rec["id"]}  {rec["status"]:9}  v{v}  {rec["agent"]}: {rec["title"]}')


def cmd_purge_tests(a):
    n = 0
    for rec in store.all_records():
        if not rec.get("test") or (a.only and rec["id"] not in a.only):
            continue
        source = rec.get("thread") or {}
        for send in rec.get("also", []):
            if send.get("sent_at"):
                try:
                    slackapi.delete(send["ts"], channel_id=send["channel"])
                except Exception:
                    pass
        for ts in ([source.get("small_ts")] + source.get("copied_ts", [])):
            if ts:
                try:
                    slackapi.delete(ts, channel_id=source["channel"])
                except Exception:
                    pass
        if rec.get("thread_ts"):
            try:
                for m in slackapi.replies(rec["thread_ts"], **config.channel_args(rec)):
                    if m.get("user") == slackapi.bot_user() or (m.get("bot_id") and m.get("bot_id") == slackapi.bot_id()) or m["ts"] == rec["thread_ts"]:
                        try:
                            slackapi.delete(m["ts"], **config.channel_args(rec))
                        except Exception:
                            pass
            except Exception:
                pass
        store.delete(rec["id"])
        n += 1
    print(f"Removed {n} test requests and their Slack posts.")


def cmd_doctor(a):
    from . import doctor
    sys.exit(doctor.run())


def cmd_listen(a):
    from . import listener
    listener.main()


def cmd_team(a):
    """The team a card can be handed to, as Slack's Hand to menu lists them, for the pod dashboard's Hand to list: one
    JSON list of {"user", "name"}, in the configuration's order."""
    print(json.dumps([{"user": p["user"], "name": p["name"]} for p in config.settings()["team"].values()]))


DIRECTIVE_WAIT_SECONDS = 15


def directive_outcome(answer_id):
    deadline = time.monotonic() + DIRECTIVE_WAIT_SECONDS
    while True:
        try:
            answer = store.answer_status(answer_id, timeout=max(0.001, deadline - time.monotonic()))
        except store.StoreError:
            if time.monotonic() >= deadline:
                return "pending", 2
            raise
        if answer.get("refused"):
            return f"refused: {answer['refused']}", 1
        if answer.get("carried_at"):
            return "ok", 0
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "pending", 2
        time.sleep(min(0.25, remaining))


def cmd_directive(a):
    actor = store.ACTOR.get()
    if not a.dry_run and not actor:
        _die("Run this from an active agent seat.")
    what = f"hand:{a.to}" if a.cmd == "hand" else "mine"
    detail = {"where": a.by_directive, "actor": actor}
    if a.reason is not None:
        detail["reason"] = a.reason
    if a.cmd == "hand" and a.hours is not None:
        detail["hours"] = a.hours
    nonce = uuid4().hex
    result = 0
    for rid in a.cards:
        try:
            if not os.environ.get("APPROVALS_HOME"):
                config.use(config.choose(rid))
            version = len(store.load(rid)["versions"])
            if a.dry_run:
                print(f"{rid}: would send {what} on v{version} {json.dumps(detail, ensure_ascii=False)}")
                continue
            taken = store.give({"card": rid, "version": version, "what": what, "via": "directive",
                                "key": f"directive:{nonce}:{rid}:v{version}:{what}",
                                "words": None, "items": None, "until": None, "detail": detail})
            status, code = directive_outcome(taken["answer"])
        except (store.Refused, FileNotFoundError) as refused:
            status, code = f"refused: {refused}", 1
        print(f"{rid}: {status}", flush=True)
        if code == 1 or result == 0:
            result = code
    if result:
        sys.exit(result)


def cmd_role(a):
    """What this machine's service does for the workspace: hub, delivery, or none (with why), for the installer."""
    # Read from this machine's files only. With require(), which also reads who may answer from the hub or the record,
    # an install while the M5 was off the network got no answer and removed five machines' running listeners
    # (November 30, 2026, 1:14 to 1:23 pm).
    try:
        gaps = config.missing()
        if gaps:
            raise config.ConfigError(f"{config.CONFIG} needs: {', '.join(gaps)} (see config.example.json)")
        config.bot_token()
    except config.ConfigError as e:
        print(f"none: {e}")
        return
    print("hub" if config.is_hub() else "delivery")


# Commands that post to Slack check first that this machine can, so nothing is saved for a card it can't post.
POSTS = {"submit", "ask", "revise", "answer", "ack", "done", "withdraw", "transfer", "reopen", "record", "status", "note", "review",
         "deputy", "call", "pictures"}


def _appointed_deputy_proof(role, me, asker=None):
    if not (target := core.deputy_destination(role)):
        return None
    if (me.get("machine"), me.get("herdr_pane"), me.get("session_id")) != (
            target["machine"], target["pane"], target["provider_session"]):
        return None
    asker = _approval_asker(terminal=True) if asker is None else asker
    terminal = asker.get("terminal")
    if not terminal or (asker.get("member"), asker.get("actor"), asker.get("session")) != (
            target["member"], target["seat"], target["provider_session"]):
        return None
    if hashlib.sha256(terminal.encode()).hexdigest() != target["terminal_sha256"]:
        return None
    return asker.get("proof")


def _reviewer_signed(role):
    """Whether a signed seat can hold this reviewer role: it was registered by one, or it records a seat."""
    return bool(role and (role.get("member") or (role["reach"].get("seat") or {})))


def _reviewer_here(role, me, asker):
    """Whether this caller holds the reviewer role as it is registered. Reads only; the role never moves here.
    Any session of the registered signed seat holds it. A role from before signed seats also has its exact session."""
    if not role:
        return False
    signed = all(asker.get(key) for key in ("proof", "member", "actor"))
    if role.get("member"):
        return bool(signed and (asker["member"], asker["actor"]) == (role["member"], role.get("actor")))
    seat = role["reach"].get("seat") or {}
    if member := seat.get("registry_member"):
        return bool(signed and (asker["member"], asker["actor"]) == (member, pods.name(seat)))
    if signed and seat:
        return asker["actor"] == pods.name(seat)
    return bool(me.get("session_id") and me["session_id"] == role["reach"].get("session_id"))


def _deputy_here(role, me, asker):
    """Whether this caller is the deputy, as _holds decides, without moving an independent deputy's session."""
    if core.appointed_deputy(role):
        return bool(_appointed_deputy_proof(role, me, asker))
    if not me.get("session_id"):
        return False
    if me["session_id"] == role["reach"].get("session_id"):
        return True
    return role.get("actor") != "area-approver" and reach.is_agent(role["reach"], me)


def _holds(role, me, put, *, deputy=False, asker=None):
    """Check a role's current session, refreshing delivery only for independent roles."""
    if deputy and core.appointed_deputy(role):
        return bool(_appointed_deputy_proof(role, me, asker))
    managed = deputy and role.get("actor") == "area-approver"
    if me["session_id"] == role["reach"].get("session_id"):
        return True
    if managed or not reach.is_agent(role["reach"], me):
        return False
    put(dict(role, reach=dict(me, agent=role["reach"].get("agent"))))
    return True


def main(argv=None):
    p = argparse.ArgumentParser(prog="approvals", description="Ask for approval as a Slack card; the answer comes back to you: into this session, or for a pod member, into whatever session runs in its tab.")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("guide", help="before writing a card: the open corrections for its type, then how to write it")
    s.add_argument("type", help="the card's type, such as email or experiment")
    s.set_defaults(fn=cmd_guide)

    s = sub.add_parser("read", help="have a fresh reader check cards before they are posted")
    s.add_argument("card", nargs="+", help="card JSON files")
    s.add_argument("--with", dest="reader", choices=("claude", "codex"), help="choose the reader")
    s.add_argument("--type", dest="card_type", choices=tuple(cards.TYPES), help="override card type for pre-flight checks (e.g. --type feature)")
    s.set_defaults(fn=cmd_read)

    s = sub.add_parser("submit", help="post a new request, or several as a set; prints each number")
    s.add_argument("card", nargs="+", help="card JSON file, or - for stdin; several files post a set, each its own decision, showing '1 of 3'")
    s.add_argument("--to", help="named approver from the workspace config")
    s.add_argument("--thread", help="Slack message link to the conversation this request follows")
    s.add_argument("--agent", help="your agent name, as the approver knows it (e.g. Monetization)")
    s.add_argument("--allow-parallel", metavar="WHY", help="not needed: a different question about the same thing gets its own card; kept so older commands still run")
    s.add_argument("--reader-unavailable", metavar="REASON", help="override the cold-reader receipt check during a total reader outage (reason logged for audit)")
    s.add_argument("--no-funnel-model", metavar="REASON", help="exempt an experiment stop/ending or pure-infra/crash-guard split from the bottoms-up funnel model sheet gate (reason logged for audit)")
    s.add_argument("--idempotency-key", help="explicit idempotency key preventing duplicate cards across retries (TL-412)")
    s.add_argument("--set-id", help="explicit set ID when recovering or continuing a multi-card set")
    s.add_argument("--override-reason", metavar="WHY", help="1-line reason when intentionally routing a card to a different approver than pd route suggests (MC-100)")
    s.add_argument("--unlinked-reason", metavar="WHY", help="1-line commercial, loss, or obligation rationale when submitting a card with no linked Pod Base goal or leadership ask (PL-46)")
    s.add_argument("--allow-future-time", action="store_true", help="allow explicit same-day future clock times in card text (for genuine schedules/deadlines)")
    s.add_argument("--test", action="store_true", help=argparse.SUPPRESS)
    s.add_argument("--deadline-minutes", type=int, help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_submit)

    s = sub.add_parser("recover", help="attach a missing Slack receipt to an existing request by original ID without posting a second card")
    s.add_argument("id")
    s.add_argument("--ts", help="Slack message ts if recovering without a local pending-receipt file")
    s.set_defaults(fn=cmd_recover)

    s = sub.add_parser("ask", help="ask the approver one question in the request's thread")
    s.add_argument("id")
    s.add_argument("question")
    s.set_defaults(fn=cmd_ask)

    s = sub.add_parser("revise", help="post the next version; after a reply, it goes under the reply as your answer and one line")
    s.add_argument("id")
    s.add_argument("card")
    s.add_argument("--answer", help="your answer to his question, verdict first, posted under his reply with the line saying the card changed")
    s.add_argument("--allow-future-time", action="store_true", help="allow explicit same-day future clock times in card text (for genuine schedules/deadlines)")
    s.add_argument("--new-version", action="store_true",
                   help="deliberately replace a saved version instead of resuming its interrupted publication")
    s.set_defaults(fn=cmd_revise)

    s = sub.add_parser("answer", help="answer the approver's question in the thread, verdict first; hands the card back to him without a new version")
    s.add_argument("id")
    s.add_argument("text")
    s.add_argument("--agent")
    s.add_argument("--receipt", type=int, help="reply to the comment that arrived on this Pod Base line (the receipt line, not the press number)")
    s.set_defaults(fn=cmd_answer)

    s = sub.add_parser("ack", help="one line, only when your reply will take a while: what is coming and when")
    s.add_argument("id")
    s.add_argument("text")
    s.add_argument("--agent")
    s.set_defaults(fn=cmd_ack)

    s = sub.add_parser("done", help="mark an approved request done, with what you did and checked")
    s.add_argument("id")
    s.add_argument("readback")
    s.set_defaults(fn=cmd_done)

    s = sub.add_parser("withdraw", help="take down a card you no longer stand behind, saying why")
    s.add_argument("id")
    s.add_argument("why")
    s.set_defaults(fn=cmd_withdraw)

    s = sub.add_parser("transfer", help="hand an open or settled card and its thread to another pod seat")
    s.add_argument("id")
    s.add_argument("--to-agent", required=True, metavar="SEAT", help="the pod-and-copy name of the new owner's seat")
    s.add_argument("--if-current", nargs=2, type=int, metavar=("VERSION", "OWNER_REVISION"),
                   help="transfer only the recorded card version and requester revision")
    s.add_argument("--reason", metavar="WHY")
    s.set_defaults(fn=cmd_transfer)

    s = sub.add_parser("reopen", help="bring a settled card back for another decision in the same thread")
    s.add_argument("id")
    s.add_argument("--reason", metavar="WHY")
    s.add_argument("--kind", choices=cards.REOPEN_KINDS, help="a revision to the last ask or a new milestone")
    s.add_argument("--round-label", help="short label for the next decision")
    s.set_defaults(fn=cmd_reopen)

    s = sub.add_parser("record", help="record an answer the approver gave somewhere else")
    s.add_argument("id")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--approved", action="store_true")
    g.add_argument("--declined", action="store_true")
    s.add_argument("--words", required=True, help="his exact words")
    s.add_argument("--where", required=True, help="where he said it, e.g. 'ChatGPT relay' or 'agent chat'")
    s.add_argument("--part", help="the row of a set he answered, by number (1, 2, 3) or id; without it, every open row")
    s.add_argument("--choice", help="the option he picked, by its name")
    s.set_defaults(fn=cmd_record)

    for command, help_text in (("hand", "hand cards to a teammate under a directive"),
                               ("take-mine", "return handed cards to their approver under a directive")):
        s = sub.add_parser(command, help=help_text)
        s.add_argument("cards", nargs="+")
        s.add_argument("--by-directive", required=True, help="reference to the approver's directive")
        s.add_argument("--reason", help="optional context, at most 500 characters")
        s.add_argument("--dry-run", action="store_true", help="load the cards and print the planned action without submitting")
        if command == "hand":
            s.add_argument("--to", required=True, help="teammate's short name")
            s.add_argument("--hours", type=float, help="working hours until return, greater than 0 and at most 40")
        s.set_defaults(fn=cmd_directive)

    s = sub.add_parser("status", help="keep a posted card true in place, with no new version: where it stands after the yes, or what it's part of")
    s.add_argument("id")
    s.add_argument("text", nargs="?", help="what happened, or - to read the text from standard input")
    s.add_argument("--part", help="the row of a set it is about, by number (1, 2, 3) or id")
    k = s.add_mutually_exclusive_group()
    k.add_argument("--next", action="store_true", help="what comes next, shown with ⏳ until a later line")
    k.add_argument("--on-you", action="store_true", help="a condition only the approver can clear; the card waits on him")
    k.add_argument("--their-answer", action="store_true", help="the reply to a message sent as him")
    k.add_argument("--waiting-on", action="store_true", help="it waits on someone other than the approver; the text says who, for what, by when. Off his morning list until a later line")
    s.add_argument("--headline", help="the answered card's title, e.g. 'Released: three lesson fixes'")
    s.add_argument("--continues", metavar="AP-ID", help="link a pending or revising card to an earlier approval without a new version")
    f = s.add_mutually_exclusive_group()
    f.add_argument("--part-of", help="the initiative the card belongs to, in the approver's words; sets its frame line in place")
    f.add_argument("--stands-alone", action="store_true", help="say on the card that it belongs to no initiative")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("inbox", help="answers waiting for you")
    s.add_argument("--agent")
    s.add_argument("--all", action="store_true")
    mode = s.add_mutually_exclusive_group()
    mode.add_argument("--peek", action="store_true", help="print only the count, without handing answers out; requires --session")
    mode.add_argument("--reconcile", metavar="CARD", help="record confirmed inbox delivery from the saved session transcript on this machine")
    s.add_argument("--session", help="the session whose waiting answers to count, with --peek")
    s.set_defaults(fn=cmd_inbox)

    s = sub.add_parser("fork", help="register a fork session; alone, list the families")
    s.add_argument("fork", nargs="?", help="the fork's session id")
    s.add_argument("--same-as", help="an earlier session id of this fork")
    s.set_defaults(fn=cmd_fork)

    s = sub.add_parser("repoint", help="send the answers of every open request asked from session OLD to session NEW, which has taken over its work; a pod member needs none, its tab decides")
    s.add_argument("old")
    s.add_argument("new")
    s.set_defaults(fn=cmd_repoint)

    s = sub.add_parser("review", help="make this session the one reviewer of every card of some types; again from a new session moves it there (a pod member's stays with its tab)")
    s.add_argument("--types", help="comma-separated card types, e.g. budget,purchase,money")
    s.add_argument("--agent", help="your name, as the approver knows you (e.g. CFO)")
    s.add_argument("--off", action="store_true", help="nobody reviews")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("note", help="the reviewer's read of a card, posted in its thread; changes nothing on the card")
    s.add_argument("id")
    s.add_argument("--file", required=True, help="the read, a short Markdown file")
    s.set_defaults(fn=cmd_note)

    s = sub.add_parser("deputy", help="make this session the deputy, which hears every card and makes its own call on each; "
                                      "again from a new session moves it there (a pod member's stays with its tab); alone, says who is")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--agent", help="your name, as the approver knows you (e.g. Executive pod · approver)")
    g.add_argument("--pending", action="store_true", help="list current versions still waiting for the deputy's review")
    g.add_argument("--off", action="store_true", help="nobody is the deputy")
    g.add_argument("--live", action="store_true", help="turn auto-approval on: the deputy's approve is the approver's yes")
    g.add_argument("--dry-run", action="store_true", help="pause auto-approval: calls are recorded and shown, nothing approved")
    s.set_defaults(fn=cmd_deputy)

    s = sub.add_parser("call", help="the deputy's 3-state call: approve it, bounce it to the maker, or leave it for the approver")
    s.add_argument("id")
    s.add_argument("--version", type=int, help="the version you read; reject the call if that version was replaced")
    s.add_argument("--catch-up", action="store_true", help="with --version, review a missed version only if it has never been called")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--approve", action="store_true", help="approve it for him (only recorded and shown in a dry run)")
    g.add_argument("--bounce", action="store_true", help="BOUNCED_TO_MAKER: return unready card straight to maker without touching approver")
    g.add_argument("--his", action="store_true", help="NEEDS_HUMAN: leave it for the human approver")
    s.add_argument("--repair-review", metavar="FILE", help="with --approve, JSON review for a named approver’s delegated repair release")
    s.add_argument("--pol", help="with --approve, the active_auto POL-* policy id authorizing auto-approval")
    s.add_argument("--pol-version", type=int, help="with --pol, the exact policy version verified")
    s.add_argument("--idempotency-key", help="idempotency key so retried deputy calls are no-ops")
    s.add_argument("--also", help="with --his, also send the card to one name from the approver's team")
    s.add_argument("--urgent", action="store_true", help="with --also, send the direct message without waiting for working hours")
    s.add_argument("--why", required=True, help="reason for the approver, up to 300 characters (use - for standard input)")
    s.set_defaults(fn=cmd_call)

    s = sub.add_parser("undo", help="synchronously undo a deputy auto-approval and demote its POL-* to demoted_paused")
    s.add_argument("id")
    s.add_argument("--why", required=True, help="why the auto-approval is being undone")
    s.add_argument("--by", help="approver name recording the undo")
    s.set_defaults(fn=cmd_undo)

    s = sub.add_parser("history", help="cards newest first, each with what happened on it in order")
    s.add_argument("--agent", help="part of the asking agent's name")
    s.add_argument("--type", choices=list(cards.TYPES))
    s.add_argument("--days", type=int, help="only cards posted in the last N days")
    s.add_argument("--limit", type=int, default=20, help="at most this many cards (default 20)")
    s.add_argument("--calls", action="store_true", help="only cards the deputy called")
    s.set_defaults(fn=cmd_history)

    s = sub.add_parser("names", help="recent Part of names, newest first")
    s.add_argument("--days", type=int, default=3, help="only cards posted in the last N days (default 3)")
    s.set_defaults(fn=cmd_names)

    s = sub.add_parser("pictures", help="save a card's pictures, as uploaded to Slack, into a folder and print their paths")
    s.add_argument("id")
    s.add_argument("--dir", help="where to save them (default: a new temporary folder)")
    s.set_defaults(fn=cmd_pictures)

    s = sub.add_parser("show")
    s.add_argument("id")
    s.set_defaults(fn=cmd_show)

    s = sub.add_parser("list")
    s.add_argument("--open", action="store_true")
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser("purge-tests", help=argparse.SUPPRESS)
    s.add_argument("--only", nargs="*", help="just these TEST requests")
    s.set_defaults(fn=cmd_purge_tests)

    s = sub.add_parser("doctor", help="check the configuration, Slack access and tools the service needs")
    s.set_defaults(fn=cmd_doctor)

    s = sub.add_parser("listen", help="run the service (launchd runs this)")
    s.set_defaults(fn=cmd_listen)

    s = sub.add_parser("team", help="the team a card can be handed to, in Slack's Hand to order, as JSON")
    s.set_defaults(fn=cmd_team)

    s = sub.add_parser("role", help=argparse.SUPPRESS)
    s.set_defaults(fn=cmd_role)

    a = p.parse_args(argv)
    if a.cmd == "submit" and a.allow_parallel is not None:
        a.allow_parallel = a.allow_parallel.strip()
        if not a.allow_parallel:
            p.error("--allow-parallel needs the reason these are separate decisions")
    if a.cmd in ("transfer", "reopen") and a.reason is not None:
        a.reason = core.one_line(a.reason)
    if a.cmd == "reopen" and a.round_label is not None and len(a.round_label) > cards.ROUND_LABEL_MAX:
        p.error(f"--round-label must be at most {cards.ROUND_LABEL_MAX} characters")
    if a.cmd == "transfer":
        a.to_agent = a.to_agent.strip()
        if not re.fullmatch(r"\S+-\S+", a.to_agent):
            p.error("--to-agent must use the exact pod-and-copy handle; find it with pd registry show <member ID>")
    if a.cmd in ("hand", "take-mine"):
        a.by_directive = a.by_directive.strip()
        if not a.by_directive:
            p.error("--by-directive must name a directive")
        if a.reason is not None and len(a.reason) > 500:
            p.error("--reason must be at most 500 characters")
        if a.cmd == "hand":
            a.to = a.to.strip()
            if not a.to:
                p.error("--to must name a teammate")
            if a.hours is not None and not core.valid_hand_hours(a.hours):
                p.error(core.HAND_HOURS_ERROR)
    if a.cmd == "fork" and a.same_as and not a.fork:
        p.error("fork --same-as needs a fork session id")
    if a.cmd == "inbox" and bool(a.peek) != bool(a.session):
        p.error("inbox --peek requires --session; --session is only for --peek")
    # Every post in a card's thread is read by the approver. "-" is how submit takes a card from standard input, so an
    # agent that pipes its line in posts a bare "-" (AP-2081, November 23).
    if a.cmd in ("answer", "ack") and a.text.strip() in ("", "-"):
        p.error(f"nothing was posted: {a.cmd} takes your words as its own argument, never from standard input. "
                f"Pass them quoted, approvals {a.cmd} {a.id} '<your line>', or from a file, "
                f"approvals {a.cmd} {a.id} \"$(cat FILE)\"")
    if not os.environ.get("APPROVALS_HOME"):   # the services and tests name their folder
        rid = getattr(a, "id", None) or getattr(a, "reconcile", None) or (getattr(a, "only", None) or [None])[0]
        try:
            config.use(config.choose(rid))
        except config.ConfigError as e:
            _die(str(e))
    slackapi.POST_AS = None
    if a.cmd in POSTS and not (a.cmd == "deputy" and a.pending):
        try:
            slackapi.POST_AS = config.folder_sender()
            config.bot_token()
        except config.ConfigError as e:
            _die(f"This machine can't post the cards of the Slack workspace set up in {config.HOME}: {e}")
    try:
        if a.cmd in {"ask", "revise", "answer", "ack", "done", "withdraw", "transfer", "reopen", "record", "status", "note", "show", "pictures"}:
            rec = store.load(a.id)
            config.card_target(rec)
        if a.cmd == "withdraw":
            a.asker = _approval_asker(terminal=True) if store.hub_client() or store.record() else None
            actor = _card_actor(rec, asker=a.asker)
        elif a.cmd == "answer" and a.receipt is not None:
            actor = None  # The addressed seat signs its own reply.
        else:
            actor = (_card_actor(rec)
                     if a.cmd in {"ask", "revise", "answer", "ack", "done", "transfer", "reopen", "record", "status"}
                     else pods.name(pods.here()))
        acting = store.ACTOR.set(actor)
        try:
            a.fn(a)
        finally:
            store.ACTOR.reset(acting)
    except (store.StoreError, config.ConfigError) as e:
        _die(str(e))


if __name__ == "__main__":
    main()
