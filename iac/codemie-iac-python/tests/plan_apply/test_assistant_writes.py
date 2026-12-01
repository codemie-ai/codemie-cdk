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


"""An assistant the platform declines is a failure."""

from types import SimpleNamespace

import pytest
from codemie_iac.credentials import CredentialRef
from codemie_iac.plan_apply.bulk_create import (
    BulkCreator,
)
from codemie_iac.plan_apply.credentials import EnvCredentialResolver
from codemie_iac.plan_apply.errors import (
    ApplyError,
    DeclinedCreateError,
    PlatformRejectionError,
)
from codemie_iac.plan_apply.single_apply import SingleEntityPlanner
from .fakes import (
    FakeAssistants,
    FakeClient,
)

from .helpers import (
    TARGET,
    _assistant,
    _declined,
    _live_assistant,
    _planner,
)

_LEAK = "s3cr3t-quoted-by-platform"


def _resolver_that_revealed(secret):
    resolver = EnvCredentialResolver({"V": secret})
    resolver.resolve(CredentialRef("env:V"))
    return resolver


def test_bulk_create_reports_a_declined_assistant_as_failed():
    client = FakeClient(
        assistants=FakeAssistants(create=_declined("Jira is not connected"))
    )
    report = BulkCreator(client).create_all([_assistant()], TARGET)
    assert report.created == []
    assert report.failed.error_type == "integration_missing"
    assert "Jira is not connected" in report.failed.reason


def test_single_create_and_update_raise_for_a_declined_assistant():
    client = FakeClient(
        assistants=FakeAssistants(
            create=_declined(),
            update=_declined(),
            get=_live_assistant(system_prompt="x"),
        )
    )
    with pytest.raises(ApplyError) as created:
        _planner(client).apply(_assistant(), None, TARGET)
    with pytest.raises(ApplyError) as updated:
        _planner(client).apply(_assistant(), "asst-1", TARGET)
    assert created.value.error_type == updated.value.error_type == "integration_missing"


def _no_id(validation=None):
    return SimpleNamespace(message="ok", assistant_id=None, validation=validation)


def test_create_without_id_or_validation_is_failed():
    client = FakeClient(assistants=FakeAssistants(create=_no_id()))
    with pytest.raises(ApplyError) as raised:
        _planner(client).apply(_assistant(), None, TARGET)
    assert raised.value.error_type == "integration_missing"
    assert "the platform returned no assistant id" in raised.value.reason


def test_create_without_id_caps_a_long_platform_message():
    validation = SimpleNamespace(message="x" * 5000)
    client = FakeClient(assistants=FakeAssistants(create=_no_id(validation)))
    with pytest.raises(ApplyError) as raised:
        _planner(client).apply(_assistant(), None, TARGET)
    assert len(raised.value.reason) <= 500


def test_create_with_id_and_no_validation_is_created():
    result = _planner(FakeClient()).apply(_assistant(), None, TARGET)
    assert result.id == "asst-1"


@pytest.mark.parametrize("assistant_id", [None, "asst-9"])
def test_create_with_missing_integrations_is_failed_with_id_or_not(assistant_id):
    response = _declined("Jira is not connected")
    response.assistant_id = assistant_id
    client = FakeClient(assistants=FakeAssistants(create=response))
    with pytest.raises(ApplyError) as raised:
        _planner(client).apply(_assistant(), None, TARGET)
    assert raised.value.error_type == "integration_missing"
    assert "Jira is not connected" in raised.value.reason


def test_update_without_id_or_validation_is_not_failed():
    client = FakeClient(
        assistants=FakeAssistants(
            update=_no_id(), get=_live_assistant(system_prompt="x")
        )
    )
    _planner(client).apply(_assistant(), "asst-1", TARGET)
    assert len(client.assistants.calls_to("update")) == 1


def test_declined_update_stays_a_plain_apply_error():
    client = FakeClient(
        assistants=FakeAssistants(
            update=_declined(), get=_live_assistant(system_prompt="x")
        )
    )
    with pytest.raises(ApplyError) as raised:
        _planner(client).apply(_assistant(), "asst-1", TARGET)
    assert not isinstance(raised.value, PlatformRejectionError)
    assert "Jira" in raised.value.reason


def test_bulk_stops_at_a_declined_create():
    client = FakeClient(assistants=FakeAssistants(create=_declined("not saved: X")))
    report = BulkCreator(client).create_all([_assistant("a"), _assistant("b")], TARGET)
    assert report.created == []
    assert "not saved: X" in report.failed.reason
    assert len(client.assistants.calls_to("create")) == 1


def test_declined_message_is_scrubbed_before_it_reaches_a_library_caller():
    client = FakeClient(
        assistants=FakeAssistants(
            create=_no_id(SimpleNamespace(message=f"bad {_LEAK}"))
        )
    )
    resolver = _resolver_that_revealed(_LEAK)
    report = BulkCreator(client, credentials=resolver).create_all(
        [_assistant()], TARGET
    )
    assert _LEAK not in report.failed.reason
    with pytest.raises(ApplyError) as raised:
        SingleEntityPlanner(client, credentials=resolver).apply(
            _assistant(), None, TARGET
        )
    assert _LEAK not in raised.value.reason
    assert _LEAK not in str(raised.value)


def test_cap_cannot_leave_a_prefix_of_a_secret():
    message = "x" * 495 + _LEAK
    error = DeclinedCreateError("integration_missing", "assistant", "a", message)
    capped = error.scrubbed([_LEAK]).reason
    assert len(capped) <= 500
    assert _LEAK[:5] not in capped


def test_missing_integrations_without_a_message_names_the_credential_types():
    client = FakeClient(assistants=FakeAssistants(create=_declined()))
    with pytest.raises(ApplyError) as raised:
        _planner(client).apply(_assistant(), None, TARGET)
    assert "credential types: Jira" in raised.value.reason
    assert "no assistant id" not in raised.value.reason


def test_missing_integrations_with_a_message_keeps_the_credential_types():
    client = FakeClient(assistants=FakeAssistants(create=_declined("not saved: X")))
    with pytest.raises(ApplyError) as raised:
        _planner(client).apply(_assistant(), None, TARGET)
    assert "not saved: X" in raised.value.reason
    assert "credential types: Jira" in raised.value.reason
