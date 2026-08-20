from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from model_factory.mf0.evaluation_service import (
    _compare,
    _bootstrap_comparison,
    _blind_view,
    _compute_candidate_metrics,
    parse_and_bind_response,
)


def _item(quote: str, *, kind: str = "decision") -> dict:
    return {
        "atom_kind": kind,
        "title": "决定",
        "observation": "人物作出决定",
        "interpretation": "",
        "applicability": "",
        "limitations": "",
        "model_quote": quote,
        "paragraph_id_hint": "p1",
        "subject_mentions": [{"name": "甲", "role": "actor"}],
        "observation_confidence": "confirmed",
        "interpretation_confidence": "inferred",
    }


def _wrapper(candidate: object) -> str:
    content = json.dumps(candidate, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return json.dumps(
        {"choices": [{"message": {"content": content}}]},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def test_strict_parser_binds_unicode_codepoints_and_keeps_invalid_raw_quote_diagnostics() -> None:
    input_payload = {
        "work_id": "work-1",
        "chunk_id": "chunk-1",
        "paragraphs": [
            {"paragraph_id": "p1", "start_cp": 10, "end_cp": 18, "text": "甲😀作决定。"}
        ],
    }
    valid = parse_and_bind_response(
        _wrapper({"schema": "book-atom-candidate/v1", "items": [_item("😀作决定")]}),
        input_payload,
    )
    assert valid["schema_valid"] is True
    assert valid["items"][0]["binding"] == {
        "state": "resolved",
        "paragraph_id": "p1",
        "start_cp": 11,
        "end_cp": 15,
    }

    invalid = parse_and_bind_response(
        _wrapper({"schema": "wrong", "items": [_item("不存在的引文")]}), input_payload
    )
    assert invalid["schema_valid"] is False
    assert invalid["items"] == []
    assert invalid["raw_quote_bindings"] == [
        {"state": "not_found", "paragraph_id": None, "start_cp": None, "end_cp": None}
    ]


def test_raw_metrics_count_duplicate_prediction_as_fp_and_empty_invalid_sample_as_empty() -> None:
    inputs = {
        "chunk-1": {
            "work_id": "work-1",
            "chunk_id": "chunk-1",
            "paragraphs": [
                {"paragraph_id": "p1", "start_cp": 0, "end_cp": 6, "text": "甲作决定。"}
            ],
        },
        "chunk-2": {
            "work_id": "work-1",
            "chunk_id": "chunk-2",
            "paragraphs": [
                {"paragraph_id": "p2", "start_cp": 10, "end_cp": 16, "text": "乙保持沉默。"}
            ],
        },
    }
    target = _item("甲作决定")
    gold = {
        "chunk-1": {
            "target": {"items": [target]},
            "bindings": [
                {
                    "paragraph_id": "p1",
                    "char_start": 0,
                    "char_end": 4,
                }
            ],
            "importance": [{"importance": "critical"}],
        },
        "chunk-2": {"target": {"items": []}, "bindings": [], "importance": []},
    }
    outputs = {
        "chunk-1": _wrapper({"schema": "book-atom-candidate/v1", "items": [target, target]}),
        "chunk-2": _wrapper({"schema": "wrong", "items": []}),
    }
    metrics, _parsed = _compute_candidate_metrics(
        candidate_id="fixture", outputs=outputs, inputs=inputs, gold=gold
    )
    work = metrics["per_work"]["work-1"]
    assert (work["tp"], work["fp"], work["fn"]) == (1, 1, 0)
    assert work["raw_work_macro_atom_f1"] == 2 / 3
    assert work["schema_valid_rate"] == 0.5
    assert work["critical_atom_recall"] == 1.0


def test_post_validation_metrics_drop_unresolved_and_duplicate_predictions() -> None:
    inputs = {
        "chunk-1": {
            "work_id": "work-1",
            "chunk_id": "chunk-1",
            "paragraphs": [
                {"paragraph_id": "p1", "start_cp": 0, "end_cp": 6, "text": "甲作决定。"}
            ],
        }
    }
    target = _item("甲作决定")
    gold = {
        "chunk-1": {
            "target": {"items": [target]},
            "bindings": [{"paragraph_id": "p1", "char_start": 0, "char_end": 4}],
            "importance": [{"importance": "critical"}],
        }
    }
    outputs = {
        "chunk-1": _wrapper(
            {
                "schema": "book-atom-candidate/v1",
                "items": [target, target, _item("原文不存在")],
            }
        )
    }

    raw, _ = _compute_candidate_metrics(
        candidate_id="fixture", outputs=outputs, inputs=inputs, gold=gold
    )
    filtered, _ = _compute_candidate_metrics(
        candidate_id="fixture",
        outputs=outputs,
        inputs=inputs,
        gold=gold,
        view="post_validation",
    )

    assert raw["per_work"]["work-1"]["fp"] == 2
    filtered_work = filtered["per_work"]["work-1"]
    assert (filtered_work["tp"], filtered_work["fp"], filtered_work["fn"]) == (1, 0, 0)
    assert filtered_work["post_filter_dropped"] == 2
    assert filtered_work["post_filter_drop_rate"] == pytest.approx(2 / 3)


def test_work_bootstrap_is_reproducible_and_preserves_not_applicable() -> None:
    baseline = {
        "per_work": {
            "a": {"metric": 0.2},
            "b": {"metric": 0.4},
        }
    }
    challenger = {
        "per_work": {
            "a": {"metric": 0.4},
            "b": {"metric": 0.8},
        }
    }
    first = _bootstrap_comparison(baseline, challenger, "metric", seed=20260811, replicates=100)
    second = _bootstrap_comparison(baseline, challenger, "metric", seed=20260811, replicates=100)
    assert first == second
    assert first["difference"] == pytest.approx(0.3)
    assert first["ci_low"] == 0.2
    assert first["ci_high"] == 0.4

    unavailable = _bootstrap_comparison(
        {"per_work": {"a": {"metric": None}}},
        {"per_work": {"a": {"metric": None}}},
        "metric",
        seed=20260811,
        replicates=100,
    )
    assert unavailable["applicable"] is False
    assert unavailable["ci_low"] is None


@pytest.mark.parametrize(
    ("value", "operator", "threshold", "expected"),
    [
        (0.0, ">", 0.0, False),
        (0.0000001, ">", 0.0, True),
        (-0.01, ">=", -0.01, True),
        (-0.0100001, ">=", -0.01, False),
        (0.005, "<=", 0.005, True),
        (0.0050001, "<=", 0.005, False),
        (100, ">=", 100, True),
        (99, ">=", 100, False),
        (None, ">", 0.0, False),
    ],
)
def test_preregistered_gate_comparisons_obey_exact_boundaries(
    value: float | int | None, operator: str, threshold: float | int, expected: bool
) -> None:
    assert _compare(value, operator, threshold) is expected


def test_blind_view_scrubs_candidate_self_identification_without_exposing_raw_fields() -> None:
    view = _blind_view(
        {
            "schema_valid": True,
            "error_code": None,
            "raw_content": "secret raw model response",
            "raw_quote_bindings": [],
            "items": [
                {
                    "title": "Qwen3-8B generated this candidate",
                    "observation": (
                        "From Qwen/Qwen2.5-7B-Instruct at "
                        "a09a35458c702b33eeacc393d103063234e8bc28"
                    ),
                    "binding": {"state": "resolved", "paragraph_id": "p1"},
                }
            ],
        }
    )

    assert set(view) == {"items"}
    encoded = json.dumps(view, ensure_ascii=False).lower()
    assert "qwen3-8b" not in encoded
    assert "qwen/qwen2.5-7b-instruct" not in encoded
    assert "a09a35458c702b33eeacc393d103063234e8bc28" not in encoded
    assert "raw model response" not in encoded


def test_evaluation_migration_guards_decision_ownership_and_state_machine() -> None:
    """The persistent layer must retain the API's study ownership/state invariants."""

    migration_path = (
        Path(__file__).resolve().parents[1]
        / "model_factory"
        / "core"
        / "migrations"
        / "0007_mf0_model_selection_evaluation.sql"
    )
    migration = migration_path.read_text(encoding="utf-8").replace(
        "challenge_slot INTEGER NOT NULL DEFAULT 1 UNIQUE CHECK(challenge_slot = 1),",
        "challenge_slot INTEGER NOT NULL DEFAULT 1 CHECK(challenge_slot = 1),",
    )
    connection = sqlite3.connect(":memory:")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(
        "CREATE TABLE mf0_base_inference_pair (id TEXT PRIMARY KEY);\n" + migration
    )
    connection.executemany(
        "INSERT INTO mf0_base_inference_pair(id) VALUES (?)", [("pair-a",), ("pair-b",)]
    )

    def insert_study(study_id: str, pair_id: str) -> None:
        connection.execute(
            """
            INSERT INTO mf0_model_selection_study(
                id, pair_id, state, gate_policy_sha256, randomization_seed,
                primary_count, control_count, score_receipt_relpath,
                score_receipt_sha256, score_root_sha256
            ) VALUES (?, ?, 'reviewing', ?, 1, 100, 10, ?, ?, ?)
            """,
            (study_id, pair_id, "a" * 64, f"{study_id}/score.json", "b" * 64, "c" * 64),
        )

    insert_study("study-a", "pair-a")
    insert_study("study-b", "pair-b")
    connection.executemany(
        """
        INSERT INTO mf0_model_selection_blind_item(
            id, study_id, ordinal, work_id, chunk_id, is_control, a_candidate_id, b_candidate_id
        ) VALUES (?, ?, 0, 'work', ?, 0, 'qwen25-7b-instruct', 'qwen3-8b-nonthinking')
        """,
        [("item-a", "study-a", "chunk-a"), ("item-b", "study-b", "chunk-b")],
    )
    connection.execute(
        """
        INSERT INTO mf0_model_selection_blind_decision(
            id, study_id, blind_item_id, revision, choices_json, reviewer_ref
        ) VALUES ('decision-a', 'study-a', 'item-a', 1, '{}', 'reviewer')
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="blind_decision_item_mismatch"):
        connection.execute(
            """
            INSERT INTO mf0_model_selection_blind_decision(
                id, study_id, blind_item_id, revision, choices_json, reviewer_ref
            ) VALUES ('decision-b', 'study-a', 'item-b', 1, '{}', 'reviewer')
            """
        )

    connection.execute(
        """
        UPDATE mf0_model_selection_study
        SET state = 'finalizing', reviewer_ref = 'reviewer', freeze_started_at = 'now'
        WHERE id = 'study-b'
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="blind_item_frozen"):
        connection.execute(
            """
            INSERT INTO mf0_model_selection_blind_item(
                id, study_id, ordinal, work_id, chunk_id, is_control, a_candidate_id, b_candidate_id
            ) VALUES ('item-b-late', 'study-b', 1, 'work', 'chunk-b-late', 0,
                      'qwen25-7b-instruct', 'qwen3-8b-nonthinking')
            """
        )

    finalized = (
        "state = 'finalized', reviewer_ref = 'reviewer', freeze_started_at = 'now', "
        "blind_receipt_relpath = 'blind.json', blind_receipt_sha256 = 'd', "
        "report_relpath = 'report.json', report_sha256 = 'e', report_root_sha256 = 'f', "
        "selected_candidate_id = 'qwen25-7b-instruct', qwen3_replaces_baseline = 0, "
        "finalized_at = 'now'"
    )
    with pytest.raises(sqlite3.IntegrityError, match="study_state_transition"):
        connection.execute(f"UPDATE mf0_model_selection_study SET {finalized} WHERE id = 'study-a'")

    connection.execute(
        """
        UPDATE mf0_model_selection_study
        SET state = 'finalizing', reviewer_ref = 'reviewer', freeze_started_at = 'now'
        WHERE id = 'study-a'
        """
    )
    with pytest.raises(sqlite3.IntegrityError, match="study_state_transition"):
        connection.execute(
            """
            UPDATE mf0_model_selection_study
            SET state = 'reviewing', reviewer_ref = NULL, freeze_started_at = NULL
            WHERE id = 'study-a'
            """
        )
    connection.execute(f"UPDATE mf0_model_selection_study SET {finalized} WHERE id = 'study-a'")
    connection.close()
