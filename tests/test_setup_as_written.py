"""The setup guide, the example files and the messages, taken word for word (CH-364). Made up."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from careerhub.core.migrate import migrate
from careerhub.core.secrets import InMemoryKeyStore
from careerhub.core.settings import Settings, SettingsError, load_settings
from careerhub.core.storage import open_database
from careerhub.pipeline import run_nightly
from careerhub.profile.files import ProfileFileError, load_preferences
from careerhub.profile.inputs import find_resume
from careerhub.profile.models import HardConstraints, PlanSettings, Preferences, Timeline
from careerhub.profile.readiness import set_scoring

ROOT = Path(__file__).parents[1]
EXAMPLES = ROOT / "docs" / "examples"
NOW = datetime(2026, 12, 28, 7, 0, tzinfo=UTC)


@pytest.mark.parametrize("how", ["locations emptied", "every rule deleted"])
def test_the_example_rules_can_be_emptied_as_their_comments_say(tmp_path: Path, how: str) -> None:
    """ "Leave locations empty for anywhere" and "delete the lines you don't need"."""
    text = (EXAMPLES / "preferences.yaml").read_text(encoding="utf-8")
    if how == "locations emptied":
        text = text.replace('locations: ["Boston, MA", "New York, NY"]', "locations:")
    else:
        start = text.index("  # A job that breaks")
        text = text[:start] + text[text.index("# Two-letter codes") :]
    path = tmp_path / "preferences.yaml"
    path.write_text(text, encoding="utf-8")
    preferences = load_preferences(path)
    assert preferences is not None
    assert preferences.hard_constraints.locations == []


def test_the_whole_latex_folder_can_be_put_in_the_resume_folder(tmp_path: Path) -> None:
    """setup.md, step 4: "For LaTeX, the whole folder, with the main file named `main.tex`"."""
    folder = tmp_path / "resume" / "My Resume"
    (folder / "sections").mkdir(parents=True)
    (folder / "main.tex").write_text("\\input{sections/work}", encoding="utf-8")
    (folder / "sections" / "work.tex").write_text("Engineer at Acme", encoding="utf-8")
    resume, why = find_resume(tmp_path / "resume")
    assert resume is not None, why


def test_a_setting_written_twice_is_an_error(tmp_path: Path) -> None:
    """model-setup.md, step 2: "or merge it into yours". The 2nd budget silently wins."""
    example = (EXAMPLES / "settings.recommended.json").read_text(encoding="utf-8").strip()
    path = tmp_path / "settings.json"
    path.write_text(example[:-1].rstrip() + ',\n  "monthly_budget_usd": 50\n}', encoding="utf-8")
    with pytest.raises(SettingsError, match="monthly_budget_usd"):
        load_settings(path)


def test_the_note_about_scoring_names_something_when_it_says_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Everything is there; only `hub profile ready` was not run."""
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "profile").mkdir()
    for name in ("profile.md", "preferences.yaml", "rubric.yaml"):
        text = (EXAMPLES / name).read_text(encoding="utf-8").replace("YOUR NAME", "Jane Sample")
        (tmp_path / "profile" / name).write_text(text, encoding="utf-8")
    (tmp_path / "inputs" / "resume").mkdir(parents=True)
    (tmp_path / "inputs" / "resume" / "resume.txt").write_text("Jane Sample, Python")
    set_scoring(False, NOW.date())
    store = InMemoryKeyStore()
    engine = open_database(store)
    migrate(engine)
    monkeypatch.setattr("careerhub.pipeline.ollama_is_running", lambda client=None: False)
    notes = run_nightly(engine, store, Settings(), None, NOW).notes
    assert not any(note.rstrip().endswith("missing:") for note in notes)
    assert any("nothing is missing: run hub profile ready" in note for note in notes)


def test_every_option_is_in_the_profile_readme() -> None:
    """setup.md, step 3: "Every option is in the profile README"."""
    readme = (ROOT / "src/careerhub/profile/README.md").read_text(encoding="utf-8")
    options = [
        name
        for m in (HardConstraints, Timeline, PlanSettings, Preferences)
        for name in m.model_fields
    ]
    assert [name for name in options if name not in readme] == []


def test_an_emptied_day_is_still_a_day_off_and_a_typo_still_an_error(tmp_path: Path) -> None:
    path = tmp_path / "preferences.yaml"
    path.write_text("plan:\n  working_hours:\n    start:\n    weekdays:\n      sun:\n")
    preferences = load_preferences(path)
    assert preferences is not None and preferences.plan.working_hours.for_day("sun") is None
    assert preferences.plan.working_hours.start == "09:00"
    path.write_text("hard_constraints:\n  locatoins:\n")
    with pytest.raises(ProfileFileError, match="locatoins"):
        load_preferences(path)


def test_two_resume_folders_are_not_guessed_between(tmp_path: Path) -> None:
    for name in ("Old", "New"):
        (tmp_path / "resume" / name).mkdir(parents=True)
        (tmp_path / "resume" / name / "main.tex").write_text("text", encoding="utf-8")
    resume, why = find_resume(tmp_path / "resume")
    assert resume is None and why and "No resume file" in why


def test_an_old_copy_is_not_taken_for_a_resume_that_cannot_be_read(tmp_path: Path) -> None:
    (tmp_path / "resume" / "Old versions").mkdir(parents=True)
    (tmp_path / "resume" / "Resume 2027.pages").write_bytes(b"new")
    (tmp_path / "resume" / "Old versions" / "resume-2023.txt").write_text("old", encoding="utf-8")
    resume, why = find_resume(tmp_path / "resume")
    assert resume is None and why and "Pages files can't be read" in why
