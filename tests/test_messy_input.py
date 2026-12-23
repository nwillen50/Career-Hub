"""Small flaws in model answers, files, and pasted links are handled, not fatal (bug CH-230)."""

from __future__ import annotations

import time
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from careerhub.cli import main
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import SettingsError, load_settings
from careerhub.core.textfile import decode_text
from careerhub.modules.jobs.careers_page import allowed_address, find_board_in_page
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.greenhouse import html_to_text
from careerhub.modules.jobs.manual import with_scheme
from careerhub.modules.jobs.scoring import ScoreAnswer
from careerhub.profile.documents import read_document
from careerhub.profile.redact import personal_text


@pytest.mark.parametrize(
    "field, value, expected",
    [
        ("deadline", "2027-05", None),  # which day? never guess a deadline
        ("deadline", "", None),
        ("deadline", "2027-06-31", None),
        ("deadline", "2027-05-01T23:59:00Z", date(2027, 5, 1)),
        ("graduation_earliest", "2027-05", date(2027, 5, 1)),
        ("salary_min_usd", 85_000.5, 85_000),
        ("salary_max_usd", "$85,000", 85_000),
        ("salary_max_usd", "competitive", None),
        ("salary_max_usd", -1, None),
        ("salary_max_usd", float("inf"), None),
        ("years_experience_min", 99, None),
        ("years_experience_min", True, None),
        ("locations", None, []),
        ("locations", "Boston, MA", ["Boston, MA"]),
        ("locations", ["Boston, MA", None, 7, " "], ["Boston, MA"]),
        ("required_skills", [f"skill {n}" for n in range(12)], [f"skill {n}" for n in range(10)]),
        ("level", None, "unknown"),
        ("locations", "unknown", []),
        ("locations", ["Not stated", "N/A"], []),
        ("graduation_latest", "2026-12-01 to 2027-06-30", None),
        ("years_experience_min", "1,5", None),
        ("salary_max_usd", "1,250,000", 1_250_000),
        ("salary_max_usd", 10**400, None),
    ],
)
def test_an_odd_optional_value_does_not_lose_the_job(field: str, value: Any, expected: Any) -> None:
    fields = JobFields.model_validate({"remote": "hybrid", field: value})
    assert getattr(fields, field) == expected
    assert fields.remote == "hybrid"


@pytest.mark.parametrize("bad", [{"level": "boss"}, {"locations": {"city": "Boston"}}, ["remote"]])
def test_a_wrong_answer_is_still_an_error_so_the_model_is_asked_again(bad: Any) -> None:
    with pytest.raises(ValidationError):
        JobFields.model_validate(bad)


def test_a_half_point_and_a_long_explanation_keep_the_score() -> None:
    answer = ScoreAnswer.model_validate(
        {"criteria": [{"name": "field", "score": 6.5}], "explanation": "x" * 5000}
    )
    assert answer.criteria[0].score == 7 and len(answer.explanation) == 1500


@pytest.mark.parametrize("score", [10.4, -0.5, 11, "high"])
def test_a_score_out_of_range_is_still_an_error(score: Any) -> None:
    with pytest.raises(ValidationError):
        ScoreAnswer.model_validate(
            {"criteria": [{"name": "field", "score": score}], "explanation": "x"}
        )


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "cp1252", "utf-16", "utf-32"])
def test_an_accented_name_is_removed_whatever_the_resume_encoding(
    tmp_path: Path, encoding: str
) -> None:
    path = tmp_path / "resume.txt"
    path.write_bytes("José Núñez\nPython".encode(encoding))
    text = read_document(path).text
    assert text == "José Núñez\nPython"
    assert "Núñez" not in personal_text(text, "José Núñez", [])


@pytest.mark.parametrize(
    "data",
    [
        "José Núñez\n".encode() + b"\x95 Led team\n",  # one Windows bullet in a UTF-8 file
        "José Núñez ".encode() + "é".encode()[:1],  # cut off in the middle of a letter
        "José Núñez".encode("utf-16") + b"\n",  # one byte too many
        "Łukasz\nJosé Núñez".encode("utf-16-le"),
    ],
)
def test_a_damaged_file_still_has_the_name_removed(tmp_path: Path, data: bytes) -> None:
    path = tmp_path / "resume.txt"
    path.write_bytes(data)
    safe = personal_text(read_document(path).text, "José Núñez", [])
    assert "Jos" not in safe and "ez" not in safe


@pytest.mark.parametrize(
    "name, text, encoding",
    [
        ("José Smith", "José Smith\n• Built\n• Sold\n• Led", "cp1252"),
        ("André Smith", "ANDRÉ\u00a0SMITH", "cp1252"),
        ("André Smith", "ANDRÉ’S PORTFOLIO", "cp1252"),
        ("André Smith", "“ANDRÉ” SMITH", "cp1252"),
        ("José Smith", "José\u00a0– Engineer", "cp1252"),
        ("Šimon Žižek", "Šimon Žižek", "cp1252"),
        ("José Muñoz", "José Muñoz", "mac_roman"),
        ("Lech Wałęsa", "Lech Wałęsa", "cp1250"),
        ("José Muñoz", "Jose Munoz", "ascii"),
        ("Jose Munoz", "José Muñoz", "utf-8"),
        ("Łukasz Żak", "Lukasz Zak", "ascii"),
        ("Søren Strauß", "Soren Strauss", "ascii"),
    ],
)
def test_the_name_is_removed_in_any_encoding_and_with_or_without_accents(
    tmp_path: Path, name: str, text: str, encoding: str
) -> None:
    path = tmp_path / "resume.txt"
    path.write_bytes(text.encode(encoding))
    safe = personal_text(read_document(path).text, name, [])
    assert "[name]" in safe
    for part in name.split():
        assert part[1:3].lower() not in safe.lower().replace("[name]", ""), safe


def test_mixed_encodings_and_other_scripts_are_read() -> None:
    mixed = "José\n".encode() + b"\x95 one\n\x95 two\n" + "Muñoz".encode()
    assert decode_text(mixed) == "José\n• one\n• two\nMuñoz"
    for text in ("Pythonの経験", "proﬁle 😀 Nguyễn", "Иван Петров", "Ștefan Țurcanu", "Ελένη"):
        assert decode_text(text.encode()) == text


def test_similar_words_are_not_taken_for_the_name() -> None:
    kept = "Annual results – 5 roses, Joseph, anne"
    assert personal_text(kept, "Ann José", []) == personal_text(kept, "", [])


def test_windows_text_with_many_accents_is_not_read_as_utf8() -> None:
    text = "Café à Zürich, naïve résumé – “ça va”"
    assert decode_text(text.encode("cp1252")) == text


def test_decoding_never_fails() -> None:
    for data in (b"", b"\xff\xfe\x00", b"\x81\x8d", b"\x00\x00\xfe\xff\x01", bytes(range(256))):
        assert isinstance(decode_text(data), str)


@pytest.mark.parametrize(
    "page",
    [
        '<a href="https://jobs.ashbyhq.com/fireworks.ai/abc">',
        '<a href="https://jobs.ashbyhq.com/The%20Browser%20Company">',
    ],
)
def test_part_of_a_board_name_is_never_reported_as_the_board(page: str) -> None:
    assert find_board_in_page(page).board is None


@pytest.mark.parametrize(
    "page",
    [
        r'{"url":"https:\/\/boards.greenhouse.io\/acme"}',
        '<iframe src="https://boards.greenhouse.io/embed/job_app?for=acme&token=1">',
        '<script src="https://boards.greenhouse.io/embed/job_board/js?b=x&amp;for=acme">',
        "https://jobs.ashbyhq.com/fireworks.ai https://boards.greenhouse.io/acme#jobs",
    ],
)
def test_a_board_is_found_however_the_page_writes_its_address(page: str) -> None:
    board = find_board_in_page(page).board
    assert board is not None and (board.kind, board.token) == ("greenhouse", "acme")


@pytest.mark.parametrize(
    "page",
    [
        "fetch(`https://boards.greenhouse.io/acme`)",
        "Apply at https://boards.greenhouse.io/acme.",
        "(https://boards.greenhouse.io/acme)",
        "https://boards.greenhouse.io/acme; https://boards.greenhouse.io/acme,",
        "{u:https://boards.greenhouse.io/acme}",
    ],
)
def test_a_board_is_found_before_punctuation(page: str) -> None:
    board = find_board_in_page(page).board
    assert board is not None and board.token == "acme"


def test_a_hostile_page_is_searched_quickly() -> None:
    page = "boards.greenhouse.io/embed/job_board?" * 27_000 + "&" * 1000
    started = time.perf_counter()
    assert find_board_in_page(page).board is None
    assert time.perf_counter() - started < 5  # it took 47 seconds before the search was bounded


def test_the_end_of_a_description_is_kept_and_lines_stay_apart() -> None:
    assert html_to_text("We do R&D") == "We do R&D"
    assert html_to_text("<ul><li>Python</li></ul>Benefits: x") == "Python\nBenefits: x"
    assert html_to_text("<tr><td>Salary</td><td>$100k</td></tr>") == "Salary\n$100k"


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    return tmp_path


@pytest.mark.parametrize("raw", [b'{"timezone": "America"}', '{"log_level": "é"}'.encode("cp1252")])
def test_bad_settings_are_a_settings_error(folder: Path, raw: bytes) -> None:
    (folder / "settings.json").write_bytes(raw)
    with pytest.raises(SettingsError):
        load_settings()


def test_an_address_that_cannot_be_read_is_reported(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    link = ["add-job", "https://[abc", "--company", "B", "--title", "T"]
    assert main(link, InMemoryKeyStore()) == 1
    assert "not a web address" in capsys.readouterr().out
    assert allowed_address("https://[abc") == "That is not a web address."


def test_a_pasted_link_without_https_and_an_old_text_file_work(
    folder: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = folder / "posting.txt"
    text.write_bytes("Café engineer".encode("cp1252"))
    link = ["add-job", "linkedin.com/jobs/view/1", "--company", "B", "--title", "T"]
    assert main([*link, "--text-file", str(text)], InMemoryKeyStore()) == 0
    assert "Added #1 T" in capsys.readouterr().out
    assert with_scheme(" linkedin.com/jobs/view/1 ") == "https://linkedin.com/jobs/view/1"
    assert with_scheme("http://example.com") == "http://example.com"
    assert with_scheme("a.example/x?ref=https://b.example").startswith("https://a.example")
