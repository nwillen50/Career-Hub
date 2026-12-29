"""Each setting has the effect its description promises (CH-330). Made-up data."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta

import pytest
import test_plan_tab
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_plan_tab import web
from test_today import add_job

from careerhub import cli
from careerhub.core.localtime import user_day
from careerhub.core.models import Job
from careerhub.core.paths import data_dir
from careerhub.core.settings import Settings, save_settings
from careerhub.modules.jobs.applications import mark_ghosted, set_follow_up, track, tracker_rows
from careerhub.modules.jobs.visa import visa_flag
from careerhub.profile.models import Preferences, WorkingHours
from careerhub.web.plan_view import gather_plan
from careerhub.web.shortlist import score_tier
from careerhub.web.today import gather_today
from careerhub.web.tracker_view import follow_up_from_text

session = test_plan_tab.session


def test_a_very_long_ghost_time_does_not_end_the_run(session):
    try:
        days = Settings(ghost_after_days=1_000_000).ghost_after_days
    except ValidationError:
        return  # refused with a message naming the setting is fine too
    assert mark_ghosted(session, days) == 0


def test_a_weekday_with_only_a_start_keeps_the_usual_end():
    prefs = Preferences.model_validate(
        {
            "plan": {
                "working_hours": {
                    "start": "10:00",
                    "end": "18:00",
                    "weekdays": {"sat": {"start": "12:00"}},
                }
            }
        }
    )
    assert prefs.plan.working_hours.for_day("sat")[1].hour == 18


@pytest.mark.parametrize(
    "typo",
    [
        {"preset_overrides": {"claude-hiaku": {"model": "x"}}},
        {"model_routes": {"scores": ["claude-haiku"]}},
    ],
)
def test_a_misspelled_model_or_task_is_refused(typo):
    with pytest.raises(ValidationError):
        Settings.model_validate(typo)


def test_uk_is_the_united_kingdom():
    try:
        rights = Preferences(work_rights=["UK"]).work_rights
    except ValidationError:
        return
    assert visa_flag(None, "London, UK", rights) is None


def test_today_shows_the_bubble_colors(session):
    add_job(session, 1, 90)
    assert "tier-high" in web(session).get("/today").text


def test_a_follow_up_keeps_its_day_when_the_timezone_changes(session):
    add_job(session, 1, 90)
    save_settings(Settings(timezone="America/New_York"))
    app = track(session, session.query(Job).one().id, "applied")
    set_follow_up(session, app.id, follow_up_from_text("2027-03-10"))
    save_settings(Settings(timezone="America/Los_Angeles"))
    assert gather_today(session, datetime(2027, 3, 9, 16, tzinfo=UTC)).follow_ups == []


def test_a_week_of_days_off_is_not_called_no_ranked_jobs(session, capsys):
    add_job(session, 1, 90)
    (data_dir() / "profile").mkdir()
    off = {d: "off" for d in ("mon", "tue", "wed", "thu", "fri", "sat", "sun")}
    (data_dir() / "profile" / "preferences.yaml").write_text(
        json.dumps({"plan": {"working_hours": {"weekdays": off}}})
    )
    cli._plan(session)
    assert "no ranked jobs" not in capsys.readouterr().out


def test_exploration_off_promises_no_pick(session):
    save_settings(Settings(exploration_picks=0))
    assert "Each night Career Hub looks" not in web(session).get("/today").text


@pytest.mark.parametrize("zone", ["America/Los_Angeles", "Pacific/Honolulu", "Asia/Tokyo"])
def test_a_follow_up_stays_on_its_day_in_another_timezone(session: Session, zone: str) -> None:
    save_settings(Settings(timezone="America/New_York"))
    due = follow_up_from_text("2027-03-10")
    save_settings(Settings(timezone=zone))
    assert due is not None and user_day(due) == date(2027, 3, 10)


def test_a_follow_up_is_due_from_the_start_of_its_day(session: Session) -> None:
    add_job(session, 1, 90)
    save_settings(Settings(timezone="America/New_York"))
    application = track(session, session.scalars(select(Job)).one().id, "applied")
    set_follow_up(session, application.id, follow_up_from_text("2027-03-10"))
    early = datetime(2027, 3, 10, 6, tzinfo=UTC)  # 01:00 in New York
    assert [item.overdue_days for item in gather_today(session, early).follow_ups] == [0]
    assert len(tracker_rows(session, "followups_due", now=early)) == 1
    assert tracker_rows(session, "followups_due", now=early - timedelta(hours=2)) == []
    later = gather_today(session, early + timedelta(days=2)).follow_ups
    assert [item.overdue_days for item in later] == [2]


def test_hours_of_one_day_are_filled_in_from_every_day() -> None:
    def day(hours: object) -> object:
        usual = {"start": "06:00", "end": "12:00", "weekdays": {"sat": hours}}
        return WorkingHours.model_validate(usual).for_day("sat")

    assert day({"end": "08:30"}) == (time(6), time(8, 30))
    assert day({"start": "07:00", "end": "20:00"}) == (time(7), time(20))
    assert day("off") is None
    with pytest.raises(ValidationError):
        day("noon")


def test_the_right_to_work_in_the_eu_covers_its_countries() -> None:
    rights = Preferences(work_rights=["US", "EU", "de"]).work_rights
    assert len(rights) == 28 and len(set(rights)) == 28
    assert visa_flag(None, "Berlin, Germany", rights) is None
    assert visa_flag(None, "London, UK", rights) is not None


def test_a_day_that_starts_after_the_usual_end_still_loads() -> None:
    hours = {"start": "09:00", "end": "18:00", "weekdays": {"sat": {"start": "19:00"}}}
    assert WorkingHours.model_validate(hours).for_day("sat") == (time(19), time(21))


def test_a_working_day_that_has_passed_is_not_a_day_off(session: Session) -> None:
    add_job(session, 1, 90)
    (data_dir() / "profile").mkdir()
    off = {day: "off" for day in ("tue", "wed", "thu", "fri", "sat", "sun")}
    (data_dir() / "profile" / "preferences.yaml").write_text(
        json.dumps({"plan": {"working_hours": {"weekdays": off}}})
    )
    view = gather_plan(session, datetime(2026, 10, 20, 2, tzinfo=UTC))  # Monday 22:00
    assert "no working hours are left" in view.unplaced[0]


@pytest.mark.parametrize(
    ("score", "tier"), [(74.6, "high"), (74.4, "mid"), (54.7, "mid"), (54.4, "low")]
)
def test_the_color_matches_the_number_shown(score: float, tier: str) -> None:
    assert score_tier(score) == tier
