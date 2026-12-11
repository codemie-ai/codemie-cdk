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

"""Text and JSON rendering of plan/apply results and errors.

Every renderer returns a ``str``. Only engine-scrubbed fields (``reason``,
``structured_errors``) are used for errors, never ``str(exc)``; the final
output is additionally passed through ``scrub()`` with any extra ``secrets``.
"""

import json
import re
from collections.abc import Iterable, Mapping
from typing import Any

from pydantic import ValidationError

from ..plan_apply import (
    ApplyError,
    ApplyResult,
    BulkCreateReport,
    Plan,
)
from ..plan_apply.errors import is_contract_warning, platform_detail, scrub
from ..plan_apply.path_diff import ABSENT, PATH_DIFF_FIELDS, changed_paths, has_masked
from .documents import InvalidDocumentError
from .exit_status import ExitStatus
from .target_config import ConfigError

__all__ = [
    "render_apply_result",
    "render_bulk_report",
    "render_error",
    "render_plan",
    "write_text",
]


def _scrub_value(value: Any, secrets: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        return scrub(value, secrets)
    if isinstance(value, dict):
        return {
            _scrub_value(k, secrets): _scrub_value(v, secrets) for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_value(v, secrets) for v in value]
    return value


def _emit_json(payload: dict, status: ExitStatus, secrets: Iterable[str]) -> str:
    payload = {
        **payload,
        "status": ExitStatus(status).name.lower(),
        "exit_code": int(status),
    }
    return (
        json.dumps(_scrub_value(payload, tuple(secrets)), indent=2, default=str) + "\n"
    )


def write_text(out: Any, text: str) -> None:
    """Write ``text`` to ``out`` in one call, escaping what ``out`` cannot encode.

    By the time a result is printed the platform has usually acted, so a
    ``UnicodeEncodeError`` here must not look like a failed command. Not for
    export, whose stdout is a document that escaping would corrupt.
    """
    encoding = getattr(out, "encoding", None) or "utf-8"
    out.write(text.encode(encoding, errors="backslashreplace").decode(encoding))


def _emit_text(lines: list[str], secrets: Iterable[str]) -> str:
    return scrub("\n".join(lines), tuple(secrets)) + "\n"


def _val(value: Any) -> str:
    if value is ABSENT:
        return "-"
    return json.dumps(value, default=str, sort_keys=True)


def _field_error_lines(errors: Any, indent: str = "  ") -> list[str]:
    return [f"{indent}- {_plain(e.field)}: {_plain(e.message)}" for e in errors or []]


CREDENTIALS_HINT = "credentials are not compared; use --update-credentials to rotate"


def _plan_warning_lines(plan: Plan) -> list[str]:
    """``cannot_compare`` warnings; credential findings become one hint, shown
    only when the plan has no difference (the apply writes them then anyway)."""
    hint_only = plan.is_empty
    lines = [
        f"warning: cannot compare {c.field}: {c.reason}"
        for c in plan.cannot_compare
        if not (hint_only and c.credential)
    ]
    if hint_only and any(c.credential for c in plan.cannot_compare):
        lines.append(CREDENTIALS_HINT)
    return lines


MASKED_NOTE = "    note: MCP credential fields are masked; changes there are not listed"


def _full_value_lines(d: Any) -> list[str]:
    return [
        f"    document: {_val(d.document_value)}",
        f"    live:     {_val(d.live_value)}",
    ]


def _path_lines(paths: list[tuple[str, Any, Any]]) -> list[str]:
    lines: list[str] = []
    for path, document, live in paths:
        lines += [f"    {_plain(path)}", f"      document: {_val(document)}"]
        lines.append(f"      live:     {_val(live)}")
    return lines


def _difference_lines(d: Any) -> list[str]:
    """Changed paths for a path-diff field, else the full document and live values.

    For a structured path-diff field, a masked value on either side adds the note.
    Values that are identical once masked print the note alone: the only change
    is one the plan cannot show.
    """
    if d.field not in PATH_DIFF_FIELDS:
        return _full_value_lines(d)
    structured = isinstance(d.document_value, Mapping) and isinstance(
        d.live_value, Mapping
    )
    note = (
        [MASKED_NOTE]
        if structured and (has_masked(d.document_value) or has_masked(d.live_value))
        else []
    )
    paths = changed_paths(d.document_value, d.live_value)
    if paths is not None:
        return _path_lines(paths) + note
    if note and d.document_value == d.live_value:
        return note
    return _full_value_lines(d) + note


def render_plan(
    plan: Plan,
    *,
    json_output: bool,
    status: ExitStatus,
    secrets: Iterable[str] = (),
) -> str:
    """Render a plan: differences, and ``cannot_compare`` as warnings."""
    if json_output:
        return _emit_json(plan.model_dump(mode="json"), status, secrets)
    lines = ["No differences." if plan.is_empty else "Differences:"]
    for d in plan.differences:
        lines.append(f"  {d.field}")
        lines += _difference_lines(d)
    lines += _plan_warning_lines(plan)
    return _emit_text(lines, secrets)


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]+")


def _plain(value: Any) -> str:
    """A printed backend string with control characters collapsed to a space."""
    return _CONTROL.sub(" ", str(value)).strip()


def _issue_parts(issue: Any, with_config: bool) -> list[str]:
    parts = [_plain(issue.state_id)] if issue.state_id else []
    if issue.path:
        parts.append(_plain(issue.path))
    if with_config and (issue.config_path or issue.config_line is not None):
        where = _plain(issue.config_path) if issue.config_path else "line"
        sep = ":" if issue.config_path else " "
        line = f"{sep}{issue.config_line}" if issue.config_line is not None else ""
        parts.append(f"({where}{line})")
    if issue.outcome:
        parts.append(f"[{_plain(issue.outcome)}]")
    text = _plain(issue.message)
    label = _plain(issue.label) if issue.label else ""
    if label and label != text:
        text = f"{text} ({label})"
    if issue.details:
        text = f"{text}: {_plain(issue.details)}"
    parts.append(text)
    return parts


def _contract_lines(findings: Any, indent: str = "  ") -> list[str]:
    """Warnings, truncation count and coverage of a save, as text lines."""
    if findings is None:
        return []
    lines = [
        f"{indent}warning: {' '.join(_issue_parts(w, False))}"
        for w in findings.warnings
        if is_contract_warning(w.kind)
    ]
    if findings.warnings_truncated > 0:
        lines.append(f"{indent}warnings truncated: {findings.warnings_truncated}")
    if findings.coverage:
        lines.append(f"{indent}coverage: {_val(findings.coverage)}")
    return lines


def _issue_lines(issues: Any, indent: str = "  ") -> list[str]:
    """One ``error:`` line per contract issue."""
    return [f"{indent}error: {' '.join(_issue_parts(i, True))}" for i in issues or []]


def _contract_payload(data: dict) -> dict:
    """Keep only ``contract_validation`` warnings in a dumped result."""
    contract = data.get("contract")
    if contract:
        contract["warnings"] = [
            w
            for w in contract.get("warnings", [])
            if is_contract_warning(w.get("kind"))
        ]
    return data


def _id_suffix(entity_id: str | None) -> str:
    # The platform does not return an id for every kind (e.g. integrations).
    return f" (id: {entity_id})" if entity_id else ""


def _differs_line(fields: list[str], indent: str) -> list[str]:
    return [f"{indent}differs: {', '.join(fields)}"] if fields else []


def _apply_headline(result: ApplyResult) -> str:
    if result.skipped:
        return f"skipped (already exists){_id_suffix(result.id)}"
    if result.created:
        return f"created{_id_suffix(result.id)}"
    if not result.changed:
        return f"no change made{_id_suffix(result.id)}"
    return f"updated{_id_suffix(result.id)}"


def render_apply_result(
    result: ApplyResult,
    *,
    json_output: bool,
    status: ExitStatus,
    secrets: Iterable[str] = (),
) -> str:
    """Render a single-entity apply outcome."""
    if json_output:
        return _emit_json(
            _contract_payload(result.model_dump(mode="json")), status, secrets
        )
    lines = [_apply_headline(result)]
    lines += _differs_line(result.differing_fields, "")
    lines += [CREDENTIALS_HINT] if result.credentials_not_compared else []
    lines += [f"warning: could not compare {f}" for f in result.uncomparable]
    lines += _contract_lines(result.contract)
    return _emit_text(lines, secrets)


def render_bulk_report(
    report: BulkCreateReport,
    *,
    json_output: bool,
    status: ExitStatus,
    secrets: Iterable[str] = (),
) -> str:
    """Render a bulk create report: created and skipped entities and the first failure."""
    if json_output:
        data = report.model_dump(mode="json")
        for entry in data.get("created", []):
            _contract_payload(entry)
        if data.get("failed"):
            _contract_payload(data["failed"])
        return _emit_json(data, status, secrets)
    lines = [f"created {len(report.created)}:"]
    for c in report.created:
        lines.append(f"  {c.kind.value}/{_plain(c.name)}{_id_suffix(c.id)}")
        lines += _contract_lines(c.contract, "    ")
    if report.skipped:
        lines.append(f"skipped (already exists) {len(report.skipped)}:")
        for e in report.skipped:
            lines.append(f"  {e.kind.value}/{_plain(e.name)}{_id_suffix(e.id)}")
            lines += _differs_line(e.differing_fields, "    ")
    failed = report.failed
    if failed is not None:
        lines.append(
            f"failed: {failed.kind.value}/{_plain(failed.name)} [{failed.error_type}]"
        )
        lines.append(f"  reason: {_plain(failed.reason)}")
        lines += _field_error_lines(failed.structured_errors)
        lines += _issue_lines(failed.contract_issues)
        lines += _contract_lines(failed.contract)
    return _emit_text(lines, secrets)


def _validation_reason(exc: ValidationError) -> str:
    """``loc: message`` per problem; never the offending input value."""
    return "; ".join(
        f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors()
    )


def _error_payload(exc: BaseException) -> dict:
    if isinstance(exc, ApplyError):
        errors = getattr(exc, "structured_errors", None)
        payload = {
            "error_type": exc.error_type,
            "kind": exc.entity_kind,
            "name": exc.entity_name,
            "reason": exc.reason,
            "structured_errors": (
                [e.model_dump(mode="json") for e in errors] if errors else None
            ),
        }
        issues = getattr(exc, "contract_issues", None)
        if issues:
            payload["contract_issues"] = [i.model_dump(mode="json") for i in issues]
        contract = getattr(exc, "contract", None)
        if contract is not None:
            payload["contract"] = contract.model_dump(mode="json")
        return _contract_payload(payload)
    if isinstance(exc, (ConfigError, InvalidDocumentError)):
        reason = str(exc)
    elif isinstance(exc, ValidationError):
        reason = _validation_reason(exc)
    else:
        reason = platform_detail(exc)  # the HTTP response body, scrubbed on emit
    return {"error_type": type(exc).__name__, "reason": reason}


def _error_lines(exc: BaseException, payload: dict) -> list[str]:
    if isinstance(exc, ApplyError):
        lines = [
            f"error: {_plain(payload['kind'])}/{_plain(payload['name'])} "
            f"[{payload['error_type']}]",
            f"  reason: {_plain(payload['reason'])}",
        ]
        lines += _field_error_lines(getattr(exc, "structured_errors", None))
        lines += _issue_lines(getattr(exc, "contract_issues", None))
        return lines + _contract_lines(getattr(exc, "contract", None))
    if payload["reason"]:
        return [f"error: {payload['error_type']}: {_plain(payload['reason'])}"]
    return [f"error: {payload['error_type']}"]


def render_error(
    exc: BaseException,
    *,
    json_output: bool,
    status: ExitStatus,
    secrets: Iterable[str] = (),
) -> str:
    """Render an error from its scrubbed fields; never ``str(exc)``.

    Only ``ConfigError`` and ``InvalidDocumentError`` (documented secret-free)
    expose their message.
    """
    payload = _error_payload(exc)
    if json_output:
        return _emit_json(payload, status, secrets)
    return _emit_text(_error_lines(exc, payload), secrets)
