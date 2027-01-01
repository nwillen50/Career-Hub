"""The right board, the right job for a link, and offices outside the text (CH-368). Made up."""
# ruff: noqa: E501

from __future__ import annotations

import html
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import ashby, careers_page, greenhouse
from careerhub.modules.jobs.extract import JobFields, build_request
from careerhub.modules.jobs.filters import apply_filters, prefilter
from careerhub.modules.jobs.find_boards import find_boards, probe
from careerhub.modules.jobs.ingest import FetchError
from careerhub.modules.jobs.manual import ManualJobError, add_job
from careerhub.modules.jobs.store import store_jobs
from careerhub.modules.jobs.targets import Target
from careerhub.profile.models import HardConstraints

NOW = datetime(2027, 1, 4, 7, tzinfo=UTC)
UUID = "3f1c9a52-7c1e-4d0b-9a61-5b2f0c7d1e11"


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def web(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def offline() -> httpx.Client:
    return web(lambda request: httpx.Response(404))


def board(session: Session, kind: str, token: str = "zephyr") -> Source:
    source = Source(
        kind=kind, name="Zephyr", url=f"https://{kind}.example/{token}",
        config={"board": token}, status="approved",
    )  # fmt: skip
    session.add(source)
    session.commit()
    return source


def gh(**changes: Any) -> dict[str, Any]:
    return {
        "absolute_url": "https://job-boards.greenhouse.io/zephyr/jobs/7512345003",
        "internal_job_id": 4012345003, "id": 7512345003, "requisition_id": "R-101",
        "location": {"name": "San Francisco, CA"}, "metadata": None,
        "updated_at": "2027-01-03T10:00:00-05:00", "first_published": "2026-12-20T10:00:00-05:00",
        "title": "Software Engineer, New Grad", "company_name": "Zephyr", "language": "en",
        "content": html.escape("<p>Build wind software.</p>"),
        "departments": [{"id": 1, "name": "Engineering", "child_ids": [], "parent_id": None}],
        "offices": [],
    } | changes  # fmt: skip


# --- A board guessed for the wrong company ---


def only(path: str, body: object) -> httpx.Client:
    return web(
        lambda r: httpx.Response(200, json=body) if r.url.path == path else httpx.Response(404)
    )


def test_an_ordinary_word_in_a_strangers_posting_does_not_make_the_board_theirs(
    session: Session,
) -> None:
    """ "Form Energy" is in docs/seeds; "form" in "application form" is no company name."""
    posting = {
        "id": UUID, "text": "Designer", "hostedUrl": f"https://jobs.lever.co/form/{UUID}",
        "categories": {"location": "Austin, TX"},
        "descriptionPlain": "Papercut Studio prints posters. Fill in the application form.",
    }  # fmt: skip
    targets = [Target(name="Form Energy", enabled=True)]
    report = find_boards(
        session, targets, only("/v0/postings/form", [posting]), sleep=lambda _: None
    )
    assert not report.found


@pytest.mark.parametrize(
    ("name", "token", "theirs"),
    [
        ("Sublime Systems", "sublime", "Sublime Cybersecurity"),
        ("RISE Robotics", "rise", "Rise Up Bakery"),
    ],
)
def test_a_board_that_gives_another_companys_name_is_not_theirs(
    session: Session, name: str, token: str, theirs: str
) -> None:
    body = {"jobs": [gh(company_name=theirs)]}
    targets = [Target(name=name, enabled=True)]
    report = find_boards(
        session, targets, only(f"/v1/boards/{token}/jobs", body), sleep=lambda _: None
    )
    assert not report.found, session.scalars(select(Source)).one().name


# --- Links as students paste them ---


@pytest.mark.parametrize(
    ("listed", "pasted"),
    [
        ("http://zephyr.example/careers?gh_jid=7512345003", "https://www.zephyr.example/careers/?gh_jid=7512345003"),
        ("https://zephyr.example/careers?gh_jid=7512345003", "https://zephyr.example/careers?gh_jid=7512345003&source=LinkedIn"),
        ("https://job-boards.greenhouse.io/zephyr/jobs/7512345003", "https://www.zephyr.example/jobs/?gh_jid=7512345003"),
        ("https://job-boards.greenhouse.io/zephyr/jobs/7512345003", "https://boards.greenhouse.io/embed/job_app?token=7512345003"),
    ],
    ids=["http-and-www", "other-parameter", "embedded-page", "embed-without-for"],
)  # fmt: skip
def test_a_greenhouse_id_in_a_link_finds_the_listed_job(
    session: Session, listed: str, pasted: str
) -> None:
    store_jobs(
        session,
        board(session, "greenhouse"),
        [greenhouse.normalize(gh(absolute_url=listed), "Z")],
        NOW,
    )
    assert add_job(session, pasted, client=offline()).listed


def test_an_ashby_id_in_a_link_finds_the_listed_job(session: Session) -> None:
    record = {"id": UUID, "title": "Engineer", "jobUrl": f"https://jobs.ashbyhq.com/zephyr/{UUID}",
              "location": "Boston, MA", "descriptionPlain": "x", "isListed": True}  # fmt: skip
    store_jobs(session, board(session, "ashby"), [ashby.normalize(record, "Zephyr")], NOW)
    assert add_job(
        session, f"https://zephyr.example/careers?ashby_jid={UUID}", client=offline()
    ).listed


def test_a_linkedin_link_copied_twice_is_one_job(session: Session) -> None:
    link = "https://www.linkedin.com/jobs/view/4012345678/"
    add_job(
        session, f"{link}?refId=aaa&trackingId=bbb&trk=x", "Zephyr", "Engineer", "Text", offline()
    )
    assert add_job(session, f"{link}?refId=ccc&trackingId=ddd", client=offline()).listed


def test_the_wrong_title_with_a_companys_own_link_makes_no_second_card(session: Session) -> None:
    store_jobs(session, board(session, "greenhouse"), [greenhouse.normalize(gh(), "Z")], NOW)
    with pytest.raises(ManualJobError, match="already in your list"):
        add_job(session, "https://www.zephyr.example/jobs/?gh_jid=7512345003", "Zephyr",
                "Software Engineer New Grad 2027", "Build wind software.", offline())  # fmt: skip
    assert len(session.scalars(select(Job)).all()) == 1


# --- What a feed says outside the text ---

NYC = HardConstraints(locations=["New York, NY"])


def first(session: Session) -> Job:
    return session.scalars(select(Job)).one()


def test_greenhouse_second_office_is_not_ruled_out_unread(session: Session) -> None:
    offices = [
        {"id": 1, "name": "San Francisco", "location": "San Francisco, CA, United States"},
        {"id": 2, "name": "New York", "location": "New York, NY, United States"},
    ]
    store_jobs(
        session, board(session, "greenhouse"), [greenhouse.normalize(gh(offices=offices), "Z")], NOW
    )
    assert prefilter(session, first(session), NYC) is None


def test_ashby_address_of_a_named_office_is_seen(session: Session) -> None:
    record = {
        "id": UUID, "title": "Engineer", "jobUrl": f"https://jobs.ashbyhq.com/zephyr/{UUID}",
        "location": "Flatiron Office", "descriptionPlain": "Build things.", "isListed": True,
        "address": {"postalAddress": {"addressLocality": "New York", "addressRegion": "NY", "addressCountry": "USA"}},
    }  # fmt: skip
    store_jobs(session, board(session, "ashby"), [ashby.normalize(record, "Zephyr")], NOW)
    job = first(session)
    read = JobFields(locations=["Flatiron Office"])  # all the model is shown
    assert apply_filters(job, read, NYC, None).passed
    assert "New York" in build_request(job, "Zephyr").prompt


# --- A company that changes systems ---


def test_a_careers_page_given_on_purpose_is_read_although_an_old_board_is_known(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Zephyr left Greenhouse for Ashby: its old board answers 404 every night."""
    monkeypatch.setattr(careers_page, "resolve_host", lambda host: ["93.184.216.34"])
    board(session, "greenhouse")
    targets = [Target(name="Zephyr", enabled=True, board_kind="greenhouse", board="zephyr")]

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/careers":
            return httpx.Response(200, text='<a href="https://jobs.ashbyhq.com/zephyr">Jobs</a>')
        return httpx.Response(404)

    url = "https://zephyr.example/careers"
    lines = careers_page.track_company(
        session, targets, "Zephyr", url, web(answer), sleep=lambda _: None
    )
    assert any("ashby" in line for line in lines), lines


# --- Checked and sound: two weeks of nights, through the real fetch ---


def test_two_weeks_of_nights(session: Session) -> None:
    source = board(session, "greenhouse")

    def night(*records: dict[str, Any], status: int = 200) -> dict[str, tuple[str, str]]:
        def answer(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/jobs"):
                return httpx.Response(status, json={"jobs": list(records)})
            return httpx.Response(200, json={})  # asked one by one, a job is still there

        try:
            greenhouse.ingest_greenhouse(session, source, web(answer))
        except FetchError:
            assert status != 200 or not records
        return {j.external_id: (j.status, j.location or "") for j in session.scalars(select(Job))}

    jobs = [gh(id=n, title=f"Role {n}", absolute_url=f"https://x.example/{n}") for n in range(6)]
    everything = night(*jobs)
    assert len(everything) == 6
    assert night(*jobs) == everything
    assert night(*jobs, status=503) == everything
    assert night() == everything
    assert night(jobs[0]) == everything  # cut off
    jobs[0] |= {"location": {"name": "Boston, MA"}, "title": "Role 0b"}
    assert night(*jobs)["0"] == ("new", "Boston, MA")
    after = night(*jobs[:5])
    assert after["5"][0] == "closed" and len(after) == 6
    assert night(*jobs)["5"][0] == "new"
    assert night(*jobs[:5], gh(id=99, title="Role 5"))["99"][0] == "new"
    text = "<p>Pay:&nbsp;$85,000 &ndash; $95,000</p><ul><li>C++ &lt;3</li><li>東京 🚀</li></ul>"
    night(*jobs[:5], gh(id=99, title="Role 5", content=html.escape(text)))
    job = session.scalars(select(Job).where(Job.external_id == "99")).one()
    assert job.raw_text == "Pay:\u00a0$85,000 \u2013 $95,000\nC++ <3\n東京 🚀"


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("Northwind Labs", "Northwind insures farms."),
        ("Form Energy", "At Form Energy we store power. Fill in the form."),
        ("Rise Robotics", "RISE builds cylinders."),
    ],
)
def test_a_board_that_names_the_company_is_still_found(
    session: Session, name: str, text: str
) -> None:
    token = name.split()[0].lower()
    posting = {"id": UUID, "text": "Designer", "categories": {}, "descriptionPlain": text}
    client = only(f"/v0/postings/{token}", [posting])
    report = find_boards(session, [Target(name=name, enabled=True)], client, sleep=lambda _: None)
    assert [hit.token for _, hit in report.found] == [token]


def test_a_longer_name_of_the_same_company_is_still_theirs(session: Session) -> None:
    client = only("/v1/boards/anduril/jobs", {"jobs": [gh(company_name="Anduril Industries")]})
    targets = [Target(name="Anduril", enabled=True)]
    assert find_boards(session, targets, client, sleep=lambda _: None).found


def test_an_office_elsewhere_changes_nothing(session: Session) -> None:
    offices = [{"id": 1, "name": "Denver", "location": "Denver, CO, United States"}]
    store_jobs(
        session, board(session, "greenhouse"), [greenhouse.normalize(gh(offices=offices), "Z")], NOW
    )
    assert prefilter(session, first(session), NYC) is not None


@pytest.mark.parametrize("name", ["New York", "New York Office", "Remote - US", "London", "NYC"])
def test_an_ashby_place_that_says_where_it_is_stays_as_it_was(name: str) -> None:
    """Otherwise every such posting would be read, and paid for, again."""
    postal = {"addressLocality": "New York", "addressRegion": "NY", "addressCountry": "USA"}
    record = {"id": UUID, "title": "E", "jobUrl": "https://jobs.ashbyhq.com/z/1", "location": name,
              "address": {"postalAddress": postal}}  # fmt: skip
    plain = ashby.normalize({**record, "address": None}, "Zephyr")
    assert ashby.normalize(record, "Zephyr").location == plain.location


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("Notion Labs", "Notion helps teams. Need help? Email accommodations@notion.so."),
        ("Ramp Technologies", "Ramp makes cards. Learn more at www.ramp.com."),
        ("Verkada, Inc.", "Verkada makes cameras. Write to recruiting@verkada.com."),
    ],
)
def test_an_address_is_no_ordinary_word(name: str, text: str) -> None:
    jobs = {"jobs": [{"id": "1", "title": "Engineer", "descriptionPlain": text}]}
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=jobs)))
    hit = probe("ashby", "x", name, client)
    assert hit is not None and hit.verified


def test_a_shared_linkedin_link_still_finds_its_job(session: Session) -> None:
    link = "https://www.linkedin.com/jobs/view/4012345678"
    add_job(session, link, "Zephyr", "Engineer", "Text", offline())
    shared = f"{link}?utm_source=share&utm_medium=member_desktop"
    assert add_job(session, shared, client=offline()).listed


@pytest.mark.parametrize(
    ("name", "city", "region"),
    [
        ("SF", "San Francisco", "CA"),
        ("SF Office", "San Francisco", "California"),
        ("New York HQ", "New York City", "NY"),
        ("LA", "Los Angeles", "CA"),
        ("Greater Boston", "Waltham", "MA"),
    ],
)
def test_a_place_the_filters_know_is_not_read_again(name: str, city: str, region: str) -> None:
    address = {"postalAddress": {"addressLocality": city, "addressRegion": region}}
    posting: dict[str, Any] = {"id": "1", "title": "Engineer", "jobUrl": "https://x.example/1",
                               "location": name, "address": address,
                               "descriptionPlain": "Build."}  # fmt: skip
    assert ashby.normalize(posting, "Acme").location == name
