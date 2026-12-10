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
from codemie_iac.schema import (
    validate_document,
    DocumentValidationError,
    document_json_schema,
)


def test_document_json_schema_is_a_dict():
    schema = document_json_schema()
    assert isinstance(schema, dict)
    assert "properties" in schema or "$defs" in schema


def test_valid_document_passes():
    sample_document_dict = {
        "version": "v1",
        "meta": {"kind": "category", "name": "cat1"},
        "spec": {"name": "cat1", "description": "A category"},
    }
    validate_document(sample_document_dict)  # no raise


def test_malformed_document_names_json_path():
    bad = {"version": "v1", "meta": {"kind": "skill"}, "spec": {}}  # meta.name missing
    with pytest.raises(DocumentValidationError) as exc:
        validate_document(bad)
    assert "meta" in exc.value.json_path


def test_assistant_schema_exposes_skill_ids():
    from codemie_iac.specs.assistant import AssistantSpec

    assert "skill_ids" in AssistantSpec.model_json_schema()["properties"]


def test_assistant_schema_lists_disabled_context_tools_as_optional():
    schema = document_json_schema()
    assistant = schema["$defs"]["AssistantSpec"]
    assert "disabled_context_tools" in assistant["properties"]
    assert "disabled_context_tools" not in assistant.get("required", [])


def _integration_doc(entries, credential_type="Webhook"):
    return {
        "version": "v1",
        "meta": {"kind": "integration", "name": "x"},
        "spec": {
            "alias": "x",
            "credential_type": credential_type,
            "credential_values": entries,
        },
    }


def test_schema_accepts_pointer_value_and_resource_name_entries():
    validate_document(
        _integration_doc(
            [
                {"key": "secure_header_value", "ref": "env:X_SECURE_HEADER_VALUE"},
                {"key": "is_enabled", "value": True},
                {"key": "resource_type", "value": "workflow"},
                {"key": "resource_id", "value": "w"},
            ]
        )
    )


def test_schema_accepts_name_list_for_ms_teams():
    validate_document(
        _integration_doc(
            [{"key": "assistant_ids", "value": ["a"]}],
            credential_type="MSTeams",
        )
    )


def test_schema_rejects_entry_with_two_forms():
    with pytest.raises(DocumentValidationError):
        validate_document(
            _integration_doc(
                [{"key": "is_enabled", "value": True, "ref": "env:X_IS_ENABLED"}]
            )
        )


def test_every_example_integration_loads():
    from pathlib import Path

    from codemie_iac import from_yaml

    root = Path(__file__).resolve().parents[1] / "examples"
    files = [
        p
        for p in root.rglob("*.yaml")
        if "kind: integration" in p.read_text(encoding="utf-8")
    ]
    assert len(files) >= 4
    for path in files:
        from_yaml(path.read_text(encoding="utf-8"))


def test_schema_check_rejects_a_resource_name_without_resource_type():
    doc = _integration_doc([{"key": "resource_id", "value": "w"}])
    with pytest.raises(DocumentValidationError) as info:
        validate_document(doc)
    assert "resource_type" in str(info.value)
