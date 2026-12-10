"""Talk to an OpenAI-compatible chat endpoint for the drafting planner.

The drafter stays advisory: the model may only pick a report type the real
form already offers, and every task it fills in still needs the operator to
confirm it before anything is submitted. Post text leaves this machine for
whatever endpoint the operator configures, so the endpoint is their choice
and the key lives in data/llm.json or the WEIBO_LLM_* environment only.
"""

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

DEFAULT_TIMEOUT_SECONDS = 30.0
MAX_RESPONSE_BYTES = 64 * 1024


class LlmError(Exception):
    """A failure the planner turns into a keyword fallback, never a crash."""

    def __init__(self, message, status=None, retry_after=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


@dataclass(frozen=True)
class LlmConfig:
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    @property
    def configured(self) -> bool:
        return bool(self.base_url.strip() and self.api_key.strip() and self.model.strip())

    @property
    def endpoint(self) -> str:
        base = self.base_url.strip().rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        return base + "/chat/completions"

    @property
    def key_hint(self) -> str:
        """What may be logged about the key: its last four characters."""
        key = self.api_key.strip()
        return "…" + key[-4:] if len(key) >= 8 else ""


def _retry_after(value):
    """Seconds from a Retry-After header, or None for anything unusable.

    Only the plain delay-seconds form is understood; an HTTP-date or a
    garbage value falls back to the planner backoff instead.
    """
    if value is None:
        return None
    try:
        seconds = int(str(value).strip())
    except ValueError:
        return None
    return float(seconds) if seconds >= 0 else None

def load_config(path=None, env=None) -> LlmConfig:
    """Read the JSON config, then let WEIBO_LLM_* override every field.

    A missing file simply means "no model configured", which keeps the
    keyword scorer in charge. A file that exists but cannot be read is a
    configuration error the caller reports instead of guessing.
    """
    env = os.environ if env is None else env
    raw = {}
    source = Path(path) if path else None
    if source is not None and source.is_file():
        try:
            raw = json.loads(source.read_text(encoding="utf-8"))
        except ValueError as error:
            raise ValueError("model config is not valid JSON: {0}".format(error)) from error
        if not isinstance(raw, dict):
            raise ValueError("model config must be a JSON object")
    if raw.get("enabled") is False or str(env.get("WEIBO_LLM_DISABLE", "")).strip() == "1":
        return LlmConfig()

    def pick(name, key):
        value = env.get(name)
        if value is None:
            value = raw.get(key)
        if value is None:
            return ""
        return str(value).strip()

    timeout = env.get("WEIBO_LLM_TIMEOUT")
    if timeout is None:
        timeout = raw.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    try:
        timeout_seconds = float(timeout)
    except (TypeError, ValueError) as error:
        raise ValueError("model config timeout_seconds must be a number") from error
    if not 1 <= timeout_seconds <= 600:
        raise ValueError("model config timeout_seconds must be between 1 and 600")
    return LlmConfig(
        base_url=pick("WEIBO_LLM_BASE_URL", "base_url"),
        api_key=pick("WEIBO_LLM_API_KEY", "api_key"),
        model=pick("WEIBO_LLM_MODEL", "model"),
        timeout_seconds=timeout_seconds,
    )


def _scrub(text, config):
    """Never let a provider echo the key into a log line or an HTTP error."""
    key = config.api_key.strip()
    body = str(text or "")
    if key:
        body = body.replace(key, "[key]")
    return body[:400]


def _content(payload):
    """Pull the assistant text out of a chat completion reply."""
    try:
        message = payload["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as error:
        raise LlmError("reply has no choices[0].message") from error
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, list):
        content = "".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    if not isinstance(content, str) or not content.strip():
        raise LlmError("reply content is empty")
    return content


def chat(config, messages, *, timeout=None):
    """Send one chat completion request and return the assistant text."""
    if not config.configured:
        raise LlmError("model is not configured")
    body = json.dumps(
        {
            "model": config.model,
            "messages": list(messages),
            "temperature": 0,
            "stream": False,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        config.endpoint,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer " + config.api_key.strip(),
        },
    )
    try:
        with urllib.request.urlopen(
            request, timeout=timeout or config.timeout_seconds
        ) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        try:
            detail = error.read(400).decode("utf-8", "replace")
        except OSError:
            detail = ""
        retry_after = _retry_after(error.headers.get("Retry-After") if error.headers else None)
        raise LlmError(
            "http {0} {1}".format(error.code, _scrub(detail, config)).strip(),
            status=error.code,
            retry_after=retry_after,
        ) from error
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise LlmError("endpoint unreachable: {0}".format(_scrub(error, config))) from error
    if len(raw) > MAX_RESPONSE_BYTES:
        raise LlmError("reply is larger than {0} bytes".format(MAX_RESPONSE_BYTES))
    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError as error:
        raise LlmError("reply is not JSON") from error
    return _content(payload)
