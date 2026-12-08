"""Perplexity Sonar via the Agent API.

Sonar chat completions stopped being the supported surface on 27 September 2026.
Synchronous calls still run, and Perplexity reformulates them as Agent API calls.
New work should call POST /v1/agent with model perplexity/sonar, which is what
this client does. Web search is a tool on that API. It is not automatic.

Pricing checked against Perplexity's docs on 5 December 2026:
  perplexity/sonar  $0.25 / 1M input tokens, $2.50 / 1M output tokens
  web_search        $0.0025 per invocation
A 30 minute episode is about 8 to 12 calls. Expect roughly 15 to 40 cents.
A 60 minute episode is roughly 25 to 60 cents. A hard call cap is enforced
by the writer so a loop cannot run away.

Nothing from the request or the reply is written to the log. Callers only
see status codes and counts.
"""
import json
import os
import random
import socket
import time
import urllib.error
import urllib.request

AGENT_URL = "https://api.perplexity.ai/v1/agent"
DEFAULT_MODEL = "perplexity/sonar"


# Retries for a busy or flaky API. Status codes only, never bodies, in messages.
RETRY_STATUSES = (408, 409, 425, 429, 500, 502, 503, 504, 529)
# The key or the prepaid balance. Retrying tonight cannot fix these.
ACCOUNT_STATUSES = (401, 402, 403)
MAX_ATTEMPTS = 5
BACKOFF_BASE = 4.0
BACKOFF_CAP = 90.0


class PerplexityError(Exception):
    def __init__(self, public_message, kind="other"):
        super().__init__(public_message)
        self.public_message = public_message
        # "account": key or balance (stop all requests tonight, tell Andrew).
        # "transient": the API stayed busy or unreachable after retries.
        # "content": the API answered, but the episode came back unusable.
        # "other": anything else.
        self.kind = kind


def _sleep_for(attempt, retry_after=None):
    if retry_after:
        try:
            return min(BACKOFF_CAP, max(1.0, float(retry_after)))
        except ValueError:
            pass
    return min(BACKOFF_CAP, BACKOFF_BASE * (2 ** attempt)) * (0.75 + random.random() / 2)


class Result:
    def __init__(self, text, sources):
        self.text = text or ""
        self.sources = sources or []


def _sources_from_output(data):
    found = []
    for item in data.get("output") or []:
        if not isinstance(item, dict):
            continue
        if item.get("type") != "search_results":
            continue
        for row in item.get("results") or []:
            if not isinstance(row, dict):
                continue
            url = (row.get("url") or "").strip()
            if not url:
                continue
            found.append({
                "url": url,
                "title": (row.get("title") or "").strip(),
            })
    for url in data.get("citations") or []:
        if isinstance(url, str) and url.strip():
            found.append({"url": url.strip(), "title": ""})
    # De-duplicate, keep order.
    seen = set()
    unique = []
    for row in found:
        if row["url"] in seen:
            continue
        seen.add(row["url"])
        unique.append(row)
    return unique


def _text_from_output(data):
    if isinstance(data.get("output_text"), str) and data["output_text"].strip():
        return data["output_text"]
    parts = []
    for item in data.get("output") or []:
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        content = item.get("content")
        if isinstance(content, str):
            parts.append(content)
            continue
        for block in content or []:
            if isinstance(block, dict) and block.get("type") in ("output_text", "text"):
                parts.append(block.get("text") or "")
    if parts:
        return "\n".join(p for p in parts if p)
    # Legacy chat-completions shape, in case a gateway still returns it.
    choices = data.get("choices") or []
    if choices:
        message = choices[0].get("message") or {}
        return message.get("content") or ""
    return ""


class PerplexityClient:
    def __init__(self, api_key=None, model=None, opener=None, max_calls=16, sleep=None):
        self.api_key = api_key if api_key is not None else os.environ.get("PERPLEXITY_API_KEY", "")
        self.model = model or os.environ.get("PERPLEXITY_MODEL", DEFAULT_MODEL)
        self.opener = opener  # test hook: callable(request) -> response body bytes
        self.max_calls = max_calls
        self.calls = 0
        self.sleep = sleep or time.sleep

    def reset(self):
        """A fresh call budget for the next episode. The cap is per episode."""
        self.calls = 0

    def complete(self, instructions, user_text, *, search=True, domain_filter=None,
                 max_output_tokens=1600):
        if not self.api_key:
            raise PerplexityError("perplexity not configured", kind="account")
        if self.calls >= self.max_calls:
            raise PerplexityError("perplexity call cap reached", kind="content")
        self.calls += 1
        body = {
            "model": self.model,
            "instructions": instructions,
            "input": user_text,
            "max_output_tokens": int(max_output_tokens),
            "temperature": 0.3,
        }
        if search:
            tool = {"type": "web_search", "max_results": 5}
            if domain_filter:
                tool["filters"] = {"search_domain_filter": list(domain_filter)}
            body["tools"] = [tool]
            body["tool_choice"] = {"type": "web_search"}
        raw = self._post_with_retry(body)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise PerplexityError("perplexity returned unreadable JSON", kind="transient")
        return Result(_text_from_output(data), _sources_from_output(data))

    def _post_with_retry(self, body):
        """Retry 429, 5xx, timeouts and network errors with backoff. Not 4xx."""
        last = None
        for attempt in range(MAX_ATTEMPTS):
            try:
                return self._post(body)
            except PerplexityError as exc:
                last = exc
                if exc.kind != "transient" or attempt == MAX_ATTEMPTS - 1:
                    raise
                self.sleep(_sleep_for(attempt, getattr(exc, "retry_after", None)))
        raise last  # pragma: no cover

    def _post(self, body):
        payload = json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            AGENT_URL,
            data=payload,
            headers={
                "Authorization": "Bearer " + self.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            if self.opener is not None:
                return self.opener(request)
            with urllib.request.urlopen(request, timeout=180) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code in ACCOUNT_STATUSES:
                kind = "account"
            elif exc.code in RETRY_STATUSES:
                kind = "transient"
            else:
                kind = "other"
            error = PerplexityError(f"perplexity HTTP {exc.code}", kind=kind)
            error.retry_after = exc.headers.get("Retry-After") if exc.headers else None
            raise error from None
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError):
            raise PerplexityError("perplexity network error", kind="transient") from None
