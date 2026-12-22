"""HTTP transport and response parsing for translation and quality checks."""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request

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


def post_json(url: str, api_key: str, payload: dict, timeout: int) -> dict:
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
        model = str(payload.get("model") or "")
        message = f"HTTP {exc.code} from {url} while calling model '{model}'."
        if exc.code == 500:
            message += (
                " For local stage switches, common causes are: the previous stage model still occupies memory; "
                "the target model failed to load or is too large; the backend cannot hot-switch models from the "
                "request model field; the model id is wrong; or the service needs a manual reload/restart. "
                "Run scripts/prepare_model_stage.py for the target stage before retrying."
            )
        raise RuntimeError(message) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach {url}: {exc}") from exc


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
