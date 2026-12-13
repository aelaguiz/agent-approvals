import importlib
import json

import pytest

TEST_CONFIG = {
    "channel": "CTEST", "approver": "UAPPROVER", "approver_name": "Sam",
    "bot_token_file": "/nonexistent", "app_token_file": "/nonexistent", "timezone": "UTC",
    "default_herdr_session": "default",
}


@pytest.fixture(autouse=True)
def tmp_home(tmp_path, monkeypatch):
    """Every test gets its own record store and a made-up config."""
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
    for var in ("APPROVALS_HUB_PORT", "PORT", "APPROVALS_RECORD_TOKEN", "POD_DASHBOARD_HUB_TOKEN", "SLACK_APP_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("APPROVALS_MACHINE", "testbox")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-made-up")
    from approvals import config
    importlib.reload(config)
    for mod in ("store", "cards", "pods", "core", "reach", "router", "listener", "hub"):
        importlib.reload(importlib.import_module(f"approvals.{mod}"))
    from approvals import router, slackapi
    from slack_sdk import WebClient
    def no_real_slack(*args, **kwargs):
        raise AssertionError("a test tried to connect to Slack")
    monkeypatch.setattr(WebClient, "api_call", no_real_slack)
    monkeypatch.setattr(slackapi, "POST_AS", None)

    def no_real_herdr(cmd, **kw):
        raise AssertionError(f"a test tried to start a real Herdr server: {cmd}")
    monkeypatch.setattr(router, "_start", no_real_herdr)
    # Default-bypass the local primitive_check + read gate for unrelated CLI submit fixtures;
    # test_run4898_submit_primitive_gate.py tests _enforce_submit_prep_gate directly.
    from approvals import cli
    monkeypatch.setattr(cli, "_enforce_submit_prep_gate", lambda card, a: None)
    return tmp_path
