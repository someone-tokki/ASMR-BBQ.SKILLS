"""HTTP transport and response parsing for translation and quality checks."""
from __future__ import annotations

import json
import random
import re
import ssl
import time
import urllib.error
import urllib.request
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead

from media_inputs import local_url


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # Never forward a confirmed request, private hints or credentials to a new endpoint.
    def redirect_request(self, *args, **kwargs):
        return None


def open_request(req, timeout):
    handlers = [NoRedirect()]
    if local_url(req.full_url):
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers).open(req, timeout=timeout)


class TransientProviderError(RuntimeError):
    """The provider failed before returning a complete response."""

    def __init__(self, message, retry_after=0):
        super().__init__(message)
        self.retry_after = retry_after


def retry_delay(value):
    if not value:
        return 0
    try:
        if value.strip().isdigit():
            return int(value)
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OSError, OverflowError):
        return 0


def post_json(url: str, api_key: str, payload: dict, timeout: int) -> dict:
    # Only chat generation is retried. Model residency operations have their own protocol.
    for attempt in range(4):
        try:
            return _post_once(url, api_key, payload, timeout)
        except TransientProviderError as exc:
            if attempt == 3 or exc.retry_after > 120:
                raise
            time.sleep(max(exc.retry_after, 2 ** attempt + random.uniform(0, 0.5)))


def _post_once(url, api_key, payload, timeout):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    try:
        with open_request(req, timeout) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        exc.close()
        model = str(payload.get("model") or "")
        message = f"HTTP {exc.code} from {url} while calling model '{model}'."
        if exc.code == 500:
            message += (
                " For local stage switches, common causes are: the previous stage model still occupies memory; "
                "the target model failed to load or is too large; the backend cannot hot-switch models from the "
                "request model field; the model id is wrong; or the service needs a manual reload/restart. "
                "Run scripts/prepare_model_stage.py for the target stage before retrying."
            )
        if exc.code in (408, 429) or 500 <= exc.code < 600:
            delay = retry_delay((exc.headers or {}).get("Retry-After"))
            if delay > 120:
                message += f" Retry-After is {delay:.0f}s. Resume after the requested delay."
            raise TransientProviderError(message, delay) from exc
        raise RuntimeError(message) from exc
    except (urllib.error.URLError, ConnectionError, TimeoutError, IncompleteRead) as exc:
        reason = getattr(exc, "reason", exc)
        error = RuntimeError if isinstance(reason, ssl.SSLError) else TransientProviderError
        raise error(f"Could not reach {url}: {reason}") from exc


def extract_json_array(text: str) -> list[dict]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    parsed = json.loads(text)
    if not isinstance(parsed, list) or any(not isinstance(row, dict) for row in parsed):
        raise ValueError("Expected a JSON array of objects")
    return parsed


def retry_response(call):
    for attempt in range(3):
        try:
            return call()
        except (ValueError, KeyError, IndexError, TypeError, AttributeError):
            if attempt == 2:
                raise
            time.sleep(0.25 * (attempt + 1))
