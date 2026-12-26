"""What a test of untrusted input found (CH-316): titles, markup, documents and model answers."""

from __future__ import annotations

import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from alembic import command
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import _config, migrate
from careerhub.core.models import Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm.validated import _parse
from careerhub.modules.jobs import NormalizedJob, ashby, greenhouse, lever, muse, store_jobs
from careerhub.modules.jobs.careers_page import read_careers_page
from careerhub.modules.jobs.manual import add_job
from careerhub.modules.jobs.store import only_visible_copies, squash
from careerhub.profile import documents
from careerhub.profile.documents import read_document
from careerhub.profile.redact import personal_text

START = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def listed(session: Session, kind: str, titles: list[str], day: int = 0) -> list[Job]:
    """Store these titles from a source of this kind, and return its jobs."""
    source = session.scalars(select(Source).where(Source.kind == kind)).first()
    if source is None:
        source = Source(kind=kind, name=kind, url=f"https://{kind}.example", status="approved")
        session.add(source)
        session.flush()
    jobs = [
        NormalizedJob("Acme", f"{kind}{title}", title, "https://e.com/1", "New York, NY", "Text")
        for title in titles
    ]
    store_jobs(session, source, jobs, START + timedelta(days=day), partial=kind == "themuse")
    return list(session.scalars(select(Job).where(Job.source_id == source.id).order_by(Job.id)))


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("C++ Developer", "C# Developer", False),
        ("C Developer", "C# Developer", False),
        ("\u55b6\u696d\u30de\u30cd\u30fc\u30b8\u30e3\u30fc", "\u6a5f\u68b0\u5b66\u7fd2", False),
        ("\u0418\u043d\u0436\u0435\u043d\u0435\u0440", "\u0411\u0443\u0445\u0433", False),
        ("Senior Engineer - Data", "senior engineer (data)", True),
        ("Caf\u00e9 Manager", "Cafe Manager", True),
        ("C++ / Python Engineer", "C++/Python Engineer", True),
        ("R&D Engineer", "R & D Engineer", True),
        ("Engineer, Copilot\u2122", "Engineer, Copilot", True),
    ],
)
def test_titles_are_compared_by_every_letter(one: str, other: str, same: bool) -> None:
    assert (squash(one) == squash(other)) is same
    assert squash(one) and squash(other)


def test_a_csharp_job_is_not_a_copy_of_a_cpp_one(session: Session) -> None:
    listed(session, "greenhouse", ["C++ Developer"])
    (other,) = listed(session, "themuse", ["C# Developer"])
    assert other.duplicate_of_id is None
    link = "https://www.linkedin.com/jobs/view/1"
    pasted = add_job(session, link, "Acme", "C Developer", "New York. Write C.")
    assert not pasted.listed


def test_the_upgrade_frees_jobs_that_were_hidden_as_copies(session: Session) -> None:
    (cpp,) = listed(session, "greenhouse", ["C++ Developer"])
    (sharp,) = listed(session, "themuse", ["C# Developer"], 1)
    (copy,) = listed(session, "lever", ["C# Developer"], 2)
    (cafe,) = listed(session, "ashby", ["Caf\u00e9 Manager"], 3)
    for job in (sharp, copy):
        job.duplicate_of_id, job.dedupe_key = cpp.id, cpp.dedupe_key
    cpp_key, cafe_key = cpp.dedupe_key, cafe.dedupe_key
    cpp.dedupe_key = cafe.dedupe_key = "of the old rule"
    session.commit()
    engine = session.get_bind()
    config = _config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "c306a0de0001")
    migrate(engine)  # type: ignore[arg-type]
    session.expire_all()
    assert (cpp.dedupe_key, cafe.dedupe_key) == (cpp_key, cafe_key)  # the rule new postings get
    assert (sharp.duplicate_of_id, copy.duplicate_of_id) == (None, sharp.id)
    assert session.scalars(only_visible_copies(select(Job)).order_by(Job.id)).all() == [
        cpp,
        sharp,
        cafe,
    ]


def test_the_upgrade_links_freed_copies_to_the_right_job(session: Session) -> None:
    """A search site lists the C# job twice; the board has both openings."""
    board = listed(session, "greenhouse", ["C++ Developer", "C# Developer"])
    copies = listed(session, "themuse", ["C# Developer", "C# Developer "], 1)
    for job in copies:
        job.duplicate_of_id = board[0].id
    session.commit()
    engine = session.get_bind()
    config = _config()
    with engine.begin() as connection:
        config.attributes["connection"] = connection
        command.downgrade(config, "c306a0de0001")
    migrate(engine)  # type: ignore[arg-type]
    session.expire_all()
    assert [job.duplicate_of_id for job in copies] == [board[1].id] * 2


def test_text_after_a_less_than_sign_is_kept() -> None:
    page = "<p>Latency &lt;p99 of 5ms. US citizens only.</p><style>.a{b:c}</style><p>End.</p>"
    text = "Latency <p99 of 5ms. US citizens only.\nEnd."
    record = {"id": 1, "name": "E", "contents": page, "refs": {"landing_page": "https://e.com"}}
    record |= {"company": {"name": "Acme"}, "locations": []}
    assert muse.normalize(record).raw_text == text
    section = {"id": "1", "text": "E", "hostedUrl": "u", "lists": [{"text": "", "content": page}]}
    assert text in (lever.normalize(section, "Acme").raw_text or "")
    escaped = page.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    job = {"id": 1, "title": "E", "absolute_url": "u", "content": escaped}
    assert greenhouse.normalize(job, "Acme").raw_text == text


@pytest.mark.parametrize(
    ("low", "high", "line"),
    [
        (1234567, 1500000, "Compensation: INR 1234567 to 1500000 per year"),
        (900000, None, "Compensation: from INR 900000 per year"),
        (None, 1500000.5, "Compensation: up to INR 1500000.5 per year"),
        (None, None, ""),
        (10**400, "x", ""),
    ],
)
def test_ashby_pay_is_written_in_full(low: object, high: object, line: str) -> None:
    part = {"compensationType": "Salary", "minValue": low, "maxValue": high}
    part |= {"interval": "1 YEAR", "currencyCode": "INR"}
    assert ashby.compensation_line({"compensation": {"summaryComponents": [part]}}) == line


class Answer(BaseModel):
    """A small schema."""

    answer: str
    score: int = 0


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('<think>\nLike:\n{"answer":"...","score":0}\n</think>\n{"answer":"a","score":9}', "a"),
        ('{"answer":"one\ntwo"}', "one\ntwo"),
        ('Here it is:\n{"answer":"one\n\ttwo"}\nDone.', "one\n\ttwo"),
        ('{"answer":"<think>x</think>"}', "<think>x</think>"),
    ],
)
def test_an_answer_with_small_flaws_is_read(text: str, expected: str) -> None:
    assert _parse(text, Answer).answer == expected


@pytest.mark.parametrize(
    "text", ["[" * 12_000, '{"answer":' * 12_000, "<think>", "", '<think>so {"answer":"draft"}']
)
def test_a_broken_answer_is_a_value_error(text: str) -> None:
    with pytest.raises(ValueError):
        _parse(text, Answer)


def test_an_email_split_by_a_damaged_hyphen_is_removed() -> None:
    assert "sam" not in personal_text("jordan.sam\ufffeple@example.com", "Ana Example")


def test_a_word_file_that_unpacks_to_too_much_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "r.docx"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as packed:
        packed.writestr("word/media/image1.bmp", b"0" * 300_000)
    monkeypatch.setattr(documents, "MAX_UNPACKED", 200_000)
    result = read_document(path)
    assert result.text == "" and "too large" in result.problems[0]


@pytest.mark.parametrize(
    "headers",
    [
        {"location": "javascript:alert(1)"},
        {"location": "https://xn--/"},
        {"content-type": "text/html; charset=hex"},
    ],
)
def test_an_odd_careers_page_is_a_problem_not_a_crash(
    headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("careerhub.modules.jobs.careers_page.allowed_address", lambda _url: None)

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(302 if "location" in headers else 200, headers=headers, content=b"x")

    with httpx.Client(transport=httpx.MockTransport(reply)) as client:
        found = read_careers_page("https://acme.example/jobs", client)
    assert found.board is None and bool(found.problem) is ("location" in headers)


def test_json_with_odd_numbers_still_fails_cleanly() -> None:
    with pytest.raises(ValueError):
        _parse(json.dumps({"answer": "a", "score": float("nan")}), Answer)
