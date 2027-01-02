"""The `hub models ...` commands: see the catalog, add or remove a key, add a custom model.

Keys are read with a hidden prompt, stored only in the Keychain, and never printed, logged, or
written to a file. Each function returns an exit code and prints plain text. They take the key
store and prompts as arguments so tests can run them without a Keychain or a terminal.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from typing import Any

from pydantic import ValidationError

from careerhub.core.secrets import KeyStore
from careerhub.core.settings import ProviderSetting, Settings, load_settings, save_settings
from careerhub.llm.catalog import (
    PERSONAL_TASKS,
    PUBLIC_TASKS,
    Preset,
    apply_overrides,
    is_running,
    load_catalog,
    ollama_is_running,
    shown_route,
    stale_warning,
    with_catalog,
    without_key,
)
from careerhub.llm.providers import ProviderError, UnusableReply, api_key_name

#: Short names accepted by `hub models add` / `remove`, and the presets each one covers.
GROUPS = {
    "anthropic": ("claude-haiku", "claude-sonnet"),
    "openai": ("openai-cheap", "openai-strong"),
    "local": ("local-8b",),
}
CUSTOM_KINDS = ("anthropic", "openai", "google", "local")


@dataclass(frozen=True)
class _Choice:
    """The presets a command applies to, or a message saying why none were chosen."""

    presets: tuple[Preset, ...]
    error: str = ""


def _choose(name: str, tier: str | None) -> _Choice:
    """Resolve `name` (a group like "gemini" with its tier, or a preset name) to presets."""
    by_name = {p.name: p for p in load_catalog().presets}
    if name == "gemini":
        if tier not in ("free", "paid"):
            return _Choice(
                (), "Gemini needs --tier free or --tier paid (free trains on your data)."
            )
        return _Choice((by_name[f"gemini-{tier}"],))
    if tier is not None:
        return _Choice((), "--tier only applies to gemini.")
    names = GROUPS.get(name, (name,))
    if not all(n in by_name for n in names):
        known = ", ".join(sorted([*GROUPS, "gemini", *by_name]))
        return _Choice((), f"Unknown model {name!r}. Choose one of: {known}.")
    return _Choice(tuple(by_name[n] for n in names))


def _price(preset: Preset | ProviderSetting) -> str:
    if preset.input_per_mtok is None or preset.output_per_mtok is None:
        return "no price"
    return f"${preset.input_per_mtok:g} in / ${preset.output_per_mtok:g} out per million tokens"


def models_list(
    store: KeyStore, today: date, local_running: Callable[[], bool] = ollama_is_running
) -> int:
    """Print every preset, whether it is switched on, and its prices with the date checked.

    A model or price the user changed in `preset_overrides` is shown, not the catalog's (CH-353).
    """
    catalog = load_catalog()
    settings = load_settings()
    for preset in catalog.presets:
        used = apply_overrides(preset, settings)
        on = (
            is_running(preset, settings, local_running)
            if preset.kind == "local"
            else bool(store.get(api_key_name(preset.name)))
        )
        data = "trains on your data (public tasks only)" if used.trains_on_data else "no training"
        state = "ON " if on else "off"
        print(f"{state} {preset.name:<14} {used.model:<20} {_price(used)}; {data}")
    print(f"Prices checked on {catalog.prices_checked}.")
    warning = stale_warning(today)
    if warning:
        print(f"Warning: {warning}")
    return 0


def models_add(
    store: KeyStore, name: str, tier: str | None, ask_secret: Callable[[str], str]
) -> int:
    """Ask for the API key (hidden) and save it in the Keychain for the chosen presets."""
    choice = _choose(name, tier)
    if choice.error:
        print(choice.error)
        return 1
    if choice.presets[0].kind == "local":
        print(
            "The local model needs no key. Install Ollama, run `ollama pull "
            f"{choice.presets[0].model}`, and keep it running. Set its context length to 16k: with "
            "Ollama's usual 4k, long postings are cut without a word (docs/model-setup.md, step 3)."
        )
        return 0
    key = ask_secret(f"API key for {name} (input is hidden): ").strip()
    if problem := _key_problem(key):
        print(problem)
        return 1
    for preset in choice.presets:
        store.set(api_key_name(preset.name), key)
    print(
        f"Saved the key in the Keychain. Switched on: {', '.join(p.name for p in choice.presets)}."
    )
    return 0


def _key_problem(key: str) -> str | None:
    """Say why `key` can't be a key, or None. The key itself is never repeated."""
    if not key:
        return "No key entered; nothing saved."
    if not key.isascii() or not key.isprintable() or " " in key:
        return (
            "That is not a whole key: it has a space or a character no key has. A page may show it "
            'shortened ("sk-\u2026"); use its Copy button. Nothing saved.'
        )
    return None


def models_remove(
    store: KeyStore, name: str, tier: str | None, confirm: Callable[[str], str]
) -> int:
    """After a yes/no question, delete the saved key for the chosen presets."""
    choice = _choose(name, tier)
    if choice.error:
        print(choice.error)
        return 1
    names = ", ".join(p.name for p in choice.presets)
    if confirm(f"Delete the saved key for {names}? [y/N] ").strip().lower() not in ("y", "yes"):
        print("Nothing removed.")
        return 1
    for preset in choice.presets:
        store.delete(api_key_name(preset.name))
    print(f"Removed the key for {names}.")
    return 0


def _why(error: Any) -> str:
    """Say what is wrong with one field, in plain words (never echoing a secret)."""
    field = str(error["loc"][0]) if error["loc"] else "model"
    detail = str(error.get("ctx", {}).get("error", "")).strip()
    return f"{field}: {detail}" if detail else field


def models_add_custom(
    store: KeyStore,
    settings: Settings,
    options: dict[str, str | bool],
    ask_secret: Callable[[str], str],
) -> int:
    """Add your own model (any OpenAI-compatible address, or another kind) to settings.

    `options` holds name, kind, model, and optionally base_url, input, output, no_training.
    A cloud model is assumed to train on your data unless `no_training` is set (CH-117).
    """
    taken = {p.name for p in settings.providers} | {p.name for p in load_catalog().presets}
    if options.get("name") in taken:
        print(f"The name {options.get('name')!r} is already used.")
        return 1
    try:
        kind = options.get("kind")
        provider = ProviderSetting.model_validate(
            {
                "name": options.get("name"),
                "kind": options.get("kind"),
                "model": options.get("model"),
                "base_url": options.get("base_url"),
                "input_per_mtok": options.get("input"),
                "output_per_mtok": options.get("output"),
                "trains_on_data": not options.get("no_training", False) and kind != "local",
            }
        )
    except ValidationError as error:
        print("Invalid model: " + "; ".join(_why(e) for e in error.errors()))
        return 1
    key_name = api_key_name(provider.name)
    previous = store.get(key_name)  # put it back if saving fails
    if provider.kind != "local":
        key = ask_secret(f"API key for {provider.name} (input is hidden): ").strip()
        if problem := _key_problem(key):
            print(problem)
            return 1
        store.set(key_name, key)
    try:
        save_settings(settings.model_copy(update={"providers": (*settings.providers, provider)}))
    except BaseException:
        if provider.kind != "local":  # a failed save must not leave a key with no model
            if previous is None:
                store.delete(key_name)
            else:
                store.set(key_name, previous)
        raise
    print(f"Added {provider.name}. Add it to model_routes in settings.json to use it.")
    return 0


def models_routes(
    settings: Settings, store: KeyStore, local_running: Callable[[], bool] = ollama_is_running
) -> int:
    """Print the model each task will try, in order, and why."""
    setup = with_catalog(settings, store, local_running)
    keyless = without_key(setup.settings, store)
    for task in (*PUBLIC_TASKS, *PERSONAL_TASKS):
        shown = shown_route(setup, task, keyless)
        print(f"{task:<16} {shown}   [{setup.reasons.get(task, '')}]")
    return 0


def models_check(
    settings: Settings,
    store: KeyStore,
    sessions: Any,
    client: Any = None,
    local_running: Callable[[], bool] = ollama_is_running,
) -> int:
    """Send one tiny public call to each configured model and print OK or the short reason.

    Nothing personal is sent: the prompt is "ping" and a random id, sent through the router (so
    the budget applies). A failure prints the same safe reason the nightly report and the log use
    (never a key or a reply body). Exit 1 if any fail.
    """
    import uuid

    from careerhub.llm.cost import BudgetExceeded
    from careerhub.llm.router import Router
    from careerhub.llm.setup import build_router
    from careerhub.llm.types import LLMRequest, PrivacyTier

    # The built-in models (switched on by a stored key) come from the catalog, as for routes;
    # without this only hand-written providers were checked (CH-217).
    settings = with_catalog(settings, store, local_running).settings
    setup = build_router(settings, store, sessions, client)
    router: Router = setup.router
    failed = bool(setup.problems)
    for problem in setup.problems:
        print(f"skipped: {problem}")
    for name in setup.built:
        # Through the router like every model call (privacy check, budget, cost log). A fresh id
        # in the prompt keeps the answer cache from hiding a key that stopped working.
        request = LLMRequest(
            prompt=f"ping {uuid.uuid4().hex[:8]}", tier=PrivacyTier.PUBLIC, max_tokens=5,
            essential=False,
        )  # fmt: skip
        try:
            router.complete(request, name)
        except UnusableReply as error:
            # It used tokens, so the key and model id work: a model that thinks first can spend this
            # tiny call before it writes anything (CH-227). No tokens means it is an error reply.
            worked = error.input_tokens + error.output_tokens > 0
            failed = failed or not worked
            print(f"{name}: OK" if worked else f"{name}: FAILED {error.reason}")
        except ProviderError as error:
            failed = True
            print(f"{name}: FAILED {error.reason}")
        except BudgetExceeded:
            failed = True
            print(f"{name}: SKIPPED the monthly budget is reached (calls are paused)")
        else:
            print(f"{name}: OK")
    if not setup.built:
        print("No models are set up. Run `hub models list` to see how to add one.")
        return 1
    return 1 if failed else 0
