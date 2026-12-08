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


"""Failures are reported without leaking a secret."""

from types import SimpleNamespace

import pytest
from codemie_sdk.exceptions import ApiError
from pydantic import BaseModel
from codemie_iac.envelope import DocumentKind
from codemie_iac.plan_apply import bulk_create
from codemie_iac.plan_apply.bulk_create import BulkCreator
from codemie_iac.plan_apply.credentials import EnvCredentialResolver
from codemie_iac.plan_apply.errors import ApplyError, PlatformRejectionError
from codemie_iac.plan_apply.kinds import _build
from codemie_iac.plan_apply.single_apply import SingleEntityPlanner
from codemie_iac.specs.category import CategorySpec
from .fakes import (
    FakeAssistants,
    FakeClient,
)

from .write_helpers import (
    CREDS,
    SECRET,
    TARGET,
    _assistant,
    _doc,
    _mcp_assistant,
    _real_http_error,
)


def test_invalid_body_reason_never_contains_input_values():
    class Req(BaseModel):
        count: int

    with pytest.raises(ApplyError) as info:
        _build(Req, {"count": SECRET}, _assistant())
    text = f"{info.value} {info.value.reason} {info.value.__cause__!r}"
    assert SECRET not in text
    assert "count" in info.value.reason


def test_platform_rejection_scrubs_revealed_secrets():
    cause = ApiError(f"bad token {SECRET}", 422)
    cause.response = {"detail": [{"loc": ["body", "f"], "msg": f"x {SECRET}"}]}
    error = PlatformRejectionError(
        "platform_rejection", "assistant", "a", cause, [SECRET]
    )
    assert SECRET not in f"{error} {error.reason} {error.structured_errors}"


def test_bulk_failure_reason_does_not_leak_revealed_secret():
    client = FakeClient(
        assistants=FakeAssistants(create=ApiError(f"echo {SECRET}", 422))
    )
    creator = BulkCreator(client, credentials=EnvCredentialResolver(CREDS))
    report = creator.create_all([_mcp_assistant()], TARGET)
    assert report.failed.error_type == "platform_rejection"
    assert SECRET not in report.model_dump_json()


def test_bulk_real_http_error_becomes_a_scrubbed_platform_rejection():
    client = FakeClient(
        assistants=FakeAssistants(create=_real_http_error(f"422 for {SECRET}"))
    )
    creator = BulkCreator(client, credentials=EnvCredentialResolver(CREDS))
    report = creator.create_all([_mcp_assistant()], TARGET)
    assert report.failed.error_type == "platform_rejection"
    assert report.failed.structured_errors[0].field == "token"
    assert SECRET not in report.model_dump_json()


def test_single_apply_real_http_error_is_scrubbed_and_not_chained():
    client = FakeClient(
        assistants=FakeAssistants(create=_real_http_error(f"422 for {SECRET}"))
    )
    planner = SingleEntityPlanner(client, EnvCredentialResolver(CREDS))
    with pytest.raises(PlatformRejectionError) as info:
        planner.apply(_mcp_assistant(), None, TARGET)
    error = info.value
    assert SECRET not in f"{error} {error.reason} {error.structured_errors}"
    assert error.__cause__ is None and error.__context__ is None


def test_unexpected_error_keeps_created_list_and_reports_failure(monkeypatch):
    original = bulk_create.build_resolved

    def flaky(document, ctx):
        if document.meta.name == "second":
            raise RuntimeError("boom")
        return original(document, ctx)

    monkeypatch.setattr(bulk_create, "build_resolved", flaky)
    docs = [
        _doc(DocumentKind.CATEGORY, "cat", CategorySpec(name="cat")),
        _assistant("second"),
    ]
    report = BulkCreator(FakeClient()).create_all(docs, TARGET)
    assert [e.name for e in report.created] == ["cat"]
    assert report.failed.name == "second"
    assert report.failed.error_type == "apply_failed"


def _contract_error(secret=SECRET):
    import requests
    from codemie_sdk.exceptions import ContractValidationError
    from codemie_sdk.models.workflow_validation import ContractIssue

    response = requests.Response()
    response.status_code = 400
    response.request = requests.Request(
        "PUT", "https://x/v1/workflows/w", data=secret
    ).prepare()
    original = requests.HTTPError("bad", response=response)
    issue = ContractIssue(
        state_id="s1",
        path="input_schema.x",
        config_path="states[0]",
        config_line=7,
        outcome="ERROR",
        message=f"bad {secret}",
    )
    try:
        raise ContractValidationError(
            f"rejected {secret}", errors=[issue, issue], warnings=[], response=response
        ) from original
    except ContractValidationError as exc:
        return exc


def test_contract_rejection_copies_scrubbed_issues_and_drops_exception():
    from codemie_iac.plan_apply.errors import ContractIssueReport

    error = PlatformRejectionError(
        "platform_rejection", "workflow", "w", _contract_error(), [SECRET]
    )
    assert error.structured_errors is None
    assert len(error.contract_issues) == 2
    report = error.contract_issues[0]
    assert isinstance(report, ContractIssueReport)
    assert (report.state_id, report.path, report.config_path) == (
        "s1",
        "input_schema.x",
        "states[0]",
    )
    assert (report.config_line, report.outcome) == (7, "ERROR")
    assert SECRET not in f"{error} {error.reason} {error.contract_issues}"
    assert error.__cause__ is None and error.__context__ is None
    assert not any(
        isinstance(v, BaseException) or hasattr(v, "request")
        for v in vars(error).values()
    )


def test_non_contract_rejection_has_no_contract_issues():
    cause = ApiError("x", 422)
    error = PlatformRejectionError("platform_rejection", "assistant", "a", cause)
    assert error.contract_issues is None


def _typed_rejection(details, secret=SECRET):
    cause = ApiError("rejected", 400)
    cause.response = {"error": {"message": f"outer {secret}", "details": details}}
    return PlatformRejectionError(
        "platform_rejection", "workflow", "w", cause, [secret], typed_errors=True
    )


def test_typed_non_contract_rejection_maps_details_errors_to_field_errors():
    error = _typed_rejection(
        {
            "errors": [
                {
                    "state_id": "s1",
                    "path": "tools.0",
                    "message": f"nope {SECRET}",
                    "config_line": 12,
                },
                "junk",
                {"path": "p"},
            ]
        }
    )
    item, unread = error.structured_errors
    assert item.field == "s1: tools.0"
    assert "nope" in item.message and "line 12" in item.message
    assert SECRET not in f"{item}"
    assert (unread.field, unread.message) == (
        "(request)",
        "2 more error(s) could not be read",
    )


def test_typed_rejection_with_no_readable_items_keeps_the_fallback():
    error = _typed_rejection({"errors": ["junk", {"path": "p"}], "message": "inner"})
    (only,) = error.structured_errors
    assert only.field == "(request)"
    assert "inner" in only.message and "could not be read" not in only.message


def test_typed_rejection_with_all_items_readable_adds_no_count():
    error = _typed_rejection({"errors": [{"message": "a"}, {"message": "b"}]})
    assert [e.message for e in error.structured_errors] == ["a", "b"]


def test_typed_detail_item_keeps_outcome_and_config_path_scrubbed_and_capped():
    error = _typed_rejection(
        {
            "errors": [
                {
                    "message": "bad",
                    "outcome": "ERROR",
                    "config_path": f"states[0].{SECRET}",
                    "config_line": True,
                },
                {"message": "long", "config_path": "x" * 2000},
            ]
        }
    )
    first, second = error.structured_errors
    assert "ERROR" in first.message and "states[0]." in first.message
    assert SECRET not in first.message
    assert "line" not in first.message
    assert len(second.message) < 1000


def test_typed_detail_item_appends_scrubbed_capped_details_text():
    error = _typed_rejection(
        {
            "errors": [
                {
                    "message": "Resource not found",
                    "details": f"Assistant 'abc' does not exist {SECRET}",
                },
                {"message": "YAML parsing failed", "details": "mapping at line 3"},
                {"message": "long", "details": "y" * 2000},
                {"message": "plain", "details": ""},
            ]
        }
    )
    found, yaml_error, long, plain = error.structured_errors
    assert "Resource not found" in found.message
    assert "Assistant 'abc' does not exist" in found.message
    assert SECRET not in found.message
    assert "mapping at line 3" in yaml_error.message
    assert len(long.message) < 1000
    assert plain.message == "plain"


def test_typed_non_contract_rejection_without_items_keeps_outer_and_details_message():
    error = _typed_rejection({"message": f"inner {SECRET}", "errors": []})
    (item,) = error.structured_errors
    assert "outer" in item.message and "inner" in item.message
    assert SECRET not in item.message


def test_untyped_dict_details_unchanged():
    cause = ApiError("rejected", 400)
    cause.response = {
        "error": {"message": "outer", "details": {"errors": [{"message": "m"}]}}
    }
    error = PlatformRejectionError("platform_rejection", "workflow", "w", cause)
    assert [e.message for e in error.structured_errors] == ["outer"]


def test_contract_findings_from_result_maps_and_scrubs():
    from codemie_sdk.models.workflow_validation import (
        ContractCoverage,
        ContractIssue,
        WorkflowSaveResult,
    )
    from codemie_iac.plan_apply.errors import contract_findings_from_result

    result = WorkflowSaveResult(
        {"id": "1"},
        warnings=[
            ContractIssue(
                kind="contract_validation",
                state_id="s",
                outcome="UNVERIFIED",
                message=f"m {SECRET}",
            ),
            ContractIssue(kind="integration", message="other"),
        ],
        coverage=ContractCoverage(validated_states=1, total_states=2),
        warnings_truncated=3,
    )
    found = contract_findings_from_result(result, [SECRET])
    assert [w.message for w in found.warnings] == ["m [redacted]"]
    assert found.warnings[0].kind == "contract_validation"
    assert found.warnings_truncated == 3
    assert found.coverage["total_states"] == 2
    assert not found.is_empty()


def test_contract_findings_from_malformed_result_is_empty():
    from codemie_iac.plan_apply.errors import contract_findings_from_result

    for bad in (None, {}, {"id": "1"}, object(), "x"):
        assert contract_findings_from_result(bad, []).is_empty()


def test_failed_entity_copies_contract_issues_and_omits_when_empty():
    error = PlatformRejectionError(
        "platform_rejection", "workflow", "w", _contract_error(), [SECRET]
    )
    doc = _assistant()
    failed = bulk_create._failed(doc, error)
    assert len(failed.contract_issues) == 2
    plain = bulk_create._failed(doc, ApplyError("t", "workflow", "w", "r"))
    assert plain.contract_issues is None
    assert "contract_issues" not in plain.model_dump(mode="json")
    assert "contract_issues" in failed.model_dump(mode="json")


# --- findings returned with a contract rejection ------------------------------


def _contract_error_with_findings(secret=SECRET):
    from codemie_sdk.models.workflow_validation import ContractCoverage, ContractIssue

    exc = _contract_error(secret)
    exc.warnings = [
        ContractIssue(
            kind="contract_validation",
            state_id="s2",
            path="input_schema.y",
            outcome="UNVERIFIED",
            message=f"unsure {secret}",
        ),
        ContractIssue(kind="integration", state_id="zz", message="not shown"),
    ]
    exc.warnings_truncated = 3
    exc.coverage = ContractCoverage(
        validated_states=1, total_states=2, uncovered_state_ids=[f"u-{secret}"]
    )
    return exc


def test_contract_rejection_keeps_scrubbed_findings():
    error = PlatformRejectionError(
        "platform_rejection", "workflow", "w", _contract_error_with_findings(), [SECRET]
    )
    assert len(error.contract_issues) == 2
    assert [w.state_id for w in error.contract.warnings] == ["s2"]
    assert error.contract.warnings_truncated == 3
    assert error.contract.coverage["total_states"] == 2
    assert SECRET not in str(error.contract.model_dump())


def test_contract_rejection_without_findings_has_none():
    error = PlatformRejectionError(
        "platform_rejection", "workflow", "w", _contract_error(), [SECRET]
    )
    assert error.contract is None


def test_failed_entity_copies_rejection_findings_and_omits_when_empty():
    error = PlatformRejectionError(
        "platform_rejection", "workflow", "w", _contract_error_with_findings(), [SECRET]
    )
    failed = bulk_create._failed(_assistant(), error)
    assert failed.model_dump(mode="json")["contract"]["warnings_truncated"] == 3
    bare = PlatformRejectionError(
        "platform_rejection", "workflow", "w", _contract_error(), [SECRET]
    )
    plain = bulk_create._failed(_assistant(), bare)
    assert "contract" not in plain.model_dump(mode="json")


def test_typed_detail_text_cut_cannot_leave_a_secret_prefix():
    error = _typed_rejection(
        {
            "errors": [
                {
                    "message": "m",
                    "details": "x" * 190 + SECRET,
                    "outcome": "o" * 190 + SECRET,
                    "config_path": "p" * 190 + SECRET,
                }
            ]
        }
    )
    message = error.structured_errors[0].message
    assert SECRET[:4] not in message


def test_contract_findings_logs_when_the_result_shape_breaks(caplog):
    from codemie_iac.plan_apply.errors import contract_findings_from_result

    class Coverage:
        def model_dump(self):
            raise TypeError("sdk changed")

    class Broken:
        warnings = []
        coverage = Coverage()

    with caplog.at_level("WARNING"):
        assert contract_findings_from_result(Broken(), []).is_empty()
    assert "could not read contract findings (TypeError)" in caplog.text


def _issue(**kw):
    from codemie_sdk.models.workflow_validation import ContractIssue

    return ContractIssue(**kw)


def _fields(issue, secrets=()):
    from codemie_iac.plan_apply.errors import contract_issues_from_error

    exc = SimpleNamespace(errors=[issue])
    return contract_issues_from_error(exc, secrets)[0]


def test_issue_report_reads_label_from_meta_and_keeps_details():
    report = _fields(
        _issue(message="m", meta={"label": "Lbl"}, details="why", id="e-1")
    )
    assert (report.label, report.details, report.message) == ("Lbl", "why", "m")


def test_issue_report_details_that_are_not_strings_are_serialised():
    assert _fields(_issue(message="m", details={"b": 1, "a": [2]})).details == (
        '{"a": [2], "b": 1}'
    )
    assert _fields(_issue(message="m", details=7)).details == "7"
    assert _fields(_issue(message="m", details="")).details is None


def test_issue_report_scrubs_before_capping_label_and_details():
    from codemie_iac.plan_apply.errors import _DIAGNOSTIC_LIMIT

    pad = "x" * (_DIAGNOSTIC_LIMIT - 6)
    report = _fields(
        _issue(
            message="m",
            meta={"label": pad + SECRET},
            details=pad + SECRET,
        ),
        [SECRET],
    )
    for value in (report.label, report.details):
        assert len(value) <= _DIAGNOSTIC_LIMIT
        assert SECRET not in value and SECRET[:4] not in value


def test_issue_report_message_falls_back_to_label_then_id():
    assert _fields(_issue(message=None, meta={"label": "Lbl"}, id="e")).message == "Lbl"
    assert _fields(_issue(message=None, id="e-1")).message == "e-1"
    assert _fields(_issue(message=None)).message == ""


def test_long_label_without_message_is_capped_and_printed_once():
    from codemie_iac.plan_apply.errors import _DIAGNOSTIC_LIMIT

    report = _fields(_issue(message=None, meta={"label": "L" * 300}))
    assert report.label == "L" * _DIAGNOSTIC_LIMIT
    assert report.message == report.label


def test_issue_config_line_rejects_a_bool():
    from codemie_iac.plan_apply.errors import contract_issues_from_error

    class _Issue:
        message = "m"
        config_line = True

    class _Err:
        errors = [_Issue()]

    (report,) = contract_issues_from_error(_Err())
    assert report.config_line is None


def test_coverage_keys_are_scrubbed():
    from codemie_iac.plan_apply.errors import contract_findings_from_result

    class _Coverage:
        def model_dump(self):
            return {f"key-{SECRET}": {f"inner-{SECRET}": ["v"]}}

    class _Result:
        warnings = []
        warnings_truncated = 0
        coverage = _Coverage()

    found = contract_findings_from_result(_Result(), [SECRET])
    assert SECRET not in str(found.coverage)


class _UnreadableIssue:
    """An issue whose fields raise a non-AttributeError on read."""

    message = "m"

    def __getattr__(self, name):
        raise TypeError(name)


def test_malformed_contract_issue_drops_only_itself_and_logs(caplog):
    from codemie_iac.plan_apply.errors import contract_issues_from_error

    class _Err:
        errors = [_UnreadableIssue(), _issue(state_id="s", message="kept")]

    with caplog.at_level("WARNING"):
        (report,) = contract_issues_from_error(_Err())
    assert (report.state_id, report.message) == ("s", "kept")
    assert "could not read contract issue" in caplog.text


def _rejection_with_unreadable_parts():
    """A rejection built inside the SDK handler, as the apply code does."""
    from codemie_sdk.exceptions import ContractValidationError

    class _Coverage:
        def model_dump(self):
            raise TypeError("sdk changed")

    try:
        raise ContractValidationError(
            f"rejected {SECRET}",
            errors=[_UnreadableIssue(), _issue(state_id="s", message="kept")],
            warnings=[],
            coverage=_Coverage(),
        )
    except ContractValidationError as exc:
        return PlatformRejectionError(
            "platform_rejection", "workflow", "w", exc, [SECRET]
        )


def test_projection_failure_log_never_carries_the_rejection_text(caplog):
    with caplog.at_level("WARNING"):
        error = _rejection_with_unreadable_parts()
    assert [i.message for i in error.contract_issues] == ["kept"]
    assert "could not read contract issue" in caplog.text
    assert "could not read contract findings" in caplog.text
    assert "TypeError" in caplog.text
    assert SECRET not in caplog.text
    assert not any(r.exc_info for r in caplog.records)
