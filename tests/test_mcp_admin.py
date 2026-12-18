"""MCP list, get, and config edits."""

import sys
from pathlib import Path
from types import SimpleNamespace

from helpers import _FAKE_MCP

from harnh3x import config
from harnh3x.cli import prompt_mcp_server
from harnh3x.mcp.admin import (
    McpDraft,
    add_server,
    delete_server,
    disable_server,
    enable_server,
    get_text,
    list_text,
)
from harnh3x.skills import SkillRegistry


def _session(registry):
    synced = []
    session = SimpleNamespace(
        skills=registry,
        sync_prompt=lambda: synced.append(True),
    )
    return session, synced


def _use_config(monkeypatch, path, text, servers=()):
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("HARNH3X_CONFIG", str(path))
    monkeypatch.setattr(config, "MCP_SERVERS", servers)
    return path


def test_add_disable_enable_and_delete_keep_comments(monkeypatch, tmp_path):
    path = _use_config(
        monkeypatch,
        tmp_path / "harnh3x.yaml",
        "# keep this comment\nmodel: from-file\n",
    )
    registry = SkillRegistry()
    session, synced = _session(registry)
    draft = McpDraft(
        name="caido",
        command=sys.executable,
        args=(_FAKE_MCP,),
        description="Widgets.",
    )
    try:
        added = add_server(session, draft)
        assert not added.error
        assert added.text.startswith("Added caido with ")
        text = path.read_text(encoding="utf-8")
        assert "# keep this comment" in text
        assert "from-file" in text
        assert "Widgets." in text
        assert config.MCP_SERVERS[0].name == "caido"
        assert config.MCP_SERVERS[0].enabled is True
        assert "- caido:" in registry.get_menu()
        assert synced == [True]
        shown = get_text(registry, "caido")
        assert "Widgets." in shown
        assert "List requests" in shown
        assert "caido_send_request" in shown
        assert "Send" in shown
        assert "status: " in shown
        assert "tools:" in shown

        before = path.read_text(encoding="utf-8")
        duplicate = add_server(session, draft)
        assert duplicate.error
        assert "already configured" in duplicate.text
        assert path.read_text(encoding="utf-8") == before

        registry.load_skill("caido")
        disabled = disable_server(session, "caido")
        assert disabled.text == "Disabled caido."
        assert not disabled.error
        assert config.MCP_SERVERS[0].enabled is False
        assert "enabled: false" in path.read_text(encoding="utf-8")
        assert "caido" not in registry.loaded_names()
        assert registry.skill_tools("caido") is None
        assert "disabled" in list_text(registry)

        enabled = enable_server(session, "caido")
        assert not enabled.error
        assert enabled.text.startswith("Enabled caido with ")
        assert config.MCP_SERVERS[0].enabled is True
        assert "enabled:" not in path.read_text(encoding="utf-8")
        assert "- caido:" in registry.get_menu()

        deleted = delete_server(session, "caido")
        assert deleted.text == "Deleted caido."
        saved = path.read_text(encoding="utf-8")
        assert "caido:" not in saved
        assert "# keep this comment" in saved
        assert "from-file" in saved
        assert config.MCP_SERVERS == ()
        assert "- caido:" not in registry.get_menu()
    finally:
        registry.close()


def test_get_hides_env_and_header_secrets(monkeypatch):
    text = (
        "mcp:\n"
        "  caido:\n"
        "    command: /bin/false\n"
        "    env:\n"
        "      TOKEN: sekret\n"
        "    description: Proxy.\n"
        "    instructions: Stay in scope.\n"
        "    include: [caido_list_requests]\n"
        "    enabled: false\n"
        "  sentry:\n"
        "    url: https://mcp.sentry.dev/mcp\n"
        "    headers:\n"
        "      Authorization: Bearer sekret-header\n"
        "    enabled: false\n"
    )
    _values, servers, _providers = config.parse_config(text, Path("demo.yaml"))
    monkeypatch.setattr(config, "MCP_SERVERS", servers)
    registry = SimpleNamespace(
        warnings=[],
        skill_tools=lambda _name: None,
        skill_tool_details=lambda _name: None,
    )
    shown = get_text(registry, "caido")
    assert "sekret" not in shown
    assert "TOKEN" not in shown
    assert "Proxy." in shown
    assert "Stay in scope." in shown
    assert "caido_list_requests" in shown
    assert "status: disabled" in shown
    assert "tools: unavailable" in shown
    sentry = get_text(registry, "sentry")
    assert "sekret-header" not in sentry
    assert "Authorization" not in sentry
    assert "https://mcp.sentry.dev/mcp" in sentry
    listing = list_text(registry)
    assert "caido" in listing
    assert "disabled" in listing
    assert "sekret" not in listing


def test_missing_config_file_is_not_created(monkeypatch, tmp_path):
    path = tmp_path / "missing.yaml"
    monkeypatch.setenv("HARNH3X_CONFIG", str(path))
    monkeypatch.setattr(config, "MCP_SERVERS", ())
    registry = SkillRegistry()
    session, _synced = _session(registry)
    try:
        result = add_server(session, McpDraft(name="widgets", command="echo"))
    finally:
        registry.close()
    assert result.error
    assert "not found" in result.text
    assert not path.exists()


def test_empty_config_override_is_refused(monkeypatch):
    monkeypatch.setenv("HARNH3X_CONFIG", "")
    monkeypatch.setattr(
        config, "MCP_SERVERS", (config.McpServer(name="caido", command="x"),)
    )
    session, _synced = _session(SimpleNamespace(detach=lambda _name: None))
    result = disable_server(session, "caido")
    assert result.error
    assert result.text == "No config file is set."


def test_add_rejects_a_built_in_name_and_a_bad_url(monkeypatch, tmp_path):
    path = _use_config(
        monkeypatch,
        tmp_path / "harnh3x.yaml",
        "# keep this comment\nmodel: from-file\n",
    )
    registry = SkillRegistry()
    session, _synced = _session(registry)
    try:
        before = path.read_text(encoding="utf-8")
        taken = add_server(session, McpDraft(name="file-ops", command="echo"))
        assert taken.error
        assert "existing skill" in taken.text
        remote = add_server(
            session, McpDraft(name="remote", url="ftp://example.com/mcp")
        )
        assert remote.error
        assert "http or https" in remote.text
        assert path.read_text(encoding="utf-8") == before
    finally:
        registry.close()


def test_unreachable_url_stays_in_the_file(monkeypatch, tmp_path):
    path = _use_config(
        monkeypatch,
        tmp_path / "harnh3x.yaml",
        "# keep this comment\nmodel: from-file\n",
    )
    registry = SkillRegistry()
    session, _synced = _session(registry)
    try:
        result = add_server(
            session, McpDraft(name="remote", url="http://127.0.0.1:1/mcp")
        )
        assert result.error
        assert "unavailable" in result.text
        saved = path.read_text(encoding="utf-8")
        assert "# keep this comment" in saved
        assert "remote:" in saved
        assert "http://127.0.0.1:1/mcp" in saved
        assert "unavailable" in list_text(registry)
        assert config.MCP_SERVERS[0].name == "remote"
    finally:
        registry.close()


def test_prompt_retries_invalid_fields(monkeypatch):
    monkeypatch.setattr(config, "MCP_SERVERS", ())
    answers = iter(
        [
            "Bad",
            "file-ops",
            "widgets",
            "socket",
            "stdio",
            "",
            'echo "hello world"',
            "Widgets.",
        ]
    )
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    registry = SkillRegistry()
    try:
        draft = prompt_mcp_server(registry)
    finally:
        registry.close()
    assert draft == McpDraft(
        name="widgets",
        command="echo",
        args=("hello world",),
        description="Widgets.",
    )


def test_prompt_cancels_on_a_blank_name(monkeypatch):
    monkeypatch.setattr(config, "MCP_SERVERS", ())
    monkeypatch.setattr("builtins.input", lambda _prompt="": "")
    registry = SkillRegistry()
    try:
        assert prompt_mcp_server(registry) is None
    finally:
        registry.close()


def test_prompt_retries_a_bad_url(monkeypatch):
    monkeypatch.setattr(config, "MCP_SERVERS", ())
    answers = iter(
        ["remote", "url", "ftp://example.com/mcp", "https://example.com/mcp", ""]
    )
    monkeypatch.setattr("builtins.input", lambda _prompt="": next(answers))
    registry = SkillRegistry()
    try:
        draft = prompt_mcp_server(registry)
    finally:
        registry.close()
    assert draft == McpDraft(name="remote", url="https://example.com/mcp")
