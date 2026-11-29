import json
import re
import urllib.request
from datetime import date
from pathlib import Path

from harnh3x.config import SEARCH_MAX_RESULTS
from harnh3x.tools.http import FETCH_TYPES, USER_AGENT, _open_request, validate_url
from harnh3x.tools.paths import _count_arg, cap_result

SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Search the web and return titles, URLs, and snippets. Snippets are "
                "not answers: follow up with read_url on the results that matter."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Search query"},
                    "max_results": {
                        "type": "integer",
                        "description": f"How many results to return (default 5, max {SEARCH_MAX_RESULTS})",
                    },
                    "site": {
                        "type": "string",
                        "description": "Only return results from this domain, for example docs.python.org",
                    },
                    "time": {
                        "type": "string",
                        "enum": ["d", "w", "m", "y"],
                        "description": "Only return recent pages: d (day), w (week), m (month), y (year)",
                    },
                },
                "required": ["query"],
            },
        },
    },
]

SEARCH_DEFAULT_RESULTS = 5
SEARCH_TIME_FILTERS = {"d", "w", "m", "y"}
SEARCH_HINT = (
    "Snippets are not answers. Call read_url on the results that matter "
    "before answering, and cite the URLs you read."
)
SEARCH_TYPES = set(FETCH_TYPES) | {"text/event-stream"}
SEARCH_SNIPPET_LIMIT = 280
PARALLEL_URL = "https://search.parallel.ai/mcp"
EXA_URL = "https://mcp.exa.ai/mcp"
_WINDOW_DAYS = {"d": 1, "w": 7, "m": 31, "y": 366}
_WINDOW_LABEL = {
    "d": "past day",
    "w": "past week",
    "m": "past month",
    "y": "past year",
}
_TITLE_SPLIT = re.compile(r"(?im)^Title:\s*")


def _snippet(text: str) -> str:
    return " ".join(text.split())[:SEARCH_SNIPPET_LIMIT]


def _recent(published: str, recency: str | None, today: date) -> bool:
    if not recency or not published:
        return True
    try:
        published_day = date.fromisoformat(published[:10])
    except ValueError:
        return True
    return (today - published_day).days <= _WINDOW_DAYS[recency]


def _rows_from_parallel(payload: dict) -> list[tuple[str, str, str, str]]:
    rows = []
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        url = item.get("url") if isinstance(item.get("url"), str) else ""
        title = item.get("title") if isinstance(item.get("title"), str) else ""
        published = item.get("publish_date")
        if not isinstance(published, str):
            published = ""
        excerpts = item.get("excerpts")
        snippet = ""
        if isinstance(excerpts, list):
            parts = [
                part for part in excerpts if isinstance(part, str) and part.strip()
            ]
            snippet = parts[0] if parts else ""
        elif isinstance(excerpts, str):
            snippet = excerpts
        rows.append((title.strip(), url.strip(), _snippet(snippet), published.strip()))
    return rows


def _rows_from_exa(text: str) -> list[tuple[str, str, str, str]]:
    rows = []
    for chunk in _TITLE_SPLIT.split(text)[1:]:
        lines = chunk.splitlines()
        title = lines[0].strip() if lines else ""
        url = ""
        published = ""
        highlights: list[str] = []
        in_highlights = False
        for line in lines[1:]:
            lowered = line.lower()
            if lowered.startswith("url:"):
                url = line.split(":", 1)[1].strip()
                in_highlights = False
            elif lowered.startswith("published:"):
                published = line.split(":", 1)[1].strip()
                in_highlights = False
            elif lowered.startswith("highlights:"):
                in_highlights = True
                rest = line.split(":", 1)[1].strip()
                if rest:
                    highlights.append(rest)
            elif in_highlights:
                highlights.append(line)
        rows.append((title, url, _snippet(" ".join(highlights)), published))
    return rows


def _rows_from_text(text: str) -> list[tuple[str, str, str, str]]:
    stripped = text.strip()
    if stripped.startswith("{"):
        try:
            payload = json.loads(stripped)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict) and isinstance(payload.get("results"), list):
            return _rows_from_parallel(payload)
    return _rows_from_exa(text)


def _json_payloads(body: str):
    stripped = body.strip()
    if stripped.startswith("{"):
        try:
            yield json.loads(stripped)
            return
        except json.JSONDecodeError:
            pass
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line.startswith("{"):
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            continue


def _mcp_text(body: str) -> str:
    error = ""
    for payload in _json_payloads(body):
        if not isinstance(payload, dict):
            continue
        if "error" in payload and "result" not in payload:
            detail = payload["error"]
            if isinstance(detail, dict):
                detail = detail.get("message") or detail
            error = str(detail)
            continue
        result = payload.get("result")
        if not isinstance(result, dict):
            continue
        for item in result.get("content") or []:
            text = item.get("text") if isinstance(item, dict) else None
            if isinstance(text, str) and text.strip():
                return text
    if error:
        raise ValueError(error)
    raise ValueError("empty search response")


def _post_mcp(url: str, tool: str, arguments: dict) -> str:
    validate_url(url)
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=payload,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    status, _media, body = _open_request(request, types=SEARCH_TYPES)
    if status < 200 or status >= 300:
        raise ValueError(f"http status {status}")
    return _mcp_text(body.decode("utf-8", errors="replace"))


def _provider_arguments(kind: str, query: str, objective: str) -> dict:
    if kind == "parallel":
        return {"objective": objective, "search_queries": [query]}
    return {
        "query": query,
        "type": "auto",
        "numResults": SEARCH_MAX_RESULTS,
        "livecrawl": "fallback",
    }


def _usable(rows, recency: str | None, limit: int, today: date):
    kept = []
    for title, url, snippet, published in rows:
        if not title or not url:
            continue
        try:
            validate_url(url)
        except ValueError:
            continue
        if not _recent(published, recency, today):
            continue
        kept.append((title, url, snippet))
        if len(kept) >= limit:
            break
    return kept


def _search_rows(query: str, recency: str | None, limit: int):
    objective = query if not recency else f"{query} ({_WINDOW_LABEL[recency]})"
    providers = (
        (PARALLEL_URL, "web_search", "parallel"),
        (EXA_URL, "web_search_exa", "exa"),
    )
    failure = ""
    answered = False
    today = date.today()
    for url, tool, kind in providers:
        try:
            text = _post_mcp(url, tool, _provider_arguments(kind, query, objective))
            rows = _usable(_rows_from_text(text), recency, limit, today)
        except ValueError as exc:
            failure = str(exc)
            continue
        answered = True
        if rows:
            return rows
    if failure and not answered:
        raise ValueError(failure)
    return []


def _search_limit(raw) -> int:
    return _count_arg(raw, "max_results", SEARCH_DEFAULT_RESULTS, SEARCH_MAX_RESULTS)


def _format_search_results(rows: list[tuple[str, str, str]]) -> str:
    blocks = []
    for index, (title, url, snippet) in enumerate(rows, start=1):
        blocks.append(f"{index}. {title}\n   url: {url}\n   snippet: {snippet}")
    return "\n".join(blocks)


def web_search(workspace: Path, args: dict) -> str:
    query = args.get("query", "")
    if not isinstance(query, str) or not query.strip():
        return "Error: query is required"
    limit = _search_limit(args.get("max_results"))
    query = query.strip()
    site = args.get("site")
    if site is not None and site != "":
        if not isinstance(site, str):
            return "Error: site must be a string"
        query = f"{query} site:{site.strip()}"
    recency = args.get("time")
    if recency is not None and recency != "":
        if recency not in SEARCH_TIME_FILTERS:
            return "Error: time must be one of d, w, m, y"
    else:
        recency = None
    rows = _search_rows(query, recency, limit)
    if not rows:
        return "Error: no results"
    return cap_result(_format_search_results(rows) + "\n\n" + SEARCH_HINT)


FNS = {
    "web_search": web_search,
}
