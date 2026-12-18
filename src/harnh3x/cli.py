import argparse
import shutil
import sys

from harnh3x import __version__, config
from harnh3x.agent import (
    ModelRef,
    ProviderModels,
    Session,
    compact_session,
    default_provider,
    list_provider_models,
    list_sessions,
    model_label,
    parse_command,
    parse_model_ref,
    run,
    session_label,
)
from harnh3x.commands import DETAILS_PLAIN, NO_EXPORT, dispatch, help_lines, parse_mcp
from harnh3x.config import MODEL, require_api_settings
from harnh3x.mcp.admin import (
    McpDraft,
    add_server,
    delete_server,
    disable_server,
    enable_server,
    get_text,
    list_text,
    name_error,
    split_command,
    url_error,
)
from harnh3x.tui import (
    YOLO_PLAIN,
    answer_preview,
    compact_label,
    debug_text,
    export_base,
    exportable_answers,
    line_limit,
    pick_model,
    render_export,
    reply_reasoning,
    run_interactive,
    thinking_text,
    transcript_items,
    wrap_lines,
    write_export,
)

_PLAIN_HELP = "\n".join(help_lines())


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="File agent")
    parser.add_argument(
        "--version",
        action="version",
        version=f"harnh3x {__version__}",
    )
    parser.add_argument(
        "query",
        nargs="?",
        help="Request to run once, then exit. Omit to start the interactive prompt.",
    )
    parser.add_argument(
        "--answer-only",
        action="store_true",
        help="Print only the final answer, without tool call output",
    )
    parser.add_argument(
        "--yolo",
        action="store_true",
        help=(
            "Disable the kernel sandbox. The agent can read any file, "
            "run any command, including sudo, and send HTTP to any host, "
            "including localhost."
        ),
    )
    parser.add_argument(
        "--coding",
        metavar="PATH",
        help=(
            "Grant sandboxed read, write, and shell access to this existing "
            "directory and start a coding session there. Uses a coding system "
            "prompt and that project's Cursor rules."
        ),
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help=("Show the system prompt and the request sent on each completion."),
    )
    parser.add_argument(
        "--model",
        nargs="?",
        const="",
        default=None,
        metavar="MODEL",
        help=(
            "Model to use. Pass a name (or provider/name) to select it, or "
            f"pass the flag alone to choose from the providers. Defaults to {MODEL}."
        ),
    )
    return parser


def unavailable_model_reason(ref: ModelRef) -> str:
    if ref.provider is None and len(config.PROVIDERS) > 1:
        where = "every configured provider"
    else:
        where = ref.provider or default_provider() or "this provider"
    return f"{ref.model} is missing from {where}. Choose a model to continue."


def _choose_model_by_number(
    groups: list[ProviderModels], reason: str | None = None
) -> ModelRef:
    if reason:
        print(reason)
    print("Available models:")
    choices: list[ModelRef] = []
    headed = len(groups) > 1
    indent = "    " if headed else "  "
    for group in groups:
        if headed:
            print(f"  {group.provider}")
        if group.error:
            print(f"{indent}{group.error}")
        for name in group.models:
            choices.append(ModelRef(group.provider, name))
            print(f"{indent}{len(choices)}. {name}")
    while True:
        choice = input("Select a model: ").strip()
        if choice.isdigit() and 1 <= int(choice) <= len(choices):
            return choices[int(choice) - 1]
        print(f"Enter a number from 1 to {len(choices)}.")


def choose_model(groups: list[ProviderModels], reason: str | None = None) -> ModelRef:
    if not any(group.models for group in groups):
        lines = ["No models available from the API."]
        lines.extend(
            f"{group.provider}: {group.error}" for group in groups if group.error
        )
        raise SystemExit("\n".join(lines))
    if sys.stdin.isatty() and sys.stdout.isatty():
        return pick_model(groups, reason)
    return _choose_model_by_number(groups, reason)


def _first_listing(groups: list[ProviderModels], model: str) -> ModelRef | None:
    for group in groups:
        if model in group.models:
            return ModelRef(group.provider, model)
    return None


def _explicit_model(spec: str) -> ModelRef:
    ref = parse_model_ref(spec)
    if ref.provider is not None:
        return ref
    if len(config.PROVIDERS) > 1:
        found = _first_listing(list_provider_models(), ref.model)
        if found is not None:
            return found
    return ModelRef(default_provider(), ref.model)


def _configured_model(name: str) -> ModelRef:
    ref = parse_model_ref(name)
    fallback = ModelRef(ref.provider or default_provider(), ref.model)
    groups = list_provider_models(ref.provider)
    found = _first_listing(groups, ref.model)
    if found is not None:
        return found
    if all(group.error for group in groups):
        return fallback
    if ref.provider is not None and len(config.PROVIDERS) > 1:
        groups = list_provider_models()
    return choose_model(groups, unavailable_model_reason(ref))


def resolve_model(spec: str | None) -> ModelRef:
    if spec is None:
        return _configured_model(MODEL)
    if spec.strip() == "":
        return choose_model(list_provider_models())
    return _explicit_model(spec)


def _print_provider_warnings() -> None:
    for location, reason in config.PROVIDER_WARNINGS:
        print(f"Warning: {location}: {reason}", file=sys.stderr)


def format_thinking(reasoning: str, *, expanded: bool, width: int, hold: bool) -> str:
    return (
        "\x1b[2m"
        + thinking_text(reasoning, expanded=expanded, width=width, hold=hold)
        + "\x1b[0m"
    )


def format_debug(title: str, body: str, *, width: int) -> str:
    return "\x1b[36m" + debug_text(title, body, expanded=False, width=width) + "\x1b[0m"


def terminal_width() -> int:
    return shutil.get_terminal_size(fallback=(80, 24)).columns or 80


def format_reply(
    answer: str,
    reasoning: str,
    *,
    answer_only: bool,
    hold: bool,
    width: int,
    expanded: bool = False,
) -> str:
    if answer_only or not reasoning:
        text = answer if answer_only else f"\nAgent: {answer}"
        if text.endswith("\n"):
            return text
        return text + "\n"
    panel = format_thinking(reasoning, expanded=expanded, width=width, hold=hold)
    answer_text = "\n".join(wrap_lines(f"Agent: {answer}", line_limit(width)))
    return f"\n{panel}\n\n{answer_text}\n"


def _tty() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _print_session(session, *, answer_only: bool) -> None:
    if answer_only:
        return
    if getattr(session, "yolo", False):
        print(YOLO_PLAIN)
    print(f"Workspace: {session.workspace}")
    project = getattr(session, "project", None)
    if project:
        print(f"Project: {project}")
    if getattr(session, "coding", False):
        print("Coding")
    if getattr(session, "debug", False):
        print("Debug")
    print(f"Model: {model_label(getattr(session, 'provider', None), session.model)}")


def _print_tools(tools: list[tuple[str, object]]) -> None:
    for name, args in tools:
        print(f"  🔧 {name}({args})")


def _print_turn_heading(number: int) -> None:
    sys.stdout.write(f"\nTurn {number}\n")
    sys.stdout.flush()


def _print_turns(session, *, answer_only: bool) -> None:
    for kind, item in transcript_items(session.messages):
        if kind == "compact":
            print(f"\n{compact_label(item)}")
            continue
        turn = item
        print(f"\nYou: {turn.user}")
        if answer_only:
            if turn.answer is not None:
                _present(turn.answer, "", answer_only=True)
            continue
        for kind, payload in turn.steps:
            if kind == "round":
                _print_turn_heading(payload)
            elif kind == "thinking":
                panel = format_thinking(
                    payload, expanded=False, width=terminal_width(), hold=False
                )
                sys.stdout.write(f"\n{panel}\n")
                sys.stdout.flush()
            elif kind == "tools":
                _print_tools(payload)
            elif kind == "answer":
                _present(payload, "", answer_only=False)


def _choose_session(sessions: list):
    print("Past sessions:")
    for index, info in enumerate(sessions):
        print(f"  {session_label(info, index)}")
    while True:
        choice = input("Select a session (Enter cancels): ").strip()
        if choice == "":
            return None
        if choice.isdigit() and 1 <= int(choice) <= len(sessions):
            return sessions[int(choice) - 1]
        print(f"Enter a number from 1 to {len(sessions)}.")


def _resume_session(session, *, answer_only: bool) -> None:
    sessions = list_sessions()
    if not sessions:
        print("No past sessions.")
        return
    chosen = _choose_session(sessions)
    if chosen is None:
        return
    try:
        session.resume(chosen.workspace)
    except ValueError as exc:
        print(exc)
        return
    _print_session(session, answer_only=answer_only)
    _print_turns(session, answer_only=answer_only)


def _new_session(session, *, answer_only: bool) -> None:
    session.reset()
    _print_session(session, answer_only=answer_only)


def _choose_export(answers: list[str]) -> list[str] | None:
    if len(answers) == 1:
        return answers
    print("Responses:")
    for index, answer in enumerate(answers):
        print(f"  {index + 1}. {answer_preview(answer)}")
    print("  all  every response")
    while True:
        choice = input("Select a response (Enter cancels): ").strip()
        if choice == "":
            return None
        if choice.lower() == "all":
            return list(answers)
        if choice.isdigit() and 1 <= int(choice) <= len(answers):
            return [answers[int(choice) - 1]]
        print(f"Enter a number from 1 to {len(answers)}, or all.")


def _export_answers(session, rest: str) -> None:
    answers = exportable_answers(getattr(session, "messages", None) or [])
    if not answers:
        print(NO_EXPORT)
        return
    chosen = _choose_export(answers)
    if chosen is None:
        return
    try:
        path = write_export(rest, render_export(chosen), base=export_base(session))
    except ValueError as exc:
        print(exc)
        return
    print(f"Exported to {path}")


def _read_prompt(label: str) -> str | None:
    try:
        return input(label).strip()
    except EOFError:
        return None


def prompt_mcp_server(registry) -> McpDraft | None:
    """Ask for a name, stdio or url, the command line or URL, and a description.

    A blank name or end of input cancels. An invalid field is asked again.
    """
    name = _ask_mcp_name(registry)
    if name is None:
        return None
    kind = _ask_mcp_kind()
    if kind is None:
        return None
    if kind == "stdio":
        command = _ask_mcp_command()
        if command is None:
            return None
        program, args = command
        url = ""
    else:
        url = _ask_mcp_url()
        if url is None:
            return None
        program, args = "", ()
    description = _read_prompt("Description (optional): ")
    if description is None:
        return None
    return McpDraft(
        name=name,
        command=program,
        args=args,
        url=url,
        description=description,
    )


def _ask_mcp_name(registry) -> str | None:
    while True:
        name = _read_prompt("Server name: ")
        if name is None or name == "":
            return None
        error = name_error(registry, name)
        if error:
            print(error)
            continue
        return name


def _ask_mcp_kind() -> str | None:
    while True:
        kind = _read_prompt("Type (stdio or url): ")
        if kind is None:
            return None
        kind = kind.lower()
        if kind in {"stdio", "url"}:
            return kind
        print("Type must be stdio or url.")


def _ask_mcp_command() -> tuple[str, tuple[str, ...]] | None:
    while True:
        line = _read_prompt("Command: ")
        if line is None:
            return None
        split = split_command(line)
        if isinstance(split, str):
            print(split)
            continue
        return split


def _ask_mcp_url() -> str | None:
    while True:
        url = _read_prompt("URL: ")
        if url is None:
            return None
        error = url_error(url)
        if error:
            print(error)
            continue
        return url


def _mcp_command(session, rest: str) -> None:
    parsed = parse_mcp(rest)
    if isinstance(parsed, str):
        print(parsed)
        return
    sub, arg = parsed
    if sub == "list":
        print(list_text(session.skills))
        return
    if sub == "get":
        print(get_text(session.skills, arg))
        return
    if sub == "add":
        draft = prompt_mcp_server(session.skills)
        if draft is None:
            return
        print(add_server(session, draft).text)
        return
    actions = {
        "disable": disable_server,
        "enable": enable_server,
        "delete": delete_server,
    }
    print(actions[sub](session, arg).text)


def _handle_command(session, name: str, rest: str, *, answer_only: bool) -> bool:
    """Run one slash command at the plain prompt. True means quit."""
    handlers = {
        "help": lambda _rest: print(_PLAIN_HELP),
        "new": lambda _rest: _new_session(session, answer_only=answer_only),
        "resume": lambda _rest: _resume_session(session, answer_only=answer_only),
        "compact": lambda _rest: print(compact_session(session)),
        "export": lambda rest: _export_answers(session, rest),
        "details": lambda _rest: print(DETAILS_PLAIN),
        "mcp": lambda rest: _mcp_command(session, rest),
        "exit": lambda _rest: True,
    }
    return dispatch(name, rest, handlers, print) is True


def _print_debug(system: str | None, request: str) -> None:
    width = terminal_width()
    if system is not None:
        sys.stdout.write(f"\n{format_debug('System', system, width=width)}\n")
    sys.stdout.write(f"\n{format_debug('Request', request, width=width)}\n")
    sys.stdout.flush()


def _present(answer: str, reasoning: str, *, answer_only: bool) -> None:
    sys.stdout.write(
        format_reply(
            answer,
            reasoning,
            answer_only=answer_only,
            hold=False,
            width=terminal_width(),
        )
    )
    sys.stdout.flush()


class _LiveReply:
    def __init__(self, *, answer_only: bool) -> None:
        self.answer_only = answer_only
        self.saw = False
        self.reasoning = ""
        self.content = ""
        self._agent = False

    def __call__(self, kind: str, text: str) -> None:
        self.saw = True
        if kind == "reasoning":
            self.reasoning += text
            if self.answer_only:
                return
            sys.stdout.write(f"\x1b[2m{text}\x1b[0m")
            sys.stdout.flush()
            return
        if kind != "content":
            return
        self.content += text
        if not self.answer_only and not self._agent:
            if self.reasoning and not self.reasoning.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.write("\nAgent: ")
            self._agent = True
        sys.stdout.write(text)
        sys.stdout.flush()


def _finish_live(
    live: _LiveReply, answer: str, reasoning: str, *, answer_only: bool
) -> None:
    if not live.saw:
        _present(answer, reasoning, answer_only=answer_only)
        return
    if answer_only:
        if not live.content:
            sys.stdout.write(answer)
        shown = live.content or answer
        if not shown.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
        return
    if live.content:
        if not live.content.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
        return
    if live.reasoning and answer == live.reasoning:
        if not live.reasoning.endswith("\n"):
            sys.stdout.write("\n")
        sys.stdout.flush()
        return
    _present(answer, "", answer_only=False)


def _run_printed(session, text: str, *, show_tools: bool, answer_only: bool) -> None:
    live = _LiveReply(answer_only=answer_only)
    previous = getattr(session, "on_delta", None)
    previous_turn = getattr(session, "on_model_turn", None)
    session.on_delta = live
    if not answer_only:
        session.on_model_turn = _print_turn_heading
    start = len(getattr(session, "messages", []) or [])
    try:
        answer = run(text, session, show_tools=show_tools)
    finally:
        session.on_delta = previous
        session.on_model_turn = previous_turn
    reasoning = "" if answer_only else reply_reasoning(session, start, answer)
    _finish_live(live, answer, reasoning, answer_only=answer_only)


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    require_api_settings()
    show_tools = not args.answer_only
    use_tui = _tty() and not args.answer_only
    if not use_tui:
        _print_provider_warnings()
    chosen = resolve_model(args.model)
    try:
        session = Session(
            model=chosen.model,
            provider=chosen.provider,
            yolo=args.yolo,
            project=args.coding,
            coding=args.coding is not None,
            debug=args.debug and not args.answer_only,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    if getattr(session, "debug", False) and not use_tui:
        session.on_debug = _print_debug
    if args.query is not None:
        if use_tui:
            run_interactive(session, run, show_tools=show_tools, initial=args.query)
            return

        _print_session(session, answer_only=args.answer_only)
        _run_printed(
            session,
            args.query,
            show_tools=show_tools,
            answer_only=args.answer_only,
        )
        return

    if use_tui:
        run_interactive(session, run, show_tools=show_tools)
        return

    if not args.answer_only:
        print("🤖 Harnh3x")
        _print_session(session, answer_only=False)

    while True:
        try:
            user_input = input("\nYou: ").strip()
        except EOFError:
            break
        command = parse_command(user_input)
        if command is not None:
            if _handle_command(session, *command, answer_only=args.answer_only):
                break
            continue
        _run_printed(
            session,
            user_input,
            show_tools=show_tools,
            answer_only=args.answer_only,
        )


if __name__ == "__main__":
    main()
