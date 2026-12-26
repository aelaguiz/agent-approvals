"""The hub: one machine holds a workspace's records and its Slack connection, and serves the records to the
other machines over HTTP, so an agent on any of them can ask and have its answers typed into its session there.

Slack hands each button press to only one connected listener, so a workspace has one hub. Every other machine
posts to Slack itself and keeps the records here through these calls; its service asks every few seconds for
the answers waiting on its own sessions (`/due`).

When the hub keeps its cards in the pod dashboard's record, the record takes every answer, and the hub's service
carries each out. An answer given on another machine (the deputy's call, one an agent records) comes here (`/answers`)
and is taken and carried out by that service; who may answer comes from the record (`/who`).
"""
from datetime import timedelta
import gzip
import hmac
import http.client
import json
import logging
import os
import socket
import re
import threading
import time
import urllib.error
import urllib.request
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from . import config, core, store

log = logging.getLogger("approvals")

RID = re.compile(r"^[A-Z]+-\d+$")
FILE_NAME = re.compile(r"^[0-9a-f]{64}\.[a-z0-9]+$")
TIMEOUT = 30
# Leave time for the hub to answer a single-card read before its caller times out.
RECORD_READ_TIMEOUT = 25
# local_create can span a fresh Record._look() (GET /api/pod/cards plus batched POST /api/pod/cards/read),
# lock waits, and POST /api/pod/cards; 65s mitigates slow creates while staying under reverse-proxy
# read timeouts (100s) without guaranteeing completion.
CREATE_TIMEOUT = 65
# The hub gives up on a create before saving it once this is spent, so it answers while the submitter still waits; the
# rest of CREATE_TIMEOUT covers the record's write itself.
CREATE_BUDGET = 45
# A create the hub finishes this close to CREATE_TIMEOUT may reach a submitter that already gave up: the hub's clock
# starts after the proxy hands the request on.
LATE_MARGIN = 5
DEFAULT_PORT = 8790
STREAM_CHUNK_BYTES = 32768
_CREATE_LOCK = threading.Lock()


def _accepts_gzip(header):
    """Return True iff the HTTP Accept-Encoding header permits gzip (respecting q=0 and identity)."""
    if not header:
        return False
    gzip_q = None
    star_q = None
    for raw_part in header.split(","):
        part = raw_part.strip()
        if not part:
            continue
        tokens = [t.strip() for t in part.split(";")]
        coding = tokens[0].lower()
        q = 1.0
        for param in tokens[1:]:
            if param.lower().startswith("q="):
                try:
                    q = float(param.split("=", 1)[1].strip())
                except ValueError:
                    q = 0.0
        if coding == "gzip":
            gzip_q = q
        elif coding == "*":
            star_q = q
    if gzip_q is not None:
        return gzip_q > 0.0
    return star_q is not None and star_q > 0.0


class _BoundedReader:
    """Reads at most `remaining` bytes so HTTP/1.1 keep-alive connections never block past Content-Length."""

    def __init__(self, stream, length):
        self._stream = stream
        self.remaining = length

    def read(self, n=-1):
        if self.remaining <= 0:
            return b""
        if n is None or n < 0 or n > self.remaining:
            n = self.remaining
        chunk = self._stream.read(n)
        if not chunk:
            return b""
        self.remaining -= len(chunk)
        return chunk


RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0)


def _retryable_hub_http(method, code, text):
    if method == "GET" and code in (502, 503, 504):
        return True
    if code in (502, 503) and "Unable to reach the origin service" in text:
        return True
    return False


def _retryable_hub_url_error(method, exc):
    if method == "GET":
        return True
    reason = getattr(exc, "reason", exc)
    return isinstance(reason, (socket.gaierror, ConnectionRefusedError))


_ASKER_HUBS = set()   # hub URLs that said they take Pod Base chat attribution, asked once per command


def _gave_up(text):
    """The hub's own reason for giving up on a create, or None for any other 503 (a proxy's page while it restarts)."""
    try:
        body = json.loads(text)
    except ValueError:
        return None
    return body.get("gave_up") if isinstance(body, dict) else None


class Client:
    def __init__(self):
        self.url = config.hub_url()
        self.token = config.hub_token()

    def call(self, method, path, body=None, answers=(), *, timeout=TIMEOUT):
        """(HTTP status, JSON body). A missing record (404), a changed one (409) and any status in answers are
        answers; a write the record refused (422) raises Refused with the record's words; anything else that isn't
        200 is an error."""
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
        headers = {"Authorization": f"Bearer {self.token}", "User-Agent": "agent-approvals/1.0",
                   "Content-Type": "application/json"}
        if method == "GET" and (path == "/records" or path.startswith("/records?")):
            headers["Accept-Encoding"] = "gzip"
        proof = store.ASKER_PROOF.get() if method in ("POST", "PUT") and path.startswith("/records") else None
        if proof and self.url not in _ASKER_HUBS:
            if not self.call("GET", "/health")[1].get("approval_asker"):
                raise store.Refused("The approvals hub has not enabled Pod Base chat attribution.")
            _ASKER_HUBS.add(self.url)
        delays = () if method == "GET" and path.startswith("/records/AP-") else RETRY_DELAYS
        for attempt in range(len(delays) + 1):
            req = urllib.request.Request(self.url + path, data=data, method=method, headers=headers)
            if proof:
                req.add_unredirected_header(store.ASKER_HEADER, proof)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    raw = r.read()
                    resp_headers = getattr(r, "headers", None)
                    if resp_headers and (resp_headers.get("Content-Encoding") or "").strip().lower() == "gzip":
                        raw = gzip.decompress(raw)
                    return r.status, json.loads(raw or b"{}")
            except urllib.error.HTTPError as e:
                text = e.read().decode(errors="replace")
                if e.code in (404, 409, *answers):
                    return e.code, json.loads(text or "{}")
                if e.code == 503 and method == "POST" and path == "/records" and (gave_up := _gave_up(text)):
                    raise store.GaveUp(gave_up)
                if e.code == 422:
                    refusal = json.loads(text)
                    if existing := refusal.get("existing_submission"):
                        raise store.ExistingSubmission(existing)
                    raise store.Refused(refusal["refused"])
                if attempt < len(delays) and _retryable_hub_http(method, e.code, text):
                    time.sleep(delays[attempt])
                    continue
                raise store.StoreError(f"the approvals hub on {config.hub()} refused {method} {path}: {e.code} {text[:200]}")
            except (urllib.error.URLError, http.client.HTTPException, EOFError, zlib.error, OSError) as e:
                if attempt < len(delays) and _retryable_hub_url_error(method, e):
                    time.sleep(delays[attempt])
                    continue
                raise store.StoreError(f"the approvals hub on {config.hub()} ({self.url}) isn't answering: {e}")

    def create(self, rec, media=None):
        return self.call(
            "POST", "/records",
            {"record": rec, **({"media": media} if media else {})},
            timeout=CREATE_TIMEOUT,
        )[1]["record"]

    def record_prep_run(self, command, card_type, seat, card_id=None):
        payload = {"command": command, "card_type": card_type, "seat": seat,
                   **({"card_id": card_id} if card_id else {})}
        try:
            return bool(self.call("POST", "/prep-runs", payload, answers=(201,), timeout=2)[1]["ok"])
        except Exception:
            return False

    def read(self, rid):
        code, body = self.call("GET", f"/records/{rid}")
        if code == 404:
            raise FileNotFoundError(f"no request {rid}")
        return body["record"], body["rev"]

    def put(self, rec, rev=None, media=None):
        """True when written; False when the record changed since it was read at rev."""
        doc = {k: v for k, v in rec.items() if k != "sender_evidence"}
        body = {"record": doc, "rev": rev, **({"media": media} if media else {})}
        code, reply = self.call("PUT", f"/records/{rec['id']}", body)
        if code == 200:
            rec["owner"] = reply.get("owner")
        return code == 200

    def put_file(self, name, data, length=None):
        """Hand one picture or video to the hub for the record; True when the record kept it."""
        if length is None:
            if isinstance(data, (bytes, bytearray, memoryview)):
                length = len(data)
            else:
                raise ValueError("length is required when streaming put_file")
        try:
            return store.put_stream(f"{self.url}/files/{name}",
                                    {"Authorization": f"Bearer {self.token}", "User-Agent": "agent-approvals/1.0",
                                     "Content-Type": "application/octet-stream"},
                                    data, length, timeout=store.FILE_TIMEOUT) == 200
        except (http.client.HTTPException, OSError) as e:
            raise store.StoreError(f"the approvals hub on {config.hub()} ({self.url}) isn't answering: {e}")

    def get_file(self, name):
        """Fetch one picture from the hub's record store."""
        req = urllib.request.Request(
            f"{self.url}/files/{name}",
            headers={"Authorization": f"Bearer {self.token}", "User-Agent": "agent-approvals/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=store.FILE_TIMEOUT) as r:
                return store._assert_not_html(r.read(), r.headers.get("Content-Type"), f"hub GET /files/{name}")
        except (urllib.error.URLError, OSError) as e:
            raise store.StoreError(f"the approvals hub on {config.hub()} ({self.url}) didn't give {name}: {e}")

    def records(self, waiting=False, open_only=False, session=None):
        q = {}
        if waiting:
            q["waiting"] = "1"
        if open_only:
            q["open"] = "1"
        if session:
            q["session"] = session
        suffix = ("?" + urlencode(q)) if q else ""
        return self.call("GET", "/records" + suffix)[1]["records"]

    def list_records(self, open_only=False):
        q = {"summary": "1", **({"open": "1"} if open_only else {})}
        return self.call("GET", "/records?" + urlencode(q))[1]["records"]

    def by_leader(self):
        """None from a hub without this list, whose short list has no such rows."""
        return self.call("GET", "/records?" + urlencode({"summary": "1", "by_leader": "1"}))[1].get("by_leader")

    def history(self, agent, type, since, limit, calls):
        q = {k: v for k, v in (("agent", agent), ("type", type), ("since", since), ("limit", limit), ("calls", 1 if calls else None)) if v}
        code, body = self.call("GET", "/history?" + urlencode(q))
        if code != 200:
            raise store.StoreError(f"the approvals hub on {config.hub()} runs a version without history; update it first")
        return body["records"]

    def names(self, days, *, channel=None, test=False, exclude=None):
        q = {k: v for k, v in (("days", days), ("channel", channel), ("test", 1 if test else None), ("exclude", exclude)) if v is not None}
        code, body = self.call("GET", "/names?" + urlencode(q))
        if code != 200:
            raise store.StoreError(f"the approvals hub on {config.hub()} runs a version without names; update it first")
        return body["names"]

    def delete(self, rid):
        self.call("DELETE", f"/records/{rid}")

    def due(self, machine):
        query = urlencode({"machine": machine, "inbox_wakes": "1"})
        body = self.call("GET", f"/due?{query}")[1]
        return body["due"], body["strays"]

    def decision_routes(self, items):
        # Listeners reach the authenticated delivery endpoint. New URL paths
        # go to a browser sign-in page on hosted hubs.
        status, body = self.call("POST", "/due", {"items": items}, timeout=20)
        if status != 200 or not isinstance(body.get("routes"), dict):
            raise store.StoreError(f"the approvals hub did not provide decision routes ({status})")
        return body["routes"]

    def reviewer(self):
        return self.call("GET", "/reviewer")[1].get("reviewer")   # a hub from before reviewers has none

    def set_reviewer(self, rv):
        if self.call("PUT", "/reviewer", {"reviewer": rv})[0] != 200:
            raise store.StoreError(f"the approvals hub on {config.hub()} runs a version without reviewers; update it first")

    def deputy(self, target=None):
        path = "/deputy" + (f"?{urlencode({'for': target})}" if target else "")
        return self.call("GET", path)[1].get("deputy")   # a hub from before the deputy has none

    def set_deputy(self, d, target=None):
        code, body = self.call("PUT", "/deputy", {"deputy": d, **({"target": target} if target else {})})
        if code != 200:
            raise store.StoreError(body.get("error") or f"The approvals hub could not save the deputy ({code}).")

    def health(self):
        return self.call("GET", "/health")[1]

    def who(self):
        """Who decides, the team and whether the team may answer any card, as the hub holds them."""
        code, body = self.call("GET", "/who")
        if code != 200:
            raise store.StoreError(f"the approvals hub on {config.hub()} runs a version without /who; update it first")
        return body

    def learnings(self, card_type):
        code, body = self.call("GET", f"/corrections/{quote(card_type, safe='')}")
        if code != 200:
            raise store.StoreError(f"the approvals hub on {config.hub()} runs a version without corrections; update it first")
        return body["corrections"]

    def give(self, answer):
        """Send an answer to the record through the hub."""
        code, body = self.call("POST", "/answers", answer, answers=(422,))
        if code == 422:
            raise store.Refused(body["refused"])
        if code != 200:
            raise store.StoreError(f"the approvals hub on {config.hub()} carries out no answers: {body.get('error')}")
        return body["result"]

    def answer_status(self, answer_id, *, timeout):
        code, body = self.call("GET", f"/answers/{answer_id}", timeout=timeout)
        if code != 200:
            raise store.StoreError(f"The record did not provide the outcome of answer {answer_id}.")
        return body

    def forks(self):
        return self.call("GET", "/forks")[1]["forks"]

    def add_fork(self, fork, same_as=None):
        return self.call("PUT", "/forks", {"fork": fork, "same_as": same_as})[1]["family"]

    def inbox_count(self, session_id):
        return self.call("GET", "/inbox?" + urlencode({"session": session_id}))[1]["count"]


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _send(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self._headers_sent = True
        self.wfile.write(data)

    def _write_chunk(self, data):
        if not data:
            return
        self.wfile.write(f"{len(data):x}\r\n".encode("ascii"))
        self.wfile.write(data)
        self.wfile.write(b"\r\n")

    def _send_records(self, recs):
        """Stream {"records":[...]} incrementally with chunked transfer (and optional gzip) so large
        record lists never materialize a single multi-tens-of-MB JSON string+bytes buffer in RAM."""
        use_gzip = _accepts_gzip(self.headers.get("Accept-Encoding"))
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Vary", "Accept-Encoding")
        if use_gzip:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Transfer-Encoding", "chunked")
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        self._headers_sent = True

        comp = zlib.compressobj(level=6, method=zlib.DEFLATED, wbits=31) if use_gzip else None
        buf = bytearray()

        def emit(raw):
            out = comp.compress(raw) if comp is not None else raw
            if not out:
                return
            buf.extend(out)
            if len(buf) >= STREAM_CHUNK_BYTES:
                self._write_chunk(bytes(buf))
                buf.clear()

        emit(b'{"records":[')
        for i, rec in enumerate(recs):
            if i:
                emit(b",")
            emit(json.dumps(rec, ensure_ascii=False).encode())
        emit(b"]}")
        if comp is not None:
            tail = comp.flush()
            if tail:
                buf.extend(tail)
        if buf:
            self._write_chunk(bytes(buf))
            buf.clear()
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else {}

    def _handle(self, method):
        self._headers_sent = False
        url = urlparse(self.path)
        parts = url.path.strip("/").split("/")
        if method == "GET" and parts == ["healthz"]:
            return self._send(200, {"ok": True})
        if not hmac.compare_digest(self.headers.get("Authorization", ""), f"Bearer {self.server.token}"):
            return self._send(401, {"error": "this machine can't post as the workspace's bot"})
        q = parse_qs(url.query)
        try:
            if method == "POST" and parts == ["prep-runs"]:
                body = self._body()
                rec_store = store.record()
                ok = rec_store.record_prep_run(body.get("command"), body.get("card_type"), body.get("seat"),
                                               card_id=body.get("card_id")) if rec_store else False
                return self._send(200, {"ok": bool(ok)})
            if method == "GET" and parts == ["health"]:
                return self._send(200, {"machine": config.machine(), "id_prefix": config.file_settings()["id_prefix"],
                                        "files": bool(store.record()), "record": bool(store.record()),
                                        "approval_asker": bool(store.record())})
            if method == "GET" and parts == ["who"]:
                held = config.settings()
                team = {key: {k: p[k] for k in ("user", "name") + config.HOURS if k in p} for key, p in held["team"].items()}
                # The deputies too: another machine that redraws a card has to know whose is quiet.
                deputies = (config.lists() or {}).get("deputies") or {}
                return self._send(200, {**{k: held[k] for k in config.LISTS}, "team": team, "team_order": list(team),
                                        "deputies": deputies})
            if method == "POST" and parts == ["answers"]:
                if not self.server.carrier:
                    return self._send(404, {"error": "this hub keeps no answers in a record"})
                try:
                    return self._send(200, {"result": self.server.carrier(self._body())})
                except store.Refused as refused:
                    return self._send(422, {"refused": str(refused)})
            if method == "GET" and len(parts) == 2 and parts[0] == "answers" and parts[1].isdigit():
                rec_store = store.record()
                if not rec_store:
                    return self._send(404, {"error": "this hub keeps no answers in a record"})
                code, body = rec_store.answer_status(int(parts[1]))
                return self._send(code, {k: body[k] for k in ("carried_at", "refused")} if code == 200 else body)
            if method == "GET" and len(parts) == 2 and parts[0] == "files":
                name = parts[1]
                if not FILE_NAME.fullmatch(name):
                    return self._send(400, {"error": f"bad file name: {name}"})
                rec_store = store.record()
                if not rec_store:
                    return self._send(502, {"error": f"the record didn't give {name}"})
                data = rec_store.picture(name)
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if method == "PUT" and len(parts) == 2 and parts[0] == "files":
                name = parts[1]
                if not FILE_NAME.fullmatch(name):
                    self.close_connection = True
                    return self._send(400, {"error": f"bad file name: {name}"})
                try:
                    length = int(self.headers.get("Content-Length"))
                    if length < 0:
                        raise ValueError
                except (TypeError, ValueError):
                    self.close_connection = True
                    return self._send(400, {"error": "Content-Length is required"})
                rec_store = store.record()
                if not rec_store:
                    self.close_connection = True
                    return self._send(502, {"error": f"the record didn't keep {name}"})
                reader = _BoundedReader(self.rfile, length)
                kept = rec_store.put_file(name, reader, length)
                if reader.remaining > 0:
                    self.close_connection = True
                return self._send(200, {}) if kept else self._send(502, {"error": f"the record didn't keep {name}"})
            if method == "GET" and len(parts) == 2 and parts[0] == "corrections":
                return self._send(200, {"corrections": store.local_learnings(unquote(parts[1]))})
            if method == "GET" and parts == ["due"]:
                recs = store.delivery_records(store.local_all(shared=True))
                machine = q.get("machine", [""])[0]
                if self.server.due_routes is None:
                    routes = store.decision_routes(core.decision_candidates(recs), from_record=True)
                else:
                    routes = self.server.due_routes(recs)
                deputies = {target: store.local_deputy(target) for target in core.deputy_targets(recs)}
                # Older listeners would type card content instead of an inbox notice.
                due, strays = core.to_deliver(recs, machine, store.local_reviewer(), deputies, routes,
                                             inbox_wakes=q.get("inbox_wakes") == ["1"])
                return self._send(200, {"due": due, "strays": strays})
            if method == "POST" and parts == ["due"]:
                items = self._body().get("items")
                if not isinstance(items, list) or len(items) > 200:
                    return self._send(400, {"error": "Expected up to 200 card decisions"})
                return self._send(200, {"routes": store.decision_routes(items, from_record=True)})
            if method == "GET" and parts == ["history"]:
                one = lambda k: q.get(k, [None])[0]
                return self._send_records(store.local_history(one("agent"), one("type"), one("since"),
                                                              int(one("limit") or 20), bool(one("calls"))))
            if method == "GET" and parts == ["names"]:
                one = lambda k: q.get(k, [None])[0]
                return self._send(200, {"names": store.local_names(int(one("days") or 3), channel=one("channel"),
                                                                  test=one("test") == "1", exclude=one("exclude"))})
            if parts == ["reviewer"]:
                if method == "GET":
                    return self._send(200, {"reviewer": store.local_reviewer()})
                if method == "PUT":
                    store.local_set_reviewer(self._body()["reviewer"])
                    return self._send(200, {})
            if parts == ["deputy"]:
                if method == "GET":
                    return self._send(200, {"deputy": store.local_deputy(q.get("for", [None])[0])})
                if method == "PUT":
                    body = self._body()
                    store.local_set_deputy(body["deputy"], body.get("target"))
                    return self._send(200, {})
            if parts == ["forks"]:
                if method == "GET":
                    return self._send(200, {"forks": store.local_forks()})
                if method == "PUT":
                    body = self._body()
                    family = store.local_add_fork(body["fork"], body.get("same_as"))
                    return self._send(200, {"family": family})
            if method == "GET" and parts == ["inbox"]:
                return self._send(200, {"count": store.local_inbox_count(q["session"][0])})
            if parts == ["records"]:
                if method == "GET":
                    # Read-only, so it takes the copy readers share rather than queueing behind a slow look: a
                    # machine's follow() timed out here at 30 s and Amir's answer on AP-2917 waited (November 30).
                    recs = store.local_all(shared=True)
                    if q.get("waiting"):
                        recs = [r for r in recs if store.waiting(r)]
                    if q.get("open"):
                        recs = [r for r in recs if r["status"] not in ("done", "declined", "withdrawn")]
                    if q.get("session"):
                        want = q["session"][0]
                        recs = [r for r in recs if (r.get("reach") or {}).get("session_id") == want]
                    if q.get("by_leader"):
                        from . import digest
                        return self._send(200, {"by_leader": digest.by_leader(recs)})
                    if q.get("summary"):
                        recs = [{"id": r["id"], "status": r["status"], "versions": len(r["versions"]),
                                 "agent": r["agent"], "title": r["title"], **store.put_off(r)} for r in recs]
                    return self._send_records(recs)
                if method == "POST":
                    return self._create(self._body())
            if len(parts) == 2 and parts[0] == "records" and RID.match(parts[1]):
                rid = parts[1]
                if method == "GET":
                    try:
                        timeout = RECORD_READ_TIMEOUT if rid.startswith("AP-") else None
                        rec, rev = store.local_read(rid, proxy_timeout=timeout)
                    except FileNotFoundError:
                        return self._send(404, {"error": f"no request {rid}"})
                    return self._send(200, {"record": rec, "rev": rev})
                if method == "PUT":
                    body = self._body()
                    if body["record"].get("id") != rid:
                        return self._send(400, {"error": "the record's id doesn't match the address"})
                    rec = body["record"]
                    if rec.get("status") == "pending" and rec.get("thread_ts") and not rec.get("events"):
                        core.ensure_submitted(rec)
                    with store.approval_asker(self.headers.get(store.ASKER_HEADER)):
                        rev = store.local_put(rec, body.get("rev"), body.get("media"))
                    if rev and not rec.get("thread_ts") and (rec.get("status") == "withdrawn" or rec.get("post_uncertain")):
                        log.warning("%s saved without a Slack post (%s): %s", rid, rec["status"], core.one_line(
                            (rec.get("withdrawn") or {}).get("text") or (rec.get("post_uncertain") or {}).get("error") or ""))
                    if rev:
                        return self._send(200, {"rev": rev, "owner": rec.get("owner")})
                    return self._send(409, {"error": f"{rid} changed"})
                if method == "DELETE":
                    store.local_delete(rid)
                    return self._send(200, {})
            return self._send(404, {"error": f"no {method} {url.path}"})
        except store.ExistingSubmission as existing:
            # Older submitters must also avoid posting a second Slack message.
            return self._send(422, {"refused": str(existing), "existing_submission": existing.record})
        except store.Refused as refused:
            # The record's own words, whole: a card it refuses is refused to the agent on its own machine as it is here.
            return self._send(422, {"refused": str(refused)})
        except Exception as e:
            log.exception("hub %s %s failed", method, self.path)
            if self._headers_sent:
                # Headers/body already started: abort the connection without writing a second HTTP
                # response or a terminating 0-length chunk so clients fail cleanly with IncompleteRead.
                self.close_connection = True
                return
            return self._send(500, {"error": str(e)[:300]})

    def _create(self, body):
        """Create a card, answering before the submitter stops waiting; logs its start and end with where the time
        went, so a slow create can be timed from this log alone. Nothing here can tell that a submitter left early:
        through the proxy, the answer is written either way."""
        rec = body["record"]
        about = next((v.get("card", {}).get("about") for v in rec.get("versions") or []), None)
        what = f"{rec.get('agent')} {rec.get('type')} about {about} key {rec.get('submit_key')}"
        clock = store.CreateClock(CREATE_BUDGET)
        log.info("create start: %s", what)
        token = store.CREATE_CLOCK.set(clock)
        try:
            if not _CREATE_LOCK.acquire(timeout=CREATE_BUDGET):
                raise clock.gave_up("waiting for another card's create")
            try:
                clock.mark("queue")
                with store.approval_asker(self.headers.get(store.ASKER_HEADER)):
                    created = store.local_create(rec, body.get("media"))
                clock.mark("record")
            finally:
                _CREATE_LOCK.release()
        except store.GaveUp as gave_up:
            log.warning("create gave up after %.1fs (%s): %s", clock.elapsed(), clock, what)
            return self._send(503, {"gave_up": str(gave_up)})
        except store.Refused as refused:
            log.info("create refused after %.1fs (%s): %s: %s", clock.elapsed(), clock, what, core.one_line(refused))
            raise
        except Exception as e:
            log.warning("create failed after %.1fs (%s): %s: %s", clock.elapsed(), clock, what, core.one_line(e))
            raise
        finally:
            store.CREATE_CLOCK.reset(token)
        rid = created["id"]
        if clock.elapsed() < CREATE_TIMEOUT - LATE_MARGIN:
            self._send(200, {"record": created})
            log.info("create ok %s after %.1fs (%s)", rid, clock.elapsed(), clock)
            return
        # The submitter has stopped waiting, so nobody will post this card: withdraw it while it is untouched, so the
        # same card can be submitted again.
        self.close_connection = True
        reason = f"Never posted to Slack: the submitter had stopped waiting; the create took {clock.elapsed():.0f} s."
        try:
            withdrawn = store.update(rid, lambda r: store.withdraw_untouched(r, reason))
        except Exception as e:
            withdrawn = False
            reason += f" Withdrawing it failed: {core.one_line(e)}"
        log.warning("create %s %s after %.1fs (%s): %s: %s", rid, "withdrawn" if withdrawn else "left unposted",
                    clock.elapsed(), clock, what, reason)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PUT(self):
        self._handle("PUT")

    def do_DELETE(self):
        self._handle("DELETE")

    def log_message(self, fmt, *args):
        log.debug("hub: " + fmt, *args)


def listen_port():
    """Bind port for the hub: APPROVALS_HUB_PORT, PORT, hub_url's explicit port, or DEFAULT_PORT."""
    for env in ("APPROVALS_HUB_PORT", "PORT"):
        raw = os.environ.get(env, "").strip()
        if raw:
            return int(raw)
    port = urlparse(config.hub_url()).port
    return DEFAULT_PORT if port is None else port


def serve(port=None, carrier=None, *, due_routes=None):
    """Serve this workspace's records on every interface, at APPROVALS_HUB_PORT, PORT, hub_url's port, or 8790.
    carrier takes and carries out an answer given on another machine, when the record keeps the answers. Returns the
    server."""
    port = listen_port() if port is None else port
    class DualStackServer(ThreadingHTTPServer):
        address_family = socket.AF_INET6

        def server_bind(self):
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            super().server_bind()

    try:
        srv = DualStackServer(("::", port), Handler)
    except OSError:
        srv = ThreadingHTTPServer(("", port), Handler)
    srv.daemon_threads = True
    srv.token = config.hub_token()
    srv.carrier = carrier
    srv.due_routes = due_routes
    config.SERVING = True
    threading.Thread(target=srv.serve_forever, daemon=True, name="hub").start()
    log.info("serving records to the other machines on port %s", srv.server_address[1])
    return srv
