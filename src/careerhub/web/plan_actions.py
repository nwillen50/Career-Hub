"""The Plan tab's buttons (CH-241): keep a plan, mark a block done, ask for a new plan.

Every POST has already passed the app's session, Origin, and CSRF checks. Nothing here writes to a
calendar or sends anything; the plan lives only in the encrypted database.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from threading import Lock
from typing import Annotated, Literal

from fastapi import FastAPI, Path
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from careerhub.core.models import utcnow
from careerhub.modules.plan.ics import IcsError
from careerhub.modules.plan.kept import keep_plan, kept_blocks, set_done, start_over
from careerhub.web.plan_view import suggest

#: Held while a plan is checked for and saved.
_KEEPING = Lock()


def add_plan_routes(
    app: FastAPI, open_session: Callable[[], AbstractContextManager[Session]] | None
) -> None:
    """Add the POST routes; each one answers with the Plan tab again."""

    def back(place: str = "blocks-h") -> Response:
        """Return to `place` on the page, so that the keyboard goes on from there (CH-334)."""
        return RedirectResponse(f"/plan#{place}", status_code=303)

    @app.post("/plan/keep")
    def keep() -> Response:
        if open_session is None:
            return HTMLResponse("Not found.", status_code=404)
        with _KEEPING, open_session() as session:  # two tabs must not save the plan twice
            now = utcnow()
            if not kept_blocks(session, now):  # a second press must not replace a kept plan
                try:
                    keep_plan(session, suggest(session, now), now)
                except IcsError:
                    pass  # the page says what is wrong with the calendar file
        return back()

    @app.post("/plan/new")
    def new() -> Response:
        if open_session is None:
            return HTMLResponse("Not found.", status_code=404)
        with open_session() as session:
            start_over(session, utcnow())
        return back()

    @app.post("/plan/blocks/{block_id}/{answer}")
    def answer_block(
        block_id: Annotated[int, Path(ge=1, lt=2**62)], answer: Literal["done", "undone"]
    ) -> Response:
        if open_session is None:
            return HTMLResponse("Not found.", status_code=404)
        with open_session() as session:
            saved = set_done(session, block_id, answer == "done", utcnow())
        # from a page left open: that plan is over, and the press must not be lost without a word
        return (
            back(f"block-{block_id}")
            if saved
            else RedirectResponse("/plan?over=1", status_code=303)
        )
