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

"""Create-only, dependency-ordered bulk apply.

``BulkCreator.create_all`` first runs every preflight check
(``PREFLIGHT_CHECKS``: cycles, supported kinds, target project, adapter
support, reference resolution, credential resolution) and only then performs
writes, in dependency order. There is no update, delete or scoped apply, and
only a category is reused: one that already exists is skipped (its id is used
for references); an entity of any other kind whose name or content equals an
existing one is still created. Platform ids are held in memory for the duration of one run only,
and only substituted into request bodies; they are never written anywhere.

Datasource ``create`` returns no id, so ``created_id`` looks the new
datasource up by project and name in the target project and reports its id
(none when the platform does not list it yet). Assistants reference
datasources by ``context`` name (the SDK ``Context`` has no id), but a
workflow agent lists them by id, so resolving such a reference waits a bounded
time for the listing to show the new datasource (code and provider datasources
are indexed in a background task) and fails with a clear error if it never does.

``build_resolved`` (and ``ResolveContext``) are reusable by single-entity
apply: they turn a document's name references and credential refs into the
``resolved`` request-body overrides that ``KindAdapter`` expects.
"""

import logging
import traceback
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, model_serializer

from ..credentials import CredentialRef
from ..envelope import Document, DocumentKind
from ..specs.integration import PointerEntry
from .credentials import (
    MCP_REF_FIELDS,
    EnvCredentialResolver,
    ProviderSecretLookup,
)
from .errors import (
    PLATFORM_ERRORS,
    ApplyError,
    ContractFindings,
    ContractIssueReport,
    DeclinedCreateError,
    FieldError,
    PlatformRejectionError,
    UnresolvedReferenceError,
    scrub,
)
from .existing import existing_category
from .guards import guard_name, guard_project, guard_supported, with_default_project
from .kinds import adapter_for, created_id, save_findings, wants_typed_errors
from .lookup import EntityKey, NameLookup, Reference
from .ordering import EDGE_EXTRACTORS, DependencyGraph, value_edges

_LOG = logging.getLogger(__name__)

__all__ = [
    "PREFLIGHT_CHECKS",
    "BulkCreateReport",
    "BulkCreator",
    "CreatedEntity",
    "FailedEntity",
    "ResolveContext",
    "SkippedEntity",
    "build_resolved",
    "check_adapters",
    "check_credentials",
    "check_cycles",
    "check_projects",
    "check_references",
    "check_supported",
]


class CreatedEntity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: DocumentKind
    name: str
    id: str | None = None
    #: Save-time contract findings of a workflow that opted in; omitted when empty.
    contract: ContractFindings | None = None

    @model_serializer(mode="wrap")
    def _omit_empty_contract(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if self.contract is None or self.contract.is_empty():
            data.pop("contract", None)
        return data


class SkippedEntity(BaseModel):
    """An existing entity that was reused instead of created."""

    model_config = ConfigDict(extra="forbid")

    kind: DocumentKind
    name: str
    id: str
    differing_fields: list[str] = []


class FailedEntity(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: DocumentKind
    name: str
    error_type: str
    reason: str
    structured_errors: list[FieldError] | None = None
    contract_issues: list[ContractIssueReport] | None = None
    #: Findings the platform returned with the rejection; omitted when empty.
    contract: ContractFindings | None = None

    @model_serializer(mode="wrap")
    def _omit_empty_contract_data(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if not data.get("contract_issues"):
            data.pop("contract_issues", None)
        if self.contract is None or self.contract.is_empty():
            data.pop("contract", None)
        return data


class BulkCreateReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    created: list[CreatedEntity]
    skipped: list[SkippedEntity] = []
    failed: FailedEntity | None = None


@dataclass
class ResolveContext:
    """Everything needed to substitute references and credentials in memory."""

    lookup: NameLookup
    credentials: EnvCredentialResolver
    created: dict[EntityKey, str] = field(default_factory=dict)

    def ref(self, kind: DocumentKind, name: str) -> Reference:
        return self.lookup.resolve(kind, name, self.created)

    def ids(self, kind: DocumentKind, names: Iterable[str]) -> list[str]:
        return [self.ref(kind, n).id for n in names]

    def value_ids(
        self,
        kind: DocumentKind,
        values: Iterable[str],
        owner: Document,
        verify_ids: bool = False,
    ) -> list[str]:
        """Platform ids for reference values that may be a name or a raw id.

        Per value: a bundle name wins (even if id-shaped), then a live name in
        the target project, then an id-shaped value passes through; anything
        else (or an ambiguous name) is an ``UnresolvedReferenceError``.
        With ``verify_ids`` an id-shaped value must also exist on the platform.
        """
        return [self._value_id(kind, v, owner, verify_ids) for v in values]

    def _value_id(
        self, kind: DocumentKind, value: str, owner: Document, verify_ids: bool
    ) -> str:
        if self.lookup.in_bundle(kind, value) is not None:
            return self.ref(kind, value).id
        return self._live_or_raw(kind, value, owner, verify_ids)

    def check_value(
        self,
        kind: DocumentKind,
        value: str,
        owner: Document,
        verify_ids: bool = False,
    ) -> None:
        """Preflight twin of ``value_ids``: raises exactly when it would."""
        if self.lookup.in_bundle(kind, value) is None:
            self._live_or_raw(kind, value, owner, verify_ids)

    def _live_or_raw(
        self, kind: DocumentKind, value: str, owner: Document, verify_ids: bool
    ) -> str:
        live = self.lookup.find_live(kind, value)
        if live is not None:
            return live.id
        if _is_uuid(value):
            if verify_ids and not self.lookup.id_exists(kind, value):
                raise UnresolvedReferenceError(
                    "unresolved_reference",
                    kind.value,
                    value,
                    f"no {kind.value} with id {value!r} on the platform "
                    f"(referenced by {_label(owner)})",
                )
            _LOG.warning(
                "%s %r is not in the bundle or in project %r; sending it as a "
                "platform id without checking that it exists (referenced by %s)",
                kind.value,
                value,
                self.lookup.target,
                _label(owner),
            )
            return value
        raise UnresolvedReferenceError(
            "unresolved_reference",
            kind.value,
            value,
            f"no {kind.value} named {value!r} in the bundle or in project "
            f"{self.lookup.target!r}, and it is not a platform id "
            f"(referenced by {_label(owner)})",
        )

    def integration(self, name: str | None) -> dict | None:
        """An ``Integration`` payload (no secrets) carrying the platform id."""
        if not name:
            return None
        ref = self.ref(DocumentKind.INTEGRATION, name)
        return _integration_payload(ref)

    def reveal(self, value: Any) -> Any:
        """Replace credential-ref strings (recursively) with secret values."""
        if isinstance(value, str):
            return self._reveal_str(value)
        if isinstance(value, list):
            return [self.reveal(v) for v in value]
        if isinstance(value, dict):
            return {k: self.reveal(v) for k, v in value.items()}
        return value

    def _reveal_str(self, value: str) -> str:
        try:
            ref = CredentialRef(value)
        except ValueError:
            return value
        return self.credentials.resolve(ref).reveal()


def _is_uuid(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value.lower()
    except ValueError:
        return False


def _integration_payload(ref: Reference) -> dict:
    source = ref.source
    spec = source.spec if isinstance(source, Document) else source
    setting_type = getattr(spec, "setting_type", None)
    return {
        "id": ref.id,
        "project_name": getattr(spec, "project_name", None),
        "alias": getattr(spec, "alias", None),
        "credential_type": getattr(spec, "credential_type", None),
        "credential_values": [],
        "setting_type": setting_type,
    }


# --- resolved-body builders (one per kind) ----------------------------------


def _toolkit_body(toolkit: dict, ctx: ResolveContext) -> dict:
    out = dict(toolkit)
    out["settings"] = ctx.integration(toolkit.get("settings"))
    out["tools"] = [
        {**t, "settings": ctx.integration(t.get("settings"))}
        for t in toolkit.get("tools", [])
    ]
    return out


def _mcp_body(server: dict, ctx: ResolveContext) -> dict:
    out = dict(server)
    out["settings"] = ctx.integration(server.get("settings"))
    out["mcp_connect_auth_token"] = ctx.integration(
        server.get("mcp_connect_auth_token")
    )
    for key in MCP_REF_FIELDS:
        if out.get(key) is not None:
            out[key] = ctx.reveal(out[key])
    return out


def _prompt_variables_body(variables: list[dict], ctx: ResolveContext) -> list[dict]:
    return [
        (
            {**v, "default_value": ctx.reveal(v["default_value"])}
            if v.get("is_sensitive")
            else v
        )
        for v in variables
    ]


def _assistant_resolved(document: Document, ctx: ResolveContext) -> dict:
    spec = document.spec
    dumped = spec.model_dump(mode="python")
    resolved = {
        "assistant_ids": ctx.ids(DocumentKind.ASSISTANT, spec.assistant_ids),
        "categories": ctx.ids(DocumentKind.CATEGORY, spec.categories),
        "toolkits": [_toolkit_body(t, ctx) for t in dumped["toolkits"]],
        "mcp_servers": [_mcp_body(s, ctx) for s in dumped["mcp_servers"]],
        "prompt_variables": _prompt_variables_body(dumped["prompt_variables"], ctx),
    }
    # An omitted ``skill_ids`` is neither diffed nor sent, so skills attached
    # outside the document survive; an explicit empty list clears them.
    if spec.skill_ids is not None:
        resolved["skill_ids"] = ctx.value_ids(
            DocumentKind.SKILL, spec.skill_ids, document
        )
    return resolved


def _entry_value(entry: Any, ctx: ResolveContext, document: Document) -> Any:
    """The value to send for one entry: env secret, plain value or resource id."""
    if isinstance(entry, PointerEntry):
        return ctx.credentials.resolve(entry.ref).reveal()
    target = document.spec.resource_refs().get(entry.key)
    if target is None:
        return entry.value
    kind, names = target
    ids = ctx.value_ids(DocumentKind(kind), names, document, verify_ids=True)
    if len(set(ids)) != len(ids):
        raise ApplyError(
            "duplicate_resource",
            document.meta.kind.value,
            document.meta.name,
            f"{entry.key}: two names resolve to the same {kind}",
        )
    return ids if isinstance(entry.value, list) else ids[0]


def _integration_resolved(document: Document, ctx: ResolveContext) -> dict:
    return {
        "credential_values": [
            {"key": e.key, "value": _entry_value(e, ctx, document)}
            for e in document.spec.credential_values
        ]
    }


def _agent_refs(agent: Any, ctx: ResolveContext, owner: Document) -> Any:
    """``agent`` with its assistant, skill and datasource references as ids."""
    update: dict[str, Any] = {}
    if agent.assistant_id:
        update["assistant_id"] = ctx.ref(DocumentKind.ASSISTANT, agent.assistant_id).id
    if agent.skill_ids:
        update["skill_ids"] = ctx.value_ids(DocumentKind.SKILL, agent.skill_ids, owner)
    if agent.datasource_ids:
        update["datasource_ids"] = ctx.value_ids(
            DocumentKind.DATASOURCE, agent.datasource_ids, owner
        )
    return agent.model_copy(update=update) if update else agent


def _workflow_assistants(document: Document, ctx: ResolveContext) -> dict:
    assistants = document.spec.workflow.assistants
    return {key: _agent_refs(agent, ctx, document) for key, agent in assistants.items()}


def _yaml_error(document: Document) -> ApplyError:
    return ApplyError(
        "invalid_workflow_yaml",
        document.meta.kind.value,
        document.meta.name,
        "rendered workflow config is not a mapping of assistants",
    )


def _yaml_mapping(document: Document, rendered: str) -> dict:
    try:
        payload = yaml.safe_load(rendered)
    except yaml.YAMLError:
        raise _yaml_error(document) from None
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise _yaml_error(document)
    return payload


def _dict_items(document: Document, value: Any) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise _yaml_error(document)
    return value


def _workflow_yaml(document: Document, ctx: ResolveContext) -> str:
    definition = document.spec.workflow.model_copy(
        update={"assistants": _workflow_assistants(document, ctx)}
    )
    rendered = definition.to_yaml_config(
        lambda name: ctx.ref(DocumentKind.ASSISTANT, name).id
    )
    payload = _yaml_mapping(document, rendered)
    servers = [
        server
        for assistant in _dict_items(document, payload.get("assistants"))
        for server in _dict_items(document, assistant.get("mcp_servers"))
    ]
    # A tool declared once per workflow may carry an MCP server of its own.
    servers += [
        tool["mcp_server"]
        for tool in _dict_items(document, payload.get("tools"))
        if isinstance(tool.get("mcp_server"), dict)
    ]
    for server in servers:
        for key in MCP_REF_FIELDS:
            if server.get(key) is not None:
                server[key] = ctx.reveal(server[key])
    return yaml.safe_dump(
        payload, sort_keys=False, default_flow_style=False, allow_unicode=True
    )


def _workflow_resolved(document: Document, ctx: ResolveContext) -> dict:
    return {
        "project": ctx.lookup.target,
        "yaml_config": _workflow_yaml(document, ctx),
    }


def _datasource_resolved(document: Document, ctx: ResolveContext) -> dict:
    resolved: dict = {}
    alias = document.spec.setting_id
    if alias:
        resolved["setting_id"] = ctx.ref(DocumentKind.INTEGRATION, alias).id
    # Provider datasources carry free-form settings whose secret entries are
    # ``env:`` references; reveal them only here, for the request body.
    settings = getattr(document.spec, "settings", None)
    if settings:
        resolved["settings"] = ctx.reveal(settings)
    token = getattr(document.spec, "access_token", None)
    if token is not None:
        resolved["access_token"] = ctx.reveal(token.root)
    return resolved


def _nothing(_document: Document, _ctx: ResolveContext) -> dict:
    return {}


_RESOLVED_BUILDERS: dict[DocumentKind, Callable[[Document, ResolveContext], dict]] = {
    DocumentKind.ASSISTANT: _assistant_resolved,
    # Skill categories are a fixed list of values, sent as authored.
    DocumentKind.SKILL: _nothing,
    DocumentKind.INTEGRATION: _integration_resolved,
    DocumentKind.WORKFLOW: _workflow_resolved,
    DocumentKind.CATEGORY: _nothing,
    DocumentKind.DATASOURCE: _datasource_resolved,
}


def build_resolved(document: Document, ctx: ResolveContext) -> dict:
    """Request-body overrides for ``KindAdapter.create/update``: references
    replaced by platform ids, credential refs replaced by secret values."""
    return _RESOLVED_BUILDERS[document.meta.kind](document, ctx)


# --- preflight ----------------------------------------------------------------


def _label(document: Document) -> str:
    return f"{document.meta.kind.value}/{document.meta.name}"


def check_cycles(documents: list[Document], _ctx: ResolveContext) -> None:
    DependencyGraph(documents).order()


def check_supported(documents: list[Document], _ctx: ResolveContext) -> None:
    for document in documents:
        guard_supported(document)


def check_names(documents: list[Document], _ctx: ResolveContext) -> None:
    for document in documents:
        guard_name(document)


def check_projects(documents: list[Document], ctx: ResolveContext) -> None:
    for document in documents:
        guard_project(document, ctx.lookup.target)


def check_adapters(documents: list[Document], _ctx: ResolveContext) -> None:
    for document in documents:
        adapter_for(document)


def check_references(documents: list[Document], ctx: ResolveContext) -> None:
    for document in documents:
        extractor = EDGE_EXTRACTORS.get(document.meta.kind)
        values = value_edges(document)
        for edge in extractor(document) if extractor else ():
            kind, name = edge
            if edge in values:
                ctx.check_value(
                    kind,
                    name,
                    document,
                    verify_ids=document.meta.kind is DocumentKind.INTEGRATION,
                )
            else:
                ctx.lookup.require(kind, name, _label(document))


def check_skill_categories(documents: list[Document], ctx: ResolveContext) -> None:
    """Skill categories are a fixed list on the platform: refuse an unknown one
    before anything is written."""
    skills = [d for d in documents if d.meta.kind is DocumentKind.SKILL]
    wanted = {c for d in skills for c in d.spec.categories or []}
    if not wanted or ctx.lookup.client is None:
        return
    known = {c.value for c in ctx.lookup.client.skills.list_categories()}
    for document in skills:
        unknown = sorted(set(document.spec.categories or []) - known)
        if unknown:
            raise ApplyError(
                "unknown_skill_category",
                document.meta.kind.value,
                document.meta.name,
                f"unknown skill categories {unknown}; the platform accepts "
                f"{sorted(known)}",
            )


def check_credentials(documents: list[Document], ctx: ResolveContext) -> None:
    for document in documents:
        for ref in ctx.credentials.collect_refs(document.spec):
            ctx.credentials.resolve(ref)


#: Checks run in order before the first write; add new checks here.
PREFLIGHT_CHECKS: list[Callable[[list[Document], ResolveContext], None]] = [
    check_cycles,
    check_supported,
    check_names,
    check_projects,
    check_adapters,
    check_references,
    check_skill_categories,
    check_credentials,
]


# --- creator --------------------------------------------------------------------


class BulkCreator:
    """Creates every document of a bundle in dependency order."""

    def __init__(
        self,
        client: Any,
        credentials: EnvCredentialResolver | None = None,
        provider_secret_lookup: ProviderSecretLookup | None = None,
    ):
        self._client = client
        self._credentials = credentials or EnvCredentialResolver()
        if provider_secret_lookup is not None:
            self._credentials = self._credentials.with_provider_secret_lookup(
                provider_secret_lookup
            )

    def create_all(
        self, documents: Iterable[Document], target: str
    ) -> BulkCreateReport:
        docs = [with_default_project(document, target) for document in documents]
        ctx = ResolveContext(NameLookup(docs, target, self._client), self._credentials)
        for check in PREFLIGHT_CHECKS:
            check(docs, ctx)
        created: list[CreatedEntity] = []
        skipped: list[SkippedEntity] = []
        for document in DependencyGraph(docs).order():
            try:
                outcome = self._create_one(document, ctx)
            except Exception as exc:  # noqa: BLE001 - keep the created list
                error = self._as_apply_error(document, exc)
                return BulkCreateReport(
                    created=created, skipped=skipped, failed=_failed(document, error)
                )
            if isinstance(outcome, SkippedEntity):
                skipped.append(outcome)
            else:
                created.append(outcome)
        return BulkCreateReport(created=created, skipped=skipped)

    def _as_apply_error(self, document: Document, exc: Exception) -> ApplyError:
        if isinstance(exc, ApplyError):
            return exc
        secrets = self._credentials.revealed_values()
        # Not an error the platform or a check reported: most likely a bug.
        # The report keeps only the scrubbed message, so log the scrubbed
        # traceback to keep the stack.
        trace = "".join(traceback.format_exception(exc))
        _LOG.error(
            "unexpected error for %s/%s\n%s",
            document.meta.kind.value,
            document.meta.name,
            scrub(trace, secrets),
        )
        return ApplyError(
            "apply_failed",
            document.meta.kind.value,
            document.meta.name,
            scrub(f"{type(exc).__name__}: {exc}", secrets),
        )

    def _create_one(
        self, document: Document, ctx: ResolveContext
    ) -> CreatedEntity | SkippedEntity:
        kind, name = document.meta.kind, document.meta.name
        existing = existing_category(ctx, document)
        if existing is not None:
            ctx.created[(kind, name)] = existing[0]
            return SkippedEntity(
                kind=kind, name=name, id=existing[0], differing_fields=existing[1]
            )
        adapter = adapter_for(document)
        resolved = build_resolved(document, ctx)
        try:
            response = adapter.create(self._client, document, resolved)
        except PLATFORM_ERRORS as exc:
            # Raised below, outside the handler: the SDK error carries the
            # request body, resolved credentials included.
            rejection = PlatformRejectionError(
                "platform_rejection",
                kind.value,
                name,
                exc,
                self._credentials.revealed_values(),
                typed_errors=wants_typed_errors(document),
            )
        except DeclinedCreateError as exc:
            # The platform's own text may quote a resolved credential.
            rejection = exc.scrubbed(self._credentials.revealed_values())
        else:
            rejection = None
        if rejection is not None:
            raise rejection
        entity_id = created_id(adapter, self._client, document, response)
        if entity_id is not None:
            ctx.created[(kind, name)] = entity_id
        findings = save_findings(
            document, response, self._credentials.revealed_values()
        )
        return CreatedEntity(kind=kind, name=name, id=entity_id, contract=findings)


def _failed(document: Document, error: ApplyError) -> FailedEntity:
    return FailedEntity(
        kind=document.meta.kind,
        name=document.meta.name,
        error_type=error.error_type,
        reason=error.reason,
        structured_errors=getattr(error, "structured_errors", None),
        contract_issues=getattr(error, "contract_issues", None),
        contract=getattr(error, "contract", None),
    )
