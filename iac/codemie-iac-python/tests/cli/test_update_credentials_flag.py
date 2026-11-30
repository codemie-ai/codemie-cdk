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


"""``apply --update-credentials`` end to end (no platform is contacted)."""

import io
import json
from pathlib import Path

import pytest

from codemie_iac import serializer
from codemie_iac.cli import main as main_module
from codemie_iac.cli.commands.apply import apply_command
from codemie_iac.cli.exit_status import ExitStatus
from codemie_iac.cli.main import main
from codemie_iac.envelope import Bundle
from tests.plan_apply.fakes import FakeAssistants, FakeClient
from tests.plan_apply.helpers import (
    _integration,
    _masked_integration_client,
)
from tests.plan_apply.test_single_entity_apply import _assistant, _live

SECRET = "rotated-s3cret-value"


def _write(path: Path, *docs) -> Path:
    path.write_text(serializer.to_yaml(Bundle(list(docs))))
    return path


def _run(path, client, environ, json_output=False):
    out = io.StringIO()
    status = apply_command(
        path,
        "int-1",
        json_output=json_output,
        project="proj",
        client=client,
        out=out,
        environ=environ,
        update_credentials=True,
    )
    return status, out.getvalue()


@pytest.mark.parametrize("json_output", [False, True])
def test_integration_credential_is_rotated_from_env(tmp_path, json_output):
    client = _masked_integration_client()
    path = _write(tmp_path / "i.yaml", _integration(ref="env:JIRA_TOKEN"))
    status, text = _run(path, client, {"JIRA_TOKEN": SECRET}, json_output)
    assert status == ExitStatus.SUCCESS
    (call,) = client.integrations.calls_to("update")
    assert call.args[1].credential_values[0].value == SECRET
    assert SECRET not in text
    if json_output:
        assert json.loads(text)["changed"] is True


def test_document_without_credentials_exits_with_nothing_to_update(tmp_path):
    client = FakeClient(assistants=FakeAssistants(get=_live()))
    path = _write(tmp_path / "a.yaml", _assistant())
    out = io.StringIO()
    status = apply_command(
        path,
        "asst-1",
        json_output=False,
        project="proj",
        client=client,
        out=out,
        environ={},
        update_credentials=True,
    )
    assert status == ExitStatus.INVALID_DOCUMENT
    assert "nothing to update: the document has no credential references" in (
        out.getvalue()
    )
    assert client.assistants.calls_to("update") == []


def test_unset_variable_fails_before_write_naming_the_reference(tmp_path):
    client = _masked_integration_client()
    path = _write(tmp_path / "i.yaml", _integration(ref="env:JIRA_TOKEN"))
    status, text = _run(path, client, {})
    assert status == ExitStatus.UNRESOLVED_INPUT
    assert "env:JIRA_TOKEN" in text
    assert client.integrations.calls_to("update") == []


def test_flag_is_parsed_and_passed_on(monkeypatch):
    calls = {}

    def fake(path, entity_id, **kwargs):
        calls.update(kwargs)
        return ExitStatus.SUCCESS

    class _Target:
        project = "demo"
        environment = {}
        warnings = ()

        def build_client(self):
            return "client"

    monkeypatch.setattr(main_module.TargetConfig, "resolve", lambda *a, **k: _Target())
    monkeypatch.setattr(main_module, "apply_command", fake)
    assert main(["apply", "f.yaml", "--id", "x", "--update-credentials"]) == 0
    assert calls["update_credentials"] is True
    assert main(["apply", "f.yaml", "--id", "x"]) == 0
    assert calls["update_credentials"] is False


@pytest.mark.parametrize(
    "argv",
    [
        ["apply", "--update-credentials", "--id", "x", "."],
        ["apply", "--update-credentials", "f.yaml"],
    ],
    ids=["directory", "no-id"],
)
def test_flag_needs_a_single_file_and_id_before_any_client(monkeypatch, argv, capsys):
    def _resolve(*args, **kwargs):
        raise AssertionError("usage checks must run before any target is resolved")

    monkeypatch.setattr(main_module.TargetConfig, "resolve", _resolve)
    assert main(argv) == ExitStatus.CONFIG_ERROR
    assert (
        "--update-credentials updates one existing entity: pass a single file "
        "with --id" in capsys.readouterr().out
    )


def test_library_call_with_a_directory_rejects_the_flag(tmp_path):
    client = FakeClient(assistants=FakeAssistants(get=_live()))
    out = io.StringIO()
    status = apply_command(
        tmp_path,
        "asst-1",
        json_output=False,
        project="proj",
        client=client,
        out=out,
        environ={},
        update_credentials=True,
    )
    assert status == ExitStatus.CONFIG_ERROR
    assert "--update-credentials needs a single file with --id" in out.getvalue()
