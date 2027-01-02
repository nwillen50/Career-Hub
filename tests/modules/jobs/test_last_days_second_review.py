"""Last days that a second review found taken for first ones (CH-373)."""

from __future__ import annotations

from datetime import date

import httpx
import pytest
import test_pipeline

from careerhub.modules.jobs.rounds import open_round

env = test_pipeline.env
#: No board knows these companies, and no test may ask the network.
OFFLINE = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(404)))
DAY, TODAY = date(2026, 12, 15), date(2027, 1, 2)


@pytest.mark.parametrize(
    "text",
    [
        "Application deadline: December 15, 2026 (priority given to Michigan residents).",
        "Apply by December 15, 2026, with priority given to students graduating in 2027.",
        "Applications are open until December 15, 2026, and priority is given to US citizens.",
        "We begin reviewing applications immediately and will accept them until December 15, 2026.",
        "We value early applications and will accept them until December 15, 2026.",
        "We encourage early applications before the deadline, December 15, 2026.",
    ],
)
def test_a_closed_job_stays_closed(text: str) -> None:
    assert open_round(text, DAY, TODAY) == DAY
