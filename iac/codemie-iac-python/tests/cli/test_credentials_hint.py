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


"""The credential rotation hint in plan and apply output."""

import json

from codemie_iac.cli.exit_status import ExitStatus
from codemie_iac.cli.render import (
    CREDENTIALS_HINT,
    render_apply_result,
    render_plan,
)
from codemie_iac.plan_apply import ApplyResult, CannotCompare, Plan

HINT = "credentials are not compared; use --update-credentials to rotate"
SECRET = "s3cr3t-token-value"


def _plan(*findings):
    return Plan(differences=[], cannot_compare=list(findings))


def _credential():
    return CannotCompare(field="credential_values", reason="masked", credential=True)


def _render_plan(plan, json_output=False):
    return render_plan(plan, json_output=json_output, status=ExitStatus.SUCCESS)


def test_hint_text_is_exact():
    assert CREDENTIALS_HINT == HINT


def test_empty_plan_with_credential_finding_prints_the_hint_not_the_warning():
    text = _render_plan(_plan(_credential()))
    assert HINT in text
    assert "cannot compare credential_values" not in text


def test_mixed_plan_keeps_non_credential_warnings():
    other = CannotCompare(field="timezone", reason="not returned")
    text = _render_plan(_plan(_credential(), other))
    assert HINT in text
    assert "warning: cannot compare timezone: not returned" in text


def test_plan_without_credential_finding_has_no_hint():
    other = CannotCompare(field="timezone", reason="not returned")
    assert HINT not in _render_plan(_plan(other))


def test_plan_with_differences_is_unchanged():
    from codemie_iac.plan_apply import Difference

    plan = Plan(
        differences=[Difference(field="x", document_value="a", live_value="b")],
        cannot_compare=[_credential()],
    )
    text = _render_plan(plan)
    assert "Differences:" in text and HINT not in text
    assert "warning: cannot compare credential_values" in text


def test_plan_json_has_no_credential_key():
    data = json.loads(_render_plan(_plan(_credential()), json_output=True))
    assert "credential" not in data["cannot_compare"][0]


def test_apply_prints_the_hint_and_remaining_uncomparable():
    result = ApplyResult(
        id="i",
        created=False,
        changed=False,
        uncomparable=["timezone"],
        credentials_not_compared=True,
    )
    text = render_apply_result(result, json_output=False, status=ExitStatus.SUCCESS)
    assert HINT in text and "could not compare timezone" in text


def test_apply_without_flag_has_no_hint():
    result = ApplyResult(id="i", created=False, changed=False)
    text = render_apply_result(result, json_output=False, status=ExitStatus.SUCCESS)
    assert HINT not in text


def test_apply_json_carries_the_key():
    result = ApplyResult(
        id="i", created=False, changed=False, credentials_not_compared=True
    )
    data = json.loads(
        render_apply_result(result, json_output=True, status=ExitStatus.SUCCESS)
    )
    assert data["credentials_not_compared"] is True


def test_hint_output_holds_no_secret():
    result = ApplyResult(
        id="i", created=False, changed=False, credentials_not_compared=True
    )
    text = render_apply_result(
        result, json_output=False, status=ExitStatus.SUCCESS, secrets=[SECRET]
    )
    assert SECRET not in text
