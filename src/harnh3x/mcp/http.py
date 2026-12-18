"""HTTP exchange for a remote MCP server.

Redirects stay on the same host. A response body stops at FETCH_MAX_BYTES.
"""

import http.client
import time
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

from harnh3x.config import FETCH_MAX_BYTES, FETCH_MAX_REDIRECTS
from harnh3x.mcp.client import McpError


class HttpStatus(McpError):
    def __init__(self, status: int, www_authenticate: str = ""):
        super().__init__(f"MCP server returned {status}")
        self.status = status
        self.www_authenticate = www_authenticate


@dataclass
class HttpResult:
    status: int
    headers: dict[str, str]
    body: bytes
    response: http.client.HTTPResponse | None = None
    connection: http.client.HTTPConnection | None = None

    def close(self) -> None:
        response = self.response
        connection = self.connection
        self.response = None
        self.connection = None
        if response is not None:
            response.close()
        if connection is not None:
            connection.close()


def check_url(url: str) -> None:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        raise McpError("blocked url scheme")
    if parsed.username or parsed.password:
        raise McpError("blocked url credentials")
    if not parsed.hostname:
        raise McpError("url host is required")
    try:
        port = parsed.port
    except ValueError:
        raise McpError("url port is invalid") from None
    if port is not None and not 1 <= port <= 65535:
        raise McpError("url port is invalid")


def same_origin(left: str, right: str) -> bool:
    return _origin(urlsplit(left)) == _origin(urlsplit(right))


def _origin(parsed) -> tuple[str, str, int]:
    try:
        port = parsed.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return (parsed.scheme.lower(), (parsed.hostname or "").lower(), port)


def exchange(
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout: float,
    stream: bool = False,
) -> HttpResult:
    check_url(url)
    current = url
    send_method = method
    send_body = body
    redirects = 0
    while True:
        parsed = urlsplit(current)
        connection = _connect(parsed, timeout)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"
        try:
            connection.request(
                send_method, target, body=send_body, headers=headers or {}
            )
            response = connection.getresponse()
        except TimeoutError:
            connection.close()
            raise McpError("MCP server timed out") from None
        except OSError as exc:
            connection.close()
            raise McpError(str(exc)) from None
        mapped = {key.lower(): value for key, value in response.headers.items()}
        if response.status in {301, 302, 303, 307, 308}:
            location = mapped.get("location")
            response.close()
            connection.close()
            if not location:
                raise McpError("MCP server redirected without a location")
            nxt = urljoin(current, location)
            check_url(nxt)
            if not same_origin(current, nxt):
                raise McpError("MCP server redirected to another host")
            redirects += 1
            if redirects > FETCH_MAX_REDIRECTS:
                raise McpError("MCP server redirected too many times")
            if response.status in {301, 302, 303} and send_method != "GET":
                send_method = "GET"
                send_body = None
            current = nxt
            continue
        media = mapped.get("content-type", "")
        if stream and "text/event-stream" in media:
            return HttpResult(response.status, mapped, b"", response, connection)
        try:
            payload = _read_capped(response, connection, FETCH_MAX_BYTES, timeout)
        finally:
            response.close()
            connection.close()
        return HttpResult(response.status, mapped, payload)


def _connect(parsed, timeout: float) -> http.client.HTTPConnection:
    host = parsed.hostname
    if parsed.scheme == "https":
        return http.client.HTTPSConnection(host, parsed.port or 443, timeout=timeout)
    return http.client.HTTPConnection(host, parsed.port or 80, timeout=timeout)


def _read_capped(response, connection, limit: int, timeout: float) -> bytes:
    if connection.sock is not None:
        connection.sock.settimeout(timeout)
    chunks = []
    total = 0
    while True:
        try:
            chunk = response.read1(65536)
        except TimeoutError:
            raise McpError("MCP server timed out") from None
        except OSError, http.client.IncompleteRead:
            raise McpError("MCP server closed the connection") from None
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if total > limit:
            raise McpError("MCP response exceeded the size limit")
        chunks.append(chunk)


def iter_sse(response, connection, limit: int, deadline: float | None):
    """Yield `(event, data)` from an SSE stream.

    A `deadline` of None keeps reading through socket timeouts so an idle
    session stream stays open. The byte cap applies to one event, not the
    whole life of the stream.
    """
    pending = ""
    while True:
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise McpError("MCP server timed out")
            if connection.sock is not None:
                connection.sock.settimeout(remaining)
        elif connection.sock is not None:
            connection.sock.settimeout(None)
        try:
            chunk = response.read1(65536)
        except TimeoutError:
            if deadline is None:
                continue
            raise McpError("MCP server timed out") from None
        except OSError, http.client.IncompleteRead:
            raise McpError("MCP server closed the connection") from None
        if not chunk:
            event = _sse_event(pending)
            if event is not None:
                yield event
            return
        pending += chunk.decode("utf-8", "replace")
        pending = pending.replace("\r\n", "\n")
        while "\n\n" in pending:
            block, pending = pending.split("\n\n", 1)
            if len(block.encode()) > limit:
                raise McpError("MCP response exceeded the size limit")
            event = _sse_event(block)
            if event is not None:
                yield event
        if len(pending.encode()) > limit:
            raise McpError("MCP response exceeded the size limit")


def _sse_event(block: str) -> tuple[str, str] | None:
    name = "message"
    data: list[str] = []
    for line in block.split("\n"):
        if not line or line.startswith(":"):
            continue
        if line.startswith("event:"):
            name = line[6:].strip()
            continue
        if line.startswith("data:"):
            value = line[5:].removeprefix(" ")
            data.append(value)
    if not data:
        return None
    return name, "\n".join(data)
