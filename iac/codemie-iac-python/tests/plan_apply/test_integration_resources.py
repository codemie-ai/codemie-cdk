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

"""Apply orders the resources an integration names first and sends their ids."""

from types import SimpleNamespace

import pytest
from codemie_sdk.models.integration import IntegrationType

from codemie_iac.envelope import DocumentKind
from codemie_iac.plan_apply.bulk_create import BulkCreator
from codemie_iac.plan_apply.credentials import EnvCredentialResolver
from codemie_iac.plan_apply.errors import ApplyError, UnresolvedReferenceError
from codemie_iac.specs.integration import IntegrationSpec

from .fakes import FakeClient, FakeWorkflows
from .helpers import TARGET, _assistant, _datasource, _doc, _inline_workflow
from .test_bulk_create import IdAssistants, _writes


def _integration(alias, credential_type, entries):
    spec = IntegrationSpec.model_validate(
        {
            "project_name": TARGET,
            "alias": alias,
            "credential_type": credential_type,
            "credential_values": entries,
            "setting_type": IntegrationType.PROJECT,
        }
    )
    return _doc(DocumentKind.INTEGRATION, alias, spec)


def _webhook(resource_name="wf", kind="workflow"):
    return _integration(
        "hook",
        "Webhook",
        [
            {"key": "resource_type", "value": kind},
            {"key": "resource_id", "value": resource_name},
        ],
    )


def _sent_values(client):
    request = client.integrations.calls_to("create")[0].args[0]
    return {v.key: v.value for v in request.credential_values}


def test_workflow_is_created_before_the_webhook_naming_it_and_its_id_is_sent():
    client = FakeClient()
    docs = [_webhook(), _inline_workflow()]
    report = BulkCreator(client).create_all(docs, TARGET)

    assert report.failed is None
    assert [e.name for e in report.created] == ["wf", "hook"]
    assert _sent_values(client) == {"resource_type": "workflow", "resource_id": "wf-1"}


def test_ms_teams_with_two_assistants_gets_a_list_of_two_ids():
    client = FakeClient(assistants=IdAssistants())
    teams = _integration(
        "teams",
        "MSTeams",
        [{"key": "assistant_ids", "value": ["one", "two"]}],
    )
    report = BulkCreator(client).create_all(
        [teams, _assistant("one"), _assistant("two")], TARGET
    )

    assert report.failed is None
    assert _sent_values(client)["assistant_ids"] == ["id-one", "id-two"]


def test_missing_resource_stops_before_any_write_and_names_it():
    client = FakeClient()
    with pytest.raises(UnresolvedReferenceError) as exc:
        BulkCreator(client).create_all([_webhook("ghost")], TARGET)
    assert "ghost" in str(exc.value)
    assert _writes(client) == []


def test_resource_found_live_is_sent_as_its_id():
    live = SimpleNamespace(id="wf-live", name="wf", project=TARGET)
    client = FakeClient(workflows=FakeWorkflows(items=[live]))
    report = BulkCreator(client).create_all([_webhook()], TARGET)
    assert report.failed is None
    assert _sent_values(client)["resource_id"] == "wf-live"


def test_datasource_naming_the_webhook_that_names_it_is_a_cycle():
    ds = _datasource(
        {"type": "knowledge_base_jira", "jql": "x", "setting_id": "hook"}, name="ds"
    )
    hook = _webhook("ds", kind="datasource")
    client = FakeClient()
    with pytest.raises(ApplyError) as exc:
        BulkCreator(client).create_all([ds, hook], TARGET)
    assert exc.value.error_type == "dependency_cycle"
    assert _writes(client) == []


def test_workflow_naming_the_integration_that_names_it_is_a_cycle():
    from .helpers import _workflow_with_tool

    client = FakeClient()
    with pytest.raises(ApplyError) as exc:
        BulkCreator(client, EnvCredentialResolver({"API_TOKEN": "x"})).create_all(
            [_webhook(), _workflow_with_tool(tool_alias="hook")], TARGET
        )
    assert exc.value.error_type == "dependency_cycle"
    assert _writes(client) == []


def test_second_apply_references_the_existing_resource_and_creates_none():
    live_wf = SimpleNamespace(id="wf-live", name="wf", project=TARGET)
    client = FakeClient(workflows=FakeWorkflows(items=[live_wf]))
    report = BulkCreator(client).create_all([_webhook()], TARGET)

    assert report.failed is None
    assert _writes(client) == [("integrations", "create")]
    assert _sent_values(client)["resource_id"] == "wf-live"


def test_workflow_name_under_assistant_resource_type_is_unresolved():
    client = FakeClient()
    hook = _webhook("wf", kind="assistant")
    with pytest.raises(UnresolvedReferenceError) as exc:
        BulkCreator(client).create_all([hook, _inline_workflow()], TARGET)
    assert "assistant" in str(exc.value)
    assert _writes(client) == []


def test_raw_platform_id_is_sent_as_is():
    raw_id = "6f1c2f0e-8f55-4c53-9a53-0b2f4a0f7a11"
    client = FakeClient()
    report = BulkCreator(client).create_all([_webhook(raw_id)], TARGET)
    assert report.failed is None
    assert _sent_values(client)["resource_id"] == raw_id
