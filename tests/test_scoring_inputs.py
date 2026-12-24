"""What reaches the scoring model, and when jobs are scored again (CH-285)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select
from test_pipeline import BOARD, EXTRACT, NOW, SETTINGS, env, handler

from careerhub.cli import main
from careerhub.core.models import Assessment
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.storage import session_factory
from careerhub.pipeline import run_nightly, run_refresh
from careerhub.profile.changes import build_snapshot, check
from careerhub.profile.extract import ProfileFacts
from careerhub.profile.facts import MAX_FACTS_CHARS, facts_text
from careerhub.profile.models import ProfileDoc

__all__ = ["env"]  # the fixture

DOC = ProfileDoc(name="Jane Sample")


def night(engine: Any, criterion: str = "field", score: int = 8) -> int:
    """Run one night with a model that gives `score`; return how many jobs were scored."""
    answer = json.dumps(
        {
            "criteria": [{"name": criterion, "score": score, "reason": "r"}],
            "explanation": "Because.",
        }
    )

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "boards-api.greenhouse.io":
            return httpx.Response(200, json=BOARD)
        prompt = json.loads(request.content)["messages"][-1]["content"]
        reply = EXTRACT if "extract structured facts" in prompt else answer
        return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

    client = httpx.Client(transport=httpx.MockTransport(handle))
    return run_nightly(engine, InMemoryKeyStore(), SETTINGS, client, NOW).scored


def scores(engine: Any) -> list[float]:
    """Return every saved score."""
    with session_factory(engine)() as session:
        found = session.scalars(select(Assessment.fit_score))
        return [score for score in found if score is not None]


def full_life() -> ProfileFacts:
    """Return more facts than fit in a prompt: five long jobs and a whole transcript."""
    return ProfileFacts.model_validate(
        {
            "experiences": [
                {
                    "role": f"Intern {n}",
                    "organization": f"Example Robotics {n}",
                    "points": [f"Point {p}: " + "built and tested things " * 5 for p in range(4)],
                }
                for n in range(5)
            ],
            "courses": [
                {"code": f"CS {n}", "title": f"Advanced Topics in Computing {n}", "grade": "A-"}
                for n in range(40)
            ],
            "gpa": 3.8,
            "skills": ["PyTorch", "Rust"],
            "awards": ["Dean's List"],
            "projects": [{"name": "Drone mapper", "description": "SLAM on a quadcopter"}],
        }
    )


def test_a_long_transcript_never_pushes_out_skills_projects_or_awards() -> None:
    text = facts_text(full_life(), DOC)
    assert len(text) <= MAX_FACTS_CHARS
    for wanted in ("PyTorch", "Rust", "Drone mapper. SLAM on a quadcopter", "Dean's List", "3.8"):
        assert wanted in text
    for n in range(5):  # every job is still named, with its points shortened
        assert f"Experience: Intern {n} at Example Robotics {n}. Point 0" in text
    assert "Courses: CS 0 Advanced" in text


def test_hundreds_of_projects_and_jobs_still_fit() -> None:
    facts = full_life().model_copy(
        update={
            "projects": full_life().projects * 40,
            "experiences": full_life().experiences * 8,
            "skills": [f"skill {n}" for n in range(400)],
        }
    )
    text = facts_text(facts, DOC)
    assert len(text) <= MAX_FACTS_CHARS
    assert "More skills: skill 0" in text and "Experience: Intern 0" in text


def test_facts_use_all_the_room_there_is() -> None:
    skills = [f"Laboratory instrument skill {n:02}" for n in range(40)]
    courses = [{"code": f"CS {n}", "title": f"Computing Topic {n}"} for n in range(60)]
    text = facts_text(ProfileFacts.model_validate({"skills": skills, "courses": courses}), DOC)
    assert all(skill in text for skill in skills)  # a third of the limit used to be the most
    assert MAX_FACTS_CHARS - 10 < len(text) <= MAX_FACTS_CHARS  # courses take what is left


def test_the_pages_where_facts_are_reviewed_show_all_of_them() -> None:
    text = facts_text(full_life(), DOC, limit=None)
    assert "Computing 39 (A-)" in text and text.count("Point 3") == 5
    assert "\u2026" not in text


def test_a_criterion_edited_without_a_new_version_scores_jobs_again(env: Any) -> None:
    engine, data = env
    assert night(engine) == 1 and scores(engine) == [80.0]
    assert night(engine) == 0  # nothing changed
    (data / "profile" / "rubric.yaml").write_text(
        "version: 1\ncriteria:\n  - {name: pay, weight: 1, description: d}\n"
    )
    assert night(engine, "pay", 2) == 1
    assert scores(engine) == [20.0]


def test_a_changed_sign_in_a_criterion_scores_jobs_again(env: Any) -> None:
    engine, data = env
    rubric = "version: 1\ncriteria:\n  - {name: field, weight: 1, description: '%s 50 people'}\n"
    (data / "profile" / "rubric.yaml").write_text(rubric % ">")
    night(engine)
    (data / "profile" / "rubric.yaml").write_text(rubric % "<")
    assert night(engine, score=2) == 1


def test_a_refresh_does_not_forget_score_all(
    env: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engine, _ = env
    monkeypatch.setattr("careerhub.cli.open_database", lambda store: engine)
    night(engine)
    main(["score", "--all"], InMemoryKeyStore())
    run_refresh(engine, InMemoryKeyStore(), SETTINGS, handler(), NOW)
    capsys.readouterr()
    main(["profile", "show"], InMemoryKeyStore())
    assert "you asked for it" in capsys.readouterr().out
    assert night(engine, score=3) == 1


def test_score_all_asks_the_model_again(
    env: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engine, _ = env
    monkeypatch.setattr("careerhub.cli.open_database", lambda store: engine)
    night(engine)
    assert main(["score", "--all"], InMemoryKeyStore()) == 0
    main(["profile", "show"], InMemoryKeyStore())
    assert "you asked for it (`hub score --all`)" in capsys.readouterr().out
    assert night(engine, score=3) == 1
    assert scores(engine) == [30.0]  # a new answer, not the saved one
    main(["profile", "show"], InMemoryKeyStore())
    assert "scores stay as they are" in capsys.readouterr().out
    assert night(engine, score=5) == 0


def test_profile_show_says_a_new_rubric_scores_jobs_again(
    env: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    engine, data = env
    monkeypatch.setattr("careerhub.cli.open_database", lambda store: engine)
    night(engine)
    (data / "profile" / "rubric.yaml").write_text(
        "version: 2\ncriteria:\n  - {name: field, weight: 1, description: d}\n"
    )
    main(["profile", "show"], InMemoryKeyStore())
    assert "the scoring rubric changed" in capsys.readouterr().out


def test_a_snapshot_from_before_rubrics_were_kept_does_not_score_everything_again(
    tmp_path: Path,
) -> None:
    path = tmp_path / "snapshot.json"
    lists: tuple[list[str], ...] = ([], ["python"], [], [])
    old = build_snapshot(*lists, about="", facts="")
    first = check(old, 2, 5.0, path=path).epoch
    now = build_snapshot(*lists, about="", facts="", rubric=["version 1", "field 1 d"])
    assert check(now, 2, 5.0, path=path).epoch == first  # the rubric is noted, nothing more
    edited = build_snapshot(*lists, about="", facts="", rubric=["version 1", "pay 1 d"])
    assert check(edited, 2, 5.0, path=path).epoch == first + 1
