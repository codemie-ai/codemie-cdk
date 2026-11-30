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
from pydantic import ValidationError

from codemie_sdk.models.assistant import (
    AssistantCreateRequest,
    Integration,
    MCPServerConfig,
    MCPServerDetails,
    PromptVariable,
    ToolDetails,
    ToolKitDetails,
)
from codemie_sdk.models.integration import CredentialTypes

from codemie_iac.credentials import CredentialRef
from codemie_iac.specs.assistant import (
    AssistantSpec,
    MCPServerConfigSpec,
    MCPServerDetailsSpec,
)


def test_roundtrip_assistant_with_mcp_server():
    spec = AssistantSpec(
        name="jira-assistant",
        description="Assistant that helps with Jira",
        system_prompt="You are a helpful Jira assistant.",
        project="proj1",
        llm_model_type="gpt-4o",
        mcp_servers=[
            MCPServerDetailsSpec(
                name="jira-mcp",
                description=None,
                enabled=True,
                config=MCPServerConfigSpec(
                    auth_token=CredentialRef.from_entity("jira_prod", "api_token")
                ),
                mcp_connect_auth_token="jira_prod",
            )
        ],
    )
    dumped = spec.model_dump()
    assert AssistantSpec.model_validate(dumped) == spec


def test_rejects_literal_auth_token():
    with pytest.raises(ValidationError):
        MCPServerConfigSpec(auth_token="plaintext-secret")


def test_assistant_spec_from_entity_narrows_integration_references():
    jira_integration = Integration(
        project_name="my-project",
        alias="jira-prod",
        credential_type=CredentialTypes.JIRA,
        credential_values=[],
    )
    request = AssistantCreateRequest(
        name="release-notes-writer",
        description="Writes release notes from merged PRs",
        system_prompt="You write concise, user-facing release notes.",
        project="my-project",
        llm_model_type="gpt-4o",
        toolkits=[
            ToolKitDetails(
                toolkit="jira",
                tools=[ToolDetails(name="jira_search", settings=jira_integration)],
                settings=jira_integration,
            )
        ],
        mcp_servers=[
            MCPServerDetails(
                name="jira-mcp",
                description=None,
                enabled=True,
                config=MCPServerConfig(command="npx", auth_token="a-real-secret"),
                mcp_connect_auth_token=jira_integration,
            )
        ],
    )

    spec = AssistantSpec.from_entity(request)

    assert spec.toolkits[0].settings == "jira-prod"
    assert spec.toolkits[0].tools[0].settings == "jira-prod"
    assert spec.mcp_servers[0].mcp_connect_auth_token == "jira-prod"
    assert spec.mcp_servers[0].config.auth_token == CredentialRef.from_entity(
        "release-notes-writer_jira-mcp", "auth_token"
    )
    # round-trips cleanly once narrowed
    assert AssistantSpec.model_validate(spec.model_dump()) == spec


def test_assistant_spec_from_entity_passes_env_values_through_unchanged():
    request = AssistantCreateRequest(
        name="a",
        description="d",
        system_prompt="p",
        project="proj",
        llm_model_type="gpt-4o",
        mcp_servers=[
            MCPServerDetails(
                name="server",
                description=None,
                enabled=True,
                config=MCPServerConfig(
                    command="npx", env={"DEBUG": "true", "TOKEN": "env:MY_REF"}
                ),
            )
        ],
    )

    spec = AssistantSpec.from_entity(request)

    assert spec.mcp_servers[0].config.env["DEBUG"] == "true"
    assert spec.mcp_servers[0].config.env["TOKEN"] == CredentialRef("env:MY_REF")


def test_mcp_server_config_narrows_url_and_args_when_reference_shaped():
    """Regression: `url`/`args` had no narrowing at all (unlike `env`/
    `headers`), so a reference placed in either of them stayed a plain
    string instead of round-tripping as a CredentialRef like it does
    everywhere else this convention applies."""
    config = MCPServerConfigSpec(
        url="env:MCP_URL_REF", args=["--flag", "env:MCP_ARG_REF"]
    )
    assert config.url == CredentialRef("env:MCP_URL_REF")
    assert config.args[0] == "--flag"
    assert config.args[1] == CredentialRef("env:MCP_ARG_REF")


def test_mcp_server_config_leaves_non_reference_url_and_args_as_plain_text():
    """Documents the limit of that narrowing: it is a whole-value match
    only. A secret embedded inside a larger string (e.g. a CLI flag) is not
    detected and is kept as plain text -- this is the explicitly documented
    trade-off (module docstring / README), not a silent gap."""
    config = MCPServerConfigSpec(
        url="https://example.com?token=not-a-reference",
        args=["--token=also-not-a-reference"],
    )
    assert config.url == "https://example.com?token=not-a-reference"
    assert config.args == ["--token=also-not-a-reference"]


def test_mcp_server_details_narrows_arguments_and_mcp_connect_url():
    details = MCPServerDetailsSpec(
        name="m",
        enabled=True,
        arguments="env:MCP_ARGUMENTS_REF",
        mcp_connect_url="env:MCP_CONNECT_URL_REF",
    )
    assert details.arguments == CredentialRef("env:MCP_ARGUMENTS_REF")
    assert details.mcp_connect_url == CredentialRef("env:MCP_CONNECT_URL_REF")


def test_assistant_rejects_unknown_field():
    with pytest.raises(ValidationError, match="extra"):
        AssistantSpec(
            name="jira-assistant",
            description="Assistant that helps with Jira",
            system_prompt="You are a helpful Jira assistant.",
            project="proj1",
            llm_model_type="gpt-4o",
            not_a_real_field="oops",
        )


# --- fields added for the export round trip -------------------------------------


def test_mcp_config_audience_and_auth_config_round_trip_with_secrets_as_refs():
    config = MCPServerConfig(
        url="https://mcp/x",
        audience="api://mcp",
        auth_config={"client_id": "cid", "client_secret": "s3cret-value"},
    )
    spec = MCPServerConfigSpec.from_entity(
        config, assistant_name="a", server_name="srv"
    )
    assert spec.audience == "api://mcp"
    assert spec.auth_config["client_id"] == "cid"
    assert CredentialRef(spec.auth_config["client_secret"])  # an env: reference
    assert "s3cret-value" not in spec.model_dump_json()


def test_mcp_config_literal_secret_in_auth_config_is_rejected_without_echo():
    with pytest.raises(ValidationError) as err:
        MCPServerConfigSpec(auth_config={"client_secret": "s3cret-value"})
    assert "client_secret" in str(err.value)
    assert "s3cret-value" not in str(err.value)


def test_mcp_config_env_reference_in_auth_config_is_accepted():
    spec = MCPServerConfigSpec(auth_config={"client_secret": "env:SRV_SECRET"})
    assert spec.auth_config == {"client_secret": "env:SRV_SECRET"}


def test_toolkit_and_tool_auto_credentials_lookup_are_carried():
    request = AssistantCreateRequest(
        name="a",
        description="d",
        system_prompt="p",
        project="proj",
        llm_model_type="gpt",
        toolkits=[
            ToolKitDetails(
                toolkit="Jira",
                auto_credentials_lookup=False,
                tools=[ToolDetails(name="t", auto_credentials_lookup=False)],
            )
        ],
        interactive_enabled=True,
        enable_image_generation=True,
        file_attachment_enabled=True,
    )
    spec = AssistantSpec.from_entity(request)
    assert spec.toolkits[0].auto_credentials_lookup is False
    assert spec.toolkits[0].tools[0].auto_credentials_lookup is False
    assert (
        spec.interactive_enabled,
        spec.enable_image_generation,
        spec.file_attachment_enabled,
    ) == (True, True, True)


def test_hedging_config_is_carried():
    from codemie_sdk.models.assistant import HedgingConfig, HedgingToolDetails

    hedging = HedgingConfig(tool=HedgingToolDetails(name="fast"), timeout_ms=300)
    request = AssistantCreateRequest(
        name="a",
        description="d",
        system_prompt="p",
        project="proj",
        llm_model_type="gpt",
        hedging_config=hedging,
    )
    assert AssistantSpec.from_entity(request).hedging_config == hedging


_OAUTH2 = {
    "authorization_url": "https://idp.example/authorize",
    "token_url": "https://idp.example/token",
    "client_id": "cid",
    "client_type": "confidential",
    "scopes": ["read"],
    "token_delivery": {"method": "header", "name": "Authorization"},
}
_SAML = {
    "sso_url": "https://idp.example/sso",
    "entity_id": "sp",
    "idp_entity_id": "idp",
    "idp_x509cert": "MIIC-public-certificate",
    "saml_credential_attribute": "mail",
    "saml_session_ttl": 3600,
    "token_delivery": {"method": "header", "name": "Authorization"},
}


@pytest.mark.parametrize("auth_config", [_OAUTH2, _SAML], ids=["oauth2", "saml"])
def test_full_backend_auth_config_shapes_are_accepted_and_export_unchanged(auth_config):
    # token_url, token_delivery and saml_credential_attribute hold no secret.
    assert MCPServerConfigSpec(auth_config=auth_config).auth_config == auth_config
    spec = MCPServerConfigSpec.from_entity(
        MCPServerConfig(url="https://mcp/x", auth_config=auth_config),
        assistant_name="a",
        server_name="srv",
    )
    assert spec.auth_config == auth_config


def test_client_secret_in_a_full_oauth2_config_is_still_narrowed():
    config = {**_OAUTH2, "client_secret": "s3cret-value"}
    spec = MCPServerConfigSpec.from_entity(
        MCPServerConfig(url="https://mcp/x", auth_config=config),
        assistant_name="a",
        server_name="srv",
    )
    assert CredentialRef(spec.auth_config["client_secret"])
    assert spec.auth_config["token_url"] == _OAUTH2["token_url"]
    with pytest.raises(ValidationError):
        MCPServerConfigSpec(auth_config=config)


def test_assistant_flags_stay_unset_when_the_document_omits_them():
    spec = AssistantSpec(
        name="a",
        description="d",
        system_prompt="p",
        project="proj",
        llm_model_type="gpt",
    )
    assert spec.interactive_enabled is None and spec.enable_image_generation is None


def test_skill_ids_are_unset_by_default_and_validate():
    base = {
        "name": "a",
        "description": "d",
        "system_prompt": "p",
        "llm_model_type": "gpt",
    }
    assert AssistantSpec.model_validate(base).skill_ids is None
    assert AssistantSpec.model_validate({**base, "skill_ids": []}).skill_ids == []
    spec = AssistantSpec.model_validate({**base, "skill_ids": ["s1", "s2"]})
    assert spec.skill_ids == ["s1", "s2"]


def test_skill_ids_round_trip_through_from_entity():
    class _Request(AssistantCreateRequest):
        skill_ids: list[str] = []
        interactive_enabled: bool = False

    request = _Request(
        name="a",
        description="d",
        system_prompt="p",
        project="proj",
        llm_model_type="gpt",
        skill_ids=["s1"],
    )
    assert AssistantSpec.from_entity(request).skill_ids == ["s1"]


def _assistant_kwargs(**extra):
    return {
        "name": "bot",
        "description": "d",
        "system_prompt": "p",
        "project": "proj",
        "llm_model_type": "gpt-4o",
        **extra,
    }


def _sensitive_request(name, key, value):
    return AssistantCreateRequest(
        **_assistant_kwargs(
            name=name,
            prompt_variables=[
                PromptVariable(
                    key=key, default_value=value, is_sensitive=True, description="x"
                )
            ],
        )
    )


def test_sensitive_variable_yields_same_ref_for_secret_and_mask():
    real = AssistantSpec.from_entity(_sensitive_request("Bot", "api_key", "s3cret-val"))
    masked = AssistantSpec.from_entity(_sensitive_request("Bot", "api_key", "********"))
    assert real.prompt_variables[0].default_value == "env:BOT_PROMPT_API_KEY"
    assert real.prompt_variables[0].is_sensitive is True
    assert real.model_dump() == masked.model_dump()
    assert "s3cret-val" not in str(real.model_dump())
    assert "********" not in str(masked.model_dump())


def test_sensitive_variable_refs_differ_per_assistant_and_key():
    a = AssistantSpec.from_entity(_sensitive_request("Bot", "k1", "x"))
    b = AssistantSpec.from_entity(_sensitive_request("Bot", "k2", "x"))
    c = AssistantSpec.from_entity(_sensitive_request("Other", "k1", "x"))
    refs = {s.prompt_variables[0].default_value for s in (a, b, c)}
    assert len(refs) == 3


def test_sensitive_variable_collision_raises_without_value():
    AssistantSpec.from_entity(_sensitive_request("my-bot", "k", "s3cret-val"))
    with pytest.raises(ValueError) as exc:
        AssistantSpec.from_entity(_sensitive_request("my_bot", "k", "other-secret"))
    assert "other-secret" not in str(exc.value)


def test_non_sensitive_variable_round_trips_without_flag():
    request = AssistantCreateRequest(
        **_assistant_kwargs(
            prompt_variables=[PromptVariable(key="k", default_value="plain")]
        )
    )
    spec = AssistantSpec.from_entity(request)
    dumped = spec.model_dump()
    assert dumped["prompt_variables"] == [
        {"key": "k", "description": None, "default_value": "plain"}
    ]
    assert AssistantSpec.model_validate(dumped) == spec


def test_sensitive_document_round_trips():
    spec = AssistantSpec(
        **_assistant_kwargs(
            prompt_variables=[
                {"key": "k", "default_value": "env:FOO_BAR", "is_sensitive": True}
            ]
        )
    )
    dumped = spec.model_dump()
    assert dumped["prompt_variables"][0]["is_sensitive"] is True
    assert AssistantSpec.model_validate(dumped) == spec


@pytest.mark.parametrize("value", ["s3cret", ""])
def test_sensitive_literal_is_rejected_without_echo(value):
    with pytest.raises(ValidationError) as exc:
        AssistantSpec(
            **_assistant_kwargs(
                prompt_variables=[
                    {"key": "tok", "default_value": value, "is_sensitive": True}
                ]
            )
        )
    text = str(exc.value)
    assert "bot" in text and "tok" in text and "must be an env: reference" in text
    if value:
        assert value not in text


def test_sensitive_mask_is_rejected_with_reference_hint():
    with pytest.raises(ValidationError, match="use an env: reference"):
        AssistantSpec(
            **_assistant_kwargs(
                prompt_variables=[
                    {"key": "tok", "default_value": "********", "is_sensitive": True}
                ]
            )
        )


def test_non_sensitive_variable_accepts_mask_text():
    spec = AssistantSpec(
        **_assistant_kwargs(
            prompt_variables=[{"key": "k", "default_value": "********"}]
        )
    )
    assert spec.prompt_variables[0].default_value == "********"


def test_from_entity_copies_disabled_context_tools():
    request = AssistantCreateRequest(
        **_assistant_kwargs(disabled_context_tools=["search_kb"])
    )
    spec = AssistantSpec.from_entity(request)
    assert spec.disabled_context_tools == ["search_kb"]
    assert AssistantSpec.model_validate(spec.model_dump()) == spec


def test_disabled_context_tools_defaults_to_none():
    assert AssistantSpec(**_assistant_kwargs()).disabled_context_tools is None
