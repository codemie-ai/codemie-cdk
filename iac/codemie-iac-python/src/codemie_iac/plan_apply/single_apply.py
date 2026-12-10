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

"""Single-entity plan: diff a document against the live entity.

``diff`` compares the document spec with the live SDK object, restricted by a
``FieldPolicy``, and returns ``Difference`` / ``CannotCompare`` findings.

Comparison rules:

- Only fields that are in ``policy.comparable`` (and not in ``policy.deny``)
  are compared; a field absent from the live view is not observable and is
  skipped.
- Reference-shaped spec fields (``REFERENCE_FIELDS``) hold names/aliases
  where the live entity holds platform ids, expanded integration objects or a
  rendered workflow config. With a ``ResolveContext`` they are resolved the
  way a write would resolve them and the resolved value is compared. Without
  one they are ``CannotCompare`` (never silently skipped). Fields that carry
  credential refs are compared with revealed values, but a ``Difference`` on
  them is redacted.
- A field the document leaves unset (``None``) is not compared: the platform
  may fill it (a slug, a default timezone) and a write never sends it. To clear
  a field, author it empty (``""``, ``[]``).
- ``None``, ``""`` and empty collections are all "unset" and compare equal.
  Live dicts are projected onto the document's keys, so server-added keys
  inside nested objects are not differences.
- Credential-ref fields and live values that are masked (8 asterisks for
  prompt variables, 10 for credentials) are ``CannotCompare``: never a
  difference, never a match, and no value is ever put in the finding.
  Credential refs are only checked for presence/resolvability.
- A masked value only makes a field uncomparable where the document looks at
  it: the mask check runs on the live value projected onto the document's
  keys, and per item for lists of equal length (one masked prompt variable
  does not hide an edit of another). Integrations embedded in toolkits / MCP
  servers are compared by id only.
- A comparable field the document authors but the live view cannot show (for
  example a ``timezone`` when the datasource has no schedule) is
  ``CannotCompare``, never skipped.
- ``Plan.is_empty`` depends on differences only: a ``CannotCompare`` field
  is unknowable, not a change, so it does not force a write. ``apply`` lists
  such fields in ``ApplyResult.uncomparable`` (credential fields set
``ApplyResult.credentials_not_compared`` instead); ``update_credentials=True``
rewrites the entity with credentials resolved from the environment, and
``force=True`` writes anyway.
"""

import copy
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    computed_field,
    model_serializer,
    model_validator,
)

from ..credentials import CredentialRef, is_mask
from ..integration_keys import is_hidden
from ..specs.integration import ValueEntry
from ..envelope import Document, DocumentKind
from .credentials import (
    MCP_REF_FIELDS,
    EnvCredentialResolver,
    ProviderSecretLookup,
    SecretValue,
)
from .bulk_create import (
    ResolveContext,
    _entry_value,
    build_resolved,
    check_credentials,
    check_references,
)
from .errors import (
    PLATFORM_ERRORS,
    ApplyError,
    ContractFindings,
    DeclinedCreateError,
    PlatformRejectionError,
)
from .existing import existing_category
from .field_policy import FieldPolicy, policy_for
from .guards import (
    guard_datasource_identity,
    guard_name,
    guard_project,
    with_default_project,
    guard_supported,
)
from .kinds import adapter_for, created_id, save_findings, wants_typed_errors
from .lookup import NameLookup

__all__ = [
    "REFERENCE_FIELDS",
    "ApplyResult",
    "CannotCompare",
    "Difference",
    "Plan",
    "SingleEntityPlanner",
    "diff",
]

REFERENCE_FIELDS = frozenset(
    {
        "categories",
        "assistant_ids",
        "skill_ids",
        "toolkits",
        "mcp_servers",
        "yaml_config",
        "setting_id",
    }
)
#: Skill categories are a fixed list of values, not Category entities.
_VALUE_CATEGORY_KINDS = frozenset({DocumentKind.SKILL})
_ID_LIST_FIELDS = frozenset({"categories", "assistant_ids", "skill_ids"})


_INTEGRATION_FIELDS = frozenset({"toolkits", "mcp_servers"})
#: Comparable fields the live view may legitimately omit (the timezone is only
#: exposed alongside a schedule); authored but absent means ``CannotCompare``.
_OPTIONAL_LIVE_FIELDS = frozenset({"cron_expression", "timezone"})
_REDACTED = "[redacted]"
_UNRESOLVABLE = "unresolvable credential reference"
_PROJECT_FIELDS = {
    DocumentKind.ASSISTANT: "project",
    DocumentKind.SKILL: "project",
    DocumentKind.WORKFLOW: "project",
    DocumentKind.INTEGRATION: "project_name",
}

_NESTED_DATASOURCE_KEYS = (
    "code",
    "git_faq",
    "jira",
    "confluence",
    "azure_devops_wiki",
    "azure_devops_work_item",
    "xwiki",
    "svn",
    "sharepoint",
    "xray",
    "provider",
)
_WORKFLOW_FIELDS = {"name", "description", "mode", "shared", "icon_url"}
#: Fields an omitted value clears on the platform (see ``_clear_omitted_icon``),
#: so an omitted one is compared; any other omitted field is left to the platform.
_CLEARED_WHEN_OMITTED = frozenset({"icon_url"})
_EMBEDDING_MODEL_TYPES = frozenset({"knowledge_base_sharepoint"})


class Difference(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: str
    document_value: Any
    live_value: Any


class CannotCompare(BaseModel):
    """A field that could not be compared; ``reason`` never holds a value."""

    model_config = ConfigDict(extra="forbid")

    field: str
    reason: str
    #: True for a credential reference whose live value is masked; internal
    #: marker, never part of the plan JSON.
    credential: bool = Field(default=False, exclude=True)


class Plan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    differences: list[Difference] = []
    cannot_compare: list[CannotCompare] = []

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_empty(self) -> bool:
        return not self.differences


# --- normalisation ---------------------------------------------------------


def _has_mask(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(_has_mask(v) for v in value.values())
    if isinstance(value, list):
        return any(_has_mask(v) for v in value)
    return is_mask(value)


def _canon(value: Any) -> Any:
    """Canonical form: every empty value becomes None and empties are dropped."""
    if isinstance(value, Mapping):
        items = {k: _canon(v) for k, v in value.items()}
        value = {k: v for k, v in items.items() if v is not None}
    elif isinstance(value, list):
        value = [_canon(v) for v in value]
    return value if value not in ("", [], {}) else None


def _project(document_value: Any, live_value: Any) -> Any:
    """Restrict ``live_value`` to the shape (keys) of ``document_value``."""
    if isinstance(document_value, dict) and isinstance(live_value, Mapping):
        return {k: _project(v, live_value.get(k)) for k, v in document_value.items()}
    if (
        isinstance(document_value, list)
        and isinstance(live_value, list)
        and len(document_value) == len(live_value)
    ):
        return [_project(d, v) for d, v in zip(document_value, live_value)]
    return live_value


def _flatten_live(live: Mapping[str, Any]) -> dict[str, Any]:
    """Merge datasource sub-objects into the top level (top level wins)."""
    flat = dict(live)
    for key in _NESTED_DATASOURCE_KEYS:
        sub = flat.get(key)
        if isinstance(sub, Mapping):
            for name, value in sub.items():
                if flat.get(name) is None:
                    flat[name] = value
    if "google_doc_link" in flat:
        flat.setdefault("google_doc", flat["google_doc_link"])
    if flat.get("type") in _EMBEDDING_MODEL_TYPES:
        # The backend stores the model at the top level as ``embeddings_model``;
        # these documents call it ``embedding_model``.
        flat.setdefault("embedding_model", flat.get("embeddings_model"))
    if isinstance(flat.get("provider"), Mapping):
        # Provider settings are split server-side into base and create params.
        provider = flat["provider"]
        flat.setdefault(
            "settings",
            {
                **(provider.get("base_params") or {}),
                **(provider.get("create_params") or {}),
            },
        )
    return flat


def _document_values(document: Document, all_fields: bool = False) -> dict[str, Any]:
    spec = document.spec
    if document.meta.kind is DocumentKind.WORKFLOW:
        values = spec.workflow.model_dump(mode="json", include=_WORKFLOW_FIELDS)
        values["start_hint"] = spec.start_hint
        if all_fields:
            values["yaml_config"] = "workflow"  # always a reference field
        return values
    return spec.model_dump(mode="json")


# --- credentials -----------------------------------------------------------


def _credential_finding(
    field: str, refs: list[CredentialRef], resolver: EnvCredentialResolver
) -> CannotCompare:
    if all(resolver.is_resolvable(ref) for ref in refs):
        reason = "credential reference; live value is masked and cannot be compared"
    else:
        reason = f"{_UNRESOLVABLE}; live value is masked and cannot be compared"
    return CannotCompare(field=field, reason=reason, credential=True)


def _prompt_variable_finding(
    spec: Any, resolver: EnvCredentialResolver
) -> list[CannotCompare]:
    refs = resolver.collect_refs(
        SimpleNamespace(prompt_variables=getattr(spec, "prompt_variables", None))
    )
    return [_credential_finding("prompt_variables", refs, resolver)] if refs else []


def _credential_findings(
    document: Document, resolver: EnvCredentialResolver
) -> list[CannotCompare]:
    spec = document.spec
    findings: list[CannotCompare] = []
    entries = getattr(spec, "credential_values", None)
    pointers = [e.ref for e in entries or [] if hasattr(e, "ref")]
    if pointers:
        findings.append(_credential_finding("credential_values", pointers, resolver))
    nested = SimpleNamespace(
        mcp_servers=getattr(spec, "mcp_servers", None),
        workflow=getattr(spec, "workflow", None),
    )
    refs = resolver.collect_refs(nested)
    if refs:
        field = "mcp_servers" if hasattr(spec, "mcp_servers") else "yaml_config"
        findings.append(_credential_finding(field, refs, resolver))
    token = getattr(spec, "access_token", None)
    if token is not None:
        findings.append(_credential_finding("access_token", [token], resolver))
    return findings + _prompt_variable_finding(spec, resolver)


# --- integration entries ---------------------------------------------------

_ENTRIES = "credential_values"


def _entry_not_compared(key: str, reason: str) -> CannotCompare:
    return CannotCompare(field=f"{_ENTRIES}.{key}", reason=reason)


def _entry_difference(key: str, document_value: Any, live_value: Any) -> Difference:
    return Difference(
        field=f"{_ENTRIES}.{key}", document_value=document_value, live_value=live_value
    )


def _entry_difference_all(live_count: int) -> Difference:
    return Difference(
        field=_ENTRIES, document_value="no entries", live_value=f"{live_count} entries"
    )


def _same_ids(document_value: Any, live_value: Any) -> bool:
    if isinstance(document_value, list):
        return isinstance(live_value, list) and sorted(map(str, document_value)) == (
            sorted(map(str, live_value))
        )
    return document_value == live_value


def _resource_finding(
    entry: Any, live_value: Any, ctx: ResolveContext | None, document: Document
) -> Difference | CannotCompare | None:
    if ctx is None:
        return _entry_not_compared(entry.key, "references not resolved; cannot compare")
    wanted = _entry_value(entry, ctx, document)  # a missing name stops the plan
    if is_hidden(live_value):
        return _entry_not_compared(entry.key, "live value is hidden")
    if _same_ids(wanted, live_value):
        return None
    return _entry_difference(entry.key, wanted, live_value)


def _plain_finding(entry: Any, live_value: Any) -> Difference | CannotCompare | None:
    if is_hidden(live_value):
        return _entry_not_compared(entry.key, "live value is hidden")
    if entry.value == live_value and type(entry.value) is type(live_value):
        return None
    return _entry_difference(entry.key, entry.value, live_value)


def _entry_finding(
    entry: Any,
    live_values: Mapping[str, Any],
    ctx: ResolveContext | None,
    document: Document,
) -> Difference | CannotCompare | None:
    live_value = live_values.get(entry.key)
    if not isinstance(entry, ValueEntry):
        return None  # a pointer is reported once by ``_credential_findings``
    if entry.key in document.spec.resource_refs():
        return _resource_finding(entry, live_value, ctx, document)
    return _plain_finding(entry, live_value)


def _entry_findings(
    document: Document, live_view: Mapping[str, Any], ctx: ResolveContext | None
) -> list[Difference | CannotCompare]:
    """Plain and resource entries of an integration, compared one key at a time."""
    entries = getattr(document.spec, _ENTRIES, None)
    live_entries = live_view.get(_ENTRIES)
    if entries == [] and live_entries:
        # An authored empty list clears the entries; show the count, no value.
        return [
            _entry_difference_all(len(live_entries)),
        ]
    if not entries or live_entries is None:
        return []
    live_values = {
        e.get("key"): e.get("value") for e in live_entries if isinstance(e, dict)
    }
    found = (_entry_finding(e, live_values, ctx, document) for e in entries)
    return [f for f in found if f is not None]


def _datasource_secret_view(spec: Any, settings: Any) -> SimpleNamespace:
    """The spec attributes the datasource secret table reads, nothing else."""
    return SimpleNamespace(
        type=getattr(spec, "type", None),
        name=getattr(spec, "name", None),
        provider_name=getattr(spec, "provider_name", None),
        toolkit_id=getattr(spec, "toolkit_id", None),
        settings=settings,
    )


def _settings_findings(
    document: Document,
    live_view: Mapping[str, Any],
    resolver: EnvCredentialResolver,
) -> list[Difference | CannotCompare]:
    """Provider ``settings``, compared one key at a time: a key holding an
    ``env:`` reference, or masked on the live side, is reported on its own and
    never hides the other keys."""
    spec = document.spec
    settings = getattr(spec, "settings", None)
    if not settings or "settings" not in live_view:
        return []
    live_settings = live_view["settings"] or {}
    findings: list[Difference | CannotCompare] = []
    for key, value in settings.items():
        field = f"settings.{key}"
        refs = resolver.collect_refs(_datasource_secret_view(spec, {key: value}))
        if refs:
            findings.append(_credential_finding(field, refs, resolver))
            continue
        finding = _compare_field(field, value, live_settings.get(key))
        if finding is not None:
            findings.append(finding)
    return findings


# --- reference fields ----------------------------------------------------------


def _ids(value: Any) -> list[str]:
    ids = []
    for item in value or []:
        if isinstance(item, Mapping):
            item = item.get("id")
        elif not isinstance(item, str):
            item = getattr(item, "id", None)
        ids.append(str(item))
    return sorted(ids)


def _load_yaml(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return yaml.safe_load(value)
    except yaml.YAMLError:
        return value


_INTEGRATION_KEYS = frozenset({"settings", "mcp_connect_auth_token"})


def _integrations_by_id(value: Any) -> Any:
    """Reduce every embedded integration to its id.

    The backend embeds the whole integration (with masked ``credential_values``
    and non-sensitive settings) in toolkits / MCP servers; the document only
    references one, so only its identity is comparable.
    """
    if isinstance(value, list):
        return [_integrations_by_id(v) for v in value]
    if not isinstance(value, Mapping):
        return value
    return {
        k: {"id": v.get("id")}
        if k in _INTEGRATION_KEYS and isinstance(v, Mapping)
        else _integrations_by_id(v)
        for k, v in value.items()
    }


def _without_key(value: Any, key: str) -> Any:
    if isinstance(value, list):
        return [_without_key(v, key) for v in value]
    if isinstance(value, Mapping):
        return {k: _without_key(v, key) for k, v in value.items() if k != key}
    return value


def _toolkit_view(value: Any) -> Any:
    """Toolkits as compared: integrations by id, and without ``settings_config``,
    which the backend recomputes on every read (it is true when a tool needs
    settings and has no integration pinned), so a document cannot author it."""
    return _without_key(_integrations_by_id(value), "settings_config")


def _normalise_reference(field: str, resolved: Any, live: Any) -> tuple[Any, Any]:
    if field in _ID_LIST_FIELDS:
        return _ids(resolved), _ids(live)
    if field == "toolkits":
        return _toolkit_view(resolved), _toolkit_view(live)
    if field in _INTEGRATION_FIELDS:
        return _integrations_by_id(resolved), _integrations_by_id(live)
    if field == "yaml_config":
        return _load_yaml(resolved), _load_yaml(live)
    return resolved, live


def _mask_mcp_servers(config: Any) -> Any:
    """A workflow configuration with the credential-bearing parts of every MCP
    server (assistant-level and tool-level) replaced by a placeholder."""
    if not isinstance(config, Mapping):
        return config
    masked = copy.deepcopy(dict(config))
    assistants = masked.get("assistants") or []
    if isinstance(assistants, dict):
        assistants = list(assistants.values())
    servers = [
        server
        for assistant in assistants
        if isinstance(assistant, dict)
        for server in assistant.get("mcp_servers") or []
        if isinstance(server, dict)
    ]
    servers += [
        tool["mcp_server"]
        for tool in masked.get("tools") or []
        if isinstance(tool, dict) and isinstance(tool.get("mcp_server"), dict)
    ]
    for server in servers:
        for key in MCP_REF_FIELDS:
            if server.get(key) is not None:
                server[key] = _REDACTED
    return masked


def _redact(finding: Difference | CannotCompare | None, redact: bool):
    if redact and isinstance(finding, Difference):
        return Difference(
            field=finding.field, document_value=_REDACTED, live_value=_REDACTED
        )
    return finding


def _reference_fields(document: Document) -> frozenset[str]:
    if document.meta.kind in _VALUE_CATEGORY_KINDS:
        return REFERENCE_FIELDS - {"categories"}
    return REFERENCE_FIELDS


def _reference_findings(
    document: Document,
    live_view: Mapping[str, Any],
    policy: FieldPolicy,
    ctx: ResolveContext | None,
    credential_fields: set[str],
    unresolvable_fields: set[str],
) -> list[Difference | CannotCompare]:
    reference_fields = _reference_fields(document)
    present = {
        f
        for f, v in _document_values(document, all_fields=True).items()
        if f in reference_fields and _canon(v) is not None
    }
    if ctx is None:
        return [
            CannotCompare(field=f, reason="references not resolved; cannot compare")
            for f in sorted(present - credential_fields)
        ]
    if document.meta.kind is DocumentKind.INTEGRATION:
        return []  # entries are compared by ``_entry_findings``
    resolved = build_resolved(document, ctx)
    findings: list[Difference | CannotCompare] = []
    for field in sorted(reference_fields & resolved.keys()):
        if field not in policy.comparable or field not in live_view:
            continue
        if field in unresolvable_fields:  # already reported as CannotCompare
            continue
        redact = field in credential_fields
        pair = _normalise_reference(field, resolved[field], live_view[field])
        finding = _redact(_compare_field(field, *pair), redact)
        if field == "yaml_config" and isinstance(finding, Difference):
            finding = Difference(
                field=field,
                document_value=_mask_mcp_servers(finding.document_value),
                live_value=_mask_mcp_servers(finding.live_value),
            )
        if finding is not None and not (redact and isinstance(finding, CannotCompare)):
            findings.append(finding)
    return findings


# --- diff ------------------------------------------------------------------


def _comparable_part(document_value: Any, live_value: Any) -> tuple[Any, Any, bool]:
    """``(document, live, hidden)`` with the masked parts left out.

    Lists of equal length are cut per item; anything else is all or nothing.
    ``hidden`` says that something the document authors could not be seen.
    """
    if (
        isinstance(document_value, list)
        and isinstance(live_value, list)
        and len(document_value) == len(live_value)
    ):
        pairs = [
            (d, v)
            for d, v in zip(document_value, live_value)
            if not _has_mask(_project(d, v))
        ]
        hidden = len(pairs) < len(document_value)
        return [d for d, _ in pairs], [v for _, v in pairs], hidden
    if _has_mask(_project(document_value, live_value)):
        return None, None, True
    return document_value, live_value, False


def _compare_field(
    field: str, document_value: Any, live_value: Any
) -> Difference | CannotCompare | None:
    document, live, hidden = _comparable_part(document_value, live_value)
    if _canon(document) != _canon(_project(document, live)):
        return Difference(
            field=field, document_value=document_value, live_value=live_value
        )
    if hidden:
        return CannotCompare(field=field, reason="live value is masked")
    return None


def _sensitive_keys(items: Any) -> list[Any]:
    return sorted(v.get("key") for v in items or [] if v.get("is_sensitive"))


def _compare_prompt_variables(
    field: str, document_value: Any, live_value: Any
) -> Difference | CannotCompare | None:
    """Sensitive variables are compared by key only (their values are masked and
    reported separately); the others are compared like any list field."""
    if _sensitive_keys(document_value) != _sensitive_keys(live_value):
        return Difference(
            field=field, document_value=document_value, live_value=live_value
        )

    def plain(items: Any) -> list[Any]:
        return [v for v in items or [] if not v.get("is_sensitive")]

    return _compare_field(field, plain(document_value), plain(live_value))


_FIELD_COMPARERS = {"prompt_variables": _compare_prompt_variables}


def _unobservable_findings(
    document: Document, live_view: Mapping[str, Any], policy: FieldPolicy
) -> list[CannotCompare]:
    """Authored raw-only fields the live view did not carry (never skipped)."""
    values = _document_values(document)
    return [
        CannotCompare(
            field=field, reason="not returned by the live view; cannot compare"
        )
        for field in sorted(_OPTIONAL_LIVE_FIELDS & policy.comparable)
        if field not in live_view and _canon(values.get(field)) is not None
    ]


def diff(
    document: Document,
    live: Any,
    policy: FieldPolicy,
    resolver: EnvCredentialResolver,
    ctx: ResolveContext | None = None,
) -> list[Difference | CannotCompare]:
    """Findings between a document and its live entity.

    ``live`` is the live SDK object, or an already-comparable dict. ``ctx``
    resolves reference fields for comparison; without it they are reported as
    ``CannotCompare``.
    """
    comparable = (
        live if isinstance(live, Mapping) else adapter_for(document).to_comparable(live)
    )
    live_view = _flatten_live(comparable)
    findings: list[Difference | CannotCompare] = _credential_findings(
        document, resolver
    )
    credential_fields = {f.field for f in findings}
    unresolvable = {f.field for f in findings if _UNRESOLVABLE in f.reason}
    handled = {f.field for f in findings} - {"prompt_variables"}
    handled |= _reference_fields(document) | policy.deny
    handled.add("settings")  # compared per key below
    handled.add(_ENTRIES)  # integration entries: compared per key below
    for field, document_value in _document_values(document).items():
        if field in handled or field not in policy.comparable or field not in live_view:
            continue
        if document_value is None and field not in _CLEARED_WHEN_OMITTED:
            # not authored: the platform decides
            continue
        compare = _FIELD_COMPARERS.get(field, _compare_field)
        finding = compare(field, document_value, live_view[field])
        if finding is not None:
            findings.append(finding)
    findings.extend(_entry_findings(document, live_view, ctx))
    findings.extend(_settings_findings(document, live_view, resolver))
    findings.extend(_unobservable_findings(document, live_view, policy))
    findings.extend(
        _reference_findings(
            document, live_view, policy, ctx, credential_fields, unresolvable
        )
    )
    return findings


def _guard_project(document: Document, live: Mapping[str, Any], target: str) -> None:
    """Refuse to overwrite an entity that lives in another project."""
    field = _PROJECT_FIELDS.get(document.meta.kind)
    live_project = live.get(field) if field else None
    if live_project is not None and live_project != target:
        raise ApplyError(
            "project_mismatch",
            document.meta.kind.value,
            document.meta.name,
            f"live entity is in project {live_project!r}, not target {target!r}",
        )


# --- planner / apply ---------------------------------------------------------


class _PlanCredentials:
    """Credentials for a read-only plan: an unset variable is not an error.

    ``credential_values`` are never compared, so a ref that cannot be resolved
    only needs a placeholder to build the (compared) request body; the field
    is reported as an "unresolvable credential reference" ``CannotCompare``.
    """

    def __init__(self, inner: EnvCredentialResolver):
        self._inner = inner

    def is_resolvable(self, ref: CredentialRef) -> bool:
        return self._inner.is_resolvable(ref)

    def resolve(self, ref: CredentialRef) -> SecretValue:
        if self._inner.is_resolvable(ref):
            return self._inner.resolve(ref)
        return SecretValue("")

    def revealed_values(self) -> frozenset[str]:
        return self._inner.revealed_values()

    def collect_refs(self, spec: Any) -> list[CredentialRef]:
        return self._inner.collect_refs(spec)


class ApplyResult(BaseModel):
    """Outcome of a single-entity apply; ``id`` is returned, never stored."""

    model_config = ConfigDict(extra="forbid")

    id: str | None
    created: bool
    #: Fields the document authors that could not be compared; with an empty
    #: plan nothing was written for them (see ``force``). Field names only.
    uncomparable: list[str] = []
    #: False only when an unchanged entity was left alone (empty plan, no write).
    changed: bool = True
    #: True when an existing entity was reused (categories); nothing was written.
    skipped: bool = False
    #: Names of the fields that differ from the reused entity; never values.
    differing_fields: list[str] = []
    #: True when credential references were left unwritten because their live
    #: values are masked; ``update_credentials`` rotates them.
    credentials_not_compared: bool = False
    #: Save-time contract findings of a workflow that opted in; omitted when empty.
    contract: ContractFindings | None = None

    @model_serializer(mode="wrap")
    def _omit_empty_contract(self, handler: Any) -> dict[str, Any]:
        data = handler(self)
        if self.contract is None or self.contract.is_empty():
            data.pop("contract", None)
        return data

    @model_validator(mode="after")
    def _skipped_writes_nothing(self) -> "ApplyResult":
        if self.skipped and (self.created or self.changed):
            raise ValueError("a skipped result is neither created nor changed")
        return self


class NothingToUpdateError(ApplyError):
    """``update_credentials`` was asked for a document with no credential refs."""


def _require_credential_finding(document: Document, plan: Plan) -> None:
    if not any(c.credential for c in plan.cannot_compare):
        raise NothingToUpdateError(
            "nothing_to_update",
            document.meta.kind.value,
            document.meta.name,
            "nothing to update: the document has no credential references",
        )


def _unwritten_result(entity_id: str, plan: Plan) -> ApplyResult:
    """The result of an empty-plan update that sent no write."""
    return ApplyResult(
        id=entity_id,
        created=False,
        changed=False,
        uncomparable=[c.field for c in plan.cannot_compare if not c.credential],
        credentials_not_compared=any(c.credential for c in plan.cannot_compare),
    )


class SingleEntityPlanner:
    """Plans (and applies) one document against one live entity."""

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

    def _plan_credentials(self) -> "_PlanCredentials":
        return _PlanCredentials(self._credentials)

    def plan(self, document: Document, entity_id: str, target: str) -> Plan:
        """Diff ``document`` against the entity ``entity_id`` (one read, no writes)."""
        document = with_default_project(document, target)
        guard_name(document)
        guard_project(document, target)
        ctx = self._context(target, self._plan_credentials())
        return self._plan(document, entity_id, target, ctx)

    def _context(self, target: str, credentials: Any = None) -> ResolveContext:
        lookup = NameLookup([], target, self._client)
        return ResolveContext(lookup, credentials or self._credentials)

    def _plan(
        self, document: Document, entity_id: str, target: str, ctx: ResolveContext
    ) -> Plan:
        guard_supported(document)
        adapter = adapter_for(document)
        live = adapter.get(self._client, document, entity_id)
        guard_datasource_identity(document, live)
        _guard_project(document, adapter.to_comparable(live), target)
        policy = policy_for(document)
        findings = diff(document, live, policy, self._credentials, ctx)
        return Plan(
            differences=[f for f in findings if isinstance(f, Difference)],
            cannot_compare=[f for f in findings if isinstance(f, CannotCompare)],
        )

    def apply(
        self,
        document: Document,
        entity_id: str | None,
        target: str,
        force: bool = False,
        update_credentials: bool = False,
    ) -> ApplyResult:
        """Create (no ``entity_id``) or update the entity; never deletes.

        References and credential refs are checked before anything is written
        (references are looked up live, which is a read). An update with an empty plan sends no write, unless ``force``
        is set; fields the plan could not compare (a masked value) are then not
        known to be unchanged, so they are listed in ``ApplyResult.uncomparable``
        (credential references set ``credentials_not_compared`` instead).
        ``force`` writes the full document, any kind, with no guard.
        ``update_credentials`` rotates credentials: it writes the full document
        with values resolved from the environment, and raises when the
        document holds no credential reference.
        """
        document = with_default_project(document, target)
        guard_supported(document)
        guard_name(document)
        guard_project(document, target)
        ctx = self._context(target)
        check_references([document], ctx)
        check_credentials([document], ctx)
        changed = None  # unknown: write everything
        existing = existing_category(ctx, document) if entity_id is None else None
        if existing is not None:
            return ApplyResult(
                id=existing[0],
                created=False,
                changed=False,
                skipped=True,
                differing_fields=existing[1],
            )
        if entity_id is not None:
            plan = self._plan(document, entity_id, target, ctx)
            if update_credentials and not force:
                _require_credential_finding(document, plan)
            if plan.is_empty and not (force or update_credentials):
                return _unwritten_result(entity_id, plan)
            changed = frozenset(d.field for d in plan.differences) | frozenset(
                c.field for c in plan.cannot_compare
            )
        resolved = build_resolved(document, ctx)
        adapter = adapter_for(document)
        try:
            if entity_id is None:
                response = adapter.create(self._client, document, resolved)
            else:
                extra = {}
                if getattr(document.spec, "type", None) == "provider":
                    # The schema says which stored settings are secrets.
                    extra["secret_keys"] = self._credentials.provider_secret_keys(
                        document.spec
                    )
                response = adapter.update(
                    self._client, document, entity_id, resolved, changed, **extra
                )
        except PLATFORM_ERRORS as exc:
            # Raised below, outside the handler: the SDK error carries the
            # request body, resolved credentials included.
            rejection = PlatformRejectionError(
                "platform_rejection",
                document.meta.kind.value,
                document.meta.name,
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
        secrets = self._credentials.revealed_values()
        if entity_id is not None:
            return ApplyResult(
                id=entity_id,
                created=False,
                contract=save_findings(document, response, secrets),
            )
        new_id = created_id(adapter, self._client, document, response)
        return ApplyResult(
            id=new_id,
            created=True,
            contract=save_findings(document, response, secrets),
        )
