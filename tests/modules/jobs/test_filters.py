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
from careerhub.modules.jobs.filters import apply_filters, assess_filters, prefilter
from careerhub.profile.eligibility import Eligibility
from careerhub.profile.models import HardConstraints


def job(
    title: str = "Software Engineer", company: str = "Acme", location: str | None = "Boston, MA"
) -> Job:
    return Job(
        company=Company(name=company, name_key=company.lower()),
        title=title,
        location=location,
        structured_fields={},
    )


def test_a_job_with_no_conflicts_passes() -> None:
    result = apply_filters(job(), None, HardConstraints())
    assert result.passed and result.reasons == [] and result.uncertain == []


def test_excluded_company_and_title_words_reject_with_reasons() -> None:
    constraints = HardConstraints(excluded_companies=[" ACME "], excluded_title_words=["senior"])
    result = apply_filters(job("Senior Engineer"), None, constraints)
    assert not result.passed and len(result.reasons) == 2
    assert "excluded list" in result.reasons[0] and "senior" in result.reasons[1]


def test_title_words_match_whole_words_only() -> None:
    constraints = HardConstraints(excluded_title_words=["intern"])
    assert apply_filters(job("Internal Tools Engineer"), None, constraints).passed
    assert not apply_filters(job("Software Intern"), None, constraints).passed


def test_locations_match_by_city_and_reject_others() -> None:
    constraints = HardConstraints(locations=["Boston, MA"], remote_ok=False)
    assert apply_filters(job(location="Boston, Massachusetts"), None, constraints).passed
    rejected = apply_filters(job(location="Austin, TX"), None, constraints)
    assert not rejected.passed and "Austin" in rejected.reasons[0]


def test_remote_jobs_pass_only_when_remote_is_ok() -> None:
    fields = JobFields(remote="remote", locations=["Denver, CO"])
    assert apply_filters(job(), fields, HardConstraints(locations=["Boston, MA"])).passed
    strict = HardConstraints(locations=["Boston, MA"], remote_ok=False)
    assert not apply_filters(job(), fields, strict).passed


def test_extracted_locations_beat_the_listed_one() -> None:
    fields = JobFields(locations=["Boston, MA", "Austin, TX"])
    constraints = HardConstraints(locations=["Austin, TX"], remote_ok=False)
    assert apply_filters(job(location="Boston, MA"), fields, constraints).passed


def test_unknown_facts_pass_and_are_noted_never_dropped() -> None:
    """The step 6 rule: filters never drop a posting on missing information."""
    constraints = HardConstraints(locations=["Boston, MA"], min_salary_usd=90000)
    result = apply_filters(job(location=None), JobFields(), constraints)
    assert result.passed and len(result.uncertain) == 2


def test_salary_below_the_minimum_rejects_but_a_high_top_end_passes() -> None:
    constraints = HardConstraints(min_salary_usd=100_000)
    low = JobFields(salary_min_usd=60_000, salary_max_usd=80_000)
    wide = JobFields(salary_min_usd=60_000, salary_max_usd=120_000)
    assert not apply_filters(job(), low, constraints).passed
    assert apply_filters(job(), wide, constraints).passed


@pytest.fixture
def session(tmp_path: Path) -> Session:
    engine = open_engine(tmp_path / "t.db", new_database_key())
    migrate(engine)
    return session_factory(engine)()


def test_results_are_saved_once_per_job_and_overwritten_on_rerun(session: Session) -> None:
    source = Source(kind="greenhouse", name="s", url="u", status="approved")
    session.add(source)
    session.commit()
    store_jobs(session, source, [NormalizedJob("Acme", "1", "Senior Engineer", "u", "Boston, MA")])
    saved = session.scalars(select(Job)).one()
    first = assess_filters(session, saved, HardConstraints(excluded_title_words=["senior"]))
    assert not first.filter_passed and first.filter_results["reasons"]
    second = assess_filters(session, saved, HardConstraints())
    assert second.id == first.id and second.filter_passed
    assert len(session.scalars(select(Assessment)).all()) == 1


# --- Work modes (CH-85) ----------------------------------------------------------------------


def mode_result(mode: str, place: str, **switches: bool):  # type: ignore[no-untyped-def]
    fields = JobFields(remote=mode, locations=[place])  # type: ignore[arg-type]
    constraints = HardConstraints(locations=["Boston, MA"], **switches)
    return apply_filters(job(location=place), fields, constraints)


@pytest.mark.parametrize("mode", ["remote", "hybrid", "onsite"])
@pytest.mark.parametrize("place", ["Boston, MA", "Denver, CO"])
def test_with_every_switch_on_only_the_location_rule_applies(mode: str, place: str) -> None:
    passed = mode_result(mode, place).passed
    assert passed is (mode == "remote" or place == "Boston, MA")


def test_remote_jobs_pass_from_anywhere_when_remote_is_on_and_fail_when_off() -> None:
    assert mode_result("remote", "Denver, CO").passed
    off = mode_result("remote", "Denver, CO", remote_ok=False)
    assert not off.passed and off.reasons == ["remote, and you turned remote off"]
    assert not mode_result("remote", "Boston, MA", remote_ok=False).passed


def test_hybrid_passes_only_in_your_locations_and_can_be_turned_off() -> None:
    assert mode_result("hybrid", "Boston, MA").passed
    assert not mode_result("hybrid", "Denver, CO").passed
    off = mode_result("hybrid", "Boston, MA", hybrid_ok=False)
    assert off.reasons == ["hybrid, and you turned hybrid off"]
    assert mode_result("hybrid", "Boston, MA", remote_ok=False, onsite_ok=False).passed


def test_onsite_passes_only_in_your_locations_and_can_be_turned_off() -> None:
    assert mode_result("onsite", "Boston, MA").passed
    assert not mode_result("onsite", "Denver, CO").passed
    off = mode_result("onsite", "Boston, MA", onsite_ok=False)
    assert off.reasons == ["onsite, and you turned onsite off"]


def test_one_clear_reason_when_a_mode_is_off_not_two() -> None:
    result = mode_result("hybrid", "Denver, CO", hybrid_ok=False)
    assert result.reasons == ["hybrid, and you turned hybrid off"]


def test_an_unknown_mode_is_never_filtered_on_mode_only_noted_when_a_switch_is_off() -> None:
    quiet = apply_filters(job(), JobFields(), HardConstraints(locations=["Boston, MA"]))
    assert quiet.passed and quiet.uncertain == []
    noted = apply_filters(
        job(), JobFields(), HardConstraints(locations=["Boston, MA"], hybrid_ok=False)
    )
    assert noted.passed and "remote, hybrid, or onsite" in noted.uncertain[0]
    far = apply_filters(
        job(location="Denver, CO"),
        JobFields(),
        HardConstraints(locations=["Boston, MA"], onsite_ok=False),
    )
    assert (
        not far.passed and "outside your locations" in far.reasons[0]
    )  # the location rule still applies


def test_no_extracted_facts_means_unknown_mode() -> None:
    result = apply_filters(job(), None, HardConstraints(onsite_ok=False))
    assert result.passed and "remote, hybrid, or onsite" in result.uncertain[0]


def test_with_no_locations_set_hybrid_and_onsite_pass_anywhere() -> None:
    assert apply_filters(job(), JobFields(remote="hybrid"), HardConstraints()).passed
    assert apply_filters(job(), JobFields(remote="onsite"), HardConstraints()).passed


# --- Looser title and location matching (CH-87) -----------------------------------------------


def titled(title: str, words: list[str]):  # type: ignore[no-untyped-def]
    return apply_filters(job(title), None, HardConstraints(excluded_title_words=words))


@pytest.mark.parametrize("title", ["Software Intern", "INTERN", "Intern, Summer"])
def test_the_exact_word_still_rejects(title: str) -> None:
    assert not titled(title, ["intern"]).passed


@pytest.mark.parametrize(
    ("title", "word", "found"),
    [
        ("Summer Internship", "intern", "internship"),
        ("Engineering Interns", "intern", "interns"),
        ("Sr. Software Engineer", "senior", "sr"),
        ("Sr Engineer", "senior", "sr"),
        ("Jr Developer", "junior", "jr"),
        ("Engineering Mgr", "manager", "mgr"),
        ("Senior Analyst", "sr", "senior"),
    ],
)
def test_stems_and_abbreviations_are_flagged_as_uncertain_not_rejected(
    title: str, word: str, found: str
) -> None:
    result = titled(title, [word])
    assert result.passed, "a loose match must never filter a job out"
    assert any(f"'{found}'" in note and f"'{word}'" in note for note in result.uncertain)


@pytest.mark.parametrize(
    "title", ["Internal Tools Engineer", "International Sales", "Seniority Review"]
)
def test_different_words_that_start_the_same_are_not_matched(title: str) -> None:
    result = titled(title, ["intern", "senior"])
    assert result.passed and result.uncertain == []


@pytest.mark.parametrize(
    ("title", "excluded"),
    [
        ("Machine Learning Engineer", "machine operator"),
        ("Assistant to the President", "vice president"),
        ("President, Vice Media", "vice president"),
        ("Series C Startup Engineer", "C++"),
        ("C Developer", "C#"),
        ("C++ Developer", "C"),
        ("ベッド 販売", "ペット"),
        ("データ Analyst", "データ entry"),
    ],
)
def test_a_title_with_only_part_of_an_excluded_entry_passes(title: str, excluded: str) -> None:
    """CH-224: a phrase is excluded as a phrase, not word by word."""
    assert titled(title, [excluded]).passed


@pytest.mark.parametrize(
    ("title", "excluded"),
    [
        ("Vice President, Sales", "vice president"),
        ("Vice-President of Sales", "Vice  President"),
        ("Senior C++ Developer", "c++"),
        ("Developer (C#)", "C#"),
        ("S\u00e9nior Engineer", "senior"),
        ("Ing\u00e9nieur logiciel", "ing\u00e9nieur"),
        ("Engineer#2", "engineer"),
        ("Sales_Lead", "sales"),
        ("Staff Engineer", "senior, staff"),
        ("Staff Engineer", "senior | staff"),
        ("Senior工程师", "senior"),
        ("Salesforce™ Developer", "salesforce"),
        ("Engineer², Platform", "engineer"),
        ("Intern# 1234", "intern"),
        ("C#Developer", "c#"),
        ("C♯ Developer", "c#"),
        ("CI/CD Engineer", "CI/CD"),
        ("Part\u2013Time Cashier", "part-time"),
        ("Engineer (Contract)", "engineer (contract)"),
    ],
)
def test_a_whole_excluded_entry_still_rejects(title: str, excluded: str) -> None:
    result = titled(title, [excluded])
    assert not result.passed
    assert "excluded word(s)" in result.reasons[0]


def test_a_loose_form_inside_a_phrase_is_flagged_not_rejected() -> None:
    result = titled("Machine Operators, Night Shift", ["machine operator"])
    assert result.passed
    assert any("'machine operators'" in note for note in result.uncertain)


@pytest.mark.parametrize(
    "title", ["Software Engineer, Data (Entry Level)", "Software Engineer, Data / Entry Level"]
)
def test_a_phrase_split_by_punctuation_is_flagged_not_rejected(title: str) -> None:
    result = titled(title, ["data entry"])
    assert result.passed
    assert any("'data entry'" in note for note in result.uncertain)


def test_a_huge_title_is_checked_quickly() -> None:
    assert titled("data " * 100_000, ["data " * 5_000 + "x", "senior"]).passed


def test_blank_and_symbol_only_entries_exclude_nothing() -> None:
    assert titled("Software Engineer", ["", "  ", "!!", "-"]).passed


def test_an_exact_hit_and_a_loose_hit_are_reported_separately() -> None:
    result = titled("Sr. Intern", ["intern", "senior"])
    assert not result.passed and "intern" in result.reasons[0]
    assert any("'sr'" in note for note in result.uncertain)


@pytest.mark.parametrize(
    ("wanted", "place"),
    [
        ("New York, NY", "NYC"),
        ("New York, NY", "Manhattan, NY"),
        ("New York, NY", "Brooklyn"),
        ("San Francisco, CA", "SF, CA"),
        ("San Francisco, CA", "Bay Area"),
        ("Washington, DC", "Washington, D.C."),
        ("Washington, DC", "DC Metro"),
    ],
)
def test_common_metro_names_match_the_wanted_city(wanted: str, place: str) -> None:
    constraints = HardConstraints(locations=[wanted], remote_ok=False)
    assert apply_filters(job(location=place), None, constraints).passed


def test_aliases_match_whole_words_only() -> None:
    constraints = HardConstraints(locations=["San Francisco, CA"], remote_ok=False)
    assert not apply_filters(job(location="Sfax, Tunisia"), None, constraints).passed
    ny = HardConstraints(locations=["New York, NY"], remote_ok=False)
    assert not apply_filters(job(location="Anycity, LA"), None, ny).passed


def test_your_own_aliases_are_added_to_the_built_in_ones() -> None:
    constraints = HardConstraints(
        locations=["Boston, MA"],
        remote_ok=False,
        location_aliases={"Boston, MA": ["Beantown", "Seaport"]},
    )
    assert apply_filters(job(location="Seaport District"), None, constraints).passed
    assert not apply_filters(job(location="Denver, CO"), None, constraints).passed


def test_the_plain_city_substring_check_is_unchanged() -> None:
    constraints = HardConstraints(locations=["Boston, MA"], remote_ok=False)
    assert apply_filters(job(location="Greater Boston Area"), None, constraints).passed


def _stored(session: Session, title: str, location: str | None, company: str = "Acme") -> Job:
    source = session.scalars(select(Source)).first()
    if source is None:
        source = Source(kind="greenhouse", name="s", url="u", status="approved")
        session.add(source)
        session.commit()
    store_jobs(session, source, [NormalizedJob(company, title, title, "u", location)])
    return session.scalars(select(Job).where(Job.title == title)).one()


def test_prefilter_rules_out_an_excluded_title_before_any_model_reads_it(session: Session) -> None:
    saved = _stored(session, "Senior Engineer", "Boston, MA")
    result = prefilter(session, saved, HardConstraints(excluded_title_words=["senior"]))
    assert result is not None and not result.filter_passed
    assert result.filter_results["prefiltered"] is True


def test_prefilter_rules_out_a_clearly_distant_place(session: Session) -> None:
    saved = _stored(session, "Analyst", "Berlin, Germany")
    assert prefilter(session, saved, HardConstraints(locations=["Boston, MA"])) is not None


@pytest.mark.parametrize(
    "where",
    ["Remote - US", "Hybrid, Paris", "Anywhere", None, "United States", "Multiple Locations", "US"],
)
def test_prefilter_keeps_jobs_that_remote_or_missing_places_could_save(
    session: Session, where: str | None
) -> None:
    saved = _stored(session, "Analyst", where)
    assert prefilter(session, saved, HardConstraints(locations=["Boston, MA"])) is None


def test_prefilter_ignores_salary_and_passes_a_good_job(session: Session) -> None:
    saved = _stored(session, "Analyst", "Boston, MA")
    assert prefilter(session, saved, HardConstraints(min_salary_usd=200_000)) is None


def test_prefilter_keeps_a_bare_city_when_a_country_is_wanted(session: Session) -> None:
    saved = _stored(session, "Analyst", "Munich")
    assert prefilter(session, saved, HardConstraints(locations=["Germany"])) is None


@pytest.mark.parametrize(
    ("listed", "wanted"),
    [
        ("Zürich, Switzerland", "Zurich, Switzerland"),
        ("São Paulo, Brazil", "Sao Paulo, Brazil"),
        ("Montréal, QC", "Montreal, QC"),
        ("Zurich, Switzerland", "Zürich, Switzerland"),
    ],
)
def test_prefilter_ignores_accents_when_matching_places(
    session: Session, listed: str, wanted: str
) -> None:
    saved = _stored(session, "Analyst", listed)
    assert prefilter(session, saved, HardConstraints(locations=[wanted])) is None


@pytest.mark.parametrize(
    ("listed", "wanted"),
    [
        ("Saint Louis, MO", "St. Louis, MO"),
        ("St Louis, MO", "St. Louis, MO"),
        ("St. Paul, MN", "Saint Paul, MN"),
        ("Ft. Worth, TX", "Fort Worth, TX"),
        ("Winston Salem, NC", "Winston-Salem, NC"),
        ("Coeur d\u2019Alene, ID", "Coeur d'Alene, ID"),
        ("Bos\u200bton, MA", "Boston, MA"),
        ("St.Louis, MO", "St. Louis, MO"),
        ("Coeur d\u2018Alene, ID", "Coeur d'Alene, ID"),
        ("K\u0101ne\u02bbohe, HI", "Kaneohe, HI"),
        ("O Fallon, MO", "O'Fallon, MO"),
        ("St. Johns, NL", "St. John's, NL"),
        ("Winston\u2212Salem, NC", "Winston-Salem, NC"),
        ("Los Angeles, CA", "L.A., CA"),
        ("NYC.Manhattan, NY", "New York, NY"),
        ("L.A., CA", "L.A, CA"),
        ("東京都, 日本", "東京, 日本"),
    ],
)
def test_prefilter_accepts_other_spellings_of_a_wanted_city(
    session: Session, listed: str, wanted: str
) -> None:
    saved = _stored(session, "Analyst", listed)
    assert prefilter(session, saved, HardConstraints(locations=[wanted])) is None


@pytest.mark.parametrize(
    ("listed", "wanted"),
    [
        ("Saint Paul, MN", "St. Louis, MO"),
        ("Fort Wayne, IN", "Ft. Worth, TX"),
        ("Stamford, CT", "St. Louis, MO"),
        ("Dallas, TX", "L.A., CA"),
        ("Atlanta, GA", "LA, CA"),
    ],
)
def test_prefilter_still_rules_out_a_different_city(
    session: Session, listed: str, wanted: str
) -> None:
    saved = _stored(session, "Analyst", listed)
    assert prefilter(session, saved, HardConstraints(locations=[wanted])) is not None


def test_an_alias_still_matches_after_an_apostrophe() -> None:
    limits = HardConstraints(
        locations=["Barcelona, Spain"], location_aliases={"Barcelona, Spain": ["Hospitalet"]}
    )
    assert apply_filters(job(location="L'Hospitalet de Llobregat, Spain"), None, limits).passed


def test_prefilter_clears_a_rejection_the_full_filters_saved(session: Session) -> None:
    """With no model set up, `assess_filters` rejects unread jobs; that must not stick either."""
    saved = _stored(session, "Analyst", "Dallas, TX")
    assert not assess_filters(
        session, saved, HardConstraints(locations=["Boston, MA"])
    ).filter_passed
    assert prefilter(session, saved, HardConstraints()) is None
    assert session.scalars(select(Assessment)).one().filter_passed


@pytest.mark.parametrize(
    "hostile",
    [
        "",
        "(" * 5000,
        "A" * 200_000 + ", MA",
        "Boston, MA\x00‮<script>alert(1)</script>",
        "((((a+)+)+)+)+$, ZZ",
        "́́́, MA",
    ],
)
def test_filters_survive_hostile_listed_locations(hostile: str) -> None:
    constraints = HardConstraints(
        locations=["Boston, MA", "(x+)+"], excluded_title_words=["senior"]
    )
    result = apply_filters(job(title="Senior (x+)+ ‮ Engineer", location=hostile), None, constraints)
    assert isinstance(result.passed, bool)


@pytest.mark.parametrize(
    ("low", "high"),
    [(None, 45), (None, 120), (40, 45), (None, 0), (120_000, 12_000), (120_000, 80_000)],
)
def test_pay_that_cannot_be_a_yearly_range_is_uncertain_not_rejected(
    low: int | None, high: int
) -> None:
    """CH-225: a model may return hourly pay, thousands, or a range that contradicts itself."""
    fields = JobFields(salary_min_usd=low, salary_max_usd=high)
    result = apply_filters(job(), fields, HardConstraints(min_salary_usd=90_000))
    assert result.passed
    assert any("pay" in note for note in result.uncertain)


def test_a_believable_low_yearly_range_still_rejects() -> None:
    fields = JobFields(salary_min_usd=30_000, salary_max_usd=40_000)
    assert not apply_filters(job(), fields, HardConstraints(min_salary_usd=90_000)).passed


def test_a_graduation_window_that_ends_before_it_starts_is_uncertain() -> None:
    fields = JobFields(graduation_earliest=date(2028, 1, 1), graduation_latest=date(2026, 1, 1))
    result = apply_filters(
        job(), fields, HardConstraints(), Eligibility(graduation=date(2027, 5, 1))
    )
    assert result.passed
    assert any("graduation window" in note for note in result.uncertain)
