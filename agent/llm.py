"""The only place that talks to the model.

- Structured output: every call names a Pydantic schema and returns a validated instance.
- Free-tier pacing: calls are spaced 60/RPM seconds apart, across processes (a small timestamp file).
- 429 / 5xx: wait (using the server's retry delay when it gives one) and try again, a bounded number of times.
- Budget: a run may make at most N calls; past that, BudgetExceeded. Rate-limit failures raise RateLimited,
  so a log or an eval failure always says whether it was quota or logic.
"""

import fcntl
import json
import re
import time
from pathlib import Path
from typing import Callable, Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from agent import log

T = TypeVar("T", bound=BaseModel)


class LLMError(Exception):
    pass


class RateLimited(LLMError):
    """Quota or rate limit: not a logic failure."""


class BudgetExceeded(LLMError):
    """The run used its whole model-call budget."""


class BadOutput(LLMError):
    """The model's answer did not fit the schema, even after one retry."""


class Model(Protocol):
    calls: int

    def ask(self, purpose: str, system: str, prompt: str, schema: type[T],
            images: list[tuple[str, bytes]] | None = None) -> T: ...


class Pacer:
    """Keeps calls at least 60/rpm seconds apart, shared by every process using the same file."""

    def __init__(self, rpm: int, path: Path, sleep=time.sleep, now=time.time):
        self.gap = 60.0 / max(1, rpm)
        self.path, self.sleep, self.now = path, sleep, now
        path.parent.mkdir(parents=True, exist_ok=True)

    def wait_turn(self) -> float:
        with open(self.path, "a+") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            handle.seek(0)
            try:
                last = float(json.loads(handle.read() or "{}").get("last", 0))
            except ValueError:
                last = 0.0
            waited = max(0.0, last + self.gap - self.now())
            if waited:
                self.sleep(waited)
            handle.seek(0)
            handle.truncate()
            handle.write(json.dumps({"last": self.now()}))
            fcntl.flock(handle, fcntl.LOCK_UN)
        return waited


def _retry_delay(details: str) -> float | None:
    """Reads the API error's RetryInfo ("retryDelay": "13s"), which is the server's own advice."""
    match = re.search(r"retryDelay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s", details)
    return float(match.group(1)) if match else None


class GeminiModel:
    RETRYABLE = {429, 500, 503, 504}
    MAX_TRIES = 6
    MAX_WAIT = 65.0

    def __init__(self, settings, sleep=time.sleep):
        from google import genai
        from google.genai import types

        if not settings.api_key:
            raise LLMError("GEMINI_API_KEY is not set (put it in .env)")
        log.secret(settings.api_key)
        self._types = types
        self._client = genai.Client(api_key=settings.api_key, http_options=types.HttpOptions(timeout=60_000))
        self.model = settings.model
        self.budget = settings.max_model_calls
        self.calls = 0
        self.sleep = sleep
        self.pacer = Pacer(settings.rpm, settings.rate_file, sleep=sleep)

    def ask(self, purpose: str, system: str, prompt: str, schema: type[T],
            images: list[tuple[str, bytes]] | None = None) -> T:
        """images: optional (mime_type, bytes) pairs sent before the prompt (the screenshot fallback)."""
        text = self._generate(purpose, system, prompt, schema, images)
        try:
            return schema.model_validate_json(text)
        except ValidationError as error:
            log.step("LLM", f"{purpose}: output did not fit {schema.__name__}, asking once more")
            fix = f"{prompt}\n\nYour previous answer was invalid ({str(error)[:300]}). Reply with JSON that fits the schema."
            try:
                return schema.model_validate_json(self._generate(purpose, system, fix, schema, images))
            except ValidationError as again:
                raise BadOutput(f"{purpose}: {str(again)[:200]}") from again

    def _generate(self, purpose, system, prompt, schema, images=None) -> str:
        from google.genai import errors

        if self.calls >= self.budget:
            raise BudgetExceeded(f"used all {self.budget} model calls")
        self.calls += 1
        config = self._types.GenerateContentConfig(
            system_instruction=system, temperature=0, response_mime_type="application/json",
            response_json_schema=schema.model_json_schema(),
        )
        contents = prompt
        if images:
            contents = [self._types.Part.from_bytes(data=data, mime_type=mime) for mime, data in images] + [prompt]
        for attempt in range(1, self.MAX_TRIES + 1):
            self.pacer.wait_turn()
            started = time.time()
            try:
                response = self._client.models.generate_content(model=self.model, contents=contents, config=config)
                log.step("LLM", f"#{self.calls}/{self.budget} {purpose} ok {time.time() - started:.1f}s")
                return response.text or ""
            except errors.APIError as error:
                details = json.dumps(error.details, default=str) if error.details else str(error)
                if error.code == 429 and "PerDay" in details:
                    log.step("LLM", f"RATE_LIMIT daily quota used up ({purpose})")
                    raise RateLimited("daily free-tier quota used up") from error
                if error.code not in self.RETRYABLE or attempt == self.MAX_TRIES:
                    kind = "RATE_LIMIT" if error.code == 429 else "API_ERROR"
                    log.step("LLM", f"{kind} {error.code} {error.status} on {purpose}, giving up")
                    if error.code == 429:
                        raise RateLimited(f"429 after {attempt} tries") from error
                    raise LLMError(f"{error.code} {error.status}") from error
                wait = min(self.MAX_WAIT, _retry_delay(details) or 5.0 * 2 ** (attempt - 1))
                kind = "RATE_LIMIT" if error.code == 429 else "API_ERROR"
                log.step("LLM", f"{kind} {error.code} on {purpose}, waiting {wait:.0f}s (try {attempt}/{self.MAX_TRIES})")
                self.sleep(wait)
        raise LLMError("unreachable")


class FakeModel:
    """For tests: answers each purpose from a list (in order) or a function of the prompt."""

    def __init__(self, answers: dict[str, list | Callable[[str], BaseModel | dict]]):
        self.answers = {k: (list(v) if isinstance(v, list) else v) for k, v in answers.items()}
        self.calls = 0
        self.prompts: list[tuple[str, str]] = []
        self.images: list[tuple[str, int]] = []  # (purpose, number of images) for calls that sent images

    def ask(self, purpose, system, prompt, schema, images=None):
        self.calls += 1
        self.prompts.append((purpose, prompt))
        if images:
            self.images.append((purpose, len(images)))
        source = self.answers[purpose]
        answer = source.pop(0) if isinstance(source, list) else source(prompt)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, schema) else schema.model_validate(answer)
