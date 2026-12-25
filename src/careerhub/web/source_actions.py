"""Deciding on job sources from System status (CH-240): approve, reject, or stop using one.

The same decisions as `hub sources approve|reject|disable` (ADR-0012), made by a button the user
presses. Every POST has already passed the app's session, Origin, and CSRF checks. Nothing is
fetched here: an approved source is read by the next nightly or midday run.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Annotated, Literal

from fastapi import FastAPI, Path
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from careerhub.core.models import Source
from careerhub.modules.jobs.sources import approve_source, disable_source, reject_source

Decision = Literal["approve", "reject", "disable"]
_ACTIONS = {"approve": approve_source, "reject": reject_source, "disable": disable_source}
#: The buttons a source shows, by its status, as (decision, label).
CHOICES: dict[str, tuple[tuple[Decision, str], ...]] = {
    "proposed": (("approve", "Approve"), ("reject", "Reject")),
    "approved": (("disable", "Stop using"),),
    "rejected": (("approve", "Approve"),),
    "disabled": (("approve", "Approve"),),
}


def choices(source: Source) -> tuple[tuple[Decision, str], ...]:
    """Return the decisions the user can make about `source` now, as (decision, label)."""
    return CHOICES.get(source.status, ()) if source.kind != "manual" else ()


def add_source_routes(
    app: FastAPI, open_session: Callable[[], AbstractContextManager[Session]] | None
) -> None:
    """Add `POST /sources/<id>/<decision>`, which answers with System status again."""

    @app.post("/sources/{source_id}/{decision}")
    def decide(source_id: Annotated[int, Path(ge=1, lt=2**62)], decision: Decision) -> Response:
        if open_session is None:
            return HTMLResponse("Not found.", status_code=404)
        with open_session() as session:
            source = session.get(Source, source_id)
            if source is None:
                return HTMLResponse("Not found.", status_code=404)
            # A page left open may offer a choice that no longer fits; it then changes nothing.
            if decision in [offered for offered, _ in choices(source)]:
                _ACTIONS[decision](session, source_id)
        return RedirectResponse("/status#src-h", status_code=303)
