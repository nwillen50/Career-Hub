"""Faults seen while rehearsing the update from main (CH-347). Made-up data."""

from __future__ import annotations

import test_plan_tab
import test_proposals
from a11y import check_page
from sqlalchemy.orm import Session
from test_plan_tab import MONDAY
from test_proposals import SALES, post
from test_proposals import web as conversation
from test_today import add_job

from careerhub.core.models import Assessment, Source, utcnow
from careerhub.modules.jobs.applications import track
from careerhub.modules.jobs.scoring import profile_snapshot
from careerhub.modules.plan.kept import keep_plan, kept_blocks
from careerhub.modules.proposals import PreferenceChange, propose
from careerhub.profile.changes import meaningful_changes
from careerhub.profile.extract import ProfileFacts
from careerhub.profile.models import ProfileDoc
from careerhub.web.plan_view import suggest

session = test_proposals.session
planned = test_plan_tab.session


def changes(old: dict[str, list[str]], new: dict[str, list[str]]) -> list[str]:
    return meaningful_changes(old, new, typo_distance=2, free_percent=5)


def test_copying_skills_from_the_resume_into_the_profile_scores_nothing_again() -> None:
    facts = ProfileFacts.model_validate(
        {"skills": ["Rust", "Machine Learning", "SQL"], "awards": ["Robotics prize 2025"]}
    )
    before = profile_snapshot(ProfileDoc(name="Jane Sample"), facts, None)
    copied = ProfileDoc(name="Jane Sample", skills=["rust", "Machine Learning"])
    assert changes(before, profile_snapshot(copied, facts, None)) == []
    new_skill = ProfileDoc(name="Jane Sample", skills=["Go"])
    assert changes(before, profile_snapshot(new_skill, facts, None)) == ["skills: 1 added"]
    other = facts.model_copy(update={"awards": ["Chess prize 2026"]})
    assert changes(before, profile_snapshot(copied, other, None))  # a real change still counts


def test_a_new_project_about_known_skills_still_scores_again() -> None:
    skills = ["Machine Learning", "Project Management", "Research", "Python"]
    point = " ".join(f"built{n}" for n in range(90))
    job = {"role": "Intern", "organization": "Acme", "points": [point]}
    facts = ProfileFacts.model_validate({"skills": skills, "experiences": [job]})
    doc = ProfileDoc(name="Jane Sample", skills=["Python"])
    before = profile_snapshot(doc, facts, None)
    project = {"name": "Research", "description": "Machine learning research in Python, management"}
    richer = ProfileFacts.model_validate(
        {"skills": skills, "experiences": [job], "projects": [project]}
    )
    assert changes(before, profile_snapshot(doc, richer, None))
    all_typed = doc.model_copy(update={"skills": skills})
    assert changes(before, profile_snapshot(all_typed, facts, None)) == []


def test_a_kept_plan_drops_a_job_your_rules_now_hide(planned: Session) -> None:
    jobs = [add_job(planned, n, 90 - n) for n in (1, 2)]
    keep_plan(planned, suggest(planned, MONDAY), utcnow())
    for row in planned.query(Assessment):
        row.filter_passed = False
    planned.commit()
    track(planned, jobs[1].id, "interested")  # chosen all the same: it stays
    states = {b.block.job_id: b.state for b in kept_blocks(planned, utcnow())}
    assert states == {jobs[0].id: "dropped", jobs[1].id: "open"}


def test_a_job_chosen_through_its_other_posting_stays_in_the_plan(planned: Session) -> None:
    first, copy = add_job(planned, 1, 90), add_job(planned, 2, 80)
    keep_plan(planned, suggest(planned, MONDAY), utcnow())
    other = Source(kind="themuse", name="Muse", url="m", status="approved")
    planned.add(other)
    planned.flush()
    copy.duplicate_of_id, copy.dedupe_key, copy.source_id = first.id, first.dedupe_key, other.id
    for row in planned.query(Assessment):
        row.filter_passed = False
    planned.commit()
    track(planned, copy.id, "interested")
    states = {b.block.job_id: b.state for b in kept_blocks(planned, utcnow())}
    assert states[first.id] == "open"


def test_deciding_about_the_last_suggestion_says_so_where_you_land(session: Session) -> None:
    client = conversation(session, "{}")
    first = propose(session, SALES).id
    second = propose(session, PreferenceChange(key="remote_ok", action="set", value=False)).id
    for number, decision, says in ((first, "accept", "Accepted."), (second, "reject", "Declined.")):
        answer = post(client, f"/proposals/{number}/{decision}")
        where, _, anchor = answer.headers["location"].partition("#")
        html = client.get(where).text
        assert f'id="{anchor}"' in html and says in html and check_page(html) == []
    assert "No other suggestion is waiting" in html
    assert 'id="prop-h"' not in client.get("/conversation?done=<b>").text


def test_messages_show_commands_without_backticks(session: Session) -> None:
    html = post(conversation(session, "{}"), "/session/end").text
    assert "<code>hub web</code>" in html and "`" not in html
