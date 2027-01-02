"""Real model providers: Anthropic, OpenAI, Google, and local (OpenAI-compatible) servers.

Each adapter turns an `LLMRequest` into one HTTPS call and the reply into an `LLMResponse`.
They do no privacy checking (the `Router` does) and never log prompts, replies, or keys. An HTTP
failure raises `ProviderError` carrying only the status code, because an error body can echo the
prompt. Tests pass an `httpx.Client` with a mock transport, so they never touch the network.

API keys live in the Keychain under `api_key_name(provider_name)`; use `load_api_key`.
"""

from __future__ import annotations

import re
from contextlib import suppress
from typing import Any

import httpx

from careerhub.core.secrets import KeyStore
from careerhub.core.settings import check_runs_here
from careerhub.llm.provider import Destination
from careerhub.llm.types import LLMRequest, LLMResponse

#: Seconds to wait for a model before giving up.
TIMEOUT_SECONDS = 120.0
#: Cloud models think before they write, and that counts toward the same limit as the answer. This
#: much is added to every limit, or a long think leaves no room for the answer (CH-318). Only what
#: is used is billed.
THINKING_ROOM = 4000
#: "claude-haiku-5-5" is generation 5. From there on, a Claude model takes an `effort`.
_CLAUDE = re.compile(r"claude-[a-z]+-(\d+)")


class ProviderError(Exception):
    """A provider call failed. The message has the status code only, never the response body.

    `reason` is the short, safe cause (for example "HTTP 401 (key rejected)"), without the
    provider's name; it defaults to the message. `status` is the HTTP status code when the
    provider replied at all (the router waits and retries once on 429). `out_of_credit` marks an
    empty account (or a model with no free quota), which no waiting will help, and `day_used_up` one
    whose daily quota is gone.
    """

    out_of_credit = False
    day_used_up = False

    def __init__(self, message: str, reason: str | None = None, status: int | None = None) -> None:
        """Keep the message, the short `reason` (the message itself if none) and the `status`."""
        super().__init__(message)
        self.reason = reason or message
        self.status = status


class UnusableReply(ProviderError):
    """The provider answered, but with no text we can use (blocked, or cut off while thinking).

    It says little about whether the model is healthy, and the tokens it reports were still
    billed, so they are carried here for the cost log (CH-227). `all_answered` is false when another
    model on the route was away, as in `ValidationFailed`.
    """

    all_answered = True

    def __init__(self, message: str, input_tokens: int = 0, output_tokens: int = 0) -> None:
        """Keep the message and the tokens the reply says it used."""
        super().__init__(message, "reply had no usable text")
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens


def _tokens(usage: object, *names: str) -> int:
    """Add up the named counts in a reply's usage block; anything missing or odd counts as 0."""
    if not isinstance(usage, dict):
        return 0
    counts = [usage.get(name) for name in names]
    return sum(n for n in counts if isinstance(n, int) and not isinstance(n, bool) and n > 0)


#: What the common HTTP failures usually mean, so a failing model can be diagnosed from the log.
_STATUS_HINTS = {
    400: "often no credit",
    401: "key rejected",
    402: "no credit",
    403: "key rejected",
    404: "model id unknown",
    429: "busy",
    529: "busy",
}


def describe_status(status: int) -> str:
    """Return "HTTP 401 (key rejected)" style text for a failed reply's status code."""
    hint = _STATUS_HINTS.get(status)
    return f"HTTP {status} ({hint})" if hint else f"HTTP {status}"


class MissingApiKey(Exception):
    """No API key is stored for this provider."""


def api_key_name(provider_name: str) -> str:
    """Return the Keychain entry name holding `provider_name`'s API key."""
    return f"api-key-{provider_name}"


def load_api_key(store: KeyStore, provider_name: str) -> str:
    """Return the stored API key, or raise `MissingApiKey` naming the Keychain entry."""
    key = store.get(api_key_name(provider_name))
    if not key:
        raise MissingApiKey(
            f"No API key for {provider_name!r}: add it to the Keychain as "
            f"{api_key_name(provider_name)!r}."
        )
    return key


#: What Anthropic writes for an empty account, and for a spend limit you set yourself (CH-376).
_NO_MONEY = ("credit balance is too low", "You have reached your specified")


def _says_no_credit(reply: httpx.Response) -> bool:
    """Say whether a failed reply means an empty account, or a spend limit that is reached.

    OpenAI answers 429 with a code of its own. Anthropic answers 400, as for a request it can't
    read, and only the words tell them apart (CH-328). Nothing of the body is kept.
    """
    if reply.status_code == 402:
        return True
    try:
        error = reply.json()["error"]
        if reply.status_code == 429:
            return "insufficient_quota" in (error.get("code"), error.get("type"))
        return reply.status_code == 400 and any(said in error["message"] for said in _NO_MONEY)
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def _says_day_used_up(reply: httpx.Response) -> bool:
    """Say whether a 429 means that today's quota is gone, as Google's does (CH-328).

    It names the quota: "GenerateRequestsPerDayPerProjectPerModel-FreeTier". One per minute passes.
    """
    try:
        details = reply.json()["error"]["details"]
        names = [v.get("quotaId") for d in details for v in d.get("violations", [])]
        return any("PerDay" in str(name) for name in names)
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def _says_no_quota(reply: httpx.Response) -> bool:
    """Say whether a 429 means a quota of zero, as Google's does for a model with no free tier.

    "limit: 0" stands in its message. Taken for a day that is used up, the postings waited for a
    tomorrow that never helps (CH-353).
    """
    try:
        return re.search(r"\blimit: 0(?![\d.]*[1-9])", reply.json()["error"]["message"]) is not None
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


def _says_bad_key(reply: httpx.Response) -> bool:
    """Say whether a 400 means a wrong key, as Google's does (only its code is read)."""
    try:
        details = reply.json()["error"]["details"]
        return any(item.get("reason") == "API_KEY_INVALID" for item in details)
    except (ValueError, KeyError, TypeError, AttributeError):
        return False


class _HttpProvider:
    """Shared plumbing: one JSON POST, with a safe error."""

    destination = Destination.CLOUD
    trains_on_data = False
    _trust_env = True  # cloud calls may use the user's proxy settings; local ones never do

    def __init__(
        self,
        name: str,
        model: str,
        api_key: str | None = None,
        *,
        base_url: str,
        trains_on_data: bool = False,
        client: httpx.Client | None = None,
    ) -> None:
        """Set up the adapter; pass `client` in tests to replace the network."""
        self.name = name
        self.model = model
        self.trains_on_data = trains_on_data
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=TIMEOUT_SECONDS, trust_env=self._trust_env)

    def _post(self, path: str, body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
        """POST `body` as JSON and return the decoded reply."""
        if not (self._api_key or "").isascii():  # copied from where it is shown as "sk-…abc"
            reason = "the saved key has a character no key has; add it again"
            raise ProviderError(f"{self.name}: {reason}", reason, 401)
        try:
            reply = self._client.post(f"{self._base_url}{path}", json=body, headers=headers)
        except httpx.HTTPError as error:
            reason = f"request failed ({type(error).__name__})"
            raise ProviderError(f"{self.name}: {reason}", reason) from None
        except UnicodeError:  # half an emoji in the text
            reason = "the request could not be written"
            raise ProviderError(f"{self.name}: {reason}", reason, 400) from None
        if reply.status_code != 200:
            no_credit = _says_no_credit(reply)
            status = reply.status_code
            if status == 400 and _says_bad_key(reply):
                status = 401  # so it is told, and treated, as any other rejected key
            no_quota = status == 429 and _says_no_quota(reply)
            reason = f"HTTP {status} (no credit)" if no_credit else describe_status(status)
            if no_quota:
                reason = "HTTP 429 (no free quota for this model with this key; use another)"
            problem = ProviderError(f"{self.name}: {reason}", reason, status)
            problem.out_of_credit = no_credit or no_quota
            problem.day_used_up = status == 429 and not no_quota and _says_day_used_up(reply)
            raise problem
        try:
            data: dict[str, Any] = reply.json()
        except ValueError:
            raise ProviderError(f"{self.name}: reply was not JSON") from None
        if not isinstance(data, dict):
            raise UnusableReply(f"{self.name}: reply had an unexpected shape")
        return data

    def _answer(self, text: object, input_tokens: int, output_tokens: int) -> LLMResponse:
        """Return the reply as a response, or raise `UnusableReply` if it holds no text."""
        if not isinstance(text, str) or not text.strip():
            raise UnusableReply(
                f"{self.name}: reply had an unexpected shape", input_tokens, output_tokens
            )
        return LLMResponse(text, self.name, self.model, input_tokens, output_tokens)


class AnthropicProvider(_HttpProvider):
    """Claude models through the Anthropic Messages API."""

    def __init__(self, name: str, model: str, api_key: str, **kwargs: Any) -> None:
        """Create the adapter; `base_url` defaults to Anthropic's API."""
        kwargs.setdefault("base_url", "https://api.anthropic.com")
        super().__init__(name, model, api_key, **kwargs)

    def complete(self, request: LLMRequest) -> LLMResponse:
        """Send the request and return the model's text."""
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": request.max_tokens,
            "messages": [{"role": "user", "content": request.prompt}],
        }
        generation = _CLAUDE.match(self.model)
        if generation and int(generation[1]) >= 5:
            body["max_tokens"] += THINKING_ROOM
            # Judging one posting needs little thought; older models refuse the setting (ADR-0007).
            body["output_config"] = {"effort": "low"}
        if request.system:
            body["system"] = request.system
        data = self._post(
            "/v1/messages",
            body,
            {"x-api-key": self._api_key or "", "anthropic-version": "2023-06-01"},
        )
        text: object = None
        with suppress(KeyError, TypeError, AttributeError):
            text = "".join(b["text"] for b in data["content"] if b.get("type") == "text")
        usage = data.get("usage")
        return self._answer(text, _tokens(usage, "input_tokens"), _tokens(usage, "output_tokens"))


class OpenAIProvider(_HttpProvider):
    """OpenAI models, or any server speaking the same chat API (set `base_url`)."""

    def __init__(self, name: str, model: str, api_key: str | None, **kwargs: Any) -> None:
        """Create the adapter; `base_url` defaults to OpenAI's API."""
        kwargs.setdefault("base_url", "https://api.openai.com/v1")
        super().__init__(name, model, api_key, **kwargs)
        # Another server may have a small context, which counts the limit too, and refuse the call.
        self._limit_name = "max_completion_tokens"
        at_openai = httpx.URL(self._base_url).host == "api.openai.com"
        self._thinking_room = THINKING_ROOM if at_openai else 0

    def complete(self, request: LLMRequest) -> LLMResponse:
        """Send the request and return the model's text."""
        messages = [{"role": "user", "content": request.prompt}]
        if request.system:
            messages.insert(0, {"role": "system", "content": request.system})
        headers = {"authorization": f"Bearer {self._api_key}"} if self._api_key else {}
        data = self._post(
            "/chat/completions",
            {
                "model": self.model,
                "messages": messages,
                self._limit_name: request.max_tokens + self._thinking_room,
            },
            headers,
        )
        text: object = None
        with suppress(KeyError, IndexError, TypeError):
            text = data["choices"][0]["message"]["content"]
        usage = data.get("usage")
        return self._answer(
            text, _tokens(usage, "prompt_tokens"), _tokens(usage, "completion_tokens")
        )


class LocalProvider(OpenAIProvider):
    """A model running on this Mac (Ollama, LM Studio, llama.cpp) via its OpenAI-style server.

    Its destination is LOCAL, so it may see every privacy tier. The URL must point at this
    machine, and the model must run here (Ollama's "-cloud" models don't); anything else is refused,
    so "local" can't be misconfigured into a leak.
    """

    destination = Destination.LOCAL
    _trust_env = False  # a proxy variable must never carry a Personal prompt off this machine

    def __init__(
        self,
        name: str,
        model: str,
        base_url: str = "http://localhost:11434/v1",
        **kwargs: Any,
    ) -> None:
        """Create the adapter; raises ValueError if it would leave this machine."""
        host = httpx.URL(base_url).host
        if host not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError(f"A local provider must use localhost, not {host!r}.")
        check_runs_here(model)
        super().__init__(name, model, None, base_url=base_url, **kwargs)
        # Ollama ignored the newer name until December 2026, so an answer could run on and on.
        self._limit_name = "max_tokens"


class GoogleProvider(_HttpProvider):
    """Gemini models through the Google Generative Language API."""

    def __init__(self, name: str, model: str, api_key: str, **kwargs: Any) -> None:
        """Create the adapter; `base_url` defaults to Google's API."""
        kwargs.setdefault("base_url", "https://generativelanguage.googleapis.com/v1beta")
        super().__init__(name, model, api_key, **kwargs)

    def complete(self, request: LLMRequest) -> LLMResponse:
        """Send the request and return the model's text."""
        body: dict[str, Any] = {
            "contents": [{"role": "user", "parts": [{"text": request.prompt}]}],
            "generationConfig": {"maxOutputTokens": request.max_tokens + THINKING_ROOM},
        }
        if request.system:
            body["systemInstruction"] = {"parts": [{"text": request.system}]}
        # The key goes in a header, not the URL, so it can't end up in a logged address.
        data = self._post(
            f"/models/{self.model}:generateContent", body, {"x-goog-api-key": self._api_key or ""}
        )
        text: object = None
        with suppress(KeyError, IndexError, TypeError, AttributeError):
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts)
        usage = data.get("usageMetadata")
        # Gemini counts its thinking apart from the answer and bills both at the output price.
        return self._answer(
            text,
            _tokens(usage, "promptTokenCount"),
            _tokens(usage, "candidatesTokenCount", "thoughtsTokenCount"),
        )
