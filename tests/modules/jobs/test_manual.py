"""Tests for `hub add-job` (CH-96). No test makes a network call; LinkedIn is never requested."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.cli import _add_job, main
from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Job, Source
from careerhub.core.secrets import InMemoryKeyStore, new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import NormalizedJob, approve_source, propose_source, store_jobs
from careerhub.modules.jobs.manual import (
    ManualJobError,
    PostingRef,
    add_job,
    classify,
    guess_from_link,
    is_never_requested,
    with_scheme,
)
from careerhub.web.add_job import AddJobForm, add_from_form

LINKEDIN = (
    "https://www.linkedin.com/jobs/view/machine-learning-engineer-at-acme-robotics-3912345678"
)
HANDSHAKE = "https://app.joinhandshake.com/stu/jobs/1234567"
GH_URL = "https://boards.greenhouse.io/acme/jobs/101"
LEVER_URL = "https://jobs.lever.co/acme/11111111-aaaa-bbbb-cccc-000000000001"
ASHBY_URL = "https://jobs.ashbyhq.com/acme/aaaaaaaa-0000-0000-0000-000000000001"


def client(routes: dict[str, Any], seen: list[httpx.Request]) -> httpx.Client:
    """Answer by URL path; any request to an unlisted address fails the test."""

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert not is_never_requested(str(request.url)), "requested a forbidden site"
        key = request.url.host + request.url.path
        if key not in routes:
            return httpx.Response(404, content="echo")
        return httpx.Response(200, content=json.dumps(routes[key]))

    return httpx.Client(transport=httpx.MockTransport(handle))


@pytest.fixture
def session(tmp_path: Path) -> Session:
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (GH_URL, PostingRef("greenhouse", "acme", "101")),
        (
            "https://job-boards.greenhouse.io/acme/jobs/101?gh_src=x",
            PostingRef("greenhouse", "acme", "101"),
        ),
        (LEVER_URL, PostingRef("lever", "acme", "11111111-aaaa-bbbb-cccc-000000000001")),
        (ASHBY_URL, PostingRef("ashby", "acme", "aaaaaaaa-0000-0000-0000-000000000001")),
    ],
)
def test_ats_posting_addresses_are_recognized(url: str, expected: PostingRef) -> None:
    assert classify(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        LINKEDIN,
        HANDSHAKE,
        "https://example.com/job/1",
        "ftp://boards.greenhouse.io/a/jobs/1",
        "https://boards.greenhouse.io/../x/jobs/1",
        "https://jobs.lever.co/a b/c",
        "https://jobs.lever.co/only-one-part",
        "https://boards.greenhouse.io/acme/about/1",
        "",
        "not a url",
    ],
)
def test_other_addresses_are_not_posting_references(url: str) -> None:
    assert classify(url) is None


def test_linkedin_and_handshake_are_on_the_never_request_list() -> None:
    assert is_never_requested(LINKEDIN) and is_never_requested(HANDSHAKE)
    assert not is_never_requested(GH_URL) and not is_never_requested("https://notlinkedin.com/x")


def test_title_and_company_are_read_from_the_links_own_text_only() -> None:
    assert guess_from_link(LINKEDIN) == ("Machine Learning Engineer", "Acme Robotics")
    assert guess_from_link("https://example.com/careers") is None


def test_a_greenhouse_address_is_fetched_through_the_public_api(session: Session) -> None:
    seen: list[httpx.Request] = []
    record = {
        "id": 101,
        "title": "Engineer",
        "absolute_url": GH_URL,
        "content": "&lt;p&gt;Build&lt;/p&gt;",
        "location": {"name": "Boston, MA"},
    }
    http = client({"boards-api.greenhouse.io/v1/boards/acme/jobs/101": record}, seen)
    result = add_job(session, GH_URL, client=http)
    assert result.how == "fetched from greenhouse" and result.job.title == "Engineer"
    assert result.job.company.name == "Acme" and result.job.raw_text == "Build"
    assert [str(r.url) for r in seen] == [
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs/101"
    ]
    assert session.get(Source, result.job.source_id).kind == "manual"  # type: ignore[union-attr]


def test_a_lever_address_is_fetched_with_the_company_the_user_gives(session: Session) -> None:
    posting = {
        "id": "11111111-aaaa-bbbb-cccc-000000000001",
        "text": "Analyst",
        "hostedUrl": LEVER_URL,
        "categories": {"location": "Remote"},
        "descriptionPlain": "Analyze.",
    }
    seen: list[httpx.Request] = []
    http = client(
        {"api.lever.co/v0/postings/acme/11111111-aaaa-bbbb-cccc-000000000001": posting}, seen
    )
    result = add_job(session, LEVER_URL, company="Acme Robotics", client=http)
    assert result.job.company.name == "Acme Robotics" and result.job.location == "Remote"


def test_an_ashby_address_is_found_in_the_boards_listing_or_reported_missing(
    session: Session,
) -> None:
    board = {
        "jobs": [
            {
                "id": "aaaaaaaa-0000-0000-0000-000000000001",
                "title": "Dev",
                "jobUrl": ASHBY_URL,
                "descriptionPlain": "Code.",
            }
        ]
    }
    http = client({"api.ashbyhq.com/posting-api/job-board/acme": board}, [])
    assert add_job(session, ASHBY_URL, client=http).job.title == "Dev"
    gone = client({"api.ashbyhq.com/posting-api/job-board/acme": {"jobs": []}}, [])
    with pytest.raises(ManualJobError, match="not found"):
        add_job(session, ASHBY_URL.replace("0001", "0009"), client=gone)


def test_a_failed_fetch_is_a_clear_error_with_no_page_content(session: Session) -> None:
    with pytest.raises(ManualJobError) as raised:
        add_job(session, GH_URL, client=client({}, []))
    assert "404" in str(raised.value) and "echo" not in str(raised.value)


@pytest.mark.parametrize("url", [LINKEDIN, HANDSHAKE])
def test_linkedin_and_handshake_pages_are_never_requested(session: Session, url: str) -> None:
    seen: list[httpx.Request] = []
    result = add_job(session, url, "Acme", "ML Engineer", "Pasted description.", client({}, seen))
    assert result.how == "stored from the text you pasted" and seen == []
    assert result.job.url == url and result.job.raw_text == "Pasted description."
    assert session.get(Source, result.job.source_id).kind == "manual"  # type: ignore[union-attr]


def test_a_job_already_in_the_list_is_found_instead_of_duplicated(session: Session) -> None:
    board = approve_source(
        session, propose_source(session, "greenhouse", "Acme", "u", {"board": "acme"}).id
    )
    store_jobs(
        session, board, [NormalizedJob("Acme", "g1", "ML Engineer", "https://g/1", "Boston")]
    )
    seen: list[httpx.Request] = []
    result = add_job(session, LINKEDIN, "ACME", "ml  engineer", None, client({}, seen))
    assert "already in your list" in result.how and seen == []
    assert len(session.scalars(select(Job)).all()) == 1


def test_the_companys_own_board_is_searched_when_a_source_for_it_is_approved(
    session: Session,
) -> None:
    board = approve_source(
        session,
        propose_source(
            session, "greenhouse", "Acme", "https://boards.greenhouse.io/acme", {"board": "acme"}
        ).id,
    )
    listing = {
        "jobs": [{"id": 5, "title": "ML Engineer", "absolute_url": "https://g/5", "content": ""}]
    }
    seen: list[httpx.Request] = []
    http = client({"boards-api.greenhouse.io/v1/boards/acme/jobs": listing}, seen)
    result = add_job(session, LINKEDIN, "Acme", "ML Engineer", None, http)
    assert result.job.source_id == board.id and "company's own board" in result.how
    assert all(r.url.host == "boards-api.greenhouse.io" for r in seen)


def test_missing_details_are_named_in_the_error(session: Session) -> None:
    with pytest.raises(ManualJobError, match="company, title, description text"):
        add_job(session, "https://example.com/careers/1")
    with pytest.raises(ManualJobError, match="description text"):
        add_job(session, "https://example.com/careers/1", "Acme", "Engineer")


def test_manual_jobs_are_never_closed_by_adding_another(session: Session) -> None:
    add_job(session, "https://example.com/1", "Acme", "Engineer", "Text one")
    add_job(session, "https://example.com/2", "Acme", "Analyst", "Text two")
    assert {j.status for j in session.scalars(select(Job))} == {"new"}


def test_adding_the_same_link_twice_makes_one_job(session: Session) -> None:
    add_job(session, "https://example.com/1", "Acme", "Engineer", "Text")
    again = add_job(session, "https://example.com/1", "Acme", "Engineer", "Text, edited")
    assert "already in your list" in again.how
    assert len(session.scalars(select(Job)).all()) == 1


def test_the_command_reads_the_description_from_stdin_or_a_file_and_asks_for_nothing_else(
    session: Session, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    piped = io.StringIO("Description from stdin.")
    options = ["--company", "Acme", "--title", "ML Engineer"]
    assert _add_job(session, "https://example.com/j/1", options, client({}, []), stdin=piped) == 0
    assert "Added #1" in capsys.readouterr().out
    file = tmp_path / "d.txt"
    file.write_text("Description from a file.", encoding="utf-8")
    flags = ["--company", "Globex", "--title", "Analyst", "--text-file", str(file)]
    assert (
        _add_job(session, "https://example.com/j/2", flags, client({}, []), stdin=io.StringIO())
        == 0
    )
    texts = {j.title: j.raw_text for j in session.scalars(select(Job))}
    assert texts == {
        "ML Engineer": "Description from stdin.",
        "Analyst": "Description from a file.",
    }


def test_the_command_uses_the_links_own_text_for_company_and_title(session: Session) -> None:
    stdin = io.StringIO("Pasted.")
    assert _add_job(session, LINKEDIN, [], client({}, []), stdin=stdin) == 0
    job = session.scalars(select(Job)).one()
    assert (job.title, job.company.name) == ("Machine Learning Engineer", "Acme Robotics")


def test_the_command_reports_what_is_missing_and_bad_options(
    session: Session, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _add_job(session, "https://example.com/j", [], None, stdin=io.StringIO()) == 1
    assert "company" in capsys.readouterr().out
    assert (
        _add_job(session, "https://example.com/j", ["--bogus", "x"], None, stdin=io.StringIO()) == 2
    )
    missing = ["--company", "A", "--title", "T", "--text-file", "/nonexistent/file.txt"]
    assert _add_job(session, "https://example.com/j", missing, None, stdin=io.StringIO()) == 1


@pytest.mark.parametrize(
    "url",
    [
        "http://[linkedin.com]/",
        "https://LinkedIn.com./jobs/1",
        "linkedin.com/jobs/view/1",
        "https://joinhandshake.com./x",
        "www.linkedin.com:443/jobs",
        "https://www.linkedin\u3002com/jobs/view/1",
        "https://lnkd.in/abc",
    ],
)
def test_odd_spellings_of_the_never_request_sites_are_still_never_requested(url: str) -> None:
    assert is_never_requested(url) and classify(url) is None


def test_a_malformed_link_does_not_crash_the_command(session: Session) -> None:
    assert classify("http://[bad") is None
    with pytest.raises(ManualJobError):
        add_job(session, "http://[bad")


def test_a_closed_ats_posting_can_still_be_added_from_pasted_text(session: Session) -> None:
    http = client({}, [])  # the board answers 404
    with pytest.raises(ManualJobError):
        add_job(session, GH_URL, client=http)
    result = add_job(session, GH_URL, "Acme", "Engineer", "Pasted text.", http)
    assert result.how == "stored from the text you pasted" and result.job.url == GH_URL


def test_a_link_pasted_under_an_old_company_name_finds_the_job_under_the_new_name(
    session: Session,
) -> None:
    """CH-130: aliases apply to pasted links too."""
    aliases = {"old name": "name now"}
    board = approve_source(
        session, propose_source(session, "greenhouse", "Name Now", "u", {"board": "namenow"}).id
    )
    store_jobs(
        session,
        board,
        [NormalizedJob("Name Now", "g1", "ML Engineer", "https://g/1", "Boston")],
        aliases=aliases,
    )
    seen: list[httpx.Request] = []
    result = add_job(
        session, LINKEDIN, "Old Name", "ML Engineer", None, client({}, seen), aliases=aliases
    )
    assert "already in your list" in result.how and seen == []
    assert len(session.scalars(select(Job)).all()) == 1


def test_a_pasted_job_is_stored_under_the_aliased_company(session: Session) -> None:
    aliases = {"old name": "name now"}
    first = add_job(session, LINKEDIN, "Name Now", "Dev", "text", client({}, []), aliases=aliases)
    second = add_job(
        session, HANDSHAKE, "Old Name", "Tester", "text", client({}, []), aliases=aliases
    )
    assert first.job.company_id == second.job.company_id


def test_the_company_board_refresh_keeps_the_aliases(session: Session) -> None:
    aliases = {"old name": "name now"}
    approve_source(
        session,
        propose_source(
            session, "greenhouse", "Name Now", "https://boards.greenhouse.io/nn", {"board": "nn"}
        ).id,
    )
    listing = {
        "jobs": [{"id": 5, "title": "ML Engineer", "absolute_url": "https://g/5", "content": ""}]
    }
    http = client({"boards-api.greenhouse.io/v1/boards/nn/jobs": listing}, [])
    add_job(session, LINKEDIN, "Old Name", "ML Engineer", None, http, aliases=aliases)
    # the board's company is "Name Now"; the job must sit on that one company
    names = {c.name_key for c in session.scalars(select(Company))}
    assert names == {"name now"}


def test_a_manual_job_can_be_closed_and_reopened_but_never_a_feed_job(session: Session) -> None:
    """CH-135: only jobs added by link are closed by hand; nothing is deleted."""
    from careerhub.modules.jobs.manual import set_manual_job_closed

    manual = add_job(session, LINKEDIN, "Acme", "Dev", "text", client({}, [])).job
    board = approve_source(
        session, propose_source(session, "greenhouse", "Acme", "u", {"board": "acme"}).id
    )
    store_jobs(session, board, [NormalizedJob("Acme", "g1", "Other", "https://g/1", "Boston")])
    feed_job = session.scalars(select(Job).where(Job.external_id == "g1")).one()

    set_manual_job_closed(session, manual.id, True)
    assert session.get(Job, manual.id).status == "closed"  # type: ignore[union-attr]
    set_manual_job_closed(session, manual.id, False)
    assert session.get(Job, manual.id).status == "new"  # type: ignore[union-attr]
    with pytest.raises(ManualJobError, match="added by link"):
        set_manual_job_closed(session, feed_job.id, True)
    with pytest.raises(ManualJobError, match="No job"):
        set_manual_job_closed(session, 999, True)
    assert len(session.scalars(select(Job)).all()) == 2  # nothing deleted


def test_hub_jobs_close_asks_first(session: Session, capsys: pytest.CaptureFixture[str]) -> None:
    from careerhub.cli import _jobs_close

    job = add_job(session, LINKEDIN, "Acme", "Dev", "text", client({}, [])).job
    assert _jobs_close(session, True, job.id, ask=lambda prompt: "n") == 1
    assert session.get(Job, job.id).status == "new"  # type: ignore[union-attr]
    assert _jobs_close(session, True, job.id, ask=lambda prompt: "y") == 0
    assert session.get(Job, job.id).status == "closed"  # type: ignore[union-attr]
    assert _jobs_close(session, False, job.id, ask=lambda prompt: "yes") == 0
    assert _jobs_close(session, True, 999, ask=lambda prompt: "y") == 1
    assert "No job numbered 999" in capsys.readouterr().out


def test_one_link_is_one_job(session: Session) -> None:
    """The same link under another title made a second job."""
    first = add_job(session, LINKEDIN, "Acme", "Engineer", "Text").job
    alone = add_job(session, LINKEDIN)
    assert alone.job.id == first.id and alone.listed
    with pytest.raises(ManualJobError, match='already in your list, as "Engineer" at Acme'):
        add_job(session, LINKEDIN, "Acme", "Engineer v2", "Other text")
    assert first.raw_text == "Text" and session.scalars(select(Job)).all() == [first]


@pytest.mark.parametrize("text", ["not a link", "acme", "https://", "ftp://a.b", "https://a b.com"])
def test_text_that_is_not_a_link_is_refused(text: str) -> None:
    with pytest.raises(ManualJobError, match="not a web address"):
        with_scheme(text)


@pytest.mark.parametrize(
    "link", ["example.com/jobs/1", "https://jobs.exämple.de/1", "http://a.b:80/"]
)
def test_real_links_are_accepted(link: str) -> None:
    assert with_scheme(link).endswith(link)


def test_no_answer_to_a_question_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Ctrl-D at the question printed a traceback."""
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))

    def no_terminal(prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr("builtins.input", no_terminal)
    assert main(["jobs", "close", "1"], InMemoryKeyStore()) == 1
    assert "nothing was changed" in capsys.readouterr().out


def test_a_board_posting_already_listed_is_found_without_a_request(session: Session) -> None:
    """The company was guessed from the board's name, so a listed job was added a second time."""
    ref = classify(GH_URL)
    assert ref is not None
    config = {"board": ref.board}
    board = approve_source(
        session, propose_source(session, "greenhouse", "Acme Robotics Inc", "u", config).id
    )
    store_jobs(session, board, [NormalizedJob("Acme Robotics Inc", ref.posting_id, "Dev", GH_URL)])
    seen: list[httpx.Request] = []
    result = add_job(session, GH_URL, client=client({}, seen))
    assert result.listed and seen == [] and session.query(Job).count() == 1


def test_a_board_posting_added_twice_says_so(session: Session) -> None:
    ref = classify(GH_URL)
    assert ref is not None
    record = {"id": ref.posting_id, "title": "Dev", "absolute_url": "https://e.x/1", "content": ""}
    path = f"boards-api.greenhouse.io/v1/boards/{ref.board}/jobs/{ref.posting_id}"
    http = client({path: record}, [])
    first = add_job(session, GH_URL, client=http)
    again = add_job(session, GH_URL, client=http)
    assert (first.listed, again.listed, again.job.id) == (False, True, first.job.id)


def test_a_saved_link_is_found_even_when_its_text_names_another_title(
    session: Session, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any
) -> None:
    """A title guessed from the link counted as typed, so the saved link was refused."""
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    job = add_job(session, LINKEDIN, "Acme", "ML Engineer", "Text").job
    form = AddJobForm(url=LINKEDIN)
    assert add_from_form(session, form, client({}, [])) == (job.id, True)
    assert _add_job(session, LINKEDIN, [], client({}, []), stdin=io.StringIO()) == 0
    assert "Nothing added" in capsys.readouterr().out
