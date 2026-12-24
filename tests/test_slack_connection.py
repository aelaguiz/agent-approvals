"""The hub's Slack connection keeps working after a TLS write fails on the thread that reads it.

localhost.pem is a self-signed certificate and key for 127.0.0.1, made for these tests only.
"""
import queue
import socket
import ssl
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from slack_sdk import WebClient

from approvals import listener

PEM = str(Path(__file__).with_name("localhost.pem"))


def test_quiet_counts_from_the_session_or_its_latest_pong():
    listener_instance = listener.Listener.__new__(listener.Listener)
    client = SimpleNamespace(current_session=SimpleNamespace(last_ping_pong_time=None))

    assert listener_instance.quiet(client, now=1000.0) == 0
    assert listener_instance.quiet(client, now=1061.0) == 61
    assert listener_instance.quiet(client, now=1061.0) > listener.QUIET
    client.current_session.last_ping_pong_time = 1058.0
    assert listener_instance.quiet(client, now=1061.0) == 3
    client.current_session = SimpleNamespace(last_ping_pong_time=None)
    assert listener_instance.quiet(client, now=1061.0) == 0
    assert listener_instance.quiet(client, now=1100.0) == 39


def test_unheard_counts_until_slack_greets_the_current_connection():
    listener_instance = listener.Listener.__new__(listener.Listener)
    first = SimpleNamespace(last_ping_pong_time=None)
    client = SimpleNamespace(current_session=first)

    listener_instance.quiet(client, now=1000.0)
    assert listener_instance.unheard(client, now=1031.0) == 31 > listener.HELLO
    listener_instance._hello = first                     # Slack's hello arrived on this connection
    assert listener_instance.unheard(client, now=1031.0) == 0
    client.current_session = SimpleNamespace(last_ping_pong_time=None)   # a reconnect: a new one, not greeted yet
    listener_instance.quiet(client, now=1040.0)
    assert listener_instance.unheard(client, now=1050.0) == 10


def tls_server(plan):
    """A loopback TLS server. Each connection takes the next word from `plan`: "close" ends it right after the
    handshake; "hello" sends b"hello" a moment later, so the client's read has to wait for it."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(PEM)
    srv = socket.create_server(("127.0.0.1", 0))

    def later(conn):
        time.sleep(0.1)
        conn.sendall(b"hello")
        time.sleep(1)
        conn.close()

    def serve():
        while True:
            conn = ctx.wrap_socket(srv.accept()[0], server_side=True)
            if plan.get() == "close":
                conn.close()
            else:
                threading.Thread(target=later, args=(conn,), daemon=True).start()
    threading.Thread(target=serve, daemon=True).start()
    return srv.getsockname()[1]


def test_a_read_after_a_failed_write_on_the_same_thread_gets_its_data():
    plan = queue.Queue()
    port = tls_server(plan)
    ctx = ssl.create_default_context(cafile=PEM)

    def connect():
        return ctx.wrap_socket(socket.create_connection(("127.0.0.1", port), 3), server_hostname="localhost")

    # Like Slack's client: connections are opened on one thread and read and written on another.
    jobs, results = queue.Queue(), queue.Queue()

    def reader():
        while True:
            job = jobs.get()
            try:
                results.put(job())
            except Exception as e:
                results.put(e)
    threading.Thread(target=reader, daemon=True).start()

    plan.put("close")
    dead = connect()

    def write_until_it_fails():
        for _ in range(100):
            dead.send(b"x")
            time.sleep(0.01)
    jobs.put(write_until_it_fails)
    assert isinstance(results.get(timeout=5), OSError)

    plan.put("hello")
    fresh = connect()

    def read():
        listener.clear_tls_errors()
        return fresh.recv(16)
    jobs.put(read)
    assert results.get(timeout=5) == b"hello"


def test_slacks_client_reads_each_connection_through_the_clearing_step(monkeypatch):
    cleared = threading.Event()
    monkeypatch.setattr(listener, "clear_tls_errors", cleared.set)
    sm = listener.SlackConnection(app_token="xapp-made-up", web_client=WebClient())
    try:
        assert cleared.wait(2)
    finally:
        sm.message_processor.event.set()
        sm.message_queue.put(None)      # wakes the message thread so close() doesn't wait out its 1 s poll
        sm.close()


def test_two_forced_reconnects_at_once_leave_only_the_current_connection_open(monkeypatch):
    opened, connecting = [], threading.Event()

    class Connection:
        """Opening takes a moment, so the second reconnect arrives during the first."""
        last_ping_pong_time = None

        def __init__(self, **kwargs):
            self.session_id, self.open = str(len(opened)), False
            opened.append(self)

        def connect(self):
            connecting.set()
            time.sleep(0.3)
            self.open = True

        def is_active(self):
            return self.open

        def check_state(self):
            pass

        def run_until_completion(self, state):
            while not state.terminated:
                time.sleep(0.01)

        def close(self):
            self.open = False
        disconnect = close

    monkeypatch.setattr("slack_sdk.socket_mode.builtin.client.Connection", Connection)
    sm = listener.SlackConnection(app_token="xapp-made-up", web_client=WebClient())
    monkeypatch.setattr(sm, "issue_new_wss_url", lambda: "wss://made-up")
    lock = threading.Lock()         # Slack's client gives up on its lock after 5 s; here at once
    sm.connect_operation_lock = SimpleNamespace(acquire=lambda **_: lock.acquire(blocking=False), release=lock.release)
    try:
        sm.connect()
        connecting.clear()
        both = [threading.Thread(target=sm.connect_to_new_endpoint, kwargs={"force": True}) for _ in range(2)]
        both[0].start()
        assert connecting.wait(2)
        both[1].start()
        for t in both:
            t.join(5)
        assert [c for c in opened if c.open] == [sm.current_session]
    finally:
        sm.message_queue.put(None)
        sm.close()
