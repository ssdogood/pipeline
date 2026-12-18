# tests/unit/stg/lib/test_dpl_table_id_validation.py
"""T-006 B-002: the DPL TABLE ID contract validation (T6-11/T6-13).

The validator's home is extraction_config.validate_dpl_table_ids (the
cross-pipe namespace only the wrapper sees - the same doctrine as
build_plan's duplicate-folder check). Every loud-refusal row has a test
asserting the ValueError and its message naming the offender; the grammar
itself is owned by dpl.common.handoff (ONE rule, one home).

Born pyright-strict (ratchet convention, 2026-11-25); 100% coverage
doctrine applies to the validator function.
"""

from __future__ import annotations

from typing import Any

import pytest

from dpl.stg.lib.extraction_config import validate_dpl_table_ids

PipeTables = list[tuple[str, list[Any]]]


def _entry(
    dpl_id: Any = "acct_opening", name: str = "acct_opening_ext"
) -> dict[str, object]:
    """A minimal table entry carrying the field under test."""
    return {"name": name, "dpl_table_id": dpl_id}


class TestValidWorld:
    def test_valid_ids_pass_silently(self) -> None:
        pipes: PipeTables = [
            ("oracle_to_stg", [_entry("acct_opening"), _entry("fts_transactions")]),
            ("ad_to_stg", [_entry("subd_users")]),
        ]
        assert validate_dpl_table_ids(pipes) is None

    def test_empty_tables_pass(self) -> None:
        assert validate_dpl_table_ids([("smoke_pipe", [])]) is None

    def test_no_pipes_pass(self) -> None:
        assert validate_dpl_table_ids([]) is None

    def test_boundary_grammar_accepted(self) -> None:
        # single letter, digits after the first char, underscores, 64-char cap
        pipes: PipeTables = [
            (
                "p",
                [_entry("a"), _entry("t2"), _entry("a_b" * 21 + "a")],
            )
        ]
        assert validate_dpl_table_ids(pipes) is None


class TestRefusals:
    def test_missing_key_refused_names_pipe_and_table(self) -> None:
        pipes: PipeTables = [("oracle_to_stg", [{"name": "acct_opening_ext"}])]
        with pytest.raises(ValueError, match="dpl_table_id' is REQUIRED"):
            validate_dpl_table_ids(pipes)

    def test_missing_key_message_names_the_position(self) -> None:
        pipes: PipeTables = [("ad_to_stg", [{"connection": "x"}])]
        with pytest.raises(ValueError, match=r"pipe 'ad_to_stg' tables\[0\]"):
            validate_dpl_table_ids(pipes)

    @pytest.mark.parametrize(
        "bad",
        [
            "_lead",  # leading underscore: house reserves it
            "1lead",  # leading digit
            "Upper",  # uppercase
            "has-hyphen",  # hyphen
            "has.dot",  # dot - the load-bearing ban (T6-12)
            "sp ace",  # whitespace
            "trail ",  # trailing space
            "acct\n",  # G1-HEALTH-001 anchor trap
            "x" * 65,  # over the cap
            "",  # empty
            0,  # non-str
            None,  # non-str
            True,  # YAML 'on' quirk (J-044): bare on parses as True
            ["x"],  # non-str
        ],
    )
    def test_malformed_id_refused_naming_the_offender(self, bad: Any) -> None:
        pipes: PipeTables = [("oracle_to_stg", [_entry(bad)])]
        with pytest.raises(ValueError, match="dpl_table_id"):
            validate_dpl_table_ids(pipes)

    def test_non_mapping_entry_refused(self) -> None:
        pipes: PipeTables = [("oracle_to_stg", ["not-a-mapping"])]  # type: ignore[list-item]
        with pytest.raises(ValueError, match="must be a mapping"):
            validate_dpl_table_ids(pipes)

    def test_duplicate_within_pipe_refused_names_both(self) -> None:
        pipes: PipeTables = [
            (
                "oracle_to_stg",
                [
                    _entry("acct_opening", name="t1"),
                    _entry("acct_opening", name="t2"),
                ],
            )
        ]
        with pytest.raises(ValueError, match="declared twice"):
            validate_dpl_table_ids(pipes)

    def test_duplicate_across_pipes_refused_names_both_pipes(self) -> None:
        pipes: PipeTables = [
            ("oracle_to_stg", [_entry("shared_id", name="t1")]),
            ("ad_to_stg", [_entry("shared_id", name="t2")]),
        ]
        with pytest.raises(ValueError, match=r"pipe 'oracle_to_stg'.*pipe 'ad_to_stg'"):
            validate_dpl_table_ids(pipes)

    def test_refusal_is_first_violation_only(self) -> None:
        # the validator raises on the FIRST offender - later bad rows never
        # mask it (fail fast, fail loud, fail with context)
        pipes: PipeTables = [
            ("p", [{"name": "no-id"}, {"name": "also-no-id"}]),
        ]
        with pytest.raises(ValueError, match="tables\\[0\\]"):
            validate_dpl_table_ids(pipes)


class TestChildIdsNamespace:
    """T-010 B-002 (J-083, DD-002/DD-005): child_ids VALUES join the
    SAME single identity namespace - one namespace, one validator."""

    def _entry_with_children(
        self, dpl_id: str, child_ids: Any, name: str = "t1"
    ) -> dict[str, Any]:
        entry = _entry(dpl_id, name=name)
        entry["child_ids"] = child_ids
        return entry

    def test_valid_child_ids_pass_silently(self) -> None:
        pipes: PipeTables = [
            (
                "ad_to_stg",
                [
                    self._entry_with_children(
                        "subd_users", {"subd_users_memberof": "subd_users_memberof"}
                    )
                ],
            ),
            ("oracle_to_stg", [_entry("acct_opening")]),
        ]
        assert validate_dpl_table_ids(pipes) is None

    def test_malformed_child_value_refused_naming_the_offender(self) -> None:
        pipes: PipeTables = [
            (
                "ad_to_stg",
                [self._entry_with_children("subd_users", {"c": "Bad-Value"})],
            )
        ]
        with pytest.raises(ValueError, match="dpl_table_child_id"):
            validate_dpl_table_ids(pipes)

    def test_non_mapping_child_ids_refused(self) -> None:
        pipes: PipeTables = [
            ("ad_to_stg", [self._entry_with_children("subd_users", ["x"])])
        ]
        with pytest.raises(ValueError, match="must be a mapping"):
            validate_dpl_table_ids(pipes)

    def test_child_id_colliding_with_parent_id_refused(self) -> None:
        # ONE namespace: a child value may not repeat ANY id, parent included
        pipes: PipeTables = [
            (
                "ad_to_stg",
                [
                    self._entry_with_children("subd_users", {"c": "subd_users"}),
                    _entry("other", name="t2"),
                ],
            )
        ]
        with pytest.raises(ValueError, match="declared twice"):
            validate_dpl_table_ids(pipes)

    def test_child_id_duplicate_across_pipes_refused(self) -> None:
        pipes: PipeTables = [
            ("ad_to_stg", [self._entry_with_children("a", {"c": "shared_id"})]),
            ("oracle_to_stg", [self._entry_with_children("b", {"d": "shared_id"})]),
        ]
        with pytest.raises(ValueError, match="declared twice"):
            validate_dpl_table_ids(pipes)

    def test_child_id_duplicate_within_one_table_refused(self) -> None:
        pipes: PipeTables = [
            (
                "ad_to_stg",
                [
                    self._entry_with_children(
                        "subd_users",
                        {"c1": "dup", "c2": "dup"},
                    )
                ],
            )
        ]
        with pytest.raises(ValueError, match="declared twice"):
            validate_dpl_table_ids(pipes)
