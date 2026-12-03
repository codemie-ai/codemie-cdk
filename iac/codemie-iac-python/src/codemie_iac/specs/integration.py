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

from codemie_sdk import RESOURCE_KEYS, ResourceRef
from codemie_sdk.models.integration import CredentialTypes, Integration, IntegrationType

from ..credentials import CredentialRef
from ..integration_keys import classify


class CredentialRefEntry(BaseModel):
    """A single credential field, pointing at a secret by reference only."""

    model_config = ConfigDict(extra="forbid")

    key: str
    ref: CredentialRef


_ENTRY_FORMS = ("ref", "value", "resource")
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


class ResourceEntry(BaseModel):
    """A credential field naming a platform resource, or a list of them."""

    model_config = _ENTRY_CONFIG

    key: str
    resource: ResourceRef | list[ResourceRef]


def _entry_tag(entry: Any) -> str | None:
    """Pick the entry member by which of ref, value or resource is present."""
    for form in _ENTRY_FORMS:
        present = form in entry if isinstance(entry, dict) else hasattr(entry, form)
        if present:
            return form
    return None


IntegrationEntry = Annotated[
    Annotated[PointerEntry, Tag("ref")]
    | Annotated[ValueEntry, Tag("value")]
    | Annotated[ResourceEntry, Tag("resource")],
    Discriminator(_entry_tag),
]


def _as_dict(entry: Any) -> Any:
    return entry.model_dump() if isinstance(entry, BaseModel) else entry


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
        """Accept instances as dicts and require exactly one of ref/value/resource."""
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
                    f"{name}: set exactly one of ref, value or resource, "
                    f"got {used or 'none'}"
                )
        return entries

    @model_validator(mode="after")
    def _check_entries(self) -> "IntegrationSpec":
        """Check each entry against its key (never printing a value)."""
        resource_type = next(
            (
                e.value
                for e in self.credential_values
                if isinstance(e, ValueEntry) and e.key == "resource_type"
            ),
            None,
        )
        for entry in self.credential_values:
            name = _name(self.credential_type, self.alias, entry.key)
            if isinstance(entry, ValueEntry):
                self._check_value(entry, name)
            elif isinstance(entry, ResourceEntry):
                self._check_resource(entry, name, resource_type)
        return self

    def _check_value(self, entry: ValueEntry, name: str) -> None:
        kind = classify(self.credential_type, entry.key, entry.value)
        if kind == "plain":
            return
        hints = {
            "secret": "a secret or unknown key cannot take a plain value; use ref",
            "masked": "a masked value cannot be written; use ref",
            "resource": "this key names a resource; use resource",
        }
        raise ValueError(f"{name}: {hints[kind]}")

    def _check_resource(
        self, entry: ResourceEntry, name: str, resource_type: Any
    ) -> None:
        allowed = RESOURCE_KEYS.get(self.credential_type, frozenset())
        if entry.key not in allowed:
            raise ValueError(f"{name}: this key cannot name a resource")
        refs = entry.resource if isinstance(entry.resource, list) else None
        if refs is not None and entry.key != "assistant_ids":
            raise ValueError(f"{name}: a list of resources is only for assistant_ids")
        kinds = {r.kind for r in refs} if refs is not None else {entry.resource.kind}
        if self.credential_type == CredentialTypes.MS_TEAMS and kinds != {"assistant"}:
            raise ValueError(f"{name}: resources must be assistants")
        if resource_type is not None and kinds != {resource_type}:
            raise ValueError(f"{name}: resource kind does not match resource_type")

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
        """Narrow a live ``Integration``, never reading any credential value.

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
            credential_values=[
                PointerEntry(
                    key=cred.key,
                    ref=CredentialRef.from_entity(identifier, cred.key),
                )
                for cred in integration.credential_values
            ],
            setting_type=integration.setting_type,
        )
