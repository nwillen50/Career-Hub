from __future__ import annotations

import pytest
import test_profile_tab
from sqlalchemy.orm import Session
from test_browse import add_job
from test_profile_tab import add_facts, web, write_files

from careerhub.core.paths import data_dir

session = test_profile_tab.session


@pytest.mark.parametrize("path", ["/today", "/browse", "/jobs/1"])
@pytest.mark.parametrize("answer", ["us_citizen", "work_authorized"])
def test_the_rules_form_answer_is_enough_for_no_us_visa_flag(
    session: Session, path: str, answer: str
) -> None:
    folder = data_dir() / "profile"
    folder.mkdir(parents=True)
    (folder / "preferences.yaml").write_text(f"work_authorization: {answer}\n", encoding="utf-8")
    job = add_job(session, 1, 90)
    job.location = "Boston, MA"
    session.commit()
    assert "Needs a work visa for United States" not in web(session).get(path).text


def test_accepting_facts_says_that_jobs_are_scored_again(session: Session) -> None:
    write_files(session)
    add_facts(session)
    page = web(session).get("/profile").text
    assert "score jobs again" in page.split('id="facts-h"')[1]
