"""Shared test setup."""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from careerhub.llm import Router


@pytest.fixture(autouse=True)
def no_real_waiting_between_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """A source retry (CH-164) pauses between tries; tests must never really wait."""
    import types

    monkeypatch.setattr(
        "careerhub.modules.jobs.ingest.time", types.SimpleNamespace(sleep=lambda seconds: None)
    )
    # A night waits for the first job board to answer (CH-323).
    monkeypatch.setattr("careerhub.pipeline.OFFLINE_WAIT", 0.0)
    # The router waits after a server error (CH-318). Its default is fixed when it is defined.
    defaults = tuple(
        (lambda seconds: None) if value is time.sleep else value
        for value in Router.__init__.__defaults__ or ()
    )
    monkeypatch.setattr(Router.__init__, "__defaults__", defaults)


@pytest.fixture(autouse=True)
def never_the_real_data_folder(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """A test that forgets to choose a data folder must not read or create the user's own.

    A test that sets `CAREERHUB_DATA_DIR` (or removes it, to check the default) still wins.
    """
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path_factory.mktemp("no-data-folder")))


@pytest.fixture(autouse=True)
def never_the_real_keychain(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> object:
    """Fail any test that reaches the real Keychain (CH-206).

    On a Mac a stray call opens a system dialog (once it even offered to reset the login keychain).
    Tests use InMemoryKeyStore or a fake backend; only test_secrets_real_keychain.py, turned on by
    CAREERHUB_TEST_REAL_KEYCHAIN=1, may use the real one.
    """
    import types

    import keyring.errors

    if request.node.path.name == "test_secrets_real_keychain.py":
        yield None
        return
    touched: list[str] = []

    def refuse(action: str):  # type: ignore[no-untyped-def]
        def call(*args: object, **kwargs: object) -> None:
            touched.append(action)
            raise keyring.errors.NoKeyringError("tests must not use the real Keychain")

        return call

    fake = types.SimpleNamespace(
        get_password=refuse("get"),
        set_password=refuse("set"),
        delete_password=refuse("delete"),
        errors=keyring.errors,
    )
    monkeypatch.setattr("careerhub.core.secrets.keyring", fake)
    yield None
    if touched:
        pytest.fail(f"this test reached the real Keychain ({', '.join(touched)}); use a test store")


@pytest.fixture(autouse=True)
def never_the_network(monkeypatch: pytest.MonkeyPatch) -> object:
    """Fail any test that asks a real server (CH-376).

    A test that forgot its fake client asked Greenhouse, Lever and Ashby for a made-up company. It
    passed, because the app takes no answer for an empty board. This Mac itself may be asked.
    """
    asked: list[str] = []
    real = httpx.HTTPTransport.handle_request

    def handle(transport: httpx.HTTPTransport, request: httpx.Request) -> httpx.Response:
        if request.url.host in ("localhost", "127.0.0.1", "::1"):
            return real(transport, request)
        asked.append(request.url.host)
        raise httpx.ConnectError("tests must not use the network")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle)
    yield None
    if asked:
        pytest.fail(f"this test asked {', '.join(sorted(set(asked)))}; pass a fake client")


@pytest.fixture(autouse=True)
def never_the_real_calendar(monkeypatch: pytest.MonkeyPatch) -> None:
    """The weekly plan never opens the real Apple Calendar in a test (CH-208).

    On a Mac with EventKit installed, tests that turn Apple Calendar on used to read the user's
    real calendar (and could ask for permission). Tests that need calendar data pass a fake store
    to AppleCalendar; here the plan sees Apple Calendar as unavailable, as it is off a Mac.
    """
    from careerhub.modules.plan.apple import CalendarUnavailable

    def unavailable() -> object:
        raise CalendarUnavailable("Apple Calendar is never read in tests.")

    monkeypatch.setattr("careerhub.modules.plan.suggest.open_event_kit_store", unavailable)


@pytest.fixture(autouse=True)
def follow_to_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Let `client.post` return the page that answers a form, as a person sees it.

    The app gives that page an address of its own and sends the browser there (CH-370). A test about
    that step itself uses `client.request("POST", ...)`.
    """
    plain = TestClient.post

    def post(client: TestClient, *args: Any, **kwargs: Any) -> Any:
        reply = plain(client, *args, **kwargs)
        where = reply.headers.get("location", "")
        return client.get(where) if reply.status_code == 303 and "?shown=" in where else reply

    monkeypatch.setattr(TestClient, "post", post)
