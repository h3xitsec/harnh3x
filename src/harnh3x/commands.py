"""The slash commands shared by the plain prompt and the Textual composer.

`parse_command` in `harnh3x.agent` splits the typed text into a name and
the rest of the line. This module says which names exist, which of them
take an argument, what their help and usage lines are, and routes a parsed
command to the caller's handler.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass

EXPORT_USAGE = "Usage: /export /path/to/file.md"
NO_EXPORT = "No responses to export."


@dataclass(frozen=True)
class Command:
    name: str
    summary: str
    takes_argument: bool = False
    usage: str | None = None
    optional_argument: bool = False
    subcommands: tuple[Command, ...] = ()

    @property
    def usage_text(self) -> str:
        return self.usage or f"Usage: /{self.name}"


MCP_USAGE = """\
Usage: /mcp list
       /mcp get NAME
       /mcp add
       /mcp disable NAME
       /mcp enable NAME
       /mcp delete NAME"""

_MCP_TAKES_ARGUMENT = {
    "list": False,
    "get": True,
    "add": False,
    "disable": True,
    "enable": True,
    "delete": True,
}

_MCP_SUBCOMMANDS = (
    Command("mcp list", "list servers and tool counts"),
    Command(
        "mcp get",
        "show one server, its description, and its tools",
        takes_argument=True,
    ),
    Command("mcp add", "add a server to the config"),
    Command(
        "mcp disable", "stop a server and keep it in the config", takes_argument=True
    ),
    Command("mcp enable", "connect a disabled server", takes_argument=True),
    Command("mcp delete", "remove a server from the config", takes_argument=True),
)

COMMANDS: tuple[Command, ...] = (
    Command("help", "show commands"),
    Command("new", "start a new session"),
    Command("resume", "resume a past session"),
    Command("compact", "compact context"),
    Command(
        "export",
        "write a response to a markdown file",
        takes_argument=True,
        usage=EXPORT_USAGE,
    ),
    Command(
        "details",
        "hide or show thinking, tool, debug, compaction, and turn headings",
    ),
    Command(
        "mcp",
        "list and manage MCP servers",
        takes_argument=True,
        optional_argument=True,
        usage=MCP_USAGE,
        subcommands=_MCP_SUBCOMMANDS,
    ),
    Command("exit", "quit"),
)

DETAILS_PLAIN = "/details applies only to the full-screen view."

_BY_NAME = {command.name: command for command in COMMANDS}


def help_lines(*, hotkeys: bool = False) -> list[str]:
    """The Commands block of the help text.

    `hotkeys` says the surrounding help also lists hotkeys, which the
    `/help` line then mentions.
    """
    labels = [command.name for command in COMMANDS]
    for command in COMMANDS:
        labels.extend(sub.name for sub in command.subcommands)
    width = max(len(label) for label in labels) + 2
    lines = ["Commands"]
    for command in COMMANDS:
        summary = command.summary
        if command.name == "help" and hotkeys:
            summary = f"{summary} and hotkeys"
        lines.append(f"  /{command.name:<{width}}{summary}")
        for sub in command.subcommands:
            lines.append(f"  /{sub.name:<{width}}{sub.summary}")
    return lines


def matching_commands(text: str) -> list[Command]:
    """Commands whose name starts with what follows the slash.

    A single-line `/name` prefix with no argument yet matches a command.
    `/mcp` followed by a subcommand prefix matches that subcommand.
    """
    if not text.startswith("/") or "\n" in text:
        return []
    body = text[1:]
    if " " not in body:
        return [command for command in COMMANDS if command.name.startswith(body)]
    name, _, rest = body.partition(" ")
    command = _BY_NAME.get(name)
    if command is None or not command.subcommands or " " in rest:
        return []
    prefix = f"{name} {rest}"
    return [sub for sub in command.subcommands if sub.name.startswith(prefix)]


def parse_mcp(rest: str) -> tuple[str, str] | str:
    """Return `(subcommand, argument)`, or the usage text when the line is wrong.

    A bare `/mcp` is `list`.
    """
    text = rest.strip()
    if not text:
        return ("list", "")
    name, _, arg = text.partition(" ")
    name = name.lower()
    arg = arg.strip()
    takes_argument = _MCP_TAKES_ARGUMENT.get(name)
    if takes_argument is None or takes_argument != bool(arg):
        return MCP_USAGE
    return (name, arg)


def dispatch(
    name: str,
    rest: str,
    handlers: Mapping[str, Callable[[str], object]],
    note: Callable[[str], None],
) -> object:
    """Run the handler for a parsed command.

    An unknown name, a missing argument, or an unexpected one goes to
    `note` as a message and returns None. Otherwise the handler's result is
    returned.
    """
    command = _BY_NAME.get(name)
    if command is None:
        shown = f"/{name}" if name else "/"
        note(f"Unknown command: {shown}")
        return None
    if command.optional_argument:
        return handlers[command.name](rest)
    if command.takes_argument != bool(rest):
        note(command.usage_text)
        return None
    return handlers[command.name](rest)
