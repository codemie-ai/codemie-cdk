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
"""Integration credential entries: pointer, plain value and resource forms."""

import json

import pytest
from pydantic import ValidationError

from codemie_iac.integration_keys import classify
from codemie_iac.schema import document_json_schema
from codemie_iac.specs.integration import (
    IntegrationSpec,
    PointerEntry,
    ResourceEntry,
    ValueEntry,
)
from codemie_sdk.models.integration import CredentialTypes

SECRET = "s3cr3t-do-not-leak"


def _spec(ctype, entries, alias="main"):
    return IntegrationSpec.model_validate(
        {"alias": alias, "credential_type": ctype, "credential_values": entries}
    )


def _fail(ctype, entries):
    with pytest.raises(ValidationError) as exc:
        _spec(ctype, entries)
    return exc.value


def _assert_no_leak(err):
    assert SECRET not in str(err)
    assert SECRET not in repr(err)
    assert SECRET not in json.dumps(err.errors(include_input=False), default=str)
    assert SECRET not in err.json()


@pytest.mark.parametrize(
    "ctype,key,value,expected",
    [
        (CredentialTypes.JIRA, "url", "https://x", "plain"),
        (CredentialTypes.JIRA, "token", "abc", "secret"),
        (CredentialTypes.JIRA, "no_such_key", "abc", "secret"),
        (CredentialTypes.JIRA, "url", "****", "masked"),
        (CredentialTypes.JIRA, "token", "*" * 40, "masked"),
        (CredentialTypes.WEBHOOK, "resource_id", "abc", "resource"),
        (CredentialTypes.MS_TEAMS, "assistant_ids", ["a"], "resource"),
    ],
)
def test_classify(ctype, key, value, expected):
    assert classify(ctype, key, value) == expected


def test_pointer_only_document_loads_unchanged():
    spec = _spec(CredentialTypes.JIRA, [{"key": "token", "ref": "env:JIRA_TOKEN"}])
    assert isinstance(spec.credential_values[0], PointerEntry)
    assert spec.credential_values[0].ref.root == "env:JIRA_TOKEN"


def test_plain_value_and_resource_load():
    spec = _spec(
        CredentialTypes.WEBHOOK,
        [
            {"key": "resource_type", "value": "assistant"},
            {"key": "resource_id", "resource": {"kind": "assistant", "name": "a"}},
        ],
    )
    assert isinstance(spec.credential_values[0], ValueEntry)
    assert isinstance(spec.credential_values[1], ResourceEntry)


def test_ms_teams_list_of_assistants_loads():
    spec = _spec(
        CredentialTypes.MS_TEAMS,
        [
            {
                "key": "assistant_ids",
                "resource": [
                    {"kind": "assistant", "name": "a"},
                    {"kind": "assistant", "name": "b"},
                ],
            }
        ],
    )
    assert len(spec.credential_values[0].resource) == 2


@pytest.mark.parametrize(
    "ctype,entry",
    [
        (CredentialTypes.JIRA, {"key": "token", "value": SECRET}),
        (CredentialTypes.JIRA, {"key": "mystery", "value": SECRET}),
        (CredentialTypes.JIRA, {"key": "url", "value": "****"}),
        (CredentialTypes.JIRA, {"key": "url", "ref": "env:A", "value": SECRET}),
        (
            CredentialTypes.WEBHOOK,
            {
                "key": "resource_id",
                "value": SECRET,
                "resource": {"kind": "assistant", "name": "a"},
            },
        ),
        (
            CredentialTypes.WEBHOOK,
            {
                "key": "resource_id",
                "ref": "env:A",
                "resource": {"kind": "assistant", "name": "a"},
            },
        ),
        (CredentialTypes.JIRA, {"key": "url"}),
        (CredentialTypes.WEBHOOK, {"key": "resource_id", "value": SECRET}),
        (
            CredentialTypes.JIRA,
            {"key": "url", "resource": {"kind": "assistant", "name": "a"}},
        ),
    ],
)
def test_invalid_entries_name_entry_and_hide_value(ctype, entry):
    err = _fail(ctype, [entry])
    text = str(err)
    assert entry["key"] in text
    assert "main" in text
    assert ctype.value in text
    _assert_no_leak(err)


def test_kind_must_match_resource_type_value():
    err = _fail(
        CredentialTypes.WEBHOOK,
        [
            {"key": "resource_type", "value": "workflow"},
            {"key": "resource_id", "resource": {"kind": "assistant", "name": "a"}},
        ],
    )
    assert "resource_id" in str(err)


def test_list_only_for_assistant_ids():
    err = _fail(
        CredentialTypes.WEBHOOK,
        [{"key": "resource_id", "resource": [{"kind": "assistant", "name": "a"}]}],
    )
    assert "resource_id" in str(err)


def test_ms_teams_requires_assistants():
    err = _fail(
        CredentialTypes.MS_TEAMS,
        [{"key": "assistant_ids", "resource": [{"kind": "workflow", "name": "w"}]}],
    )
    assert "assistant_ids" in str(err)


def test_duplicate_keys_still_rejected():
    err = _fail(
        CredentialTypes.JIRA,
        [{"key": "url", "value": "a"}, {"key": "url", "value": "b"}],
    )
    assert "duplicate" in str(err)


def test_schema_generation_exposes_entry_members():
    defs = document_json_schema()["$defs"]
    for name in ("PointerEntry", "ValueEntry", "ResourceEntry"):
        assert name in defs


def test_url_with_embedded_credentials_is_rejected_and_hidden():
    url = f"https://user:{SECRET}@host.example.com"
    err = _fail(CredentialTypes.JIRA, [{"key": "url", "value": url}])
    _assert_no_leak(err)


def test_list_plain_value_loads():
    spec = _spec(CredentialTypes.WEBHOOK, [{"key": "webhook_id", "value": ["a", "b"]}])
    assert spec.credential_values[0].value == ["a", "b"]
