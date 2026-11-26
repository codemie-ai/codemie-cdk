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

import pytest
from pydantic import ValidationError

import yaml
from codemie_sdk.builders.workflow.definition import (
    WorkflowAssistant,
    WorkflowDefinition,
    WorkflowNextState,
    WorkflowState,
)
from codemie_sdk.models.assistant import MCPServerConfig
from codemie_sdk.models.workflow import WorkflowMode
from codemie_iac.envelope import Bundle, Document, DocumentMeta
from codemie_iac.serializer import from_yaml, to_yaml
from codemie_iac.specs.workflow import WorkflowSpec, declares_save_time_contract


def test_workflow_spec_wraps_definition_directly():
    workflow = WorkflowDefinition(name="wf", mode=WorkflowMode.SEQUENTIAL)
    spec = WorkflowSpec(workflow=workflow)
    assert spec.workflow.name == "wf"


def test_workflow_spec_round_trips_including_icon_url():
    workflow = WorkflowDefinition(
        name="wf", mode=WorkflowMode.SEQUENTIAL, icon_url="https://example.com/icon.png"
    )
    spec = WorkflowSpec(workflow=workflow)
    assert WorkflowSpec.model_validate(spec.model_dump()) == spec


def test_workflow_assistant_effort_round_trips_through_yaml():
    from codemie_iac.envelope import Bundle, Document, DocumentKind, DocumentMeta
    from codemie_iac.serializer import from_yaml, to_yaml

    workflow = WorkflowDefinition(
        name="wf",
        mode=WorkflowMode.SEQUENTIAL,
        assistants={"a1": WorkflowAssistant(system_prompt="p", effort="low")},
    )
    bundle = Bundle(
        [
            Document(
                version="v1",
                meta=DocumentMeta(kind=DocumentKind.WORKFLOW, name="wf"),
                spec=WorkflowSpec.from_entity(workflow),
            )
        ]
    )
    text = to_yaml(bundle)
    assert "effort: low" in text
    assert from_yaml(text) == bundle


def test_workflow_spec_rejects_unknown_field():
    workflow = WorkflowDefinition(name="wf", mode=WorkflowMode.SEQUENTIAL)
    with pytest.raises(ValidationError, match="(?i)extra"):
        WorkflowSpec(workflow=workflow, bogus_field="x")


def test_workflow_spec_from_entity():
    workflow = WorkflowDefinition(name="wf", mode=WorkflowMode.SEQUENTIAL)
    spec = WorkflowSpec.from_entity(workflow)
    assert spec == WorkflowSpec(workflow=workflow)


def _workflow_with_mcp_auth_token(auth_token: str) -> WorkflowDefinition:
    from codemie_sdk.builders.workflow.definition import WorkflowMCPServer

    return WorkflowDefinition(
        name="wf",
        mode=WorkflowMode.SEQUENTIAL,
        assistants={
            "a": WorkflowAssistant(
                id="a",
                system_prompt="p",
                mcp_servers=[
                    WorkflowMCPServer(
                        name="m",
                        config=MCPServerConfig(command="npx", auth_token=auth_token),
                    )
                ],
            )
        },
    )


def test_workflow_spec_rejects_literal_auth_token_built_directly():
    """Regression: `WorkflowSpec.workflow`'s field type is the unmodified
    SDK `WorkflowDefinition`, so a `WorkflowSpec` built directly from model
    instances (bypassing `from_entity`) had no guard at all against a real
    secret in an inline MCP server's `auth_token` -- unlike `AssistantSpec`,
    whose equivalent field is typed `CredentialRef | None` and can't accept
    one in the first place."""
    workflow = _workflow_with_mcp_auth_token("a-real-secret")
    with pytest.raises(ValidationError, match="auth_token"):
        WorkflowSpec(workflow=workflow)


def test_workflow_spec_accepts_reference_shaped_auth_token_built_directly():
    workflow = _workflow_with_mcp_auth_token("env:MY_REF")
    spec = WorkflowSpec(workflow=workflow)
    assert (
        spec.workflow.assistants["a"].mcp_servers[0].config.auth_token == "env:MY_REF"
    )


def test_workflow_spec_accepts_a_full_oauth2_auth_config():
    from codemie_sdk.builders.workflow.definition import WorkflowMCPServer

    auth_config = {
        "token_url": "https://idp.example/token",
        "client_id": "cid",
        "token_delivery": {"method": "header", "name": "Authorization"},
    }
    workflow = WorkflowDefinition(
        name="wf",
        mode=WorkflowMode.SEQUENTIAL,
        assistants={
            "a": WorkflowAssistant(
                id="a",
                system_prompt="p",
                mcp_servers=[
                    WorkflowMCPServer(
                        name="m",
                        config=MCPServerConfig(
                            url="https://m", auth_config=auth_config
                        ),
                    )
                ],
            )
        },
    )
    assert WorkflowSpec(workflow=workflow).workflow == workflow
    literal = {**auth_config, "client_secret": "s3cret-value"}
    workflow.assistants["a"].mcp_servers[0].config.auth_config = literal
    with pytest.raises(ValidationError, match="client_secret"):
        WorkflowSpec(workflow=workflow)


def _state(**extra) -> WorkflowState:
    return WorkflowState(
        id="s1", assistant_id="a1", task="t", next=WorkflowNextState(), **extra
    )


def _engine(**engine) -> WorkflowDefinition:
    return WorkflowDefinition(
        name="wf", mode=WorkflowMode.SEQUENTIAL, states=[_state()], **engine
    )


def _with_state(**state) -> WorkflowDefinition:
    return WorkflowDefinition(
        name="wf", mode=WorkflowMode.SEQUENTIAL, states=[_state(**state)]
    )


CONTRACT_CASES = [
    pytest.param(
        _with_state(input_schema="schemas/in.json"),
        lambda cfg: cfg["states"][0]["input_schema"],
        "schemas/in.json",
        id="state-input_schema",
    ),
    pytest.param(
        _with_state(save_validation="strict"),
        lambda cfg: cfg["states"][0]["save_validation"],
        "strict",
        id="state-save_validation",
    ),
    pytest.param(
        _with_state(runtime_validation="warn"),
        lambda cfg: cfg["states"][0]["runtime_validation"],
        "warn",
        id="state-runtime_validation",
    ),
    pytest.param(
        _engine(save_validation="warn"),
        lambda cfg: cfg["save_validation"],
        "warn",
        id="workflow-save_validation",
    ),
    pytest.param(
        _engine(runtime_validation="strict"),
        lambda cfg: cfg["runtime_validation"],
        "strict",
        id="workflow-runtime_validation",
    ),
    pytest.param(
        _engine(require_input_contracts=True),
        lambda cfg: cfg["require_input_contracts"],
        True,
        id="workflow-require_input_contracts-true",
    ),
    pytest.param(
        _engine(require_input_contracts=False),
        lambda cfg: cfg["require_input_contracts"],
        False,
        id="workflow-require_input_contracts-false",
    ),
]


@pytest.mark.parametrize(("definition", "read", "expected"), CONTRACT_CASES)
def test_contract_key_round_trips_and_renders(definition, read, expected):
    spec = WorkflowSpec(workflow=definition)
    doc = Document(
        version="v1", meta=DocumentMeta(kind="workflow", name="wf"), spec=spec
    )
    restored = from_yaml(to_yaml(Bundle([doc])))
    assert restored.root[0].spec == spec
    config = yaml.safe_load(definition.to_yaml_config(None))
    assert read(config) == expected


def _rewritten_from_yaml():
    doc = Document(
        version="v1",
        meta=DocumentMeta(kind="workflow", name="wf"),
        spec=WorkflowSpec(workflow=_engine()),
    )
    return from_yaml(to_yaml(Bundle([doc]))).root[0].spec


OPT_IN_CASES = [
    pytest.param(_rewritten_from_yaml(), False, id="rewritten-yaml-all-none"),
    pytest.param(
        WorkflowSpec(workflow=_engine(runtime_validation="strict")),
        False,
        id="runtime-only",
    ),
    pytest.param(
        WorkflowSpec(workflow=_with_state(runtime_validation="warn")),
        False,
        id="state-runtime-only",
    ),
    pytest.param(
        WorkflowSpec(workflow=_engine(save_validation="warn")), True, id="workflow"
    ),
    pytest.param(
        WorkflowSpec(workflow=_with_state(save_validation="strict")),
        True,
        id="state-save_validation",
    ),
    pytest.param(
        WorkflowSpec(workflow=_with_state(input_schema="s.json")),
        True,
        id="state-input_schema",
    ),
    pytest.param(
        WorkflowSpec(workflow=_engine(require_input_contracts=False)),
        True,
        id="require-false",
    ),
]


@pytest.mark.parametrize(("spec", "expected"), OPT_IN_CASES)
def test_declares_save_time_contract(spec, expected):
    assert declares_save_time_contract(spec) is expected
