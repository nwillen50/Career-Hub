"""Common ways to write a name, address, phone or ID that used to reach a model (CH-266).

Every person, number and address here is made up.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from careerhub.profile.documents import latex_to_text, read_document
from careerhub.profile.extract import build_request
from careerhub.profile.models import ProfileDoc
from careerhub.profile.redact import personal_text, transcript_text

DOC = ProfileDoc(name="Jordan Sampleton")


def prompt_for_latex(folder: Path, line: str) -> str:
    """Return what a model would be sent for a LaTeX resume holding `line`."""
    file = folder / "main.tex"
    file.write_text("\\begin{document}\n" + line + "\n\\end{document}\n", encoding="utf-8")
    return build_request("resume", read_document(file).text, DOC).prompt


@pytest.mark.parametrize(
    ("line", "leaks"),
    [
        (r"\name{Jordan}{Sampleton}", ["Jordan", "Sampleton"]),
        (r"\textbf{Jordan}\textsc{Sampleton}", ["Jordan", "Sampleton"]),
        (r"Jordan~Sampleton", ["Jordan", "Sampleton"]),
        (r"Jordan\ Sample\-ton", ["Jordan", "ton"]),
        (r"\address{12 Main St}{Boston, MA 02134}", ["12 Main", "02134"]),
        (r"\href{tel:6175550142}{617-555-0142}", ["6175550142", "0142"]),
        (r"617~555~0142", ["0142"]),
        (r"(617)\,555--0142", ["0142"]),
        (r"\phone[mobile]{+1~(617)~555~0142}", ["0142"]),
        (r"\url{https://people.example.edu/~jsample7}", ["jsample7"]),
        (r"\href{https://people.example.edu/~jsample7/cv}{Homepage}", ["jsample7"]),
        (r"\href{mailto:jordan@example.com}{jordan@example.com}", ["example.com"]),
    ],
)
def test_latex_arguments_do_not_hide_details(tmp_path: Path, line: str, leaks: list[str]) -> None:
    prompt = prompt_for_latex(tmp_path, line)
    assert not [leak for leak in leaks if leak in prompt]


def test_latex_facts_are_not_run_together_or_lost(tmp_path: Path) -> None:
    text = prompt_for_latex(
        tmp_path,
        "\\resumeSubheading{Tufts University}{Medford}{BS Physics}{May 2027}\n"
        "Built \\href{https://acme.example/x}{Acme Robotics} arm \\\\Python \\\\[2pt]SQL"
        " % a comment \\\\ with a break\nR \\\\% another\n",
    )
    assert "Tufts University Medford BS Physics May 2027" in text
    assert "Acme Robotics arm\nPython\nSQL\nR\n" in text
    assert "comment" not in text and "2pt" not in text and "another" not in text


def test_a_latex_job_entry_keeps_its_employer(tmp_path: Path) -> None:
    entry = r"\cventry{2022--2024}{Software Engineer}{Square}{San Francisco}{}{Built payments}"
    assert "2022--2024 Software Engineer Square San Francisco Built payments" in prompt_for_latex(
        tmp_path, entry
    )


def test_latex_that_reads_as_one_word_stays_one_word() -> None:
    assert latex_to_text(r"Ren\'{e} at Universit\"{a}t") == "René at Universität"
    assert latex_to_text(r"\textbf{Python}, C\#, 40\% faster") == "Python, C#, 40% faster"


@pytest.mark.parametrize(
    "text",
    [
        "350 5th Avenue, Suite 12",
        "200 W 42nd St",
        "100 Oak Ridge Parkway",
        "9 Harvard Square, Apt 3",
        "221B Baker Street",
        "2025 Oak Place",
        "MA 02134",
        "TX 77002-1234",
        "El Paso, TX 88510",
        "Fishers Island, NY 06390",
        "APO AE 09123",
        "FPO AP 96349",
        "12 main street",
        "617 - 555 - 0142",
        "(617)  555-0142",
        "+33 1 42 68 53 00",
        "+61 2 9374 4000",
        "+81 3 1234 5678",
        "+353 1 234 5678",
    ],
)
def test_common_addresses_and_phones_are_removed(text: str) -> None:
    out = personal_text(f"Contact: {text}.", DOC.name)
    assert not any(ch.isdigit() for ch in out), out


@pytest.mark.parametrize(
    "text",
    [
        "SSN: ***-**-6789",
        "SSN XXX-XX-6789",
        "***-**-6789",
        "Student ID: 900 12 3456",
        "DOB: 15MAR2003",
        "DOB: 15-MAR-2003",
        "Date of Birth: March 15,2003",
    ],
)
def test_common_transcript_identifiers_are_removed(text: str) -> None:
    out = transcript_text(text, DOC.name)
    assert not any(ch.isdigit() for ch in out), out


@pytest.mark.parametrize(
    "text",
    [
        "2024 1st Place, Robotics Challenge",
        "Placed 3rd of 120 teams in 2025",
        "Raised throughput +15 20% over 3 months",
        "GPA 3.65/4.0, 2022 - 2026",
        "Led 5 students on the way to a 2nd prize",
        "Built 3 REST services in Python 3.12 and C++ 20",
        "CS 101 Intro to Programming A 4.0  Fall 2023",
        "MATH 220 Linear Algebra B+ 3.3  Spring 2024",
        "Grew revenue from 100 to 250 in 2024",
        "2025 Regional Hackathon First Place",
        "Summer 2024\nSoftware Engineer Intern\nSquare\nBuilt a payments API",
        "2024 Software Engineer, Square",
        "Used 95 Chi Square tests",
        "2023 Times Square Hackathon",
        "Hidden sizes 256 / 512 / 1024",
        "Analyzed 500 wall street earnings calls",
        "CS 18000 Problem Solving A",
        "VA 2100 Drawing I A 4.0",
        "ME 0400 Thermodynamics A 4.0",
        "MA 16100 Plane Analytic Geometry B+",
        "Term GPA 4.0 4.0 3.9 3.9 3.8",
    ],
)
def test_skills_grades_dates_and_awards_stay(text: str) -> None:
    assert personal_text(text, DOC.name) == text
    assert transcript_text(text, DOC.name) == text


def test_courses_after_a_grouped_student_id_stay() -> None:
    out = transcript_text("Student ID: 900 12 3456\nCS 101 Intro A 4.0 Fall 2023", DOC.name)
    assert "3456" not in out and "CS 101 Intro A 4.0 Fall 2023" in out


@pytest.mark.parametrize("next_words", ["2023 Fall Semester", "101 Intro to Programming A"])
def test_what_follows_a_whole_student_id_stays(next_words: str) -> None:
    assert next_words in transcript_text(f"Student ID: 900123456 {next_words}", DOC.name)


@pytest.mark.parametrize(
    "piece", ["1 ", "12a ", "+1 ", "xx ", "*** ", "5th ", "1 a ", "} \\a{", "9-", "\\\\["]
)
def test_long_odd_text_is_quick(piece: str) -> None:
    started = time.perf_counter()
    transcript_text(latex_to_text(piece * 30_000), DOC.name)
    assert time.perf_counter() - started < 10
