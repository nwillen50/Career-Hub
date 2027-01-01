"""Names, numbers, leap days and clock changes the redaction and the schedule missed (CH-363)."""

from __future__ import annotations

import json
import time
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.catchup import decide, record_skip
from careerhub.core.migrate import migrate
from careerhub.core.models import Job, Person
from careerhub.core.people import rename
from careerhub.core.secrets import new_database_key
from careerhub.core.settings import Settings
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import Router
from careerhub.llm.fake import FakeProvider
from careerhub.llm.provider import Destination
from careerhub.modules.jobs.extract import _deadline_year
from careerhub.modules.jobs.rank_evals import LabeledPosting, run_ranking_eval
from careerhub.profile.contact_names import contact_remover, request_without_contacts
from careerhub.profile.extract import build_request
from careerhub.profile.models import HardConstraints, ProfileDoc
from careerhub.profile.redact import personal_text, redact_emails_and_phones
from careerhub.profile.rubric import Criterion, Rubric


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path / "data"))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


@pytest.mark.parametrize(
    "line",
    [
        "Mobile No: 98765 43210",
        "Mobile Number: 98765 43210",
        "Mobile 98765 43210",
        "Ph: 98765 43210",
        "0091 98765 43210",
    ],
)
def test_a_labelled_indian_mobile_number_is_removed(line: str) -> None:
    sent = personal_text(f"Asha Verma\n{line}\nPython, SQL", "Asha Verma")
    assert "43210" not in sent


@pytest.mark.parametrize(("saved", "written"), [("李伟", "李伟"), ("伟 李", "李伟")])
def test_a_contact_with_a_chinese_name_stays_on_the_mac(
    session: Session, saved: str, written: str
) -> None:
    session.add(Person(full_name=saved))
    session.commit()
    resume = f"References: {written}, Acme Robotics"
    request = build_request(
        "resume", resume, ProfileDoc(name="Asha Verma"), contact_remover(session)
    )
    assert written not in request_without_contacts(session, request).prompt


@pytest.mark.parametrize(
    ("line", "kept"),
    [
        ("Machine Learning Intern at NVIDIA\nDot product kernels in CUDA", "NVIDIA"),
        ("Looked at scaled dot product attention", "attention"),
        ("Software Intern at Microsoft dot NET team", "Microsoft"),
    ],
)
def test_dot_product_work_is_no_spoken_email_address(line: str, kept: str) -> None:
    sent = personal_text(line, "Asha Verma")
    assert "[email]" not in sent and kept in sent


@pytest.mark.parametrize("name", ["李 伟", "伟 李"])
def test_your_own_chinese_name_typed_with_a_space_is_removed(name: str) -> None:
    assert "李伟" not in personal_text("李伟\nPython, SQL", name)


def test_an_eval_removes_a_contacts_earlier_name_from_the_profile(session: Session) -> None:
    person = Person(full_name="Priya Raman")
    rename(person, "Priya Kapoor")
    session.add(person)
    session.commit()
    answer = {
        "criteria": [{"name": "Field", "score": 7, "reason": "ok"}],
        "explanation": "Good.",
    }
    model = FakeProvider("cloud", Destination.CLOUD, replies=[json.dumps(answer)])
    reader = FakeProvider("reader", replies=['{"level": "new_grad"}'])
    run_ranking_eval(
        session,
        Router([model, reader]),
        [
            LabeledPosting(
                id="a", company="Acme", title="Engineer", label="great", reason="r", text="Build."
            )
        ],
        ProfileDoc(name="Asha Verma", about="My mentor is Priya Raman.", skills=["Python"]),
        Rubric(version=1, criteria=[Criterion(name="Field", weight=1, description="Fits")]),
        HardConstraints(),
        ["reader"],
        ["cloud"],
    )
    assert len(model.requests) == 1
    assert "Priya Raman" not in model.requests[0].prompt


def test_a_leap_day_deadline_read_with_an_old_year_is_kept() -> None:
    job = Job(
        title="Engineer",
        raw_text="Apply by February 29.",
        posted_on=date(2028, 1, 10),
        first_seen_at=datetime(2028, 1, 11, tzinfo=UTC),
    )
    assert _deadline_year(job, date(2024, 2, 29)) == date(2028, 2, 29)


def test_a_skipped_night_is_caught_up_until_the_cutoff_when_clocks_change(
    session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        settings = Settings(nightly_run_time="23:00", catchup_until="08:00")
        record_skip(session, datetime(2027, 11, 7, 3, 0, tzinfo=UTC))  # Nov 6, 23:00 EDT
        half_past_seven = datetime(2027, 11, 7, 12, 30, tzinfo=UTC)  # 07:30 EST
        assert decide(session, half_past_seven, "ac", settings).run
    finally:
        monkeypatch.undo()
        time.tzset()


@pytest.mark.parametrize(
    "line",
    [
        "jane at example dot com",
        "jane at cs dot example dot edu",
        "jane.sample at example dot co dot uk",
        "jane at example\ndot com",
        "jane at example dot net",
        "jane at example dot berlin | Boston",
        "jane (at) example (dot) museum",
        "Jane [at] example dot org",
    ],
)
def test_a_spoken_address_still_goes(line: str) -> None:
    sent = personal_text(f"Asha Verma\n{line}\nPython", "Asha Verma")
    assert "example" not in sent and "[email]" in sent


@pytest.mark.parametrize(
    "line",
    [
        "Kept the buffer at pH: 5.5 - 7.5 2 - 3",
        "Mobile 2022 - 2024",
        "Mobile app with 20000 users",
        "Contact: 2021 - 2022",
        "Section 0012 2023 2024",
        "Compared at each dot plot",
    ],
)
def test_numbers_and_words_that_are_no_contact_details_stay(line: str) -> None:
    assert line in personal_text(f"Asha Verma\n{line}", "Asha Verma")


def test_a_chinese_contact_beside_a_latin_name_goes_too(session: Session) -> None:
    session.add(Person(full_name="Li Wei \u674e\u4f1f"))
    session.commit()
    assert "\u674e\u4f1f" not in contact_remover(session)("Worked with \u674e\u4f1f at Acme")


def test_a_contact_known_by_one_chinese_letter_deletes_no_words(session: Session) -> None:
    session.add(Person(full_name="\u4f1f"))
    session.commit()
    assert contact_remover(session)("\u4f1f\u5927") == "\u4f1f\u5927"


def test_a_leap_day_deadline_in_a_year_without_one_is_dropped() -> None:
    job = Job(
        title="Engineer",
        raw_text="Apply by February 29.",
        posted_on=date(2027, 1, 10),
        first_seen_at=datetime(2027, 1, 11, tzinfo=UTC),
    )
    assert _deadline_year(job, date(2024, 2, 29)) is None


@pytest.mark.parametrize(
    "line",
    [
        "Reach me: jane at example dot gov.",
        "Reach me: jane at example dot berlin or by phone",
        "jane at example (dot) berlin for work",
        "jane at cs dot example dot it - Boston",
        "JANE AT EXAMPLE DOT NET BOSTON, MA",
        "jane at mail dot app dot willowbrook dot com",
    ],
)
def test_spoken_address_that_used_to_go(line: str) -> None:
    sent = personal_text(f"Asha Verma\n{line}\nPython", "Asha Verma").lower()
    assert "jane" not in sent and "example" not in sent and "willow" not in sent


@pytest.mark.parametrize(
    "line",
    [
        "Sequenced 10 samples at a depth per cell 20000-50000 reads",
        "Fuel cell 10000-20000 hour durability study",
        "Cell number: 150000-200000 per well",
        "Pay: PH 50000-60000 monthly",
        "Contact 10000-20000 customers a month",
        "Mobile 50000-60000 users a week",
        "Loss fell to 0.0012345678901",
        "Barcode 0012345678905 scanner",
    ],
)
def test_ranges_and_decimals_that_used_to_stay(line: str) -> None:
    assert line in redact_emails_and_phones(line)
    assert line in personal_text(f"Asha Verma\n{line}", "Asha Verma")


@pytest.mark.parametrize(
    ("saved", "written"),
    [
        ("山田 太郎 (エンジニア)", "山田太郎"),
        ("伟 李 | 软件工程师", "李伟"),
        ("李 伟，教授", "李伟"),
    ],
)
def test_contact_with_a_title(session: Session, saved: str, written: str) -> None:
    session.add(Person(full_name=saved))
    session.commit()
    assert written not in contact_remover(session)(f"References: {written}, Acme")
