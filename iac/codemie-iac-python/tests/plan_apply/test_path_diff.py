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

from codemie_iac.plan_apply.path_diff import ABSENT, changed_paths


def test_one_changed_leaf():
    doc = {"states": [{"id": "review", "next": "done"}, {"id": "end"}]}
    live = {"states": [{"id": "review", "next": "end"}, {"id": "end"}]}
    assert changed_paths(doc, live) == [("states[review].next", "done", "end")]


def test_several_changes_unchanged_not_listed():
    doc = {"a": 1, "b": {"c": 2, "d": 3}, "e": 4}
    live = {"a": 9, "b": {"c": 2, "d": 8}, "e": 4}
    assert changed_paths(doc, live) == [("a", 1, 9), ("b.d", 3, 8)]


def test_missing_on_platform_is_absent_and_platform_only_not_listed():
    doc = {"a": 1, "b": 2}
    live = {"a": 1, "extra": 5}
    assert changed_paths(doc, live) == [("b", 2, ABSENT)]


def test_states_added_mid_list_later_not_reported():
    doc = {"states": [{"id": "a"}, {"id": "new", "n": 1}, {"id": "b"}]}
    live = {"states": [{"id": "a"}, {"id": "b"}]}
    assert changed_paths(doc, live) == [
        ("states[new]", {"id": "new", "n": 1}, ABSENT),
        ("states order", ["a", "new", "b"], ["a", "b"]),
    ]


def test_states_removed_mid_list():
    doc = {"states": [{"id": "a"}, {"id": "b"}]}
    live = {"states": [{"id": "a"}, {"id": "old"}, {"id": "b"}]}
    assert changed_paths(doc, live) == [
        ("states[old]", ABSENT, {"id": "old"}),
        ("states order", ["a", "b"], ["a", "old", "b"]),
    ]


def test_prepended_and_appended_state_give_different_plans():
    live = {"states": [{"id": "a"}, {"id": "b"}]}
    prepended = {"states": [{"id": "new"}, {"id": "a"}, {"id": "b"}]}
    appended = {"states": [{"id": "a"}, {"id": "b"}, {"id": "new"}]}
    assert changed_paths(prepended, live) != changed_paths(appended, live)
    assert changed_paths(prepended, live)[-1] == (
        "states order",
        ["new", "a", "b"],
        ["a", "b"],
    )


def test_states_as_mapping():
    doc = {"states": {"review": {"next": "done"}, "end": {}}}
    live = {"states": {"review": {"next": "end"}, "end": {}}}
    assert changed_paths(doc, live) == [("states.review.next", "done", "end")]


def test_assistants_list_without_identity_is_one_whole_path():
    doc = {"assistants": [{"name": "a"}, {"name": "b"}]}
    live = {"assistants": [{"name": "a"}]}
    assert changed_paths(doc, live) == [
        ("assistants", [{"name": "a"}, {"name": "b"}], [{"name": "a"}])
    ]
    live = {"assistants": [{"name": "a"}, {"name": "c"}]}
    assert [p for p, _, _ in changed_paths(doc, live)] == ["assistants"]


def test_assistants_as_mapping():
    doc = {"assistants": {"x": {"model": "m1"}, "y": {"model": "m"}}}
    live = {"assistants": {"x": {"model": "m2"}, "y": {"model": "m"}}}
    assert changed_paths(doc, live) == [("assistants.x.model", "m1", "m2")]


def test_reordered_states_never_empty():
    doc = {"states": [{"id": "a"}, {"id": "b"}]}
    live = {"states": [{"id": "b"}, {"id": "a"}]}
    assert changed_paths(doc, live) != []


def test_equal_length_lists_cut_per_item_gives_none():
    assert changed_paths([{"a": 1}], [{"a": 2}]) is None


def test_non_mapping_side_or_identical_gives_none():
    assert changed_paths("raw: [", {"a": 1}) is None
    assert changed_paths("[redacted]", "[redacted]") is None
    assert changed_paths({"a": 1}, {"a": 1}) is None


def test_reorder_plus_other_change_lists_order():
    doc = {"x": 1, "states": [{"id": "a"}, {"id": "b"}]}
    live = {"x": 2, "states": [{"id": "b"}, {"id": "a"}]}
    paths = [p for p, _, _ in changed_paths(doc, live)]
    assert paths == ["x", "states order"]


def test_unhashable_or_duplicate_state_ids_fall_back_to_whole_path():
    doc = {"states": [{"id": ["a"], "n": 1}]}
    live = {"states": [{"id": ["a"], "n": 2}]}
    assert [p for p, _, _ in changed_paths(doc, live)] == ["states"]
    doc = {"states": [{"id": "a", "n": 1}, {"id": "a", "n": 2}]}
    live = {"states": [{"id": "a", "n": 3}]}
    assert [p for p, _, _ in changed_paths(doc, live)] == ["states"]


def test_identity_key_applies_only_at_top_level():
    doc = {"outer": {"states": [{"id": "a", "n": 1}]}}
    live = {"outer": {"states": [{"id": "a", "n": 2}]}}
    assert [p for p, _, _ in changed_paths(doc, live)] == ["outer.states"]


def test_value_the_document_empties_is_listed_with_the_live_value():
    doc = {"a": "", "b": 1}
    live = {"a": "x", "b": 2}
    assert changed_paths(doc, live) == [("a", "", "x"), ("b", 1, 2)]


def test_value_the_document_empties_below_the_top_level_is_listed():
    doc = {
        "states": [
            {"id": "a", "task": "t", "next": {"state_id": "b", "condition": ""}},
            {"id": "b", "task": "x"},
        ]
    }
    live = {
        "states": [
            {"id": "a", "task": "t", "next": {"state_id": "b", "condition": "flag"}},
            {"id": "b", "task": "y"},
        ]
    }
    assert changed_paths(doc, live) == [
        ("states[a].next.condition", "", "flag"),
        ("states[b].task", "x", "y"),
    ]


def test_empty_live_value_is_not_shown_as_missing():
    assert changed_paths({"a": "t", "b": 1}, {"a": "", "b": 2}) == [
        ("a", "t", ""),
        ("b", 1, 2),
    ]


def test_empty_top_level_list_does_not_force_the_fallback():
    doc = {"tools": [], "states": [{"id": "a", "task": "new"}]}
    live = {"tools": [{"name": "x"}], "states": [{"id": "a", "task": "old"}]}
    assert changed_paths(doc, live) == [
        ("tools", [], [{"name": "x"}]),
        ("states[a].task", "new", "old"),
    ]


def test_empty_document_value_with_nothing_on_the_platform_is_not_a_change():
    assert changed_paths({"a": "", "b": []}, {"c": 1}) is None


def test_a_dotted_key_and_its_nested_twin_get_different_labels():
    doc = {"rules.timeout": 1, "rules": {"timeout": 2}}
    live = {"rules.timeout": 9, "rules": {"timeout": 8}}
    assert changed_paths(doc, live) == [
        ('"rules.timeout"', 1, 9),
        ("rules.timeout", 2, 8),
    ]


def test_state_ids_with_path_syntax_or_spaces_are_quoted():
    doc = {
        "states": [{"id": "a b", "n": 1}, {"id": "x]", "n": 1}, {"id": "ok", "n": 1}]
    }
    live = {
        "states": [{"id": "a b", "n": 2}, {"id": "x]", "n": 2}, {"id": "ok", "n": 2}]
    }
    assert [p for p, _, _ in changed_paths(doc, live)] == [
        'states["a b"].n',
        'states["x]"].n',
        "states[ok].n",
    ]


def test_simple_names_keep_the_short_form():
    doc = {"states": [{"id": "review_1", "next": {"state_id": "end-2"}}]}
    live = {"states": [{"id": "review_1", "next": {"state_id": "end-3"}}]}
    assert changed_paths(doc, live) == [
        ("states[review_1].next.state_id", "end-2", "end-3")
    ]
