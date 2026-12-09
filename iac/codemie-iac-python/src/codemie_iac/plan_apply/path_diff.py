# Copyright 2026 EPAM Systems, Inc. ("EPAM")
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Changed paths of two already-masked, document-shaped configurations.

Used by the text ``plan`` view only: the walk reads the stored values of a
``Difference`` and never changes them.
"""

import json
from collections.abc import Iterator, Mapping
from typing import Any

from .single_apply import _REDACTED, _canon, _project

__all__ = ["ABSENT", "IDENTITY_KEYS", "PATH_DIFF_FIELDS", "changed_paths", "has_masked"]

PATH_DIFF_FIELDS = {"yaml_config"}
IDENTITY_KEYS = {"states": "id"}


class _Absent:
    def __repr__(self) -> str:
        return "ABSENT"


ABSENT = _Absent()

Entry = tuple[str, Any, Any]


_PATH_SYNTAX = frozenset('.[]"')


def _label(key: Any) -> str:
    """A key or state id as one path segment: plain unless it could be read as
    path syntax or is not printable, then quoted (JSON string)."""
    text = str(key)
    plain = text.isprintable() and text.strip() == text and text
    if plain and not _PATH_SYNTAX.intersection(text) and " " not in text:
        return text
    return json.dumps(text)


def _join(prefix: str, key: Any) -> str:
    return f"{prefix}.{_label(key)}" if prefix else _label(key)


def has_masked(value: Any) -> bool:
    """True when a stored value holds the redaction mask anywhere."""
    if isinstance(value, Mapping):
        return any(has_masked(v) for v in value.values())
    if isinstance(value, list):
        return any(has_masked(v) for v in value)
    return value == _REDACTED


def _unique_ids(side: Any, id_key: str) -> bool:
    if not isinstance(side, list):
        return False
    if not all(isinstance(i, Mapping) and id_key in i for i in side):
        return False
    ids = [i[id_key] for i in side]
    return all(isinstance(i, str | int) for i in ids) and len(set(ids)) == len(ids)


def _id_lists(document: Any, live: Any, id_key: str) -> bool:
    return _unique_ids(document, id_key) and _unique_ids(live, id_key)


def _walk_states(path: str, document: list, live: list, id_key: str) -> Iterator[Entry]:
    live_by_id = {s[id_key]: s for s in live}
    seen = set()
    for state in document:
        state_path = f"{path}[{_label(state[id_key])}]"
        seen.add(state[id_key])
        if state[id_key] in live_by_id:
            yield from _walk_mapping(state_path, state, live_by_id[state[id_key]])
        else:
            yield state_path, state, ABSENT
    for state in live:
        if state[id_key] not in seen:
            yield f"{path}[{_label(state[id_key])}]", ABSENT, state
    document_order = [s[id_key] for s in document]
    live_order = [s[id_key] for s in live]
    if document_order != live_order:
        yield f"{path} order", document_order, live_order


def _walk_value(path: str, key: Any, document: Any, live: Any) -> Iterator[Entry]:
    if live is ABSENT:
        if _canon(document) is not None:
            yield path, document, ABSENT
    elif isinstance(document, Mapping) and isinstance(live, Mapping):
        yield from _walk_mapping(path, document, live)
    elif (
        path == key
        and key in IDENTITY_KEYS
        and _id_lists(document, live, IDENTITY_KEYS[key])
    ):
        yield from _walk_states(path, document, live, IDENTITY_KEYS[key])
    elif _canon(document) != _canon(_project(document, live)):
        yield path, document, live


def _walk_mapping(prefix: str, document: Mapping, live: Mapping) -> Iterator[Entry]:
    for key, value in document.items():
        yield from _walk_value(_join(prefix, key), key, value, live.get(key, ABSENT))


def changed_paths(document: Any, live: Any) -> list[Entry] | None:
    """``(path, document, live)`` per changed location, in document order.

    ``None`` means: show the full values (a side is not a mapping, or no
    path was found). Never returns an empty list.
    """
    if not (isinstance(document, Mapping) and isinstance(live, Mapping)):
        return None
    found = list(_walk_mapping("", document, live))
    return found or None
