"""A small OpenRouter client for the free-model synopsis screen (stage 2, English only).

OpenRouter speaks the OpenAI chat API. Free models differ in what they support, so the answer
is asked for as one JSON object (the schema is spelled out in the prompt), pulled out of the
reply and checked with the same pydantic class the Anthropic path uses. Nothing here is fatal to
a run: the Reviewer falls back to Haiku when this client gives up."""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import urllib.error
import urllib.request
from types import SimpleNamespace

from pydantic import ValidationError

log = logging.getLogger(__name__)

BASE_URL = "https://openrouter.ai/api/v1"
KEY_VAR = "OPENROUTER_API_KEY"
MIN_INTERVAL = 3.2        # free models allow about 20 requests a minute
MAX_RETRY_WAIT = 30.0     # the longest we sleep on one rate-limit answer
ATTEMPTS = 2              # per call: a first try and one retry when the answer is not valid JSON


class OpenRouterError(RuntimeError):
    """This call gave no usable answer; the next one may."""


class OpenRouterUnavailable(OpenRouterError):
    """No later call of this run will work either: bad key, no credit, model gone, daily cap."""


def _json_object(text: str) -> str:
    """The JSON object inside a reply that may carry a code fence or a sentence around it."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text.strip(), flags=re.IGNORECASE)
    a, b = text.find("{"), text.rfind("}")
    return text[a:b + 1] if 0 <= a < b else text


def _urlopen_post(url: str, headers: dict, body: dict, timeout: float) -> tuple[int, dict, dict]:
    """(status, response headers, JSON body); an error status is returned, not raised."""
    req = urllib.request.Request(url, json.dumps(body).encode(), headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            data = json.loads(e.read() or b"{}")
        except ValueError:
            data = {}
        return e.code, dict(e.headers), data
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise OpenRouterError(f"cannot reach OpenRouter ({e})") from e


class OpenRouterClient:
    def __init__(self, api_key: str | None = None, base_url: str = BASE_URL, timeout: float = 120.0,
                 post=_urlopen_post, sleep=time.sleep, clock=time.monotonic,
                 min_interval: float = MIN_INTERVAL):
        self.api_key = api_key or os.environ.get(KEY_VAR, "")
        self.base_url, self.timeout = base_url.rstrip("/"), timeout
        self._post, self._sleep, self._clock = post, sleep, clock
        self._min_interval, self._last = min_interval, None
        self._lock = threading.Lock()

    def _throttle(self) -> None:
        with self._lock:
            if self._last is not None:
                wait = self._last + self._min_interval - self._clock()
                if wait > 0:
                    self._sleep(wait)
            self._last = self._clock()

    def _chat(self, body: dict) -> dict:
        """One chat completion, with a short wait and retry on a per-minute rate limit."""
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json",
                   "X-Title": "novel-review"}
        for wait_round in range(3):
            self._throttle()
            status, hdrs, data = self._post(f"{self.base_url}/chat/completions", headers, body,
                                            self.timeout)
            err = data.get("error") if isinstance(data, dict) else None
            msg = (err.get("message") if isinstance(err, dict) else str(err or "")) or ""
            if status in (401, 403):
                raise OpenRouterUnavailable(f"OpenRouter rejected the key ({msg or status})")
            if status == 402:
                raise OpenRouterUnavailable(f"OpenRouter needs credit for this call ({msg})")
            if status == 404:
                raise OpenRouterUnavailable(f"OpenRouter has no endpoint for {body['model']} ({msg})")
            if status == 429:
                if "per-day" in msg.lower() or "per day" in msg.lower() or wait_round == 2:
                    raise OpenRouterUnavailable(f"OpenRouter rate limit reached ({msg})")
                try:
                    pause = float({k.lower(): v for k, v in hdrs.items()}.get("retry-after", 10))
                except ValueError:
                    pause = 10.0
                self._sleep(min(max(pause, 1.0), MAX_RETRY_WAIT))
                continue
            if status >= 400 or err:
                raise OpenRouterError(f"OpenRouter error {status}: {msg}")
            return data
        raise OpenRouterUnavailable("OpenRouter rate limit reached")

    def parse(self, model: str, system: str, user: str, fmt, max_tokens: int):
        """(parsed `fmt` object, usage with input_tokens / output_tokens). Raises OpenRouterError."""
        schema = json.dumps(fmt.model_json_schema())
        body = {
            "model": model, "max_tokens": max_tokens, "temperature": 0,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": f"{system}\n\nAnswer with one JSON object and nothing "
                                              f"else, matching this JSON schema:\n{schema}"},
                {"role": "user", "content": user},
            ],
        }
        used_in = used_out = 0
        problem = ""
        for _ in range(ATTEMPTS):
            data = self._chat(body)
            usage = data.get("usage") or {}
            used_in += usage.get("prompt_tokens", 0) or 0
            used_out += usage.get("completion_tokens", 0) or 0
            choice = (data.get("choices") or [{}])[0]
            text = (choice.get("message") or {}).get("content") or ""
            try:
                if not text.strip():
                    raise ValueError(f"empty answer (finish_reason={choice.get('finish_reason')})")
                parsed = fmt.model_validate_json(_json_object(text))
            except (ValueError, ValidationError) as e:
                problem = f"{model} gave no valid JSON ({e.__class__.__name__}: {str(e)[:120]})"
                continue
            return parsed, SimpleNamespace(input_tokens=used_in, output_tokens=used_out)
        raise OpenRouterError(problem)


def client_for(cfg) -> OpenRouterClient | None:
    """The client when this config screens on a free model, else None. English only: a Russian
    config never gets one, whatever its settings say."""
    if not getattr(cfg.review, "free_screen_model", "") or getattr(cfg, "language", "en") != "en":
        return None
    if not os.environ.get(KEY_VAR):
        log.warning("review.free_screen_model is set but %s is not: screening with %s instead",
                    KEY_VAR, cfg.review.screen_model)
        return None
    return OpenRouterClient()
