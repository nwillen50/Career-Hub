"""The setup guide and its starter files work as written (CH-245)."""

from __future__ import annotations

import re
import shutil
from pathlib import Path

import pytest

from careerhub.cli import USAGE
from careerhub.profile.files import load_preferences, load_profile_doc
from careerhub.profile.readiness import missing_items
from careerhub.profile.rubric import load_rubric, starter_rubric

DOCS = Path(__file__).resolve().parents[1] / "docs"
EXAMPLES = DOCS / "examples"


def test_the_starter_files_load() -> None:
    doc = load_profile_doc(EXAMPLES / "profile.md")
    preferences = load_preferences(EXAMPLES / "preferences.yaml")
    assert doc is not None and doc.skills and doc.about
    assert preferences is not None and preferences.work_rights == ["US"]
    assert load_rubric(EXAMPLES / "rubric.yaml") == starter_rubric()


def test_scoring_waits_until_the_starter_name_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name is what gets removed from a resume, so a forgotten one must not pass quietly."""
    monkeypatch.setenv("CAREERHUB_DATA_DIR", str(tmp_path))
    (tmp_path / "inputs" / "resume").mkdir(parents=True)
    (tmp_path / "inputs" / "resume" / "resume.txt").write_text("Built a tool.")
    folder = tmp_path / "profile"
    folder.mkdir()
    for name in ("profile.md", "preferences.yaml", "rubric.yaml"):
        shutil.copy(EXAMPLES / name, folder)
    missing = missing_items(None)
    assert len(missing) == 1 and missing[0].startswith("Name:")
    text = (folder / "profile.md").read_text()
    (folder / "profile.md").write_text(text.replace("YOUR NAME", "Jane Sample"))
    assert missing_items(None) == []


def test_every_command_in_the_guide_exists() -> None:
    guide = (DOCS / "setup.md").read_text(encoding="utf-8")
    commands = re.findall(r"uv run hub ([a-z-]+)(?: ([a-z-]+))?", guide)
    assert len(commands) > 8
    for group, word in commands:
        assert re.search(rf"hub {group}\b[^\n]*{word}", USAGE), f"hub {group} {word}"


def test_commands_to_paste_have_no_comments() -> None:
    """The Mac's shell (zsh) reads "# like this" as more words when it is pasted (CH-276)."""
    root = Path(__file__).parents[1]
    for page in (root / "README.md", *sorted((root / "docs").glob("*.md"))):
        for block in re.findall(r"```bash\n(.*?)```", page.read_text(encoding="utf-8"), re.DOTALL):
            assert not re.search(r"(?:^|\s)#", block), f"{page.name}: {block}"
