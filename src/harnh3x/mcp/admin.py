"""List MCP servers and change the config file while the session is running.

Edits use a round-trip YAML load so comments in the config file stay put.
The running registry is updated after a successful write.
"""

from __future__ import annotations

import os
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from io import StringIO
from pathlib import Path

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.error import YAMLError

from harnh3x import config
from harnh3x.config import _SERVER_NAME, McpServer, config_location, parse_config

_RESERVED = {"load_skill", "unload_skill"}


@dataclass(frozen=True)
class McpDraft:
    """A server collected from the add prompts, before it is written."""

    name: str
    command: str = ""
    args: tuple[str, ...] = ()
    url: str = ""
    description: str = ""


@dataclass(frozen=True)
class McpResult:
    text: str
    error: bool = False


def split_command(line: str) -> tuple[str, tuple[str, ...]] | str:
    """Split a command line into the program and its arguments.

    A string result is an error message.
    """
    try:
        parts = shlex.split(line, posix=True)
    except ValueError as exc:
        return f"Command: {exc}"
    if not parts or not parts[0].strip():
        return "Command is required."
    return parts[0], tuple(parts[1:])


def name_error(registry: object, name: str) -> str | None:
    """Why this server name cannot be added, or None when it can."""
    if not isinstance(name, str) or _SERVER_NAME.fullmatch(name) is None:
        shown = name if isinstance(name, str) else ""
        return f"mcp.{shown}: invalid server name"
    if _configured(name) is not None:
        return f"MCP server '{name}' is already configured."
    if name in _RESERVED or _known_skill(registry, name):
        return f"MCP server '{name}' matches an existing skill."
    return None


def url_error(url: str) -> str | None:
    """Why this URL cannot be saved, or None when the parser accepts it."""
    text = yaml.safe_dump({"mcp": {"probe": {"url": url}}}, sort_keys=False)
    try:
        parse_config(text, Path("config"))
    except SystemExit as exc:
        return _trim(exc)
    return None


def prepare_server(
    registry: object, draft: McpDraft
) -> tuple[McpServer | None, str | None]:
    """Parse one draft the same way startup parses the config file."""
    error = name_error(registry, draft.name)
    if error:
        return None, error
    try:
        _values, servers, _providers = parse_config(_snippet(draft), Path("config"))
    except SystemExit as exc:
        return None, _trim(exc)
    return servers[0], None


def list_text(registry: object) -> str:
    """One row per configured server: name, tool count, and status."""
    servers = tuple(config.MCP_SERVERS)
    if not servers:
        return "No MCP servers are configured."
    width = max(len(server.name) for server in servers)
    return "\n".join(
        f"{server.name:<{width}}  {_status(registry, server)}" for server in servers
    )


def get_text(registry: object, name: str) -> str:
    """One server's command or URL, description, and tools.

    Env values and header values are left out.
    """
    server = _configured(name)
    if server is None:
        return f"No MCP server '{name}'."
    lines = [server.name, f"status: {_status(registry, server)}"]
    if server.url:
        lines.append(f"url: {server.url}")
        lines.append(f"transport: {server.transport}")
    else:
        lines.append(f"command: {_command_line(server)}")
    _text_field(lines, "description", _description(registry, server))
    _text_field(lines, "instructions", server.instructions)
    if server.include is not None:
        lines.append(f"include: {', '.join(server.include)}")
    if server.exclude:
        lines.append(f"exclude: {', '.join(server.exclude)}")
    details = _details(registry, server.name)
    if details is None:
        lines.append("tools: unavailable")
    else:
        lines.append("tools:")
        if not details:
            lines.append("  none")
        else:
            width = max(len(tool_name) for tool_name, _desc in details)
            for tool_name, description in details:
                if description:
                    lines.append(f"  {tool_name:<{width}}  {description}")
                else:
                    lines.append(f"  {tool_name}")
    return "\n".join(lines)


def add_server(session: object, draft: McpDraft) -> McpResult:
    """Write one server and connect it. A failed handshake keeps the entry."""
    prepared, error = prepare_server(_skills(session), draft)
    if error or prepared is None:
        return McpResult(error or "Command is required.", error=True)
    failure = _edit(lambda data, path: _insert(data, path, draft))
    if failure:
        return McpResult(failure, error=True)
    stored = _configured(draft.name)
    if stored is None:
        return McpResult(
            f"Added {draft.name}, but it is not in the config.", error=True
        )
    problem = _skills(session).attach(stored)
    _sync(session)
    if problem:
        return McpResult(
            f"Added {draft.name}, but it is unavailable: {problem}.", error=True
        )
    return McpResult(
        f"Added {draft.name} with {_tool_count(_skills(session), draft.name)}."
    )


def disable_server(session: object, name: str) -> McpResult:
    """Write `enabled: false` and drop the live skill."""
    server = _configured(name)
    if server is None:
        return McpResult(f"No MCP server '{name}'.", error=True)
    if not server.enabled:
        return McpResult(f"{name} is already disabled.", error=True)
    failure = _edit(lambda data, path: _set_enabled(data, path, name, False))
    if failure:
        return McpResult(failure, error=True)
    _skills(session).detach(name)
    _sync(session)
    return McpResult(f"Disabled {name}.")


def enable_server(session: object, name: str) -> McpResult:
    """Remove `enabled: false` and connect the server."""
    server = _configured(name)
    if server is None:
        return McpResult(f"No MCP server '{name}'.", error=True)
    if server.enabled:
        return McpResult(f"{name} is not disabled.", error=True)
    failure = _edit(lambda data, path: _set_enabled(data, path, name, None))
    if failure:
        return McpResult(failure, error=True)
    stored = _configured(name)
    if stored is None:
        return McpResult(f"Enabled {name}, but it is not in the config.", error=True)
    problem = _skills(session).attach(stored)
    _sync(session)
    if problem:
        return McpResult(
            f"Enabled {name}, but it is unavailable: {problem}.", error=True
        )
    return McpResult(f"Enabled {name} with {_tool_count(_skills(session), name)}.")


def delete_server(session: object, name: str) -> McpResult:
    """Remove one server from the config and drop its live skill."""
    if _configured(name) is None:
        return McpResult(f"No MCP server '{name}'.", error=True)
    failure = _edit(lambda data, path: _remove(data, path, name))
    if failure:
        return McpResult(failure, error=True)
    _skills(session).detach(name)
    _sync(session)
    return McpResult(f"Deleted {name}.")


def _snippet(draft: McpDraft) -> str:
    block: dict[str, object] = {}
    if draft.command:
        block["command"] = draft.command
        if draft.args:
            block["args"] = list(draft.args)
    if draft.url:
        block["url"] = draft.url
    if draft.description:
        block["description"] = draft.description
    return yaml.safe_dump({"mcp": {draft.name: block}}, sort_keys=False)


def _trim(exc: BaseException) -> str:
    text = str(exc)
    prefix = "config: "
    if text.startswith(prefix):
        return text[len(prefix) :]
    return text


def _configured(name: str) -> McpServer | None:
    for server in config.MCP_SERVERS:
        if server.name == name:
            return server
    return None


def _known_skill(registry: object, name: str) -> bool:
    overview = getattr(registry, "overview", None)
    if not callable(overview):
        return False
    return any(item[0] == name for item in overview())


def _skills(session: object):
    return session.skills


def _sync(session: object) -> None:
    sync = getattr(session, "sync_prompt", None)
    if callable(sync):
        sync()


def _warnings(registry: object) -> dict[str, str]:
    found = getattr(registry, "warnings", ()) or ()
    return {name: reason for name, reason in found}


def _status(registry: object, server: McpServer) -> str:
    if not server.enabled:
        return "disabled"
    tools = registry.skill_tools(server.name)
    if tools is None:
        reason = _warnings(registry).get(server.name, "unavailable")
        return f"unavailable: {reason}"
    count = len(tools)
    return "1 tool" if count == 1 else f"{count} tools"


def _tool_count(registry: object, name: str) -> str:
    count = len(registry.skill_tools(name) or ())
    noun = "tool" if count == 1 else "tools"
    return f"{count} {noun}"


def _details(registry: object, name: str):
    details = getattr(registry, "skill_tool_details", None)
    if not callable(details):
        return None
    return details(name)


def _description(registry: object, server: McpServer) -> str:
    if server.description:
        return server.description
    summary = getattr(registry, "skill_description", None)
    if callable(summary):
        text = summary(server.name)
        if isinstance(text, str):
            return text
    return ""


def _command_line(server: McpServer) -> str:
    return " ".join(shlex.quote(part) for part in (server.command, *server.args))


def _text_field(lines: list[str], label: str, value: str) -> None:
    text = value.strip()
    if not text:
        return
    parts = text.splitlines()
    if len(parts) == 1:
        lines.append(f"{label}: {parts[0]}")
        return
    lines.append(f"{label}:")
    lines.extend(f"  {part}" for part in parts)


def _config_path() -> tuple[Path | None, str | None]:
    path, _explicit = config_location()
    if path is None:
        return None, "No config file is set."
    if not path.is_file():
        return None, f"Config file not found: {path}"
    return path, None


def _edit(change: Callable[[dict, Path], str | None]) -> str | None:
    """Apply one change and replace the config file when the result still parses."""
    path, error = _config_path()
    if error is not None or path is None:
        return error
    loader = YAML()
    loader.preserve_quotes = True
    loader.width = 4096
    try:
        loaded = loader.load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        return f"{path}: {exc.strerror}"
    except YAMLError as exc:
        return f"{path}: {exc}"
    if loaded is None:
        loaded = CommentedMap()
    if not isinstance(loaded, dict):
        return f"{path}: expected a mapping"
    error = change(loaded, path)
    if error:
        return error
    buf = StringIO()
    loader.dump(loaded, buf)
    text = buf.getvalue()
    try:
        _values, servers, _providers = parse_config(text, path)
    except SystemExit as exc:
        return str(exc)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except OSError as exc:
        tmp.unlink(missing_ok=True)
        return f"{path}: {exc.strerror}"
    config.MCP_SERVERS = tuple(servers)
    return None


def _mapping(data: dict, path: Path) -> tuple[dict | None, str | None]:
    mcp = data.get("mcp")
    if not isinstance(mcp, dict):
        return None, f"{path}: mcp: expected a mapping"
    return mcp, None


def _block(data: dict, path: Path, name: str) -> tuple[dict | None, str | None]:
    mcp, error = _mapping(data, path)
    if error is not None or mcp is None:
        return None, error
    block = mcp.get(name)
    if not isinstance(block, dict):
        return None, f"No MCP server '{name}'."
    return block, None


def _insert(data: dict, path: Path, draft: McpDraft) -> str | None:
    mcp = data.get("mcp")
    if mcp is None:
        mcp = CommentedMap()
        data["mcp"] = mcp
    if not isinstance(mcp, dict):
        return f"{path}: mcp: expected a mapping"
    if draft.name in mcp:
        return f"MCP server '{draft.name}' is already configured."
    block = CommentedMap()
    if draft.url:
        block["url"] = draft.url
    else:
        block["command"] = draft.command
        if draft.args:
            block["args"] = list(draft.args)
    if draft.description:
        block["description"] = draft.description
    mcp[draft.name] = block
    return None


def _set_enabled(data: dict, path: Path, name: str, enabled: bool | None) -> str | None:
    block, error = _block(data, path, name)
    if error is not None or block is None:
        return error
    if enabled is None:
        if "enabled" in block:
            del block["enabled"]
        return None
    block["enabled"] = enabled
    return None


def _remove(data: dict, path: Path, name: str) -> str | None:
    mcp, error = _mapping(data, path)
    if error is not None or mcp is None:
        return error
    if name not in mcp:
        return f"No MCP server '{name}'."
    del mcp[name]
    return None
