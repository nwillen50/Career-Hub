"""Versioned prompt files, named `<name>_v<version>.md`; changing a prompt means a new version.

Prompts use `{{placeholder}}` markers (not `str.format`, so JSON examples with braces are safe).
Each prompt has tests (`tests/test_prompts.py`) and each result records the version that made it.
"""

from __future__ import annotations

import re
from pathlib import Path

PROMPT_DIR = Path(__file__).parent
_MARKER = re.compile(r"\{\{([a-z_]+)\}\}")


def load_prompt(name: str, version: int) -> str:
    """Return the text of prompt `name` at `version` (raises FileNotFoundError if missing)."""
    return (PROMPT_DIR / f"{name}_v{version}.md").read_text(encoding="utf-8")


#: The lines around text from outside: "=== POSTING END ===". Such text must not have one itself.
_FENCE = re.compile(r"(?<!=)={3,}(\s*[A-Z]+\s+(?:START|END)\s*)={3,}", re.IGNORECASE)


def _without_fences(text: str) -> str:
    """Take the signs off such lines, also the ones that taking them off leaves: "=== === ... "."""
    while (cleaned := _FENCE.sub(r"\1", text)) != text:
        text = cleaned
    return text


def render(template: str, **values: str) -> str:
    """Fill each `{{key}}` in `template` with its value; a marker with no value is an error.

    Values are inserted in one pass, so text inside a value (such as a posting) is never treated
    as a marker. A posting can't end its own block early either: a line like the template's
    "=== POSTING END ===" loses its signs, and what follows stays data (CH-326).
    """
    missing = set(_MARKER.findall(template)) - values.keys()
    if missing:
        raise ValueError(f"The prompt needs values for: {', '.join(sorted(missing))}.")
    safe = {key: _without_fences(value) for key, value in values.items()}
    return _MARKER.sub(lambda match: safe.get(match.group(1), match.group(0)), template)
