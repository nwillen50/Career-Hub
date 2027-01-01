"""What the second review of CH-342 found. Every name, number and place is made up."""

from __future__ import annotations

from pathlib import Path

import docx
import pytest

from careerhub.profile.contact_names import People, remove_people
from careerhub.profile.documents import read_document
from careerhub.profile.redact import personal_text, transcript_text

NAME = "Maya Lindgren"


def word(tmp_path: Path, *tables: list[tuple[str, ...]]) -> str:
    """Write the tables, with an empty paragraph after each, and prepare them for a model."""
    document = docx.Document()
    for rows in tables:
        table = document.add_table(rows=0, cols=len(rows[0]))
        for row in rows:
            for cell, text in zip(table.add_row().cells, row, strict=True):
                cell.text = text
        document.add_paragraph("")
    document.save(str(tmp_path / "t.docx"))
    return transcript_text(read_document(tmp_path / "t.docx").text, NAME)


def asked(contact: str, question: str) -> str:
    return remove_people(question, People.named([contact]))


@pytest.mark.parametrize("ssn", ["XXX-XX-XXXX", "On file", "Not provided"])
def test_birth_date_beside_its_label_below_a_masked_ssn(tmp_path: Path, ssn: str) -> None:
    rows = [("SSN", ssn), ("Date of Birth", "03/14/2004"), ("Major", "Computer Science")]
    sent = word(tmp_path, rows)
    assert "03/14/2004" not in sent
    assert "Major | Computer Science" in sent


def test_the_course_table_after_the_student_table_is_kept(tmp_path: Path) -> None:
    student = [("Name", "Student ID"), ("Lindgren, Maya", "123456")]
    sent = word(tmp_path, student, [("Course", "Grade"), ("CS 101", "A"), ("MATH 221", "B+")])
    assert "123456" not in sent
    assert "CS 101 | A" in sent and "MATH 221 | B+" in sent


def test_an_empty_last_cell_does_not_send_the_id(tmp_path: Path) -> None:
    rows = [("Name", "Student ID", "Date of Birth", "Minor"),
            ("Lindgren, Maya", "123456", "03/14/2004", "")]  # fmt: skip
    sent = word(tmp_path, rows)
    assert "123456" not in sent and "03/14/2004" not in sent


@pytest.mark.parametrize(
    ("contact", "question"),
    [
        ("Jun Wang", "Should I ask Jun for a referral?"),
        ("Jan Kowalski", "Should I email Jan about #1?"),
        ("Jan Kowalski", "Should I reach out to Jan?"),
        ("Jan Kowalski", "Is Jan a good referral?"),
    ],
)
def test_jan_and_jun_are_still_removed(contact: str, question: str) -> None:
    assert contact.split()[0] not in asked(contact, question)


@pytest.mark.parametrize("title", ["Software Engineer", "Data Scientist", "New York"])
def test_a_title_after_a_contacts_name_is_no_name(title: str) -> None:
    posting = f"Job: {title}, New Grad"
    people = People.named([f"Jane Smith, {title}"])
    assert remove_people(posting, people, firsts=False) == posting


@pytest.mark.parametrize(
    ("contact", "question"),
    [
        ("An Nguyen", "Should I ask an engineer there for a referral?"),
        ("My Tran", "How do I tell my recruiter no?"),
        ("To Lam", "I was asked to do a video interview."),
        ("Ai Mori", "Can I ask AI questions in the interview?"),
    ],
)
def test_a_two_letter_name_leaves_words_alone(contact: str, question: str) -> None:
    assert asked(contact, question) == question


@pytest.mark.parametrize(
    "text", ["Address: 48\nGrace Hill Road Apt 3", "123\nMaple Street", "350\n5th Avenue"]
)
def test_an_address_broken_after_its_number_goes(text: str) -> None:
    assert "[address]" in personal_text(text, NAME)


@pytest.mark.parametrize("question", ["Is Priya & her team nice?", "Hi there, Is Priya nice?"])
def test_a_contact_beside_an_ampersand_still_goes(question: str) -> None:
    assert "Priya" not in asked("Priya Raman", question)


def test_the_credits_of_the_next_table_are_kept(tmp_path: Path) -> None:
    student = [("Name", "Student ID"), ("Lindgren, Maya", "123456")]
    sent = word(tmp_path, student, [("Course", "Credits"), ("CS 101", "4"), ("MATH 221", "3")])
    assert "123456" not in sent and "CS 101 | 4" in sent and "MATH 221 | 3" in sent
