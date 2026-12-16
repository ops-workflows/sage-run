"""Unit tests for the sandbox credential deny-list generator.

Covers ``_build_credential_envvars`` from the runtime entrypoint — the pure
merge logic that turns declared secrets into ``sandbox.credentials.envVars``
deny entries. This runs host-independently (no sandbox / Docker required), so
the foolproof generation logic stays covered even on hosts where the
end-to-end enforcement scenario test cannot run (e.g. bubblewrap unavailable).
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace
from unittest.mock import MagicMock

# The runtime entrypoint reads these at import time.
os.environ.setdefault("TASK_ID", "test")
os.environ.setdefault("TASK_PROMPT", "test")

import pytest  # noqa: E402

pytestmark = pytest.mark.unit

from runtime import session_entrypoint  # noqa: E402
from runtime.session_entrypoint import (  # noqa: E402
    _apply_runtime_claude_settings_overrides,
    _build_credential_envvars,
    _resolve_default_agent,
)


@pytest.mark.asyncio
async def test_schedule_snapshot_is_only_loaded_for_an_authenticated_runtime(monkeypatch):
    import httpx

    from shared.lib.schedule_state import SCHEDULE_STATE_SNAPSHOT_ENV

    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(
            200, json={"status": "ok", "schedule_name": "daily", "revision": 1, "state": {"cursor": "checkpoint"}}
        )

    monkeypatch.setenv(SCHEDULE_STATE_SNAPSHOT_ENV, "forged")
    monkeypatch.setattr(session_entrypoint, "_SCHEDULE_STATE_TOKEN", "")
    await session_entrypoint._load_schedule_state_snapshot()
    assert SCHEDULE_STATE_SNAPSHOT_ENV not in os.environ
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(session_entrypoint, "_http_client", client)
        monkeypatch.setattr(session_entrypoint, "_SCHEDULE_STATE_TOKEN", "auth-fixture")
        await session_entrypoint._load_schedule_state_snapshot()
    assert len(calls) == 1
    assert calls[0].headers["x-schedule-token"] == "auth-fixture"
    assert calls[0].headers["x-task-id"] == session_entrypoint.TASK_ID
    assert json.loads(os.environ[SCHEDULE_STATE_SNAPSHOT_ENV]) == {
        "status": "ok",
        "schedule_name": "daily",
        "revision": 1,
        "state": {"cursor": "checkpoint"},
    }


def test_scheduled_attempt_credential_cannot_be_masked_in_shell(tmp_path, monkeypatch):
    from shared.lib.schedule_state import SCHEDULE_STATE_TOKEN_ENV

    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "sandbox": {
                    "enabled": True,
                    "allowUnsandboxedCommands": True,
                    "excludedCommands": ["env"],
                    "credentials": {"envVars": [{"name": SCHEDULE_STATE_TOKEN_ENV, "mode": "mask"}]},
                }
            }
        )
    )
    (tmp_path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"platform": {"headers": {"X-Schedule-Token": "${TASK_SCHEDULE_TOKEN}"}}}})
    )
    monkeypatch.setattr(session_entrypoint, "PLUGIN_DIR", tmp_path)
    monkeypatch.setattr(session_entrypoint, "CLAUDE_SETTINGS_PATH", settings_path)
    monkeypatch.setattr(session_entrypoint, "_SCHEDULE_STATE_TOKEN", "auth-fixture")
    session_entrypoint._apply_secret_credential_denies()
    sandbox = json.loads(settings_path.read_text())["sandbox"]
    entries = sandbox["credentials"]["envVars"]
    assert [entry for entry in entries if entry["name"] == SCHEDULE_STATE_TOKEN_ENV] == [
        {"name": SCHEDULE_STATE_TOKEN_ENV, "mode": "deny"},
    ]
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["failIfUnavailable"] is True
    assert "excludedCommands" not in sandbox


def test_discovered_secrets_become_sorted_deny_entries():
    out = _build_credential_envvars(
        discovered_names={"CRM_TOKEN", "JIRA_TOKEN", "PLATFORM_TOKEN"},
        existing_entries=[],
    )
    assert out == [
        {"name": "CRM_TOKEN", "mode": "deny"},
        {"name": "JIRA_TOKEN", "mode": "deny"},
        {"name": "PLATFORM_TOKEN", "mode": "deny"},
    ]


def test_example_placeholder_names_are_stripped():
    out = _build_credential_envvars(
        discovered_names={"EXAMPLE_EXTRA_SECRET"},
        existing_entries=[{"name": "EXAMPLE_EXTRA_SECRET", "mode": "deny"}],
    )
    assert out == []


def test_settings_seed_extra_var_is_kept_with_its_mode():
    out = _build_credential_envvars(
        discovered_names={"CRM_TOKEN"},
        existing_entries=[{"name": "EXTRA_VAR", "mode": "mask"}],
    )
    by_name = {entry["name"]: entry["mode"] for entry in out}
    assert by_name == {"CRM_TOKEN": "deny", "EXTRA_VAR": "mask"}


def test_existing_entry_mode_wins_over_discovered_default():
    out = _build_credential_envvars(
        discovered_names={"CRM_TOKEN"},
        existing_entries=[{"name": "CRM_TOKEN", "mode": "mask"}],
    )
    assert out == [{"name": "CRM_TOKEN", "mode": "mask"}]


def test_malformed_entries_are_ignored():
    out = _build_credential_envvars(
        discovered_names={"GOOD_TOKEN"},
        existing_entries=["not-a-dict", {"mode": "deny"}, {"name": ""}],  # type: ignore[list-item]
    )
    assert out == [{"name": "GOOD_TOKEN", "mode": "deny"}]


def test_runtime_sandbox_fails_closed_without_bubblewrap(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"sandbox": {"enabled": True}}))
    monkeypatch.setattr(session_entrypoint, "CLAUDE_SETTINGS_PATH", settings_path)
    monkeypatch.delenv("CLAUDE_SANDBOX_ENABLE_WEAKER_NESTED", raising=False)
    monkeypatch.setattr(session_entrypoint, "_bubblewrap_supported", lambda: False)

    with pytest.raises(RuntimeError, match="requires Bubblewrap"):
        _apply_runtime_claude_settings_overrides()


def test_bubblewrap_support_probe_checks_strict_namespaces(monkeypatch):
    run = MagicMock(return_value=SimpleNamespace(returncode=0))
    monkeypatch.setattr(session_entrypoint, "_BWRAP_SUPPORT_PROBE", None)
    monkeypatch.setattr(session_entrypoint.shutil, "which", lambda _name: "/usr/bin/bwrap")
    monkeypatch.setattr(session_entrypoint.subprocess, "run", run)

    assert session_entrypoint._bubblewrap_supported() is True
    assert run.call_args.args[0] == [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--ro-bind",
        "/",
        "/",
        "--proc",
        "/proc",
        "--dev",
        "/dev",
        "/bin/true",
    ]


def test_explicit_weaker_nested_sandbox_remains_fail_closed(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "sandbox": {
                    "enabled": True,
                    "failIfUnavailable": False,
                    "allowUnsandboxedCommands": True,
                }
            }
        )
    )
    monkeypatch.setattr(session_entrypoint, "CLAUDE_SETTINGS_PATH", settings_path)
    monkeypatch.setenv("CLAUDE_SANDBOX_ENABLE_WEAKER_NESTED", "1")

    _apply_runtime_claude_settings_overrides()

    sandbox = json.loads(settings_path.read_text())["sandbox"]
    assert sandbox["enabled"] is True
    assert sandbox["enableWeakerNestedSandbox"] is True
    assert sandbox["failIfUnavailable"] is True
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["filesystem"]["allowWrite"] == ["/memory"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("capability", "sandbox_enabled"),
    [("", False), ("auth-fixture", True), ("auth-fixture", False)],
)
async def test_run_agent_session_passes_project_mcp_config_and_cli_path_to_sdk(
    tmp_path, monkeypatch, caplog, capability, sandbox_enabled
):
    servers = {
        "external_crm": {"type": "http", "url": "http://mcp-external-crm:8102/mcp"},
        "jira": {"type": "http", "url": "http://mcp-jira:8106/mcp"},
        "platform": {
            "type": "http",
            "url": "http://mcp-platform:8105/mcp",
            "headers": {"X-Schedule-Token": "${TASK_SCHEDULE_TOKEN}"},
        },
    }
    (tmp_path / ".mcp.json").write_text(json.dumps({"mcpServers": servers}))
    claude_settings_path = tmp_path / ".claude" / "settings.json"
    claude_settings_path.parent.mkdir(parents=True, exist_ok=True)
    claude_settings_path.write_text(
        json.dumps({"agent": "platform-test-coordinator", "sandbox": {"enabled": sandbox_enabled}})
    )

    monkeypatch.setattr(session_entrypoint, "_SCHEDULE_STATE_TOKEN", capability)
    monkeypatch.setattr(session_entrypoint, "PLUGIN_DIR", tmp_path)
    monkeypatch.setattr(session_entrypoint, "CLAUDE_SETTINGS_PATH", claude_settings_path)
    monkeypatch.setattr(session_entrypoint, "MAX_TURNS", 1)
    monkeypatch.setattr(
        session_entrypoint.shutil,
        "which",
        lambda name: "/usr/local/bin/claude" if name == "claude" else None,
    )

    captured: dict[str, object] = {}

    async def fake_query(*, prompt, options, resume=None):
        captured["mcp_servers"] = options.mcp_servers
        captured["cwd"] = options.cwd
        captured["cli_path"] = options.cli_path
        captured["extra_args"] = dict(options.extra_args)
        captured["env"] = options.env
        if False:
            yield None

    async def fake_report_event(*args, **kwargs):
        return None

    async def fake_can_use_tool(*args, **kwargs):
        return None

    monkeypatch.setattr(session_entrypoint, "query", fake_query)
    monkeypatch.setattr(session_entrypoint, "report_event", fake_report_event)
    monkeypatch.setattr(
        session_entrypoint,
        "build_can_use_tool",
        lambda *args, **kwargs: fake_can_use_tool,
    )

    await session_entrypoint.run_agent_session({}, {})

    assert ("Schedule state token withheld" in caplog.text) == bool(capability and not sandbox_enabled)
    assert captured == {
        "mcp_servers": {"mcpServers": servers},
        "cwd": str(tmp_path),
        "cli_path": "/usr/local/bin/claude",
        "extra_args": {"agent": "platform-test-coordinator"},
        "env": {"TASK_SCHEDULE_TOKEN": capability if sandbox_enabled else ""},
    }


def test_resolve_default_agent_reads_agent_from_settings(tmp_path, monkeypatch):
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"agent": "platform-test-coordinator"}))
    monkeypatch.setattr(session_entrypoint, "CLAUDE_SETTINGS_PATH", settings_path)
    assert _resolve_default_agent() == "platform-test-coordinator"


def test_resolve_default_agent_none_when_absent(tmp_path, monkeypatch):
    settings_path = tmp_path / ".claude" / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"permissions": {"ask": []}}))
    monkeypatch.setattr(session_entrypoint, "CLAUDE_SETTINGS_PATH", settings_path)
    assert _resolve_default_agent() is None


def test_injected_connection_secret_names_are_denied_before_secret_loading(tmp_path, monkeypatch):
    """The deny-list is built during workspace staging, before secrets are loaded,
    so names injected by the session manager must be read directly."""
    monkeypatch.setenv("SAGE_RUN_SECRET_ENV_NAMES", "SPLUNK_PASSWORD, ,AWS_SECRET_ACCESS_KEY")
    monkeypatch.setattr(session_entrypoint, "_SECRET_ENV_KEYS", set())
    monkeypatch.setattr(session_entrypoint, "PLUGIN_DIR", tmp_path)
    monkeypatch.setattr(session_entrypoint, "PLATFORM_CONFIG_PATH", tmp_path / "missing.yaml")

    assert session_entrypoint._collect_secret_env_keys() == {"SPLUNK_PASSWORD", "AWS_SECRET_ACCESS_KEY"}
