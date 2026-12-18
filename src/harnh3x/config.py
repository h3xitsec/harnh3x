import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from dotenv import load_dotenv

load_dotenv()

# Alternate models:
# hf.co/unsloth/gpt-oss-20b-GGUF:Q4_K_M
# gpt-oss:20b
# gemma4:12b-it-qat

MEMORY_FILE = "memory.md"
CUSTOM_SKILLS_DIR = "skills"
PLAN_FILE = "plan.md"
TRANSCRIPT_FILE = "transcript.json"
ANTHROPIC_API_URL = "https://api.anthropic.com"
ANTHROPIC_CONTEXT_LIMIT = 200_000
PROVIDER_TYPES = ("openai", "azure", "anthropic")
_PROVIDER_FIELDS = {"type", "api_url", "api_key", "models", "resource"}
_REMOVED_SETTINGS = (
    "openai_api_key",
    "openai_api_url",
    "anthropic_api_key",
    "provider",
)
_SERVER_NAME = re.compile(r"[a-z0-9][a-z0-9-]*\Z")
_SERVER_FIELDS = {
    "command",
    "args",
    "env",
    "timeout",
    "description",
    "instructions",
    "include",
    "exclude",
    "enabled",
    "url",
    "headers",
    "transport",
    "oauth",
}
_URL_FIELDS = {"headers", "transport", "oauth"}
_COMMAND_FIELDS = {"args", "env"}
_TRANSPORTS = ("http-first", "sse-first", "http-only", "sse-only")
_OAUTH_FIELDS = {"client_id", "client_secret", "scope", "redirect_port", "timeout"}
_HEADER_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_DEFAULT_MCP_TIMEOUT = 60
_DEFAULT_OAUTH_TIMEOUT = 180


@dataclass(frozen=True)
class OAuthSettings:
    """Browser sign-in for a remote MCP server. `enabled` is false for `oauth: false`."""

    client_id: str = ""
    client_secret: str = ""
    scope: str = ""
    redirect_port: int | None = None
    timeout: int = _DEFAULT_OAUTH_TIMEOUT
    enabled: bool = True


@dataclass(frozen=True)
class McpServer:
    name: str
    command: str = ""
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    timeout: int = _DEFAULT_MCP_TIMEOUT
    description: str = ""
    instructions: str = ""
    include: tuple[str, ...] | None = None
    exclude: tuple[str, ...] = ()
    url: str = ""
    headers: Mapping[str, str] = field(default_factory=dict)
    transport: str = "http-first"
    oauth: OAuthSettings = field(default_factory=OAuthSettings)
    enabled: bool = True


@dataclass(frozen=True)
class Provider:
    name: str
    kind: str
    api_url: str
    api_key: str
    models: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Providers:
    """The parsed providers block: usable entries and `(location, reason)` skips."""

    entries: tuple[Provider, ...] = ()
    warnings: tuple[tuple[str, str], ...] = ()


class _Setting:
    def __init__(self, attr: str, env: str, default: object, kind: type):
        self.attr = attr
        self.env = env
        self.default = default
        self.kind = kind


_SETTINGS = {
    "max_tokens": _Setting("MAX_TOKENS", "HARNH3X_MAX_TOKENS", 8192, int),
    "context_limit": _Setting("CONTEXT_LIMIT", "HARNH3X_CONTEXT_LIMIT", None, int),
    "model": _Setting("MODEL", "HARNH3X_MODEL", "qwen3.5-128k", str),
    "max_turns": _Setting("MAX_TURNS", "HARNH3X_MAX_TURNS", 45, int),
    "subagent_max_turns": _Setting(
        "SUBAGENT_MAX_TURNS", "HARNH3X_SUBAGENT_MAX_TURNS", 12, int
    ),
    "compact_at": _Setting("COMPACT_AT", "HARNH3X_COMPACT_AT", 0.5, float),
    "max_tool_result": _Setting(
        "MAX_TOOL_RESULT", "HARNH3X_MAX_TOOL_RESULT", 8_000, int
    ),
    "fetch_timeout": _Setting("FETCH_TIMEOUT", "HARNH3X_FETCH_TIMEOUT", 15, int),
    "fetch_max_bytes": _Setting(
        "FETCH_MAX_BYTES", "HARNH3X_FETCH_MAX_BYTES", 2_000_000, int
    ),
    "fetch_max_redirects": _Setting(
        "FETCH_MAX_REDIRECTS", "HARNH3X_FETCH_MAX_REDIRECTS", 5, int
    ),
    "search_max_results": _Setting(
        "SEARCH_MAX_RESULTS", "HARNH3X_SEARCH_MAX_RESULTS", 8, int
    ),
    "feed_max_items": _Setting("FEED_MAX_ITEMS", "HARNH3X_FEED_MAX_ITEMS", 20, int),
    "shell_timeout": _Setting("SHELL_TIMEOUT", "HARNH3X_SHELL_TIMEOUT", 30, int),
    "shell_max_timeout": _Setting(
        "SHELL_MAX_TIMEOUT", "HARNH3X_SHELL_MAX_TIMEOUT", 120, int
    ),
    "shell_max_output": _Setting(
        "SHELL_MAX_OUTPUT", "HARNH3X_SHELL_MAX_OUTPUT", 1_000_000, int
    ),
    "list_files_max": _Setting("LIST_FILES_MAX", "HARNH3X_LIST_FILES_MAX", 200, int),
    "search_files_max": _Setting(
        "SEARCH_FILES_MAX", "HARNH3X_SEARCH_FILES_MAX", 100, int
    ),
    "pdf_max_pages": _Setting("PDF_MAX_PAGES", "HARNH3X_PDF_MAX_PAGES", 20, int),
    "preview_rows": _Setting("PREVIEW_ROWS", "HARNH3X_PREVIEW_ROWS", 10, int),
    "wikipedia_lang": _Setting("WIKIPEDIA_LANG", "HARNH3X_WIKIPEDIA_LANG", "en", str),
    "base_dir": _Setting(
        "BASE_DIR",
        "HARNH3X_BASE_DIR",
        "~/.harnh3x",
        str,
    ),
}


def config_location(
    environ: Mapping[str, str] | None = None,
) -> tuple[Path | None, bool]:
    env = os.environ if environ is None else environ
    override = env.get("HARNH3X_CONFIG")
    if override is not None:
        if override == "":
            return None, False
        return Path(override).expanduser(), True
    xdg = env.get("XDG_CONFIG_HOME")
    root = Path(xdg).expanduser() if xdg else Path.home() / ".config"
    return root / "harnh3x" / "harnh3x.yaml", False


def parse_config(
    text: str,
    path: Path,
    environ: Mapping[str, str] | None = None,
) -> tuple[dict[str, object], tuple[McpServer, ...], Providers]:
    try:
        loaded = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SystemExit(f"{path}: {exc}") from None
    if loaded is None:
        loaded = {}
    if not isinstance(loaded, dict):
        raise SystemExit(f"{path}: expected a mapping")
    env = os.environ if environ is None else environ
    values: dict[str, object] = {}
    servers: list[McpServer] = []
    providers = Providers()
    for key, raw in loaded.items():
        if not isinstance(key, str):
            raise SystemExit(f"{path}: expected a string key")
        if key == "mcp":
            servers = _parse_mcp(raw, path, env)
            continue
        if key == "providers":
            providers = _parse_providers(raw, path)
            continue
        if key in _REMOVED_SETTINGS:
            raise SystemExit(
                f"{path}: {key} is no longer read. "
                "Declare providers under providers: (see harnh3x.yaml.example)."
            )
        if key not in _SETTINGS:
            raise SystemExit(f"{path}: unknown setting {key}")
        values[key] = raw
    return values, tuple(servers), providers


def resolve_settings(
    file_values: Mapping[str, object],
    environ: Mapping[str, str],
    path: Path,
) -> dict[str, object]:
    resolved: dict[str, object] = {}
    origins: dict[str, str] = {}
    for key, spec in _SETTINGS.items():
        env_raw = _present(environ.get(spec.env))
        if env_raw is not None:
            resolved[spec.attr] = _coerce(spec.kind, env_raw, spec.env)
            origins[spec.attr] = spec.env
            continue
        if key in file_values:
            origin = f"{path}: {key}"
            resolved[spec.attr] = _coerce(spec.kind, file_values[key], origin)
            origins[spec.attr] = origin
            continue
        resolved[spec.attr] = spec.default
    _validate_ranges(resolved, origins)
    return resolved


_POSITIVE_SETTINGS = (
    ("MAX_TOKENS", "max_tokens"),
    ("CONTEXT_LIMIT", "context_limit"),
    ("MAX_TURNS", "max_turns"),
    ("SUBAGENT_MAX_TURNS", "subagent_max_turns"),
    ("MAX_TOOL_RESULT", "max_tool_result"),
    ("FETCH_TIMEOUT", "fetch_timeout"),
    ("FETCH_MAX_BYTES", "fetch_max_bytes"),
    ("SEARCH_MAX_RESULTS", "search_max_results"),
    ("FEED_MAX_ITEMS", "feed_max_items"),
    ("SHELL_TIMEOUT", "shell_timeout"),
    ("SHELL_MAX_TIMEOUT", "shell_max_timeout"),
    ("SHELL_MAX_OUTPUT", "shell_max_output"),
    ("LIST_FILES_MAX", "list_files_max"),
    ("SEARCH_FILES_MAX", "search_files_max"),
    ("PDF_MAX_PAGES", "pdf_max_pages"),
    ("PREVIEW_ROWS", "preview_rows"),
)


def _validate_ranges(resolved: dict[str, object], origins: dict[str, str]) -> None:
    for attr, label in _POSITIVE_SETTINGS:
        _require_positive(resolved, origins, attr, label)
    redirects = resolved["FETCH_MAX_REDIRECTS"]
    if not isinstance(redirects, int) or isinstance(redirects, bool) or redirects < 0:
        origin = origins.get("FETCH_MAX_REDIRECTS", "fetch_max_redirects")
        raise SystemExit(f"{origin}: must be zero or a positive integer")
    compact_at = resolved["COMPACT_AT"]
    if not isinstance(compact_at, float) or not 0 < compact_at <= 1:
        origin = origins.get("COMPACT_AT", "compact_at")
        raise SystemExit(f"{origin}: must be greater than 0 and at most 1")
    if resolved["SHELL_MAX_TIMEOUT"] < resolved["SHELL_TIMEOUT"]:
        origin = origins.get("SHELL_MAX_TIMEOUT", "shell_max_timeout")
        raise SystemExit(f"{origin}: shell_max_timeout must be at least shell_timeout")


def _require_positive(
    resolved: dict[str, object],
    origins: dict[str, str],
    attr: str,
    label: str,
) -> None:
    value = resolved[attr]
    if value is None:
        return
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return
    origin = origins.get(attr, label)
    raise SystemExit(f"{origin}: must be a positive integer")


def require_api_settings() -> None:
    if PROVIDERS:
        return
    path, _explicit = config_location()
    where = "the config file" if path is None else str(path)
    lines = [f"No provider is configured. Add one under providers: in {where}."]
    lines.extend(f"{location}: {reason}" for location, reason in PROVIDER_WARNINGS)
    raise SystemExit("\n".join(lines))


def load_settings(environ: Mapping[str, str] | None = None) -> dict[str, object]:
    env = os.environ if environ is None else environ
    path, explicit = config_location(env)
    if path is None:
        return _with_blocks(resolve_settings({}, env, Path("harnh3x.yaml")))
    if not path.is_file():
        if explicit:
            raise SystemExit(f"{path}: config file not found")
        legacy = path.with_name("harnh3x.conf")
        if legacy.is_file():
            raise SystemExit(
                f"{legacy} is no longer read. Move its settings into {path}."
            )
        return _with_blocks(resolve_settings({}, env, path))
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"{path}: {exc.strerror}") from None
    values, servers, providers = parse_config(text, path, env)
    return _with_blocks(resolve_settings(values, env, path), servers, providers)


def _with_blocks(
    resolved: dict[str, object],
    servers: tuple[McpServer, ...] = (),
    providers: Providers | None = None,
) -> dict[str, object]:
    providers = providers or Providers()
    resolved["MCP_SERVERS"] = servers
    resolved["PROVIDERS"] = providers.entries
    resolved["PROVIDER_WARNINGS"] = providers.warnings
    return resolved


def _parse_providers(raw: object, path: Path) -> Providers:
    if raw is None:
        return Providers()
    if not isinstance(raw, dict):
        raise SystemExit(f"{path}: providers: expected a mapping")
    entries: list[Provider] = []
    warnings: list[tuple[str, str]] = []
    for name, block in raw.items():
        if not isinstance(name, str) or _SERVER_NAME.fullmatch(name) is None:
            shown = name if isinstance(name, str) else ""
            raise SystemExit(f"{path}: providers.{shown}: invalid provider name")
        location = f"providers.{name}"
        origin = f"{path}: {location}"
        if not isinstance(block, dict):
            raise SystemExit(f"{origin}: expected a mapping")
        unknown = [key for key in block if key not in _PROVIDER_FIELDS]
        if unknown:
            raise SystemExit(f"{origin}: unknown setting {unknown[0]}")
        kind = block.get("type")
        if kind is None:
            warnings.append(
                (
                    location,
                    "type is required (openai, azure, or anthropic); provider skipped",
                )
            )
            continue
        if kind not in PROVIDER_TYPES:
            warnings.append(
                (
                    location,
                    f"type {kind} is not openai, azure, or anthropic; provider skipped",
                )
            )
            continue
        api_key = _provider_string(block, "api_key", origin)
        api_url = _provider_string(block, "api_url", origin)
        resource = _provider_string(block, "resource", origin)
        if api_key is None:
            raise SystemExit(f"{origin}: api_key is required")
        if kind == "azure":
            # Accept either a full URL or a short resource name. Also allow api_url to be the short name.
            if api_url is None and resource is None:
                raise SystemExit(f"{origin}: resource or api_url is required for azure")
            endpoint = resource or api_url
            assert isinstance(endpoint, str)  # for mypy
            if "://" not in endpoint:
                # Treat as resource name; validate like a server name (letters, digits, hyphens)
                if _SERVER_NAME.fullmatch(endpoint) is None:
                    raise SystemExit(f"{origin}: resource must match [a-z0-9-]+")
                api_url = f"https://{endpoint}.openai.azure.com/openai/v1"
            else:
                # Full URL was provided; keep it.
                api_url = endpoint
        else:
            if api_url is None:
                if kind == "openai":
                    raise SystemExit(f"{origin}: api_url is required")
                api_url = ANTHROPIC_API_URL
        entries.append(
            Provider(
                name=name,
                kind=kind,
                api_url=api_url,
                api_key=api_key,
                models=_provider_models(block, origin),
            )
        )
    return Providers(tuple(entries), tuple(warnings))


def _provider_models(block: dict, origin: str) -> tuple[str, ...] | None:
    if block.get("models") is None:
        return None
    raw = block["models"]
    if (
        not isinstance(raw, list)
        or not raw
        or not all(isinstance(item, str) and item.strip() for item in raw)
    ):
        raise SystemExit(f"{origin}: models must be a non-empty list of model names")
    return tuple(dict.fromkeys(item.strip() for item in raw))


def _provider_string(block: dict, key: str, origin: str) -> str | None:
    if key not in block or block[key] is None:
        return None
    value = block[key]
    if not isinstance(value, str) or not value.strip():
        raise SystemExit(f"{origin}: {key} must be a non-empty string")
    return value.strip()


def _parse_mcp(raw: object, path: Path, environ: Mapping[str, str]) -> list[McpServer]:
    if raw is None:
        return []
    if not isinstance(raw, dict):
        raise SystemExit(f"{path}: mcp: expected a mapping")
    servers = []
    for name, block in raw.items():
        if not isinstance(name, str) or _SERVER_NAME.fullmatch(name) is None:
            shown = name if isinstance(name, str) else ""
            raise SystemExit(f"{path}: mcp.{shown}: invalid server name")
        origin = f"{path}: mcp.{name}"
        if not isinstance(block, dict):
            raise SystemExit(f"{origin}: expected a mapping")
        unknown = [key for key in block if key not in _SERVER_FIELDS]
        if unknown:
            raise SystemExit(f"{origin}: unknown setting {unknown[0]}")
        has_command = "command" in block
        has_url = "url" in block
        if has_command and has_url:
            raise SystemExit(f"{origin}: set command or url, not both")
        if not has_command and not has_url:
            raise SystemExit(f"{origin}: command is required")
        timeout = block.get("timeout", _DEFAULT_MCP_TIMEOUT)
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            raise SystemExit(f"{origin}: timeout must be a positive integer")
        description = block.get("description", "")
        if not isinstance(description, str):
            raise SystemExit(f"{origin}: description must be a string")
        instructions = block.get("instructions", "")
        if not isinstance(instructions, str):
            raise SystemExit(f"{origin}: instructions must be a string")
        enabled = True
        if "enabled" in block:
            enabled_raw = block["enabled"]
            if not isinstance(enabled_raw, bool):
                raise SystemExit(f"{origin}: enabled must be a boolean")
            enabled = enabled_raw
        include = None
        if "include" in block:
            include = tuple(_string_list(block.get("include"), origin, "include"))
        exclude = tuple(_string_list(block.get("exclude", []), origin, "exclude"))
        if has_url:
            for key in _COMMAND_FIELDS:
                if key in block:
                    raise SystemExit(f"{origin}: {key} requires command")
            servers.append(
                McpServer(
                    name=name,
                    url=_mcp_url(block.get("url"), origin),
                    headers=_header_map(block.get("headers", {}), origin, environ),
                    transport=_mcp_transport(block, origin),
                    oauth=_parse_oauth(block.get("oauth", True), origin),
                    timeout=timeout,
                    description=description,
                    instructions=instructions,
                    include=include,
                    exclude=exclude,
                    enabled=enabled,
                )
            )
            continue
        for key in _URL_FIELDS:
            if key in block:
                raise SystemExit(f"{origin}: {key} requires url")
        command = block.get("command")
        if not isinstance(command, str) or not command.strip():
            raise SystemExit(f"{origin}: command is required")
        args = _string_list(block.get("args", []), origin, "args")
        env = _string_map(block.get("env", {}), origin)
        servers.append(
            McpServer(
                name=name,
                command=command,
                args=tuple(args),
                env=env,
                timeout=timeout,
                description=description,
                instructions=instructions,
                include=include,
                exclude=exclude,
                enabled=enabled,
            )
        )
    return servers


def _mcp_url(raw: object, origin: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise SystemExit(f"{origin}: url must be a non-empty string")
    text = raw.strip()
    parsed = urlsplit(text)
    if parsed.scheme not in {"http", "https"}:
        raise SystemExit(f"{origin}: url must be http or https")
    if parsed.username or parsed.password:
        raise SystemExit(f"{origin}: url must not include credentials")
    if not parsed.hostname:
        raise SystemExit(f"{origin}: url host is required")
    try:
        port = parsed.port
    except ValueError:
        raise SystemExit(f"{origin}: url port is invalid") from None
    if port is not None and not 1 <= port <= 65535:
        raise SystemExit(f"{origin}: url port is invalid")
    return text


def _mcp_transport(block: dict, origin: str) -> str:
    transport = block.get("transport", "http-first")
    if not isinstance(transport, str) or transport not in _TRANSPORTS:
        names = ", ".join(_TRANSPORTS)
        raise SystemExit(f"{origin}: transport must be {names}")
    return transport


def _parse_oauth(raw: object, origin: str) -> OAuthSettings:
    if raw is True:
        return OAuthSettings()
    if raw is False:
        return OAuthSettings(enabled=False)
    if not isinstance(raw, dict):
        raise SystemExit(f"{origin}: oauth must be a boolean or a mapping")
    unknown = [key for key in raw if key not in _OAUTH_FIELDS]
    if unknown:
        raise SystemExit(f"{origin}: unknown oauth setting {unknown[0]}")
    client_id = _oauth_string(raw, "client_id", origin)
    client_secret = _oauth_string(raw, "client_secret", origin)
    scope = _oauth_string(raw, "scope", origin)
    redirect_port = None
    if "redirect_port" in raw:
        port = raw["redirect_port"]
        if (
            isinstance(port, bool)
            or not isinstance(port, int)
            or not 1 <= port <= 65535
        ):
            raise SystemExit(f"{origin}: oauth.redirect_port must be a port number")
        redirect_port = port
    timeout = raw.get("timeout", _DEFAULT_OAUTH_TIMEOUT)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
        raise SystemExit(f"{origin}: oauth.timeout must be a positive integer")
    return OAuthSettings(
        client_id=client_id,
        client_secret=client_secret,
        scope=scope,
        redirect_port=redirect_port,
        timeout=timeout,
    )


def _oauth_string(block: dict, key: str, origin: str) -> str:
    if key not in block:
        return ""
    value = block[key]
    if not isinstance(value, str) or not value.strip():
        raise SystemExit(f"{origin}: oauth.{key} must be a non-empty string")
    return value.strip()


def _header_map(raw: object, origin: str, environ: Mapping[str, str]) -> dict[str, str]:
    headers = _string_map(raw, origin, "headers")
    return {
        key: _expand_header(value, origin, environ) for key, value in headers.items()
    }


def _expand_header(value: str, origin: str, environ: Mapping[str, str]) -> str:
    missing: list[str] = []

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        found = environ.get(name)
        if found is None or found == "":
            missing.append(name)
            return ""
        return found

    expanded = _HEADER_VAR.sub(replace, value)
    if missing:
        raise SystemExit(f"{origin}: headers reference unset {missing[0]}")
    return expanded


def _string_list(raw: object, origin: str, label: str) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        raise SystemExit(f"{origin}: {label} must be a list of strings")
    return list(raw)


def _string_map(raw: object, origin: str, label: str = "env") -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise SystemExit(f"{origin}: {label} must be a mapping of strings")
    mapped = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, str):
            raise SystemExit(f"{origin}: {label} must be a mapping of strings")
        mapped[key] = value
    return mapped


def _present(value: str | None) -> str | None:
    if value is None:
        return None
    text = value.strip()
    if text == "":
        return None
    return text


def _coerce(kind: type, raw: object, origin: str) -> object:
    if kind is str:
        if not isinstance(raw, str) or raw == "":
            raise SystemExit(f"{origin}: must be a string")
        return raw
    if kind is int:
        if isinstance(raw, str) and re.fullmatch(r"[+-]?\d+", raw):
            return int(raw)
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise SystemExit(f"{origin}: must be an integer")
        return raw
    if isinstance(raw, bool) or isinstance(raw, str) and raw.strip() == "":
        raise SystemExit(f"{origin}: must be a number")
    if isinstance(raw, (int, float)):
        value = float(raw)
    elif isinstance(raw, str):
        try:
            value = float(raw)
        except ValueError:
            value = math.nan
    else:
        value = math.nan
    if not math.isfinite(value):
        raise SystemExit(f"{origin}: must be a number")
    return value


_loaded = load_settings()
MAX_TOKENS = _loaded["MAX_TOKENS"]
CONTEXT_LIMIT = _loaded["CONTEXT_LIMIT"]
MODEL = _loaded["MODEL"]
MAX_TURNS = _loaded["MAX_TURNS"]
SUBAGENT_MAX_TURNS = _loaded["SUBAGENT_MAX_TURNS"]
COMPACT_AT = _loaded["COMPACT_AT"]
MAX_TOOL_RESULT = _loaded["MAX_TOOL_RESULT"]
FETCH_TIMEOUT = _loaded["FETCH_TIMEOUT"]
FETCH_MAX_BYTES = _loaded["FETCH_MAX_BYTES"]
FETCH_MAX_REDIRECTS = _loaded["FETCH_MAX_REDIRECTS"]
SEARCH_MAX_RESULTS = _loaded["SEARCH_MAX_RESULTS"]
FEED_MAX_ITEMS = _loaded["FEED_MAX_ITEMS"]
SHELL_TIMEOUT = _loaded["SHELL_TIMEOUT"]
SHELL_MAX_TIMEOUT = _loaded["SHELL_MAX_TIMEOUT"]
SHELL_MAX_OUTPUT = _loaded["SHELL_MAX_OUTPUT"]
LIST_FILES_MAX = _loaded["LIST_FILES_MAX"]
SEARCH_FILES_MAX = _loaded["SEARCH_FILES_MAX"]
PDF_MAX_PAGES = _loaded["PDF_MAX_PAGES"]
PREVIEW_ROWS = _loaded["PREVIEW_ROWS"]
WIKIPEDIA_LANG = _loaded["WIKIPEDIA_LANG"]
BASE_DIR = _loaded["BASE_DIR"]
MCP_SERVERS = _loaded["MCP_SERVERS"]
PROVIDERS = _loaded["PROVIDERS"]
PROVIDER_WARNINGS = _loaded["PROVIDER_WARNINGS"]
