"""Leaks and over-removal an outside privacy test found. Everyone and everything is made up."""

from __future__ import annotations

import pytest

from careerhub.profile.redact import personal_text, transcript_text


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("Jürgen Müller", "Juergen Mueller"),
        ("Juergen Mueller", "Jürgen Müller"),
        ("Søren Ågård", "Soeren Aagaard"),
    ],
)
def test_a_name_with_an_umlaut_typed_as_two_letters_is_removed(name: str, text: str) -> None:
    assert personal_text(f"{text}\nBuilt a robot", name) == "[name]\nBuilt a robot"


@pytest.mark.parametrize(
    "contact",
    [
        "020 7946 0958",
        "(020) 7946 0958",
        "07911123456",
        "030 12345678",
        "01 42 68 53 00",
        "jsample7@ example.edu",
        "jsample7 @example.edu",
        "jsample7@\nexample.edu",
        "jsample7 [at] example.com",
        "jsample7.eu",
        "jsample7.ch/cv",
    ],
)
def test_contact_details_as_other_countries_and_pdfs_write_them(contact: str) -> None:
    out = personal_text(f"Contact: {contact}", "Jane Sample")
    assert "jsample7" not in out and not any(ch.isdigit() for ch in out), out


@pytest.mark.parametrize("alias", ["Иван", "Νίκος", "علي"])
def test_a_name_in_another_script_does_not_remove_years_and_grades(alias: str) -> None:
    text = "Interned Summer 2024, GPA 3.87, served 15000 users"
    assert personal_text(text, "Ivan Petrov", [alias]) == text
    assert alias not in personal_text(f"I am {alias}.", "Ivan Petrov", [alias])


@pytest.mark.parametrize(
    "text",
    [
        "2023 Supreme Court Intern",
        "2024 Moot Court Champion",
        "Summer 2022 United Way Volunteer",
        "2023 Google Drive API project",
        "Summer 2023 Intern\nSt. Jude Children's Research Hospital",
        "2019 - 2023\nWall Street Journal",
        "CS 101 001 2023 A",
        "C#, ADO.NET, ML.NET",
        "ASP.NET/C#",
        "Socket.io/Redis",
        "Intern @ Acme, 05/23-08/2024",
    ],
)
def test_employers_courses_and_skills_stay(text: str) -> None:
    assert personal_text(text, "Jane Sample") == text
    assert transcript_text(text, "Jane Sample") == text


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("Ana Lopez", "Ran an A/B test"),
        ("Asa Reed", "Worked as a lead"),
        ("Isa Khan", "Python is a skill"),
        ("Noé Martin", "Ranked No 5"),
    ],
)
def test_a_short_name_is_not_found_across_two_words(name: str, text: str) -> None:
    assert personal_text(text, name) == text
    first = name.split()[0]
    assert personal_text(" ".join(first), name) == personal_text(first, name) == "[name]"


def test_house_numbers_that_look_like_years_are_still_addresses() -> None:
    assert personal_text("2019 Main St. Boston", "Jane Sample") == "[address] Boston"


def test_a_birth_date_on_a_resume_is_removed() -> None:
    text = "Date of birth: 14 March 2004\nBuilt a robot in March 2024\nSSN 123-45-6789"
    out = personal_text(text, "Jane Sample")
    assert "2004" not in out and "6789" not in out and "Built a robot in March 2024" in out
