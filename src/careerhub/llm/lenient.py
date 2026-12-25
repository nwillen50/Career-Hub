"""Answers with small flaws: fix or drop the odd value instead of losing the whole answer (CH-283).

Models write null where an empty list belongs, a number where text does, or one item too many. The
answer around it is still good, and asking again costs money and often brings the same flaw back.
`LenientAnswer` repairs such values before validation. What can't be repaired is still an error, so
the model is asked again: a missing required value, or a list in which nothing is readable.
"""

from __future__ import annotations

from typing import Any, get_args, get_origin

from annotated_types import MaxLen
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from pydantic.fields import FieldInfo


class LenientAnswer(BaseModel):
    """Base for what a model answers. Unknown keys are ignored and small flaws are repaired."""

    model_config = ConfigDict(extra="ignore")

    @model_validator(mode="before")
    @classmethod
    def _repair_small_flaws(cls, answer: object) -> object:
        """Repair each stated value that doesn't fit its field, where that is safe."""
        if not isinstance(answer, dict):
            return answer
        fixed = dict(answer)
        for name, field in cls.model_fields.items():
            if name not in fixed:
                continue
            value = _repaired(fixed[name], field)
            if value is None and type(None) not in get_args(field.annotation):
                del fixed[name]  # the default, or an error when the value is required
            else:
                fixed[name] = value
        return fixed


def _repaired(value: Any, field: FieldInfo) -> Any:
    """Return `value` made to fit `field`: text for a number, and nothing too long."""
    limit = next((m.max_length for m in field.metadata if isinstance(m, MaxLen)), None)
    kinds = [kind for kind in get_args(field.annotation) if kind is not type(None)]
    if get_origin(field.annotation) is list:
        return None if value is None else _repaired_list(value, kinds[0], limit)
    if value is not None and (field.annotation is str or kinds == [str]):
        text = _text(value)
        return value if text is None else text[:limit]
    return value


def _repaired_list(value: Any, kind: Any, limit: int | None) -> Any:
    """Return the readable items of a list, or `value` as it is when there are none to keep."""
    items = value if isinstance(value, list) else [value]
    if kind is str:
        kept: list[Any] = [text for item in items if (text := _text(item)) is not None]
    elif isinstance(kind, type) and issubclass(kind, BaseModel):
        kept = [item for item in items if _fits(kind, item)]
    else:
        kept = items
    return kept[:limit] if kept or all(item is None for item in items) else value


def _text(value: Any) -> str | None:
    """Return a stated text or number as text, or None for anything else (also blank text)."""
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return None
    return str(value).strip() or None


def _fits(kind: type[BaseModel], item: Any) -> bool:
    """Say whether `item` is a readable `kind` (after its own repairs)."""
    try:
        kind.model_validate(item)
    except ValidationError:
        return False
    return True
