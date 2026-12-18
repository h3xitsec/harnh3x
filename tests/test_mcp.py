"""MCP stdio servers as skills."""

import asyncio
import json
import queue
import socket
import sys
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

from helpers import _FAKE_MCP, _banner_text, _mcp_server, _tool_names

from harnh3x import __version__, agent, config, skills
from harnh3x.mcp.client import upstream_problem
from harnh3x.skills import SkillRegistry
from harnh3x.tui import HarnessApp, StatusBar, WarningScreen
from harnh3x.tui.status import WARNING_STYLE


def test_mcp_handshake_at_start_keeps_schemas_out_until_load(tmp_path):
    server = _mcp_server(
        description="Browse and replay HTTP traffic in Caido.",
        instructions="Check scope first.\n",
    )
    registry = SkillRegistry(servers=(server,))
    try:
        client = registry._clients["caido"]
        assert client.alive()
        base_skills, base_tools, *_mcp = SkillRegistry().available_counts()
        assert _mcp == [0, 0, 0]
        assert registry.available_counts() == (base_skills, base_tools, 0, 1, 8)
        menu = registry.get_menu()
        assert "mcp:\n- caido: Browse and replay HTTP traffic in Caido." in menu
        assert menu.index("- tasks:") < menu.index("mcp:")
        assert _tool_names(registry.schemas()) == [
            "load_skill",
            "unload_skill",
            "task",
        ]

        loaded = registry.load_skill("caido")

        assert registry._clients["caido"] is client
        names = _tool_names(registry.schemas())
        assert names[0:2] == ["load_skill", "unload_skill"]
        assert "caido_list_requests" in names
        assert "caido_send_request" in names
        assert "caido_read_resource" in names
        assert registry.available_counts() == (base_skills, base_tools, 0, 1, 8)
        assert loaded.index("Browse and replay HTTP traffic in Caido.") < (
            loaded.index("Check scope first.\n\n# Fake\nUse HTTPQL.")
        )
        assert loaded.index("Use HTTPQL.") < loaded.index(
            "caido://project: Current project"
        )
        assert "[loaded: caido_list_requests" in registry.get_menu()
    finally:
        registry.close()


def test_mcp_tool_call_joins_text_and_reports_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "parent-secret")
    registry = SkillRegistry(
        servers=(_mcp_server(env={"CAIDO_ACCESS_TOKEN": "sekret", "FAKE_MCP": ""}),)
    )
    try:
        registry.load_skill("caido")
        client = registry._clients["caido"]
        assert client.argv == (sys.executable, _FAKE_MCP)
        assert "sekret" not in client.argv

        assert registry.execute("caido_list_requests", {}, tmp_path) == "alpha\nbeta"
        assert registry.execute("boom", {}, tmp_path) == "Error: nope"
        picture = registry.execute("picture", {}, tmp_path)
        assert picture == "Unsupported content type: image"
        wide = registry.execute("wide", {}, tmp_path)
        assert "truncated" in wide
        assert "narrow the request and call the tool again" in wide
        assert (
            registry.execute(
                "caido_read_resource", {"uri": "caido://project"}, tmp_path
            )
            == "project-body"
        )
        echo = json.loads(registry.execute("echo_env", {}, tmp_path))
        assert echo["token"] == "sekret"
        assert echo["openai"] is None
        assert "sekret" not in echo["argv"]

        dead = registry.execute("die", {}, tmp_path)
        assert dead.startswith("Error:")
        assert registry.execute("caido_list_requests", {}, tmp_path) == "alpha\nbeta"
    finally:
        registry.close()


def test_mcp_include_filters_schemas_and_collision_drops_the_server(tmp_path):
    included = SkillRegistry(servers=(_mcp_server(include=("caido_list_requests",)),))
    try:
        included.load_skill("caido")
        names = _tool_names(included.schemas())
        assert "caido_list_requests" in names
        assert "caido_send_request" not in names
        assert "caido_read_resource" in names
    finally:
        included.close()

    colliding = SkillRegistry(servers=(_mcp_server(env={"FAKE_MCP": "collide"}),))
    try:
        assert "caido" not in colliding.get_menu()
        assert "caido" not in colliding._clients
        assert colliding.warnings == [
            ("caido", "tool 'read_file' from 'caido' collides with an existing tool")
        ]
        failed = colliding.load_skill("caido")
        assert failed == "Error: Unknown skill 'caido'. Check the skill menu."
    finally:
        colliding.close()


def test_mcp_menu_line_comes_from_the_server_without_a_description(tmp_path):
    def menu_line(mode):
        registry = SkillRegistry(servers=(_mcp_server(env={"FAKE_MCP": mode}),))
        try:
            menu = registry.get_menu()
            loaded = registry.load_skill("caido")
        finally:
            registry.close()
        line = next(row for row in menu.splitlines() if row.startswith("- caido:"))
        return line, loaded

    described, loaded = menu_line("described")
    assert described == "- caido: Fake proxy traffic."
    assert "Use HTTPQL." in loaded
    assert "Caido" not in loaded

    instructed, _ = menu_line("")
    assert instructed == "- caido: Use HTTPQL."

    quiet, _ = menu_line("quiet")
    assert quiet == (
        "- caido: fake 1, 8 tools: caido_list_requests, caido_send_request, "
        "echo_env, boom, die, ..."
    )


def test_mcp_description_without_resources(tmp_path):
    registry = SkillRegistry(
        servers=(
            _mcp_server(
                "widgets",
                description="Widgets from the bench.",
                env={"FAKE_MCP": "no-resources"},
            ),
        )
    )
    try:
        loaded = registry.load_skill("widgets")
        assert "Widgets from the bench." in loaded
        assert "widgets_read_resource" not in _tool_names(registry.schemas())
        assert "caido_list_requests" in _tool_names(registry.schemas())
    finally:
        registry.close()


def test_unload_keeps_the_mcp_process_and_reset_stops_it(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MCP_SERVERS", (_mcp_server(),))
    session = agent.Session(workspace=tmp_path)
    registry = session.skills
    try:
        registry.load_skill("caido")
        client = registry._clients["caido"]
        assert client.alive()
        assert registry.unload_skill("caido") == "Unloaded skill 'caido'."
        assert client.alive()
        assert "caido_list_requests" not in _tool_names(registry.schemas())
        session.reset()
        assert not client.alive()
    finally:
        session.skills.close()


def test_one_exit_handler_closes_every_live_registry(monkeypatch):
    registered = []
    monkeypatch.setattr(skills.atexit, "register", registered.append)
    monkeypatch.setattr(skills, "_exit_registered", False)
    monkeypatch.setattr(skills, "_live_registries", skills.weakref.WeakSet())

    first = SkillRegistry(servers=(_mcp_server(),))
    second = SkillRegistry(servers=(_mcp_server(),))
    try:
        assert registered == [skills._close_live_registries]
        assert set(skills._live_registries) == {first, second}
        first.load_skill("caido")
        second.load_skill("caido")
        clients = [first._clients["caido"], second._clients["caido"]]
        assert all(client.alive() for client in clients)

        first.close()
        assert set(skills._live_registries) == {second}

        skills._close_live_registries()
        assert not any(client.alive() for client in clients)
        assert not skills._live_registries
    finally:
        first.close()
        second.close()


def test_missing_mcp_command_is_dropped_at_start(tmp_path):
    registry = SkillRegistry(
        servers=(_mcp_server(command="harnh3x-missing-mcp", args=()),)
    )
    try:
        assert "caido" not in registry.get_menu()
        assert registry.warnings == [
            ("caido", "command not found: harnh3x-missing-mcp")
        ]
        again = registry.load_skill("caido")
        assert again == "Error: Unknown skill 'caido'. Check the skill menu."
    finally:
        registry.close()


def test_server_that_cannot_restart_on_load_is_dropped(tmp_path):
    registry = SkillRegistry(servers=(_mcp_server(),))
    try:
        client = registry._clients["caido"]
        client.close()
        client.argv = ("harnh3x-missing-mcp",)
        failed = registry.load_skill("caido")
        assert failed.startswith("Error: command not found: ")
        assert failed.endswith("Skill 'caido' is no longer available.")
        assert "caido" not in registry.loaded_names()
        assert "caido" not in registry.get_menu()
        assert registry.warnings[0][0] == "caido"
    finally:
        registry.close()


def test_unreachable_mcp_url_is_omitted_and_a_server_without_one_stays(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    closed = SkillRegistry(
        servers=(_mcp_server(env={"CAIDO_URL": f"http://127.0.0.1:{port}"}),)
    )
    try:
        menu = closed.get_menu()
        assert "mcp:" not in menu
        assert "caido" not in menu
        assert "caido_list_requests" not in _tool_names(closed.schemas())
        assert closed.warnings == [
            ("caido", f"not accepting connections: http://127.0.0.1:{port}")
        ]
        base_skills, base_tools, *_mcp = SkillRegistry().available_counts()
        assert closed.available_counts() == (base_skills, base_tools, 0, 0, 0)
    finally:
        closed.close()

    plain = SkillRegistry(servers=(_mcp_server(description="Widgets."),))
    try:
        assert "- caido: Widgets." in plain.get_menu()
        assert plain.warnings == []
        assert plain.available_counts() == (base_skills, base_tools, 0, 1, 8)
    finally:
        plain.close()


def test_status_bar_warns_when_an_mcp_server_is_unavailable(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    session = agent.Session(workspace=tmp_path)
    session.skills.close()
    session.skills = SkillRegistry(servers=(_mcp_server(env={"CAIDO_URL": url}),))
    app = HarnessApp(session, lambda *args, **kwargs: "done", show_tools=True)

    async def drive():
        async with app.run_test(size=(80, 24)) as pilot:
            bar = app.query_one("#status", StatusBar)
            skills, tools, _custom, servers, _mcp_tools = (
                session.skills.available_counts()
            )
            assert servers == 0
            assert [segment.text for segment in bar.shown()] == [
                session.model,
                f"skills {skills}",
                f"tools {tools}",
                "⚠ 1",
                __version__,
            ]
            red = [
                segment.text
                for segment in bar.segments
                if segment.style == WARNING_STYLE
            ]
            assert red == ["⚠ 1"]
            assert "caido" not in _banner_text(app)
            box = app.query_one("#prompt-container")
            status_bar = app.query_one("#status")
            assert status_bar.region.y == box.region.bottom + 1
            assert status_bar.region.bottom == app.size.height
            await pilot.press("ctrl+w")
            await pilot.pause()
            assert isinstance(app.screen, WarningScreen)
            detail = str(app.screen.query_one("#warning-box").content)
            assert "caido" in detail
            assert url in detail
            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, WarningScreen)

    asyncio.run(drive())


def test_status_bar_counts_mcp_servers_and_tools_apart(tmp_path):
    session = agent.Session(workspace=tmp_path)
    session.skills.close()
    session.skills = SkillRegistry(servers=(_mcp_server(description="Widgets."),))
    app = HarnessApp(session, lambda *args, **kwargs: "done", show_tools=True)

    async def drive():
        async with app.run_test(size=(120, 24)):
            bar = app.query_one("#status", StatusBar)
            skills, tools, _custom, servers, mcp_tools = (
                session.skills.available_counts()
            )
            assert (servers, mcp_tools) == (1, 8)
            shown = [segment.text for segment in bar.shown()]
            assert shown[1:] == [
                f"skills {skills}",
                f"tools {tools}",
                "mcp 1 · 8 tools",
                __version__,
            ]

    asyncio.run(drive())


def test_mcp_content_length_frames_and_server_requests(tmp_path):
    framed = SkillRegistry(servers=(_mcp_server(env={"FAKE_MCP": "framed"}),))
    try:
        framed.load_skill("caido")
        assert framed.execute("caido_list_requests", {}, tmp_path) == "alpha\nbeta"
    finally:
        framed.close()

    asked = SkillRegistry(servers=(_mcp_server(env={"FAKE_MCP": "server-request"}),))
    try:
        asked.load_skill("caido")
        assert asked.execute("caido_list_requests", {}, tmp_path) == "alpha\nbeta"
    finally:
        asked.close()


def test_mcp_rejects_bad_frames_and_a_non_list_page(tmp_path):
    length = SkillRegistry(servers=(_mcp_server(env={"FAKE_MCP": "bad-length"}),))
    try:
        assert length.warnings == [("caido", "MCP server sent a bad Content-Length")]
        assert "caido" not in length.get_menu()
    finally:
        length.close()

    shape = SkillRegistry(servers=(_mcp_server(env={"FAKE_MCP": "non-object"}),))
    try:
        assert shape.warnings == [("caido", "MCP server sent a non-object message")]
    finally:
        shape.close()

    page = SkillRegistry(servers=(_mcp_server(env={"FAKE_MCP": "bad-tools"}),))
    try:
        assert page.warnings == [("caido", "tools/list returned no list")]
    finally:
        page.close()


def test_mcp_keeps_resource_text_and_names_unsupported_blocks(tmp_path):
    registry = SkillRegistry(servers=(_mcp_server(env={"FAKE_MCP": "bundle"}),))
    try:
        registry.load_skill("caido")
        assert registry.execute("caido_list_requests", {}, tmp_path) == (
            "inside\nUnsupported content type: resource, unknown"
        )
    finally:
        registry.close()


def test_mcp_closed_message_includes_stderr(tmp_path):
    registry = SkillRegistry(servers=(_mcp_server(env={"FAKE_MCP": "stderr"}),))
    try:
        registry.load_skill("caido")
        dead = registry.execute("die", {}, tmp_path)
        assert dead == "Error: MCP server closed: boom on stderr"
    finally:
        registry.close()


def test_upstream_problem_reports_a_bad_url_without_connecting():
    server = _mcp_server(
        env={"BARE": "http://", "COUNT": 1, "PORT": "https://example.com:99999"}
    )

    problem = upstream_problem(server)

    assert problem == (
        "not accepting connections: invalid URL, https://example.com (invalid port)"
    )


def _custom_skill(root, name, allowed):
    folder = root / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Custom {name}.\n"
        f"allowed-tools: {allowed}\n---\n\nUse it.\n"
    )


def test_custom_skill_uses_mcp_tools_by_server_name(tmp_path):
    root = tmp_path / "skills"
    _custom_skill(root, "triage", "read_file caido:caido_list_requests")
    _custom_skill(root, "everything", "caido:* caido:boom")
    registry = SkillRegistry(servers=(_mcp_server(),), custom_dir=root)
    try:
        assert registry.warnings == []
        assert registry.available_counts()[2:] == (2, 1, 8)
        menu = registry.get_menu()
        assert menu.index("custom:") < menu.index("mcp:")

        loaded = registry.load_skill("triage")
        assert loaded.startswith(
            "Loaded skill 'triage' with 2 tools: read_file, caido_list_requests"
        )
        assert _tool_names(registry.schemas()) == [
            "load_skill",
            "unload_skill",
            "task",
            "read_file",
            "caido_list_requests",
        ]
        assert registry.execute("caido_list_requests", {}, tmp_path) == "alpha\nbeta"
        blocked = registry.execute("boom", {}, tmp_path)
        assert "It is in skills: everything, caido." in blocked

        everything = registry.load_skill("everything")
        assert "with 8 tools" in everything
        assert registry.execute("boom", {}, tmp_path) == "Error: nope"
        assert (
            registry.execute(
                "caido_read_resource", {"uri": "caido://project"}, tmp_path
            )
            == "project-body"
        )

        both = registry.load_skill("caido")
        assert both.startswith("Loaded skill 'caido' with 8 tools")
        names = _tool_names(registry.schemas())
        assert len(names) == len(set(names))
        assert registry.execute("caido_list_requests", {}, tmp_path) == "alpha\nbeta"
    finally:
        registry.close()


def test_custom_skill_with_a_missing_mcp_tool_or_server_is_skipped(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    root = tmp_path / "skills"
    _custom_skill(root, "excluded", "caido:caido_send_request")
    _custom_skill(root, "offline", "widgets:*")
    _custom_skill(root, "works", "caido:caido_list_requests")
    registry = SkillRegistry(
        servers=(
            _mcp_server(exclude=("caido_send_request",)),
            _mcp_server("widgets", env={"CAIDO_URL": f"http://127.0.0.1:{port}"}),
        ),
        custom_dir=root,
    )
    try:
        assert dict(registry.warnings) == {
            "widgets": f"not accepting connections: http://127.0.0.1:{port}",
            "excluded": (
                "skill 'excluded' lists 'caido:caido_send_request', "
                "which MCP server 'caido' does not offer"
            ),
            "offline": (
                "skill 'offline' needs MCP server 'widgets', which is unavailable"
            ),
        }
        menu = registry.get_menu()
        assert "- works:" in menu
        assert "- excluded:" not in menu
        assert "- offline:" not in menu
    finally:
        registry.close()


def test_custom_skill_reports_a_dropped_mcp_server(tmp_path):
    root = tmp_path / "skills"
    _custom_skill(root, "triage", "caido:caido_list_requests")
    registry = SkillRegistry(servers=(_mcp_server(),), custom_dir=root)
    try:
        registry.load_skill("triage")
        client = registry._clients["caido"]
        client.close()
        client.argv = ("harnh3x-missing-mcp",)
        assert registry.load_skill("caido").startswith("Error: command not found")

        assert registry.execute("caido_list_requests", {}, tmp_path) == (
            "Error: MCP server 'caido' is no longer available"
        )
        registry.unload_skill("triage")
        assert registry.load_skill("triage") == (
            "Error: skill 'triage' needs MCP server 'caido', "
            "which is no longer available."
        )
    finally:
        registry.close()


def test_status_bar_counts_custom_skills_apart(tmp_path):
    root = tmp_path / "skills"
    _custom_skill(root, "triage", "read_file caido:caido_list_requests")
    session = agent.Session(workspace=tmp_path / "work")
    session.skills.close()
    session.skills = SkillRegistry(
        servers=(_mcp_server(description="Widgets."),), custom_dir=root
    )
    app = HarnessApp(session, lambda *args, **kwargs: "done", show_tools=True)

    async def drive():
        async with app.run_test(size=(160, 24)):
            bar = app.query_one("#status", StatusBar)
            skills, tools, custom, *_mcp = session.skills.available_counts()
            assert custom == 1
            shown = [segment.text for segment in bar.shown()]
            assert shown[1:4] == [
                f"skills {skills}+1",
                f"tools {tools}",
                "mcp 1 · 8 tools",
            ]

    asyncio.run(drive())


_PING = {
    "name": "ping",
    "description": "Ping",
    "inputSchema": {"type": "object", "properties": {}},
}


class _Hub:
    def __init__(self):
        self.legacy = False
        self.sse_body = False
        self.auth = False
        self.bad_version = False
        self.redirect = False
        self.expire = False
        self.fail_token = False
        self.step_up = False
        self.no_register = False
        self.stop = False
        self.seen = []
        self.grants = []
        self.token_fields = []
        self.registered = 0
        self.sessions = 0
        self.expired_once = False
        self.stepped = False
        self.tokens = set()
        self.messages = queue.Queue()


class _RemoteHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        return

    def do_GET(self):
        hub = self.server.hub
        path = urlsplit(self.path).path
        if hub.legacy and path == "/mcp":
            self._legacy_stream(hub)
            return
        if path == "/authorize":
            self._authorize()
            return
        if path == "/.well-known/oauth-protected-resource/mcp":
            self._json(
                {
                    "resource": self._origin() + "/mcp",
                    "authorization_servers": [self._origin()],
                    "scopes_supported": ["read"],
                }
            )
            return
        if path == "/.well-known/oauth-authorization-server":
            body = {
                "authorization_endpoint": self._origin() + "/authorize",
                "token_endpoint": self._origin() + "/token",
                "code_challenge_methods_supported": ["S256"],
            }
            if not hub.no_register:
                body["registration_endpoint"] = self._origin() + "/register"
            self._json(body)
            return
        self._send(404, b"")

    def do_POST(self):
        hub = self.server.hub
        path = urlsplit(self.path).path
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if path == "/register":
            hub.registered += 1
            self._json({"client_id": "dyn-client"}, status=201)
            return
        if path == "/token":
            self._token(hub, raw)
            return
        if path == "/messages":
            self._enqueue(hub, raw)
            self._send(202, b"")
            return
        if path != "/mcp":
            self._send(404, b"")
            return
        if hub.redirect:
            self.send_response(302)
            self.send_header("Location", "https://example.com/mcp")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if hub.legacy:
            self._send(404, b"")
            return
        if hub.auth and not self._allowed(hub):
            self._send(
                401,
                b"",
                extra={"WWW-Authenticate": 'Bearer scope="read"'},
            )
            return
        self._mcp(hub, raw)

    def do_DELETE(self):
        self._send(200, b"")

    def _allowed(self, hub):
        header = self.headers.get("Authorization", "")
        token = header.removeprefix("Bearer ").strip()
        return bool(token) and token in hub.tokens

    def _mcp(self, hub, raw: bytes) -> None:
        payload = json.loads(raw.decode() or "{}")
        hub.seen.append(
            {
                "method": payload.get("method"),
                "session": self.headers.get("MCP-Session-Id"),
                "protocol": self.headers.get("MCP-Protocol-Version"),
                "authorization": self.headers.get("Authorization"),
                "params": payload.get("params"),
            }
        )
        if payload.get("id") is None:
            self._send(202, b"")
            return
        if (
            hub.expire
            and payload.get("method") == "tools/call"
            and not hub.expired_once
        ):
            hub.expired_once = True
            self._send(404, b"")
            return
        if hub.step_up and payload.get("method") == "tools/call" and not hub.stepped:
            hub.stepped = True
            self._send(
                403,
                b"",
                extra={
                    "WWW-Authenticate": (
                        'Bearer error="insufficient_scope", scope="write"'
                    )
                },
            )
            return
        message = _rpc(payload, hub)
        if hub.sse_body and payload.get("method") == "tools/call":
            encoded = json.dumps(message).encode()
            body = b"event: message\ndata: " + encoded + b"\n\n"
            self._send(200, body, "text/event-stream")
            return
        extra = {}
        if payload.get("method") == "initialize":
            hub.sessions += 1
            extra["MCP-Session-Id"] = f"sess-{hub.sessions}"
        self._send(200, json.dumps(message).encode(), extra=extra)

    def _enqueue(self, hub, raw: bytes) -> None:
        payload = json.loads(raw.decode() or "{}")
        hub.seen.append({"method": payload.get("method"), "session": None})
        if payload.get("id") is None:
            return
        hub.messages.put(json.dumps(_rpc(payload, hub)).encode())

    def _legacy_stream(self, hub) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self._chunk(b"event: endpoint\ndata: /messages\n\n")
        while not hub.stop:
            try:
                item = hub.messages.get(timeout=0.1)
            except queue.Empty:
                continue
            self._chunk(b"event: message\ndata: " + item + b"\n\n")

    def _authorize(self) -> None:
        query = parse_qs(urlsplit(self.path).query)
        redirect = query.get("redirect_uri", [""])[0]
        state = query.get("state", [""])[0]
        location = redirect
        location += "&" if "?" in redirect else "?"
        location += urlencode({"code": "auth-code", "state": state})
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _token(self, hub, raw: bytes) -> None:
        fields = parse_qs(raw.decode())
        hub.grants.append(fields.get("grant_type", [""])[0])
        hub.token_fields.append(fields)
        if hub.fail_token:
            body = b'{"error":"invalid_grant","access_token":"sekret-token"}'
            self._send(400, body, "application/json")
            return
        kind = fields.get("grant_type", [""])[0]
        token = "token-2" if kind == "refresh_token" else "token-1"
        hub.tokens.add(token)
        self._json(
            {
                "access_token": token,
                "refresh_token": "refresh-1",
                "expires_in": 3600,
                "token_type": "Bearer",
            }
        )

    def _json(self, payload, status: int = 200) -> None:
        self._send(status, json.dumps(payload).encode(), "application/json")

    def _send(
        self,
        status: int,
        body: bytes,
        content_type: str = "text/plain",
        extra=None,
    ) -> None:
        self.send_response(status)
        if body or content_type != "text/plain":
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _chunk(self, data: bytes) -> None:
        self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
        self.wfile.flush()

    def _origin(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"


def _rpc(payload: dict, hub: _Hub) -> dict:
    pending = payload.get("id")
    method = payload.get("method")
    if method == "initialize":
        version = "1999-01-01" if hub.bad_version else "2025-03-26"
        if hub.legacy:
            version = "2024-11-05"
        result = {
            "protocolVersion": version,
            "capabilities": {},
            "serverInfo": {"name": "remote", "version": "1"},
            "instructions": "Use ping.",
        }
    elif method == "tools/list":
        result = {"tools": [_PING]}
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "pong"}]}
    else:
        return {
            "jsonrpc": "2.0",
            "id": pending,
            "error": {"code": -32601, "message": "Method not found"},
        }
    return {"jsonrpc": "2.0", "id": pending, "result": result}


def _serve(hub: _Hub):
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _RemoteHandler)
    httpd.hub = hub
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


def _stop(httpd, hub: _Hub) -> None:
    hub.stop = True
    httpd.shutdown()
    httpd.server_close()


def _url(httpd) -> str:
    return f"http://127.0.0.1:{httpd.server_address[1]}/mcp"


def _remote(url: str, **kwargs):
    return config.McpServer(name="remote", url=url, timeout=5, **kwargs)


def _open_browser(opened):
    def opener(url):
        opened.append(url)
        urllib.request.urlopen(url, timeout=5)
        return True

    return opener


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_remote_http_lists_tools_and_retries_a_dead_session(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    hub = _Hub()
    hub.expire = True
    hub.sse_body = True
    httpd = _serve(hub)
    try:
        registry = SkillRegistry(
            servers=(_remote(_url(httpd), description="Remote tools."),)
        )
        try:
            assert "mcp:\n- remote: Remote tools." in registry.get_menu()
            registry.load_skill("remote")
            assert registry.execute("ping", {}, tmp_path) == "pong"
            initialize = next(
                item for item in hub.seen if item["method"] == "initialize"
            )
            assert initialize["params"]["protocolVersion"] == "2025-11-25"
            listed = next(item for item in hub.seen if item["method"] == "tools/list")
            assert listed["protocol"] == "2025-03-26"
            assert listed["session"] == "sess-1"
            calls = [item for item in hub.seen if item["method"] == "tools/call"]
            assert calls[0]["session"] == "sess-1"
            assert calls[1]["session"] == "sess-2"
        finally:
            registry.close()
    finally:
        _stop(httpd, hub)


def test_remote_http_falls_back_to_sse(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    hub = _Hub()
    hub.legacy = True
    httpd = _serve(hub)
    try:
        registry = SkillRegistry(servers=(_remote(_url(httpd)),))
        try:
            registry.load_skill("remote")
            assert registry.execute("ping", {}, tmp_path) == "pong"
            assert any(item["method"] == "tools/list" for item in hub.seen)
        finally:
            registry.close()
    finally:
        _stop(httpd, hub)


def test_remote_oauth_signs_in_refreshes_and_steps_up(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    opened = []
    monkeypatch.setattr("webbrowser.open", _open_browser(opened))
    hub = _Hub()
    hub.auth = True
    hub.step_up = True
    httpd = _serve(hub)
    try:
        server = _remote(
            _url(httpd),
            oauth=config.OAuthSettings(redirect_port=_free_port(), timeout=10),
        )
        registry = SkillRegistry(servers=(server,))
        try:
            assert registry.warnings == []
            registry.load_skill("remote")
            assert "code_challenge_method=S256" in opened[0]
            assert "resource=" in opened[0]
            assert "scope=read" in opened[0]
            assert hub.registered == 1
            folder = tmp_path / "mcp-auth"
            tokens = next(folder.glob("*_tokens.json"))
            client = next(folder.glob("*_client.json"))
            assert tokens.stat().st_mode & 0o777 == 0o600
            assert client.stat().st_mode & 0o777 == 0o600
            saved = json.loads(tokens.read_text())
            saved["expires_at"] = 0
            tokens.write_text(json.dumps(saved))
            assert registry.execute("ping", {}, tmp_path) == "pong"
            assert "refresh_token" in hub.grants
            assert "scope=write" in opened[1]
            registry.close()
            again = SkillRegistry(servers=(server,))
            try:
                assert len(opened) == 2
                assert hub.registered == 1
            finally:
                again.close()
        finally:
            registry.close()
    finally:
        _stop(httpd, hub)


def test_remote_oauth_failure_does_not_echo_the_token(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr("webbrowser.open", _open_browser([]))
    hub = _Hub()
    hub.auth = True
    hub.fail_token = True
    httpd = _serve(hub)
    try:
        registry = SkillRegistry(
            servers=(
                _remote(
                    _url(httpd),
                    oauth=config.OAuthSettings(redirect_port=_free_port(), timeout=10),
                ),
            )
        )
        try:
            assert registry._clients == {}
            assert "sekret-token" not in json.dumps(registry.warnings)
            assert "rejected the token request" in registry.warnings[0][1]
        finally:
            registry.close()
    finally:
        _stop(httpd, hub)


def test_remote_static_client_id_skips_registration(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    monkeypatch.setattr("webbrowser.open", _open_browser([]))
    hub = _Hub()
    hub.auth = True
    hub.no_register = True
    httpd = _serve(hub)
    try:
        registry = SkillRegistry(
            servers=(
                _remote(
                    _url(httpd),
                    oauth=config.OAuthSettings(
                        client_id="static-client",
                        redirect_port=_free_port(),
                        timeout=10,
                    ),
                ),
            )
        )
        try:
            registry.load_skill("remote")
            assert hub.registered == 0
            assert hub.token_fields[0]["client_id"] == ["static-client"]
            assert registry.execute("ping", {}, tmp_path) == "pong"
        finally:
            registry.close()
    finally:
        _stop(httpd, hub)


def test_remote_oauth_false_does_not_open_a_browser(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    opened = []
    monkeypatch.setattr("webbrowser.open", _open_browser(opened))
    hub = _Hub()
    hub.auth = True
    httpd = _serve(hub)
    try:
        registry = SkillRegistry(
            servers=(_remote(_url(httpd), oauth=config.OAuthSettings(enabled=False)),)
        )
        try:
            assert opened == []
            assert "401" in registry.warnings[0][1]
        finally:
            registry.close()
    finally:
        _stop(httpd, hub)


def test_remote_authorization_header_is_sent(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    opened = []
    monkeypatch.setattr("webbrowser.open", _open_browser(opened))
    hub = _Hub()
    hub.auth = True
    hub.tokens.add("fixed")
    httpd = _serve(hub)
    try:
        registry = SkillRegistry(
            servers=(_remote(_url(httpd), headers={"Authorization": "Bearer fixed"}),)
        )
        try:
            registry.load_skill("remote")
            assert opened == []
            assert registry.execute("ping", {}, tmp_path) == "pong"
        finally:
            registry.close()
    finally:
        _stop(httpd, hub)


def test_remote_redirect_to_another_host_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "BASE_DIR", tmp_path)
    hub = _Hub()
    hub.redirect = True
    httpd = _serve(hub)
    try:
        registry = SkillRegistry(servers=(_remote(_url(httpd)),))
        try:
            assert "another host" in registry.warnings[0][1]
        finally:
            registry.close()
    finally:
        _stop(httpd, hub)


def test_remote_url_that_is_down_is_omitted():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = config.McpServer(name="remote", url=f"http://127.0.0.1:{port}", timeout=5)
    registry = SkillRegistry(servers=(server,))
    try:
        assert "remote" not in registry._clients
        assert "not accepting connections" in registry.warnings[0][1]
    finally:
        registry.close()


def test_www_authenticate_and_metadata_urls():
    from harnh3x.mcp.oauth import (
        authorization_server_urls,
        canonical_resource,
        parse_www_authenticate,
        resource_metadata_urls,
    )

    header = (
        'Bearer realm="mcp", resource_metadata="https://mcp.example/meta", '
        'scope="read write", error="insufficient_scope"'
    )
    parsed = parse_www_authenticate(header)
    assert parsed["resource_metadata"] == "https://mcp.example/meta"
    assert parsed["scope"] == "read write"
    assert parsed["error"] == "insufficient_scope"
    assert resource_metadata_urls("https://example.com/mcp") == [
        "https://example.com/.well-known/oauth-protected-resource/mcp",
        "https://example.com/.well-known/oauth-protected-resource",
    ]
    assert authorization_server_urls("https://auth.example/tenant") == [
        "https://auth.example/.well-known/oauth-authorization-server/tenant",
        "https://auth.example/.well-known/openid-configuration/tenant",
        "https://auth.example/tenant/.well-known/openid-configuration",
    ]
    assert (
        canonical_resource("HTTPS://MCP.Example:443/mcp/") == "https://mcp.example/mcp"
    )


def test_disabled_mcp_server_is_not_started():
    registry = SkillRegistry(servers=(_mcp_server(enabled=False),))
    try:
        assert registry.skill_tools("caido") is None
        assert registry.warnings == []
        assert "caido" not in registry.get_menu()
    finally:
        registry.close()


def test_attach_and_detach_one_mcp_server():
    registry = SkillRegistry()
    try:
        assert registry.attach(_mcp_server()) is None
        assert "caido_list_requests" in (registry.skill_tools("caido") or ())
        details = registry.skill_tool_details("caido") or ()
        assert ("caido_list_requests", "List requests") in details
        assert "- caido:" in registry.get_menu()
        registry.load_skill("caido")
        registry.detach("caido")
        assert registry.skill_tools("caido") is None
        assert "caido" not in registry.loaded_names()
        assert registry.warnings == []
        assert "- caido:" not in registry.get_menu()
    finally:
        registry.close()


def test_attach_reports_a_missing_command():
    registry = SkillRegistry()
    try:
        reason = registry.attach(_mcp_server(command="missing-mcp-binary", args=()))
        assert reason is not None
        assert "not found" in reason
        assert registry.skill_tools("caido") is None
        assert registry.warnings
    finally:
        registry.close()
