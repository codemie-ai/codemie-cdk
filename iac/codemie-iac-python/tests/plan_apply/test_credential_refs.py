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


"""Credential references are collected wherever they are revealed."""

from types import SimpleNamespace

import pytest
from codemie_sdk.models.integration import IntegrationType
from codemie_iac.envelope import DocumentKind
from codemie_iac.plan_apply.bulk_create import (
    BulkCreator,
    build_resolved,
)
from codemie_iac.plan_apply.credentials import EnvCredentialResolver
from codemie_iac.plan_apply.errors import ApplyError, UnresolvedReferenceError
from codemie_iac.plan_apply.field_policy import policy_for
from codemie_iac.plan_apply.ordering import DependencyGraph
from codemie_iac.plan_apply.single_apply import CannotCompare, Difference, diff
from codemie_iac.specs.integration import IntegrationSpec
from codemie_iac.specs.assistant import (
    MCPServerConfigSpec,
)
from .fakes import (
    FakeAssistants,
    FakeIntegrations,
    FakeClient,
    FakeWorkflows,
)

from .helpers import (
    SECRET,
    TARGET,
    _ctx,
    _doc,
    _integration,
    _live_assistant,
    _mcp_assistant,
    _planner,
    _workflow_with_tool,
)


@pytest.mark.parametrize(
    "doc, name",
    [
        (
            _mcp_assistant(MCPServerConfigSpec(command="env:CMD_SECRET")),
            "env:CMD_SECRET",
        ),
        (
            _mcp_assistant(MCPServerConfigSpec(type="env:TYPE_SECRET")),
            "env:TYPE_SECRET",
        ),
        (_mcp_assistant(MCPServerConfigSpec(tools=["env:T_SECRET"])), "env:T_SECRET"),
        (_mcp_assistant(mcp_connect_url="env:URL_SECRET"), "env:URL_SECRET"),
        (_mcp_assistant(arguments="env:ARGS_SECRET"), "env:ARGS_SECRET"),
    ],
)
def test_every_revealed_mcp_ref_is_collected(doc, name):
    assert [r.root for r in EnvCredentialResolver().collect_refs(doc.spec)] == [name]


def test_unset_mcp_command_ref_fails_preflight_before_any_write():
    doc = _mcp_assistant(MCPServerConfigSpec(command="env:CMD_SECRET"))
    client = FakeClient()
    with pytest.raises(ApplyError) as info:
        BulkCreator(client, EnvCredentialResolver({})).create_all([doc], TARGET)
    assert info.value.error_type == "unresolvable_credential"
    assert client.assistants.calls == []


def test_mcp_connect_url_and_arguments_refs_are_revealed_in_body():
    doc = _mcp_assistant(mcp_connect_url="env:URL_SECRET", arguments="env:ARGS_SECRET")
    ctx = _ctx(env={"URL_SECRET": "https://u", "ARGS_SECRET": "a1"})
    (server,) = build_resolved(doc, ctx)["mcp_servers"]
    assert server["mcp_connect_url"] == "https://u"
    assert server["arguments"] == "a1"


def test_command_only_ref_difference_is_redacted():
    doc = _mcp_assistant(MCPServerConfigSpec(command="env:CMD_SECRET"))
    client = FakeClient(assistants=FakeAssistants(get=_live_assistant(mcp_servers=[])))
    plan = _planner(client, {"CMD_SECRET": SECRET}).plan(doc, "asst-1", TARGET)
    assert [d.field for d in plan.differences] == ["mcp_servers"]
    assert SECRET not in repr(plan) and SECRET not in plan.model_dump_json()


def test_workflow_tool_mcp_server_refs_are_collected():
    refs = EnvCredentialResolver().collect_refs(_workflow_with_tool().spec)
    assert [r.root for r in refs] == ["env:API_TOKEN"]


def test_workflow_tool_mcp_server_ref_is_revealed_in_the_yaml_config():
    client = FakeClient(workflows=FakeWorkflows())
    planner = _planner(client, env={"API_TOKEN": SECRET})
    planner.apply(_workflow_with_tool(tool_alias=None), None, TARGET)
    sent = client.workflows.calls_to("create_workflow")[0].args[0].yaml_config
    assert SECRET in sent and "env:API_TOKEN" not in sent


def test_unset_workflow_tool_credential_fails_before_any_write():
    client = FakeClient(workflows=FakeWorkflows())
    with pytest.raises(ApplyError):
        _planner(client, env={}).apply(
            _workflow_with_tool(tool_alias=None), None, TARGET
        )
    assert client.workflows.calls == []


def test_workflow_tool_integration_aliases_are_ordering_edges():
    wf = _workflow_with_tool(integration_alias="mcp-int")
    bundle = [wf, _integration("jira"), _integration("mcp-int", alias="mcp-int")]
    edges = DependencyGraph(bundle).edges(wf)
    assert (DocumentKind.INTEGRATION, "jira") in edges
    assert (DocumentKind.INTEGRATION, "mcp-int") in edges


def test_assistant_mcp_integration_alias_is_an_ordering_edge():
    doc = _mcp_assistant(integration_alias="mcp-int")
    bundle = [doc, _integration("mcp-int", alias="mcp-int")]
    assert (DocumentKind.INTEGRATION, "mcp-int") in DependencyGraph(bundle).edges(doc)


# --- integration entries are compared per key ------------------------------


def _webhook_doc(entries):
    spec = IntegrationSpec.model_validate(
        {
            "project_name": TARGET,
            "alias": "hook",
            "credential_type": "Webhook",
            "credential_values": entries,
            "setting_type": IntegrationType.PROJECT,
        }
    )
    return _doc(DocumentKind.INTEGRATION, "hook", spec)


def _live_hook(values):
    return {
        "project_name": TARGET,
        "alias": "hook",
        "credential_type": "Webhook",
        "setting_type": "project",
        "credential_values": [{"key": k, "value": v} for k, v in values.items()],
    }


def _entry_findings(doc, live, client=None, env=None):
    ctx = _ctx(env=env, client=client or FakeClient())
    resolver = EnvCredentialResolver(env or {})
    return diff(doc, live, policy_for(doc), resolver, ctx)


def _wf_client():
    items = [SimpleNamespace(id="wf-1", name="wf", project=TARGET)]
    return FakeClient(workflows=FakeWorkflows(items=items))


_PLAIN = {"key": "resource_type", "value": "workflow"}
_RESOURCE = [_PLAIN, {"key": "resource_id", "value": "wf"}]


def test_changed_plain_entry_is_a_difference():
    doc = _webhook_doc([_PLAIN])
    found = _entry_findings(doc, _live_hook({"resource_type": "assistant"}))
    assert found == [
        Difference(
            field="credential_values.resource_type",
            document_value="workflow",
            live_value="assistant",
        )
    ]


def test_equal_plain_entry_is_the_same():
    doc = _webhook_doc([_PLAIN])
    assert _entry_findings(doc, _live_hook({"resource_type": "workflow"})) == []


def test_resource_with_a_different_id_is_a_difference():
    doc = _webhook_doc(_RESOURCE)
    found = _entry_findings(
        doc,
        _live_hook({"resource_type": "workflow", "resource_id": "wf-9"}),
        _wf_client(),
    )
    assert found == [
        Difference(
            field="credential_values.resource_id",
            document_value="wf-1",
            live_value="wf-9",
        )
    ]


def test_resource_with_the_same_id_is_the_same():
    doc = _webhook_doc(_RESOURCE)
    live = _live_hook({"resource_type": "workflow", "resource_id": "wf-1"})
    assert _entry_findings(doc, live, _wf_client()) == []


def test_unresolvable_resource_stops_the_plan():
    doc = _webhook_doc(_RESOURCE)
    with pytest.raises(UnresolvedReferenceError):
        _entry_findings(
            doc, _live_hook({"resource_type": "workflow", "resource_id": "wf-1"})
        )


@pytest.mark.parametrize(
    "live", ["https://user:" + SECRET + "@host.example.com", "https://" + SECRET + "@h"]
)
def test_live_url_with_userinfo_is_not_compared_and_not_shown(live):
    doc = _webhook_doc([_PLAIN])
    found = _entry_findings(doc, _live_hook({"resource_type": live}))
    assert [type(f) for f in found] == [CannotCompare]
    assert SECRET not in repr(found)


def test_explicit_empty_entry_list_is_a_difference_without_values():
    doc = _webhook_doc([])
    found = _entry_findings(doc, _live_hook({"resource_type": SECRET}))
    assert [(type(f), f.field) for f in found] == [(Difference, "credential_values")]
    assert SECRET not in repr(found)


def test_masked_platform_value_is_not_compared():
    doc = _webhook_doc([_PLAIN])
    found = _entry_findings(doc, _live_hook({"resource_type": "*" * 8}))
    assert [type(f) for f in found] == [CannotCompare]
    assert found[0].field == "credential_values.resource_type"


def test_pointer_entry_is_not_compared_and_leaks_nothing():
    doc = _webhook_doc([_PLAIN, {"key": "token", "ref": "env:HOOK_TOKEN"}])
    live = _live_hook({"resource_type": "workflow", "token": "*" * 8})
    found = _entry_findings(doc, live, env={"HOOK_TOKEN": SECRET})
    assert [(type(f), f.field) for f in found] == [(CannotCompare, "credential_values")]
    assert SECRET not in repr(found)


def _update_client(live_id):
    live = _live_hook({"resource_type": "workflow", "resource_id": live_id})
    items = [SimpleNamespace(id="wf-1", name="wf", project=TARGET)]
    return FakeClient(
        workflows=FakeWorkflows(items=items), integrations=FakeIntegrations(get=live)
    )


def test_update_sends_the_new_resource_id_when_it_changed():
    client = _update_client("wf-0")
    result = _planner(client).apply(_webhook_doc(_RESOURCE), "int-1", TARGET)
    assert result.changed is True
    (call,) = client.integrations.calls_to("update")
    sent = {v.key: v.value for v in call.args[1].credential_values}
    assert sent["resource_id"] == "wf-1"


def test_update_sends_no_write_when_the_resource_id_is_the_same():
    client = _update_client("wf-1")
    result = _planner(client).apply(_webhook_doc(_RESOURCE), "int-1", TARGET)
    assert result.changed is False
    assert client.integrations.calls_to("update") == []
