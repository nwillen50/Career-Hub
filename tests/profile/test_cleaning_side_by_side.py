"""Old and new cleaning run side by side: what CH-342 had made worse, and now has not. Made up."""

from __future__ import annotations

import pytest

from careerhub.profile.contact_names import People, remove_people
from careerhub.profile.redact import personal_text, redact_address, transcript_text


@pytest.mark.parametrize(
    ("stored", "first"),
    [
        ("Kevin Law, SHRM-CP", "Kevin"),
        ("Marcus Price, Data Analyst", "Marcus"),
        ("Elena Ruiz, Professor", "Elena"),
    ],
)
def test_a_contact_written_as_stored_goes_whole(stored: str, first: str) -> None:
    people = People.named([stored])

    def hide(text: str) -> str:
        return remove_people(text, people, firsts=False)

    left = personal_text(f"References: {stored}, Ramp", "Maya Lindgren", (), hide)
    assert first not in left


@pytest.mark.parametrize("row", ["Degree Awarded 05/18/2026", "Degree Conferred: 05/18/2026"])
def test_the_graduation_date_below_a_birth_date_stays(row: str) -> None:
    text = f"Date of Birth\n03/14/2004\n{row}\nMATH 221 Linear Algebra"
    left = transcript_text(text, "Maya Lindgren")
    assert "03/14/2004" not in left
    assert "05/18/2026" in left


def test_the_dates_in_the_columns_after_a_birth_date_stay() -> None:
    text = "Date of Birth Admit Date Degree Date\n03/14/2004 08/25/2022 05/18/2026"
    left = transcript_text(text, "Maya Lindgren")
    assert "03/14/2004" not in left
    assert "05/18/2026" in left


def test_the_next_table_keeps_its_credits_and_grades() -> None:
    text = (
        "Name | Student ID | Date of Birth | Major\n"
        "Maya Lindgren | 912345678 | 03/14/2004 | Biology\n"
        "Fall 2023 | Title | Credits | Grade\n"
        "CS 101 | Intro to Programming | 4.00 | A"
    )
    left = transcript_text(text, "Maya Lindgren")
    assert "912345678" not in left and "03/14/2004" not in left
    assert "CS 101 | Intro to Programming | 4.00 | A" in left


def test_the_gpa_in_a_two_column_table_stays() -> None:
    text = (
        "Student ID | Date of Birth\n912345678 | 03/14/2004\n"
        "Institution GPA | 3.87\nTotal Credits | 120"
    )
    left = transcript_text(text, "Maya Lindgren")
    assert "3.87" in left and "120" in left


@pytest.mark.parametrize(
    "question",
    [
        "Would Jan refer me to Stripe?",
        "I have Jan as a reference",
        "Introduce me to Jan",
        "Send Jan my resume",
    ],
)
def test_jan_goes_where_no_month_can_stand(question: str) -> None:
    assert "Jan" not in remove_people(question, People.named(["Jan Novak"]))


@pytest.mark.parametrize("number", ["1998", "2015", "2040"])
def test_a_home_in_jane_street_goes(number: str) -> None:
    left = redact_address(f"Maya Lindgren\n{number} Jane Street, Pittsburgh, PA 15203")
    assert f"{number} Jane Street" not in left


def test_a_contact_beside_someone_who_is_not_one_goes() -> None:
    left = remove_people("Is Priya & Marta's team hiring?", People.named(["Priya Raman"]))
    assert "Priya" not in left


def test_years_after_idaho_stay() -> None:
    line = "Boise State University | Boise, ID | 2021 - 2022"
    assert transcript_text(line, "Maya Lindgren") == line


@pytest.mark.parametrize(
    "text", ["Investment banks in New York?", "I have product field experience."]
)
def test_a_surname_beside_a_word_of_the_contacts_title_stays(text: str) -> None:
    people = People.named(["Olivia Banks, Investment Analyst", "Drew Field, Product Manager"])
    assert remove_people(text, people) == text


@pytest.mark.parametrize("question", ["Which jobs close in Jan?", "Is the Jan 15 deadline open?"])
def test_the_month_stays(question: str) -> None:
    assert remove_people(question, People.named(["Jan Novak"])) == question


def test_someone_who_lives_at_jane_street_does_not_say_so() -> None:
    assert redact_address("I live at 2040 Jane Street, near the river") == (
        "I live at [address], near the river"
    )
    assert "2025 Jane Street" in redact_address("Summer 2025 Jane Street, Intern")


def test_a_birth_date_right_after_an_id_goes_whole() -> None:
    text = "Name SSN Date of Birth\nMaya Lindgren ***-**-3045 05/18/2004\nCS 101 A"
    left = transcript_text(text, "Maya Lindgren")
    assert not any(part in left for part in ("3045", "2004", "05/18")) and "CS 101 A" in left
