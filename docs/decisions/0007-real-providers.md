# 0007. Real providers: thin httpx adapters

- Status: Accepted
- Date: 2026-10-21
- Ticket: CH-52, for epic CH-16 (step 2)
- Deciders: Sam (owner), Leo (reviewer), Nicholas (approver)

## Context

The router (ADR-0003) needs real adapters behind the `Provider` protocol for Anthropic, OpenAI,
Google, and local models. The PRD asks for "a thin in-house adapter, optionally on top of LiteLLM".

## Decision

1. **Direct HTTPS with `httpx`**, one small class per API, instead of each vendor's SDK or LiteLLM:
   one new dependency, and no hidden retries, fallbacks, or logging between the router and the wire.
2. **Local = any OpenAI-compatible server on this machine** (Ollama, LM Studio, llama.cpp).
   `LocalProvider` refuses a `base_url` whose host isn't localhost, so a "local" provider can't
   be misconfigured into sending Sensitive data off the Mac.
   Added Dec 24, 2026 (CH-267): Ollama's cloud models ("gpt-oss:120b-cloud") answer on localhost but
   send the prompt to ollama.com, so a model name ending in "cloud" is refused as local too.
3. **API keys are passed in by the caller** and read from the Keychain with `load_api_key`
   (entry `api-key-<provider name>`). Keys go in headers, never URLs.
4. **Errors carry the status code only** (`ProviderError`): a response body can echo the prompt.
5. **`trains_on_data` is a constructor argument, default False**, to be set from settings per
   provider terms (PRD). Anthropic, OpenAI, and Google API terms don't train on API data by default,
   but Nicholas should confirm for the plans he uses.
6. **Tests use `httpx.MockTransport`**; nothing here touches the network.

7. **Room to think (CH-318, Dec 26).** The current Claude, Gemini and OpenAI models think before they write, and that
   counts toward the same token limit as the answer. Requests to Gemini, OpenAI and Claude models from generation 5
   get 4,000 tokens on top of the limit their task asks for, and those Claude models are asked for `effort: low`,
   because judging one posting needs little thought. Only what is used is billed. Older Claude models refuse the
   setting. Local models and other OpenAI-style servers get no extra room: a small context counts it and refuses
   the call.

## Evidence

`tests/llm/test_providers.py`: request shape and reply parsing for each API, key placement,
local-host check, Sensitive calls refused for cloud and allowed for local, safe errors.

## Alternatives considered

- **Vendor SDKs.** Three heavy dependencies with their own retry and logging behavior.
- **LiteLLM.** Optional in the PRD; its routing would sit around our privacy check.

## Consequences

- Model names and prices are configuration, passed in by the caller; none are hard-coded here.
- Wiring providers from settings (names, models, prices) comes with the first step that calls a
  model for real (step 5).
- Streaming, tool use, and images are not supported; the pipeline needs only text in and out.
