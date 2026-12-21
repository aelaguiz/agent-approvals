import importlib
import ipaddress
import json
import socket
import subprocess
from types import SimpleNamespace

import pytest

TEST_CONFIG = {
    "channel": "CTEST", "approver": "UAPPROVER", "approver_name": "Sam",
    "bot_token_file": "/nonexistent", "app_token_file": "/nonexistent", "timezone": "UTC",
    "default_herdr_session": "default",
}


def restrict_network_to_loopback(monkeypatch):
    def check_host(host):
        if host == "localhost":
            return
        try:
            if ipaddress.ip_address(host).is_loopback:
                return
        except ValueError:
            pass
        raise AssertionError(f"an approvals test tried to connect outside loopback: {host}")

    getaddrinfo = socket.getaddrinfo

    def resolve(host, *args, **kwargs):
        check_host(host)
        return getaddrinfo(host, *args, **kwargs)

    def restrict_connect(connect):
        def local_connect(sock, address):
            if sock.family in (socket.AF_INET, socket.AF_INET6):
                check_host(address[0])
            return connect(sock, address)

        return local_connect

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    monkeypatch.setattr(socket.socket, "connect", restrict_connect(socket.socket.connect))
    monkeypatch.setattr(socket.socket, "connect_ex", restrict_connect(socket.socket.connect_ex))


@pytest.fixture(autouse=True)
def tmp_home(tmp_path, monkeypatch):
    """Every test gets its own record store and a made-up config."""
    restrict_network_to_loopback(monkeypatch)
    monkeypatch.chdir(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.json").write_text(json.dumps(TEST_CONFIG))
    monkeypatch.setenv("APPROVALS_HOME", str(home))
    monkeypatch.delenv("APPROVALS_TEST_APPROVER", raising=False)
    monkeypatch.delenv("APPROVALS_TEST", raising=False)
    monkeypatch.delenv("APPROVALS_FROM", raising=False)   # a pod member's own name would name every test's asker
    monkeypatch.delenv("POD_INTERACTIVE_OUTBOUND", raising=False)  # keep tests out of the launching chat
    monkeypatch.delenv("HERDR_PANE_ID", raising=False)    # nor ask the real ./pod which pod member's tab this is
    for var in (
        "APPROVALS_HUB_PORT", "PORT", "APPROVALS_RECORD_TOKEN", "SLACK_APP_TOKEN",
        "POD_DASHBOARD_URL", "POD_DASHBOARD_HUB_TOKEN", "POD_DASHBOARD_AGENT_TOKEN", "POD_DASHBOARD_AGENT_TOKEN_FILE",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("APPROVALS_MACHINE", "testbox")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-made-up")
    from approvals import config
    importlib.reload(config)
    for mod in ("store", "cards", "pods", "core", "reach", "router", "listener", "hub"):
        importlib.reload(importlib.import_module(f"approvals.{mod}"))
    from approvals import goal_guard, listener, router, slackapi
    from slack_sdk import WebClient
    # A synthetic card ID can also exist in live Pod Base. Tests of the
    # lookup stub the pd command and its output.
    monkeypatch.setattr(goal_guard, "shutil", SimpleNamespace(which=lambda _: None))
    def no_real_slack(*args, **kwargs):
        raise AssertionError("a test tried to connect to Slack")
    monkeypatch.setattr(WebClient, "api_call", no_real_slack)
    monkeypatch.setattr(slackapi, "POST_AS", None)
    # Most tests exercise card behavior synchronously with mocked Slack edits.
    # Concurrent redraw tests install real background scheduling explicitly.
    monkeypatch.setattr(listener.Listener, "start_redraw", lambda self, run: run())
    monkeypatch.setattr(slackapi, "redraw_update", lambda *a, **kw: slackapi.update(*a, **kw))

    def no_real_herdr(cmd, **kw):
        raise AssertionError(f"a test tried to start a real Herdr server: {cmd}")
    monkeypatch.setattr(router, "_start", no_real_herdr)
    # Default-bypass the local primitive_check + read gate for unrelated CLI submit fixtures;
    # test_run4898_submit_primitive_gate.py tests _enforce_submit_prep_gate directly.
    from approvals import cli
    monkeypatch.setattr(cli, "_enforce_submit_prep_gate", lambda card, a: None)
    # Tests that claim a signed seat supply fixture proof. Never ask the launching seat for its proof.
    real_run = subprocess.run

    def run(command, *args, **kwargs):
        if isinstance(command, list) and command[:2] == ["pd", "_approval-asker"]:
            return subprocess.CompletedProcess(command, 1, stdout="")
        return real_run(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    return tmp_path
