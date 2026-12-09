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

"""Structured errors raised by the plan/apply layer."""

import base64
import json
import logging
import re
from collections.abc import Iterable
from typing import Any
from urllib.parse import quote, quote_plus, urlsplit

import requests
from codemie_sdk.exceptions import ApiError, CodeMieError
from codemie_sdk.exceptions import ContractValidationError
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "PLATFORM_ERRORS",
    "ApplyError",
    "ContractFindings",
    "ContractIssueReport",
    "ContractWarningReport",
    "FieldError",
    "PlatformRejectionError",
    "UnresolvableCredentialError",
    "UnresolvedReferenceError",
    "contract_findings_from_result",
    "contract_issues_from_error",
    "is_contract_warning",
    "scrub",
]

_REDACTED = "[redacted]"

#: What a rejected platform call raises. The SDK calls ``raise_for_status()``,
#: so in practice it is ``requests.HTTPError``; ``ApiError`` is kept for
#: callers (and fakes) that raise the SDK's own error type.
PLATFORM_ERRORS = (ApiError, requests.HTTPError)


def _forms(secret: str) -> set[str]:
    """The secret as it may appear in a response: raw, JSON-escaped,
    URL-encoded, single-quoted for YAML, and base64 (standard and URL-safe)
    of the bare value.

    A composite encoding (``base64("user:secret")`` for basic auth) is not
    covered: the other half is unknown here.
    """
    raw = secret.encode()
    return {
        secret,
        json.dumps(secret)[1:-1],
        secret.replace("'", "''"),
        quote(secret, safe=""),
        quote_plus(secret),
        base64.b64encode(raw).decode(),
        base64.urlsafe_b64encode(raw).decode(),
    }


def scrub(text: str, secrets: Iterable[str] = ()) -> str:
    """``text`` with every known secret value (in its common encodings)
    replaced by a placeholder."""
    forms = {f for s in secrets if s for f in _forms(s) if f}
    for form in sorted(forms, key=len, reverse=True):
        # A YAML dump folds a long value at its spaces (newline and indent),
        # so a space matches any run of whitespace.
        pattern = r"\s+".join(re.escape(part) for part in form.split(" "))
        text = re.sub(pattern, _REDACTED, text)
    return text


class FieldError(BaseModel):
    """A single field-level problem reported by the platform."""

    model_config = ConfigDict(extra="forbid")

    field: str
    message: str


class ApplyError(CodeMieError):
    """Base error for a failure while planning or applying one entity."""

    def __init__(
        self, error_type: str, entity_kind: str, entity_name: str, reason: str
    ):
        self.error_type = error_type
        self.entity_kind = entity_kind
        self.entity_name = entity_name
        self.reason = reason
        super().__init__(f"{entity_kind}/{entity_name}: {reason}")


class UnresolvedReferenceError(ApplyError):
    """A reference to another entity could not be resolved."""


class UnresolvableCredentialError(ApplyError):
    """A credential value could not be resolved."""


_GENERAL = "(request)"


def _loc_field(loc: Any) -> str:
    parts = [str(p) for p in loc if p != "body"] if isinstance(loc, list) else []
    return ".".join(parts) or _GENERAL


def _fastapi_errors(detail: Any, secrets: Iterable[str]) -> list[FieldError]:
    """FastAPI validation errors: ``detail: [{loc, msg}]`` (or a plain string)."""
    if isinstance(detail, str):
        return [FieldError(field=_GENERAL, message=scrub(detail, secrets))]
    found = []
    for item in detail if isinstance(detail, list) else []:
        if isinstance(item, dict) and isinstance(item.get("msg"), str):
            found.append(
                FieldError(
                    field=scrub(_loc_field(item.get("loc")), secrets),
                    message=scrub(item["msg"], secrets),
                )
            )
    return found


_DIAGNOSTIC_LIMIT = 200

_CONTRACT_KIND = "contract_validation"


def is_contract_warning(kind: Any) -> bool:
    """The one rule for which warnings count as contract findings."""
    return kind == _CONTRACT_KIND


logger = logging.getLogger(__name__)


def _log_unreadable(what: str, exc: BaseException) -> None:
    """Log fixed text and the error type only.

    No ``exc_info``: the caller builds the report inside the SDK error's
    handler, so a traceback would print that error's unscrubbed text.
    """
    logger.warning("could not read %s (%s)", what, type(exc).__name__)


def _detail_item(item: Any, secrets: Iterable[str]) -> FieldError | None:
    """One ``details.errors`` item of an opted-in save rejection."""
    if not isinstance(item, dict) or not isinstance(item.get("message"), str):
        return None
    path = item.get("path") if isinstance(item.get("path"), str) else None
    state = item.get("state_id") if isinstance(item.get("state_id"), str) else None
    field = ": ".join(p for p in (state, path) if p) or _GENERAL
    message = item["message"]
    line = item.get("config_line")
    if isinstance(line, int) and not isinstance(line, bool):
        message = f"{message} (line {line})"
    for key in ("outcome", "config_path"):
        value = item.get(key)
        if isinstance(value, str) and value:
            # Scrub first, then cap: a cut must not leave a secret's prefix.
            shown = scrub(value, secrets)[:_DIAGNOSTIC_LIMIT]
            message = f"{message} [{key}: {shown}]"
    text = item.get("details")
    if isinstance(text, str) and text:
        message = f"{message}: {scrub(text, secrets)[:_DIAGNOSTIC_LIMIT]}"
    return FieldError(field=scrub(field, secrets), message=scrub(message, secrets))


def _backend_errors(
    error: Any, secrets: Iterable[str], typed: bool = False
) -> list[FieldError]:
    """The backend envelope: ``{"error": {"message", "details", "help"}}``.

    ``typed`` (the save asked for ``error_format=json``) also reads a dict
    ``details``: each usable ``details.errors`` item becomes a field error;
    with none, the outer message and ``details.message`` are kept.
    """
    if not isinstance(error, dict) or not isinstance(error.get("message"), str):
        return []
    message = error["message"]
    details = error.get("details")
    if typed and isinstance(details, dict):
        items = details.get("errors")
        read = (
            [_detail_item(i, secrets) for i in items] if isinstance(items, list) else []
        )
        found = [e for e in read if e is not None]
        if found:
            unread = len(read) - len(found)
            if unread:
                found.append(
                    FieldError(
                        field=_GENERAL,
                        message=f"{unread} more error(s) could not be read",
                    )
                )
            return found
        if isinstance(details.get("message"), str) and details["message"]:
            message = f"{message}: {details['message']}"
    elif isinstance(details, str) and details:
        message = f"{message}: {details}"
    return [FieldError(field=_GENERAL, message=scrub(message, secrets))]


def _parse_field_errors(
    body: Any, secrets: Iterable[str] = (), typed: bool = False
) -> list[FieldError] | None:
    """Field errors as the backend sends them (secrets scrubbed); None when none."""
    if not isinstance(body, dict):
        return None
    parsed = _fastapi_errors(body.get("detail"), secrets) or _backend_errors(
        body.get("error"), secrets, typed
    )
    return parsed or None


def _status_and_body(cause: Exception) -> tuple[int | None, Any]:
    if isinstance(cause, requests.HTTPError):
        response = cause.response
        if response is None:
            return None, None
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, None
    return getattr(cause, "status_code", None), getattr(cause, "response", None)


class ContractIssueReport(BaseModel):
    """One contract finding, copied from the SDK and scrubbed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state_id: str | None = None
    path: str | None = None
    config_path: str | None = None
    config_line: int | None = None
    outcome: str | None = None
    message: str
    label: str | None = None
    details: str | None = None


class ContractWarningReport(ContractIssueReport):
    """A contract warning: an issue report that also carries its ``kind``."""

    kind: str | None = None


class ContractFindings(BaseModel):
    """Warnings, truncation count and coverage of a successful save."""

    model_config = ConfigDict(extra="forbid")

    warnings: list[ContractWarningReport] = Field(default_factory=list)
    warnings_truncated: int = 0
    coverage: dict[str, Any] | None = None

    def is_empty(self) -> bool:
        return not (self.warnings or self.warnings_truncated or self.coverage)


def _opt_str(value: Any, secrets: Iterable[str]) -> str | None:
    return scrub(value, secrets) if isinstance(value, str) else None


def _capped(value: Any, secrets: Iterable[str]) -> str | None:
    """Scrub, then cap: a cut must not leave a secret's prefix."""
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        value = json.dumps(value, default=str, sort_keys=True)
    return scrub(value, secrets)[:_DIAGNOSTIC_LIMIT]


def _issue_fields(issue: Any, secrets: Iterable[str]) -> dict[str, Any] | None:
    message = getattr(issue, "message", None)
    line = getattr(issue, "config_line", None)
    label = getattr(getattr(issue, "meta", None), "label", None)
    label = _capped(label, secrets) if isinstance(label, str) else None
    issue_id = getattr(issue, "id", None)
    if not isinstance(message, str) or not message:
        # No message: show the label, then the id, rather than an empty error.
        message = label or (
            scrub(issue_id, secrets) if isinstance(issue_id, str) else ""
        )
    return {
        "state_id": _opt_str(getattr(issue, "state_id", None), secrets),
        "path": _opt_str(getattr(issue, "path", None), secrets),
        "config_path": _opt_str(getattr(issue, "config_path", None), secrets),
        "config_line": (
            line if isinstance(line, int) and not isinstance(line, bool) else None
        ),
        "outcome": _opt_str(getattr(issue, "outcome", None), secrets),
        "message": scrub(message, secrets),
        "label": label,
        "details": _capped(getattr(issue, "details", None), secrets),
    }


def _scrub_value(value: Any, secrets: Iterable[str]) -> Any:
    if isinstance(value, str):
        return scrub(value, secrets)
    if isinstance(value, dict):
        return {
            scrub(str(k), secrets): _scrub_value(v, secrets) for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [_scrub_value(v, secrets) for v in value]
    return value


def contract_issues_from_error(
    exc: Any, secrets: Iterable[str] = ()
) -> list[ContractIssueReport]:
    """Scrubbed copies of the issues of a ``ContractValidationError``."""
    secrets = tuple(secrets)
    issues = getattr(exc, "errors", None)
    if not isinstance(issues, list):
        return []
    reports = []
    for issue in issues:
        try:
            reports.append(ContractIssueReport(**_issue_fields(issue, secrets)))
        except (AttributeError, TypeError, ValueError) as exc:
            # A malformed issue drops only itself, never the rejection or
            # its readable siblings.
            _log_unreadable("contract issue", exc)
    return reports


def contract_findings_from_result(
    result: Any, secrets: Iterable[str] = ()
) -> ContractFindings:
    """The ``contract_validation`` warnings, truncation and coverage of a
    save response or a ``ContractValidationError``, scrubbed. Empty for any
    shape it does not recognise."""
    try:
        secrets = tuple(secrets)
        raw = getattr(result, "warnings", None)
        warnings = [
            ContractWarningReport(
                **_issue_fields(w, secrets),
                kind=_opt_str(getattr(w, "kind", None), secrets),
            )
            for w in (raw if isinstance(raw, list) else [])
            if is_contract_warning(getattr(w, "kind", None))
        ]
        truncated = getattr(result, "warnings_truncated", 0)
        coverage = getattr(result, "coverage", None)
        dumped = coverage.model_dump() if hasattr(coverage, "model_dump") else None
        return ContractFindings(
            warnings=warnings,
            warnings_truncated=truncated
            if isinstance(truncated, int) and not isinstance(truncated, bool)
            else 0,
            coverage=_scrub_value(dumped, secrets) if dumped else None,
        )
    except (AttributeError, TypeError, ValueError) as exc:
        # Never fail a save over its report, but do not hide an SDK shape change.
        _log_unreadable("contract findings", exc)
        return ContractFindings()


class PlatformRejectionError(ApplyError):
    """The platform rejected a create/update call.

    Keeps only the scrubbed message, the HTTP status and the parsed field
    errors; the original exception (whose request body holds the resolved
    credentials) is deliberately not kept, so a printed traceback cannot
    show it.
    """

    def __init__(
        self,
        error_type: str,
        entity_kind: str,
        entity_name: str,
        cause: ApiError | requests.HTTPError,
        secrets: Iterable[str] = (),
        typed_errors: bool = False,
    ):
        secrets = tuple(secrets)
        self.contract_issues: list[ContractIssueReport] | None = None
        self.contract: ContractFindings | None = None
        if isinstance(cause, ContractValidationError):
            # Copy, then keep only the copies: the exception holds the
            # response and request.
            self.status_code = getattr(cause.response, "status_code", None)
            self.structured_errors: list[FieldError] | None = None
            self.contract_issues = contract_issues_from_error(cause, secrets) or None
            found = contract_findings_from_result(cause, secrets)
            self.contract = None if found.is_empty() else found
        else:
            self.status_code, body = _status_and_body(cause)
            self.structured_errors = _parse_field_errors(body, secrets, typed_errors)
        super().__init__(
            error_type, entity_kind, entity_name, scrub(str(cause), secrets)
        )


class DeclinedCreateError(PlatformRejectionError):
    """The platform answered a create with success but saved nothing.

    There is no SDK error to wrap, so the parent constructor is skipped.
    """

    def __init__(
        self, error_type: str, entity_kind: str, entity_name: str, reason: str
    ):
        ApplyError.__init__(self, error_type, entity_kind, entity_name, reason)
        self.status_code = None
        self.structured_errors = None

    def scrubbed(self, secrets: Iterable[str]) -> "DeclinedCreateError":
        """The same error with the platform's text scrubbed, then capped (the
        cap comes second so it cannot cut a secret and leave a prefix)."""
        return DeclinedCreateError(
            self.error_type,
            self.entity_kind,
            self.entity_name,
            scrub(self.reason, secrets)[:_DETAIL_LIMIT],
        )


_DETAIL_LIMIT = 500


def _request_path(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    url = getattr(response, "url", None)
    return urlsplit(url).path if isinstance(url, str) else ""


def platform_detail(exc: BaseException) -> str | None:
    """``"<status>: <message>"`` of a platform HTTP error, else ``None``.

    Without a parsable message the status (and the request path, when known)
    is still returned, so an expired token and a wrong id stay distinguishable.

    For errors that do not pass through ``PlatformRejectionError`` (a failing
    read while planning): ``requests.HTTPError`` keeps the platform's
    explanation only in its response, not in ``str(exc)``. Not scrubbed:
    callers scrub with the secrets they know. Capped.
    """
    if not isinstance(exc, PLATFORM_ERRORS):
        return None
    status, body = _status_and_body(exc)
    if status is None:
        return None
    errors = _parse_field_errors(body)
    if not errors:
        return f"{status} {_request_path(exc)}".strip()
    message = "; ".join(e.message for e in errors)
    return f"{status}: {message[:_DETAIL_LIMIT]}"
