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
"""The single place that decides what kind an integration credential value is."""

import re
from typing import Any, Literal

from codemie_sdk import RESOURCE_KEYS, is_secret_key
from codemie_sdk.models.integration import CredentialTypes

EntryKind = Literal["plain", "secret", "masked", "resource"]

#: The kinds a resource key can name; the platform's ``resource_type`` options.
RESOURCE_KINDS = frozenset({"assistant", "workflow", "datasource"})


def resource_kind(credential_type: CredentialTypes, resource_type: Any) -> str | None:
    """The kind a resource key names: assistants for MS Teams, else ``resource_type``."""
    if credential_type == CredentialTypes.MS_TEAMS:
        return "assistant"
    if isinstance(resource_type, str) and resource_type in RESOURCE_KINDS:
        return resource_type
    return None


def is_masked(value: Any) -> bool:
    """True for a non-empty string made only of asterisks, of any length."""
    return isinstance(value, str) and value != "" and set(value) == {"*"}


_URL_USERINFO = re.compile(r"://[^/@\s]+@")


def has_url_userinfo(value: Any) -> bool:
    """True for text, or a list of text, holding a URL with ``user[:password]@``."""
    if isinstance(value, list):
        return any(has_url_userinfo(item) for item in value)
    return isinstance(value, str) and _URL_USERINFO.search(value) is not None


def is_hidden(value: Any) -> bool:
    """True for a live value that must never be shown: masked or a URL with userinfo."""
    return is_masked(value) or has_url_userinfo(value)


def classify(credential_type: CredentialTypes, key: str, value: Any) -> EntryKind:
    """Classify one credential entry of an integration.

    ``masked`` wins over everything: the platform hides secrets as asterisks.
    A key in ``RESOURCE_KEYS`` is ``resource``. Secret and unknown keys are
    ``secret``. Everything else is ``plain``.
    """
    if is_masked(value):
        return "masked"
    if key in RESOURCE_KEYS.get(credential_type, frozenset()):
        return "resource"
    if is_secret_key(credential_type, key) or has_url_userinfo(value):
        return "secret"
    return "plain"
