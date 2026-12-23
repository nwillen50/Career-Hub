"""The `log_level` setting decides how much detail the log file has (bug CH-227)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from careerhub.cli import _start_logging
from careerhub.core.logging import LOGGER_NAME, configure_logging


@pytest.fixture(autouse=True)
def _reset_logger() -> Iterator[None]:
    yield
    configure_logging()  # closes the file handler
    logging.getLogger(LOGGER_NAME).handlers.clear()


@pytest.mark.parametrize(
    "saved, level",
    [
        ('{"log_level": "DEBUG"}', logging.DEBUG),
        ('{"log_level": "ERROR"}', logging.ERROR),
        ("{}", logging.INFO),
        ("{broken", logging.INFO),  # the command reports the broken file; logging still starts
    ],
)
def test_log_level_setting_is_used(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, saved: str, level: int
) -> None:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "settings.json").write_text(saved)
    _start_logging()
    assert logging.getLogger(LOGGER_NAME).level == level
