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

"""Name -> platform entity lookup for references between entities.

A reference is first resolved against the bundle (``ReferenceResolver``).
A name that is not in the bundle falls back to a read-only live lookup in the
target project. Anything that resolves nowhere (or ambiguously) is an
``UnresolvedReferenceError``. Platform ids are only returned, never stored.
"""

from collections.abc import Callable, Iterable, Iterator, Mapping
import time
from dataclasses import dataclass
from typing import Any


from ..envelope import Document, DocumentKind
from ..resolver import ReferenceResolutionError, ReferenceResolver
from .errors import PLATFORM_ERRORS, ApplyError, UnresolvedReferenceError

__all__ = [
    "LIVE_FINDERS",
    "NAME_FOR_ID",
    "EntityKey",
    "NameLookup",
    "Reference",
    "name_for_id",
]

EntityKey = tuple[DocumentKind, str]

_PAGE_SIZE = 100
_MAX_PAGES = 50

#: A bundle entity without an id from its create (a datasource, an integration)
#: is looked up by name afterwards, and the platform may list it a moment later
#: (code and provider datasources are indexed in a background task). Poll for
#: about this long before giving up.
_ID_WAIT_ATTEMPTS = 30
_ID_WAIT_SECONDS = 1.0


def _wait(seconds: float) -> None:
    time.sleep(seconds)


@dataclass(frozen=True)
class Reference:
    """A resolved reference.

    ``id`` is the platform id; ``source`` is the bundle ``Document`` or the
    live SDK object it came from.
    """

    id: str
    source: Any


def _pages(fetch: Callable[[int], Any]) -> Iterator[Any]:
    """Every item, paging until an empty page (a short page may just mean the
    server caps ``per_page`` below ours). Raises rather than truncating."""
    for page in range(_MAX_PAGES):
        items = list(fetch(page))
        if not items:
            return
        yield from items
    raise ApplyError(
        "lookup_truncated",
        "lookup",
        "pagination",
        f"live lookup exceeded {_MAX_PAGES} pages; refusing to guess from a "
        "truncated listing",
    )


# The live assistant listing only returns assistants the calling user can see
# (shared in their projects, in projects they administer, or their own), so a
# missing assistant may exist but be invisible to the caller. Say so.
_VISIBILITY_NOTE: dict[DocumentKind, str] = {
    DocumentKind.ASSISTANT: " (or it exists but is not visible to the current user)",
}


def _in_project(item: Any, target: str, attr: str) -> bool:
    return getattr(item, attr, None) == target


def _named(items: Iterable[Any], name: str) -> list[Any]:
    return [i for i in items if getattr(i, "name", None) == name]


def _find_assistants(client: Any, target: str, name: str) -> list[Any]:
    # Not ``minimal_response``: its SDK model (``AssistantBase``) drops the
    # ``project`` the backend sends, so no assistant would match the target.
    items = _pages(
        lambda p: client.assistants.list(
            minimal_response=False,
            page=p,
            per_page=_PAGE_SIZE,
            filters={"project": [target]},
        )
    )
    return [i for i in _named(items, name) if _in_project(i, target, "project")]


def _find_skills(client: Any, target: str, name: str) -> list[Any]:
    # ``search`` is a name-contains match; the exact name is checked below.
    filters = {"project": [target], "search": name}
    items = _pages(
        lambda p: client.skills.list(
            page=p, per_page=_PAGE_SIZE, filters=filters
        ).skills
    )
    return [i for i in _named(items, name) if _in_project(i, target, "project")]


def _find_workflows(client: Any, target: str, name: str) -> list[Any]:
    items = _pages(
        lambda p: client.workflows.list(page=p, per_page=_PAGE_SIZE, projects=[target])
    )
    return [i for i in _named(items, name) if _in_project(i, target, "project")]


def _find_datasources(client: Any, target: str, name: str) -> list[Any]:
    items = _pages(
        lambda p: client.datasources.list(
            page=p, per_page=_PAGE_SIZE, projects=[target]
        )
    )
    return [i for i in _named(items, name) if _in_project(i, target, "project_name")]


def _find_integrations(client: Any, target: str, name: str) -> list[Any]:
    """Integrations of the target project with alias ``name`` that the caller
    can use. The project listing only shows a non-admin the projects they
    administer, so ``list_available`` (project and user scopes, as the caller
    may use them) is the one that finds a shared project integration."""
    return [
        i
        for i in client.integrations.list_available()
        if getattr(i, "alias", None) == name and _in_project(i, target, "project_name")
    ]


def _find_categories(client: Any, target: str, name: str) -> list[Any]:
    return _named(client.categories.get_categories(), name)


#: kind -> finder(client, target, name) -> matching live objects.
LIVE_FINDERS: dict[DocumentKind, Callable[[Any, str, str], list[Any]]] = {
    DocumentKind.ASSISTANT: _find_assistants,
    DocumentKind.SKILL: _find_skills,
    DocumentKind.WORKFLOW: _find_workflows,
    DocumentKind.DATASOURCE: _find_datasources,
    DocumentKind.INTEGRATION: _find_integrations,
    DocumentKind.CATEGORY: _find_categories,
}


def _is_not_found(exc: Exception) -> bool:
    response = getattr(exc, "response", None)
    status = getattr(response, "status_code", None)
    if status is None:
        status = getattr(exc, "status_code", None)
    return isinstance(exc, PLATFORM_ERRORS) and status == 404


#: kind -> getter(client, entity_id) -> the live object, for the kinds an
#: integration entry can name.
_GET_BY_ID: dict[DocumentKind, Callable[[Any, str], Any]] = {
    DocumentKind.ASSISTANT: lambda c, i: c.assistants.get(i),
    DocumentKind.WORKFLOW: lambda c, i: c.workflows.get(i),
    DocumentKind.DATASOURCE: lambda c, i: c.datasources.get(i),
}

#: The kinds ``name_for_id`` can resolve.
NAME_FOR_ID: frozenset[DocumentKind] = frozenset(_GET_BY_ID)


def name_for_id(client: Any, kind: DocumentKind, entity_id: str) -> str | None:
    """The name of the ``kind`` entity with platform id ``entity_id``.

    ``None`` when the platform answers "not found" (HTTP 404). Any other error
    is raised unchanged. ``kind`` must be in ``NAME_FOR_ID``.
    """
    try:
        return str(_GET_BY_ID[kind](client, entity_id).name)
    except PLATFORM_ERRORS as exc:
        if _is_not_found(exc):
            return None
        raise


def _integration_alias(document: Document) -> str | None:
    return document.spec.alias


#: kind -> the name a *bundle* entity is known by on the platform, when that is
#: not its ``meta.name`` (an integration is found by its alias; the create
#: response carries no id, so it is looked up after it was created).
_LIVE_NAMES: dict[DocumentKind, Callable[[Document], str | None]] = {
    DocumentKind.INTEGRATION: _integration_alias,
}


def _live_name(kind: DocumentKind, document: Document | None, name: str) -> str:
    if document is None or kind not in _LIVE_NAMES:
        return name
    return _LIVE_NAMES[kind](document) or name


class NameLookup:
    """Resolves ``(kind, name)`` references to platform ids.

    ``bundle`` is the documents being applied; ``client`` (optional) enables
    the live fallback in the ``target`` project. Without a client only the
    bundle is consulted.
    """

    def __init__(self, bundle: Iterable[Document], target: str, client: Any = None):
        self._resolver = ReferenceResolver(list(bundle))
        self._target = target
        self._client = client
        # Live answers by (kind, name), so preflight, plan and write share one
        # listing per value. Only ``find_live`` and ``require`` read it: a
        # bundle entity looked up after its create must see the platform anew.
        self._live_cache: dict[EntityKey, Any] = {}

    @property
    def target(self) -> str:
        return self._target

    @property
    def client(self) -> Any:
        return self._client

    def in_bundle(self, kind: DocumentKind, name: str) -> Document | None:
        """The bundle document for the reference; None if absent. Raises
        ``UnresolvedReferenceError`` if ambiguous within the bundle."""
        try:
            return self._resolver.resolve(kind.value, name)
        except ReferenceResolutionError as exc:
            if exc.ambiguous:
                raise self._error(kind, name, str(exc)) from exc
            return None

    def _cached_live(self, kind: DocumentKind, name: str) -> Any | None:
        key = (kind, name)
        if key not in self._live_cache:
            self._live_cache[key] = self._live(kind, name)
        return self._live_cache[key]

    def _live(
        self, kind: DocumentKind, name: str, document: Document | None = None
    ) -> Any | None:
        if self._client is None:
            return None
        matches = LIVE_FINDERS[kind](self._client, self._target, name)
        # Alias uniqueness is per setting type: a bundle integration is the
        # one of its own type, not a same-named one of another type.
        if kind is DocumentKind.INTEGRATION and document is not None:
            wanted = document.spec.setting_type
            matches = [
                m for m in matches if getattr(m, "setting_type", wanted) == wanted
            ]
        if len(matches) > 1:
            raise self._error(
                kind,
                name,
                f"ambiguous reference: {len(matches)} {kind.value} entities "
                f"named {name!r} in project {self._target!r}",
            )
        return matches[0] if matches else None

    @staticmethod
    def _error(kind: DocumentKind, name: str, reason: str, referrer: str | None = None):
        suffix = f" (referenced by {referrer})" if referrer else ""
        return UnresolvedReferenceError(
            "unresolved_reference", kind.value, name, reason + suffix
        )

    def find_live(self, kind: DocumentKind, name: str) -> Reference | None:
        """The live entity named ``name`` in the target project, or ``None``
        when there is none (or no client). Raises ``UnresolvedReferenceError``
        if more than one matches."""
        live = self._cached_live(kind, name)
        entity_id = getattr(live, "id", None)
        return Reference(entity_id, live) if entity_id else None

    def id_exists(self, kind: DocumentKind, entity_id: str) -> bool:
        """False only when the platform answers "not found" for ``entity_id``.

        True when there is no client, or the kind has no get-by-id lookup.
        """
        if self._client is None or kind not in NAME_FOR_ID:
            return True
        return name_for_id(self._client, kind, entity_id) is not None

    def require(
        self, kind: DocumentKind, name: str, referrer: str | None = None
    ) -> None:
        """Preflight check: the reference exists in the bundle or live."""
        if self.in_bundle(kind, name) is not None:
            return
        if self._cached_live(kind, name) is None:
            raise self._error(
                kind,
                name,
                f"no {kind.value} named {name!r} in the bundle or in "
                f"project {self._target!r}" + _VISIBILITY_NOTE.get(kind, ""),
                referrer,
            )

    def resolve(
        self,
        kind: DocumentKind,
        name: str,
        created: Mapping[EntityKey, str] | None = None,
    ) -> Reference:
        """Platform id of the reference.

        ``created`` maps bundle entities already created in this run to their
        ids. A bundle entity without a recorded id (e.g. a datasource, whose
        create response carries none) is looked up live by name after create.
        """
        document = self.in_bundle(kind, name)
        known = (created or {}).get((kind, name))
        if known is not None and document is not None:
            return Reference(known, document)
        live_name = _live_name(kind, document, name)
        live = self._live(kind, live_name, document)
        if document is not None:
            # Created in this run, so it exists: wait for the listing to show it.
            for _ in range(_ID_WAIT_ATTEMPTS):
                if getattr(live, "id", None):
                    break
                _wait(_ID_WAIT_SECONDS)
                live = self._live(kind, live_name, document)
        entity_id = getattr(live, "id", None)
        if not entity_id and document is not None:
            raise self._error(
                kind,
                name,
                f"{kind.value} {name!r} was created but is still not listed after "
                f"{_ID_WAIT_ATTEMPTS * _ID_WAIT_SECONDS:.0f}s; apply the documents "
                "that reference it once it is listed (applying the whole bundle "
                "again would create it a second time)",
            )
        if not entity_id:
            raise self._error(kind, name, f"no platform id for {kind.value} {name!r}")
        return Reference(entity_id, live)
