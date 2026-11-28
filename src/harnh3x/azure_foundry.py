import json
from urllib.parse import urlparse
import urllib.request
import urllib.error


_TIMEOUT = 10
_DEPLOYMENTS_API_VERSION = "2022-12-01"


def _deployments_url(api_url: str) -> str | None:
    """The resource inventory endpoint derived from an OpenAI Azure base URL.

    For example:
      https://name.openai.azure.com/openai/v1 ->
      https://name.openai.azure.com/openai/deployments?api-version=2022-12-01
    """
    try:
        parsed = urlparse(api_url)
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if not host.endswith(".openai.azure.com"):
        return None
    # Keep the same scheme and host; force the OpenAI resource root path.
    return f"{parsed.scheme}://{host}/openai/deployments?api-version={_DEPLOYMENTS_API_VERSION}"


def list_deployments(api_url: str, api_key: str) -> list[str]:
    """List Azure AI Foundry deployments using the resource inventory endpoint.

    Returns deployment names (ids) in sorted order, keeping only succeeded deployments.
    Raises ValueError on a parse error or unsupported URL; raises URLError / OSError on transport failures.
    """
    url = _deployments_url(api_url)
    if not url:
        raise ValueError("Not an Azure OpenAI endpoint")
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "api-key": api_key,
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
            payload = response.read().decode("utf-8", errors="replace")
    except (urllib.error.URLError, OSError):
        # Let caller map to a provider error message.
        raise
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        raise ValueError("Azure returned a non-JSON deployments payload") from None
    items = data.get("data")
    if not isinstance(items, list):
        raise ValueError("Azure deployments payload is missing data[]")
    names: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        status = item.get("status")
        dep_id = item.get("id")
        if isinstance(status, str) and status.lower() == "succeeded" and isinstance(dep_id, str) and dep_id:
            names.add(dep_id)
    return sorted(names)
