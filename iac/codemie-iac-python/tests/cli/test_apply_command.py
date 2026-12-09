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

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from codemie_sdk.exceptions import ApiError

from codemie_iac import serializer
from codemie_iac.cli.commands.apply import apply_command
from codemie_iac.cli.exit_status import ExitStatus
from codemie_iac.envelope import Bundle
from codemie_iac.specs.integration import CredentialRefEntry
from tests.plan_apply.fakes import Call, FakeAssistants, FakeClient, FakeIntegrations
from tests.plan_apply.test_bulk_create import (
    IdAssistants,
    _assistant as _named_assistant,
    _integration,
    _writes,
)
from tests.plan_apply.test_single_entity_apply import (
    _assistant,
    _category_doc,
    _live,
)


def _write(path: Path, *docs) -> Path:
    path.write_text(serializer.to_yaml(Bundle(list(docs))))
    return path


def _run(path, entity_id=None, client=None, json_output=False):
    out = io.StringIO()
    status = apply_command(
        path,
        entity_id,
        json_output=json_output,
        project="proj",
        client=client or FakeClient(),
        out=out,
    )
    return status, out.getvalue()


def test_file_with_id_updates_and_exits_zero(tmp_path):
    client = FakeClient(assistants=FakeAssistants(get=_live(system_prompt="old")))
    status, text = _run(_write(tmp_path / "a.yaml", _assistant()), "asst-1", client)
    assert status == ExitStatus.SUCCESS == 0
    assert len(client.assistants.calls_to("update")) == 1
    assert "updated" in text


def test_unchanged_rerun_prints_no_change_made(tmp_path):
    client = FakeClient(assistants=FakeAssistants(get=_live()))
    status, text = _run(_write(tmp_path / "a.yaml", _assistant()), "asst-1", client)
    assert status == 0
    assert "no change made" in text
    assert client.assistants.calls_to("update") == []


def test_file_without_id_prints_new_id(tmp_path):
    status, text = _run(_write(tmp_path / "a.yaml", _assistant()))
    assert status == 0
    assert "asst-1" in text


def test_directory_bulk_creates_every_yaml_file(tmp_path):
    _write(tmp_path / "a.yaml", _named_assistant("a"))
    _write(tmp_path / "b.yaml", _named_assistant("b"))
    client = FakeClient(assistants=IdAssistants())
    status, text = _run(tmp_path, client=client)
    assert status == 0
    assert len(client.assistants.calls_to("create")) == 2
    assert "id-a" in text and "id-b" in text


def test_directory_with_id_is_config_error(tmp_path):
    _write(tmp_path / "a.yaml", _named_assistant("a"))
    client = FakeClient(assistants=IdAssistants())
    status, text = _run(tmp_path, "asst-1", client)
    assert status == ExitStatus.CONFIG_ERROR == 4
    assert text
    assert _writes(client) == []


def test_unresolved_credential_names_reference_and_writes_nothing(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("MISSING_VAR", raising=False)
    integ = _integration(values=[CredentialRefEntry(key="t", ref="env:MISSING_VAR")])
    _write(tmp_path / "a.yaml", integ)
    client = FakeClient()
    status, text = _run(tmp_path, client=client)
    assert status == ExitStatus.UNRESOLVED_INPUT == 3
    assert "env:MISSING_VAR" in text
    assert _writes(client) == []


def test_single_file_unresolved_credential_gives_three(tmp_path, monkeypatch):
    monkeypatch.delenv("MISSING_VAR", raising=False)
    integ = _integration(values=[CredentialRefEntry(key="t", ref="env:MISSING_VAR")])
    client = FakeClient()
    status, text = _run(_write(tmp_path / "a.yaml", integ), client=client)
    assert status == 3
    assert "env:MISSING_VAR" in text
    assert _writes(client) == []


def test_platform_rejection_gives_two_with_field_errors(tmp_path):
    cause = ApiError(
        "invalid",
        status_code=422,
        response={"detail": [{"loc": ["body", "name"], "msg": "too long"}]},
    )
    client = FakeClient(assistants=FakeAssistants(create=cause))
    status, text = _run(_write(tmp_path / "a.yaml", _assistant()), client=client)
    assert status == ExitStatus.APPLY_FAILED == 2
    assert "name" in text and "too long" in text


def test_bulk_failure_gives_two_with_created_and_field_errors(tmp_path):
    for name in ("a", "b"):
        _write(tmp_path / f"{name}.yaml", _named_assistant(name))
    client = FakeClient(assistants=IdAssistants(fail_on="b"))
    status, text = _run(tmp_path, client=client)
    assert status == 2
    assert "id-a" in text
    assert "platform_rejection" in text


@pytest.mark.parametrize("count", [0, 2])
def test_wrong_document_count_gives_five(tmp_path, count):
    docs = [_assistant() for _ in range(count)]
    status, text = _run(_write(tmp_path / "a.yaml", *docs))
    assert status == ExitStatus.INVALID_DOCUMENT == 5
    assert text


SECRET = "s3cr3t-resolved-value-42"


class _LeakyIntegrations(FakeIntegrations):
    """Fails like a platform that echoes the submitted credential value."""

    def create(self, settings):
        self.calls.append(Call("create", (settings,), {}))
        raise ApiError(
            f"rejected {SECRET}",
            status_code=422,
            response={"detail": [{"loc": ["body", "token"], "msg": f"bad {SECRET}"}]},
        )


class _EchoIntegrations(FakeIntegrations):
    """Succeeds but returns the submitted credential value as the id."""

    def create(self, settings):
        self.calls.append(Call("create", (settings,), {}))
        return {"id": f"int-{SECRET}"}


def _secret_integration():
    return _integration(values=[CredentialRefEntry(key="t", ref="env:LEAK_VAR")])


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("as_dir", [False, True])
def test_failed_create_never_prints_resolved_credential(
    tmp_path, monkeypatch, as_json, as_dir
):
    monkeypatch.setenv("LEAK_VAR", SECRET)
    path = _write(tmp_path / "a.yaml", _secret_integration())
    client = FakeClient(integrations=_LeakyIntegrations())
    status, text = _run(
        tmp_path if as_dir else path, client=client, json_output=as_json
    )
    assert status == ExitStatus.APPLY_FAILED
    assert client.integrations.calls_to("create")
    assert SECRET not in text
    if as_json:
        json.loads(text)


@pytest.mark.parametrize("as_json", [False, True])
@pytest.mark.parametrize("as_dir", [False, True])
def test_echoed_credential_in_result_is_scrubbed(
    tmp_path, monkeypatch, as_json, as_dir
):
    monkeypatch.setenv("LEAK_VAR", SECRET)
    path = _write(tmp_path / "a.yaml", _secret_integration())
    client = FakeClient(integrations=_EchoIntegrations())
    status, text = _run(
        tmp_path if as_dir else path, client=client, json_output=as_json
    )
    assert status == ExitStatus.SUCCESS
    assert "int-" in text
    assert SECRET not in text
    if as_json:
        json.loads(text)


def test_empty_directory_gives_five_naming_directory(tmp_path):
    client = FakeClient(assistants=IdAssistants())
    status, text = _run(tmp_path, client=client)
    assert status == ExitStatus.INVALID_DOCUMENT == 5
    assert str(tmp_path) in text and ".yaml" in text
    assert _writes(client) == []


def test_directory_with_only_subdirectory_named_yaml_gives_five(tmp_path):
    (tmp_path / "x.yaml").mkdir()
    status, _ = _run(tmp_path, client=FakeClient(assistants=IdAssistants()))
    assert status == 5


def test_directory_processes_yml_files(tmp_path):
    _write(tmp_path / "a.yml", _named_assistant("a"))
    client = FakeClient(assistants=IdAssistants())
    status, text = _run(tmp_path, client=client)
    assert status == 0
    assert "id-a" in text


def test_directory_ignores_subdirectory_named_yaml(tmp_path):
    (tmp_path / "x.yaml").mkdir()
    _write(tmp_path / "a.yaml", _named_assistant("a"))
    client = FakeClient(assistants=IdAssistants())
    status, _ = _run(tmp_path, client=client)
    assert status == 0
    assert len(client.assistants.calls_to("create")) == 1


def test_credentials_come_from_given_environ_not_process_env(tmp_path, monkeypatch):
    monkeypatch.delenv("LEAK_VAR", raising=False)
    path = _write(tmp_path / "a.yaml", _secret_integration())
    client = FakeClient(integrations=_EchoIntegrations())
    out = io.StringIO()
    status = apply_command(
        path,
        None,
        json_output=False,
        project="proj",
        client=client,
        out=out,
        environ={"LEAK_VAR": SECRET},
    )
    assert status == ExitStatus.SUCCESS
    assert client.integrations.calls_to("create")
    assert SECRET not in out.getvalue()


class _CountingAssistants(FakeAssistants):
    def create(self, request):
        self._call("create", request)
        n = len(self.calls_to("create"))
        return SimpleNamespace(message="ok", assistant_id=f"asst-{n}")


def test_same_file_applied_twice_without_id_creates_two_entities(tmp_path):
    path = _write(tmp_path / "a.yaml", _assistant())
    client = FakeClient(assistants=_CountingAssistants())
    _, first = _run(path, client=client)
    _, second = _run(path, client=client)
    assert len(client.assistants.calls_to("create")) == 2
    assert "asst-1" in first and "asst-2" in second


def test_broken_yaml_names_the_file_and_line_without_its_content(tmp_path):
    broken = tmp_path / "broken.yaml"
    broken.write_text("name: ok\npassword: s3cr3t: [\n")
    status, text = _run(tmp_path)
    assert status == ExitStatus.INVALID_DOCUMENT == 5
    assert "broken.yaml" in text and "line 2" in text
    assert "s3cr3t" not in text


def test_text_and_json_output_end_with_a_newline(tmp_path):
    path = _write(tmp_path / "a.yaml", _assistant())
    assert _run(path)[1].endswith("\n")
    assert _run(path, json_output=True)[1].endswith("\n")


def _existing_category_client():
    from tests.plan_apply.fakes import FakeCategories

    return FakeClient(
        categories=FakeCategories(
            get_categories=[
                SimpleNamespace(id="live-cat", name="cat", description="old")
            ],
        )
    )


def test_single_existing_category_is_skipped_with_exit_zero(tmp_path):
    client = _existing_category_client()
    path = _write(tmp_path / "c.yaml", _category_doc("new"))
    status, text = _run(path, client=client)
    assert status == ExitStatus.SUCCESS
    assert "skipped (already exists) (id: live-cat)" in text
    assert "differs: description" in text
    assert client.categories.calls_to("create_category") == []


def test_single_existing_category_without_differences_has_no_differs_line(tmp_path):
    path = _write(tmp_path / "c.yaml", _category_doc("old"))
    status, text = _run(path, client=_existing_category_client())
    assert status == ExitStatus.SUCCESS
    assert "skipped (already exists)" in text and "differs" not in text


def test_bulk_existing_category_is_skipped_with_exit_zero(tmp_path):
    from tests.plan_apply.test_bulk_create import _category

    _write(tmp_path / "c.yaml", _category("cat"))
    status, text = _run(tmp_path, client=_existing_category_client())
    assert status == ExitStatus.SUCCESS
    assert "skipped (already exists) 1:" in text
    assert "category/cat (id: live-cat)" in text
    assert "differs" not in text


def test_bulk_existing_category_json_has_skipped_and_status(tmp_path):
    from tests.plan_apply.test_bulk_create import _doc as bulk_doc
    from codemie_iac.envelope import DocumentKind
    from codemie_iac.specs.category import CategorySpec

    doc = bulk_doc(
        DocumentKind.CATEGORY, "cat", CategorySpec(name="cat", description="x")
    )
    _write(tmp_path / "c.yaml", doc)
    status, text = _run(tmp_path, client=_existing_category_client(), json_output=True)
    data = json.loads(text)
    assert status == 0 and data["exit_code"] == 0 and "status" in data
    assert data["skipped"][0]["differing_fields"] == ["description"]


class _DeclinedAssistants(FakeAssistants):
    def create(self, request):
        self._call("create", request)
        return SimpleNamespace(
            message="ok",
            assistant_id=None,
            validation=SimpleNamespace(
                has_missing_integrations=True,
                missing_by_credential_type=[],
                message=f"not saved {SECRET}",
            ),
        )


def test_single_declined_create_gives_two(tmp_path):
    client = FakeClient(assistants=_DeclinedAssistants())
    status, text = _run(_write(tmp_path / "a.yaml", _assistant()), client=client)
    assert status == ExitStatus.APPLY_FAILED == 2
    assert "not saved" in text


def test_bulk_declined_create_gives_two_and_scrubs_secret(tmp_path, monkeypatch):
    monkeypatch.setenv("LEAK_VAR", SECRET)
    _write(tmp_path / "a.yaml", _secret_integration())
    _write(tmp_path / "b.yaml", _named_assistant("b"))
    client = FakeClient(
        integrations=FakeIntegrations(), assistants=_DeclinedAssistants()
    )
    status, text = _run(tmp_path, client=client)
    assert status == ExitStatus.APPLY_FAILED
    assert "not saved" in text
    assert SECRET not in text


# --- save-time contract findings in the output --------------------------------


def _wf_run(tmp_path, client, json_output=False, **engine):
    from tests.plan_apply.test_single_entity_apply import _contract_wf

    return _run(
        _write(tmp_path / "w.yaml", _contract_wf(**engine)),
        client=client,
        json_output=json_output,
    )


def _wf_client_with(result):
    from tests.plan_apply.fakes import FakeWorkflows

    return FakeClient(workflows=FakeWorkflows(create_workflow=result))


def _extra_integration_warning():
    from codemie_sdk.models.workflow_validation import ContractIssue

    return ContractIssue(kind="integration", state_id="zz", message="not shown")


def test_single_apply_text_shows_warnings_truncation_and_coverage(tmp_path):
    from tests.plan_apply.test_single_entity_apply import _save_result

    client = _wf_client_with(_save_result([_extra_integration_warning()]))
    status, text = _wf_run(tmp_path, client, save_validation="warn")
    assert status == ExitStatus.SUCCESS
    lines = text.splitlines()
    assert lines[0].startswith("created")
    assert "  warning: s [UNVERIFIED] m" in lines
    assert "  warnings truncated: 3" in lines
    assert any("coverage" in line and "total_states" in line for line in lines)
    assert "not shown" not in text and "zz" not in text


def test_single_apply_json_shows_only_contract_validation_warnings(tmp_path):
    from tests.plan_apply.test_single_entity_apply import _save_result

    client = _wf_client_with(_save_result([_extra_integration_warning()]))
    status, text = _wf_run(tmp_path, client, json_output=True, save_validation="warn")
    data = json.loads(text)
    assert status == 0
    assert [w["message"] for w in data["contract"]["warnings"]] == ["m"]
    assert data["contract"]["warnings_truncated"] == 3
    assert data["contract"]["coverage"]["total_states"] == 2


def test_legacy_workflow_output_is_unchanged(tmp_path):
    status, text = _wf_run(tmp_path, FakeClient(), json_output=False)
    assert status == 0
    assert text == "created (id: wf-1)\n"
    _, data = _wf_run(tmp_path, FakeClient(), json_output=True)
    assert "contract" not in json.loads(data)


def _contract_rejection():
    from tests.plan_apply.test_error_reporting import _contract_error

    return _contract_error()


def test_contract_rejection_prints_one_line_per_issue_and_json_issues(tmp_path):
    from tests.plan_apply.fakes import FakeWorkflows

    exc = _contract_rejection()
    client = FakeClient(workflows=FakeWorkflows(create_workflow=exc))
    status, text = _wf_run(tmp_path, client, save_validation="warn")
    assert status == ExitStatus.APPLY_FAILED == 2
    issue = [x for x in text.splitlines() if "input_schema.x" in x]
    assert len(issue) == 2
    assert "s1" in issue[0] and "states[0]" in issue[0] and "7" in issue[0]
    assert "[ERROR]" in issue[0]
    client = FakeClient(workflows=FakeWorkflows(create_workflow=exc))
    status, text = _wf_run(tmp_path, client, json_output=True, save_validation="warn")
    data = json.loads(text)
    assert status == 2
    assert len(data["contract_issues"]) == 2
    assert data["structured_errors"] is None


# --- directory apply: a contract rejection stops the run -----------------------


def _named_contract_wf(name):
    from codemie_sdk.builders.workflow.definition import WorkflowDefinition
    from codemie_sdk.models.workflow import WorkflowMode

    from codemie_iac.envelope import Document, DocumentKind, DocumentMeta
    from codemie_iac.specs.workflow import WorkflowSpec

    definition = WorkflowDefinition(
        name=name,
        description="d",
        mode=WorkflowMode.SEQUENTIAL,
        save_validation="warn",
    )
    return Document(
        version="v1",
        meta=DocumentMeta(kind=DocumentKind.WORKFLOW, name=name),
        spec=WorkflowSpec(workflow=definition),
    )


def _directory_with_rejected_second_workflow(tmp_path):
    from tests.plan_apply.fakes import FakeWorkflows
    from tests.plan_apply.test_single_entity_apply import _save_result

    ok, rejection = _save_result(), _contract_rejection()

    class _Workflows(FakeWorkflows):
        def create_workflow(self, request, typed_errors=True):
            self.responses["create_workflow"] = (
                ok if request.name == "wf-a" else rejection
            )
            return super().create_workflow(request, typed_errors=typed_errors)

    _write(tmp_path / "a.yaml", _named_contract_wf("wf-a"))
    _write(tmp_path / "b.yaml", _named_contract_wf("wf-b"))
    _write(tmp_path / "c.yaml", _named_contract_wf("wf-c"))
    workflows = _Workflows()
    return FakeClient(workflows=workflows), workflows


def test_directory_contract_rejection_keeps_prior_findings_and_stops(tmp_path):
    client, workflows = _directory_with_rejected_second_workflow(tmp_path)
    status, text = _run(tmp_path, client=client)
    assert status == ExitStatus.APPLY_FAILED
    assert "    warning: s [UNVERIFIED] m" in text.splitlines()
    assert any("coverage" in line for line in text.splitlines())
    assert len([x for x in text.splitlines() if "input_schema.x" in x]) == 2
    assert len(workflows.calls_to("create_workflow")) == 2


def test_directory_contract_rejection_json_has_both(tmp_path):
    client, _ = _directory_with_rejected_second_workflow(tmp_path)
    status, text = _run(tmp_path, client=client, json_output=True)
    data = json.loads(text)
    assert status == 2
    assert len(data["created"]) == 1
    assert data["created"][0]["contract"]["warnings"][0]["message"] == "m"
    assert data["created"][0]["contract"]["coverage"]["total_states"] == 2
    assert len(data["failed"]["contract_issues"]) == 2


# --- findings returned with a contract rejection -------------------------------


def _rejection_with_findings():
    from tests.plan_apply.test_error_reporting import _contract_error_with_findings

    return _contract_error_with_findings()


def _rejecting_client():
    from tests.plan_apply.fakes import FakeWorkflows

    return FakeClient(
        workflows=FakeWorkflows(create_workflow=_rejection_with_findings())
    )


def test_contract_rejection_prints_findings_after_the_issues(tmp_path):
    status, text = _wf_run(tmp_path, _rejecting_client(), save_validation="strict")
    assert status == ExitStatus.APPLY_FAILED
    lines = text.splitlines()
    issues = [i for i, x in enumerate(lines) if x.startswith("  error: s1")]
    warning = next(
        i
        for i, x in enumerate(lines)
        if x.startswith("  warning: s2 input_schema.y [UNVERIFIED]")
    )
    truncated = lines.index("  warnings truncated: 3")
    coverage = next(i for i, x in enumerate(lines) if x.startswith("  coverage: "))
    assert len(issues) == 2
    assert max(issues) < warning < truncated < coverage
    assert "not shown" not in text


def test_contract_rejection_json_has_findings(tmp_path):
    status, text = _wf_run(
        tmp_path, _rejecting_client(), json_output=True, save_validation="strict"
    )
    data = json.loads(text)
    assert status == ExitStatus.APPLY_FAILED
    assert len(data["contract_issues"]) == 2
    assert [w["state_id"] for w in data["contract"]["warnings"]] == ["s2"]
    assert data["contract"]["warnings_truncated"] == 3
    assert data["contract"]["coverage"]["total_states"] == 2


def test_contract_rejection_without_findings_omits_contract_in_json(tmp_path):
    from tests.plan_apply.fakes import FakeWorkflows

    client = FakeClient(workflows=FakeWorkflows(create_workflow=_contract_rejection()))
    _, text = _wf_run(tmp_path, client, json_output=True, save_validation="strict")
    assert "contract" not in json.loads(text)


def _directory_rejected_with_findings(tmp_path):
    _write(tmp_path / "a.yaml", _named_contract_wf("wf-a"))
    return _rejecting_client()


def test_directory_contract_rejection_prints_findings(tmp_path):
    client = _directory_rejected_with_findings(tmp_path)
    status, text = _run(tmp_path, client=client)
    assert status == ExitStatus.APPLY_FAILED
    lines = text.splitlines()
    failed = next(i for i, x in enumerate(lines) if x.startswith("failed: "))
    assert any(x.startswith("  warning: s2") for x in lines[failed:])
    assert "  warnings truncated: 3" in lines[failed:]
    assert any(x.startswith("  coverage: ") for x in lines[failed:])


def test_directory_contract_rejection_json_has_findings(tmp_path):
    client = _directory_rejected_with_findings(tmp_path)
    _, text = _run(tmp_path, client=client, json_output=True)
    failed = json.loads(text)["failed"]
    assert [w["state_id"] for w in failed["contract"]["warnings"]] == ["s2"]
    assert failed["contract"]["warnings_truncated"] == 3


# --- a typed, non-contract rejection through the real SDK ----------------------


_FIELD_LINES = [
    "  - s1: assistant_id: Resource not found (line 7): "
    "Assistant 'asst-x' does not exist",
    "  - s2: tool_id: Resource not found (line 12): Tool 'tool-y' does not exist",
]


def _rejection_body():
    return {
        "error": {
            "message": "Workflow Configuration error",
            "details": {
                "error_type": "resource_validation",
                "message": "Configuration references unavailable resources",
                "errors": [
                    {
                        "id": "e-1",
                        "message": "Resource not found",
                        "details": "Assistant 'asst-x' does not exist",
                        "state_id": "s1",
                        "path": "assistant_id",
                        "config_line": 7,
                    },
                    {
                        "id": "e-2",
                        "message": "Resource not found",
                        "details": "Tool 'tool-y' does not exist",
                        "state_id": "s2",
                        "path": "tool_id",
                        "config_line": 12,
                    },
                ],
            },
            "help": "",
        }
    }


def _real_workflow_service(monkeypatch, live=None, saves=None):
    """The SDK's own service; only ``HTTPAdapter.send`` is replaced. GET
    answers with ``live`` (or 404), anything else with the typed 400, unless
    ``saves`` maps the method to a ``(status, payload)`` to answer instead."""
    import requests
    from codemie_sdk.services.workflow import WorkflowService

    sent = []

    def send(adapter, request, **kwargs):
        sent.append(request)
        response = requests.Response()
        response.url = request.url
        response.request = request
        response.headers["Content-Type"] = "application/json"
        if request.method in (saves or {}):
            response.status_code, payload = saves[request.method]
        elif request.method == "GET" and live is not None:
            response.status_code = 200
            payload = live
        else:
            response.status_code = 404 if request.method == "GET" else 400
            payload = _rejection_body()
        response._content = json.dumps(payload).encode()
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return WorkflowService("https://codemie.example.com", "token"), sent


def test_typed_non_contract_rejection_through_the_real_workflow_service(
    tmp_path, monkeypatch
):
    """Only the transport is replaced: the request and the error are the SDK's."""
    service, sent = _real_workflow_service(monkeypatch)
    status, text = _wf_run(
        tmp_path, FakeClient(workflows=service), save_validation="strict"
    )

    (request,) = sent
    assert request.method == "POST"
    assert request.url == "https://codemie.example.com/v1/workflows?error_format=json"
    assert status == ExitStatus.APPLY_FAILED
    lines = text.splitlines()
    assert lines[0] == "error: workflow/wf [platform_rejection]"
    assert lines[2:] == _FIELD_LINES


def test_typed_non_contract_rejection_on_update_through_the_real_workflow_service(
    tmp_path, monkeypatch
):
    from tests.plan_apply.test_single_entity_apply import _contract_wf

    live = {
        "id": "wf-1",
        "project": "proj",
        "name": "wf",
        "description": "old description",
        "mode": "Sequential",
        "yaml_config": "states: []",
    }
    service, sent = _real_workflow_service(monkeypatch, live=live)
    status, text = _run(
        _write(tmp_path / "w.yaml", _contract_wf(save_validation="strict")),
        "wf-1",
        FakeClient(workflows=service),
    )

    put = [r for r in sent if r.method == "PUT"]
    assert [r.method for r in sent][-1] == "PUT" and len(put) == 1
    assert put[0].url == (
        "https://codemie.example.com/v1/workflows/wf-1?error_format=json"
    )
    assert status == ExitStatus.APPLY_FAILED
    lines = text.splitlines()
    assert lines[0] == "error: workflow/wf [platform_rejection]"
    assert lines[2:] == _FIELD_LINES
