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

"""Spec that narrows ``codemie_sdk.models.integration.Integration`` for IaC documents.

Drops the platform-assigned fields (``id``, ``date``, ``update_date``,
``user_id``) and replaces ``credential_values`` with a list of
``CredentialRefEntry`` so no secret value can ever be embedded in a document.
"""

from typing import Annotated, Any

from pydantic import (
    BaseModel,
    ValidationError,
    ValidatorFunctionWrapHandler,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    field_validator,
    model_validator,
)

from codemie_sdk import RESOURCE_KEYS
from codemie_sdk.models.integration import CredentialTypes, Integration, IntegrationType

from ..credentials import CredentialRef
from ..integration_keys import classify, resource_kind


class CredentialRefEntry(BaseModel):
    """A single credential field, pointing at a secret by reference only."""

    model_config = ConfigDict(extra="forbid")

    key: str
    ref: CredentialRef


_ENTRY_FORMS = ("ref", "value")
_ENTRY_CONFIG = ConfigDict(extra="forbid", hide_input_in_errors=True)


class PointerEntry(BaseModel):
    """A credential field read from an environment variable by reference."""

    model_config = _ENTRY_CONFIG

    key: str
    ref: CredentialRef


class ValueEntry(BaseModel):
    """A harmless credential field written as a plain value."""

    model_config = _ENTRY_CONFIG

    key: str
    value: str | int | float | bool | list[str | int | float | bool]


def _entry_tag(entry: Any) -> str | None:
    """Pick the entry member by which of ref or value is present."""
    for form in _ENTRY_FORMS:
        present = form in entry if isinstance(entry, dict) else hasattr(entry, form)
        if present:
            return form
    return None


IntegrationEntry = Annotated[
    Annotated[PointerEntry, Tag("ref")] | Annotated[ValueEntry, Tag("value")],
    Discriminator(_entry_tag),
]


def _as_dict(entry: Any) -> Any:
    return entry.model_dump() if isinstance(entry, BaseModel) else entry


def _names_ok(key: str, value: Any) -> bool:
    """``assistant_ids`` is a non-empty list of distinct names; others take one name."""
    many = key == "assistant_ids"
    names = value if many else [value]
    return (
        isinstance(value, list) == many
        and bool(names)
        and all(isinstance(n, str) and n for n in names)
        and len(set(names)) == len(names)
    )


def _is_plain(value: Any) -> bool:
    if isinstance(value, list):
        return all(_is_plain(v) for v in value)
    return isinstance(value, str | int | float | bool)


def _as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [value]


def _name(credential_type: Any, alias: str | None, key: Any) -> str:
    kind = getattr(credential_type, "value", credential_type)
    return f"integration type={kind} alias={alias!r} key={key!r}"


class IntegrationSpec(BaseModel):
    """Narrowed, secret-free view of ``Integration``."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    project_name: str | None = None
    alias: str | None = None
    default: bool = False
    is_global: bool | None = False
    credential_type: CredentialTypes
    credential_values: list[IntegrationEntry]
    setting_type: IntegrationType = Field(default=IntegrationType.USER)

    @field_validator("credential_values", mode="before")
    @classmethod
    def _pick_one_form(cls, entries: Any, info: Any) -> Any:
        """Accept instances as dicts and require exactly one of ref or value."""
        if not isinstance(entries, list):
            return entries
        entries = [_as_dict(entry) for entry in entries]
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            used = [form for form in _ENTRY_FORMS if form in entry]
            if len(used) != 1:
                name = _name(
                    info.data.get("credential_type"),
                    info.data.get("alias"),
                    entry.get("key"),
                )
                raise ValueError(
                    f"{name}: set exactly one of ref or value, got {used or 'none'}"
                )
        return entries

    def _resource_type(self) -> Any:
        return next(
            (
                e.value
                for e in self.credential_values
                if isinstance(e, ValueEntry) and e.key == "resource_type"
            ),
            None,
        )

    def resource_refs(self) -> dict[str, tuple[str, list[str]]]:
        """Entry key -> (kind, names) for every entry that names platform resources."""
        allowed = RESOURCE_KEYS.get(self.credential_type, frozenset())
        kind = resource_kind(self.credential_type, self._resource_type())
        if kind is None:
            return {}
        return {
            e.key: (kind, [str(n) for n in _as_list(e.value)])
            for e in self.credential_values
            if isinstance(e, ValueEntry) and e.key in allowed
        }

    @model_validator(mode="after")
    def _check_entries(self) -> "IntegrationSpec":
        """Check each entry against its key (never printing a value)."""
        for entry in self.credential_values:
            if isinstance(entry, ValueEntry):
                name = _name(self.credential_type, self.alias, entry.key)
                self._check_value(entry, name)
        return self

    def _check_value(self, entry: ValueEntry, name: str) -> None:
        kind = classify(self.credential_type, entry.key, entry.value)
        if kind == "plain":
            return
        if kind == "resource":
            self._check_resource(entry, name)
            return
        hints = {
            "secret": "a secret or unknown key cannot take a plain value; use ref",
            "masked": "a masked value cannot be written; use ref",
        }
        raise ValueError(f"{name}: {hints[kind]}")

    def _check_resource(self, entry: ValueEntry, name: str) -> None:
        """A resource key takes the name of one resource, or a list of names."""
        if resource_kind(self.credential_type, self._resource_type()) is None:
            raise ValueError(
                f"{name}: set a resource_type entry (assistant, workflow or "
                "datasource) to say what this key names"
            )
        valid = _names_ok(entry.key, entry.value)
        if not valid:
            many = entry.key == "assistant_ids"
            raise ValueError(
                f"{name}: expected {'a non-empty list of distinct names' if many else 'a name'}"
            )

    @model_validator(mode="after")
    def _check_unique_credential_keys(self) -> "IntegrationSpec":
        """Reject duplicate ``key`` values across ``credential_values`` (CR-010).

        Without this, two entries with the same ``key`` but different
        ``ref``s are accepted silently, leaving which entry
        a downstream consumer resolves for that key ambiguous.
        """
        keys = [entry.key for entry in self.credential_values]
        seen: set[str] = set()
        duplicates = {key for key in keys if key in seen or seen.add(key)}
        if duplicates:
            raise ValueError(
                f"credential_values has duplicate key(s): {sorted(duplicates)!r}"
            )
        return self

    @model_validator(mode="wrap")
    @classmethod
    def _hide_inputs(cls, data: Any, handler: ValidatorFunctionWrapHandler) -> Any:
        """Re-raise validation errors without the raw input, so no value leaks.

        ``hide_input_in_errors`` only covers ``str`` and ``repr``; the error's
        ``json()`` and ``errors()`` would still carry the offending input.
        """
        try:
            return handler(data)
        except ValidationError as exc:
            lines = [
                {
                    "type": e["type"],
                    "loc": e["loc"],
                    "input": "<hidden>",
                    **({"ctx": e["ctx"]} if "ctx" in e else {}),
                }
                for e in exc.errors(include_url=False)
            ]
            raise ValidationError.from_exception_data(
                exc.title, lines, hide_input=True
            ) from None

    @classmethod
    def from_entity(cls, integration: Integration) -> "IntegrationSpec":
        """Narrow a live ``Integration`` into entries.

        A harmless setting keeps its plain value, and a resource key keeps the
        resource it holds (an id, or a name) when ``resource_type`` says what
        kind it is. Everything else (a secret or unknown key, a masked or
        empty value) becomes a reference and its value is never read.

        Uses ``integration.alias`` as the identifier fed to
        ``CredentialRef.from_entity`` for every credential key. An
        alias-less integration with credentials to narrow is rejected
        (CR-006) rather than falling back to a shared literal: two
        different alias-less integrations would otherwise collide onto the
        identical ``CredentialRef``, silently pointing two real secrets at
        the same environment variable. An alias-less integration with no
        credentials to narrow has no identifier to collide over, so it is
        left alone.
        """
        if integration.alias is None and integration.credential_values:
            raise ValueError(
                "IntegrationSpec.from_entity requires an alias to derive "
                "CredentialRefs for a non-empty credential_values; got "
                "alias=None"
            )
        identifier = integration.alias or "integration"
        return cls(
            project_name=integration.project_name,
            alias=integration.alias,
            default=integration.default,
            is_global=integration.is_global,
            credential_type=integration.credential_type,
            credential_values=cls._entries_from(integration, identifier),
            setting_type=integration.setting_type,
        )

    @staticmethod
    def _entries_from(integration: Integration, identifier: str) -> list[Any]:
        """A plain entry for each harmless value, else a pointer."""
        ctype = integration.credential_type
        creds = integration.credential_values
        resource_type = next((c.value for c in creds if c.key == "resource_type"), None)
        has_kind = resource_kind(ctype, resource_type) is not None
        entries: list[Any] = []
        for cred in creds:
            kind = classify(ctype, cred.key, cred.value)
            plain = kind == "plain" and _is_plain(cred.value)
            named = kind == "resource" and has_kind and _names_ok(cred.key, cred.value)
            if plain or named:
                entries.append(ValueEntry(key=cred.key, value=cred.value))
            else:
                ref = CredentialRef.from_entity(identifier, cred.key)
                entries.append(PointerEntry(key=cred.key, ref=ref))
        return entries
