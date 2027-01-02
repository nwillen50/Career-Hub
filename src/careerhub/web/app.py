"""The local web app: security, layout, and tabs (CH-138, ADR-0043).

`hub web` starts this on 127.0.0.1 only. Nothing here reaches the internet: HTMX, the stylesheets,
and the fonts are served from this package, and a strict Content-Security-Policy makes the browser
refuse anything else.

Who may talk to the app:

- **Host check.** Only `127.0.0.1` and `localhost` (on the app's own port) are answered; any other
  Host header gets 400. This stops DNS-rebinding pages from reading the app.
- **Session token.** Each start makes a new random token. Opening the link `hub web` prints
  (`/?t=<token>`) sets a session cookie (HttpOnly, SameSite=Strict); without it every page says how
  to open the app.
- **Origin and CSRF.** Any request that changes something must come from the app's own origin and
  carry the session's CSRF token (header `X-CSRF-Token`, which HTMX sends, or form field `csrf`).

Everything shown is escaped by Jinja2's autoescape; templates never mark posting or profile text
as safe.
"""

from __future__ import annotations

import hmac
import secrets
from collections.abc import Awaitable, Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import replace
from datetime import datetime
from importlib import resources
from threading import Lock
from typing import Annotated, Any
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Path, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy.engine import Engine
from sqlalchemy.exc import DatabaseError
from sqlalchemy.orm import Session
from starlette.exceptions import HTTPException

from careerhub.catchup import missed_night
from careerhub.core.migrate import migrate
from careerhub.core.models import Application, Job, Proposal, utcnow
from careerhub.core.secrets import KeychainKeyStore, KeyStore
from careerhub.core.settings import SettingsError, load_settings
from careerhub.core.storage import (
    DataMissingError,
    StorageError,
    open_database,
    session_factory,
    storage_problem,
)
from careerhub.llm import BudgetExceeded, PrivacyViolation, Router
from careerhub.llm.catalog import ollama_is_running, with_catalog
from careerhub.llm.providers import ProviderError
from careerhub.llm.setup import NoRoute, build_router, routes_for
from careerhub.modules.conversation import ask, build_context, recent_messages
from careerhub.modules.jobs import interests
from careerhub.modules.jobs.applications import (
    STATUS_LABELS,
    TrackerError,
    set_follow_up,
    set_next_step,
    tracker_status,
)
from careerhub.modules.jobs.applications import track as change_status
from careerhub.modules.jobs.careers_page import new_client, track_company
from careerhub.modules.jobs.evals import EvalError
from careerhub.modules.jobs.interests import with_confirmed
from careerhub.modules.jobs.labeling import LabelError, next_to_label, save_label
from careerhub.modules.jobs.labeling import counts as label_counts
from careerhub.modules.jobs.reactions import (
    UNDO_SECONDS,
    ReactionError,
    current_reaction,
    handled_job_ids,
    react,
    reacted_job_ids,
    undo,
)
from careerhub.modules.jobs.targets import TargetsError, copy_targets, load_targets, save_changes
from careerhub.modules.network import UnknownPerson
from careerhub.modules.network.interactions import (
    CHANNELS,
    InteractionError,
    log_interaction,
    set_contact_details,
    set_follow_up_done,
    set_own_words,
)
from careerhub.modules.proposals import (
    RUBRIC_KIND,
    ProposalError,
    declined_proposals,
    diff_mark,
    pending_proposals,
    scores_again,
)
from careerhub.modules.proposals import accept as accept_proposal
from careerhub.modules.proposals import reject as reject_proposal
from careerhub.modules.proposals import reopen as reopen_proposal
from careerhub.modules.rubric_effect import (
    MEANINGFUL_LABELS,
    EffectReport,
    accepted_rubric_changes,
    check_effect,
    estimate_calls,
    load_labels,
    rubric_after,
    rubric_before,
)
from careerhub.profile.facts import UnknownExtraction, accepted_facts, decide
from careerhub.profile.files import ProfileFileError, load_preferences, load_profile_doc
from careerhub.profile.models import HardConstraints
from careerhub.profile.rubric import load_rubric, write_starter_rubric
from careerhub.web import rules_form
from careerhub.web.add_job import AddJobForm, add_job_routes
from careerhub.web.answers import PARAMETER, KeptAnswers
from careerhub.web.browse_view import (
    AGES,
    MODES,
    REACTED,
    SORTS,
    BrowseQuery,
    gather_browse,
    whole_number,
)
from careerhub.web.grouping import group_by_place
from careerhub.web.job_detail import gather_job, status_of
from careerhub.web.localtime import local_stamp
from careerhub.web.people_view import (
    count_contacts,
    gather_contacts,
    gather_interactions,
    older_interactions,
    people_choices,
)
from careerhub.web.plain import plain
from careerhub.web.plan_actions import add_plan_routes
from careerhub.web.plan_view import gather_plan
from careerhub.web.profile_form import ABOUT_YOU, FormPage, add_form_routes, open_form, read_typed
from careerhub.web.profile_view import gather_profile
from careerhub.web.setup_view import gather_setup
from careerhub.web.shortlist import score_tier
from careerhub.web.source_actions import add_source_routes
from careerhub.web.status_view import gather_status
from careerhub.web.today import SECTIONS, clean_section, gather_today, job_cards
from careerhub.web.tracker_view import (
    STATUS_CHOICES,
    VIEW_CHOICES,
    RowView,
    TrackerQuery,
    clean_query,
    csv_for,
    follow_up_from_text,
    gather_tracker,
)

#: A job id the database can hold (SQLite integers are 64-bit); anything else is a 422, not a 500.
JobId = Annotated[int, Path(ge=1, le=2**63 - 1)]


def row_id(text: str) -> int | None:
    """Return the row number a form sent, or None when it isn't one ("²", or too large) (CH-351)."""
    if not (text.isascii() and text.isdigit() and len(text) < 20):
        return None
    return number if 0 < (number := int(text)) < 2**63 else None


SESSION_COOKIE = "ch_session"  # the port is added to it
SECTION_COOKIE = "ch_today_section"
REACTION_LABELS = {
    "interested": "interested",
    "not_interested": "not interested",
    "applied": "applied",
}
REASON_LABELS = (
    ("level", "Wrong level"),
    ("location", "Wrong location"),
    ("field", "Wrong field"),
    ("company", "Not this company"),
    ("pay", "Pay"),
)
SECTION_LABELS = (
    ("all", "All"),
    ("top", "Top jobs"),
    ("exploration", "Exploration"),
    ("followups", "Follow-ups"),
    ("deadlines", "Deadlines"),
)
ALLOWED_HOSTS = ("127.0.0.1", "localhost")
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
MAX_FORM_BYTES = 512 * 1024
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; font-src 'self'; "
    "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)
#: For a refused change. Not "reload": that would send the same refused request again.
NOT_SAVED = (
    "Not saved: this page was opened before Career Hub was restarted or its session ended. In "
    "another tab, open the newest link that `hub web` printed. Then press Back here and save again."
)
#: The tabs, in order: (path, label).
TABS = (
    ("/today", "Today"),
    ("/browse", "Browse"),
    ("/plan", "Plan"),
    ("/tracker", "Tracker"),
    ("/contacts", "Contacts"),
    ("/interactions", "Interactions"),
    ("/profile", "Profile"),
    ("/status", "System status"),
)
#: Held while a model answers a question (the other pages don't wait for it).
_ASKING = Lock()
BAD_DATE = "That date was not understood. Use YYYY-MM-DD, with all four digits of the year."
#: One "Check the effect" at a time: a second press waits, then reads the saved answers (CH-333).
_CHECKING = Lock()
NO_NAME = (
    "Put your own name in About you on the Profile page first, so it can be removed from what a "
    "model reads. Nothing was sent."
)
#: What the Conversation page says after a button on a suggestion was pressed.
DECIDED = {
    "accept": "Accepted.",
    "reject": "Declined. You can reopen it below.",
    "reopen": "It is back among the suggestions.",
}
PAGES = {
    "/today": ("Today", "Your top jobs, follow-ups, and deadlines will appear here."),
    "/browse": ("Browse", "Every open job will appear here."),
    "/plan": ("Plan", "This week's suggested blocks will appear here."),
    "/tracker": ("Tracker", "Applications and their statuses will appear here."),
    "/contacts": ("Contacts", "The people you know will appear here."),
    "/interactions": ("Interactions", "Your contact log and follow-ups will appear here."),
    "/profile": ("Profile", "What Career Hub knows about you will appear here."),
    "/status": ("System status", "Runs, sources, models, and spending will appear here."),
}


def database_opens(store: KeyStore | None = None) -> bool:
    """Say whether the encrypted database can be opened (key in the Keychain, file intact)."""
    try:
        migrate(open_database(store or KeychainKeyStore()))
    except Exception:  # any failure means "can't open"; the page never says why
        return False
    return True


def make_session_opener(store: KeyStore | None = None) -> Callable[[], Session]:
    """Return a function that opens a database session, opening the encrypted database on first use.

    Each session gets its own connection and releases it, so any worker thread is safe.
    """
    holder: dict[str, Engine] = {}

    def open_session() -> Session:
        if "engine" not in holder:
            holder["engine"] = open_database(
                store or KeychainKeyStore(), one_connection_per_use=True
            )
        return session_factory(holder["engine"])()

    return open_session


def make_eval_opener(
    store: KeyStore | None = None,
) -> Callable[[], tuple[Router, list[str], list[str]]]:
    """Return a function that builds the router and the extract and score routes for evals.

    Raises `NoRoute` when extraction or scoring has no usable model.
    """

    def open_eval() -> tuple[Router, list[str], list[str]]:
        keys = store or KeychainKeyStore()
        sessions = session_factory(open_database(keys, one_connection_per_use=True))
        settings = with_catalog(load_settings(), keys, ollama_is_running).settings
        setup = build_router(settings, keys, sessions)
        return (
            setup.router,
            routes_for(settings, "extract", setup.built),
            routes_for(settings, "score", setup.built),
        )

    return open_eval


def make_router_opener(
    store: KeyStore | None = None,
) -> Callable[[], tuple[Router, list[str]]]:
    """Return a function that builds the model router and the providers to try for "chat".

    Raises `NoRoute` (from `routes_for`) when no usable model is set up for chat.
    """

    def open_router() -> tuple[Router, list[str]]:
        keys = store or KeychainKeyStore()
        sessions = session_factory(open_database(keys, one_connection_per_use=True))
        settings = with_catalog(load_settings(), keys, ollama_is_running).settings
        setup = build_router(settings, keys, sessions)
        return setup.router, routes_for(settings, "chat", setup.built)

    return open_router


def create_app(
    token: str,
    port: int,
    check_database: Callable[[], bool] = database_opens,
    open_session: Callable[[], Session] | None = None,
    key_store: KeyStore | None = None,
    local_running: Callable[[], bool] = ollama_is_running,
    open_router: Callable[[], tuple[Router, list[str]]] | None = None,
    track_client: Callable[[], httpx.Client] = new_client,
    banner: str | None = None,
    open_eval: Callable[[], tuple[Router, list[str], list[str]]] | None = None,
) -> FastAPI:
    """Build the app. `token` is this start's secret; `check_database` says if data is usable.

    `open_session` gives a database session for the pages that read data (None: those pages show
    their empty state, which is what the skeleton tests use).
    """
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(
        directory=str(resources.files("careerhub.web").joinpath("templates"))
    )
    templates.env.globals["banner"] = banner  # shown on every page (the demo's "Demo data")
    templates.env.globals["score_tier"] = score_tier
    templates.env.globals["diff_mark"] = diff_mark
    templates.env.globals["scores_again"] = scores_again
    templates.env.filters["plain"] = plain
    sessions: dict[str, str] = {}  # session id -> CSRF token
    # Browsers share cookies between ports, so the port is in the name: the demo and the real app
    # must not end each other's session when both are open (CH-258).
    session_cookie = f"{SESSION_COOKIE}_{port}"
    opened = {"ok": False}  # once the database has opened, it is not re-checked on every page
    static_dir = str(resources.files("careerhub.web").joinpath("static"))
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    def page(request: Request, status: int, **context: Any) -> HTMLResponse:
        csrf = sessions.get(request.cookies.get(session_cookie, ""), "")
        base = {"tabs": TABS, "current": request.url.path, "csrf": csrf}
        return templates.TemplateResponse(
            request, "page.html", {**base, **context}, status_code=status
        )

    answers = KeptAnswers()

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        host = request.headers.get("host", "")
        name, _, given_port = host.partition(":")
        if name not in ALLOWED_HOSTS or (given_port and given_port != str(port)):
            return HTMLResponse("Bad host.", status_code=400)
        path = request.url.path
        response: Response
        if path.startswith("/static/"):
            response = await call_next(request)
        elif path == "/" and "t" in request.query_params:
            response = _start_session(request, token, sessions, session_cookie)
            if response.status_code == 303:
                response.headers["location"] = entry_path()
        else:
            sid = request.cookies.get(session_cookie, "")
            if sid not in sessions:
                response = page(
                    request,
                    403,
                    title="Open Career Hub with its link",
                    message=(
                        "Open Career Hub with the link `hub web` printed in your terminal."
                        if request.method not in UNSAFE_METHODS
                        else NOT_SAVED
                    ),
                    heading="Open Career Hub with its link",
                    plain=True,
                )
            elif request.method in UNSAFE_METHODS and not await _request_is_safe(
                request, host, sessions[sid]
            ):
                response = page(
                    request,
                    403,
                    title="Request refused",
                    heading="Request refused",
                    message=NOT_SAVED,
                    plain=True,
                )
            elif request.method == "GET" and (
                kept := answers.find(sid, path, request.query_params.get(PARAMETER))
            ):
                response = HTMLResponse(kept)
            else:
                response = await call_next(request)
                if (
                    request.method == "POST"
                    and response.status_code == 200
                    and request.headers.get("hx-request") != "true"
                    and response.headers.get("content-type", "").startswith("text/html")
                    and sid in sessions  # not the page that says it has ended
                ):
                    # Back and reload can't show the answer to a form, so it gets an address.
                    shown = b"".join([part async for part in response.body_iterator])  # type: ignore[attr-defined]
                    response = RedirectResponse(answers.keep(sid, path, shown), status_code=303)
        response.headers["Content-Security-Policy"] = CSP
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Not "no-referrer": with that, browsers send `Origin: null` with a plain form, and the
        # Origin check refused every one (CH-248). Other sites still get no referrer.
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Cache-Control"] = "no-store"
        return response

    def entry_path() -> str:
        """Where to land: Get started until steps 1 to 7 are done, else Today (CH-203)."""
        if open_session is None or key_store is None or banner is not None:
            return "/today"  # no data, or the demo (it has a banner): nothing to set up
        try:
            opened["ok"] = opened["ok"] or check_database()
            if not opened["ok"]:
                return "/today"
            with open_session() as session:
                done = gather_setup(session, key_store, local_running).complete
        except Exception:  # a failed check must never keep Today from opening
            return "/today"
        return "/today" if done else "/get-started"

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request) -> Response:
        return RedirectResponse(entry_path(), status_code=303)

    @app.get("/get-started", response_class=HTMLResponse)
    def get_started(request: Request) -> Response:
        if open_session is None:
            return tab("/today")(request)
        opened["ok"] = opened["ok"] or check_database()
        if not opened["ok"]:
            return tab("/today")(request)
        with open_session() as session:
            view = gather_setup(session, key_store, local_running)
        return templates.TemplateResponse(
            request,
            "get_started.html",
            {
                "tabs": TABS,
                "current": "/profile",
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "title": "Get started",
                "heading": "Get started",
                "setup": view,
            },
        )

    def tab(path: str) -> Callable[[Request], Response]:
        title, empty = PAGES[path]

        def render(request: Request) -> Response:
            opened["ok"] = opened["ok"] or check_database()
            if not opened["ok"]:
                return page(
                    request,
                    503,
                    title=title,
                    heading="Career Hub can't open its data",
                    message=(
                        "The encrypted database could not be opened. Check that the Keychain item "
                        "is there and that the data folder is intact, then reload. If careerhub.db "
                        "is missing, run hub backup list to see the copies you can restore. "
                        "Nothing was changed."
                    ),
                    error=True,
                )
            return page(request, 200, title=title, heading=title, message=empty, empty=True)

        return render

    for path in PAGES:
        if path not in (
            "/today",
            "/browse",
            "/plan",
            "/status",
            "/tracker",
            "/contacts",
            "/interactions",
            "/profile",
        ):
            app.add_api_route(path, tab(path), methods=["GET"], response_class=HTMLResponse)

    @app.get("/today", response_class=HTMLResponse)
    def today(request: Request, section: str | None = None, group: str | None = None) -> Response:
        if open_session is None:
            return tab("/today")(request)
        opened["ok"] = opened["ok"] or check_database()
        if not opened["ok"]:
            return tab("/today")(request)
        chosen = clean_section(section or request.cookies.get(SECTION_COOKIE))
        with open_session() as session:
            data = gather_today(session)
            missed = missed_night(session, utcnow(), load_settings())
        shortlist = data.shortlist
        cards = job_cards(data.jobs)
        by_place = group == "place"
        response = templates.TemplateResponse(
            request,
            "today.html",
            {
                "tabs": TABS,
                "current": "/today",
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "title": "Today",
                "heading": f"Today, {data.local_now or data.now:%a %b %d}",
                "built": f"{data.local_now or data.now:%a %b %d, %H:%M}",
                "last_run": local_stamp(shortlist.last_success, ZoneInfo(load_settings().timezone)),
                "last_error": shortlist.last_error,
                "missed": missed,
                "waiting_for": shortlist.waiting_for,
                "reasons": REASON_LABELS,
                "sections": SECTION_LABELS,
                "section": chosen,
                "jobs": cards,
                "all_handled": data.all_handled,
                "some_stopped": data.some_stopped,
                "by_place": by_place,
                "place_groups": group_by_place([c.entry.location for c in cards])
                if by_place
                else [],
                "explore": list(
                    zip(
                        job_cards([entry for entry, _ in data.explore]),
                        (why for _, why in data.explore),
                        strict=True,
                    )
                ),
                "follow_ups": data.follow_ups,
                "picks_on": load_settings().exploration_picks > 0,
                "more_overdue": data.more_overdue,
                "more_applications": data.more_applications,
                "all_overdue": data.all_overdue,
                "deadlines": data.deadlines,
            },
        )
        if section in SECTIONS:  # remember the choice between visits
            response.set_cookie(SECTION_COOKIE, chosen, samesite="strict", path="/")
        return response

    @app.get("/browse", response_class=HTMLResponse)
    def browse_tab(request: Request) -> Response:
        if open_session is None:
            return tab("/browse")(request)
        opened["ok"] = opened["ok"] or check_database()
        if not opened["ok"]:
            return tab("/browse")(request)
        query = BrowseQuery.clean(dict(request.query_params))
        with open_session() as session:
            view = gather_browse(session, query)
        return templates.TemplateResponse(
            request,
            "browse.html",
            {
                "tabs": TABS,
                "current": "/browse",
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "title": "Browse",
                "heading": "Browse",
                "view": view,
                "sorts": SORTS,
                "modes": MODES,
                "ages": AGES,
                "reacted_options": REACTED,
                "reasons": REASON_LABELS,
                "place_groups": group_by_place([c.entry.location for c in view.cards])
                if view.query.group
                else [],
            },
        )

    def label_page(
        request: Request,
        session: Session,
        skip: int,
        note: str | None = None,
        typed: tuple[int, str] | None = None,
    ) -> Response:
        """Show the next posting to label. `typed` is a refused one's id and its reason."""
        try:
            job, found = next_to_label(session, skip), label_counts()
        except LabelError as error:
            job, found, note = None, {"great": 0, "okay": 0, "no": 0}, str(error)
        return templates.TemplateResponse(
            request, "label.html",
            {
                "tabs": TABS, "current": "/browse",
                "title": ("Problem: " if note else "") + "Label postings",
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "heading": "Label postings", "job": job, "skip": skip, "counts": found,
                "note": note,
                # Not under another posting, if that one was labeled in another tab.
                "reason": typed[1] if typed and job and job.id == typed[0] else "",
            },
        )  # fmt: skip

    def skipped(value: str | None) -> int:
        """Read how many postings the user skipped; anything unexpected is 0."""
        return whole_number(value, 10_000) or 0

    @app.get("/browse/label", response_class=HTMLResponse)
    def label_view(request: Request, skip: str | None = None) -> Response:
        if open_session is None:
            return HTMLResponse("No data.", status_code=404)
        with open_session() as session:
            return label_page(request, session, skipped(skip))

    @app.post("/browse/label")
    async def save_job_label(request: Request) -> Response:
        if open_session is None:
            return HTMLResponse("No data.", status_code=404)
        form = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
        raw, skip = form.get("job", [""])[0], skipped(form.get("skip", [""])[0])
        with open_session() as session:
            number = row_id(raw)
            job = session.get(Job, number) if number is not None else None
            if job is None:
                return label_page(request, session, skip, "That posting is gone.")
            reason = form.get("reason", [""])[0]
            try:
                save_label(job, form.get("label", [""])[0], reason)
            except LabelError as error:
                return label_page(request, session, skip, str(error), (job.id, reason))
        # The posting just labeled leaves the list, so the same number is the next one.
        return RedirectResponse(f"/browse/label{f'?skip={skip}' if skip else ''}", status_code=303)

    @app.get("/plan", response_class=HTMLResponse)
    def plan_tab(request: Request, over: bool = False) -> Response:
        if open_session is None:
            return tab("/plan")(request)
        opened["ok"] = opened["ok"] or check_database()
        if not opened["ok"]:
            return tab("/plan")(request)
        with open_session() as session:
            view = gather_plan(session)
        return templates.TemplateResponse(
            request,
            "plan.html",
            {
                "tabs": TABS,
                "current": "/plan",
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "title": "Plan",
                "heading": "Plan",
                "plan": view,
                "over": over,
            },
        )

    @app.get("/profile", response_class=HTMLResponse)
    def profile_tab(request: Request, saved: str = "") -> Response:
        if open_session is None:
            return tab("/profile")(request)
        opened["ok"] = opened["ok"] or check_database()
        if not opened["ok"]:
            return tab("/profile")(request)
        with open_session() as session:
            view = gather_profile(session)
        return templates.TemplateResponse(
            request,
            "profile.html",
            {
                "tabs": TABS,
                "current": "/profile",
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "title": "Profile",
                "heading": "Profile",
                "profile": view,
                "saved": saved,
            },
        )

    @app.post("/profile/facts/{extraction_id}/{decision}")
    def decide_facts(request: Request, extraction_id: JobId, decision: str) -> Response:
        if open_session is None or decision not in ("accept", "reject"):
            return HTMLResponse("Not found.", status_code=404)
        with open_session() as session:
            try:
                decide(session, extraction_id, decision == "accept")
            except UnknownExtraction:
                pass  # already decided in another tab; the page shows what is left
        return RedirectResponse("/profile", status_code=303)

    @app.post("/profile/interests")
    async def answer_interest(request: Request) -> Response:
        if open_session is None:
            return HTMLResponse("Not found.", status_code=404)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        topic, given = form.get("topic", [""])[0], form.get("answer", [""])[0]
        if given in ("yes", "no"):
            doc = load_profile_doc()
            with open_session() as session:
                interests.answer(session, topic, given == "yes", doc.interests if doc else [])
        return RedirectResponse("/profile#interests-h", status_code=303)

    @app.get("/status", response_class=HTMLResponse)
    def status_tab(request: Request) -> Response:
        if open_session is None:
            return tab("/status")(request)
        opened["ok"] = opened["ok"] or check_database()
        if not opened["ok"]:
            return tab("/status")(request)
        with open_session() as session:
            view = gather_status(session, key_store, local_running=local_running)
        return templates.TemplateResponse(
            request,
            "status.html",
            {
                "tabs": TABS,
                "current": "/status",
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "title": "System status",
                "heading": "System status",
                "status": view,
            },
        )

    add_source_routes(app, open_session)
    add_plan_routes(app, open_session)

    def add_job_page(
        request: Request, form: AddJobForm, problem: str | None, status: int, field: str = ""
    ) -> Response:
        context = {
            "tabs": TABS,
            "current": "/browse",
            "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
            "title": ("Problem: " if problem else "") + "Add a job",
            "heading": "Add a job by link",
            "form": form,
            "problem": problem,
            "field": field,
        }
        return templates.TemplateResponse(request, "add_job.html", context, status_code=status)

    add_job_routes(app, open_session, track_client, add_job_page)

    def form_page(template: str, heading: str) -> Callable[[Request, FormPage], Response]:
        def render(request: Request, form: FormPage) -> Response:
            problem = bool(form.errors or form.problem)
            context = {
                "tabs": TABS,
                "current": "/profile",
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "title": f"{'Problem: ' if problem else 'Not saved yet: ' if form.rescore else ''}"
                f"{heading}",
                "heading": heading,
                "form": form,
                "authorizations": rules_form.AUTHORIZATIONS,
            }
            return templates.TemplateResponse(request, template, context)

        return render

    add_form_routes(
        app, open_session, "you", ABOUT_YOU, open_form, read_typed,
        form_page("profile_form.html", "Edit about you"),
    )  # fmt: skip
    add_form_routes(
        app, open_session, "rules", rules_form.RULES, rules_form.open_form, rules_form.read_typed,
        form_page("rules_form.html", "Edit your rules"),
    )  # fmt: skip

    @app.post("/profile/rubric/start")
    def start_rubric() -> Response:
        """Write the starter rubric, when there is none yet and the user asks for it."""
        write_starter_rubric()
        return RedirectResponse("/profile#rubric-h", status_code=303)

    @app.get("/jobs/{job_id}", response_class=HTMLResponse)
    def job_page(request: Request, job_id: JobId, listed: str = "") -> Response:
        if open_session is None:
            return tab("/today")(request)
        opened["ok"] = opened["ok"] or check_database()
        if not opened["ok"]:
            return tab("/today")(request)
        with open_session() as session:
            detail = gather_job(session, job_id)
        if detail is None:
            return page(
                request,
                404,
                title="No such job",
                heading="No such job",
                message="That job is not in your list. It may have been removed.",
            )
        return templates.TemplateResponse(
            request,
            "job.html",
            {
                "tabs": TABS,
                "current": "/today",
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "title": detail.title,
                "heading": detail.title,
                "listed": listed == "1",  # Add job found this one instead of adding another
                "job": detail,
                "reasons": REASON_LABELS,
            },
        )

    def reaction_page(request: Request, name: str, **context: Any) -> Response:
        """Answer a reaction: a small card fragment for HTMX, or back to Today for a plain form."""
        csrf = sessions.get(request.cookies.get(session_cookie, ""), "")
        if request.headers.get("hx-request") != "true":
            return RedirectResponse("/today", status_code=303)
        return templates.TemplateResponse(request, name, {"csrf": csrf, **context})

    def job_standing(request: Request, session: Session, job_id: int) -> dict[str, str] | None:
        """Return the two lines of a job's own page that a reaction changes, if that page asks."""
        shown = urlsplit(request.headers.get("hx-current-url", "")).path
        job = session.get(Job, job_id) if shown == f"/jobs/{job_id}" else None
        if job is None:
            return None
        return {
            "status": status_of(session, job) or "",
            "reaction": current_reaction(session, job_id) or "",
        }

    @app.post("/jobs/{job_id}/react")
    async def react_to_job(request: Request, job_id: JobId, reason: str | None = None) -> Response:
        if open_session is None:
            return HTMLResponse("No data to react to.", status_code=404)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        reaction = form.get("reaction", [""])[0]
        with open_session() as session:
            try:
                saved = react(session, job_id, reaction, reason)
            except ReactionError as error:
                return reaction_page(request, "note.html", message=str(error))
            feedback_id = saved.id
            tracked = tracker_status(session, job_id)
            stands = job_standing(request, session, job_id)
        expected = {"interested": ("interested", "reached_out"), "applied": ("applied",)}
        differs = tracked is not None and tracked not in expected.get(reaction, ())
        return reaction_page(
            request,
            "reacted.html",
            tracker_says=STATUS_LABELS.get(tracked or "", tracked) if differs else None,
            stands=stands,
            job_id=job_id,
            feedback_id=feedback_id,
            label=REACTION_LABELS.get(reaction, reaction),
            reason_label=dict(REASON_LABELS).get(reason or ""),
            seconds=UNDO_SECONDS,
        )

    @app.post("/jobs/{job_id}/track")
    def track_job_company(request: Request, job_id: JobId) -> Response:
        """Follow this job's company and look for its board. Network only when pressed."""
        if open_session is None:
            return HTMLResponse("Not found.", status_code=404)
        with open_session() as session:
            job = session.get(Job, job_id)
            if job is None:
                return HTMLResponse("Not found.", status_code=404)
            name = job.company.name
            try:
                targets = load_targets()
                before = copy_targets(targets)
                lines = track_company(
                    session,
                    targets,
                    name,
                    None,
                    track_client(),
                    (preferences.alias_keys() if (preferences := load_preferences()) else {}),
                )
                save_changes(before, targets)
            except TargetsError:
                lines = ["Your targets file has a problem, so nothing was changed."]
            except httpx.HTTPError:
                lines = [
                    "The job boards could not be reached. Nothing was changed; try again later."
                ]
        return page(
            request, 200, title="Follow this company", heading=f"Following {name}",
            message=" ".join(lines), back=f"/jobs/{job_id}",
        )  # fmt: skip

    @app.post("/jobs/{job_id}/undo")
    async def undo_reaction(request: Request, job_id: JobId) -> Response:
        if open_session is None:
            return HTMLResponse("No data.", status_code=404)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        given = form.get("feedback_id", [""])[0]
        feedback_id = row_id(given)
        with open_session() as session:
            taken_back = undo(session, job_id, feedback_id)
            reacted = job_id in reacted_job_ids(session)
            tracked = job_id in handled_job_ids(session)
            job = session.get(Job, job_id)
            about = f"{job.title} at {job.company.name}" if job is not None else None
            stands = job_standing(request, session, job_id)
        if not taken_back:
            message = "It is too late to undo that."
        elif reacted:
            message = "Reaction undone. An earlier reaction still keeps this job off Today."
        elif tracked:
            message = "Reaction undone. The job is still in your Tracker, so it stays off Today."
        else:
            message = "Reaction undone. The job can appear on Today again after a reload."
        again = job_id if taken_back and not reacted else None  # so it can be answered anew
        return reaction_page(
            request, "note.html", message=message, again=again, about=about, reasons=REASON_LABELS,
            stands=stands,
        )  # fmt: skip

    def tracker_context(request: Request, **extra: Any) -> dict[str, Any]:
        return {
            "tabs": TABS,
            "current": "/tracker",
            "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
            "status_choices": STATUS_CHOICES,
            **extra,
        }

    def tracker_answer(
        request: Request,
        query: TrackerQuery,
        rows: list[RowView],
        refused: dict[int, tuple[RowView, str, str]] | None = None,
    ) -> Response:
        """Show the Tracker. `refused` holds, by row, what is saved and why the change was not."""
        return templates.TemplateResponse(
            request,
            "tracker.html",
            tracker_context(
                request,
                title="Tracker",
                heading="Tracker",
                query=query,
                rows=rows,
                refused=refused or {},
                groups=group_by_place([r.location for r in rows]) if query.group else [],
                views=VIEW_CHOICES,
                columns=(
                    ("company", "Company"),
                    ("title", "Role"),
                    ("status", "Status"),
                    ("applied", "Applied"),
                    ("follow_up", "Follow-up"),
                ),
            ),
        )

    @app.get("/tracker", response_class=HTMLResponse)
    def tracker_tab(
        request: Request,
        view: str | None = None,
        q: str | None = None,
        status: Annotated[list[str] | None, Query()] = None,
        sort: str | None = None,
        dir: str | None = None,  # noqa: A002  (the URL parameter is called dir)
        group: str | None = None,
    ) -> Response:
        if open_session is None:
            return tab("/tracker")(request)
        opened["ok"] = opened["ok"] or check_database()
        if not opened["ok"]:
            return tab("/tracker")(request)
        query = clean_query(view, q, status or [], sort, dir, group)
        with open_session() as session:
            rows = gather_tracker(session, query, utcnow())
        return tracker_answer(request, query, rows)

    @app.get("/tracker.csv")
    def tracker_csv(
        request: Request,
        view: str | None = None,
        q: str | None = None,
        status: Annotated[list[str] | None, Query()] = None,
        sort: str | None = None,
        direction: Annotated[str | None, Query(alias="dir")] = None,
    ) -> Response:
        if open_session is None:
            return HTMLResponse("No data.", status_code=404)
        query = clean_query(view, q, status or [], sort, direction)
        with open_session() as session:
            text = csv_for(session, query, utcnow())
        return Response(
            "\ufeff" + text,  # Excel reads accents and dashes right only with this mark (CH-323)
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="applications.csv"'},
        )

    @app.post("/applications/{application_id}")
    async def update_application(request: Request, application_id: JobId) -> Response:
        if open_session is None:
            return HTMLResponse("No data.", status_code=404)
        form = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
        error: str | None = None
        field = ""  # the box the error is about
        with open_session() as session:
            application = session.get(Application, application_id)
            # A removed row's number is given to the next one, so a page left open could save its
            # note on another job (CH-350).
            meant = form.get("job_id", [""])[0]
            if application is None or (meant and meant != str(application.job_id)):
                return reaction_page(request, "note.html", message="That application is gone.")
            drop_unchanged(form, ("status", "follow_up", "next_step"))
            try:
                # check every input first, so a bad date cannot leave the status half changed
                due = follow_up_from_text(form["follow_up"][0]) if "follow_up" in form else None
                if "status" in form and form["status"][0] not in dict(STATUS_CHOICES):
                    raise TrackerError(f"Unknown status {form['status'][0]!r}.")
                if "status" in form:
                    change_status(session, application.job_id, form["status"][0])
                if "follow_up" in form:
                    set_follow_up(session, application_id, due)
                if "next_step" in form:
                    set_next_step(session, application_id, form["next_step"][0])
            except TrackerError as problem:
                session.rollback()
                error = str(problem)
            except ValueError:  # a date that is not YYYY-MM-DD
                session.rollback()
                error, field = BAD_DATE, "follow_up"
            rows = gather_tracker(session, TrackerQuery(), utcnow())
            row = next((r for r in rows if r.application_id == application_id), None)
        whole_page = request.headers.get("hx-request") != "true"
        if row is None or (whole_page and not error):
            return RedirectResponse("/tracker", status_code=303)
        saved = row
        if error:  # keep what was typed; only the reason it was refused is new
            typed: dict[str, Any] = {
                key: form[key][0] for key in ("status", "follow_up", "next_step") if key in form
            }
            row = replace(row, **typed)
            if whole_page:  # without JavaScript the reason would be lost (CH-354)
                shown = [row if r.application_id == application_id else r for r in rows]
                refused = {application_id: (saved, error, field)}
                return tracker_answer(request, TrackerQuery(), shown, refused)
        return templates.TemplateResponse(
            request,
            "tracker_row.html",
            tracker_context(request, row=row, saved=saved, error=error, field=field),
        )

    def people_page(
        request: Request, path: str, template: str, session: Session, **extra: Any
    ) -> Response:
        title = PAGES[path][0]
        problem = "Problem: " if extra.get("note") else ""
        return templates.TemplateResponse(
            request,
            template,
            {
                "tabs": TABS,
                "current": path,
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "title": f"{problem}{title}",
                "heading": title,
                "note": None,
                **extra,
            },
        )

    def contacts_page(
        request: Request, session: Session, text: str = "", note: str | None = None,
        person_id: int | None = None, typed: dict[str, Any] | None = None, field: str = "",
    ) -> Response:  # fmt: skip
        """Show the contacts. With `person_id`, `note` says why `field` in that row was refused."""
        contacts = gather_contacts(session, text)
        saved = {c.id: c for c in contacts}
        if typed:  # a refused edit: show what was typed, not what is saved
            contacts = [replace(c, **typed) if c.id == person_id else c for c in contacts]
        return people_page(
            request, "/contacts", "contacts.html", session,
            contacts=contacts, saved=saved, total=count_contacts(session, text), text=text,
            # HTMX swaps the row alone, and the top of the page may be out of sight (CH-334).
            note=note if person_id is None or request.headers.get("hx-request") != "true" else None,
            refused=person_id, why=note, field=field,
        )  # fmt: skip

    def interactions_page(
        request: Request, session: Session, person_id: int | None = None, note: str | None = None,
        typed: dict[str, str] | None = None, field: str = "",
    ) -> Response:  # fmt: skip
        shown = gather_interactions(session, utcnow())
        return people_page(
            request, "/interactions", "interactions.html", session,
            interactions=shown, people=people_choices(session),
            older=older_interactions(session, len(shown)),
            channels=CHANNELS, person_id=person_id, note=note, typed=typed or {}, field=field,
        )  # fmt: skip

    @app.get("/contacts", response_class=HTMLResponse)
    def contacts_tab(request: Request, q: str | None = None) -> Response:
        if open_session is None or not (opened["ok"] or check_database()):
            return tab("/contacts")(request)
        opened["ok"] = True
        with open_session() as session:
            return contacts_page(request, session, (q or "")[:100])

    @app.post("/people/{person_id}")
    async def edit_person(request: Request, person_id: JobId) -> Response:
        if open_session is None:
            return HTMLResponse("No data.", status_code=404)
        form = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
        text = form.get("q", [""])[0][:100]
        drop_unchanged(form, ("how_known", "email", "phone"))
        fields = {"how_known": "own_words", "email": "email", "phone": "phone"}
        typed: dict[str, Any] = {fields[key]: form[key][0] for key in fields if key in form}
        with open_session() as session:
            try:
                if (
                    "email" in form or "phone" in form
                ):  # checked first; nothing is saved until both pass
                    set_contact_details(
                        session, person_id,
                        form["email"][0] if "email" in form else None,
                        form["phone"][0] if "phone" in form else None,
                        commit=False,
                    )  # fmt: skip
                if "how_known" in form:
                    set_own_words(session, person_id, form["how_known"][0], commit=False)
                session.commit()
            except UnknownPerson:
                return contacts_page(request, session, text, "That person is gone.")
            except InteractionError as problem:
                session.rollback()
                return contacts_page(
                    request, session, text, str(problem), person_id, typed, problem.field
                )
        query = f"?{urlencode({'q': text})}" if text else ""
        return RedirectResponse(f"/contacts{query}", status_code=303)

    @app.get("/interactions", response_class=HTMLResponse)
    def interactions_tab(request: Request, person: int | None = None) -> Response:
        if open_session is None or not (opened["ok"] or check_database()):
            return tab("/interactions")(request)
        opened["ok"] = True
        with open_session() as session:
            return interactions_page(request, session, person)

    @app.post("/interactions")
    async def add_interaction(request: Request) -> Response:
        if open_session is None:
            return HTMLResponse("No data.", status_code=404)
        form = parse_qs((await request.body()).decode("utf-8", "replace"), keep_blank_values=True)
        raw = form.get("person", [""])[0]
        person_id = row_id(raw)
        typed = {key: form.get(key, [""])[0] for key in ("channel", "summary", "follow_up")}
        with open_session() as session:
            try:
                if person_id is None:
                    raise InteractionError("Choose who you contacted.", "person")
                due = follow_up_from_text(form.get("follow_up", [""])[0])
                log_interaction(
                    session, person_id, form.get("channel", ["other"])[0],
                    form.get("summary", [""])[0], follow_up_due=due,
                )  # fmt: skip
            except UnknownPerson:
                return interactions_page(request, session, note="That person is gone.", typed=typed)
            except InteractionError as problem:
                session.rollback()
                return interactions_page(
                    request, session, person_id, str(problem), typed, problem.field
                )
            except ValueError:  # a date that is not YYYY-MM-DD
                session.rollback()
                return interactions_page(
                    request,
                    session,
                    person_id,
                    BAD_DATE,
                    typed,
                    "follow_up",
                )
        return RedirectResponse("/interactions", status_code=303)

    @app.post("/interactions/{interaction_id}/done")
    async def finish_follow_up(request: Request, interaction_id: JobId) -> Response:
        if open_session is None:
            return HTMLResponse("No data.", status_code=404)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        with open_session() as session:
            try:
                set_follow_up_done(session, interaction_id, form.get("done", ["1"])[0] != "0")
            except InteractionError as problem:
                session.rollback()
                return interactions_page(request, session, note=str(problem))
        return RedirectResponse("/interactions", status_code=303)

    def conversation_page(
        request: Request, session: Session, job_id: int | None, note: str | None = None,
        question: str = "", done: str | None = None,
    ) -> Response:  # fmt: skip
        job = session.get(Job, job_id) if job_id is not None else None
        return templates.TemplateResponse(
            request,
            "conversation.html",
            {
                "tabs": TABS,
                "current": "/today",
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "title": "Ask a question",
                "heading": "Ask a question",
                "messages": recent_messages(session, job_id),
                "job": job,
                "job_id": job.id if job is not None else None,
                "note": note,
                "done": DECIDED.get(done or ""),
                "question": question,  # one that could not be answered stays in the box
                "ready": open_router is not None,
                "proposals": pending_proposals(session),
                "declined": declined_proposals(session),
                "checkable": accepted_rubric_changes(session) if open_eval is not None else [],
            },
        )

    @app.get("/conversation", response_class=HTMLResponse)
    def conversation(request: Request, job: str = "", done: str | None = None) -> Response:
        if open_session is None:
            return tab("/today")(request)
        opened["ok"] = opened["ok"] or check_database()
        if not opened["ok"]:
            return tab("/today")(request)
        with open_session() as session:
            return conversation_page(request, session, row_id(job), done=done)

    @app.post("/conversation")
    async def ask_question(request: Request) -> Response:
        if open_session is None:
            return HTMLResponse("No data.", status_code=404)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        question = form.get("question", [""])[0]
        raw_job = form.get("job", [""])[0]
        job_id = row_id(raw_job)
        # In a thread: a model can take a minute, and the other pages must keep answering (CH-287).
        return await run_in_threadpool(answer_question, request, open_session, question, job_id)

    def answer_question(
        request: Request,
        open_session: Callable[[], AbstractContextManager[Session]],
        question: str,
        job_id: int | None,
    ) -> Response:
        # One at a time: the second of two clicks then finds the first one's answer in the cache.
        with _ASKING, open_session() as session:
            if open_router is None:
                return conversation_page(
                    request, session, job_id, "No model is set up yet.", question
                )
            try:
                router, routes = open_router()
            except NoRoute:
                return conversation_page(
                    request,
                    session,
                    job_id,
                    "No model is set up for questions yet. Run `hub models add` in the terminal.",
                    question,
                )
            doc = load_profile_doc()
            if doc is None or not doc.has_real_name:
                return conversation_page(request, session, job_id, NO_NAME, question)
            name, aliases = doc.name, doc.aliases
            context = build_context(session, load_rubric(), name, aliases, job_id)
            answer = ask(session, router, routes, question, context, name, aliases, job_id)
            if answer.ok:
                return RedirectResponse(
                    "/conversation" + (f"?job={job_id}" if job_id else ""), status_code=303
                )
            return conversation_page(request, session, job_id, answer.text, question)

    def effect_page(
        request: Request, session: Session, proposal_id: int, report: EffectReport | None = None,
        problem: str | None = None,
    ) -> Response:  # fmt: skip
        proposal = session.get(Proposal, proposal_id)
        if proposal is None or proposal.kind != RUBRIC_KIND or proposal.status != "accepted":
            return HTMLResponse("Not found.", status_code=404)
        labels, why = None, None
        try:
            labels = load_labels()
        except EvalError as error:
            why = str(error)
        if labels is None and why is None:
            why = (
                "There are no labeled postings yet. Label about 30 postings great, okay, or no "
                "in evals/ranking.yaml inside your Career Hub data folder (the format is in "
                "evals/README.md) and come back."
            )
        elif labels is not None and len(labels) < MEANINGFUL_LABELS:
            why = (
                f"Only {len(labels)} labeled postings: about {MEANINGFUL_LABELS} "
                "make this meaningful."
            )
        old = rubric_before(proposal)
        return templates.TemplateResponse(
            request,
            "effect.html",
            {
                "tabs": TABS,
                "current": "/today",
                "csrf": sessions.get(request.cookies.get(session_cookie, ""), ""),
                "title": "Check the effect",
                "heading": "Check the effect of a rubric change",
                "proposal": proposal,
                "count": len(labels or []),
                "calls": estimate_calls(len(labels or [])),
                "can_run": bool(labels) and old is not None and open_eval is not None,
                "old_missing": old is None,
                "warning": why,
                "report": report,
                "rows": report.rows() if report else [],
                "problem": problem,
            },
        )

    @app.get("/proposals/{proposal_id}/effect", response_class=HTMLResponse)
    def effect_form(request: Request, proposal_id: JobId) -> Response:
        if open_session is None:
            return HTMLResponse("Not found.", status_code=404)
        with open_session() as session:
            return effect_page(request, session, proposal_id)

    @app.post("/proposals/{proposal_id}/effect")
    def run_effect(request: Request, proposal_id: JobId) -> Response:
        """Run the ranking eval twice. Spends model calls, so only this button starts it."""
        if open_session is None:
            return HTMLResponse("Not found.", status_code=404)
        with _CHECKING, open_session() as session:
            proposal = session.get(Proposal, proposal_id)
            if proposal is None or proposal.kind != RUBRIC_KIND or proposal.status != "accepted":
                return HTMLResponse("Not found.", status_code=404)
            old = rubric_before(proposal)
            new = rubric_after(proposal, old) if old is not None else None
            doc, preferences = load_profile_doc(), load_preferences()
            try:
                labels = load_labels()
            except EvalError as error:  # the page shows the same message on a plain load
                return effect_page(request, session, proposal_id, problem=str(error))
            if open_eval is None or not labels or old is None or new is None or doc is None:
                return effect_page(request, session, proposal_id)
            if not doc.has_real_name:
                return effect_page(request, session, proposal_id, problem=NO_NAME)
            try:
                router, extract_routes, score_routes = open_eval()
                report = check_effect(
                    session, router, labels, with_confirmed(session, doc), old, new,
                    preferences.hard_constraints if preferences else HardConstraints(),
                    extract_routes, score_routes, preferences, accepted_facts(session),
                )  # fmt: skip
            except (NoRoute, EvalError) as error:
                return effect_page(request, session, proposal_id, problem=str(error))
            except BudgetExceeded:
                return effect_page(
                    request, session, proposal_id,
                    problem="This month's model budget is used up, so the check was not run.",
                )  # fmt: skip
            except (ProviderError, PrivacyViolation):
                return effect_page(
                    request, session, proposal_id,
                    problem="A model could not be reached or is not allowed to see this, so the "
                    "check was not run. Nothing was changed.",
                )  # fmt: skip
            return effect_page(request, session, proposal_id, report=report)

    @app.post("/proposals/{proposal_id}/{decision}")
    async def decide_proposal(request: Request, proposal_id: JobId, decision: str) -> Response:
        if open_session is None or decision not in ("accept", "reject", "reopen"):
            return HTMLResponse("Not found.", status_code=404)
        form = parse_qs((await request.body()).decode("utf-8", "replace"))
        about = row_id(form.get("job", [""])[0])
        with open_session() as session:
            try:
                if decision == "accept":
                    accept_proposal(session, proposal_id, seen=form.get("seen", [None])[0])
                elif decision == "reject":
                    reject_proposal(session, proposal_id)
                else:
                    reopen_proposal(session, proposal_id)
            except ProposalError as problem:
                return conversation_page(request, session, about, str(problem))
        job = f"&job={about}" if about is not None else ""  # the talk about one job goes on
        return RedirectResponse(f"/conversation?done={decision}{job}#prop-h", status_code=303)

    @app.post("/session/end")
    def end_session(request: Request) -> Response:
        sessions.pop(request.cookies.get(session_cookie, ""), None)
        answers.forget(request.cookies.get(session_cookie, ""))
        response = page(
            request,
            200,
            title="Session ended",
            heading="Session ended",
            message="Open the link `hub web` printed to start again.",
            plain=True,
        )
        response.delete_cookie(session_cookie)
        return response

    @app.exception_handler(HTTPException)
    @app.exception_handler(RequestValidationError)
    def no_such_page(request: Request, error: Exception) -> Response:
        """Show a page, not `{"detail": ...}`, for an address that is none or only takes a form."""
        status = error.status_code if isinstance(error, HTTPException) else 422
        return page(
            request,
            status,
            title="No such page",
            heading="No such page",
            message="There is nothing at this address. Choose a tab above to go on.",
        )

    @app.exception_handler(DataMissingError)
    def data_missing(request: Request, error: Exception) -> Response:
        """Say that the database went missing while the app was running, and what to do."""
        return page(
            request,
            503,
            title="Career Hub can't open its data",
            heading="Career Hub can't open its data",
            message=str(error),
            error=True,
        )

    @app.exception_handler(DatabaseError)
    def database_problem(request: Request, error: Exception) -> Response:
        """Say that the disk is full or the database damaged; any other error is a fault of ours."""
        problem = storage_problem(error)
        if problem is None:
            raise error
        return data_missing(request, problem)

    @app.exception_handler(SettingsError)
    @app.exception_handler(ProfileFileError)
    def settings_problem(request: Request, error: Exception) -> Response:
        """Show a designed error page, not a stack trace, for a broken settings or profile file."""
        return page(
            request,
            503,
            title="A settings file has a problem",
            heading="A settings file has a problem",
            message=(
                "Career Hub could not read settings.json, preferences.yaml, profile.md, or "
                "rubric.yaml. "
                "Run `hub profile show` in the terminal to see which line to fix, then reload. "
                "Nothing was changed."
            ),
            error=True,
        )

    return app


def drop_unchanged(form: dict[str, list[str]], names: Iterable[str]) -> None:
    """Remove from `form` the fields the user didn't edit.

    A table row posts every field it shows, and its page may have been open for hours. Each field
    comes with a hidden "was_" copy of what the page showed: when they are equal the user left it
    alone, so what is saved now, perhaps from another tab, must stay (CH-287).
    """
    for name in names:
        shown = form.pop(f"was_{name}", None)
        if shown is not None and form.get(name) == shown:
            del form[name]


def _when(moment: datetime | None) -> str | None:
    """Format a time for the page, or None."""
    return f"{moment:%a %b %d, %H:%M}" if moment else None


def _start_session(request: Request, token: str, sessions: dict[str, str], cookie: str) -> Response:
    """Check the one-time-per-start token; set the session cookie and go to Today."""
    given = request.query_params.get("t", "")
    if not hmac.compare_digest(given.encode(), token.encode()):
        return HTMLResponse(
            "That link is not valid for this run of Career Hub. "
            "Use the newest link in your terminal.",
            status_code=403,
        )
    response = RedirectResponse("/today", status_code=303)
    if request.cookies.get(cookie, "") in sessions:
        return response  # a second tab: a new session would refuse every change in the first one
    sid = secrets.token_urlsafe(32)
    sessions[sid] = secrets.token_urlsafe(32)
    response.set_cookie(cookie, sid, httponly=True, samesite="strict", path="/")
    return response


async def _request_is_safe(request: Request, host: str, csrf: str) -> bool:
    """Check Origin and the CSRF token of a request that changes something."""
    origin = request.headers.get("origin")
    if origin is not None and urlsplit(origin).netloc != host:
        return False
    if origin is None and request.headers.get("sec-fetch-site", "same-origin") not in (
        "same-origin",
        "none",
    ):
        return False
    given = request.headers.get("x-csrf-token", "")
    if not given and request.headers.get("content-type", "").startswith(
        "application/x-www-form-urlencoded"
    ):
        body = await request.body()
        if len(body) <= MAX_FORM_BYTES:
            given = parse_qs(body.decode("utf-8", "replace")).get("csrf", [""])[0]
    return bool(given) and hmac.compare_digest(given.encode(), csrf.encode())


__all__ = ["StorageError", "create_app", "database_opens"]
