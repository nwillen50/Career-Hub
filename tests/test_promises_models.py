"""What may reach a model, and what a model's answer may do (mutation review). All made up."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Job, LLMCacheEntry, Person, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.llm import Destination, LLMRequest, PrivacyTier, PrivacyViolation, Router
from careerhub.llm.cache import ResponseCache
from careerhub.llm.fake import FakeProvider
from careerhub.llm.validated import complete_validated_detailed
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.filters import assess_filters
from careerhub.modules.jobs.scoring import score_job
from careerhub.modules.jobs.tailoring import tailor_job
from careerhub.profile.models import HardConstraints, ProfileDoc
from careerhub.profile.rubric import Criterion, Rubric

DOC = ProfileDoc(name="Jane Sample", skills=["Python"], interests=["ml"])
RUBRIC = Rubric(version=1, criteria=[Criterion(name="field", weight=1, description="Right field")])
SCORE = json.dumps(
    {"criteria": [{"name": "field", "score": 8, "reason": "r"}], "explanation": "Fits."}
)
NOTES = json.dumps({"lead_with": ["Python"], "gaps": [], "resume_suggestions": []})


@pytest.fixture
def session(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Session:
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def job_naming_a_contact(session: Session) -> Job:
    """A posting that names one of the user's contacts as the person to ask."""
    session.add(Person(full_name="Omar Haddad"))
    source = Source(kind="greenhouse", name="s", url="u", status="approved")
    session.add(source)
    session.commit()
    text = "Build data tools. Questions? Write to Omar Haddad."
    store_jobs(session, source, [NormalizedJob("Acme", "1", "Engineer", "u", "Boston", text)])
    job = session.scalars(select(Job)).one()
    assess_filters(session, job, HardConstraints())
    return job


def test_a_contact_named_in_a_posting_is_not_sent_when_scoring(session: Session) -> None:
    job = job_naming_a_contact(session)
    fake = FakeProvider("m", replies=[SCORE])
    assert score_job(session, Router([fake]), job, DOC, RUBRIC, ["m"]) is not None
    assert "Questions? Write to [contact]." in fake.requests[0].prompt


def test_a_contact_named_in_a_posting_is_not_sent_when_tailoring(session: Session) -> None:
    job = job_naming_a_contact(session)
    session.scalars(select(Assessment)).one().fit_score = 80.0
    session.commit()
    fake = FakeProvider("m", replies=[NOTES])
    assert tailor_job(session, Router([fake]), job, DOC, "Built a tool.", ["m"]) is not None
    assert "Questions? Write to [contact]." in fake.requests[0].prompt


def test_a_public_answer_in_the_cache_is_not_an_answer_to_a_personal_question(
    session: Session,
) -> None:
    """The tier is not part of the cache key, so the check must come before the lookup."""
    sessions = session_factory(session.get_bind())
    training = FakeProvider("free", Destination.CLOUD, trains_on_data=True, replies=["cached"])
    router = Router([training], cache=ResponseCache(sessions))
    router.complete(LLMRequest(prompt="same words", tier=PrivacyTier.PUBLIC), "free")
    for tier in (PrivacyTier.PERSONAL, PrivacyTier.SENSITIVE):
        with pytest.raises(PrivacyViolation):
            router.complete(LLMRequest(prompt="same words", tier=tier), "free")


class Word(BaseModel):
    """A minimal answer."""

    word: str


def no_bad_words(answer: Word) -> None:
    """Refuse one answer that fits the schema."""
    if answer.word == "bad":
        raise ValueError("not that word")


def test_an_unusable_answer_is_not_saved_in_the_cache(session: Session) -> None:
    fake = FakeProvider("m", replies=["not json", '{"word": "good"}'])
    router = Router([fake], cache=ResponseCache(session_factory(session.get_bind())))
    request = LLMRequest(prompt="Say a word.", tier=PrivacyTier.PUBLIC)
    complete_validated_detailed(router, request, Word, ["m"], check=no_bad_words)
    saved = session.scalars(select(LLMCacheEntry.response_text)).all()
    assert saved == ['{"word": "good"}']
