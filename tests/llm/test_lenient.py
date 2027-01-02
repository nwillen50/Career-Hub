"""Small flaws in a model's answer don't lose the answer (CH-283). All data is made up."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from careerhub.llm import LLMRequest, PrivacyTier, Router
from careerhub.llm.fake import FakeProvider
from careerhub.llm.validated import ValidationFailed, complete_validated
from careerhub.modules.jobs.scoring import CriterionScore, ScoreAnswer
from careerhub.modules.jobs.tailoring import TailoringNotes
from careerhub.profile.extract import ProfileFacts

SCORE = '{"criteria": [{"name": "field", "score": 8, "reason": "fits"}], "explanation": "Good."}'


def ask(*replies: str) -> tuple[ScoreAnswer, FakeProvider]:
    model = FakeProvider("m", replies=list(replies))
    request = LLMRequest(prompt="score", tier=PrivacyTier.PUBLIC)
    return complete_validated(Router([model]), request, ScoreAnswer, ["m"]), model


@pytest.mark.parametrize(
    "text",
    [
        "Here is the score:\n\n```json\n%s\n```",
        "Here is the JSON:\n%s",
        "```json\n%s\n```\nLet me know if you want more detail.",
        "Sure! {smile}\n%s\nDone.",
        "The answer is %s",
    ],
)
def test_words_around_the_json_cost_no_second_call(text: str) -> None:
    answer, model = ask(text % SCORE)
    assert answer.criteria[0].score == 8 and len(model.requests) == 1


@pytest.mark.parametrize(
    "text",
    ["", "No.", "{", "Here: " + SCORE[:-20], "[" * 5000 + "{", "{" * 5000, "```json\n```"],
)
def test_an_answer_without_a_whole_object_is_asked_again(text: str) -> None:
    answer, model = ask(text, SCORE)
    assert answer.explanation == "Good." and len(model.requests) == 2
    with pytest.raises(ValidationFailed):
        ask(text, text)


@pytest.mark.parametrize(
    ("odd", "read"),
    [
        ({"awards": None, "gpa": None}, {"awards": [], "gpa": None}),
        ({"awards": "Dean's List"}, {"awards": ["Dean's List"]}),
        ({"skills": ["Python", None, 3, "", {"x": 1}]}, {"skills": ["Python", "3"]}),
        ({"skills": [f"s{n}" for n in range(41)]}, {"skills": [f"s{n}" for n in range(40)]}),
        ({"gpa": "3.87/4.00"}, {"gpa": 3.87}),
        ({"gpa": "3.9 out of 4"}, {"gpa": 3.9}),
        ({"gpa": 3}, {"gpa": 3.0}),
        ({"gpa": "92/100"}, {"gpa": None}),
        ({"gpa": "3.87 (major 3.95)"}, {"gpa": None}),
        ({"gpa": ["3.8"]}, {"gpa": None}),
    ],
)
def test_odd_values_in_a_resume_reading_are_repaired_or_dropped(
    odd: dict[str, Any], read: dict[str, Any]
) -> None:
    facts = ProfileFacts.model_validate(odd)
    assert facts.model_dump(include=set(read)) == read


def test_one_unreadable_entry_does_not_lose_the_others() -> None:
    facts = ProfileFacts.model_validate(
        {
            "experiences": [
                {"role": "Lead", "points": None},
                {"start": "2024"},  # neither a role nor an organization
                {"role": "Intern", "start": 2025, "points": [f"p{n}" for n in range(7)]},
            ],
            "courses": [{"code": 101, "title": "Intro"}, {"title": None}],
            "education": [{"school": "S" * 500, "graduation": 2027}],
        }
    )
    assert [(e.role, e.start, len(e.points)) for e in facts.experiences] == [
        ("Lead", None, 0),
        ("Intern", "2025", 6),
    ]
    assert [(c.code, c.title) for c in facts.courses] == [("101", "Intro")]
    assert len(facts.education[0].school) == 200 and facts.education[0].graduation == "2027"


def test_a_list_with_nothing_readable_is_still_an_error() -> None:
    """Otherwise a wrong format would be saved as an empty resume."""
    for wrong in ({"experiences": [{"title": "Intern"}]}, {"courses": "CS 101"}, []):
        with pytest.raises(ValidationError):
            ProfileFacts.model_validate(wrong)


def test_tailoring_notes_and_scores_are_repaired_too() -> None:
    notes = TailoringNotes.model_validate({"lead_with": list("abcdef"), "gaps": None})
    assert notes.lead_with == list("abcde") and notes.gaps == []
    assert CriterionScore.model_validate({"name": "pay", "score": 7, "reason": None}).reason == ""
    with pytest.raises(ValidationError):
        CriterionScore.model_validate({"name": "pay", "score": None})
