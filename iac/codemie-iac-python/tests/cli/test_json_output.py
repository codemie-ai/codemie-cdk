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

"""Text and JSON renderings carry the same facts and JSON round-trips."""

import json

from codemie_sdk.exceptions import ApiError

from codemie_iac.cli.exit_status import ExitStatus
from codemie_iac.cli.render import (
    render_apply_result,
    render_bulk_report,
    render_error,
    render_plan,
)
from codemie_iac.plan_apply import (
    ApplyResult,
    BulkCreateReport,
    CannotCompare,
    CreatedEntity,
    Difference,
    FailedEntity,
    FieldError,
    Plan,
    PlatformRejectionError,
    SkippedEntity,
    UnresolvedReferenceError,
)
from codemie_iac.envelope import DocumentKind


def _plan():
    return Plan(
        differences=[
            Difference(field="description", document_value="new", live_value="old")
        ],
        cannot_compare=[
            CannotCompare(field="credentials.token", reason="secret not comparable")
        ],
    )


def test_plan_text_lists_difference_and_warning():
    text = render_plan(_plan(), json_output=False, status=ExitStatus.CHANGES_PENDING)
    assert "description" in text and "new" in text and "old" in text
    assert "warning" in text.lower() and "credentials.token" in text


def test_plan_json_round_trips_with_status():
    data = json.loads(
        render_plan(_plan(), json_output=True, status=ExitStatus.CHANGES_PENDING)
    )
    assert data["differences"][0] == {
        "field": "description",
        "document_value": "new",
        "live_value": "old",
    }
    assert data["cannot_compare"][0]["field"] == "credentials.token"
    assert data["status"] == "changes_pending" and data["exit_code"] == 1


def test_apply_created_text_and_json():
    result = ApplyResult(id="id-9", created=True)
    assert "id-9" in render_apply_result(
        result, json_output=False, status=ExitStatus.SUCCESS
    )
    data = json.loads(
        render_apply_result(result, json_output=True, status=ExitStatus.SUCCESS)
    )
    assert data["id"] == "id-9" and data["created"] is True and data["exit_code"] == 0


def test_apply_unchanged_says_no_change_made():
    result = ApplyResult(
        id="id-1", created=False, changed=False, uncomparable=["credentials.token"]
    )
    text = render_apply_result(result, json_output=False, status=ExitStatus.SUCCESS)
    assert "no change made" in text and "credentials.token" in text
    data = json.loads(
        render_apply_result(result, json_output=True, status=ExitStatus.SUCCESS)
    )
    assert data["changed"] is False and data["uncomparable"] == ["credentials.token"]


def test_apply_updated_text():
    result = ApplyResult(id="id-1", created=False)
    text = render_apply_result(result, json_output=False, status=ExitStatus.SUCCESS)
    assert "updated" in text.lower() and "no change made" not in text


def _report():
    return BulkCreateReport(
        created=[CreatedEntity(kind=DocumentKind.ASSISTANT, name="a1", id="i1")],
        failed=FailedEntity(
            kind=DocumentKind.SKILL,
            name="s1",
            error_type="platform_rejection",
            reason="bad request",
            structured_errors=[FieldError(field="name", message="too long")],
        ),
    )


def test_bulk_report_text_and_json_agree():
    text = render_bulk_report(
        _report(), json_output=False, status=ExitStatus.APPLY_FAILED
    )
    for fact in ("a1", "i1", "s1", "bad request", "name", "too long"):
        assert fact in text
    data = json.loads(
        render_bulk_report(_report(), json_output=True, status=ExitStatus.APPLY_FAILED)
    )
    assert data["created"][0]["name"] == "a1"
    assert data["failed"]["structured_errors"][0]["message"] == "too long"
    assert data["exit_code"] == 2 and data["status"] == "apply_failed"


def test_bulk_report_success_has_no_failure():
    report = BulkCreateReport(created=[], failed=None)
    data = json.loads(
        render_bulk_report(report, json_output=True, status=ExitStatus.SUCCESS)
    )
    assert data["failed"] is None


def test_error_platform_rejection_text_and_json():
    exc = PlatformRejectionError(
        "platform_rejection",
        "assistant",
        "a1",
        ApiError(
            "rejected",
            status_code=422,
            response={"detail": [{"loc": ["body", "name"], "msg": "bad"}]},
        ),
    )
    text = render_error(exc, json_output=False, status=ExitStatus.APPLY_FAILED)
    for fact in ("assistant", "a1", "rejected", "name", "bad"):
        assert fact in text
    data = json.loads(
        render_error(exc, json_output=True, status=ExitStatus.APPLY_FAILED)
    )
    assert data["kind"] == "assistant" and data["name"] == "a1"
    assert data["structured_errors"] == [{"field": "name", "message": "bad"}]
    assert data["exit_code"] == 2


def test_error_unresolved_reference_names_reference():
    exc = UnresolvedReferenceError(
        "unresolved_reference", "integration", "my-int", "not found"
    )
    text = render_error(exc, json_output=False, status=ExitStatus.UNRESOLVED_INPUT)
    assert "my-int" in text and "not found" in text
    data = json.loads(
        render_error(exc, json_output=True, status=ExitStatus.UNRESOLVED_INPUT)
    )
    assert data["name"] == "my-int" and data["reason"] == "not found"
    assert data["error_type"] == "unresolved_reference" and data["exit_code"] == 3


def test_error_other_exception_never_uses_message():
    class Odd(Exception):
        pass

    text = render_error(
        Odd("token=hunter2"), json_output=False, status=ExitStatus.INVALID_DOCUMENT
    )
    assert "hunter2" not in text and "Odd" in text


def test_report_without_skips_renders_no_skipped_block():
    text = render_bulk_report(
        BulkCreateReport(created=[]), json_output=False, status=ExitStatus.SUCCESS
    )
    assert "skipped" not in text


def test_apply_result_json_omits_empty_contract_and_keeps_nulls():
    from codemie_iac.plan_apply.errors import ContractFindings

    plain = json.loads(
        render_apply_result(
            ApplyResult(id=None, created=True),
            json_output=True,
            status=ExitStatus.SUCCESS,
        )
    )
    assert "contract" not in plain and plain["id"] is None
    empty = ApplyResult(id="i", created=True, contract=ContractFindings())
    assert "contract" not in empty.model_dump()
    full = ApplyResult(
        id="i", created=True, contract=ContractFindings(warnings_truncated=1)
    )
    assert full.model_dump()["contract"]["warnings_truncated"] == 1


def test_control_characters_collapsed_in_printed_backend_strings():
    from codemie_iac.plan_apply.errors import ContractFindings, ContractWarningReport

    found = ContractFindings(
        warnings=[
            ContractWarningReport(
                state_id="s", message="a\nb\x1b[31mc", kind="contract_validation"
            )
        ]
    )
    text = render_apply_result(
        ApplyResult(id="i", created=True, contract=found),
        json_output=False,
        status=ExitStatus.SUCCESS,
    )
    assert "\x1b" not in text
    assert "warning: s a b [31mc" in text


def test_bulk_report_shows_created_warnings_and_failed_issues():
    from codemie_iac.plan_apply.errors import (
        ContractFindings,
        ContractIssueReport,
        ContractWarningReport,
    )

    found = ContractFindings(
        warnings=[
            ContractWarningReport(state_id="s", message="m", kind="contract_validation")
        ],
        warnings_truncated=2,
    )
    report = BulkCreateReport(
        created=[
            CreatedEntity(kind=DocumentKind.WORKFLOW, name="w", id="1", contract=found)
        ],
        failed=FailedEntity(
            kind=DocumentKind.WORKFLOW,
            name="v",
            error_type="platform_rejection",
            reason="r",
            contract_issues=[
                ContractIssueReport(state_id="s2", path="p", message="bad")
            ],
        ),
    )
    text = render_bulk_report(report, json_output=False, status=ExitStatus.APPLY_FAILED)
    assert "    warning: s [" not in text and "warning: s m" in text
    assert "warnings truncated: 2" in text
    assert text.count("error: s2 p") == 1
    data = json.loads(
        render_bulk_report(report, json_output=True, status=ExitStatus.APPLY_FAILED)
    )
    assert data["failed"]["contract_issues"][0]["message"] == "bad"


def test_rejection_findings_json_keeps_only_contract_validation_warnings():
    from codemie_iac.plan_apply.errors import ContractFindings, ContractWarningReport

    found = ContractFindings(
        warnings=[
            ContractWarningReport(message="m", kind="contract_validation"),
            ContractWarningReport(message="other", kind="integration"),
        ]
    )
    report = BulkCreateReport(
        created=[],
        failed=FailedEntity(
            kind=DocumentKind.WORKFLOW,
            name="v",
            error_type="platform_rejection",
            reason="r",
            contract=found,
        ),
    )
    data = json.loads(
        render_bulk_report(report, json_output=True, status=ExitStatus.APPLY_FAILED)
    )
    assert [w["message"] for w in data["failed"]["contract"]["warnings"]] == ["m"]


def test_control_characters_in_coverage_are_escaped_in_text():
    from codemie_iac.plan_apply.errors import ContractFindings

    found = ContractFindings(coverage={"uncovered_state_ids": ["a\nb\x1b[31mc\x9b"]})
    text = render_apply_result(
        ApplyResult(id="i", created=True, contract=found),
        json_output=False,
        status=ExitStatus.SUCCESS,
    )
    assert "\x1b" not in text and "\x9b" not in text
    assert '  coverage: {"uncovered_state_ids": ["a\\nb\\u001b[31mc\\u009b"]}' in (
        text.splitlines()
    )


def test_control_characters_collapsed_in_reason_and_field_errors():
    exc = PlatformRejectionError(
        "platform_rejection",
        "workflow",
        "w",
        ApiError(
            "rejected",
            status_code=400,
            response={
                "error": {
                    "message": "m",
                    "details": {
                        "errors": [{"message": "bad\x1b[31m", "details": "x\x07\ny"}]
                    },
                }
            },
        ),
        typed_errors=True,
    )
    exc.reason = "r\x1b[2J\nerror: fake"
    for text in (
        render_error(exc, json_output=False, status=ExitStatus.APPLY_FAILED),
        render_error(
            ValueError("x"), json_output=False, status=ExitStatus.APPLY_FAILED
        ),
    ):
        assert not any(c in text for c in "\x1b\x07")
    text = render_error(exc, json_output=False, status=ExitStatus.APPLY_FAILED)
    assert "\n  reason: r [2J error: fake" in text
    assert "\nerror: fake" not in text


def _issue_error(*issues):
    from codemie_iac.plan_apply.errors import PlatformRejectionError

    exc = PlatformRejectionError.__new__(PlatformRejectionError)
    exc.error_type, exc.entity_kind, exc.entity_name = (
        "platform_rejection",
        "workflow",
        "w",
    )
    exc.reason, exc.structured_errors, exc.contract = "r", None, None
    exc.contract_issues = list(issues)
    return exc


def test_issues_differing_only_in_label_or_details_print_different_lines():
    from codemie_iac.plan_apply.errors import ContractIssueReport

    base = {"state_id": "s", "path": "p", "message": "m"}
    exc = _issue_error(
        ContractIssueReport(**base, label="A", details="one"),
        ContractIssueReport(**base, label="B", details="two"),
    )
    text = render_error(exc, json_output=False, status=ExitStatus.APPLY_FAILED)
    assert "  error: s p m (A): one" in text
    assert "  error: s p m (B): two" in text
    data = json.loads(
        render_error(exc, json_output=True, status=ExitStatus.APPLY_FAILED)
    )
    assert [(i["label"], i["details"]) for i in data["contract_issues"]] == [
        ("A", "one"),
        ("B", "two"),
    ]


def test_issue_label_equal_to_message_is_not_printed_twice():
    from codemie_iac.plan_apply.errors import ContractIssueReport

    exc = _issue_error(ContractIssueReport(message="Lbl", label="Lbl"))
    text = render_error(exc, json_output=False, status=ExitStatus.APPLY_FAILED)
    assert "  error: Lbl\n" in text and "(Lbl)" not in text


def test_issue_label_and_details_control_characters_are_collapsed():
    from codemie_iac.plan_apply.errors import ContractIssueReport

    exc = _issue_error(
        ContractIssueReport(message="m", label="a\nb\x1b[31m", details="c\x9bd\r\ne")
    )
    text = render_error(exc, json_output=False, status=ExitStatus.APPLY_FAILED)
    assert "  error: m (a b [31m): c d e\n" in text
    assert "\x1b" not in text and "\x9b" not in text


def test_warning_inherits_label_and_details():
    from codemie_iac.plan_apply.errors import ContractFindings, ContractWarningReport

    found = ContractFindings(
        warnings=[
            ContractWarningReport(
                message="m", label="L", details="d", kind="contract_validation"
            )
        ]
    )
    text = render_apply_result(
        ApplyResult(id="i", created=True, contract=found),
        json_output=False,
        status=ExitStatus.SUCCESS,
    )
    assert "  warning: m (L): d" in text


def test_config_line_prints_even_without_a_config_path():
    from codemie_iac.plan_apply.errors import ContractIssueReport

    exc = _issue_error(
        ContractIssueReport(state_id="s", message="m", config_line=12),
        ContractIssueReport(
            state_id="s", message="m", config_path="a.b", config_line=3
        ),
        ContractIssueReport(state_id="s", message="m", config_path="a.b"),
    )
    text = render_error(exc, json_output=False, status=ExitStatus.APPLY_FAILED)
    assert "  error: s (line 12) m\n" in text
    assert "  error: s (a.b:3) m\n" in text
    assert "  error: s (a.b) m\n" in text


def test_kind_filter_is_one_rule_for_text_and_json():
    from codemie_iac.plan_apply.errors import ContractFindings, ContractWarningReport

    found = ContractFindings(
        warnings=[
            ContractWarningReport(message="kept", kind="contract_validation"),
            ContractWarningReport(message="unset"),
            ContractWarningReport(message="other", kind="integration"),
        ]
    )
    result = ApplyResult(id="i", created=True, contract=found)
    text = render_apply_result(result, json_output=False, status=ExitStatus.SUCCESS)
    assert "warning: kept" in text
    assert "unset" not in text and "other" not in text
    exc = _issue_error()
    exc.contract = found
    data = json.loads(
        render_error(exc, json_output=True, status=ExitStatus.APPLY_FAILED)
    )
    assert [w["message"] for w in data["contract"]["warnings"]] == ["kept"]


def test_control_characters_collapsed_in_error_header_kind_and_name():
    exc = _issue_error()
    exc.entity_kind = "work\x1b[2Jflow"
    exc.entity_name = "w\nerror: fake"
    text = render_error(exc, json_output=False, status=ExitStatus.APPLY_FAILED)
    assert text.splitlines()[0].startswith("error: work [2Jflow/w error: fake [")
    assert "\x1b" not in text and "\nerror: fake" not in text


def test_control_characters_collapsed_in_bulk_report_names():
    report = BulkCreateReport(
        created=[
            CreatedEntity(kind=DocumentKind.WORKFLOW, name="c\nerror: fake", id="1")
        ],
        skipped=[
            SkippedEntity(kind=DocumentKind.WORKFLOW, name="k\nerror: fake", id="2")
        ],
        failed=FailedEntity(
            kind=DocumentKind.WORKFLOW,
            name="f\x1b[2J\nerror: fake",
            error_type="platform_rejection",
            reason="r",
        ),
    )
    text = render_bulk_report(report, json_output=False, status=ExitStatus.APPLY_FAILED)
    assert "  workflow/c error: fake (id: 1)" in text
    assert "  workflow/k error: fake (id: 2)" in text
    assert "failed: workflow/f [2J error: fake [platform_rejection]" in text
    assert "\x1b" not in text and "\nerror: fake" not in text
