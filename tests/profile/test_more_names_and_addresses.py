"""Names, addresses, dates and links written in further common ways (CH-313). All made up."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Company, Person
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs.extract import build_request
from careerhub.modules.jobs.manual import add_job
from careerhub.profile.contact_names import People, name_pairs, remove_people, without_contacts
from careerhub.profile.redact import personal_text, remove_name, transcript_text


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def clean(text: str, name: str = "Jane Sample") -> str:
    return personal_text(text, name)


@pytest.mark.parametrize(
    ("header", "shown"),
    [
        ("name: Jane Sample", "Jane Q. Sample"),
        ("name: Jane Sample", "Jane Quinn Sample"),
        ("name: Jane Sample", "Sample, Jane"),
        ("name: Jane Sample PhD", "Jane Sample"),
        ("name: Jane Sample Jr.", "Jane Sample"),
        ("name: Sample, Jane", "Jane Sample"),
        ("name: Jane Sample Vega", "Jane Sample"),
        ("name: \u738b\u4f1f", "\u738b\u4f1f"),
        ("name: Jane Sample\naliases: [Janie Sample]", "Janie Sample"),
        ("name: Jane Sample\naliases: [jsample7]", "jsample7"),
        ("name: Jane Sample", "jane@example.edu"),
        ("name: Jane Sample", "617-555-0142"),
        ("name: Jane Sample", "Ana Example"),
    ],
)
def test_a_pasted_page_sends_nobodys_name_or_contact_details(
    session: Session, tmp_path: Path, header: str, shown: str
) -> None:
    (tmp_path / "profile").mkdir()
    (tmp_path / "profile" / "profile.md").write_text(f"---\n{header}\n---\n", encoding="utf-8")
    session.add(Person(full_name="Ana Example"))
    session.commit()
    kept = "Engineer at Acme. See careers.acme.com. We sample data."
    page = f"{shown}\nPeople you know work here\n{kept}"
    job = add_job(session, "https://www.linkedin.com/jobs/view/39", "Acme", "Engineer", page).job
    prompt = build_request(job, "Acme").prompt
    assert shown not in prompt
    assert kept in prompt


@pytest.mark.parametrize(
    ("contact", "question"),
    [
        ("Maria Garcia Lopez", "Is Maria Garcia Lopez at Acme?"),
        ("Maria Garcia Lopez", "Is Maria Garcia at Acme?"),
        ("Juan Carlos Perez", "Is Juan Carlos at Acme?"),
        ("John Smith", "Is John A. Smith at Acme?"),
        ("John Smith", "Is Smith, John at Acme?"),
        ("Smith, John", "Is John Smith at Acme?"),
        ('Robert "Bob" Smith', "Is Bob Smith at Acme?"),
        ("Robert (Bob) Smith", "Is Bob Smith at Acme?"),
        ("Robert Smith (Bob)", "Is Robert Smith at Acme?"),
        ("Jane Doe-Smith", "Is Jane Doe at Acme?"),
        ("Jane Doe SHRM-CP", "Is Jane Doe at Acme?"),
        ("Jane Doe | Recruiter", "Is Jane Doe at Acme?"),
        ("JANE DOE", "Is Jane Doe at Acme?"),
    ],
)
def test_a_contact_is_known_by_every_form_of_the_name(
    session: Session, contact: str, question: str
) -> None:
    session.add(Person(full_name=contact))
    assert without_contacts(session, question) == "Is [contact] at Acme?"


@pytest.mark.parametrize(
    ("question", "expected"),
    [
        ("Should I ask Priya about Acme?", "Should I ask [contact] about Acme?"),
        ("Priya said they hire in May", "[contact] said they hire in May"),
        ("Is #2 on Priya's team?", "Is #2 on [contact]'s team?"),
        ("Will is at Acme, does it help?", "[contact] is at Acme, does it help?"),
        ("Will it sponsor a visa?", None),
        ("I will work with Morgan Stanley", None),
        ("Is Chase a good fit? I heard from Chase.", None),
        ("Mark #3 as done and start in May", None),
        ("Can I start from May?", None),
        ("Which jobs with grace periods are there?", None),
    ],
)
def test_a_first_name_goes_only_where_a_person_is_meant(
    session: Session, question: str, expected: str | None
) -> None:
    names = [
        "Priya Sample",
        "Will Work",
        "Chase Doe",
        "Mark Doe",
        "May Doe",
        "Grace Doe",
        "Morgan Doe",
    ]
    session.add_all([Person(full_name=name) for name in names])
    session.add(Company(name="JPMorgan Chase", name_key="jpmorgan chase"))
    assert without_contacts(session, question) == (expected or question)


@pytest.mark.parametrize(
    "name",
    [
        "Ana de la Cruz",
        "Ludwig van Beek",
        "Tom von Berg",
        "Carlos dos Santos",
        "Maria del Carmen",
        "Omar bin Saleh",
        "Anh Le",
        "Thanh Van",
        "Jean DUPONT",
        "Rahul SHARMA",
        "Wei LI",
        "Priya K",
        "Élodie Émile Roux",
        "Jean Paul DUPONT",
    ],
)
def test_a_name_with_small_words_capitals_or_an_initial_is_removed(
    session: Session, name: str
) -> None:
    session.add(Person(full_name=f"{name}." if name.endswith(" K") else name))
    question = f"Is {name} a good referral?"
    assert without_contacts(session, question) == "Is [contact] a good referral?"
    assert name not in remove_people(f"{name} viewed", People.named([name]), "[name]", False)


@pytest.mark.parametrize(
    "question",
    [
        "How does New York compare with Austin?",
        "Does Charlotte have more jobs?",
        "Do I need experience with Ruby?",
        "Julia is fast",
        "Should I contact dean of students?",
        "Am I on the dean's list?",
    ],
)
def test_cities_languages_and_words_are_not_first_names(session: Session, question: str) -> None:
    names = ("Austin Doe", "Charlotte Doe", "Ruby Doe", "Julia Doe", "Dean Doe")
    session.add_all([Person(full_name=name) for name in names])
    assert without_contacts(session, question) == question
    assert (
        without_contacts(session, "Ask Austin. Ruby said so.")
        == "Ask [contact]. [contact] said so."
    )


def test_name_pairs_skip_titles_and_particles() -> None:
    assert name_pairs("Dr. Ana de la Cruz, MBA") == [("Ana", "Cruz")]
    assert name_pairs("J.D. Example MBA") == [("J.D.", "Example")]
    assert name_pairs("Cher") == []


@pytest.mark.parametrize(
    "text",
    ["janesample", "janesample99", "jane_sample", "sample.jane", "JaneSample_Resume", "JSample"],
)
def test_a_username_with_the_name_is_removed(text: str) -> None:
    assert "sample" not in clean(f"GitHub: {text} | Python").lower()


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("Avery Stone", "Built a very fast parser; a very large dataset"),
        ("Ingrid Moe", "Tuned models in grid search"),
        ("Tobias Reed", "Reduced exposure to bias in data"),
        ("May Lee", "Summer intern, May 2024 to August 2024"),
        ("Daniel Rivers", "Wrote Linux device drivers in C"),
        ("Sarah Harper", "Built sharper images"),
        ("Paul Roper", "ensured proper handling"),
        ("An Le", "Lean Six Sigma"),
        ("Li Ma", "Lima, Peru"),
    ],
)
def test_a_name_is_not_found_across_ordinary_words(name: str, text: str) -> None:
    assert clean(text, name) == text


@pytest.mark.parametrize("text", ["AVERY", "A V E R Y", "A.V.E.R.Y", "Ave-\nry"])
def test_a_spread_out_or_broken_name_is_still_removed(text: str) -> None:
    assert remove_name(text, "Avery Stone") == "[name]"


@pytest.mark.parametrize(
    "address",
    [
        "42 Dr. Martin Luther King Jr. Blvd",
        "123 Broadway Apt 4B",
        "P.O. Box 4412",
        "77 Fox Run, Cambridge, MA",
        "221 Avenue B",
        "12 main st",
        "12 oak dr, boston",
        "12 Rue de Rivoli, 75001 Paris",
        "8 bis avenue de la R\u00e9publique",
        "Hauptstra\u00dfe 5, 10115 Berlin",
        "Karl-Marx-Allee 12a\n10178 Berlin",
        "10 Downing Street, London SW1A 2AA",
        "4 Mill Lane, Cambridge CB2 1RX",
    ],
)
def test_more_addresses_are_removed(address: str) -> None:
    cleaned = clean(f"{address}\nSkills: Python")
    assert "[address]" in cleaned and "Skills: Python" in cleaned
    for word in ("King", "Broadway", "4412", "Fox", "main", "oak", "Rivoli", "Hauptstr", "Marx"):
        assert word not in cleaned
    assert "2AA" not in cleaned and "1RX" not in cleaned and "75001" not in cleaned


@pytest.mark.parametrize("ending", ["Cambridge, Massachusetts 02139", "Boston MA, 02134"])
def test_a_zip_code_after_a_state_is_removed(ending: str) -> None:
    assert "02" not in clean(ending)


@pytest.mark.parametrize(
    "line",
    [
        "Birthdate: 03/14",
        "Date of Birth: March 14",
        "Born: 2004",
        "Year of birth: 2004",
        "Geburtsdatum: 14.03.2004",
        "Date de naissance : 14/03/2004",
    ],
)
def test_more_birth_dates_are_removed(line: str) -> None:
    for cleaned in (clean(line), transcript_text(line, "Jane Sample")):
        assert "[birth date]" in cleaned and "14" not in cleaned and "2004" not in cleaned


@pytest.mark.parametrize(
    "phone",
    [
        "617\u2022555\u20220142",
        "617\u00b7555\u00b70142",
        "( 617 ) 555-0142",
        "Mobile: 98765 43210",
        "(11) 98765-4321",
        "+14155550142",
    ],
)
def test_more_phone_numbers_are_removed(phone: str) -> None:
    assert "[phone]" in clean(phone) and not any(c.isdigit() for c in clean(phone))


@pytest.mark.parametrize(
    "text",
    [
        "Software Engineer Intern, Booking.com, 2024",
        "Intern at Character.AI and Scale.ai",
        "Took a fast.ai course",
        "Worked at Acme.In 2023",
        "B.S.in Computer Science",
        "Ray tracer | C++17 2023-2024",
        "Reached +100000 users",
        "MLP 784-256-1024 and layers 256 512 1024",
        "MATH 221 301 2024 A",
        "MATH 221 Linear Algebra Dr. Smith",
        "2024 Research Assistant Dr. Lee Lab",
        "Led 4 Engineers\nDrive adoption",
        "2024 Mars Rover Drive System",
        "FRC 254 Robot Drive Train",
        "Won the 10 Mile Run, 2023",
        "Placed 5 Feedback Loop controllers",
        "Upgraded EC2 3TB and S3 5GB storage",
        "2024 Avenue Labs, Software Intern",
        "Weg 3 2024",
        "Ranked 3 in the first round, top 10 st",
        "Tech lead, Mobile: 2022-2024",
        "2024 Volunteer Coordinator Annual Winter Coat Drive",
        "2024 Critical Path, Austin, TX",
        "Lighting crew for 2 Broadway shows",
        "University of Texas, 52000 students",
        "saw 20 patients per dr",
        "Enseigné 4 cours de Programmation Python",
    ],
)
def test_work_and_courses_are_kept(text: str) -> None:
    assert clean(text) == text


def test_your_own_site_is_removed_even_with_capitals() -> None:
    assert "Sample" not in clean("JaneSample.dev and Samplework.io")


@pytest.mark.parametrize(
    "line", ["Boise, ID 2019 - 2023", "ID 2202 History of Modern Industrial Design"]
)
def test_idaho_and_design_courses_are_not_ids(line: str) -> None:
    assert transcript_text(line, "Jane Sample") == line


def test_a_university_username_is_removed() -> None:
    assert transcript_text("NetID: jsmpl7", "Jane Sample") == "NetID: [id]"
    assert "900123" not in transcript_text("ID: 900123 ID 9001234", "Jane Sample")


def test_hostile_text_stays_fast(session: Session) -> None:
    """Long runs that could make a pattern backtrack finish quickly."""
    session.add_all([Person(full_name=f"Name{i} Other{i % 90}") for i in range(3000)])
    texts = [
        "Student ID" + " " * 60_000,
        "12 Rue " * 14_000,
        "Hauptstra\u00dfe " * 9_000,
        "1 A " * 25_000,
        "Jane A " * 14_000,
        "9 Main " * 14_000,
        "+1 " * 30_000,
        "a" * 100_000,
        "A" * 100_000,
        "A-" * 50_000,
    ]
    for text in texts:
        start = time.perf_counter()
        transcript_text(text, "Jane Quinn Sample")
        without_contacts(session, text)
        assert time.perf_counter() - start < 3, text[:20]


@pytest.mark.parametrize(
    "text",
    ["Nicholas Wil len", "Nic holas Willen", "NICHOLAS WIL LEN", "Nicholas W illen", "WILLEN"],
)
def test_a_name_with_one_stray_space_is_removed(text: str) -> None:
    assert remove_name(text, "Nicholas Willen") == "[name]"


@pytest.mark.parametrize(
    "line",
    ["Portfolio: Thecodingowl.com", "jane@example.edu | Quantcoder.io", "Website - Nickw.dev"],
)
def test_a_site_of_yours_is_removed_whatever_its_name(line: str) -> None:
    assert clean(line).endswith("[link]")


@pytest.mark.parametrize(
    "text", ["GitHub: drivers", "drivers99", "d.rivers", "DRivers", "@drivers"]
)
def test_a_short_username_needs_a_sign_that_it_is_one(text: str) -> None:
    assert "rivers" not in clean(text, "Daniel Rivers").lower()


@pytest.mark.parametrize(
    ("name", "heading"),
    [
        ("Nicholas Willen", "N ICHOLAS W ILLEN"),
        ("Nicholas Willen", "N ICHOLAS J. W ILLEN"),
        ("Nicholas James Willen", "N ICHOLAS W ILLEN"),
        ("Nicholas Willen", "Nicholas J. Wil len"),
        ("Priya Raman", "P RIYA V. R AMAN"),
        ("Maria Garcia Lopez", "M ARIA L OPEZ"),
        ("Mar\u00eda L\u00f3pez", "M AR\u00cdA L \u00d3PEZ"),
        ("Kevin Lee", "K EVIN L EE"),
        ("Ana Willen", "A NA W ILLEN"),
        ("Ana Willen", "Ana Wil len"),
    ],
)
def test_a_name_in_small_capitals_is_removed(name: str, heading: str) -> None:
    assert remove_name(heading, name).replace(" J.", "").replace(" V.", "") in (
        "[name]",
        "[name] [name]",
    )


@pytest.mark.parametrize(
    "line",
    [
        "JANE SAMPLE 456 Maple Dr, Austin, TX 78701",
        "JANE SAMPLE 1234 Oak Way, Austin, TX 78701",
        "ADDRESS 456 Maple Ct, Austin",
    ],
)
def test_an_address_after_capitals_is_removed(line: str) -> None:
    cleaned = clean(line)
    assert "[address]" in cleaned and "Maple" not in cleaned and "Oak" not in cleaned


@pytest.mark.parametrize("before", ["Boston, MA", "Austin TX", "TEL", "CELL", "SAMPLEX"])
def test_a_phone_number_after_capitals_is_removed(before: str) -> None:
    assert clean(f"{before} 617 555 2014") == f"{before} [phone]"


@pytest.mark.parametrize(
    ("contact", "question", "expected"),
    [
        ("Grace Park", "Did grace park mention it?", "Did [contact] mention it?"),
        ("Mark Young", "is mark young's referral worth it?", "is [contact]'s referral worth it?"),
        ("Will Young", "should i ask will young?", "should i ask [contact]?"),
        ("Will Work", "will work for a visa be hard?", "will work for a visa be hard?"),
        ("Sai Kiran M", "Is Sai M at Acme?", "Is [contact] at Acme?"),
        ("Anh Tran Le", "Is Anh Le at Acme?", "Is [contact] at Acme?"),
        (
            'Dr. Robert "Bob" Smith-Jones, MBA',
            'Is Robert "Bob" Smith-Jones at Acme?',
            "Is [contact] at Acme?",
        ),
    ],
)
def test_contacts_with_everyday_names(
    session: Session, contact: str, question: str, expected: str
) -> None:
    session.add(Person(full_name=contact))
    assert without_contacts(session, question) == expected


@pytest.mark.parametrize("birth", ["Birthdate: 03/14", "Date of Birth: 03/14/2004"])
def test_the_date_after_a_birth_date_is_kept(birth: str) -> None:
    text = transcript_text(f"{birth}\nExpected Graduation: 05/15/2027\nFall 2023", "Jane Sample")
    label = birth.partition(":")[0]
    assert text == f"{label}: [birth date]\nExpected Graduation: 05/15/2027\nFall 2023"
