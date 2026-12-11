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

"""A real-shaped workflow document through load, resolve, diff and text plan."""

from types import SimpleNamespace

import yaml

from codemie_iac.cli.documents import read_bundle, single_document
from codemie_iac.cli.exit_status import ExitStatus
from codemie_iac.cli.render import render_plan
from codemie_iac.plan_apply import Plan
from codemie_iac.plan_apply.bulk_create import ResolveContext, build_resolved
from codemie_iac.plan_apply.credentials import EnvCredentialResolver
from codemie_iac.plan_apply.field_policy import policy_for
from codemie_iac.plan_apply.lookup import NameLookup
from codemie_iac.plan_apply.single_apply import diff

WORKFLOW = """\
version: v1
meta:
  kind: workflow
  name: demo
spec:
  workflow:
    name: demo
    description: Splits the input and posts each item
    mode: Sequential
    assistants:
      worker:
        id: worker
        model: gpt-5
        system_prompt: Post the input to https://api.example.com/items
    custom_nodes:
    - id: split
      custom_node_id: transform_node
      config:
        input_source: user_input
    states:
    - id: split_1
      custom_node_id: split
      task: ''
      next:
        state_id: work_1
        iter_key: items
    - id: work_1
      assistant_id: worker
      task: '{{task}}'
      next:
        state_id: end
  credential_values: []
"""


class _Empty:
    def __getattr__(self, name):
        return lambda *args, **kwargs: []


def _ctx():
    client = SimpleNamespace(
        skills=_Empty(),
        datasources=_Empty(),
        assistants=_Empty(),
        integrations=_Empty(),
    )
    return ResolveContext(NameLookup([], "proj", client), EnvCredentialResolver({}), {})


def _document(raw, path):
    path.write_text(yaml.safe_dump(raw))
    return single_document(read_bundle(path))


def _plan_text(tmp_path, edit, base=None):
    raw = yaml.safe_load(WORKFLOW)
    if base:
        base(raw["spec"]["workflow"])
    original = _document(raw, tmp_path / "original.yaml")
    live = {
        "name": "demo",
        "description": raw["spec"]["workflow"]["description"],
        "yaml_config": build_resolved(original, _ctx())["yaml_config"],
    }
    edit(raw["spec"]["workflow"])
    changed = _document(raw, tmp_path / "changed.yaml")
    findings = diff(
        changed, live, policy_for(changed), EnvCredentialResolver({}), _ctx()
    )
    plan = Plan(differences=[f for f in findings if hasattr(f, "document_value")])
    return render_plan(plan, json_output=False, status=ExitStatus.SUCCESS)


def test_one_changed_state_lists_only_its_path(tmp_path):
    def edit(workflow):
        workflow["states"][1]["next"]["state_id"] = "split_1"

    text = _plan_text(tmp_path, edit)
    assert "states[work_1].next.state_id" in text
    assert '      document: "split_1"' in text
    assert '      live:     "end"' in text
    assert "custom_nodes" not in text
    assert "iter_key" not in text


def test_added_state_is_named_by_id_and_later_states_stay_quiet(tmp_path):
    def edit(workflow):
        workflow["states"].insert(
            1,
            {
                "id": "extra",
                "assistant_id": "worker",
                "task": "t",
                "next": {"state_id": "work_1"},
            },
        )

    text = _plan_text(tmp_path, edit)
    assert "states[extra]" in text
    assert "      live:     -" in text
    assert "states[work_1]" not in text
    assert "states[split_1]" not in text


def _with_mcp_server(workflow):
    workflow["assistants"]["worker"]["mcp_servers"] = [
        {"name": "srv", "config": {"command": "npx", "args": ["foo-server"]}}
    ]


def _change_mcp_args(workflow):
    workflow["assistants"]["worker"]["mcp_servers"][0]["config"]["args"] = [
        "bar-server"
    ]


def test_change_only_in_a_masked_mcp_field_prints_the_note_alone(tmp_path):
    text = _plan_text(tmp_path, _change_mcp_args, base=_with_mcp_server)
    assert "note: MCP credential fields are masked" in text
    assert "document:" not in text
    assert "foo-server" not in text and "bar-server" not in text


def test_masked_mcp_change_with_a_state_change_lists_the_path_and_the_note(tmp_path):
    def edit(workflow):
        _change_mcp_args(workflow)
        workflow["states"][1]["next"]["state_id"] = "split_1"

    text = _plan_text(tmp_path, edit, base=_with_mcp_server)
    assert "states[work_1].next.state_id" in text
    assert "note: MCP credential fields are masked" in text


def test_note_is_printed_when_only_the_platform_side_is_masked(tmp_path):
    def edit(workflow):
        workflow["assistants"]["worker"]["mcp_servers"] = [
            {"name": "srv", "mcp_config_id": "cfg-1"}
        ]

    text = _plan_text(tmp_path, edit, base=_with_mcp_server)
    assert "note: MCP credential fields are masked" in text
    assert "foo-server" not in text
