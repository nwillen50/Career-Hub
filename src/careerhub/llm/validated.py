"""Model answers as checked data: parse, validate, retry once, then escalate.

`complete_validated` asks for JSON, checks it against a Pydantic schema, and if the answer is
invalid asks the same model once more (telling it what was wrong). If that fails too, it moves to
the next, stronger provider in `routes` and repeats. A provider that is down, rate limited, or
paused by the monthly budget is skipped the same way (noted in `router.skipped` every time and
in the log the first time each reason comes up in a run, as the short reason only, such as
"HTTP 401 (key rejected)"); if no provider can answer, the last such error is raised.
Every attempt goes through `Router.complete`, so the privacy check applies to every provider
tried: escalating a Sensitive call to a cloud provider raises `PrivacyViolation` rather than
being skipped.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import replace

from pydantic import BaseModel, ValidationError

from careerhub.llm.cost import BudgetExceeded
from careerhub.llm.providers import ProviderError, UnusableReply
from careerhub.llm.router import Benched, DailyLimitReached, Router
from careerhub.llm.types import LLMRequest, LLMResponse

#: A model sometimes wraps JSON in a ```json fence; accept that.
_FENCE = re.compile(r"^\s*```(?:json)?\s*(.*?)\s*```\s*$", re.DOTALL)


#: Some local models write their reasoning first, which may hold an example of the answer.
_THINKING = re.compile(r"\A\s*<think(?:ing)?>.*?</think(?:ing)?>", re.DOTALL | re.IGNORECASE)


class ValidationFailed(Exception):
    """No provider in the route produced an answer that matches the schema.

    `all_answered` is false when one of them was down, out of quota or over budget, so a better
    answer may come later without anything else changing.
    """

    def __init__(self, message: str, all_answered: bool = True) -> None:
        """Keep the message and whether every provider was heard."""
        super().__init__(message)
        self.all_answered = all_answered


def _parse[T: BaseModel](text: str, schema: type[T]) -> T:
    """Parse `text` as JSON and validate it against `schema`.

    Some models put a sentence before or after the JSON ("Here is the score:"). That alone is no
    reason to ask, and pay, again (CH-283).
    """
    text = _THINKING.sub("", text)
    if re.match(r"\s*<think(?:ing)?>", text, re.IGNORECASE):
        raise ValueError("cut off while thinking")  # any JSON in it is only a draft
    fenced = _FENCE.match(text)
    plain = fenced.group(1) if fenced else text
    try:
        json.loads(plain)
    except RecursionError:
        raise ValueError("nested too deeply") from None
    except ValueError:
        plain = _embedded(text) or plain
    return schema.model_validate_json(plain)


def _embedded(text: str) -> str | None:
    """Return the JSON object inside `text`, or None if there isn't a whole one.

    A real line break inside a string, which JSON doesn't allow, is accepted (CH-316).

    Only the first object is tried. In an answer that was cut off, the next "{" is a part of it,
    which must not be taken for the answer.
    """
    block = re.search(r"```(?:json)?\s*(?=\{)", text)
    line = re.search(r"^[ \t]*(?=\{)", text, re.MULTILINE)
    start = block.end() if block else line.end() if line else text.find("{")
    if start < 0:
        return None
    try:
        found, _ = json.JSONDecoder(strict=False).raw_decode(text, start)
        return json.dumps(found)
    except (ValueError, RecursionError):
        return None


def _is_valid[T: BaseModel](
    text: str,
    schema: type[T],
    check: Callable[[T], object] | None = None,
    keep: Callable[[T], bool] | None = None,
) -> bool:
    """Say whether `text` is a usable answer (used to keep bad answers out of the cache)."""
    try:
        parsed = _parse(text, schema)
        if check is not None:
            check(parsed)
    except (ValidationError, ValueError):
        return False
    return keep is None or keep(parsed)


def _describe(error: Exception) -> str:
    """Say what was wrong without echoing any of the model's text (it may quote personal data)."""
    if isinstance(error, ValidationError):
        return "; ".join(
            f"{'.'.join(str(part) for part in item['loc']) or 'answer'}: {item['msg']}"
            for item in error.errors(include_input=False)
        )
    if isinstance(error, json.JSONDecodeError):
        return f"not valid JSON ({error.msg})"
    if isinstance(error, ValueError) and getattr(error, "safe_message", False):
        return str(error)  # a check's own message, which never quotes the answer
    return type(error).__name__


def _to_raise(
    errors: Sequence[ProviderError | BudgetExceeded], heard: bool
) -> ProviderError | BudgetExceeded:
    """Return the last error, or the one that says more about when to try again."""
    last = errors[-1]
    limit = next((error for error in errors if isinstance(error, DailyLimitReached)), None)
    if isinstance(last, BudgetExceeded):
        last.limit_reached_too = limit is not None
    elif limit is not None:  # "waits for tomorrow" says more than a spare model that is off
        return limit
    elif isinstance(last, UnusableReply):
        last.all_answered = heard
    return last


def complete_validated[T: BaseModel](
    router: Router,
    request: LLMRequest,
    schema: type[T],
    routes: Sequence[str],
    retries: int = 1,
    keep: Callable[[T], bool] | None = None,
) -> T:
    """Return a `schema` object from the first provider in `routes` that answers validly.

    Each provider gets one attempt plus `retries` retries before moving to the next. Raises
    `ValidationFailed` (listing only what was wrong, never the model's text) if all fail.
    """
    return complete_validated_detailed(router, request, schema, routes, retries, keep=keep)[0]


def complete_validated_detailed[T: BaseModel](
    router: Router,
    request: LLMRequest,
    schema: type[T],
    routes: Sequence[str],
    retries: int = 1,
    check: Callable[[T], object] | None = None,
    keep: Callable[[T], bool] | None = None,
) -> tuple[T, LLMResponse]:
    """Like `complete_validated`, but also return the response, to learn which model answered.

    `check` is an extra test on the parsed answer (it raises `ValueError` if the answer is
    unusable; its return value is ignored). A failed check counts like a schema failure: it is
    retried, escalated, and the answer is never cached. `keep` says whether a good answer may be
    cached: one with a part that couldn't be read is used, but asking again must ask the model.
    """
    if not routes:
        raise ValueError("routes must name at least one provider")
    problems: list[str] = []
    errors: list[ProviderError | BudgetExceeded] = []  # one for each model that gave no answer
    benched: list[Benched] = []
    for name in routes:
        current = request
        for _ in range(retries + 1):
            try:
                response = router.complete(
                    current, name, accept=lambda r: _is_valid(r.text, schema, check, keep)
                )
            except (ProviderError, BudgetExceeded) as error:
                why = error.reason if isinstance(error, ProviderError) else type(error).__name__
                note = f"{name}: {why}"
                if note not in router.skipped:  # once per run; the run summary counts repeats
                    logging.getLogger("careerhub.llm").warning("model %s skipped: %s", name, why)
                router.skipped.append(note)
                errors.append(error)
                if isinstance(error, Benched):
                    benched.append(error)
                break  # try the next provider
            try:
                parsed = _parse(response.text, schema)
                if check is not None:
                    check(parsed)
                return parsed, response
            except (ValidationError, ValueError) as error:  # JSONDecodeError is a ValueError
                problem = _describe(error)
                problems.append(f"{name}: {problem}")
                current = replace(
                    request,
                    prompt=(
                        f"{request.prompt}\n\nYour previous answer was invalid ({problem}). "
                        "Reply with only valid JSON that matches the requested format."
                    ),
                )
    # A model that was away might have answered: then nothing is known about the question itself.
    heard = all(isinstance(error, UnusableReply) for error in errors)
    if errors and not problems:
        # Essential work waits for a short outage to pass; a person at the page is not kept waiting.
        if request.essential and benched and router.wait_for_bench(benched):
            return complete_validated_detailed(
                router, request, schema, routes, retries, check, keep
            )
        raise _to_raise(errors, heard)
    raise ValidationFailed("No valid answer. " + " | ".join(problems), heard)
