"""Modal overlays: the export path prompt, the max-turns prompt, the help box, the skill list, MCP servers, prompt-cache details, and warning details."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import ClassVar

from textual import events
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Input, RadioButton, RadioSet, Static

from harnh3x.agent import CacheRound
from harnh3x.commands import help_lines
from harnh3x.config import MAX_TURNS
from harnh3x.mcp.admin import McpDraft, split_command
from harnh3x.tui.status import CACHE_LOW, cache_share

_HOTKEYS = """\
Hotkeys
  Enter        send, or insert the highlighted @ path
  Shift+Enter  new line (Ctrl+J where Shift+Enter sends Enter)
  Up/Down      previous or next prompt, or move through the @ list
  Left/Right   in the @ list, leave a folder or enter the selected one
  Tab          complete a slash command, or insert the highlighted @ path
  @            in a coding session, pick a project file or folder
  Esc          close the @ list, or stop the running request
  Ctrl+N       new session
  Ctrl+H       hide or show thinking, tools, debug, compaction, and turn headings
  Ctrl+W       open warning details
  Ctrl+Q       quit and stop the running request"""

_TERMINAL_APP = """\
Terminal.app
  Option+Backspace deletes a word only when "Use Option as Meta key" is on
  (Settings, Profiles, Keyboard). If "Delete sends Control-H" is on,
  Backspace toggles details; /details works in any terminal."""

_TUI_HELP = (
    "\n".join(help_lines(hotkeys=True)) + "\n\n" + _HOTKEYS + "\n\n" + _TERMINAL_APP
)

CLOSE_HINT = "Escape to close"

_FRAME_CSS = """
    {screen} {{
        align: center middle;
    }}
    #{frame} {{
        width: auto;
        max-width: 90%;
        height: auto;
        max-height: 90%;
        border: round {border};
        padding: 1 2;
        background: $surface;
    }}
    #{frame} Static {{
        width: auto;
    }}
"""


def export_filename(now: datetime | None = None) -> str:
    moment = now or datetime.now()
    return f"answer-{moment.strftime('%Y%m%d-%H%M')}.md"


class ExportPathScreen(ModalScreen[str | None]):
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "Cancel", priority=True),
    ]
    DEFAULT_CSS = """
    ExportPathScreen {
        align: center middle;
        background: transparent;
    }
    #export-path-box {
        width: 70;
        height: auto;
        border: round $secondary;
        padding: 1 2;
        background: $surface;
    }
    #export-path {
        width: 1fr;
    }
    #export-base {
        color: $text-muted;
    }
    """

    def __init__(self, base: Path | None = None, *, now: datetime | None = None):
        super().__init__()
        self.base = base
        self.default = export_filename(now)

    def compose(self) -> ComposeResult:
        with Vertical(id="export-path-box"):
            yield Static("Path", markup=False)
            yield Input(
                value=self.default,
                placeholder="/path/to/file.md",
                id="export-path",
                select_on_focus=True,
            )
            if self.base is not None:
                yield Static(
                    f"Relative paths go to {self.base}",
                    id="export-base",
                    markup=False,
                )

    def on_mount(self) -> None:
        box = self.query_one("#export-path-box", Vertical)
        box.border_title = "Export to markdown"
        self.query_one(Input).focus()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        text = event.value.strip()
        if text:
            self.dismiss(text)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ContinueScreen(ModalScreen[bool]):
    """Ask whether to grant another MAX_TURNS window. Enter continues; Escape stops."""

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("enter", "continue_turns", "Continue", priority=True),
        Binding("escape", "stop", "Stop", priority=True),
    ]
    DEFAULT_CSS = _FRAME_CSS.format(
        screen="ContinueScreen", frame="continue-frame", border="$accent"
    )

    def compose(self) -> ComposeResult:
        with Vertical(id="continue-frame"):
            yield Static(
                f"Max turns reached. Continue for another {MAX_TURNS} turns?",
                id="continue-prompt",
                markup=False,
            )
            yield Static("Enter to continue, Escape to stop", markup=False)

    def on_mount(self) -> None:
        self.query_one("#continue-frame", Vertical).border_title = "Max turns"

    def action_continue_turns(self) -> None:
        self.dismiss(True)

    def action_stop(self) -> None:
        self.dismiss(False)


class HelpScreen(ModalScreen):
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "close", "Close", priority=True),
    ]
    DEFAULT_CSS = _FRAME_CSS.format(
        screen="HelpScreen", frame="help-frame", border="$secondary"
    )

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="help-frame"):
            yield Static(_TUI_HELP, id="help-box", markup=False)

    def on_mount(self) -> None:
        frame = self.query_one("#help-frame", VerticalScroll)
        frame.border_title = "Help"
        frame.border_subtitle = CLOSE_HINT

    def action_close(self) -> None:
        self.dismiss()


class BackdropCloses:
    """A click on the dimmed area around the box dismisses the screen."""

    def on_click(self, event: events.Click) -> None:
        if event.widget is self:
            event.stop()
            self.dismiss()


def skills_text(entries: list[tuple[str, str, bool, tuple[str, ...]]]) -> str:
    def block(title: str, loaded: bool) -> list[str]:
        chosen = [entry for entry in entries if entry[2] is loaded]
        lines = [f"{title} ({len(chosen)})"]
        if not chosen:
            lines.append("  none")
        for name, category, _loaded, tools in chosen:
            lines.append(f"  {name} [{category}]" if category else f"  {name}")
            lines.append(f"    {', '.join(tools) if tools else 'no tools'}")
        return lines

    return "\n".join([*block("Loaded", True), "", *block("Not loaded", False)])


def _percent(part: int, whole: int) -> str:
    return f"{round(min(part / whole, 1.0) * 100)}%"


def _cache_row(label: str, value: int | str, note: str = "") -> str:
    shown = f"{value:>9,}" if isinstance(value, int) else f"{value:>9}"
    return f"  {label:<17}{shown}  {note}".rstrip()


def cache_details(rounds: Sequence[CacheRound]) -> str:
    """The last request's cache numbers, then how often the session reused a prefix."""
    reported = [entry for entry in rounds if entry.read is not None]
    if not reported:
        return "No completion has reported cached tokens yet."
    lines = ["Last request"]
    last = rounds[-1]
    wrote = last.read is not None and last.write is not None
    if last.read is None:
        lines.append("  no cached count reported")
    else:
        lines.append(_cache_row("Read from cache", last.read))
        if last.write is not None:
            lines.append(_cache_row("Written to cache", last.write))
        if last.reusable:
            note = f"{_percent(last.read, last.reusable)} reused"
            lines.append(_cache_row("Reusable", last.reusable, note))
        if last.prompt:
            note = f"{_percent(last.read, last.prompt)} from cache"
            lines.append(_cache_row("Prompt", last.prompt, note))

    reuse = [entry for entry in reported if entry.reusable]
    if reuse:
        reusable = sum(entry.reusable for entry in reuse)
        reused = sum(min(entry.read, entry.reusable) for entry in reuse)
        count = len(reuse)
        noun = "request" if count == 1 else "requests"
        misses = sum(
            1 for entry in reuse if cache_share(entry.read, entry.reusable) < CACHE_LOW
        )
        lines += [
            "",
            "This session",
            _cache_row(
                "Reused",
                _percent(reused, reusable),
                f"across {count} {noun} that had a prefix",
            ),
            _cache_row("Misses", misses, f"under {round(CACHE_LOW * 100)}% reused"),
        ]
    return "\n".join(lines)


class CacheScreen(BackdropCloses, ModalScreen):
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "close", "Close", priority=True),
    ]
    DEFAULT_CSS = _FRAME_CSS.format(
        screen="CacheScreen", frame="cache-frame", border="$secondary"
    )

    def __init__(self, rounds: Sequence[CacheRound]) -> None:
        super().__init__()
        self.rounds = list(rounds)

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="cache-frame"):
            yield Static(cache_details(self.rounds), id="cache-box", markup=False)

    def on_mount(self) -> None:
        frame = self.query_one("#cache-frame", VerticalScroll)
        frame.border_title = "Prompt cache"
        frame.border_subtitle = CLOSE_HINT

    def action_close(self) -> None:
        self.dismiss()


class SkillsScreen(BackdropCloses, ModalScreen):
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "close", "Close", priority=True),
    ]
    DEFAULT_CSS = _FRAME_CSS.format(
        screen="SkillsScreen", frame="skills-frame", border="$secondary"
    )

    def __init__(self, entries: list[tuple[str, str, bool, tuple[str, ...]]]) -> None:
        super().__init__()
        self.entries = entries

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="skills-frame"):
            yield Static(skills_text(self.entries), id="skills-box", markup=False)

    def on_mount(self) -> None:
        frame = self.query_one("#skills-frame", VerticalScroll)
        frame.border_title = "Skills and tools"
        frame.border_subtitle = CLOSE_HINT

    def action_close(self) -> None:
        self.dismiss()


class WarningScreen(BackdropCloses, ModalScreen):
    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "close", "Close", priority=True),
    ]
    DEFAULT_CSS = _FRAME_CSS.format(
        screen="WarningScreen", frame="warning-frame", border="$warning"
    )

    def __init__(self, warnings: list[tuple[str, str]]) -> None:
        super().__init__()
        self.warnings = warnings

    def compose(self) -> ComposeResult:
        lines = []
        for name, reason in self.warnings:
            lines.append(name)
            lines.append(f"  {reason}")
        with VerticalScroll(id="warning-frame"):
            yield Static("\n".join(lines), id="warning-box", markup=False)

    def on_mount(self) -> None:
        frame = self.query_one("#warning-frame", VerticalScroll)
        frame.border_title = "Unavailable"
        frame.border_subtitle = CLOSE_HINT

    def action_close(self) -> None:
        self.dismiss()


class McpScreen(BackdropCloses, ModalScreen):
    """Scrollable list or detail text for one `/mcp` command."""

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "close", "Close", priority=True),
    ]
    DEFAULT_CSS = _FRAME_CSS.format(
        screen="McpScreen", frame="mcp-frame", border="$secondary"
    )

    def __init__(self, title: str, text: str) -> None:
        super().__init__()
        self.title = title
        self.text = text

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="mcp-frame"):
            yield Static(self.text, id="mcp-box", markup=False)

    def on_mount(self) -> None:
        frame = self.query_one("#mcp-frame", VerticalScroll)
        frame.border_title = self.title
        frame.border_subtitle = CLOSE_HINT

    def action_close(self) -> None:
        self.dismiss()


class McpAddScreen(ModalScreen[McpDraft | None]):
    """Ask for a name, stdio or url, the command line or URL, and a description."""

    BINDINGS: ClassVar[list[Binding]] = [
        Binding("escape", "cancel", "Cancel", priority=True),
    ]
    DEFAULT_CSS = """
    McpAddScreen {
        align: center middle;
    }
    #mcp-add-box {
        width: 72;
        height: auto;
        max-height: 90%;
        border: round $secondary;
        padding: 1 2;
        background: $surface;
    }
    #mcp-kind {
        height: auto;
    }
    #mcp-add-error {
        color: $error;
        height: auto;
    }
    #mcp-add-hint {
        color: $text-muted;
    }
    """

    def __init__(self, check: Callable[[McpDraft], str | None]) -> None:
        super().__init__()
        self.check = check
        self._stdio = True

    def compose(self) -> ComposeResult:
        with Vertical(id="mcp-add-box"):
            yield Static("Name", markup=False)
            yield Input(placeholder="server-name", id="mcp-name")
            yield Static("Type", markup=False)
            with RadioSet(id="mcp-kind"):
                yield RadioButton("stdio", id="mcp-kind-stdio", value=True)
                yield RadioButton("url", id="mcp-kind-url")
            yield Static("Command", id="mcp-command-label", markup=False)
            yield Input(placeholder="command and arguments", id="mcp-command")
            yield Static("URL", id="mcp-url-label", markup=False)
            yield Input(placeholder="https://example.com/mcp", id="mcp-url")
            yield Static("Description (optional)", markup=False)
            yield Input(placeholder="What this server does", id="mcp-description")
            yield Static("", id="mcp-add-error", markup=False)
            yield Static("Enter adds, Escape cancels", id="mcp-add-hint", markup=False)

    def on_mount(self) -> None:
        box = self.query_one("#mcp-add-box", Vertical)
        box.border_title = "Add MCP server"
        self._show_stdio(True)
        self.query_one("#mcp-add-error", Static).display = False
        self.query_one("#mcp-name", Input).focus()

    def on_radio_set_changed(self, event: RadioSet.Changed) -> None:
        self._stdio = event.pressed.id == "mcp-kind-stdio"
        if self.is_mounted:
            self._show_stdio(self._stdio)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._submit()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _show_stdio(self, stdio: bool) -> None:
        self.query_one("#mcp-command-label").display = stdio
        self.query_one("#mcp-command").display = stdio
        self.query_one("#mcp-url-label").display = not stdio
        self.query_one("#mcp-url").display = not stdio

    def _show_error(self, text: str) -> None:
        error = self.query_one("#mcp-add-error", Static)
        error.update(text)
        error.display = True

    def _draft(self) -> McpDraft | str:
        name = self.query_one("#mcp-name", Input).value.strip()
        if not name:
            return "Server name is required."
        description = self.query_one("#mcp-description", Input).value.strip()
        if self._stdio:
            split = split_command(self.query_one("#mcp-command", Input).value.strip())
            if isinstance(split, str):
                return split
            command, args = split
            return McpDraft(
                name=name, command=command, args=args, description=description
            )
        return McpDraft(
            name=name,
            url=self.query_one("#mcp-url", Input).value.strip(),
            description=description,
        )

    def _submit(self) -> None:
        built = self._draft()
        if isinstance(built, str):
            self._show_error(built)
            return
        error = self.check(built)
        if error:
            self._show_error(error)
            return
        self.dismiss(built)
