"""Streamable HTTP and legacy SSE client for a remote MCP server."""

import json
import queue
import socket
import threading
import time
from urllib.parse import urljoin

from harnh3x.config import FETCH_MAX_BYTES, McpServer
from harnh3x.mcp.client import (
    HTTP_PROTOCOL,
    SSE_PROTOCOL,
    McpError,
    McpSession,
    rpc_result,
)
from harnh3x.mcp.http import (
    HttpResult,
    HttpStatus,
    check_url,
    exchange,
    iter_sse,
    same_origin,
)
from harnh3x.mcp.oauth import OAuthClient, insufficient_scope, parse_www_authenticate

_USER_AGENT = "harnh3x"


def _transport_order(name: str) -> tuple[str, ...]:
    if name == "http-only":
        return ("http",)
    if name == "sse-only":
        return ("sse",)
    if name == "sse-first":
        return ("sse", "http")
    return ("http", "sse")


def _can_fallback(kind: str, status: int, index: int, count: int) -> bool:
    if index != 0 or count < 2:
        return False
    if kind == "http" and status in {404, 405}:
        return True
    return kind == "sse" and status == 405


def _has_authorization(headers) -> bool:
    return any(key.lower() == "authorization" for key in headers)


def _wake_stream(result: HttpResult | None) -> None:
    """Unblock a reader parked on the SSE socket before that socket is closed.

    Closing the buffered response while another thread is inside read() waits
    on the same lock the read holds.
    """
    if result is None or result.connection is None:
        return
    sock = result.connection.sock
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        return


class RemoteClient(McpSession):
    def __init__(self, server: McpServer):
        super().__init__(server)
        self._auth = OAuthClient(server)
        self._mode = "http"
        self._session_id = ""
        self._ready = False
        self._interactive = 0
        self._stepped = False
        self._sse: HttpResult | None = None
        self._endpoint = ""
        self._inbox: queue.Queue = queue.Queue()
        self._reader: threading.Thread | None = None
        self._reader_error = ""
        self._endpoint_ready = threading.Event()
        self._reader_done = threading.Event()

    @property
    def protocol(self) -> str:
        if self._mode == "sse":
            return SSE_PROTOCOL
        return HTTP_PROTOCOL

    def alive(self) -> bool:
        if not self._ready:
            return False
        if self._mode == "sse":
            return self._reader is not None and self._reader.is_alive()
        return True

    def connect(self) -> None:
        self.close()
        self.server_info = {}
        self.instructions = ""
        self.tools = []
        self.resources = []
        self.protocol_version = ""
        self._session_id = ""
        self._interactive = 0
        self._stepped = False
        try:
            self._open_with_fallback()
            self._load_catalog()
            self._ready = True
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        session = self._session_id
        mode = self._mode
        self._ready = False
        self._session_id = ""
        self._stop_sse()
        if not session or mode != "http" or not self.server.url:
            return
        try:
            self._exchange(
                "DELETE",
                self.server.url,
                headers=self._headers(body=False, initialize=False, session=session),
                timeout=min(self.server.timeout, 5),
            )
        except McpError:
            return

    def call(self, name: str, args: dict) -> str:
        self._interactive = 0
        self._stepped = False
        return super().call(name, args)

    def _request(self, method: str, params: dict) -> object:
        return self._once(
            method,
            params,
            notify=False,
            auth_left=1,
            scope_left=1,
            session_left=1,
        )

    def _notify(self, method: str) -> None:
        self._once(method, {}, notify=True, auth_left=1, scope_left=0, session_left=1)

    def _once(
        self,
        method: str,
        params: dict,
        *,
        notify: bool,
        auth_left: int,
        scope_left: int,
        session_left: int,
    ) -> object:
        try:
            return self._raw(method, params, notify=notify)
        except HttpStatus as exc:
            if exc.status == 401 and auth_left and self._oauth_enabled():
                if not self._auth.refresh():
                    if self._interactive:
                        raise McpError("MCP server returned 401") from None
                    self._interactive += 1
                    self._auth.login(exc.www_authenticate)
                return self._once(
                    method,
                    params,
                    notify=notify,
                    auth_left=0,
                    scope_left=scope_left,
                    session_left=session_left,
                )
            if (
                exc.status == 403
                and scope_left
                and self._oauth_enabled()
                and not self._stepped
                and insufficient_scope(exc.www_authenticate)
            ):
                self._stepped = True
                scope = parse_www_authenticate(exc.www_authenticate).get("scope", "")
                self._auth.login(exc.www_authenticate, scope=scope)
                return self._once(
                    method,
                    params,
                    notify=notify,
                    auth_left=auth_left,
                    scope_left=0,
                    session_left=session_left,
                )
            if (
                exc.status == 404
                and session_left
                and self._session_id
                and method != "initialize"
                and not notify
            ):
                self._session_id = ""
                self._initialize()
                return self._once(
                    method,
                    params,
                    notify=notify,
                    auth_left=auth_left,
                    scope_left=scope_left,
                    session_left=0,
                )
            if exc.status in {404, 405} and not self._session_id:
                raise
            raise McpError(f"MCP server returned {exc.status}") from None

    def _raw(self, method: str, params: dict, *, notify: bool) -> object:
        if self._mode == "sse":
            return self._sse_send(method, params, notify=notify)
        return self._http_send(method, params, notify=notify)

    def _open_with_fallback(self) -> None:
        order = _transport_order(self.server.transport)
        last = 0
        for index, kind in enumerate(order):
            try:
                self._begin(kind)
                self._initialize()
                return
            except HttpStatus as exc:
                last = exc.status
                self._stop_sse()
                self._session_id = ""
                if exc.status == 401 and self._oauth_enabled() and kind == "sse":
                    if not self._auth.refresh():
                        if self._interactive:
                            raise McpError("MCP server returned 401") from None
                        self._interactive += 1
                        self._auth.login(exc.www_authenticate)
                    try:
                        self._begin(kind)
                        self._initialize()
                        return
                    except HttpStatus as again:
                        last = again.status
                        self._stop_sse()
                        self._session_id = ""
                if _can_fallback(kind, last, index, len(order)):
                    continue
                raise McpError(f"MCP server returned {last}") from None

    def _begin(self, kind: str) -> None:
        self._mode = kind
        self._stop_sse()
        if kind == "http":
            return
        self._inbox = queue.Queue()
        self._endpoint = ""
        self._reader_error = ""
        self._endpoint_ready = threading.Event()
        self._reader_done = threading.Event()
        result = self._exchange(
            "GET",
            self.server.url,
            headers=self._sse_headers(),
            timeout=self.server.timeout,
            stream=True,
        )
        if result.status in {401, 403, 404, 405} or result.response is None:
            status = result.status
            www = result.headers.get("www-authenticate", "")
            result.close()
            raise HttpStatus(status, www)
        if result.status != 200:
            status = result.status
            result.close()
            raise HttpStatus(status)
        self._sse = result
        self._reader = threading.Thread(target=self._pump, args=(result,), daemon=True)
        self._reader.start()
        if not self._endpoint_ready.wait(self.server.timeout):
            raise McpError("MCP server timed out")
        if not self._endpoint:
            raise McpError(self._reader_error or "MCP server closed the connection")

    def _stop_sse(self) -> None:
        result = self._sse
        self._sse = None
        _wake_stream(result)
        reader = self._reader
        self._reader = None
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=2)
        if result is not None:
            result.close()
        self._endpoint = ""
        self._endpoint_ready.set()

    def _pump(self, result: HttpResult) -> None:
        try:
            response = result.response
            connection = result.connection
            if response is None or connection is None:
                return
            for name, data in iter_sse(response, connection, FETCH_MAX_BYTES, None):
                self._on_sse(name, data)
        except McpError as exc:
            self._reader_error = str(exc)
        finally:
            self._reader_done.set()
            self._endpoint_ready.set()

    def _on_sse(self, name: str, data: str) -> None:
        if name == "endpoint" and not self._endpoint:
            target = urljoin(self.server.url, data.strip())
            check_url(target)
            if not same_origin(self.server.url, target):
                raise McpError("MCP server sent an endpoint on another host")
            self._endpoint = target
            self._endpoint_ready.set()
            return
        message = _json_message(data)
        if message is None:
            return
        if message.get("method") and "id" in message:
            self._reject(message)
            return
        self._inbox.put(message)

    def _http_send(self, method: str, params: dict, *, notify: bool) -> object:
        pending, body = self._payload(method, params, notify=notify)
        result = self._exchange(
            "POST",
            self.server.url,
            headers=self._headers(body=True, initialize=method == "initialize"),
            body=body,
            timeout=self.server.timeout,
            stream=True,
        )
        try:
            www = result.headers.get("www-authenticate", "")
            if result.status in {401, 403, 404, 405}:
                raise HttpStatus(result.status, www)
            if notify:
                if 200 <= result.status < 300:
                    return None
                raise HttpStatus(result.status, www)
            if method == "initialize":
                self._take_session(result.headers)
            media = result.headers.get("content-type", "")
            if "text/event-stream" in media and result.response is not None:
                handed = result
                result = None
                try:
                    return self._read_matching(handed, pending)
                finally:
                    handed.close()
            if not 200 <= result.status < 300:
                raise HttpStatus(result.status, www)
            return rpc_result(_object(result.body), pending)
        finally:
            if result is not None:
                result.close()

    def _sse_send(self, method: str, params: dict, *, notify: bool) -> object:
        if not self._endpoint:
            raise McpError("MCP server closed the connection")
        pending, body = self._payload(method, params, notify=notify)
        result = self._exchange(
            "POST",
            self._endpoint,
            headers=self._headers(body=True, initialize=False),
            body=body,
            timeout=self.server.timeout,
        )
        www = result.headers.get("www-authenticate", "")
        if result.status in {401, 403, 404, 405}:
            raise HttpStatus(result.status, www)
        if not 200 <= result.status < 300:
            raise HttpStatus(result.status, www)
        media = result.headers.get("content-type", "")
        if "application/json" in media and result.body.strip():
            if notify:
                return None
            return rpc_result(_object(result.body), pending)
        if notify:
            return None
        return self._wait_inbox(pending)

    def _payload(self, method: str, params: dict, *, notify: bool) -> tuple:
        if notify:
            payload = {"jsonrpc": "2.0", "method": method}
            return None, json.dumps(payload).encode()
        self._next_id += 1
        pending = self._next_id
        payload = {
            "jsonrpc": "2.0",
            "id": pending,
            "method": method,
            "params": params,
        }
        return pending, json.dumps(payload).encode()

    def _read_matching(self, result: HttpResult, pending: int | None) -> object:
        response = result.response
        connection = result.connection
        if response is None or connection is None or pending is None:
            raise McpError("MCP server closed the connection")
        deadline = time.monotonic() + self.server.timeout
        matched = None
        try:
            for _name, data in iter_sse(
                response, connection, FETCH_MAX_BYTES, deadline
            ):
                message = _json_message(data)
                if message is None:
                    continue
                if message.get("method") and "id" in message:
                    self._reject(message)
                    continue
                if message.get("id") == pending:
                    matched = message
                    break
        except HttpStatus:
            raise
        except McpError:
            self._ready = False
            raise
        if matched is None:
            self._ready = False
            raise McpError("MCP server closed the connection")
        return rpc_result(matched, pending)

    def _wait_inbox(self, pending: int) -> object:
        deadline = time.monotonic() + self.server.timeout
        while True:
            if self._reader_done.is_set() and self._inbox.empty():
                raise McpError(self._reader_error or "MCP server closed the connection")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpError("MCP server timed out")
            try:
                message = self._inbox.get(timeout=min(remaining, 0.2))
            except queue.Empty:
                continue
            if not isinstance(message, dict):
                continue
            if message.get("id") != pending:
                continue
            return rpc_result(message, pending)

    def _reject(self, message: dict) -> None:
        target = (
            self._endpoint
            if self._mode == "sse" and self._endpoint
            else self.server.url
        )
        payload = {
            "jsonrpc": "2.0",
            "id": message["id"],
            "error": {"code": -32601, "message": "Method not found"},
        }
        result = self._exchange(
            "POST",
            target,
            headers=self._headers(body=True, initialize=False),
            body=json.dumps(payload).encode(),
            timeout=self.server.timeout,
        )
        if result.status == 401:
            raise HttpStatus(401, result.headers.get("www-authenticate", ""))
        if not 200 <= result.status < 300:
            raise McpError(f"MCP server returned {result.status}")

    def _take_session(self, headers: dict[str, str]) -> None:
        session = headers.get("mcp-session-id", "")
        if not session:
            return
        if any(ord(char) < 0x21 or ord(char) > 0x7E for char in session):
            raise McpError("MCP server sent a bad session id")
        self._session_id = session

    def _headers(
        self, *, body: bool, initialize: bool, session: str | None = None
    ) -> dict[str, str]:
        headers = {
            "Accept": "application/json, text/event-stream",
            "User-Agent": _USER_AGENT,
        }
        if body:
            headers["Content-Type"] = "application/json"
        headers.update(self.server.headers)
        if self._mode == "http" and not initialize and self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        sid = self._session_id if session is None else session
        if self._mode == "http" and not initialize and sid:
            headers["MCP-Session-Id"] = sid
        if self._oauth_enabled() and not _has_authorization(headers):
            token = self._auth.bearer()
            if token:
                headers["Authorization"] = token
        return headers

    def _sse_headers(self) -> dict[str, str]:
        headers = {
            "Accept": "text/event-stream",
            "User-Agent": _USER_AGENT,
        }
        headers.update(self.server.headers)
        if self._oauth_enabled() and not _has_authorization(headers):
            token = self._auth.bearer()
            if token:
                headers["Authorization"] = token
        return headers

    def _exchange(self, *args, **kwargs) -> HttpResult:
        try:
            return exchange(*args, **kwargs)
        except McpError:
            self._ready = False
            raise

    def _oauth_enabled(self) -> bool:
        if not self.server.oauth.enabled:
            return False
        return not _has_authorization(self.server.headers)


def _object(body: bytes) -> dict:
    try:
        value = json.loads(body.decode("utf-8", "replace"))
    except json.JSONDecodeError as exc:
        raise McpError(f"MCP server sent invalid JSON: {exc}") from None
    if not isinstance(value, dict):
        raise McpError("MCP server sent a non-object message")
    return value


def _json_message(data: str) -> dict | None:
    text = data.strip()
    if not text.startswith("{"):
        return None
    return _object(text.encode())
