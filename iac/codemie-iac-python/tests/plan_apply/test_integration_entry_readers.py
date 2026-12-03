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
"""Plan and apply preflight read only pointer entries for env references."""

from codemie_iac.envelope import DocumentKind
from codemie_iac.plan_apply.bulk_create import check_credentials
from codemie_iac.plan_apply.credentials import EnvCredentialResolver
from codemie_iac.plan_apply.single_apply import _credential_findings
from codemie_iac.specs.integration import IntegrationSpec
from codemie_sdk.models.integration import IntegrationType

from .helpers import TARGET, _ctx, _doc


def _webhook(entries):
    spec = IntegrationSpec.model_validate(
        {
            "project_name": TARGET,
            "alias": "hook",
            "credential_type": "Webhook",
            "credential_values": entries,
            "setting_type": IntegrationType.PROJECT,
        }
    )
    return _doc(DocumentKind.INTEGRATION, "hook", spec)


PLAIN_AND_RESOURCE = [
    {"key": "resource_type", "value": "assistant"},
    {"key": "resource_id", "resource": {"kind": "assistant", "name": "a"}},
]


def test_plain_and_resource_entries_demand_no_env_variable():
    doc = _webhook(PLAIN_AND_RESOURCE)
    assert EnvCredentialResolver({}).collect_refs(doc.spec) == []
    check_credentials([doc], _ctx(env={}))


def test_pointer_entry_still_demands_its_env_variable():
    doc = _webhook([*PLAIN_AND_RESOURCE, {"key": "token", "ref": "env:HOOK_TOKEN"}])
    refs = EnvCredentialResolver({}).collect_refs(doc.spec)
    assert [r.root for r in refs] == ["env:HOOK_TOKEN"]


def test_credential_findings_skip_plain_and_resource_entries():
    doc = _webhook(PLAIN_AND_RESOURCE)
    assert _credential_findings(doc, EnvCredentialResolver({})) == []
