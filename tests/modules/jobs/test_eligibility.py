"""Tests for the eligibility filters and lenient matching (CH-113). All data is made up."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from careerhub.core.migrate import migrate
from careerhub.core.models import Assessment, Company, Job, Source
from careerhub.core.secrets import new_database_key
from careerhub.core.storage import open_engine, session_factory
from careerhub.modules.jobs import NormalizedJob, store_jobs
from careerhub.modules.jobs.extract import JobFields
from careerhub.modules.jobs.filters import apply_filters
from careerhub.modules.jobs.scoring import ranked_jobs
from careerhub.profile.eligibility import Eligibility, degree_level, eligibility_from
from careerhub.profile.extract import EducationFact
from careerhub.profile.models import Education, HardConstraints, Preferences, ProfileDoc

ME = Eligibility(highest_degree="bachelor", graduation=date(2027, 5, 1))


def job(title: str = "Engineer") -> Job:
    return Job(
        company=Company(name="Acme", name_key="acme"),
        title=title,
        location="Boston, MA",
        structured_fields={},
    )


def check(fields: JobFields, me: Eligibility = ME):  # type: ignore[no-untyped-def]
    return apply_filters(job(), fields, HardConstraints(), me)


@pytest.mark.parametrize(
    ("text", "level"),
    [
        ("BS CS", "bachelor"),
        ("B.S. Physics", "bachelor"),
        ("Bachelor of Arts", "bachelor"),
        ("M.S. Physics", "master"),
        ("MBA", "master"),
        ("PhD, Optics", "phd"),
        ("Doctor of Philosophy", "phd"),
        ("AAS Nursing", "associate"),
        ("BBA Finance", "bachelor"),
        ("B. S. Computer Science", "bachelor"),
        ("B. Tech, Mechanical", "bachelor"),
        ("Bachelor's/Master's", "master"),
        ("M. Sc. Physics", "master"),
        ("Ph. D. candidate", "phd"),
        ("Computer Science", None),
        ("Certificate", None),
        ("", None),
    ],
)
def test_degree_levels_are_read_from_free_text(text: str, level: str | None) -> None:
    assert degree_level(text) == level


def test_eligibility_uses_the_highest_degree_and_its_graduation_date() -> None:
    doc = ProfileDoc(
        name="J",
        education=[
            Education(school="A", degree="BS CS", graduation=date(2025, 5, 1)),
            Education(school="B", degree="MS Physics", graduation=date(2027, 5, 1)),
        ],
    )
    prefs = Preferences(work_authorization="us_citizen")
    assert eligibility_from(doc, prefs) == Eligibility(
        "master", date(2027, 5, 1), "us_citizen", ("US",)
    )
    assert (
        eligibility_from(doc, None, [EducationFact(school="S", degree="PhD")]).highest_degree
        == "phd"
    )
    assert eligibility_from(ProfileDoc(name="J"), None) == Eligibility()


def test_a_required_degree_above_yours_is_filtered_with_a_reason() -> None:
    result = check(JobFields(degree_required="master"))
    assert (
        not result.passed
        and "requires a master degree; your highest is bachelor" in result.reasons[0]
    )


def test_an_equivalent_experience_clause_makes_it_uncertain_not_filtered() -> None:
    result = check(JobFields(degree_required="master", equivalent_experience_ok="yes"))
    assert result.passed and "equivalent experience" in result.uncertain[0]


@pytest.mark.parametrize("required", ["none", "associate", "bachelor", "unknown"])
def test_degrees_at_or_below_yours_and_unknown_pass_quietly(required: str) -> None:
    result = check(JobFields(degree_required=required))  # type: ignore[arg-type]
    assert result.passed and result.uncertain == []


def test_an_unknown_degree_level_of_yours_never_filters() -> None:
    result = check(JobFields(degree_required="phd"), Eligibility())
    assert result.passed and "isn't known" in result.uncertain[0]


def test_a_graduation_window_that_excludes_you_is_filtered() -> None:
    late = JobFields(graduation_earliest=date(2028, 1, 1), graduation_latest=date(2028, 12, 31))
    early = JobFields(graduation_earliest=date(2025, 1, 1), graduation_latest=date(2026, 12, 31))
    assert "you graduate 2027-05-01" in check(late).reasons[0]
    assert not check(early).passed
    assert check(
        JobFields(graduation_earliest=date(2027, 1, 1), graduation_latest=date(2027, 12, 31))
    ).passed
    assert check(JobFields(graduation_latest=date(2027, 6, 1))).passed  # a one-sided window


def test_a_window_with_an_unknown_graduation_date_is_uncertain() -> None:
    fields = JobFields(graduation_latest=date(2026, 12, 31))
    result = check(fields, Eligibility(highest_degree="bachelor"))
    assert result.passed and "graduation date isn't known" in result.uncertain[0]


def test_citizenship_is_uncertain_until_you_state_your_authorization() -> None:
    fields = JobFields(work_authorization="us_citizen_required")
    unset = check(fields)
    assert unset.passed and "work_authorization" in unset.uncertain[0]
    assert check(fields, Eligibility("bachelor", None, "us_citizen")).passed
    blocked = check(fields, Eligibility("bachelor", None, "needs_sponsorship"))
    assert not blocked.passed and "needs_sponsorship" in blocked.reasons[0]


def test_a_clearance_is_never_a_reason_to_filter() -> None:
    result = check(JobFields(work_authorization="clearance_required"))
    assert result.passed and result.uncertain == ["requires a security clearance"]


@pytest.mark.parametrize("level", ["internship", "new_grad", "entry", "mid", "senior"])
def test_job_level_is_never_a_filter(level: str) -> None:
    assert check(JobFields(level=level)).passed  # type: ignore[arg-type]


def test_degree_field_is_never_a_filter() -> None:
    fields = JobFields(degree_required="bachelor", degree_fields=["Electrical Engineering"])
    assert check(fields).passed


def test_no_extracted_facts_means_no_eligibility_filtering() -> None:
    assert apply_filters(job(), None, HardConstraints(), ME).passed


@pytest.fixture
def session(tmp_path: Path) -> Session:
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def seed(session: Session) -> None:
    source = Source(kind="greenhouse", name="s", url="u", status="approved")
    session.add(source)
    session.commit()
    items = [
        NormalizedJob("Acme", "1", "Summer Intern", "u1", "Boston"),
        NormalizedJob("Acme", "2", "Engineer", "u2", "Boston"),
        NormalizedJob("Acme", "3", "Analyst", "u3", "Boston"),
    ]
    store_jobs(session, source, items)
    levels = {"1": "internship", "2": "entry", "3": "new_grad"}
    scores = {"1": 86.0, "2": 80.0, "3": 78.0}
    for row in session.scalars(select(Job)):
        row.structured_fields = {"fields": {"level": levels[row.external_id]}}
        session.add(
            Assessment(job_id=row.id, filter_passed=True, fit_score=scores[row.external_id])
        )
    session.commit()


def test_the_internship_penalty_changes_the_order_but_never_the_stored_score(
    session: Session,
) -> None:
    seed(session)
    assert [j.title for j, _ in ranked_jobs(session)] == ["Summer Intern", "Engineer", "Analyst"]
    penalised = ranked_jobs(session, internship_penalty=1.0)  # 10 points of 100
    assert [j.title for j, _ in penalised] == ["Engineer", "Analyst", "Summer Intern"]
    scores = {j.title: a.fit_score for j, a in penalised}
    assert scores["Summer Intern"] == 86.0  # the stored score is untouched
    assert [j.title for j, _ in ranked_jobs(session, 1, internship_penalty=1.0)] == ["Engineer"]
    small = ranked_jobs(session, internship_penalty=0.5)  # 5 points: 81 still beats 80
    assert [j.title for j, _ in small][0] == "Summer Intern"


def test_the_new_preference_keys_load_and_are_validated() -> None:
    prefs = Preferences.model_validate(
        {"also_qualified_fields": ["Electrical Engineering"], "internship_rank_penalty": 1}
    )
    assert prefs.also_qualified_fields == ["Electrical Engineering"]
    assert Preferences().internship_rank_penalty == 0 and Preferences().work_authorization is None
    for bad in (
        {"internship_rank_penalty": -1},
        {"internship_rank_penalty": 11},
        {"work_authorization": "maybe"},
    ):
        with pytest.raises(ValueError):
            Preferences.model_validate(bad)


ASSOCIATE = Education(school="Community", degree="Associate of Arts", graduation=date(2025, 5, 1))


@pytest.mark.parametrize(
    "degree", ["Computer Science", "Joint Concentration: Physics", "Economics, minor in Art"]
)
def test_a_degree_that_cannot_be_read_may_be_the_highest(degree: str) -> None:
    """A transfer student became "highest: associate" and lost every new-grad job (CH-284)."""
    senior = Education(school="State", degree=degree, graduation=date(2027, 5, 15))
    me = eligibility_from(ProfileDoc(name="J", education=[senior, ASSOCIATE]), None)
    assert (me.highest_degree, me.graduation) == (None, date(2027, 5, 15))
    posting = JobFields(
        degree_required="bachelor",
        graduation_earliest=date(2027, 1, 1),
        graduation_latest=date(2027, 12, 31),
    )
    assert check(posting, me).passed
    undated = Education(school="State", degree=degree)
    me = eligibility_from(ProfileDoc(name="J", education=[ASSOCIATE, undated]), None)
    assert (me.highest_degree, me.graduation) == (None, None)


def test_schooling_that_is_no_degree_changes_nothing() -> None:
    bachelor = Education(school="State", degree="BS CS", graduation=date(2027, 5, 15))
    others = [
        Education(school="Town", degree="High School Diploma", graduation=date(2023, 6, 1)),
        Education(school="Abroad", degree="Exchange semester"),
        Education(school="Online", degree="Certificate in Data Science"),
    ]
    me = eligibility_from(ProfileDoc(name="J", education=[*others, bachelor]), None)
    assert (me.highest_degree, me.graduation) == ("bachelor", date(2027, 5, 15))


def test_an_unread_degree_in_the_resume_counts_only_below_a_bachelor() -> None:
    fact = EducationFact(school="State", degree="Joint Concentration", graduation="May 2027")
    only_associate = ProfileDoc(name="J", education=[ASSOCIATE])
    me = eligibility_from(only_associate, None, [fact])
    assert (me.highest_degree, me.graduation) == (None, date(2027, 5, 1))
    bachelor = Education(school="State", degree="BS", graduation=date(2027, 5, 15))
    me = eligibility_from(ProfileDoc(name="J", education=[bachelor]), None, [fact])
    assert me.highest_degree == "bachelor"


@pytest.mark.parametrize("authorization", ["us_citizen", "work_authorized"])
def test_someone_who_can_work_in_the_us_keeps_jobs_there(authorization: str) -> None:
    hide = HardConstraints(hide_no_visa_abroad=True)
    refuses = JobFields(locations=["Boston, MA"], visa_sponsorship="no")
    prefs = Preferences.model_validate({"work_authorization": authorization})
    me = eligibility_from(ProfileDoc(name="J"), prefs)
    assert apply_filters(job(), refuses, hide, me).passed
    abroad = JobFields(locations=["Berlin, Germany"], visa_sponsorship="no")
    in_berlin = job()
    in_berlin.location = "Berlin, Germany"  # not the fixture's US office, which would count too
    assert not apply_filters(in_berlin, abroad, hide, me).passed


def test_not_saying_where_you_can_work_hides_nothing() -> None:
    hide = HardConstraints(hide_no_visa_abroad=True)
    refuses = JobFields(locations=["Boston, MA"], visa_sponsorship="no")
    result = apply_filters(job(), refuses, hide, Eligibility())
    assert result.passed and "set work_rights" in result.uncertain[-1]


@pytest.mark.parametrize(
    ("degree", "level"),
    [
        ("B.S. Biology (Pre-Med)", "bachelor"),
        ("B.S. MSE", "bachelor"),
        ("B.S. Computer Science, March 2027", "bachelor"),
        ("M.Arch", "master"),
        ("B.S. and M.Arch.", "master"),
        ("M.S.E. in Robotics", "master"),
        ("MSE in Robotics", "master"),
        ("BSE and MSE in Computer Science", "master"),
        ("BSE/MSE Robotics", "master"),
        ("B.S.E., MSE", "master"),
        ("B.S.E. MSE", "master"),
        ("BSE MSE", "master"),
        ("BA English, MEd Curriculum", "master"),
        ("B.S. in MSE", "bachelor"),
        ("BSE in MSE", "bachelor"),
        ("B.Eng. MSE", "bachelor"),
        ("Bachelor of Science in MSE", "bachelor"),
        ("Bachelor's in MSE", "bachelor"),
        ("BS BIOLOGY, PRE MED", "bachelor"),
        ("BS MED TECH", "bachelor"),
        ("BS Medical Laboratory Science (Med Tech)", "bachelor"),
        ("B.S. Materials Science and Engineering (MSE)", "bachelor"),
        ("BArch, March 2027", "bachelor"),
        ("BS/MS Computer Science", "master"),
    ],
)
def test_letters_that_are_not_a_degree_do_not_raise_it(degree: str, level: str) -> None:
    assert degree_level(degree) == level


def test_a_resume_that_words_the_same_degree_clearly_settles_it() -> None:
    vague = Education(school="State", degree="Computer Science", graduation=date(2027, 5, 15))
    fact = EducationFact(school="state", degree="B.S. in Computer Science", graduation="May 2027")
    me = eligibility_from(ProfileDoc(name="J", education=[vague]), None, [fact])
    assert (me.highest_degree, me.graduation) == ("bachelor", date(2027, 5, 15))
    earlier = fact.model_copy(update={"degree": "Associate of Arts", "graduation": "May 2025"})
    me = eligibility_from(ProfileDoc(name="J", education=[vague]), None, [earlier])
    assert me.highest_degree is None  # another degree from the same school settles nothing


@pytest.mark.parametrize("minor", ["Mathematics Minor", "Undergraduate minor in Math", "Minor: CS"])
def test_a_minor_listed_on_its_own_changes_nothing(minor: str) -> None:
    bachelor = Education(school="State", degree="B.S. CS", graduation=date(2027, 5, 15))
    doc = ProfileDoc(name="J", education=[bachelor, Education(school="State", degree=minor)])
    me = eligibility_from(doc, None)
    assert (me.highest_degree, me.graduation) == ("bachelor", date(2027, 5, 15))


def test_a_resume_degree_profile_md_has_too_settles_no_other_one() -> None:
    first = Education(school="Tufts", degree="B.S. CS", graduation=date(2024, 5, 1))
    second = Education(school="Tufts", degree="Joint Concentration")
    fact = EducationFact(school="Tufts", degree="B.S. Computer Science", graduation="May 2024")
    me = eligibility_from(ProfileDoc(name="J", education=[first, second]), None, [fact])
    assert me.highest_degree is None  # the second may be a master's


def test_a_minor_beside_a_vague_degree_does_not_stop_the_resume_settling_it() -> None:
    vague = [Education(school="State", degree=text) for text in ("Economics", "Minor in Math")]
    fact = EducationFact(school="State", degree="B.A. Economics", graduation="May 2027")
    me = eligibility_from(ProfileDoc(name="J", education=vague), None, [fact])
    assert me.highest_degree == "bachelor"
