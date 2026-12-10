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

import requests
import yaml

import pytest
from codemie_iac.cli.commands.export import export_command
from codemie_iac.cli.exit_status import ExitStatus
from codemie_iac.cli.main import main
from codemie_iac.envelope import Bundle, Document
from codemie_iac.serializer import to_yaml
from types import SimpleNamespace

from tests.plan_apply.fakes import (
    FakeIntegrations,
    FakeAssistants,
    FakeCategories,
    FakeClient,
    FakeDatasources,
    FakeExport,
    FakeWorkflows,
)

CATEGORY = {
    "version": "v1",
    "meta": {"kind": "category", "name": "cat1"},
    "spec": {"name": "cat1", "description": "A category"},
}
INTEGRATION = {
    "version": "v1",
    "meta": {"kind": "integration", "name": "jira"},
    "spec": {
        "alias": "jira",
        "credential_type": "Jira",
        "credential_values": [{"key": "token", "ref": "env:JIRA_TOKEN"}],
    },
}
EXPECTED = to_yaml(Bundle([Document.model_validate(CATEGORY)]))


def _client(**kw):
    return FakeClient(export=FakeExport({("category", "c1"): CATEGORY}, **kw))


def _run(client, out_path=None, kind="category", environ=None):
    out, err = io.StringIO(), io.StringIO()
    status = export_command(
        kind,
        "c1",
        out_path,
        project="p",
        client=client,
        out=out,
        err=err,
        environ=environ,
    )
    return status, out.getvalue(), err.getvalue()


def test_prints_yaml_to_out():
    status, text, err = _run(_client())
    assert status == ExitStatus.SUCCESS
    assert text == EXPECTED
    assert err == ""


def test_out_path_writes_file_and_keeps_out_empty(tmp_path):
    target = tmp_path / "c.yaml"
    status, text, _ = _run(_client(), str(target))
    assert status == ExitStatus.SUCCESS
    assert text == ""
    assert target.read_text() == EXPECTED


def test_http_error_writes_no_file(tmp_path):
    target = tmp_path / "c.yaml"
    error = requests.HTTPError("500 Server Error")
    status, text, err = _run(_client(error=error), str(target))
    assert status == ExitStatus.APPLY_FAILED
    assert text == ""
    assert "HTTPError" in err
    assert not target.exists()


def test_existing_out_file_untouched_on_failure(tmp_path):
    target = tmp_path / "c.yaml"
    target.write_text("keep")
    status, _, _ = _run(_client(), str(target), kind="skill")
    assert status == ExitStatus.APPLY_FAILED
    assert target.read_text() == "keep"


def test_credential_is_a_reference_only():
    client = FakeClient(export=FakeExport({("integration", "c1"): INTEGRATION}))
    status, text, _ = _run(
        client, kind="integration", environ={"JIRA_TOKEN": "s3cret-value"}
    )
    assert status == ExitStatus.SUCCESS
    assert "env:JIRA_TOKEN" in text
    assert "s3cret-value" not in text


def test_bogus_kind_is_a_usage_error():
    assert main(["export", "bogus", "--id", "x"]) == int(ExitStatus.CONFIG_ERROR)


def test_json_flag_is_rejected():
    assert main(["export", "category", "--id", "x", "--json"]) == int(
        ExitStatus.CONFIG_ERROR
    )


def _alias_client(*cats):
    return FakeClient(
        categories=FakeCategories(get_categories=list(cats)),
        export=FakeExport({("category", "c1"): CATEGORY}),
    )


def _by_alias(client, alias="cat1"):
    out, err = io.StringIO(), io.StringIO()
    status = export_command(
        "category",
        None,
        None,
        alias=alias,
        project="p",
        client=client,
        out=out,
        err=err,
    )
    return status, out.getvalue(), err.getvalue()


def test_alias_resolves_to_the_entity_id():
    status, text, _ = _by_alias(_alias_client(SimpleNamespace(id="c1", name="cat1")))
    assert (status, text) == (ExitStatus.SUCCESS, EXPECTED)


def test_unknown_alias_is_unresolved_and_names_the_problem():
    status, text, err = _by_alias(_alias_client(), alias="nope")
    assert status == ExitStatus.UNRESOLVED_INPUT
    assert text == ""
    assert "no category named 'nope'" in err


def test_ambiguous_alias_lists_the_ids():
    cats = [
        SimpleNamespace(id="c1", name="cat1"),
        SimpleNamespace(id="c2", name="cat1"),
    ]
    status, text, err = _by_alias(_alias_client(*cats))
    assert status == ExitStatus.UNRESOLVED_INPUT
    assert text == ""
    assert "--id with one of: c1, c2" in err


def test_id_or_alias_is_required_and_exclusive():
    assert main(["export", "category"]) == int(ExitStatus.CONFIG_ERROR)
    both = ["export", "category", "--id", "x", "--alias", "y"]
    assert main(both) == int(ExitStatus.CONFIG_ERROR)


# --- integration entries ----------------------------------------------------


def _raw_integration(credential_type, entries, alias="hook"):
    return {
        "version": "v1",
        "meta": {"kind": "integration", "name": alias},
        "spec": {
            "alias": alias,
            "project_name": "p",
            "credential_type": credential_type,
            "credential_values": entries,
        },
    }


def _export_integration(raw, **services):
    client = FakeClient(export=FakeExport({("integration", "i1"): raw}), **services)
    out, err = io.StringIO(), io.StringIO()
    status = export_command(
        "integration", "i1", None, project="p", client=client, out=out, err=err
    )
    return status, out.getvalue(), err.getvalue()


def _entries(text):
    loaded = yaml.safe_load(text)
    document = loaded["documents"][0] if "documents" in loaded else loaded
    return document["spec"]["credential_values"]


def _workflows(**by_id):
    items = [v for v in by_id.values() if not isinstance(v, Exception)]
    return FakeWorkflows(by_id=by_id, items=items)


def test_webhook_plain_and_resource_entries_round_trip():
    raw = _raw_integration(
        "Webhook",
        [
            {"key": "webhook_id", "value": "w-1"},
            {"key": "is_enabled", "value": True},
            {"key": "resource_type", "value": "workflow"},
            {"key": "resource_id", "value": "wf-9"},
        ],
    )
    status, text, err = _export_integration(
        raw,
        workflows=_workflows(
            **{"wf-9": SimpleNamespace(id="wf-9", name="flow", project="p")}
        ),
    )
    assert status == ExitStatus.SUCCESS, err
    assert _entries(text) == [
        {"key": "webhook_id", "value": "w-1"},
        {"key": "is_enabled", "value": True},
        {"key": "resource_type", "value": "workflow"},
        {"key": "resource_id", "value": "flow"},
    ]


def test_ms_teams_list_of_assistants_by_name():
    raw = _raw_integration(
        "MSTeams", [{"key": "assistant_ids", "value": ["a-1", "a-2"]}], alias="teams"
    )
    found = [
        SimpleNamespace(id="a-1", name="one", project="p"),
        SimpleNamespace(id="a-2", name="two", project="p"),
    ]
    assistants = FakeAssistants(by_id={a.id: a for a in found}, items=found)
    status, text, _ = _export_integration(raw, assistants=assistants)
    assert status == ExitStatus.SUCCESS
    assert _entries(text) == [{"key": "assistant_ids", "value": ["one", "two"]}]


def test_secret_unknown_and_masked_keys_become_pointers_in_order():
    raw = _raw_integration(
        "Webhook",
        [
            {"key": "gitlab_webhook_token", "value": "clear-token-123"},
            {"key": "webhook_id", "value": "w-1"},
            {"key": "mystery_key", "value": "clear-mystery"},
            {"key": "secure_header_value", "value": "************"},
        ],
    )
    status, text, _ = _export_integration(raw)
    assert status == ExitStatus.SUCCESS
    assert _entries(text) == [
        {"key": "gitlab_webhook_token", "ref": "env:HOOK_GITLAB_WEBHOOK_TOKEN"},
        {"key": "webhook_id", "value": "w-1"},
        {"key": "mystery_key", "ref": "env:HOOK_MYSTERY_KEY"},
        {"key": "secure_header_value", "ref": "env:HOOK_SECURE_HEADER_VALUE"},
    ]
    assert "clear-" not in text


_UUID = "6f1c2f0e-8f55-4c53-9a53-0b2f4a0f7a11"


def test_deleted_resource_keeps_its_id_and_warns_with_id_and_kind():
    raw = _raw_integration(
        "Scheduler",
        [
            {"key": "resource_type", "value": "assistant"},
            {"key": "resource_id", "value": _UUID},
        ],
        alias="sched",
    )
    status, text, err = _export_integration(raw, assistants=FakeAssistants(by_id={}))
    assert status == ExitStatus.SUCCESS
    assert _entries(text)[1] == {"key": "resource_id", "value": _UUID}
    assert "warning" in err and "sched" in err
    assert f"assistant id {_UUID}" in err


@pytest.mark.parametrize(
    "found",
    [
        [SimpleNamespace(id="wf-9", name="flow", project="other")],
        [
            SimpleNamespace(id="wf-9", name="flow", project="p"),
            SimpleNamespace(id="wf-2", name="flow", project="p"),
        ],
    ],
    ids=["other-project", "name-not-unique"],
)
def test_name_that_apply_could_not_bind_back_is_exported_as_the_id(found):
    raw = _raw_integration(
        "Webhook",
        [
            {"key": "resource_type", "value": "workflow"},
            {"key": "resource_id", "value": "wf-9"},
        ],
    )
    workflows = FakeWorkflows(by_id={"wf-9": found[0]}, items=found)
    status, text, err = _export_integration(raw, workflows=workflows)
    assert status == ExitStatus.SUCCESS
    assert _entries(text)[1] == {"key": "resource_id", "value": "wf-9"}
    assert "not the only workflow named 'flow'" in err


def test_scheduler_names_a_datasource_on_export():
    raw = _raw_integration(
        "Scheduler",
        [
            {"key": "resource_type", "value": "datasource"},
            {"key": "resource_id", "value": "ds-1"},
        ],
        alias="sched",
    )
    ds = SimpleNamespace(id="ds-1", name="docs", project_name="p")
    status, text, err = _export_integration(
        raw, datasources=FakeDatasources(by_id={"ds-1": ds}, items=[ds])
    )
    assert status == ExitStatus.SUCCESS, err
    assert _entries(text)[1] == {"key": "resource_id", "value": "docs"}


def test_non_404_lookup_error_fails_and_names_the_entry():
    raw = _raw_integration(
        "Webhook",
        [
            {"key": "resource_type", "value": "workflow"},
            {"key": "resource_id", "value": "wf-9"},
        ],
    )
    boom = requests.HTTPError("500 Server Error")
    status, text, err = _export_integration(raw, workflows=_workflows(**{"wf-9": boom}))
    assert status == ExitStatus.APPLY_FAILED
    assert text == ""
    assert "resource_id" in err and "warning" not in err


def test_pointer_only_integration_is_unchanged():
    status, text, err = _export_integration(INTEGRATION)
    assert status == ExitStatus.SUCCESS
    assert err == ""
    assert _entries(text) == [{"key": "token", "ref": "env:JIRA_TOKEN"}]


def test_url_with_userinfo_is_exported_as_a_pointer():
    raw = _raw_integration(
        "Jira", [{"key": "url", "value": "https://u:clear-pw@host.example.com"}]
    )
    status, text, _ = _export_integration(raw)
    assert status == ExitStatus.SUCCESS
    assert _entries(text) == [{"key": "url", "ref": "env:HOOK_URL"}]
    assert "clear-pw" not in text


@pytest.mark.parametrize(
    "value",
    ["https://clear-token@host.example.com", ["https://u:clear-pw@host.example.com"]],
)
def test_url_userinfo_without_password_or_in_a_list_is_a_pointer(value):
    raw = _raw_integration("Webhook", [{"key": "webhook_id", "value": value}])
    status, text, _ = _export_integration(raw)
    assert status == ExitStatus.SUCCESS
    assert "clear-" not in text
    assert _entries(text)[0].get("ref")


def test_list_plain_value_keeps_its_kind_on_export():
    raw = _raw_integration("Webhook", [{"key": "webhook_id", "value": ["a", "b"]}])
    status, text, _ = _export_integration(raw)
    assert status == ExitStatus.SUCCESS
    assert _entries(text) == [{"key": "webhook_id", "value": ["a", "b"]}]


def test_empty_assistant_id_list_is_exported_as_a_pointer():
    raw = _raw_integration("MSTeams", [{"key": "assistant_ids", "value": []}])
    status, text, _ = _export_integration(raw)
    assert status == ExitStatus.SUCCESS
    assert _entries(text) == [{"key": "assistant_ids", "ref": "env:HOOK_ASSISTANT_IDS"}]


def _pointer_only(credential_type, keys, alias="hook"):
    """What the platform's export answers: a pointer per key, never a value."""
    return _raw_integration(
        credential_type,
        [{"key": k, "ref": f"env:{alias.upper()}_{k.upper()}"} for k in keys],
        alias=alias,
    )


def _live(**values):
    return SimpleNamespace(
        credential_values=[SimpleNamespace(key=k, value=v) for k, v in values.items()]
    )


def test_pointer_only_export_gets_values_from_the_integration_read():
    raw = _pointer_only(
        "Webhook",
        [
            "is_enabled",
            "resource_id",
            "resource_type",
            "secure_header_value",
            "mystery",
        ],
    )
    live = _live(
        is_enabled=True,
        resource_type="workflow",
        resource_id="wf-9",
        secure_header_value="*" * 10,
        mystery="clear-mystery",
    )
    status, text, err = _export_integration(
        raw,
        integrations=FakeIntegrations(get=live),
        workflows=_workflows(
            **{"wf-9": SimpleNamespace(id="wf-9", name="flow", project="p")}
        ),
    )
    assert status == ExitStatus.SUCCESS, err
    assert _entries(text) == [
        {"key": "is_enabled", "value": True},
        {"key": "resource_type", "value": "workflow"},
        {"key": "resource_id", "value": "flow"},
        {"key": "secure_header_value", "ref": "env:HOOK_SECURE_HEADER_VALUE"},
        {"key": "mystery", "ref": "env:HOOK_MYSTERY"},
    ]
    assert "clear-mystery" not in text


def test_unmasked_webhook_secret_stays_a_pointer_on_pointer_only_export():
    raw = _pointer_only("Webhook", ["gitlab_webhook_token"])
    live = _live(gitlab_webhook_token="clear-token-123")
    status, text, _ = _export_integration(raw, integrations=FakeIntegrations(get=live))
    assert status == ExitStatus.SUCCESS
    assert _entries(text) == [
        {"key": "gitlab_webhook_token", "ref": "env:HOOK_GITLAB_WEBHOOK_TOKEN"}
    ]
    assert "clear-token-123" not in text


def test_failed_integration_read_keeps_the_pointers_and_warns():
    raw = _pointer_only("Webhook", ["is_enabled"])
    live = requests.ConnectionError("down with clear-secret-9")
    status, text, err = _export_integration(
        raw, integrations=FakeIntegrations(get=live)
    )
    assert status == ExitStatus.SUCCESS
    assert _entries(text) == [{"key": "is_enabled", "ref": "env:HOOK_IS_ENABLED"}]
    assert "live values unavailable" in err
    assert "clear-secret-9" not in err + text


def test_entries_follow_the_order_of_the_integration_read():
    keys = ["webhook_id", "gitlab_webhook_token", "resource_type", "is_enabled"]
    raw = _pointer_only("Webhook", sorted(keys))
    live = _live(
        webhook_id="w-1",
        gitlab_webhook_token="clear-token-123",
        resource_type="workflow",
        is_enabled=True,
    )
    status, text, _ = _export_integration(raw, integrations=FakeIntegrations(get=live))
    assert status == ExitStatus.SUCCESS
    assert [e["key"] for e in _entries(text)] == keys


def test_exported_integration_has_no_project_field():
    raw = _pointer_only("Webhook", ["is_enabled"])
    raw["spec"]["project_name"] = "p"
    status, text, _ = _export_integration(
        raw, integrations=FakeIntegrations(get=_live(is_enabled=True))
    )
    assert status == ExitStatus.SUCCESS
    assert "project_name" not in text
