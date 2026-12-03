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

"""Export a platform entity as a document."""

from collections.abc import Callable
from typing import Any

from codemie_sdk import ResourceRef
from codemie_sdk.models.integration import CredentialTypes

from .credentials import CredentialRef
from .envelope import Document, DocumentKind
from .integration_keys import classify
from .plan_apply.errors import (
    PLATFORM_ERRORS,
    ApplyError,
    PlatformRejectionError,
    UnresolvedReferenceError,
)
from .plan_apply.guards import SPEC_PROJECT_FIELDS
from .plan_apply.lookup import LIVE_FINDERS, NAME_FOR_ID, name_for_id

__all__ = ["NON_PORTABLE_FIELDS", "export_document", "find_entity_id"]

#: Spec fields an export leaves out, per kind, because they are not part of the
#: entity's definition:
#: - the project field (``SPEC_PROJECT_FIELDS``): ``apply`` takes it from the
#:   target project in ``codemie.yaml`` and refuses a different one;
#: - tied to one live entity: an assistant's ``slug`` is unique per project, so
#:   with it the file could not be applied as a *new* assistant (the platform
#:   derives one from the name and suffixes a clash).
#: Add a field here when it is one of these and the spec still carries it.
NON_PORTABLE_FIELDS: dict[DocumentKind, frozenset[str]] = {
    kind: frozenset({field}) for kind, field in SPEC_PROJECT_FIELDS.items()
}
NON_PORTABLE_FIELDS[DocumentKind.ASSISTANT] |= {"slug"}


def _without_non_portable_fields(
    kind: DocumentKind, raw: dict[str, Any]
) -> dict[str, Any]:
    dropped = NON_PORTABLE_FIELDS.get(kind, frozenset())
    spec = raw.get("spec")
    if not dropped or not isinstance(spec, dict):
        return raw
    return {**raw, "spec": {k: v for k, v in spec.items() if k not in dropped}}


def _label(spec: dict[str, Any], key: str) -> str:
    return f"integration {spec.get('alias')!r} entry {key!r}"


def _pointer(spec: dict[str, Any], key: str) -> dict[str, Any]:
    ref = CredentialRef.from_entity(spec.get("alias") or "integration", key)
    return {"key": key, "ref": ref.root}


def _resource_kind(spec: dict[str, Any]) -> DocumentKind | None:
    """The kind a resource entry names: ``resource_type``, or assistants for
    MS Teams."""
    if spec.get("credential_type") == CredentialTypes.MS_TEAMS.value:
        return DocumentKind.ASSISTANT
    for entry in spec["credential_values"]:
        if entry.get("key") == "resource_type":
            try:
                kind = DocumentKind(entry.get("value"))
            except ValueError:
                return None
            return kind if kind in NAME_FOR_ID else None
    return None


def _lookup_name(
    client: Any, spec: dict[str, Any], key: str, kind: DocumentKind, entity_id: Any
) -> str | None:
    """The name for ``entity_id``; ``None`` only for "not found"."""
    try:
        return name_for_id(client, kind, str(entity_id))
    except PLATFORM_ERRORS as exc:
        raise PlatformRejectionError(
            "export_lookup_failed", kind.value, _label(spec, key), exc
        ) from None
    except Exception as exc:  # noqa: BLE001 - re-raised naming the entry
        raise ApplyError(
            "export_lookup_failed",
            kind.value,
            _label(spec, key),
            f"lookup failed: {type(exc).__name__}",
        ) from None


def _resource_entry(
    client: Any, spec: dict[str, Any], entry: dict[str, Any], warnings: list[str]
) -> dict[str, Any]:
    key = entry["key"]
    kind = _resource_kind(spec)
    value = entry["value"]
    ids = value if isinstance(value, list) else [value]
    if not ids or any(i in (None, "") for i in ids):
        return _pointer(spec, key)
    names = [
        _lookup_name(client, spec, key, kind, i) if kind is not None else None
        for i in ids
    ]
    if kind is None or None in names:
        warnings.append(
            f"{_label(spec, key)}: the named resource was not found on the "
            "platform; exported as a pointer"
        )
        return _pointer(spec, key)
    refs = [ResourceRef(kind=kind.value, name=n).model_dump() for n in names]
    return {"key": key, "resource": refs if isinstance(value, list) else refs[0]}


def _is_scalar(value: Any) -> bool:
    if isinstance(value, list):
        return all(_is_scalar(v) for v in value)
    return isinstance(value, str | int | float | bool)


def _integration_entry(
    client: Any, spec: dict[str, Any], entry: dict[str, Any], warnings: list[str]
) -> dict[str, Any]:
    if "value" not in entry:
        return entry
    credential_type = CredentialTypes(spec["credential_type"])
    kind = classify(credential_type, entry["key"], entry["value"])
    if kind == "plain" and _is_scalar(entry["value"]):
        return {"key": entry["key"], "value": entry["value"]}
    if kind == "resource":
        return _resource_entry(client, spec, entry, warnings)
    return _pointer(spec, entry["key"])


def _rewrite_integration(
    client: Any, raw: dict[str, Any], warnings: list[str]
) -> dict[str, Any]:
    """Plain values, resource names and env pointers for the platform's
    entries, in the platform's order."""
    spec = raw.get("spec")
    if not isinstance(spec, dict) or "credential_type" not in spec:
        return raw
    entries = [_integration_entry(client, spec, e, warnings) for e in _entries(spec)]
    return {**raw, "spec": {**spec, "credential_values": entries}}


def _entries(spec: dict[str, Any]) -> list[dict[str, Any]]:
    return list(spec.get("credential_values") or [])


#: kind -> post-step over the raw exported document; other kinds pass through.
_POST_STEPS: dict[
    DocumentKind, Callable[[Any, dict[str, Any], list[str]], dict[str, Any]]
] = {DocumentKind.INTEGRATION: _rewrite_integration}


def export_document(
    client: Any,
    kind: DocumentKind | str,
    entity_id: str,
    warnings: list[str] | None = None,
) -> Document:
    """Fetch entity ``entity_id`` of ``kind`` and parse it into a ``Document``.

    Fields in ``NON_PORTABLE_FIELDS`` are dropped before parsing, so the
    document applies as a new entity without clashing with the original.
    An integration's entries are rewritten as plain values, resource names or
    env pointers; a resource that no longer exists adds a line to ``warnings``.
    """
    kind = DocumentKind(kind)
    raw = client.export.export(kind.value, entity_id)
    post = _POST_STEPS.get(kind)
    if post is not None:
        raw = post(client, raw, warnings if warnings is not None else [])
    return Document.model_validate(_without_non_portable_fields(kind, raw))


def find_entity_id(
    client: Any, project: str, kind: DocumentKind | str, alias: str
) -> str:
    """The id of the one ``kind`` entity called ``alias`` in ``project``.

    Raises ``UnresolvedReferenceError`` when none or several match; the
    several case lists their ids so the caller can pick one with ``--id``.
    """
    kind = DocumentKind(kind)
    matches = LIVE_FINDERS[kind](client, project, alias)
    if len(matches) == 1:
        return str(matches[0].id)
    reason = f"no {kind.value} named {alias!r} in project {project!r}"
    if matches:
        ids = ", ".join(str(m.id) for m in matches)
        reason = (
            f"{len(matches)} {kind.value} entities named {alias!r} in project "
            f"{project!r}; use --id with one of: {ids}"
        )
    raise UnresolvedReferenceError("unresolved_reference", kind.value, alias, reason)
