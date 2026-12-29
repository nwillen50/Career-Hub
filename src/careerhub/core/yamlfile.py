"""Edit a YAML file the user wrote without losing their comments and layout (CH-180).

Career Hub changes `preferences.yaml` and `rubric.yaml` only when the user accepts a proposal.
Rewriting the file from parsed data would drop comments, blank lines, quoting, and grouping.
`edit_yaml_text` instead loads the original text in ruamel.yaml's round-trip mode, changes only
the keys and items that differ from the new data, and writes it back. Reading stays with PyYAML
(`load_yaml`); ruamel is used only here, for writing.

Safety net: the edited text is parsed again and must equal the new data exactly. If it does not
(or the original cannot be round-tripped), the caller gets a plain dump of the new data instead,
so the change is never wrong, only less tidy.
"""

from __future__ import annotations

import difflib
import io
import json
import re
from collections.abc import Callable, Mapping, MutableMapping
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq
from ruamel.yaml.error import CommentMark, YAMLError
from ruamel.yaml.scalarstring import SingleQuotedScalarString
from ruamel.yaml.tokens import CommentToken


class RepeatedField(yaml.MarkedYAMLError):
    """A field stands in the file twice, so one of the two would be lost (CH-337)."""

    def __init__(self, name: str, mark: yaml.Mark) -> None:
        """Keep the field's `name` and where it stands the second time."""
        super().__init__(problem=f"{name!r} is there twice", problem_mark=mark)
        self.name = name


class _Loader(yaml.SafeLoader):
    """PyYAML's safe loader, except that a time stays text.

    YAML 1.1 reads 17:00 without quotes as 17 x 60 = 1020 (but leaves 09:00 alone), so one missing
    pair of quotes made preferences.yaml unreadable (CH-272).
    """

    def compose_mapping_node(self, anchor: Any) -> yaml.MappingNode:
        """Refuse a field that is written twice: PyYAML keeps the last and drops the first."""
        node: yaml.MappingNode = super().compose_mapping_node(anchor)
        seen: set[str] = set()
        for key, _ in node.value:
            if isinstance(key, yaml.ScalarNode) and key.value != "<<":
                if key.value in seen:
                    raise RepeatedField(key.value, key.start_mark)
                seen.add(key.value)
        return node


def _number_or_time(kind: str) -> Callable[[_Loader, yaml.ScalarNode], Any]:
    """Read a number as PyYAML does, but keep anything with a colon in it as text."""
    read = yaml.SafeLoader.yaml_constructors[f"tag:yaml.org,2002:{kind}"]

    def construct(loader: _Loader, node: yaml.ScalarNode) -> Any:
        return node.value if ":" in node.value else read(loader, node)

    return construct


for _kind in ("int", "float"):
    _Loader.add_constructor(f"tag:yaml.org,2002:{_kind}", _number_or_time(_kind))


def load_yaml(text: str) -> Any:
    """Read YAML the user wrote. Raises `yaml.YAMLError` if it isn't valid."""
    return yaml.load(text, Loader=_Loader)  # a SafeLoader: it builds plain data only


def _indent_style(text: str) -> tuple[int, int, int]:
    """Guess (mapping, sequence, offset) indentation from how the file already writes lists."""
    lines = [
        line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")
    ]
    for before, after in zip(lines, lines[1:], strict=False):
        key = re.match(r"^( *)[^\s#-][^:]*:\s*(#.*)?$", before)
        item = re.match(r"^( *)- ", after)
        if key and item:
            offset = len(item.group(1)) - len(key.group(1))
            if offset > 0:
                return 2, offset + 2, offset
            return 2, 2, 0
    return 2, 2, 0


def _quoted(value: Any) -> Any:
    """Return `value` with quotes on every text that would be read back as something else.

    ruamel writes YAML 1.2, where a bare `no` is text; the reader (1.1) takes it for "false". The
    safety net then gave up the user's comments for a plain rewrite (CH-282).
    """
    if isinstance(value, Mapping):
        return CommentedMap((key, _quoted(item)) for key, item in value.items())
    if isinstance(value, list):
        return CommentedSeq([_quoted(item) for item in value])
    if isinstance(value, str) and "\n" not in value:
        try:
            same = load_yaml(value) == value
        except (yaml.YAMLError, ValueError):  # ruamel quotes what isn't valid on its own
            return value
        return value if same else SingleQuotedScalarString(value)
    return value


def _take_tail(node: Any, key: Any) -> str:
    """Cut off and return the comment lines that follow `node[key]`.

    ruamel keeps them with the value before them, though they are about what comes next.
    """
    value = node[key]
    if isinstance(value, CommentedMap | CommentedSeq) and value and not value.fa.flow_style():
        last = list(value)[-1] if isinstance(value, CommentedMap) else len(value) - 1
        return _take_tail(value, last)
    tokens = node.ca.items.get(key)
    slot = 2 if isinstance(node, CommentedMap) else 0
    if not tokens or tokens[slot] is None:
        return ""
    line, _, tail = tokens[slot].value.partition("\n")
    if line:
        tokens[slot].value = line + "\n"
    else:
        tokens[slot] = None
    return str(tail)


def _give_tail(node: Any, key: Any, tail: str) -> None:
    """Put comment lines after `node[key]` and any that are there."""
    value = node[key]
    if isinstance(value, CommentedMap | CommentedSeq) and value and not value.fa.flow_style():
        last = list(value)[-1] if isinstance(value, CommentedMap) else len(value) - 1
        _give_tail(value, last, tail)
        return
    slot = 2 if isinstance(node, CommentedMap) else 0
    tokens = node.ca.items.setdefault(key, [None] * (4 if slot else 2))
    if tokens[slot] is None:
        tokens[slot] = CommentToken("\n" + tail, CommentMark(0), None)
    else:
        line, _, rest = tokens[slot].value.partition("\n")
        tokens[slot].value = f"{line}\n{rest}{tail}"


def _split_tail(tail: str, column: int) -> tuple[str, str]:
    """Split comment lines into those of the value above them and those of what comes next.

    A line indented deeper than the keys is part of the value: "    # - Chicago" under a list.
    """
    lines = tail.splitlines(keepends=True)
    deeper = [i for i, line in enumerate(lines) if len(line) - len(line.lstrip(" ")) > column]
    cut = max((i + 1 for i in deeper if lines[i].strip()), default=0)
    return "".join(lines[:cut]), "".join(lines[cut:])


def _sync(old: Any, new: Any) -> None:
    """Change `old` (a ruamel mapping or list) in place until it holds the same data as `new`."""
    if isinstance(old, MutableMapping) and isinstance(new, Mapping):
        for key in [k for k in old if k not in new]:
            del old[key]
        for key, value in new.items():
            if key in old and isinstance(old[key], list) and old[key] and value == []:
                tail = _take_tail(old, key)
                notes = old.ca.items  # type: ignore[attr-defined]
                tokens = notes.pop(key, None)  # "key:  # note" goes after the []
                old[key] = CommentedSeq()
                old[key].fa.set_flow_style()
                if tokens and (tokens[1] or tokens[2]):  # above the key, and beside it
                    notes[key] = [None, tokens[1], tokens[2], None]
                if tail:
                    _give_tail(old, key, tail)
            elif key in old and isinstance(old[key], list) and not old[key] and value:
                tail = _take_tail(old, key)  # what comes next stays below the first items
                old[key] = value
                if tail:
                    _give_tail(old, key, tail)
            elif key in old and _same_kind(old[key], value):
                _sync(old[key], value)
            elif key not in old:  # what is written below the last key stays below the new one
                last = list(old)[-1] if isinstance(old, CommentedMap) and old else None
                tail = _take_tail(old, last) if last is not None else ""
                own, tail = _split_tail(tail, old.lc.col if isinstance(old, CommentedMap) else 0)
                if own:
                    _give_tail(old, last, own)
                old[key] = value
                if tail:
                    _give_tail(old, key, tail)
            elif old[key] != value:
                old[key] = value
    elif isinstance(old, list) and isinstance(new, list):
        _sync_list(old, new)


def _sync_list(old: Any, new: list[Any]) -> None:
    """Edit a list by value, so each item keeps its own comment when others come and go.

    Items are matched by equality: an unchanged item is left alone, a removed one is deleted with
    its comment, an added one is inserted, and a changed mapping or list that sits where a
    similar one was is edited in place (so a reweighed rubric criterion keeps its comment).
    """
    matcher = difflib.SequenceMatcher(
        a=[json.dumps(x, sort_keys=True, default=str) for x in old],
        b=[json.dumps(x, sort_keys=True, default=str) for x in new],
        autojunk=False,
    )
    block = bool(old) and bool(new) and not old.fa.flow_style()
    tail = _take_tail(old, len(old) - 1) if block else ""
    for tag, i1, i2, j1, j2 in reversed(matcher.get_opcodes()):
        if tag == "delete":
            after = _take_tail(old, i2 - 1) if block else ""
            del old[i1:i2]
            if after and i1:
                _give_tail(old, i1 - 1, after)
            elif after and old:
                mark = CommentMark(0)
                old.ca.items.setdefault(0, [None, None])[1] = [CommentToken(after, mark, None)]
        elif tag == "insert":
            for offset, value in enumerate(new[j1:j2]):
                old.insert(i1 + offset, value)
        elif tag == "replace":
            for offset in range(min(i2 - i1, j2 - j1)):
                value = new[j1 + offset]
                if _same_kind(old[i1 + offset], value):
                    _sync(old[i1 + offset], value)
                else:
                    old[i1 + offset] = value
            if i2 - i1 > j2 - j1:
                del old[i1 + (j2 - j1) : i2]
            else:
                for offset, value in enumerate(new[j1 + (i2 - i1) : j2]):
                    old.insert(i2 + offset, value)
    if tail:
        _give_tail(old, len(old) - 1, tail)


def _same_kind(a: Any, b: Any) -> bool:
    """Say whether both are mappings or both are lists (so they can be edited in place)."""
    return (isinstance(a, Mapping) and isinstance(b, Mapping)) or (
        isinstance(a, list) and isinstance(b, list)
    )


#: Comments above the line that opens a YAML document: ruamel drops both.
_OPENING = re.compile(r"\A(?:[ \t]*(?:#[^\n]*)?\n)*---[ \t]*\n")


def _flow_lists(node: yaml.Node | None, path: tuple[str, ...] = ()) -> dict[Any, yaml.Node]:
    """Return the `[...]` and `{...}` values of a composed mapping, by the keys that lead there."""
    found: dict[Any, yaml.Node] = {}
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            here = (*path, str(key.value))
            if isinstance(value, yaml.CollectionNode) and value.flow_style:
                found[here] = value
            else:
                found |= _flow_lists(value, here)
    return found


def _keep_flow_comments(original: str, text: str) -> str:
    """Put back each `[...]` with comments inside that the edit didn't change (CH-314).

    ruamel writes such a list on one line, without them.
    """
    now = _flow_lists(yaml.compose(text, Loader=_Loader))
    for path, old in reversed(_flow_lists(yaml.compose(original, Loader=_Loader)).items()):
        before = original[old.start_mark.index : old.end_mark.index]
        new = now.get(path)
        if new is None or "\n" not in before or "#" not in before:
            continue
        after = text[new.start_mark.index : new.end_mark.index]
        try:
            same = load_yaml(before) == load_yaml(after)
        except yaml.YAMLError:  # it names an "&anchor" from elsewhere in the file
            continue
        if same:
            text = text[: new.start_mark.index] + before + text[new.end_mark.index :]
            now = _flow_lists(yaml.compose(text, Loader=_Loader))
    return text


def _plain_dump(new: Mapping[str, Any]) -> str:
    return yaml.safe_dump(dict(new), sort_keys=False, allow_unicode=True)


def edit_yaml_text(original: str | None, new: Mapping[str, Any]) -> str:
    """Return `original` changed to hold `new`, keeping comments, blank lines, and order.

    With no original text (a new file) this is a plain dump.
    """
    if not original or not original.strip():
        return _plain_dump(new)
    if opening := _OPENING.match(original):
        return opening[0] + edit_yaml_text(original[opening.end() :], new)
    try:
        engine = YAML()
        engine.preserve_quotes = True
        engine.width = 4096  # never re-wrap the user's long lines
        mapping, sequence, offset = _indent_style(original)
        engine.indent(mapping=mapping, sequence=sequence, offset=offset)
        document = engine.load(original)
        if document is None:  # only comments so far
            text = f"{original.rstrip()}\n{_plain_dump(new)}"
            return text if load_yaml(text) == load_yaml(_plain_dump(new)) else _plain_dump(new)
        if not isinstance(document, Mapping):
            return _plain_dump(new)
        _sync(document, _quoted(new))
        out = io.StringIO()
        engine.dump(document, out)
        text = _keep_flow_comments(original, out.getvalue())
        if load_yaml(text) != load_yaml(_plain_dump(new)):
            return _plain_dump(new)
    except (YAMLError, yaml.YAMLError, ValueError, TypeError, AttributeError, LookupError):
        return _plain_dump(new)
    return text
