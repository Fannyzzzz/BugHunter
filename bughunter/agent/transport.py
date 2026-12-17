"""Bounded JSON-only HTTPS transport, no arbitrary credential-leaking redirects."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict


class TransportError(RuntimeError):
    pass


def is_transient_error(exc: Exception) -> bool:
    return isinstance(exc, (TimeoutError, ConnectionError)) or (
        isinstance(exc, TransportError)
        and str(exc)
        in {
            "network_or_timeout_error",
            "http_status_408",
            "http_status_429",
            "http_status_500",
            "http_status_502",
            "http_status_503",
            "http_status_504",
        }
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise TransportError("redirect_disabled")


def post_json(
    url: str,
    payload: Dict[str, Any],
    api_key: str,
    timeout: float,
    max_bytes: int = 2_000_000,
) -> Dict[str, Any]:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise TransportError("HTTPS endpoint without URL credentials required")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise TransportError("response_size_limit")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise TransportError("expected_json_object")
        return result
    except urllib.error.HTTPError as exc:
        raise TransportError("http_status_%d" % exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise TransportError("network_or_timeout_error") from None
    except (ValueError, UnicodeError):
        raise TransportError("invalid_response_json") from None
