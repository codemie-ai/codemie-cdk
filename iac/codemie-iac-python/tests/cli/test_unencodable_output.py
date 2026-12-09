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

"""Text output to a stream that cannot encode a character.

After the platform has accepted a write, a ``UnicodeEncodeError`` while
printing the result must not turn into a failed apply (a retry would create
a duplicate). Output is escaped instead; export, whose stdout is the YAML
document, stays strict.
"""

import io
import sys
from types import SimpleNamespace

import pytest

from codemie_iac.cli.commands.apply import apply_command
from codemie_iac.cli.commands.export import export_command
from codemie_iac.cli.commands.plan import plan_command
from codemie_iac.cli.exit_status import ExitStatus
from codemie_iac.cli.init_command import init_command
from codemie_iac.cli.main import _fail
from codemie_iac.cli.target_config import ConfigError
from tests.cli.test_apply_command import (
    _named_contract_wf,
    _real_workflow_service,
    _write,
)
from tests.plan_apply.fakes import FakeClient, FakeExport
from tests.plan_apply.test_single_entity_apply import _contract_wf

NON_ASCII = "café ✓"
ESCAPED = "caf\\xe9 \\u2713"
CP1252_ONLY_GAP = "Ж"  # Cyrillic Zhe: not in cp1252


class Out(io.TextIOWrapper):
    """A strict text stream over bytes that records every write call."""

    def __init__(self, encoding="ascii"):
        super().__init__(io.BytesIO(), encoding=encoding, errors="strict")
        self.calls = []

    def write(self, text):
        self.calls.append(text)
        return super().write(text)

    def text(self):
        self.flush()
        return self.buffer.getvalue().decode(self.encoding)


def _save_body(message, wf_id="wf-1"):
    return {
        "data": {"id": wf_id, "name": "wf"},
        "message": "saved",
        "warnings": [
            {
                "kind": "contract_validation",
                "state_id": "s",
                "outcome": "UNVERIFIED",
                "message": message,
            }
        ],
    }


def _apply(path, entity_id, client, out, json_output=False):
    return apply_command(
        path,
        entity_id,
        json_output=json_output,
        project="proj",
        client=client,
        out=out,
    )


def _single(tmp_path, monkeypatch, entity_id, message, encoding="ascii"):
    live = {
        "id": "wf-1",
        "project": "proj",
        "name": "wf",
        "description": "old description",
        "mode": "Sequential",
        "yaml_config": "states: []",
    }
    method = "PUT" if entity_id else "POST"
    service, _ = _real_workflow_service(
        monkeypatch, live=live, saves={method: (200, _save_body(message))}
    )
    path = _write(tmp_path / "w.yaml", _contract_wf(save_validation="warn"))
    out = Out(encoding)
    status = _apply(path, entity_id, FakeClient(workflows=service), out)
    return status, out


@pytest.mark.parametrize("entity_id", [None, "wf-1"], ids=["create", "update"])
def test_accepted_save_with_unencodable_warning_still_succeeds(
    tmp_path, monkeypatch, entity_id
):
    status, out = _single(tmp_path, monkeypatch, entity_id, NON_ASCII)
    text = out.text()
    assert status == ExitStatus.SUCCESS
    assert "(id: wf-1)" in text
    assert f"warning: s [UNVERIFIED] {ESCAPED}" in text
    assert len(out.calls) == 1


def test_accepted_save_with_cp1252_output_still_succeeds(tmp_path, monkeypatch):
    status, out = _single(
        tmp_path, monkeypatch, None, f"{CP1252_ONLY_GAP} ok", encoding="cp1252"
    )
    text = out.text()
    assert status == ExitStatus.SUCCESS
    assert "(id: wf-1)" in text
    assert "\\u0416 ok" in text
    assert len(out.calls) == 1


def test_utf8_output_with_ordinary_non_ascii_is_unchanged(tmp_path, monkeypatch):
    status, out = _single(tmp_path, monkeypatch, None, NON_ASCII, encoding="utf-8")
    text = out.text()
    assert status == ExitStatus.SUCCESS
    assert f"warning: s [UNVERIFIED] {NON_ASCII}" in text
    assert "\\x" not in text and "\\u" not in text
    assert len(out.calls) == 1


def test_utf8_output_with_a_lone_surrogate_still_succeeds(tmp_path, monkeypatch):
    status, out = _single(tmp_path, monkeypatch, None, "a\ud800b", encoding="utf-8")
    text = out.text()
    assert status == ExitStatus.SUCCESS
    assert "(id: wf-1)" in text
    assert "a\\ud800b" in text


def test_directory_apply_with_unencodable_entity_name_still_succeeds(
    tmp_path, monkeypatch
):
    service, sent = _real_workflow_service(
        monkeypatch, saves={"POST": (200, _save_body("m"))}
    )
    name = "wf-é"
    _write(tmp_path / "a.yaml", _named_contract_wf(name))
    out = Out()
    status = _apply(tmp_path, None, FakeClient(workflows=service), out)
    text = out.text()
    assert status == ExitStatus.SUCCESS
    assert "wf-\\xe9" in text and "(id: wf-1)" in text
    assert len(out.calls) == 1
    assert [r.method for r in sent].count("POST") == 1


def test_rejection_with_unencodable_text_is_reported_and_escaped(tmp_path, monkeypatch):
    body = {
        "error": {
            "message": "Workflow Configuration error",
            "details": {
                "error_type": "resource_validation",
                "message": "bad",
                "errors": [
                    {"message": NON_ASCII, "state_id": "s1", "path": "assistant_id"}
                ],
            },
            "help": "",
        }
    }
    service, _ = _real_workflow_service(monkeypatch, saves={"POST": (400, body)})
    path = _write(tmp_path / "w.yaml", _contract_wf(save_validation="warn"))
    out = Out()
    status = _apply(path, None, FakeClient(workflows=service), out)
    assert status == ExitStatus.APPLY_FAILED
    assert f"  - s1: assistant_id: {ESCAPED}" in out.text().splitlines()


def test_plan_error_with_unencodable_text_keeps_its_exit_code(tmp_path):
    out = Out()
    status = plan_command(
        tmp_path / "dóc.yaml",
        "asst-1",
        json_output=False,
        project="proj",
        client=FakeClient(),
        out=out,
    )
    assert status != ExitStatus.SUCCESS
    assert "d\\xf3c.yaml" in out.text()


def test_init_with_unencodable_path_still_exits_zero(tmp_path):
    out = Out()
    code = init_command(
        False,
        config_path=str(tmp_path / "cönfig.yaml"),
        json_output=False,
        out=out,
    )
    assert code == 0
    assert "c\\xf6nfig.yaml" in out.text()


def test_fail_with_unencodable_text_keeps_its_status(monkeypatch):
    out = Out()
    monkeypatch.setattr(sys, "stdout", out)
    args = SimpleNamespace(command="apply", json=False)
    status = _fail(ConfigError("bad ñ"), args, ExitStatus.CONFIG_ERROR)
    assert status == ExitStatus.CONFIG_ERROR
    assert "bad \\xf1" in out.text()


def test_export_of_non_ascii_yaml_to_an_ascii_stream_still_fails():
    category = {
        "version": "v1",
        "meta": {"kind": "category", "name": "cat1"},
        "spec": {"name": "cat1", "description": NON_ASCII},
    }
    client = FakeClient(export=FakeExport({("category", "c1"): category}))
    out, err = Out(), io.StringIO()
    status = export_command(
        "category", "c1", None, project="p", client=client, out=out, err=err
    )
    assert status == ExitStatus.APPLY_FAILED
    assert out.text() == ""
    assert "UnicodeEncodeError" in err.getvalue()
