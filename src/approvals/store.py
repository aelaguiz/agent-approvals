"""Request records: one JSON file per request, written under a lock, on the workspace's hub machine.

On any other machine the same calls go to the hub over HTTP (hub.py). A change there is made against the copy it
read: when someone else changed the record in between, the hub refuses it and the change is made again on the
new copy, so a function passed to update() can run more than once and must only change the record it is given.
"""
import contextlib
import contextvars
import copy
import fcntl
import hashlib
import http.client
import json
import logging
import marshal
import os
import http.client
import re
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import config

STATUSES = {"pending", "question", "revising", "approved", "declined", "expired", "done"}
OPEN = {"pending", "pending_deputy", "bounced", "question", "revising", "expired", "approved"}  # threads still watched for replies
IN_PROGRESS = {"pending", "question", "revising", "handed", "snoozed", "sleeping"}
SETTLED = {"approved", "done", "declined", "withdrawn", "expired"}
RECORD_TARGET = re.compile(r"[A-Z]+-[0-9]+")
UPDATE_TRIES = 20
HUB_TIMEOUT = 30
FILE_TIMEOUT = 300   # a card's video can be 250 MB
RECORD_CONNECT_DELAYS = (0.5, 1.0, 2.0, 3.0, 4.0, 5.0) + (5.0,) * 27  # 150.5s across slow single-machine record restarts
RECORD_RETRY_STATUSES = frozenset({502, 503, 504, 520, 521, 522, 524, 530})


def _is_preconnect_error(err):
    """True only when no TCP connection was established (DNS miss or connection refused), so retry cannot duplicate writes."""
    reason = err.reason if isinstance(err, urllib.error.URLError) else err
    return isinstance(reason, (socket.gaierror, ConnectionRefusedError))


def _is_idempotent_record_call(method, path):
    """True when retrying after a mid-flight disconnect or gateway 5xx cannot duplicate a write:
    GET reads, read-only POST /api/pod/cards/read, optimistic-rev PUT /api/pod/cards/{id},
    and idempotency-keyed POST /api/pod/cards or POST /api/pod/cards/answers."""
    if method in ("GET", "PUT"):
        return True
    if method == "POST":
        clean = path.split("?", 1)[0]
        return clean in ("/api/pod/cards", "/api/pod/cards/read", "/api/pod/cards/answers")
    return False


def _is_transient_record_error(err):
    """True on pre-connect errors, mid-flight disconnects, or timeouts during a record restart."""
    if _is_preconnect_error(err):
        return True
    reason = err.reason if isinstance(err, urllib.error.URLError) else err
    return isinstance(
        reason,
        (
            ConnectionResetError,
            ConnectionAbortedError,
            BrokenPipeError,
            TimeoutError,
            socket.timeout,
            http.client.RemoteDisconnected,
            http.client.BadStatusLine,
            http.client.IncompleteRead,
        ),
    )
CHUNK_SIZE = 256 * 1024
_records_cache = {}
_records_cache_lock = threading.Lock()
_shared = (None, [])   # (requests folder's mtime, the cards as of then): one copy every reader that only reads shares
_delivery_shared = (None, [])  # shared card snapshot and its cards with possibly relevant notices
_fork_cache = {}
_fork_cache_lock = threading.RLock()
# Who is acting in this thread: the Slack user whose press or pop-up is being handled, or the Herdr name of the agent
# running the command. Each event is stamped with it, so the record writes each one as that person or member.
ACTOR = contextvars.ContextVar("actor", default=None)
# The answer the record took that the write being made carries out. Each event the write adds names it, so the record
# marks that answer carried out in the same write, and only once.
ANSWER = contextvars.ContextVar("answer", default=None)
ANSWER_RECORD_TIMEOUT = contextvars.ContextVar("answer_record_timeout", default=None)
ASKER_PROOF = contextvars.ContextVar("asker_proof", default=None)
ASKER_HEADER = "X-Pd-Approval-Asker"
RECORD_READ_FIELDS = ("asker", "from", "decides", "owner")


@contextlib.contextmanager
def approval_asker(proof):
    token = ASKER_PROOF.set(proof)
    try:
        yield
    finally:
        ASKER_PROOF.reset(token)


log = logging.getLogger(__name__)

class StoreError(RuntimeError):
    """The hub that holds the records didn't answer, or refused."""


class Refused(StoreError):
    """The record refused a write or an answer by its rules, in its own words: the words the giver is shown."""


class GaveUp(StoreError):
    """The hub stopped working on a new card before saving it, so the submitter hears why while it is still waiting."""


class CreateClock:
    """The time a create on the hub has, and where it went. The submitter stops waiting after hub.CREATE_TIMEOUT; a
    hub still working after that saved cards nobody would post (AP-6879 to AP-6882, December 16), so it gives up
    before saving once its budget is spent, and says where the time went."""

    def __init__(self, budget):
        self.start = self.last = time.monotonic()
        self.deadline = self.start + budget
        self.marks = []

    def elapsed(self):
        return time.monotonic() - self.start

    def left(self):
        return self.deadline - time.monotonic()

    def mark(self, phase):
        at = time.monotonic()
        self.marks.append(f"{phase} {at - self.last:.1f}s")
        self.last = at

    def check(self, phase):
        """Give up, before anything is saved, once the budget is spent."""
        if self.left() <= 0:
            raise self.gave_up(phase)

    def gave_up(self, phase, why=None):
        return GaveUp(f"The approvals hub gave up on this card after {self.elapsed():.0f} s, while {phase}"
                      + (f" ({why})" if why else "")
                      + ", before saving it: nothing was saved or posted. Submit the same card again.")

    def __str__(self):
        return ", ".join(self.marks)


CREATE_CLOCK = contextvars.ContextVar("create_clock", default=None)


def _time_for(delay):
    """Whether a create on the hub still has time to wait delay seconds and try again; always, outside one."""
    clock = CREATE_CLOCK.get()
    return clock is None or clock.left() > delay


class ExistingSubmission(Refused):
    """The existing record for this submit attempt. Only its first caller can post it."""

    def __init__(self, record):
        self.record = record
        rid = record["id"]
        if record.get("thread_ts") or record.get("held") or record.get("to_post"):
            next_step = f"See `approvals show {rid}` or `approvals list --open`."
        else:
            next_step = f"Check Slack for the original post and attach it with `approvals recover {rid}`."
        super().__init__(f"This submission already has {rid} ({record['status']}). {next_step}")


def now():
    return datetime.now(timezone.utc)


def iso(dt=None):
    return (dt or now()).isoformat(timespec="seconds")


def parse(s):
    return datetime.fromisoformat(s)


def hub_client():
    """A client for the hub when this workspace's records are on another machine, else None."""
    if config.is_hub():
        return None
    from . import hub
    return hub.Client()


def record_prep_run(command, card_type, seat, card_id=None):
    if not seat or not card_type or command not in ("guide", "read"):
        return False
    try:
        target = hub_client() or record()
        return target.record_prep_run(command, card_type, seat, card_id=card_id) if target else False
    except Exception:
        return False


# ---------- the calls everything uses ----------

def create(rec_without_id, media=None):
    """media: how the card's pictures and videos were named when sent (send_media), kept with the card."""
    h = hub_client()
    return h.create(rec_without_id, media) if h else local_create(rec_without_id, media)


def read(rid):
    """Read a card and the revision that protects a subsequent write."""
    h = hub_client()
    return h.read(rid) if h else local_read(rid)


def load(rid):
    return read(rid)[0]


def save(rec):
    h = hub_client()
    if h:
        h.put(rec)
    else:
        local_put(rec)


def update(rid, fn, media=None, *, initial=None, expected_rev=None):
    """Load, change with fn(rec), save. Returns fn's result. media goes with the write, as in create().

    A caller that just read the card may supply (record, revision) for the first optimistic attempt.
    Keep that snapshot intact. A conflict normally reads the latest card and reruns fn.
    A revision prepared against expected_rev must never rebase over another edit or answer.
    """
    h = hub_client()
    if not h and record():
        h = _RecordAsHub()
    if not h:
        with locked():
            rec, rev = local_read(rid)
            if expected_rev is not None and rev != expected_rev:
                raise Refused(f"{rid} changed before the save. Read it before revising.")
            result = fn(rec)
            _write(rec)
            return result
    for _ in range(UPDATE_TRIES):
        if initial is not None:
            rec, rev = initial
            rec = copy.deepcopy(rec)
            initial = None
        else:
            rec, rev = h.read(rid)
        if expected_rev is not None and rev != expected_rev:
            raise Refused(f"{rid} changed before the save. Read it before revising.")
        result = fn(rec)
        if h.put(rec, rev, media):
            return result
        if expected_rev is not None:
            raise StoreError(f"{rid} changed during the save. Read it before revising.")
    raise StoreError(f"{rid} kept changing on the hub while this tried to change it; try again")


def withdraw_untouched(r, reason):
    """Withdraw a card that never reached Slack and nobody has acted on, so the same card can be submitted again.
    Anything else is kept and marked post_uncertain. Returns whether it withdrew; use inside update()."""
    if (r.get("status") != "pending" or r.get("decision") or r.get("calls")
            or r.get("thread_ts") or len(r["versions"]) != 1):
        if not r.get("thread_ts"):
            r["post_uncertain"] = {"at": iso(), "error": reason}
        return False
    r["status"] = "withdrawn"
    r["withdrawn"] = {"text": reason, "at": iso()}
    event(r, "withdrawn", text=reason)
    return True


def all_records(shared=False, *, open_only=False, wait=False):
    h = hub_client()
    if h:
        return h.records(open_only=True) if open_only else h.records()
    records = local_all(shared, wait=wait)
    if open_only:
        return [rec for rec in records if rec["status"] not in ("done", "declined", "withdrawn")]
    return records


def decision_routes(items, *, from_record=False, warnings=False):
    """Unknown routes hold these direct decisions while other deliveries keep moving."""
    if not items:
        return {}
    source = record() if from_record else hub_client() or record()
    if not source:
        return {}
    routes = {}
    for i in range(0, len(items), 200):
        batch = items[i:i + 200]
        try:
            routes.update(source.decision_routes(batch, warnings=True) if warnings else source.decision_routes(batch))
        except (StoreError, ValueError) as error:
            log.warning("Approval decision routing unavailable: %s", error)
            routes.update({f"{item['card']}:{item['ref']}": {} for item in batch})
    return routes


def submit_process_notices(items):
    """Hand over original refs and let the record pick up its own pending chat lines, even on an empty poll."""
    source = record()
    if not source:
        return {}
    routes = {}
    for i in range(0, len(items) or 1, 200):
        try:
            routes.update(source.process_notices(items[i:i + 200]))
        except (StoreError, ValueError) as error:
            log.warning("Process approval notices still pending: %s", error)
    return routes


def open_records(session_id=None):
    """Open records, optionally filtered to a single reach session_id.
    Filtered on the hub when available so repoint never transfers closed cards
    or unrelated sessions across the network; also filtered client-side for
    older hubs that ignore the `session` query param."""
    h = hub_client()
    recs = h.records(open_only=True, session=session_id) if h else local_all(shared=True)
    recs = [r for r in recs if r["status"] in OPEN]
    if session_id is not None:
        recs = [r for r in recs if (r.get("reach") or {}).get("session_id") == session_id]
    return recs


def list_records(open_only=False):
    """Lightweight card rows for `approvals list` — filtered and projected on the hub so listing open cards
    doesn't pull every full card body across the network."""
    h = hub_client()
    if h:
        return h.list_records(open_only=open_only)
    recs = local_all(shared=True)
    if open_only:
        recs = [r for r in recs if r["status"] not in ("done", "declined", "withdrawn")]
    return [{"id": r["id"], "status": r["status"], "versions": len(r["versions"]),
             "agent": r["agent"], "title": r["title"], **put_off(r)} for r in recs]


def by_leader():
    """The cards waiting on each approver, worked out where the records are kept: sending every open card took 17 s."""
    from . import digest
    h = hub_client()
    rows = h.by_leader() if h else None
    return digest.by_leader(open_records() if h else local_all(shared=True)) if rows is None else rows


def put_off(rec):
    """The list's note that a leader put the card off, for a row that has one."""
    from . import core
    note = core.put_off(rec)
    return {"put_off": note} if note else {}


def history_records(agent=None, type=None, since=None, limit=20, calls=False):
    """Cards newest first that match: part of the asker's name, a type, posted since a time, called by the deputy.
    Filtered where the records are kept, so a look at a few cards doesn't bring every record across the network."""
    h = hub_client()
    return h.history(agent, type, since, limit, calls) if h else local_history(agent, type, since, limit, calls)


def corrections(card_type):
    """The open corrections for a card type, each {"id", "title", "says"} as its writer wrote it, from the pod
    dashboard's record; none where no record keeps the cards."""
    h = hub_client()
    return h.corrections(card_type) if h else local_corrections(card_type)


def names(days, *, channel=None, test=False, exclude=None):
    """Recent Part of names, summarized where the records are kept."""
    h = hub_client()
    return (h.names if h else local_names)(days, channel=channel, test=test, exclude=exclude)


def waiting_records():
    """Records with a message the agent hasn't been given yet."""
    h = hub_client()
    return h.records(waiting=True) if h else [r for r in local_all() if waiting(r)]


def put_stream(url, headers, source, length, timeout=FILE_TIMEOUT):
    """Stream `length` bytes from a binary file-like object or bytes buffer with an HTTP PUT and explicit Content-Length."""
    u = urlsplit(url)
    conn_cls = http.client.HTTPSConnection if u.scheme.lower() == "https" else http.client.HTTPConnection
    path = (u.path or "/") + (f"?{u.query}" if u.query else "")
    conn = conn_cls(u.hostname, u.port, timeout=timeout)
    try:
        conn.putrequest("PUT", path)
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.putheader("Content-Length", str(length))
        conn.endheaders()
        try:
            if isinstance(source, (bytes, bytearray, memoryview)):
                mv = memoryview(source)
                for off in range(0, length, CHUNK_SIZE):
                    conn.send(mv[off:off + CHUNK_SIZE])
            else:
                remaining = length
                while remaining > 0:
                    chunk = source.read(min(CHUNK_SIZE, remaining))
                    if not chunk:
                        break
                    conn.send(chunk)
                    remaining -= len(chunk)
                if remaining != 0:
                    raise OSError(f"short read: expected {length} bytes, {remaining} unread")
        except (BrokenPipeError, ConnectionResetError) as err:
            try:
                resp = conn.getresponse()
                resp.read()
                return resp.status
            except Exception:
                raise err
        resp = conn.getresponse()
        resp.read()
        return resp.status
    finally:
        conn.close()


def send_media(n, files):
    """Send version n's pictures and videos, (key, path) on this machine, to where the cards are kept, eight at a time,
    each file once under its sha256 and extension. Returns how a card's write names them, [{"version", "key", "address"}]: none when
    the cards are kept where files can't go (no record, or a hub from before files), and without a file it refused."""
    if not files:
        return []
    h = hub_client()
    if h:
        if not h.health().get("files"):
            return []
        send = h.put_file
    elif record():
        send = record().put_file
    else:
        return []
    named, paths = [], {}
    for key, path in files:
        path = Path(path).expanduser()
        with open(path, "rb") as f:
            name = hashlib.file_digest(f, "sha256").hexdigest() + path.suffix.lower()
        named.append((key, name))
        paths.setdefault(name, path)

    def send_file(name):
        with open(paths[name], "rb") as f:
            return send(name, f, os.path.getsize(paths[name]))

    with ThreadPoolExecutor(max_workers=8) as pool:
        kept = dict(zip(paths, pool.map(send_file, paths)))
    for name, path in paths.items():
        if not kept[name]:
            print(f"(the record didn't keep {path}; the card shows without it there)", file=sys.stderr)
    return [{"version": n, "key": key, "address": name} for key, name in named if kept[name]]


def get_media(name):
    """Fetch one picture by its stored media name from the hub or record."""
    h = hub_client()
    if h:
        return h.get_file(name)
    if record():
        return record().picture(name)
    raise StoreError(f"no record or hub configured to fetch {name}")


def delete(rid):
    h = hub_client()
    if h:
        h.delete(rid)
    else:
        local_delete(rid)


def reviewer():
    """The one session that reviews the workspace's cards of some types (the CFO, for money), as
    {"types", "reach", "test"}, or None."""
    h = hub_client()
    return h.reviewer() if h else local_reviewer()


def set_reviewer(rv):
    """rv None: no session reviews."""
    h = hub_client()
    if h:
        h.set_reviewer(rv)
    else:
        local_set_reviewer(rv)


def deputy():
    """The one session that hears every card and makes its own call on each, as
    {"reach", "live", "test", "since", "live_since"}, or None. A standing deputy also has its registered "actor".
    live: its approve is the approver's yes. Kept in the
    record when the record holds the cards."""
    h = hub_client()
    return h.deputy() if h else local_deputy()


def set_deputy(d):
    """d None: nobody is the deputy."""
    h = hub_client()
    if h:
        h.set_deputy(d)
    else:
        local_set_deputy(d)


def keeps_answers():
    """Whether this workspace's answers are taken by the record: its hub keeps the cards there."""
    h = hub_client()
    return bool(h.health().get("record")) if h else bool(record())


ANSWER_BEING_APPLIED = "Answer saved and being applied."


def give(answer):
    """Give the record an answer through the hub. A directive returns the intake receipt for polling.
    Other answers return "ok" when applied or ANSWER_BEING_APPLIED once saved and still awaiting confirmation.
    Refused carries the record's or hub's words."""
    from . import hub
    return hub.Client().give(answer)


def answer_status(answer_id, *, timeout):
    from . import hub
    return hub.Client().answer_status(answer_id, timeout=timeout)


def forks():
    """The workspace's registered session ids and their fork families."""
    with _fork_cache_lock:
        key = str(config.HOME)
        cached = _fork_cache.get(key)
        now = time.monotonic()
        if cached is None or now - cached[0] >= 15:
            h = hub_client()
            cached = (now, h.forks() if h else local_forks())
            _fork_cache[key] = cached
        return dict(cached[1])


def add_fork(fork, same_as=None):
    h = hub_client()
    family = h.add_fork(fork, same_as) if h else local_add_fork(fork, same_as)
    with _fork_cache_lock:
        cached = _fork_cache.get(str(config.HOME))
        if cached:
            cached[1][fork] = family


def same_family(first, second):
    families = forks()
    return families.get(first) == families.get(second)


def inbox_count(session_id):
    h = hub_client()
    return h.inbox_count(session_id) if h else local_inbox_count(session_id)


def waiting(rec):
    return any(not i.get("delivered_at") and not i.get("seen_by_agent") and not i.get("job_decision_obsolete_at")
               for i in rec.get("outbox", []))


def event(rec, kind, *, at=None, **data):
    actor = {"actor": ACTOR.get()} if ACTOR.get() and "actor" not in data else {}
    answer = {"answer": ANSWER.get()} if ANSWER.get() is not None else {}
    rec.setdefault("events", []).append(dict(kind=kind, at=iso() if at is None else at, **data, **actor, **answer))


# ---------- the files, on the hub ----------

@contextlib.contextmanager
def locked():
    config.ensure_dirs()
    with open(config.LOCK, "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def _path(rid):
    return config.REQUESTS / f"{rid}.json"


def rev_of(data):
    return hashlib.sha256(data).hexdigest()[:16]


def card_document(rec):
    """The card as the record stores it: without the facts the record adds on a read."""
    return {k: v for k, v in rec.items() if k not in RECORD_READ_FIELDS}


def _write(rec):
    """Caller must hold the lock. Returns the new revision."""
    doc = {k: v for k, v in rec.items() if k != "owner"}
    data = json.dumps(doc, indent=1, ensure_ascii=False).encode()
    fd, tmp = tempfile.mkstemp(dir=config.REQUESTS, prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, _path(rec["id"]))
    return rev_of(data)


def new_id():
    """Caller must hold the lock."""
    n = int(config.COUNTER.read_text()) if config.COUNTER.exists() else 1
    config.COUNTER.write_text(str(n + 1))
    return f"{config.settings()['id_prefix']}-{n:04d}"


def _decision_target(rec):
    if not rec.get("versions"):
        return None
    about = next((about for v in reversed(rec["versions"]) if (about := v.get("card", {}).get("about"))), None)
    return about if isinstance(about, str) and RECORD_TARGET.fullmatch(about) else None


def continue_ask(rid):
    return (f'Use `approvals reopen {rid} --reason "..."`, then `approvals revise {rid} <card.json>`, '
            f'or run `approvals revise {rid} <card.json>` directly.')


def check_submit_card(card):
    if "continues" in card:
        from . import cards
        prior = card["continues"]
        rid = prior if cards.valid_continues(prior) else "<id>"
        raise Refused('`continues` is only for historical cards. ' + continue_ask(rid)
                      + " Remove `continues` for a separate submit.")


def _check_new_ask(new):
    """A new ask about a thing that already has cards is its own question and goes up beside them (D24). The same
    ask again is found by its submit key instead (_check_submit_key)."""
    if versions := new.get("versions"):
        check_submit_card(versions[-1].get("card") or {})


def _check_submit_key(rec, records):
    """Find an existing card before the caller can start a second Slack post. The same card again names the one
    already open, whatever its age (D24); one whose details differ is a different question once the first is out of
    the retry window, and goes up beside it."""
    key = rec.get("submit_key")
    if not key:
        return
    cutoff = now() - timedelta(minutes=15)
    proposed = (rec.get("versions") or [{}])[0].get("card") or {}
    changed = None
    for existing in records:
        if existing.get("submit_key") != key:
            continue
        if existing.get("status") == "withdrawn":
            continue
        same_set = bool(rec.get("set_id") and rec["set_id"] == existing.get("set_id"))
        placed = existing.get("thread_ts") or existing.get("held") or existing.get("to_post")   # nothing left to submit
        retrying = not placed or existing.get("status") not in ("done", "declined", "withdrawn") and (
            same_set or (existing.get("created") and parse(existing["created"]) >= cutoff))
        if not retrying and existing.get("status") not in IN_PROGRESS:
            continue
        original = (existing.get("versions") or [{}])[0].get("card") or {}
        original_agent = next((event["from_agent"] for event in existing.get("events", ())
                               if event.get("kind") == "transferred" and event.get("from_agent")),
                              existing.get("agent"))
        if (original_agent != rec.get("agent")
                or existing.get("target") != rec.get("target")
                or existing.get("test") != rec.get("test")
                or existing.get("set") != rec.get("set")
                or existing.get("set_id") != rec.get("set_id")
                or (original.get("about") and proposed.get("about") and original["about"] != proposed["about"])
                or {k: v for k, v in original.items() if k != "about"}
                != {k: v for k, v in proposed.items() if k != "about"}):
            if retrying:
                changed = changed or existing
            continue
        if placed and not same_set and _decision_target(rec):
            raise Refused(f"This exact card was already created as {existing['id']}. "
                          f"Use `approvals show {existing['id']}` to open it.")
        raise ExistingSubmission(existing)
    if changed:
        raise Refused(f"This submission already has {changed['id']} with different card details. "
                      f"Use `approvals revise {changed['id']} <card.json>` to change it.")


def local_create(rec_without_id, media=None):
    """Check continuity wherever the hub creates a card, before it can get a number or a Slack post."""
    held = record()
    if ASKER_PROOF.get() and not held:
        raise Refused("This approvals hub does not keep cards in Pod Base.")
    _check_new_ask(rec_without_id)
    clock = CREATE_CLOCK.get()
    with locked():
        if rec_without_id.get("submit_key"):
            try:
                existing = (
                    (held.all(shared=True, fresh=True) if isinstance(held, Record) else held.all(shared=True))
                    if held else local_all(shared=True, fresh=True)
                )
            except StoreError as e:
                if not clock or isinstance(e, (Refused, GaveUp)):
                    raise
                raise clock.gave_up("reading the open cards", " / ".join(str(e).split("\n"))[:300]) from e
            if clock:
                clock.mark("look")
            _check_submit_key(rec_without_id, existing)
        if clock:
            clock.check("reading the open cards")
        from . import hold
        hold.start(rec_without_id)
        if held:
            return held.create(rec_without_id, media)
        rid = new_id()
        rec = dict(rec_without_id, id=rid)
        _write(rec)
        return rec


def local_read(rid, *, proxy_timeout=None):
    """(record, revision). Raises FileNotFoundError for a request that doesn't exist."""
    if held := record():
        if proxy_timeout is not None:
            return held.read(rid, proxy_timeout=proxy_timeout)
        return held.read(rid)
    data = _path(rid).read_bytes()
    return json.loads(data), rev_of(data)


def local_put(rec, rev=None, media=None):
    """Write a record. Given the revision it was read at, only if nobody changed it since: returns the new
    revision, or None when it changed."""
    if record():
        return record().put(rec, rev, media)
    if ASKER_PROOF.get():
        raise Refused("This approvals hub does not keep cards in Pod Base.")
    with locked():
        if rev is not None:
            try:
                current = rev_of(_path(rec["id"]).read_bytes())
            except FileNotFoundError:
                current = None
            if current != rev:
                return None
        return _write(rec)


def local_all(shared=False, *, fresh=False, wait=False):
    """Every card. A caller that only reads passes shared=True and gets the one copy all such callers share until a
    card is written (every write renames a file into the folder, which moves its mtime). Copying 2,654 cards took
    0.15 s, and the hub's every-5-second polls and each machine's /due did it about three times a second, about a
    third of the Studio's core and asks that timed out behind it (November 27)."""
    global _shared
    if rec_obj := record():
        return rec_obj.all(shared, fresh=fresh, wait=wait) if isinstance(rec_obj, Record) else rec_obj.all(shared)
    config.ensure_dirs()
    with _records_cache_lock:
        stamp = config.REQUESTS.stat().st_mtime_ns
        if shared and _shared[0] == stamp:
            return _shared[1]
        paths = sorted(config.REQUESTS.glob(f"{config.settings()['id_prefix']}-*.json"))
        for p in _records_cache.keys() - set(paths):
            del _records_cache[p]
        out = []
        for p in paths:
            try:
                stat = p.stat()
                cached = _records_cache.get(p)
                if cached is None or cached[:2] != (stat.st_mtime_ns, stat.st_size):
                    # Kept as marshal bytes: each call gets its own copy at a third of the cost of rereading
                    # and parsing every file (1,310 records on the hub: 27 ms against 81, November 16).
                    cached = (stat.st_mtime_ns, stat.st_size, marshal.dumps(json.loads(p.read_text())))
                    _records_cache[p] = cached
                out.append(marshal.loads(cached[2]))
            except (json.JSONDecodeError, OSError):
                _records_cache.pop(p, None)
        if shared:
            _shared = (stamp, out)
        return out


def delivery_records(records):
    """Cards in a shared, read-only snapshot that could have a delivery or process route.

    Keep delivered process notices as well as undelivered notices. Time, destination
    and other eligibility are still checked on every poll, including on a quiet snapshot.
    """
    global _delivery_shared
    snapshot, subset = _delivery_shared
    if snapshot is records:
        return subset
    subset = [rec for rec in records if any(
        not item.get("delivered_at") or item.get("process_route") or item.get("process_notice_pending")
        or item.get("job_decision_target") for item in rec.get("outbox", ())
    )]
    _delivery_shared = (records, subset)
    return subset


def local_history(agent=None, type=None, since=None, limit=20, calls=False):
    out = []
    for rec in sorted(local_all(shared=True), key=lambda r: (r["created"], r["id"]), reverse=True):
        if ((agent and agent.lower() not in rec["agent"].lower()) or (type and rec["type"] != type)
                or (since and parse(rec["created"]) < parse(since)) or (calls and not rec.get("calls"))):
            continue
        if len(out) == limit:
            break
        out.append(rec)
    return out


def local_names(days, *, channel=None, test=False, exclude=None):
    from . import cards

    cutoff = now() - timedelta(days=days)
    targets = config.targets() if channel else {}
    names = {}
    for rec in sorted(local_all(shared=True), key=lambda r: (r["created"], r["id"]), reverse=True):
        if (not (rec.get("thread_ts") or rec.get("held")) or rec["id"] == exclude or bool(rec.get("test")) != test
                or parse(rec["created"]) < cutoff or channel and targets[rec.get("target")]["channel"] != channel):
            continue
        card = rec["versions"][-1]["card"]
        name = cards.part_of(rec, card)
        if not (key := cards.name_key(name)):
            continue
        summary = names.setdefault(key, {"name": " ".join(name.split()), "count": 0, "agents": [], "title": card["title"]})
        summary["count"] += 1
        if rec["agent"] not in summary["agents"]:
            summary["agents"].append(rec["agent"])
    return list(names.values())


def local_corrections(card_type):
    return record().corrections(card_type) if record() else []


def local_delete(rid):
    if record():
        return record().delete(rid)
    with locked():
        _path(rid).unlink(missing_ok=True)


def _read_role(path):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return None


def _write_role(path, role):
    """Replaced whole and outside the lock: it's read while a record is changed under the lock."""
    config.ensure_dirs()
    if role is None:
        path.unlink(missing_ok=True)
        return
    fd, tmp = tempfile.mkstemp(dir=config.HOME, prefix=".tmp-", suffix=".json")
    with os.fdopen(fd, "w") as f:
        json.dump(role, f, indent=1, ensure_ascii=False)
    os.replace(tmp, path)


def _role_session(role):
    return ((role or {}).get("reach") or {}).get("session_id")


def local_reviewer():
    return _read_role(config.REVIEWER)


def local_set_reviewer(rv):
    prev = _role_session(local_reviewer())
    _write_role(config.REVIEWER, rv)
    if (sid := _role_session(rv)) and sid != prev:
        from . import core
        core.requeue_role("reviewer")


def local_deputy():
    return record().who()["deputy"] if record() else _read_role(config.DEPUTY)


def local_set_deputy(d):
    prev = _role_session(local_deputy())
    if record():
        record().set_deputy(d)
    else:
        _write_role(config.DEPUTY, d)
    if (sid := _role_session(d)) and sid != prev:
        from . import core
        core.requeue_role("deputy")


def local_forks():
    return _read_role(config.FORKS) or {}


def local_add_fork(fork, same_as=None):
    with locked():
        families = local_forks()
        if fork not in families:
            if same_as and same_as not in families:
                raise StoreError(f"No fork is registered as {same_as}")
            families[fork] = families[same_as] if same_as else fork
            _write_role(config.FORKS, families)
        return families[fork]


# A comment typed on the pod dashboard is posted in the card's Slack thread, then written to the record with that post's
# id. The id is kept here, in the hub's own folder, from the post until the write lands, so a pass that can't make the
# write (the record down, the hub restarted between the two) makes it on a later pass with the same post, and posts
# nothing again. The hub takes the answer's entry before it posts (claim_comment_post), so passes carrying the same
# answer at once post it once. Answer id -> the post's Slack id, or the mark of the pass posting it.
def comment_post(answer_id):
    return (_read_role(config.COMMENT_POSTS) or {}).get(str(answer_id))


def keep_comment_post(answer_id, ts):
    with locked():
        _write_role(config.COMMENT_POSTS, {**(_read_role(config.COMMENT_POSTS) or {}), str(answer_id): ts})


def claim_comment_post(answer_id, value, replacing=None):
    """Keep value for the answer if it has nothing kept, or still has `replacing`, and return None; else what it has."""
    with locked():
        posts = _read_role(config.COMMENT_POSTS) or {}
        kept = posts.get(str(answer_id))
        if kept != replacing:
            return kept
        _write_role(config.COMMENT_POSTS, {**posts, str(answer_id): value})


def forget_comment_post(answer_id, only=None):
    """Let the answer's entry go; with `only`, only while it still holds that."""
    with locked():
        posts = _read_role(config.COMMENT_POSTS) or {}
        if str(answer_id) in posts and only in (None, posts[str(answer_id)]):
            posts.pop(str(answer_id))
            _write_role(config.COMMENT_POSTS, posts or None)


def record_outage_state():
    return _read_role(config.HOME / "record_outage.json")


def keep_record_outage(state):
    _write_role(config.HOME / "record_outage.json", state)


def local_inbox_count(session_id):
    """Count undelivered answers for a recorded session id without handing any out."""
    from . import core
    families = local_forks()
    roles = {to: bool(role) and session_id == role["reach"].get("session_id")
             for to, role in (("reviewer", local_reviewer()), ("deputy", local_deputy()))}
    count = 0
    for rec in local_all(shared=True):
        r = rec.get("reach") or {}
        own = (not r.get("record_only") and session_id in [r.get("session_id"), *r.get("earlier_ids", [])]
               and families.get(r.get("session_id")) == families.get(session_id))
        count += sum(1 for i in rec.get("outbox", [])
                     if not i.get("delivered_at") and not i.get("seen_by_agent") and not i.get("job_decision_obsolete_at")
                     and not core.suppressed(rec, i)
                     and (roles.get(i["to"], False) if i.get("to") else own))
    return count


# ---------- the record, when it holds the cards ----------

_record = {}


def record():
    """The pod dashboard's record, when this workspace's config names it (record_url) and this machine is the hub:
    every card is read and written there, and the hub's own files hold no cards."""
    url = config.file_settings().get("record_url")
    if not url or not config.is_hub():
        return None
    key = (str(config.HOME), url)
    if key not in _record:
        _record[key] = Record(url.rstrip("/"), config.record_token())
    return _record[key]


def _assert_not_html(data, content_type, source):
    ct = (content_type or "").lower()
    head = data[:256].lstrip().lower()
    if ct.startswith("text/html") or head.startswith((b"<!doctype html", b"<html")):
        raise StoreError(f"{source} returned HTML instead of an image (likely blocked by Cloudflare Access)")
    return data


class Record:
    """The record's card routes. A card is the same document the files held; the record keeps it at a revision, and
    refuses a write on an older one (409) or one that breaks its rules (422, with the record's reason).

    Each version is kept with the pop-ups its buttons open (cards.views), drawn by the first write that keeps it, so
    the record opens them whether or not this hub is running. The hub itself never reads them, so its look at every
    card leaves them out."""

    def __init__(self, url, token):
        self.url, self.token = url, token
        self.lock = threading.Lock()
        self.cache = {}   # id -> (rev, the card without its pop-ups, whether a version lacks them); each card is held once
        self.looking = threading.Lock()   # one look at every card at a time; the asks that come during it share it
        self.fresh = None   # (when, revisions) of the last whole look, good for a moment and dropped by any write
        self.looked = None   # the record's word for when the last look was, which the next look asks from
        self.writes = 0
        self.shared = (None, [])   # (the look's revisions, its cards): the copy readers that only read share
        self.shared_writes = -1

    def call(self, method, path, body=None, *, timeout=30, retry=True):
        """(HTTP status, JSON body). A missing card (404) and a changed one (409) are answers; a write the record's
        rules refuse (422) raises Refused with its words; anything else that isn't 200 is an error."""
        answer_timeout = ANSWER_RECORD_TIMEOUT.get()
        if answer_timeout is not None:
            timeout = min(timeout, answer_timeout)
            started = time.monotonic()
        mutating = method != "GET" and path not in ("/api/pod/cards/read", "/api/pod/cards/prep-runs", "/api/pod/cards/decision-routes")
        if mutating:
            self.writes += 1
            self.fresh = None
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"X-Hub-Token": self.token, "Content-Type": "application/json",
                                              "User-Agent": "agent-approvals/1.0"})
        if path == "/api/pod/cards/decision-routes":
            req.add_unredirected_header("X-Registered-Approval-Askers", "1")
            req.add_unredirected_header("X-Retired-Approval-Owners", "1")
        if path == "/api/pod/cards/process-notices":
            # Older records require the exact legacy request body.
            req.add_unredirected_header("X-Approval-Seat-Inbox", "1")
        if proof := ASKER_PROOF.get():
            if (method == "POST" and path == "/api/pod/cards") or (method == "PUT" and path.startswith("/api/pod/cards/")):
                req.add_unredirected_header(ASKER_HEADER, proof)
        delays = RECORD_CONNECT_DELAYS if retry and answer_timeout is None and timeout > 2 else ()
        # The record retries the transaction. A pending revision already has a
        # publication key for readback if the caller loses the response.
        if method == "PUT" and path.startswith("/api/pod/cards/") and body:
            versions = body.get("record", {}).get("versions")
            if versions and versions[-1].get("revision_post", {}).get("done") is False:
                delays = ()
        try:
            for attempt in range(len(delays) + 1):
                try:
                    with urllib.request.urlopen(req, timeout=timeout) as r:
                        return r.status, json.loads(r.read() or b"{}")
                except urllib.error.HTTPError as e:
                    text = e.read().decode(errors="replace")
                    if e.code in (404, 409):
                        try:
                            return e.code, json.loads(text or "{}")
                        except json.JSONDecodeError:
                            return e.code, {"error": text}
                    if e.code == 422:
                        raise Refused(json.loads(text)["error"])
                    if (e.code in RECORD_RETRY_STATUSES and attempt < len(delays) and _is_idempotent_record_call(method, path)
                            and _time_for(delays[attempt])):
                        time.sleep(delays[attempt])
                        continue
                    raise StoreError(f"the record refused {method} {path}: {e.code} {text[:300]}")
                except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
                    if attempt < len(delays) and _time_for(delays[attempt]) and (
                        _is_preconnect_error(e)
                        or (_is_idempotent_record_call(method, path) and _is_transient_record_error(e))
                    ):
                        time.sleep(delays[attempt])
                        continue
                    raise StoreError(f"the record ({self.url}) isn't answering: {e}")
        finally:
            if answer_timeout is not None and ANSWER.get() is not None:
                log.info("approval record %s %s for answer %s took %.3fs", method, path.split("?", 1)[0],
                         ANSWER.get(), time.monotonic() - started)
            if mutating:
                self.writes += 1
                self.fresh = None

    def record_prep_run(self, command, card_type, seat, card_id=None):
        payload = {"command": command, "card_type": card_type, "seat": seat,
                   **({"card_id": card_id} if card_id else {})}
        try:
            return self.call("POST", "/api/pod/cards/prep-runs", payload, timeout=2)[0] in (200, 201)
        except Exception:
            return False

    @staticmethod
    def came_from(body):
        """Carry the record's frame-line facts for display. Put sends the card without them."""
        rec = body["record"]
        for key in RECORD_READ_FIELDS:
            if body.get(key):
                rec[key] = body[key]
        return rec

    @staticmethod
    def keep_views(rec):
        from . import cards
        for n, v in enumerate(rec.get("versions") or [], 1):
            if "views" not in v:
                v["views"] = cards.views(rec, n)
        if cards.ap_handoff(rec) and cards.handed(rec):
            v = rec["versions"][-1]
            if "send_to_approver" not in v["views"]:
                v["views"]["send_to_approver"] = cards.hand_back_view(rec, len(rec["versions"]))

    def create(self, rec, media=None):
        """A new card, given its number by the record; its pop-ups are drawn by the write that follows, which knows
        the number they carry."""
        return self.came_from(self.call("POST", "/api/pod/cards", {"record": card_document(rec), "media": media or []})[1])

    def read(self, rid, *, proxy_timeout=None):
        path = f"/api/pod/cards/{rid}"
        if proxy_timeout is None:
            code, body = self.call("GET", path)
        else:
            # This hub request has one upstream attempt within the caller's timeout.
            code, body = self.call("GET", path, timeout=proxy_timeout, retry=False)
        if code == 404:
            raise FileNotFoundError(f"no request {rid}")
        return self.came_from(body), body["rev"]

    def decision_routes(self, items, *, warnings=False):
        payload = {"items": items, "seat_inbox": True}
        if warnings:
            payload["warnings"] = True
        status, body = self.call("POST", "/api/pod/cards/decision-routes", payload, timeout=15)
        if status != 200 or not isinstance(body.get("routes"), dict):
            raise StoreError(f"the record did not provide approval decision routes ({status})")
        return body["routes"]

    def process_card_route(self, card):
        status, body = self.call("POST", "/api/pod/cards/decision-routes", {"items": [], "cards": [card]}, timeout=2)
        if status not in (200, 404) or ("cards" in body and not isinstance(body["cards"], dict)):
            raise StoreError(f"the record did not provide the card's approval route ({status})")
        return body.get("cards", {}).get(card)

    def process_notices(self, items):
        status, body = self.call("POST", "/api/pod/cards/process-notices", {"items": items}, timeout=2)
        if status == 404:
            return {}   # An older record has no process inbox to claim these notices.
        if status != 200 or not isinstance(body.get("routes"), dict):
            raise StoreError(f"the record did not keep the process approval notices ({status})")
        return body["routes"]

    def put(self, rec, rev=None, media=None):
        """The new revision, or None when the card changed since rev. Without rev, written over what is there."""
        self.keep_views(rec)
        doc = card_document(rec)
        while True:
            at = rev if rev is not None else self.read(rec["id"])[1]
            code, body = self.call("PUT", f"/api/pod/cards/{rec['id']}", {"record": doc, "rev": at, "media": media or []})
            if code == 200:
                rec["owner"] = body.get("owner")
                return body["rev"]
            if rev is not None:
                return None

    def all(self, shared=False, *, fresh=False, wait=False):
        """Every card, read again only where its revision moved since the last look. A caller that only reads passes
        shared=True and gets the one copy of that look all such callers share (see local_all).

        Every machine's listener asks for every card every few seconds. When each ask made its own look, a slow
        moment at the record left dozens of looks queued here, each ask timed out, and the next round added more:
        no machine could reach the hub from 6:20 to 6:40 am on November 26 (Studio). So one look runs at a time, the
        asks that arrive during it take its answer, and a look stays good for two seconds unless a card is written."""
        # A reader that only reads doesn't wait behind a slow look: while one runs it takes the last shared copy.
        # A slow record held every machine's /due behind one look for over 30 s, their asks timed out, and Amir's
        # answer on AP-3275 waited (Studio, November 30, 7:09 to 7:11 am). A minute's limit on that copy's age made
        # them wait again whenever the hub's own sweep kept the record busy past it (13:09 to 13:11 the same day).
        # A read-only caller that needs to see the completed look (such as a digest immediately after an answer)
        # can wait just as a copying reader does, without copying the entire cache.
        if shared and not fresh and not wait and self.shared[0] is not None:
            if not self.looking.acquire(blocking=False):
                return self.shared[1]
        elif (clock := CREATE_CLOCK.get()) is not None:
            if not self.looking.acquire(timeout=max(clock.left(), 0)):
                raise clock.gave_up("waiting for another look at the open cards")
        else:
            self.looking.acquire()
        try:
            return self._all_locked(shared, fresh=fresh)
        finally:
            self.looking.release()

    def _all_locked(self, shared, *, fresh=False):
        cached_fresh, writes = self.fresh, self.writes
        if not fresh and cached_fresh and time.monotonic() - cached_fresh[0] < 2:
            revs = cached_fresh[1]
        else:
            started = time.monotonic()
            revs = self._look()
            if self.writes == writes:
                self.fresh = (started, revs)
        if shared and self.shared[0] == revs and self.shared_writes == self.writes:
            return self.shared[1]
        with self.lock:
            out = [self.cache[rid][1] for rid in sorted(revs) if rid in self.cache]
            if not shared:
                out = [marshal.loads(marshal.dumps(rec)) for rec in out]   # the caller's own, free to change
        if shared:
            self.shared = (revs, out)
            self.shared_writes = self.writes
        return out

    def _look(self):
        """Bring the kept cards up to date and return each one's revision. The first look lists every card; a later one
        lists only those written since the last, with a card dropped from the record marked retired."""
        since = self.looked
        body = self.call("GET", "/api/pod/cards" + (f"?{urllib.parse.urlencode({'since': since})}" if since else ""))[1]
        listed = {c["id"]: c["rev"] for c in body["cards"] if not c.get("retired")}
        with self.lock:
            gone = {c["id"] for c in body["cards"]} - listed.keys() if since else self.cache.keys() - listed.keys()
            for rid in gone & self.cache.keys():
                del self.cache[rid]
            moved = [rid for rid, rev in listed.items() if self.cache.get(rid, (None,))[0] != rev]
            # A batch is in memory as bytes, as text and as cards at once, with the pop-ups dropped below.
            for i in range(0, len(moved), 50):
                for c in self.call("POST", "/api/pod/cards/read", {"ids": moved[i:i + 50]})[1]["cards"]:
                    self.came_from(c)
                    versions = c["record"].get("versions") or []
                    lacking = any("views" not in v for v in versions)
                    for v in versions:
                        v.pop("views", None)
                    rid = c["record"]["id"]
                    self.cache[rid] = (c["rev"], c["record"], lacking)
            self.looked = body.get("at")   # only once everything listed is read; a cut look is listed again
            return {rid: rev for rid, (rev, _, _) in self.cache.items()}

    def without_views(self):
        """The cards a version of which isn't kept with its pop-ups yet, as of the last look at every card."""
        with self.lock:
            return sorted(rid for rid, (_, _, lacking) in self.cache.items() if lacking)

    # ----- the answers the record took -----

    def answers(self, card=None):
        """Every answer taken and not yet carried out or refused, oldest first."""
        path = "/api/pod/cards/answers"
        if card is not None:
            path += "?" + urllib.parse.urlencode({"card": card})
        status, body = self.call("GET", path)
        if status != 200 or not isinstance(body, dict) or not isinstance(body.get("answers"), list):
            raise StoreError(f"the record did not provide the waiting approval answers ({status})")
        return body["answers"]

    def take(self, answer):
        """An answer this hub gives. Returns {"answer", "card", "version", "taken"} or raises Refused."""
        code, body = self.call("POST", "/api/pod/cards/answers", answer)
        if code == 404:
            raise Refused(body["error"])
        return body

    def answer_status(self, answer_id):
        """Read the stored outcome, including after the answer has left the waiting list."""
        return self.call("GET", f"/api/pod/cards/answers/{answer_id}")

    def refuse(self, answer_id, words):
        """Mark an answer the record took that this hub's press code refused, with the words the giver was shown."""
        self.call("POST", f"/api/pod/cards/answers/{answer_id}/refused", {"words": words})

    def who(self):
        """Who decides, the team and the deputy, in the shape of the hub's settings (with "team_order")."""
        return self.call("GET", "/api/pod/cards/who")[1]

    def set_deputy(self, d):
        self.call("PUT", "/api/pod/cards/deputy", {"deputy": d})

    def corrections(self, card_type):
        code, body = self.call("GET", f"/api/pod/cards/corrections/{quote(card_type, safe='')}")
        if code != 200:
            raise StoreError(f"the record ({self.url}) runs a version without corrections; update it first")
        return body["corrections"]

    def changes(self, after=None):
        """The record's stream of changes: (event id, {"thing", "kind", "pod"}) as each is made, starting with
        (the id it starts after, None), and from `after` when given. Ends when the stream is cut."""
        # Use /api/pod/cards/changes (behind X-Hub-Token alongside /api/pod/cards/*, which bypasses Cloudflare Access; ST-20109).
        path = "/api/pod/cards/changes" + (f"?after={after}" if after is not None else "")
        req = urllib.request.Request(self.url + path, headers={"X-Hub-Token": self.token, "User-Agent": "agent-approvals/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                ct = (r.headers.get("Content-Type") or "").lower()
                if "text/event-stream" not in ct:
                    sample = r.read(256)
                    _assert_not_html(sample, ct, f"record GET {path}")
                    raise StoreError(
                        f"the record's stream of changes ({self.url}{path}) answered {ct or 'no content-type'} "
                        "instead of text/event-stream"
                    )
                kind, event_id, data = None, None, None
                for raw in r:
                    line = raw.decode().rstrip("\r\n")
                    if line.startswith("event:"):
                        kind = line[6:].strip()
                    elif line.startswith("id:"):
                        event_id = int(line[3:].strip())
                    elif line.startswith("data:"):
                        data = json.loads(line[5:].strip())
                    elif not line:
                        if kind == "start":
                            yield event_id, None
                        elif event_id is not None and data is not None:
                            yield event_id, data
                        kind, event_id, data = None, None, None
        except (urllib.error.URLError, OSError) as e:
            raise StoreError(f"the record's stream of changes ({self.url}) was cut: {e}")

    def delete(self, rid):
        self.call("DELETE", f"/api/pod/cards/{rid}")

    def picture(self, name):
        """One picture in the record's picture store, via the X-Hub-Token authenticated /api/pod/cards/files/<name> route."""
        url = f"{self.url}/api/pod/cards/files/{name}"
        req = urllib.request.Request(url, headers={"X-Hub-Token": self.token, "User-Agent": "agent-approvals/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=FILE_TIMEOUT) as r:
                return _assert_not_html(r.read(), r.headers.get("Content-Type"), f"GET {url}")
        except (urllib.error.URLError, OSError) as e:
            raise StoreError(f"the record ({self.url}) didn't give picture {name}: {e}")

    def alarm(self, payload):
        """Deliver a hub alarm via POST /api/pod/cards/alarm, authenticated with X-Hub-Token; fails loud on non-2xx."""
        code, body = self.call("POST", "/api/pod/cards/alarm", payload)
        if not (200 <= code < 300):
            raise StoreError(f"the record refused POST /api/pod/cards/alarm: {code} {body}")
        return body

    def _policy_call(self, path, payload):
        """POST to /api/pod/agent/policies/* carrying X-Agent-Token (POD_DASHBOARD_AGENT_TOKEN) and X-Hub-Token."""
        headers = {
            "X-Hub-Token": self.token,
            "X-Agent-Token": os.environ.get("POD_DASHBOARD_AGENT_TOKEN") or self.token,
            "Content-Type": "application/json",
            "User-Agent": "agent-approvals/1.0",
        }
        req = urllib.request.Request(f"{self.url}{path}", data=json.dumps(payload).encode(), headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=HUB_TIMEOUT) as r:
                status, raw = r.status, r.read()
        except urllib.error.HTTPError as e:
            status, raw = e.code, e.read()
        except (urllib.error.URLError, OSError) as e:
            raise StoreError(f"the record ({self.url}) didn't answer {path}: {e}")
        try:
            body = json.loads(raw) if raw else {}
        except ValueError:
            body = None
        if not isinstance(body, dict):
            if status == 200:
                raise StoreError(f"The record returned an invalid response for {path}.")
            body = {"error": raw.decode("utf-8", "replace")}
        return status, body

    def verify_policy(self, pol_id, pol_version=None, *, card_id=None, card_version=None, deputy_member=None):
        """Verify live in the record via POST /api/pod/agent/policies/verify-auto."""
        payload = {"card_id": card_id, "card_version": card_version, "pol_id": pol_id,
                   "pol_version": pol_version, "deputy_member": deputy_member}
        code, body = self._policy_call("/api/pod/agent/policies/verify-auto", {k: v for k, v in payload.items() if v is not None})
        if code in (403, 409):
            raise Refused((body or {}).get("error") or (body or {}).get("reason") or f"Policy {pol_id} refused ({code}).")
        if code != 200:
            raise StoreError((body or {}).get("error") or f"Policy {pol_id} verification failed ({code}).")
        if body.get("allowed") is not True:
            raise Refused(body.get("reason") or f"The record did not verify policy {pol_id} for auto-approval.")
        return body

    def demote_policy(self, pol_id, card_id, reason, *, card_version=None, pol_version=None, by=None, by_user=None, turning_edge=None):
        """Synchronously demote pol_id to demoted_paused via POST /api/pod/agent/policies/undo (RQ-1721 A4)."""
        payload = {"card_id": card_id, "card_version": card_version, "pol_id": pol_id,
                   "pol_version": pol_version, "reason": reason}
        if by_user:
            payload["by_user"] = by_user
        elif by:
            payload["by_member"] = by
        if turning_edge:
            payload["turning_edge"] = turning_edge
        code, body = self._policy_call("/api/pod/agent/policies/undo", payload)
        if code in (404, 409):
            raise Refused((body or {}).get("error") or f"The decision for {card_id} changed.")
        if code != 200:
            raise StoreError((body or {}).get("error") or f"Synchronous demotion of {pol_id} failed ({code}).")
        return body

    def put_file(self, name, data, length=None):
        """Keep one picture or video, named by its sha256 and extension; True when the record has it."""
        if length is None:
            if isinstance(data, (bytes, bytearray, memoryview)):
                length = len(data)
            else:
                raise ValueError("length is required when streaming put_file")
        try:
            return put_stream(f"{self.url}/api/pod/cards/files/{name}",
                              {"X-Hub-Token": self.token, "Content-Type": "application/octet-stream",
                               "User-Agent": "agent-approvals/1.0"},
                              data, length, timeout=FILE_TIMEOUT) == 200
        except (http.client.HTTPException, OSError):
            return False


class _RecordAsHub:
    """update() on the hub when the record holds the cards: the same read, change and write-if-unchanged as on any
    other machine."""

    def read(self, rid):
        return record().read(rid)

    def put(self, rec, rev, media=None):
        return record().put(rec, rev, media) is not None


def verify_policy(pol_id, pol_version=None, *, card_id=None, card_version=None, deputy_member=None):
    """Module-level policy gate delegating to the live Record when configured."""
    rec = record()
    if rec is None:
        return None
    return rec.verify_policy(pol_id, pol_version, card_id=card_id, card_version=card_version, deputy_member=deputy_member)


def demote_policy(pol_id, card_id, reason, *, card_version=None, pol_version=None, by=None, by_user=None, turning_edge=None):
    """Module-level synchronous 1-strike Undo demotion delegating to the live Record."""
    rec = record()
    if rec is None:
        return None
    return rec.demote_policy(pol_id, card_id, reason, card_version=card_version, pol_version=pol_version,
                             by=by, by_user=by_user, turning_edge=turning_edge)
