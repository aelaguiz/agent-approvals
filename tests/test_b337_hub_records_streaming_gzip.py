"""Verify GET /records streams incrementally with RFC-compliant gzip negotiation,
preserves exact shape/order/filters/old-client compatibility, aborts broken streams
without partial success or a second HTTP response, keeps GET-only retries, and keeps
concurrent small reads and ordinary writes responsive."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import gzip
import http.client
import json
import socket
import threading
import time
import urllib.request

import pytest

from approvals import config, hub, store
from samples import SAMPLES
from test_hub import hubbox  # noqa: F401 (fixture)


def _unicode_card(idx, *, status="pending", session_id="sid-a", pad=0, outbox=None):
    now_iso = store.iso()
    deadline_iso = store.iso(store.now() + timedelta(hours=2))
    filler = ("Unicode check: café — naïve — “quoted” — 日本語 — 🚀 " * max(1, pad // 48)) if pad else ""
    return {
        "id": f"AP-{idx:04d}",
        "type": "money",
        "title": f"Card #{idx} — café “{idx}” 🚀",
        "agent": "Research pod · Writer",
        "created": now_iso,
        "deadline": deadline_iso,
        "status": status,
        "test": False,
        "thread_ts": f"1797000{idx:03d}.000100",
        "reach": {"session_id": session_id, "agent": "Research pod · Writer"},
        "versions": [
            {
                "n": 1,
                "posted_at": now_iso,
                "card": dict(SAMPLES["money"], title=f"Card #{idx} — café “{idx}” 🚀", summary=f"Summary {idx} {filler}"),
            }
        ],
        "events": [{"kind": "submitted", "at": now_iso, "note": f"Submitted {idx} — 日本語"}],
        "outbox": list(outbox) if outbox else [],
    }


def _raw_get(url, token, accept_encoding=None):
    headers = {"Authorization": f"Bearer {token}", "User-Agent": "agent-approvals/1.0"}
    if accept_encoding is not None:
        headers["Accept-Encoding"] = accept_encoding
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status, dict(r.headers.items()), r.read()


@pytest.mark.parametrize(
    "header,expected",
    [
        (None, False),
        ("", False),
        ("identity", False),
        ("gzip;q=0", False),
        ("gzip; q=0.0", False),
        ("gzip;q=0, *;q=1", False),
        ("*;q=0", False),
        ("deflate, br", False),
        ("gzip", True),
        ("gzip, deflate", True),
        ("br, gzip;q=0.8", True),
        ("*", True),
    ],
)
def test_accepts_gzip_parsing(header, expected):
    assert hub._accepts_gzip(header) is expected


def test_records_stream_preserves_shape_order_filters_unicode_and_encoding_negotiation(hubbox, monkeypatch):
    """Streamed GET /records returns identical JSON across gzip, plain/old-client, identity,
    and gzip;q=0, preserving Unicode, exact order, and waiting/open/session/summary filters."""
    records = [
        _unicode_card(1, status="pending", session_id="sid-1", pad=6000, outbox=[{"ref": "r1", "kind": "comment", "text": "ping"}]),
        _unicode_card(2, status="done", session_id="sid-1", pad=6000),
        _unicode_card(3, status="question", session_id="sid-2", pad=6000),
    ]
    monkeypatch.setattr(store, "local_all", lambda shared=False, fresh=False: records)
    url = config.hub_url()
    tok = config.hub_token()

    # 1. Old client (no Accept-Encoding), identity, and gzip;q=0 receive uncompressed chunked JSON.
    for enc_hdr in (None, "identity", "gzip;q=0", "gzip;q=0, *;q=1"):
        status, hdrs, raw = _raw_get(url + "/records", tok, accept_encoding=enc_hdr)
        assert status == 200
        assert (hdrs.get("Content-Encoding") or "").lower() != "gzip"
        assert "Accept-Encoding" in (hdrs.get("Vary") or "")
        assert (hdrs.get("Transfer-Encoding") or "").lower() == "chunked"
        assert json.loads(raw)["records"] == records

    # 2. gzip client receives smaller gzipped chunked JSON decoding to identical records & Unicode.
    status_gz, hdrs_gz, raw_gz = _raw_get(url + "/records", tok, accept_encoding="gzip")
    assert status_gz == 200
    assert (hdrs_gz.get("Content-Encoding") or "").lower() == "gzip"
    assert (hdrs_gz.get("Transfer-Encoding") or "").lower() == "chunked"
    assert "Accept-Encoding" in (hdrs_gz.get("Vary") or "")
    plain_len = len(json.dumps({"records": records}, ensure_ascii=False).encode())
    assert len(raw_gz) < plain_len // 3
    assert json.loads(gzip.decompress(raw_gz))["records"] == records

    # 3. hub.Client transparently negotiates gzip and preserves all filters.
    client = hub.Client()
    assert client.records() == records
    assert [r["id"] for r in client.records(open_only=True)] == ["AP-0001", "AP-0003"]
    assert [r["id"] for r in client.records(session="sid-1")] == ["AP-0001", "AP-0002"]
    assert [r["id"] for r in client.records(waiting=True)] == ["AP-0001"]
    assert client.list_records() == [
        {"id": r["id"], "status": r["status"], "versions": len(r["versions"]), "agent": r["agent"], "title": r["title"]}
        for r in records
    ]
    assert [r["id"] for r in client.list_records(open_only=True)] == ["AP-0001", "AP-0003"]


def test_broken_stream_aborts_cleanly_without_partial_success_or_second_response(hubbox, monkeypatch):
    """If serialization fails mid-stream after headers/chunks are sent, the server must NOT write
    a second HTTP response or 0-length terminator; GET retries and fails cleanly with StoreError
    if still broken, while POST never retries on a broken stream."""
    monkeypatch.setattr(hub, "RETRY_DELAYS", (0.01, 0.01))
    bad_records = [_unicode_card(i, pad=40000) for i in range(1, 5)]
    bad_records.append({"id": "AP-9999", "unserializable": object()})
    monkeypatch.setattr(store, "local_all", lambda shared=False, fresh=False: bad_records)

    # 1. Inspect raw wire bytes: exactly one HTTP/1.1 200 header, zero second HTTP/1.1 500, no 0\r\n\r\n.
    port = hubbox.server_address[1]
    tok = config.hub_token()
    with socket.create_connection(("localhost", port), timeout=5) as sock:
        req = (
            f"GET /records HTTP/1.1\r\nHost: localhost:{port}\r\n"
            f"Authorization: Bearer {tok}\r\nAccept-Encoding: identity\r\nConnection: close\r\n\r\n"
        ).encode()
        sock.sendall(req)
        chunks = []
        while part := sock.recv(65536):
            chunks.append(part)
    wire = b"".join(chunks)
    assert wire.startswith(b"HTTP/1.1 200 ")
    assert wire.count(b"HTTP/1.1 ") == 1, "must not write a second HTTP response after headers are sent"
    assert not wire.endswith(b"0\r\n\r\n"), "broken stream must not write a terminating 0-length chunk"

    # 2. Client.records() fails cleanly with StoreError (never partial JSON) and retries GET.
    attempts = [0]
    real_local_all = store.local_all

    def flaky_all(shared=False, fresh=False):
        attempts[0] += 1
        return real_local_all(shared=shared, fresh=fresh)

    monkeypatch.setattr(store, "local_all", flaky_all)
    with pytest.raises(store.StoreError, match="isn't answering"):
        hub.Client().records()
    assert attempts[0] == len(hub.RETRY_DELAYS) + 1

    # 3. GET retry recovers when a subsequent attempt succeeds.
    good_records = [_unicode_card(1, pad=2000)]
    attempts[0] = 0

    def fail_once_then_ok(shared=False, fresh=False):
        attempts[0] += 1
        return bad_records if attempts[0] == 1 else good_records

    monkeypatch.setattr(store, "local_all", fail_once_then_ok)
    assert hub.Client().records() == good_records
    assert attempts[0] == 2

    # 4. POST never retries on a broken stream / IncompleteRead.
    post_calls = [0]

    def broken_urlopen(req, timeout=30):
        post_calls[0] += 1
        raise http.client.IncompleteRead(b'{"partial":')

    monkeypatch.setattr(hub.urllib.request, "urlopen", broken_urlopen)
    with pytest.raises(store.StoreError, match="isn't answering"):
        hub.Client().call("POST", "/records", {"record": {"title": "No retry on broken POST"}})
    assert post_calls[0] == 1


def test_gzip_negotiation_is_strictly_scoped_to_get_records(hubbox, monkeypatch):
    """Non-GET /records routes (including >4 KB POST /records creation receipts, GET /records/{id},
    and GET /health) never advertise Accept-Encoding: gzip on the client and never return
    Content-Encoding: gzip or chunked encoding from the server."""
    seen_req_headers = []
    real_urlopen = hub.urllib.request.urlopen

    def spy_urlopen(req, timeout=30):
        ae = req.get_header("Accept-encoding")
        seen_req_headers.append((req.get_method(), req.full_url, ae))
        return real_urlopen(req, timeout=timeout)

    monkeypatch.setattr(hub.urllib.request, "urlopen", spy_urlopen)

    big_draft = {
        "type": "money", "title": "Large creation receipt (>4KB)",
        "agent": "Research pod · Writer", "created": store.iso(), "deadline": store.iso(),
        "status": "pending", "test": False,
        "versions": [{"n": 1, "card": dict(SAMPLES["money"], summary="x" * 8000), "posted_at": store.iso()}],
        "thread_ts": None, "events": [], "outbox": [], "submit_key": "scoped-gzip-post",
    }
    client = hub.Client()
    created = client.create(big_draft)
    rec, rev = client.read(created["id"])
    rec["thread_ts"] = "1797111111.000100"
    assert client.put(rec, rev=rev) is True
    client.health()
    client.records(open_only=True)
    client.list_records()

    # Client advertises gzip ONLY on GET /records and GET /records?...
    for method, full_url, ae in seen_req_headers:
        path = full_url.split("://", 1)[1].split("/", 1)[1]
        if method == "GET" and (path == "records" or path.startswith("records?")):
            assert ae == "gzip", (method, path, ae)
        else:
            assert ae is None, f"unexpected Accept-Encoding={ae!r} on {method} /{path}"

    # Server never gzips POST /records (>4KB) or GET /records/{id} even if caller sends Accept-Encoding: gzip.
    url, tok = config.hub_url(), config.hub_token()
    status_get, hdrs_get, raw_get = _raw_get(f"{url}/records/{created['id']}", tok, accept_encoding="gzip")
    assert status_get == 200
    assert (hdrs_get.get("Content-Encoding") or "").lower() != "gzip"
    assert "Content-Length" in hdrs_get
    assert json.loads(raw_get)["record"]["id"] == created["id"]

    post_req = urllib.request.Request(
        f"{url}/records",
        data=json.dumps({"record": dict(big_draft, submit_key="scoped-gzip-post-2")}).encode(),
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json", "Accept-Encoding": "gzip"},
        method="POST",
    )
    with urllib.request.urlopen(post_req, timeout=15) as r:
        assert r.status == 200
        assert (r.headers.get("Content-Encoding") or "").lower() != "gzip"
        assert "Content-Length" in r.headers
        assert json.loads(r.read())["record"]["id"] != created["id"]


def test_concurrent_small_reads_and_writes_stay_responsive_during_overlapping_full_streams(hubbox, monkeypatch):
    """Hold two overlapping full GET /records streams AFTER both have emitted their first chunk
    and require concurrent GET /health, GET /records?summary=1&open=1, POST /records, and
    PUT /records/{id} to complete before releasing either full stream."""
    big_records = [_unicode_card(i, status="done", pad=12000) for i in range(1, 151)]
    real_local_all = store.local_all

    def mixed_local_all(shared=False, fresh=False):
        real = real_local_all(shared=shared, fresh=fresh)
        return real + big_records

    monkeypatch.setattr(store, "local_all", mixed_local_all)

    first_chunk_lock = threading.Lock()
    first_chunk_handlers = set()
    both_emitted_first_chunk = threading.Event()
    release_streams = threading.Event()
    real_write_chunk = hub.Handler._write_chunk

    def gated_write_chunk(self, data):
        real_write_chunk(self, data)
        # Only gate bare GET /records (the full streams), not GET /records?summary=1&open=1.
        if self.path == "/records":
            should_wait = False
            with first_chunk_lock:
                if id(self) not in first_chunk_handlers:
                    first_chunk_handlers.add(id(self))
                    should_wait = True
                    if len(first_chunk_handlers) == 2:
                        both_emitted_first_chunk.set()
            if should_wait:
                assert release_streams.wait(timeout=5.0), "small reads/writes did not finish while streams were held"

    monkeypatch.setattr(hub.Handler, "_write_chunk", gated_write_chunk)

    def full_read():
        return len(hub.Client().records())

    with ThreadPoolExecutor(max_workers=4) as pool:
        f_full_1 = pool.submit(full_read)
        f_full_2 = pool.submit(full_read)
        # Wait until BOTH full GET /records streams have emitted their first chunk and are held mid-stream.
        assert both_emitted_first_chunk.wait(timeout=5.0)
        assert not f_full_1.done() and not f_full_2.done()

        try:
            t0 = time.monotonic()
            health = hub.Client().health()
            summary = hub.Client().list_records(open_only=True)
            created = hub.Client().create({
                "type": "money", "title": "Concurrent write during stream",
                "agent": "Research pod · Writer", "created": store.iso(), "deadline": store.iso(),
                "status": "pending", "test": False,
                "versions": [{"n": 1, "card": dict(SAMPLES["money"]), "posted_at": store.iso()}],
                "thread_ts": None, "events": [], "outbox": [], "submit_key": "concurrent-b337",
            })
            rec, rev = hub.Client().read(created["id"])
            rec["thread_ts"] = "1797999999.000100"
            assert hub.Client().put(rec, rev=rev) is True
            small_dt = time.monotonic() - t0
            # Both full streams are still held mid-stream when all small reads and writes have completed.
            assert not f_full_1.done() and not f_full_2.done()
        finally:
            release_streams.set()

        assert f_full_1.result(timeout=10.0) >= 150
        assert f_full_2.result(timeout=10.0) >= 150

    assert health["record"] in (True, False)
    assert isinstance(summary, list)
    assert small_dt < 3.0, f"small reads + ordinary writes took {small_dt:.2f}s during overlapping full streams"


def test_history_of_every_card_streams_like_the_records(hubbox, monkeypatch):
    """A long history was built as one string: 42 MB of cards took about 200 MB, more than a 512 MB hub has left, and
    the client asks again after each restart."""
    records = [_unicode_card(i, pad=2000) for i in range(1, 5)]
    monkeypatch.setattr(store, "local_history", lambda *a: records)
    status, hdrs, raw = _raw_get(config.hub_url() + "/history?limit=5000", config.hub_token())
    assert status == 200
    assert (hdrs.get("Transfer-Encoding") or "").lower() == "chunked"
    assert json.loads(raw) == {"records": records}
    assert hub.Client().history(None, None, None, 5000, False) == records
