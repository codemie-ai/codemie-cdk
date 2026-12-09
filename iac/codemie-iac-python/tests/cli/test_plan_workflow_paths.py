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

"""Text plan shows only the changed paths of a workflow ``yaml_config``."""

import json

from codemie_iac.cli.exit_status import ExitStatus
from codemie_iac.cli.render import render_plan
from codemie_iac.plan_apply import Difference, Plan
from codemie_iac.plan_apply.field_policy import FIELD_POLICIES

SECRET = "s3cr3t-token-value"


def _render(doc, live, field="yaml_config", json_output=False, secrets=()):
    plan = Plan(
        differences=[Difference(field=field, document_value=doc, live_value=live)]
    )
    return render_plan(
        plan, json_output=json_output, status=ExitStatus.SUCCESS, secrets=secrets
    )


def test_states_list_prints_only_changed_path():
    doc = {"states": [{"id": "review", "next": "done"}, {"id": "other", "x": "keep"}]}
    live = {"states": [{"id": "review", "next": "end"}, {"id": "other", "x": "keep"}]}
    text = _render(doc, live)
    assert "  yaml_config\n    states[review].next\n" in text
    assert 'document: "done"' in text and 'live:     "end"' in text
    assert "keep" not in text


def test_states_mapping_prints_only_changed_path():
    doc = {"states": {"a": {"next": "x"}, "b": {"next": "same"}}}
    live = {"states": {"a": {"next": "y"}, "b": {"next": "same"}}}
    text = _render(doc, live)
    assert "states.a.next" in text and "same" not in text


def test_assistants_list_is_one_whole_path():
    text = _render({"assistants": [{"n": 1}, {"n": 2}]}, {"assistants": [{"n": 1}]})
    assert "    assistants\n" in text
    assert '[{"n": 1}, {"n": 2}]' in text


def test_assistants_mapping_prints_per_key_path():
    text = _render({"assistants": {"a": {"m": 1}}}, {"assistants": {"a": {"m": 2}}})
    assert "assistants.a.m" in text


def test_added_and_removed_state_print_dash():
    doc = {"states": [{"id": "new"}, {"id": "keep"}]}
    live = {"states": [{"id": "keep"}, {"id": "old"}]}
    text = _render(doc, live)
    assert "states[new]" in text and "live:     -\n" in text
    assert "states[old]" in text and "document: -\n" in text
    assert 'live:     "-"' not in text


def test_whole_field_values_fall_back_to_full_output():
    text = _render("[redacted]", "[redacted]")
    assert '    document: "[redacted]"\n    live:     "[redacted]"' in text
    assert "note:" not in text
    text = _render("raw: [", {"a": 1})
    assert '    document: "raw: ["' in text


def test_fallback_with_masked_values_keeps_the_blobs_and_adds_the_note():
    document = {"a": 1, "x": {"k": "[redacted]"}}
    live = {"a": 1, "x": {"k": "[redacted]"}, "extra": 5}
    text = _render(document, live)
    assert '    document: {"a": 1, "x": {"k": "[redacted]"}}' in text
    assert '"extra": 5' in text
    assert "note: MCP credential fields are masked" in text


def test_control_characters_in_a_path_never_reach_the_output():
    document = {"states": [{"id": "a\nfake line\x1b[31m", "task": "new"}]}
    live = {"states": [{"id": "a\nfake line\x1b[31m", "task": "old"}]}
    text = _render(document, live)
    assert "\x1b" not in text
    assert "    states[a fake line [31m].task" in text
    assert "fake line" not in text.replace("fake line [31m", "")


def test_masked_token_path_and_note_without_secret():
    doc = {
        "assistants": {"a": {"mcp_servers": [{"env": "[redacted]"}]}},
        "states": [{"id": "s", "next": "b"}],
    }
    live = {
        "assistants": {"a": {"mcp_servers": [{"env": "[redacted]"}]}},
        "states": [{"id": "s", "next": "a"}],
    }
    text = _render(doc, live, secrets=[SECRET])
    assert "states[s].next" in text
    assert (
        "note: MCP credential fields are masked; changes there are not listed" in text
    )
    assert SECRET not in text


def test_secret_in_path_value_is_scrubbed():
    text = _render({"a": f"v-{SECRET}"}, {"a": "x"}, secrets=[SECRET])
    assert SECRET not in text


def test_other_field_prints_as_before():
    text = _render({"a": 1}, {"a": 2}, field="system_prompt")
    assert text == (
        'Differences:\n  system_prompt\n    document: {"a": 1}\n    live:     {"a": 2}\n'
    )


def test_json_output_keeps_full_values():
    doc = {"states": [{"id": "r", "next": "a"}]}
    live = {"states": [{"id": "r", "next": "b"}]}
    plan = Plan(
        differences=[
            Difference(field="yaml_config", document_value=doc, live_value=live)
        ]
    )
    data = json.loads(_render(doc, live, json_output=True))
    assert data["differences"] == plan.model_dump(mode="json")["differences"]


def test_identical_config_has_no_differences():
    text = render_plan(
        Plan(differences=[]), json_output=False, status=ExitStatus.SUCCESS
    )
    assert text.startswith("No differences.")


def test_only_workflow_policy_compares_yaml_config():
    holders = [k for k, p in FIELD_POLICIES.items() if "yaml_config" in p.comparable]
    assert len(holders) == 1


def test_note_not_triggered_by_literal_text_in_unmasked_value():
    text = _render({"a": ["note [redacted] here"], "b": 1}, {"a": [], "b": 2})
    assert "note:" not in text
