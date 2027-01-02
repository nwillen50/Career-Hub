"""Add a job by link from the web app (CH-247), with the rules of `hub add-job` (ADR-0034).

A Greenhouse, Lever, or Ashby link is read from that company's public board. Any other link needs
the company, the title, and the pasted description, and its page is never requested: LinkedIn and
Handshake are refused in `modules/jobs/manual.py` itself. Nothing here applies to a job.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from threading import Lock
from urllib.parse import parse_qs

import httpx
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from careerhub.modules.jobs.manual import (
    ManualJobError,
    add_job,
    classify,
    find_by_link,
    guess_from_link,
    with_scheme,
)
from careerhub.profile.files import ProfileFileError, load_preferences

#: The longest description kept (a long posting is about 10,000 characters).
MAX_TEXT = 40_000
MAX_FIELD = 300
MAX_LINK = 1000
#: Held while a job is added: the second of two clicks must find the job, not add it again.
_ADDING = Lock()


@dataclass(frozen=True)
class AddJobForm:
    """What the user typed, kept so a problem never loses it."""

    url: str = ""
    company: str = ""
    title: str = ""
    text: str = ""

    @classmethod
    def read(cls, body: bytes) -> AddJobForm:
        """Read the posted form, cutting each field to its limit."""
        form = parse_qs(body.decode("utf-8", "replace"))

        def field(name: str, most: int) -> str:
            return form.get(name, [""])[0].replace("\x00", "").strip()[:most]

        return cls(
            field("url", MAX_LINK + 1),
            field("company", MAX_FIELD),
            field("title", MAX_FIELD),
            field("text", MAX_TEXT),
        )


def add_from_form(session: Session, form: AddJobForm, client: httpx.Client) -> tuple[int, bool]:
    """Add the job; return its id and whether it was listed already.

    Raises `ManualJobError` saying what is missing.
    """
    if not form.url:
        raise ManualJobError("Paste the job's link first.")
    if len(form.url) > MAX_LINK:
        raise ManualJobError("That link is too long. Copy it again from your browser.")
    url = with_scheme(form.url)
    # A guess must not count as a title the user typed when the link is already in the list.
    unknown = classify(url) is None and find_by_link(session, url) is None
    guess = guess_from_link(url) if unknown else None
    title = form.title or (guess[0] if guess else "")
    company = form.company or (guess[1] if guess else "")
    preferences = load_preferences()
    aliases = preferences.alias_keys() if preferences else {}
    result = add_job(session, url, company or None, title or None, form.text, client, aliases)
    return result.job.id, result.listed


def add_job_routes(
    app: FastAPI,
    open_session: Callable[[], AbstractContextManager[Session]] | None,
    client: Callable[[], httpx.Client],
    render: Callable[..., Response],
) -> None:
    """Add the `/add-job` page, which `render(request, form, problem, status, field)` draws.

    `field` is the box the problem is about.
    """

    @app.get("/add-job", response_class=HTMLResponse)
    def show(request: Request) -> Response:
        return render(request, AddJobForm(), None, 200)

    @app.post("/add-job")
    async def add(request: Request) -> Response:
        if open_session is None:
            return HTMLResponse("Not found.", status_code=404)
        form = AddJobForm.read(await request.body())

        def work() -> tuple[int, bool]:
            with _ADDING, open_session() as session, client() as http:
                return add_from_form(session, form, http)

        try:  # in a thread: a slow job board must not freeze the app's other pages
            job_id, listed = await run_in_threadpool(work)
        except ManualJobError as error:
            return render(request, form, str(error), 200, error.field)
        except ProfileFileError as error:
            return render(request, form, f"Nothing was added. {error}", 200)
        return RedirectResponse(f"/jobs/{job_id}{'?listed=1' if listed else ''}", status_code=303)
