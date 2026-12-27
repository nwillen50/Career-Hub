"""A night that didn't run is told, and one that starts offline still runs (CH-323)."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import test_pipeline
from fastapi.testclient import TestClient

from careerhub import cli
from careerhub.catchup import missed_night, record_skip
from careerhub.core.models import utcnow
from careerhub.core.runlog import finish_run, start_run
from careerhub.core.secrets import InMemoryKeyStore, KeyStoreUnavailableError
from careerhub.core.settings import Settings
from careerhub.core.storage import session_factory
from careerhub.modules.attention import AttentionState, attention_state
from careerhub.modules.notify import FakeNotifier, message_for
from careerhub.pipeline import OFFLINE_PAUSES, run_nightly, run_refresh
from careerhub.web.app import create_app

env = test_pipeline.env


@pytest.fixture
def session(env: Any) -> Iterator[Any]:
    with session_factory(env[0])() as opened:
        yield opened


def test_a_night_skipped_on_battery_is_told_until_a_run(session: Any) -> None:
    now = utcnow()
    assert missed_night(session, now, Settings()) is None
    record_skip(session, now - timedelta(hours=1))
    state = attention_state(session, now)
    assert state.skipped and not state.error and "skipped on battery" in state.description
    banner = message_for(state)
    assert banner is not None and "on battery" in banner.body
    assert banner.body.endswith("Open Today.")
    failed = start_run(session, "nightly")  # an older failure must not hide the skip
    failed.started_at = now - timedelta(hours=25)
    finish_run(session, failed, error=ValueError())
    state = attention_state(session, now)
    assert state.error and "skipped on battery" in state.description
    assert "on battery" in (message_for(state) or banner).body
    app = create_app("t", 8000, lambda: True, session_factory(session.get_bind()))
    page = TestClient(app, base_url="http://127.0.0.1:8000")
    page.get("/?t=t")
    assert "skipped because the Mac was on battery" in page.get("/today").text
    finish_run(session, start_run(session, "nightly"))
    assert missed_night(session, utcnow(), Settings()) is None
    assert not attention_state(session).skipped
    assert "skipped because" not in page.get("/today").text


def test_a_skip_and_what_waits_are_one_notification() -> None:
    shown = message_for(AttentionState(1, 2, False, skipped=True))
    assert shown is not None and shown.body == (
        "Last night's run was skipped: the Mac was on battery. "
        "2 top jobs to look at and 1 follow-up due. Open Today."
    )


def test_the_advice_fits_the_time(session: Any) -> None:
    morning = datetime.now().astimezone().replace(hour=6, minute=0, second=0, microsecond=0)
    record_skip(session, (morning - timedelta(hours=4)).astimezone(UTC))
    early = missed_night(session, morning.astimezone(UTC), Settings()) or ""
    late = missed_night(session, (morning + timedelta(hours=6)).astimezone(UTC), Settings()) or ""
    assert "before 08:00" in early and "Run hub nightly now" in late
    old = (morning + timedelta(days=5)).astimezone(UTC)
    assert missed_night(session, old, Settings()) is None  # the schedule was probably stopped


class Offline:
    """The board can't be reached for the first `failures` requests."""

    def __init__(self, failures: int) -> None:
        self.left, self.asked = failures, 0
        self.good = test_pipeline.handler()

    def client(self) -> httpx.Client:
        def handle(request: httpx.Request) -> httpx.Response:
            if request.url.host != "boards-api.greenhouse.io":
                return self.good.send(request)
            self.asked += 1
            self.left -= 1
            if self.left >= 0:
                raise httpx.ConnectError("no network")
            return self.good.send(request)

        return httpx.Client(transport=httpx.MockTransport(handle))


def test_a_night_waits_for_the_network_to_come_back(env: Any) -> None:
    board = Offline(12)
    now, store = test_pipeline.NOW, InMemoryKeyStore()
    report = run_nightly(env[0], store, test_pipeline.SETTINGS, board.client(), now)
    assert (report.sources_ok, report.sources_failed, report.scored) == (1, 0, 1)


def test_it_does_not_wait_for_ever_and_a_refresh_not_at_all(env: Any) -> None:
    now, store = test_pipeline.NOW, InMemoryKeyStore()
    board = Offline(10_000)
    report = run_refresh(env[0], store, test_pipeline.SETTINGS, board.client(), now)
    once = board.asked
    assert report.sources_failed == 1 and once <= 5
    report = run_nightly(env[0], store, test_pipeline.SETTINGS, board.client(), now)
    assert report.sources_failed == 1 and board.asked == once * (OFFLINE_PAUSES + 2)


def test_a_night_that_could_not_open_its_data_is_announced(
    env: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    class Locked(InMemoryKeyStore):
        def get(self, name: str) -> str | None:
            raise KeyStoreUnavailableError("locked")

    banner = FakeNotifier()
    monkeypatch.setattr(cli, "MacNotifier", lambda: banner)
    assert cli.main(["attention", "--notify"], Locked()) == 0
    assert cli.main(["attention", "--notify"], Locked()) == 0
    assert [shown.body[:32] for shown in banner.sent] == ["Career Hub can't open its data, "]
