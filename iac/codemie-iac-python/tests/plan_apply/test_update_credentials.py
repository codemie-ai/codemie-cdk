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


"""``update_credentials``: rotate credentials on an unchanged entity."""

from types import SimpleNamespace

import pytest
from codemie_sdk.models.workflow import Workflow

from codemie_iac.plan_apply.bulk_create import build_resolved
from codemie_iac.plan_apply.credentials import EnvCredentialResolver
from codemie_iac.plan_apply.errors import ApplyError, UnresolvableCredentialError
from codemie_iac.plan_apply.single_apply import SingleEntityPlanner

from .fakes import FakeAssistants, FakeClient, FakeDatasources, FakeWorkflows
from .helpers import (
    TARGET,
    _assistant,
    _integration,
    _ctx,
    _masked_integration_client,
    _workflow_with_tool,
)
from .test_single_entity_apply import _new_doc, _new_live

SECRET = "rotated-s3cret-value"
ENV = {
    "JIRA_TOKEN": SECRET,
    "PV": SECRET,
    "API_TOKEN": SECRET,
    "PROV_API_KEY": SECRET,
}


def _planner(client, env=None):
    return SingleEntityPlanner(
        client, credentials=EnvCredentialResolver(ENV if env is None else env)
    )


def _integration_case():
    client = _masked_integration_client()
    return client, _integration(ref="env:JIRA_TOKEN"), "int-1", client.integrations


def _assistant_case():
    live = SimpleNamespace(
        id="asst-1",
        name="asst",
        description="d",
        system_prompt="p",
        project=TARGET,
        llm_model_type="gpt",
        shared=True,
        categories=[],
        prompt_variables=[{"key": "k", "default_value": "*" * 8, "is_sensitive": True}],
    )
    doc = _assistant(
        prompt_variables=[{"key": "k", "default_value": "env:PV", "is_sensitive": True}]
    )
    client = FakeClient(assistants=FakeAssistants(get=live))
    return client, doc, "asst-1", client.assistants


def _workflow_case():
    doc = _workflow_with_tool(tool_alias=None)
    live = Workflow.model_validate(
        {
            "id": "wf-1",
            "project": TARGET,
            "name": "wf",
            "description": "d",
            "mode": "Sequential",
            "yaml_config": build_resolved(doc, _ctx(env=ENV))["yaml_config"],
        }
    )
    client = FakeClient(workflows=FakeWorkflows(get=live))
    return client, doc, "wf-1", client.workflows


def _datasource_case():
    doc = _new_doc("provider", settings={"r": "eu", "api_key": "env:PROV_API_KEY"})
    live = _new_live(
        "provider",
        provider_fields={
            "toolkit_id": "tk",
            "base_params": {"r": "eu"},
            "create_params": {"api_key": "*" * 10},
        },
    )
    client = FakeClient(datasources=FakeDatasources(get=live))
    return client, doc, "ds-7", client.datasources


CASES = {
    "integration": _integration_case,
    "assistant": _assistant_case,
    "workflow": _workflow_case,
    "datasource": _datasource_case,
}


def _writes(service):
    return [c for c in service.calls if c.method.startswith("update")]


@pytest.mark.parametrize("kind", sorted(CASES))
def test_update_credentials_writes_an_empty_plan_with_resolved_values(kind):
    client, doc, entity_id, service = CASES[kind]()
    result = _planner(client).apply(doc, entity_id, TARGET, update_credentials=True)
    assert result.created is False and result.changed is True
    (call,) = _writes(service)
    assert SECRET in repr(call.args) + repr(call.kwargs)
    assert SECRET not in repr(result)


@pytest.mark.parametrize("kind", sorted(CASES))
def test_without_the_flag_nothing_is_written_and_credentials_are_flagged(kind):
    client, doc, entity_id, service = CASES[kind]()
    result = _planner(client).apply(doc, entity_id, TARGET)
    assert _writes(service) == []
    assert result.changed is False
    assert result.credentials_not_compared is True
    assert result.uncomparable == []


def test_non_credential_fields_stay_in_uncomparable():
    client = FakeClient(
        datasources=FakeDatasources(
            get=_new_live(
                "provider",
                provider_fields={
                    "toolkit_id": "tk",
                    "base_params": {"r": "eu"},
                    "create_params": {"api_key": "*" * 10},
                },
            )
        )
    )
    doc = _new_doc("provider", settings={"r": "eu", "api_key": "env:PROV_API_KEY"})
    result = _planner(client).apply(doc, "ds-7", TARGET)
    assert result.credentials_not_compared is True
    assert all(not f.startswith("settings.") for f in result.uncomparable)


def test_unset_env_with_the_flag_fails_before_any_write():
    client, doc, entity_id, service = _integration_case()
    with pytest.raises(UnresolvableCredentialError) as info:
        _planner(client, env={}).apply(doc, entity_id, TARGET, update_credentials=True)
    assert "env:JIRA_TOKEN" in info.value.reason
    assert _writes(service) == []


def test_document_without_credential_references_is_rejected():
    live = SimpleNamespace(
        id="asst-1",
        name="asst",
        description="d",
        system_prompt="p",
        project=TARGET,
        llm_model_type="gpt",
        shared=True,
        categories=[],
    )
    client = FakeClient(assistants=FakeAssistants(get=live))
    with pytest.raises(ApplyError) as info:
        _planner(client).apply(_assistant(), "asst-1", TARGET, update_credentials=True)
    assert info.value.error_type == "nothing_to_update"
    assert "nothing to update: the document has no credential references" in str(
        info.value
    )
    assert _writes(client.assistants) == []


def test_force_still_writes_any_kind_without_the_guard():
    client = FakeClient(
        assistants=FakeAssistants(
            get=SimpleNamespace(
                id="asst-1",
                name="asst",
                description="d",
                system_prompt="p",
                project=TARGET,
                llm_model_type="gpt",
                shared=True,
                categories=[],
            )
        )
    )
    _planner(client).apply(_assistant(), "asst-1", TARGET, force=True)
    assert len(_writes(client.assistants)) == 1


def test_force_with_update_credentials_skips_the_credential_guard():
    client = FakeClient(
        assistants=FakeAssistants(
            get=SimpleNamespace(
                id="asst-1",
                name="asst",
                description="d",
                system_prompt="p",
                project=TARGET,
                llm_model_type="gpt",
                shared=True,
                categories=[],
            )
        )
    )
    _planner(client).apply(
        _assistant(), "asst-1", TARGET, force=True, update_credentials=True
    )
    assert len(_writes(client.assistants)) == 1
