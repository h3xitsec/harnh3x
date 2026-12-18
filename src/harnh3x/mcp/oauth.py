"""OAuth 2.1 sign-in for a remote MCP server.

Tokens and dynamic client registrations are stored under BASE_DIR/mcp-auth
with mode 0600. Error text never includes tokens, codes, or refresh tokens.
"""

import base64
import hashlib
import json
import os
import secrets
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

from harnh3x.config import McpServer
from harnh3x.mcp.client import McpError
from harnh3x.mcp.http import check_url, exchange

_CALLBACK_PATH = "/oauth/callback"
_PORT_MIN = 3335
_PORT_MAX = 49150
_PORT_TRIES = 8
_REFRESH_SKEW = 60


def parse_www_authenticate(value: str) -> dict[str, str]:
    if not isinstance(value, str):
        return {}
    text = value.strip()
    if not text:
        return {}
    parts = text.split(None, 1)
    rest = text
    if parts and "=" not in parts[0]:
        rest = parts[1] if len(parts) > 1 else ""
    params: dict[str, str] = {}
    index = 0
    length = len(rest)
    while index < length:
        while index < length and rest[index] in " ,":
            index += 1
        if index >= length:
            break
        start = index
        while index < length and rest[index] not in " =":
            index += 1
        key = rest[start:index].strip().lower()
        while index < length and rest[index] == " ":
            index += 1
        if not key or index >= length or rest[index] != "=":
            break
        index += 1
        while index < length and rest[index] == " ":
            index += 1
        if index < length and rest[index] == '"':
            index += 1
            chars: list[str] = []
            while index < length and rest[index] != '"':
                if rest[index] == "\\" and index + 1 < length:
                    index += 1
                chars.append(rest[index])
                index += 1
            if index < length and rest[index] == '"':
                index += 1
            params[key] = "".join(chars)
            continue
        start = index
        while index < length and rest[index] != ",":
            index += 1
        params[key] = rest[start:index].strip()
    return params


def insufficient_scope(header: str) -> bool:
    return parse_www_authenticate(header).get("error") == "insufficient_scope"


def canonical_resource(url: str) -> str:
    parsed = urlsplit(url)
    path = parsed.path or ""
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")
    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = host
    if port is not None:
        default = 443 if parsed.scheme == "https" else 80
        if port != default:
            netloc = f"{host}:{port}"
    return urlunsplit((parsed.scheme.lower(), netloc, path, "", ""))


def resource_metadata_urls(mcp_url: str) -> list[str]:
    parsed = urlsplit(mcp_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path or ""
    urls = []
    if path and path != "/":
        urls.append(f"{origin}/.well-known/oauth-protected-resource/{path.lstrip('/')}")
    urls.append(f"{origin}/.well-known/oauth-protected-resource")
    return urls


def authorization_server_urls(issuer: str) -> list[str]:
    parsed = urlsplit(issuer)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    if path:
        return [
            f"{origin}/.well-known/oauth-authorization-server{path}",
            f"{origin}/.well-known/openid-configuration{path}",
            f"{origin}{path}/.well-known/openid-configuration",
        ]
    return [
        f"{origin}/.well-known/oauth-authorization-server",
        f"{origin}/.well-known/openid-configuration",
    ]


def _auth_dir() -> Path:
    from harnh3x import config

    return Path(config.BASE_DIR) / "mcp-auth"


def _storage_id(server: McpServer) -> str:
    material = json.dumps(
        {
            "url": server.url,
            "headers": sorted(server.headers.items()),
            "client_id": server.oauth.client_id,
        },
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode()).hexdigest()


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


def _require_https(url: str) -> None:
    check_url(url)
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        return
    if parsed.scheme == "http" and host in {"127.0.0.1", "localhost", "::1"}:
        return
    raise McpError("authorization server must use https")


class _Callback(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        parsed = urlsplit(self.path)
        if parsed.path != _CALLBACK_PATH:
            self._page(404, "Not found.")
            return
        query = parse_qs(parsed.query)
        state = query.get("state", [""])[0]
        expected = getattr(self.server, "expected_state", "")
        if not secrets.compare_digest(state, expected):
            self.server.error = "oauth state did not match"
            self._page(400, "Sign-in failed.")
            return
        if query.get("error"):
            self.server.error = "oauth sign-in was denied"
            self._page(400, "Sign-in failed.")
            return
        code = query.get("code", [""])[0]
        if not code:
            self.server.error = "oauth sign-in returned no code"
            self._page(400, "Sign-in failed.")
            return
        self.server.code = code
        self._page(200, "Signed in. You can close this window.")

    def _page(self, status: int, text: str) -> None:
        body = ("<!DOCTYPE html><html><body><p>" + text + "</p></body></html>").encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt: str, *args) -> None:
        return


class OAuthClient:
    def __init__(self, server: McpServer):
        self.server = server
        self._dir = _auth_dir()
        self._key = _storage_id(server)

    def bearer(self) -> str | None:
        tokens = self._read(self._token_path())
        if tokens is None:
            return None
        if (
            _expiring(tokens)
            and isinstance(tokens.get("refresh_token"), str)
            and self.refresh()
        ):
            tokens = self._read(self._token_path()) or tokens
        access = tokens.get("access_token") if tokens else None
        if not isinstance(access, str) or not access:
            return None
        return f"Bearer {access}"

    def refresh(self) -> bool:
        tokens = self._read(self._token_path())
        if tokens is None:
            return False
        refresh = tokens.get("refresh_token")
        endpoint = tokens.get("token_endpoint")
        if not isinstance(refresh, str) or not refresh:
            return False
        if not isinstance(endpoint, str) or not endpoint:
            return False
        client_id, client_secret = self._saved_client()
        if not client_id:
            return False
        fields = {
            "grant_type": "refresh_token",
            "refresh_token": refresh,
            "client_id": client_id,
            "resource": canonical_resource(self.server.url),
        }
        if client_secret:
            fields["client_secret"] = client_secret
        try:
            payload = self._token(endpoint, fields)
        except McpError:
            return False
        self._store_tokens(payload, endpoint, client_id, refresh)
        return True

    def login(self, challenge: str, *, scope: str | None = None) -> None:
        resource_doc = self._resource_metadata(challenge)
        servers = resource_doc.get("authorization_servers")
        if (
            not isinstance(servers, list)
            or not servers
            or not isinstance(servers[0], str)
        ):
            raise McpError("protected resource metadata has no authorization server")
        metadata = self._server_metadata(servers[0])
        methods = metadata.get("code_challenge_methods_supported")
        if not isinstance(methods, list) or "S256" not in methods:
            raise McpError("authorization server does not support PKCE S256")
        authorization = metadata.get("authorization_endpoint")
        token_endpoint = metadata.get("token_endpoint")
        if not isinstance(authorization, str) or not isinstance(token_endpoint, str):
            raise McpError("authorization server metadata is incomplete")
        _require_https(authorization)
        _require_https(token_endpoint)
        chosen = scope
        if chosen is None:
            chosen = _select_scope(challenge, resource_doc, self.server.oauth.scope)
        verifier, challenge_code = _pkce()
        state = secrets.token_urlsafe(32)
        httpd, port = self._bind_callback(state)
        redirect = f"http://127.0.0.1:{port}{_CALLBACK_PATH}"
        try:
            client_id, client_secret = self._client(metadata, redirect, token_endpoint)
            query = {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect,
                "code_challenge": challenge_code,
                "code_challenge_method": "S256",
                "resource": canonical_resource(self.server.url),
                "state": state,
            }
            if chosen:
                query["scope"] = chosen
            url = authorization
            url += "&" if "?" in authorization else "?"
            url += urlencode(query)
            code = self._wait(httpd, url)
            fields = {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect,
                "client_id": client_id,
                "code_verifier": verifier,
                "resource": canonical_resource(self.server.url),
            }
            if client_secret:
                fields["client_secret"] = client_secret
            payload = self._token(token_endpoint, fields)
            self._store_tokens(payload, token_endpoint, client_id, "")
        finally:
            httpd.server_close()

    def _resource_metadata(self, challenge: str) -> dict:
        pointed = parse_www_authenticate(challenge).get("resource_metadata", "")
        if pointed:
            check_url(pointed)
            status, doc = self._get_json(pointed)
            if status != 200 or not isinstance(doc, dict):
                raise McpError("protected resource metadata was not found")
            return doc
        last = "protected resource metadata was not found"
        for url in resource_metadata_urls(self.server.url):
            status, doc = self._get_json(url)
            if status == 200 and isinstance(doc, dict):
                return doc
            if status not in {404, 405}:
                last = f"protected resource metadata returned {status}"
        raise McpError(last)

    def _server_metadata(self, issuer: str) -> dict:
        check_url(issuer)
        for url in authorization_server_urls(issuer):
            status, doc = self._get_json(url)
            if status == 200 and isinstance(doc, dict):
                return doc
        raise McpError("authorization server metadata was not found")

    def _client(
        self, metadata: dict, redirect: str, token_endpoint: str
    ) -> tuple[str, str]:
        if self.server.oauth.client_id:
            return self.server.oauth.client_id, self.server.oauth.client_secret
        saved = self._read(self._client_path())
        if (
            saved
            and saved.get("redirect_uri") == redirect
            and isinstance(saved.get("client_id"), str)
        ):
            secret = saved.get("client_secret")
            return saved["client_id"], secret if isinstance(secret, str) else ""
        endpoint = metadata.get("registration_endpoint")
        if not isinstance(endpoint, str) or not endpoint:
            raise McpError("oauth.client_id is required")
        _require_https(endpoint)
        status, doc = self._post_json(
            endpoint,
            {
                "client_name": "harnh3x",
                "redirect_uris": [redirect],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "token_endpoint_auth_method": "none",
            },
        )
        if status not in {200, 201} or not isinstance(doc, dict):
            raise McpError("dynamic client registration failed")
        client_id = doc.get("client_id")
        if not isinstance(client_id, str) or not client_id:
            raise McpError("dynamic client registration failed")
        secret = doc.get("client_secret")
        secret = secret if isinstance(secret, str) else ""
        self._write(
            self._client_path(),
            {
                "client_id": client_id,
                "client_secret": secret,
                "redirect_uri": redirect,
                "token_endpoint": token_endpoint,
            },
        )
        return client_id, secret

    def _saved_client(self) -> tuple[str, str]:
        if self.server.oauth.client_id:
            return self.server.oauth.client_id, self.server.oauth.client_secret
        saved = self._read(self._client_path()) or {}
        client_id = saved.get("client_id")
        secret = saved.get("client_secret")
        if not isinstance(client_id, str):
            return "", ""
        return client_id, secret if isinstance(secret, str) else ""

    def _bind_callback(self, state: str) -> tuple[HTTPServer, int]:
        last: OSError | None = None
        for port in _ports(self.server.url, self.server.oauth.redirect_port):
            try:
                httpd = HTTPServer(("127.0.0.1", port), _Callback)
            except OSError as exc:
                last = exc
                continue
            httpd.expected_state = state
            httpd.code = None
            httpd.error = None
            return httpd, port
        if self.server.oauth.redirect_port is not None:
            raise McpError(
                f"oauth redirect port {self.server.oauth.redirect_port} is in use"
            ) from last
        raise McpError("oauth callback port is in use") from last

    def _wait(self, httpd: HTTPServer, url: str) -> str:
        thread = threading.Thread(target=httpd.handle_request, daemon=True)
        thread.start()
        print(
            f"mcp.{self.server.name}: sign in at {url}",
            file=sys.stderr,
            flush=True,
        )
        webbrowser.open(url)
        thread.join(self.server.oauth.timeout)
        if httpd.error:
            raise McpError(httpd.error)
        code = httpd.code
        if not isinstance(code, str) or not code:
            raise McpError("oauth sign-in timed out")
        return code

    def _store_tokens(
        self, payload: dict, endpoint: str, client_id: str, previous_refresh: str
    ) -> None:
        access = payload.get("access_token")
        if not isinstance(access, str) or not access:
            raise McpError("authorization server sent no access token")
        refresh = payload.get("refresh_token")
        if not isinstance(refresh, str) or not refresh:
            refresh = previous_refresh
        expires_at = None
        expires_in = payload.get("expires_in")
        if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
            expires_at = time.time() + float(expires_in)
        scope = payload.get("scope")
        self._write(
            self._token_path(),
            {
                "access_token": access,
                "refresh_token": refresh,
                "expires_at": expires_at,
                "scope": scope if isinstance(scope, str) else "",
                "resource": canonical_resource(self.server.url),
                "token_endpoint": endpoint,
                "client_id": client_id,
            },
        )

    def _token(self, endpoint: str, fields: dict[str, str]) -> dict:
        _require_https(endpoint)
        result = exchange(
            "POST",
            endpoint,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            body=urlencode(fields).encode(),
            timeout=self.server.timeout,
        )
        if result.status != 200:
            raise McpError("authorization server rejected the token request")
        try:
            payload = json.loads(result.body.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            raise McpError("authorization server sent invalid JSON") from None
        if not isinstance(payload, dict):
            raise McpError("authorization server sent no access token")
        return payload

    def _get_json(self, url: str) -> tuple[int, object]:
        result = exchange(
            "GET",
            url,
            headers={"Accept": "application/json"},
            timeout=self.server.timeout,
        )
        if result.status != 200:
            return result.status, None
        try:
            return 200, json.loads(result.body.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            raise McpError("oauth metadata was not valid JSON") from None

    def _post_json(self, url: str, payload: dict) -> tuple[int, object]:
        result = exchange(
            "POST",
            url,
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
            },
            body=json.dumps(payload).encode(),
            timeout=self.server.timeout,
        )
        if result.body:
            try:
                return result.status, json.loads(result.body.decode("utf-8", "replace"))
            except json.JSONDecodeError:
                return result.status, None
        return result.status, None

    def _token_path(self) -> Path:
        return self._dir / f"{self._key}_tokens.json"

    def _client_path(self) -> Path:
        return self._dir / f"{self._key}_client.json"

    def _read(self, path: Path) -> dict | None:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except OSError, json.JSONDecodeError:
            return None
        if not isinstance(value, dict):
            return None
        return value

    def _write(self, path: Path, payload: dict) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(path.parent, 0o700)
        text = json.dumps(payload)
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(path, 0o600)


def _expiring(tokens: dict) -> bool:
    expires_at = tokens.get("expires_at")
    if isinstance(expires_at, bool) or not isinstance(expires_at, (int, float)):
        return False
    return float(expires_at) - time.time() < _REFRESH_SKEW


def _select_scope(challenge: str, resource_doc: dict, configured: str) -> str:
    challenged = parse_www_authenticate(challenge).get("scope", "")
    if challenged:
        return challenged
    supported = resource_doc.get("scopes_supported")
    if isinstance(supported, list):
        names = [item for item in supported if isinstance(item, str) and item]
        if names:
            return " ".join(names)
    return configured


def _ports(url: str, explicit: int | None) -> list[int]:
    if explicit is not None:
        return [explicit]
    span = _PORT_MAX - _PORT_MIN + 1
    digest = hashlib.sha256(url.encode()).digest()
    base = _PORT_MIN + int.from_bytes(digest[:4], "big") % span
    found = []
    for offset in range(_PORT_TRIES):
        port = base + offset
        if port > _PORT_MAX:
            break
        found.append(port)
    return found or [_PORT_MIN]
