"""Guards the SDK symbols the IaC package relies on for credential handling."""

from codemie_sdk import RESOURCE_KEYS, SECRET_KEYS, ResourceRef, is_secret_key
from codemie_sdk.models.integration import CredentialTypes


def test_resource_keys_cover_webhook_scheduler_and_ms_teams():
    assert {
        CredentialTypes.WEBHOOK,
        CredentialTypes.SCHEDULER,
        CredentialTypes.MS_TEAMS,
    } <= set(RESOURCE_KEYS)


def test_secret_helpers_are_exported():
    assert SECRET_KEYS
    assert callable(is_secret_key)
    assert ResourceRef is not None
