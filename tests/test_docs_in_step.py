"""The docs keep up with the code: every setting and every module is written down (CH-226)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from careerhub.core.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "src" / "careerhub"

#: Each README, and the folder of modules its table must list.
READMES = [
    PACKAGE / "README.md",
    *sorted(PACKAGE.glob("*/README.md")),
    *sorted(PACKAGE.glob("modules/*/README.md")),
]


def _table_rows(path: Path) -> list[list[str]]:
    """Return the cells of every table row in a Markdown file."""
    return [
        [cell.strip() for cell in line.strip().strip("|").split("|")]
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.startswith("|")
    ]


def test_settings_page_lists_every_setting_with_its_default() -> None:
    rows = _table_rows(ROOT / "docs" / "settings.md")
    documented = {
        name.group(1): json.loads(row[1].strip("`"))
        for row in rows
        if (name := re.fullmatch(r"`(\w+)`", row[0]))
    }
    assert documented == json.loads(Settings().model_dump_json())


@pytest.mark.parametrize("readme", READMES, ids=lambda path: str(path.parent.relative_to(PACKAGE)))
def test_package_readme_lists_every_module(readme: Path) -> None:
    folder = readme.parent
    modules = {path.stem for path in folder.glob("*.py")}
    if folder == PACKAGE:  # modules/*.py has no README of its own; the package's covers it
        modules |= {f"modules/{path.stem}" for path in folder.glob("modules/*.py")}
    first_cells = " ".join(row[0] for row in _table_rows(readme))
    missing = {m for m in modules if not m.endswith("__init__") and f"`{m}`" not in first_cells}
    assert not missing, f"{readme.relative_to(ROOT)} doesn't list {sorted(missing)}"
