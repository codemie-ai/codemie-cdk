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

"""Recording fake codemie_sdk services for plan/apply tests.

Every fake records each call as a ``Call`` and returns a configurable
response (an ``Exception`` instance response is raised instead).
``FakeClient`` mirrors the service attributes of ``CodeMieClient``.
"""

from types import SimpleNamespace
from typing import Any, NamedTuple

import requests

__all__ = [
    "Call",
    "FakeAssistants",
    "FakeCategories",
    "FakeClient",
    "FakeDatasources",
    "FakeIntegrations",
    "FakeService",
    "FakeSkills",
    "FakeWorkflows",
]


class Call(NamedTuple):
    method: str
    args: tuple
    kwargs: dict


class FakeService:
    """Base fake: records calls; ``responses`` maps method name -> response."""

    DEFAULTS: dict[str, Any] = {}

    def __init__(self, **responses: Any):
        self.calls: list[Call] = []
        self.responses: dict[str, Any] = {**self.DEFAULTS, **responses}

    def _call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(Call(method, args, kwargs))
        response = self.responses.get(method)
        if isinstance(response, Exception):
            raise response
        return response

    def calls_to(self, method: str) -> list[Call]:
        return [c for c in self.calls if c.method == method]


def http_404() -> requests.HTTPError:
    response = requests.Response()
    response.status_code = 404
    return requests.HTTPError("404 Not Found", response=response)


class _ById:
    """``get`` answering from ``responses["by_id"]`` (id -> object or exception)
    when given; an id that is not in it is a 404. Otherwise the canned ``get``."""

    def _get(self, method, entity_id):
        by_id = self.responses.get("by_id")
        if by_id is None:
            return self._call(method, entity_id)
        self.calls.append(Call(method, (entity_id,), {}))
        found = by_id.get(entity_id, http_404())
        if isinstance(found, Exception):
            raise found
        return found


class _Listing:
    """``list`` with the real SDK signature: a wrong keyword is a TypeError, as
    it would be against the SDK. The configured ``items`` come back on page 0,
    then an empty page, like a server with fewer items than one page."""

    def _page(self, page, **kwargs):
        self.calls.append(Call("list", (), {"page": page, **kwargs}))
        return list(self.responses.get("items", [])) if page == 0 else []


class FakeAssistants(_ById, _Listing, FakeService):
    DEFAULTS = {
        "create": SimpleNamespace(message="ok", assistant_id="asst-1"),
        "update": SimpleNamespace(message="ok", validation=None),
        "get": SimpleNamespace(id="asst-1", name="a"),
    }

    def list(
        self,
        minimal_response=True,
        scope="visible_to_user",
        page=0,
        per_page=12,
        filters=None,
        sort_by=None,
        sort_order="desc",
    ):
        return self._page(page, minimal_response=minimal_response, filters=filters)

    def create(self, request):
        return self._call("create", request)

    def update(self, assistant_id, request):
        return self._call("update", assistant_id, request)

    def get(self, assistant_id):
        return self._get("get", assistant_id)


class FakeSkills(_Listing, FakeService):
    DEFAULTS = {
        "create": SimpleNamespace(id="skill-1"),
        "update": SimpleNamespace(id="skill-1"),
        "get": SimpleNamespace(id="skill-1"),
        "list_categories": [SimpleNamespace(value="code_review")],
    }

    def create(self, request):
        return self._call("create", request)

    def update(self, skill_id, request):
        return self._call("update", skill_id, request)

    def get(self, skill_id):
        return self._call("get", skill_id)

    def list(self, page=0, per_page=12, filters=None):
        return SimpleNamespace(skills=self._page(page, filters=filters))

    def list_categories(self):
        return self._call("list_categories")


_UNSET: Any = object()


def _opt(typed_errors: Any) -> dict[str, Any]:
    return {} if typed_errors is _UNSET else {"typed_errors": typed_errors}


class FakeWorkflows(_ById, _Listing, FakeService):
    DEFAULTS = {
        "create_workflow": {"id": "wf-1"},
        "update": {"id": "wf-1"},
        "get": SimpleNamespace(id="wf-1"),
    }

    # Configure with ``FakeWorkflows(create_workflow=WorkflowSaveResult(...))``
    # or an exception instance such as ``ContractValidationError`` to raise it.
    # ``typed_errors`` is recorded in ``Call.kwargs`` only when the caller
    # passed it, so "no kwarg sent" stays distinguishable from ``False``.
    def create_workflow(self, request, typed_errors=_UNSET):
        return self._call("create_workflow", request, **_opt(typed_errors))

    def update(self, workflow_id, request, typed_errors=_UNSET):
        return self._call("update", workflow_id, request, **_opt(typed_errors))

    def get(self, workflow_id):
        return self._get("get", workflow_id)

    def list(
        self, page=0, per_page=10, projects=None, filters=None, filter_by_user=False
    ):
        return self._page(page, projects=projects)


class FakeDatasources(_ById, _Listing, FakeService):
    # The real datasource create/update responses carry no entity id.
    DEFAULTS = {
        "create": {"message": "indexing started"},
        "update": {"message": "ok"},
        "get": SimpleNamespace(id="ds-1"),
        "list": [],
        "create_provider_datasource": {"message": "indexing started"},
        "update_provider_datasource": {"message": "ok"},
    }

    def create(self, request):
        return self._call("create", request)

    def create_provider_datasource(
        self, toolkit_id=None, provider_name=None, request=None
    ):
        return self._call(
            "create_provider_datasource", toolkit_id, provider_name, request
        )

    def update_provider_datasource(self, index_info_id, request):
        return self._call("update_provider_datasource", index_info_id, request)

    def update(self, datasource_id, request, files=None):
        return self._call("update", datasource_id, request, files=files)

    def get(self, datasource_id):
        return self._get("get", datasource_id)

    def list(
        self,
        page=0,
        per_page=10,
        sort_key="update_date",
        sort_order="desc",
        datasource_types=None,
        projects=None,
        owner=None,
        status=None,
        filters=None,
    ):
        return self._page(page, projects=projects)


class FakeIntegrations(FakeService):
    """Like the backend: ``create`` answers with a message only (no id), and
    the created integration is then found by listing."""

    DEFAULTS = {
        "create": SimpleNamespace(message="Specified credentials saved"),
        "update": SimpleNamespace(message="Specified credentials updated"),
        "get": SimpleNamespace(id="int-1"),
    }

    def __init__(self, **responses: Any):
        super().__init__(**responses)
        self._created: list[Any] = []

    def create(self, settings):
        response = self._call("create", settings)
        self._created.append(
            SimpleNamespace(
                id=f"int-{len(self._created) + 1}",
                alias=getattr(settings, "alias", None),
                project_name=getattr(settings, "project_name", None),
                setting_type=getattr(settings, "setting_type", None),
                credential_type=getattr(settings, "credential_type", None),
            )
        )
        return response

    def update(self, setting_id, settings):
        return self._call("update", setting_id, settings)

    def get(self, integration_id, setting_type=None):
        return self._call("get", integration_id, setting_type=setting_type)

    def list_available(self, scope="visible_to_user"):
        self.calls.append(Call("list_available", (), {}))
        return list(self._created)

    def get_by_alias(self, alias, setting_type=None):
        return self._call("get_by_alias", alias, setting_type=setting_type)

    def list(self, setting_type=None, page=0, per_page=10, **kw):
        self.calls.append(Call("list", (), {"setting_type": setting_type}))
        if page != 0:
            return []
        return [i for i in self._created if i.setting_type == setting_type]


class FakeCategories(FakeService):
    DEFAULTS = {
        "get_categories": [],
        "create_category": SimpleNamespace(id="cat-1"),
        "update_category": SimpleNamespace(id="cat-1"),
        "get_category": SimpleNamespace(id="cat-1"),
    }

    def get_categories(self):
        return self._call("get_categories")

    def create_category(self, request):
        return self._call("create_category", request)

    def update_category(self, category_id, request):
        return self._call("update_category", category_id, request)

    def get_category(self, category_id):
        return self._call("get_category", category_id)


class FakeExport:
    """``client.export``: canned documents by ``(kind, id)``; others are 404."""

    def __init__(self, documents=None, error=None):
        self.documents = documents or {}
        self.error = error
        self.calls: list[tuple[str, str]] = []

    def export(self, kind, entity_id):
        self.calls.append((kind, entity_id))
        if self.error:
            raise self.error
        if (kind, entity_id) not in self.documents:
            response = requests.Response()
            response.status_code = 404
            raise requests.HTTPError("404 Not Found", response=response)
        return self.documents[(kind, entity_id)]


class FakeClient:
    """Stand-in for ``CodeMieClient``; pass a fake to override any service."""

    def __init__(self, **services: Any):
        self.assistants = services.get("assistants", FakeAssistants())
        self.skills = services.get("skills", FakeSkills())
        self.workflows = services.get("workflows", FakeWorkflows())
        self.datasources = services.get("datasources", FakeDatasources())
        self.integrations = services.get("integrations", FakeIntegrations())
        self.categories = services.get("categories", FakeCategories())
        self.export = services.get("export", FakeExport())
