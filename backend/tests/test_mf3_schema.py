from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import pytest

from model_factory.core.database import migrate
from model_factory.partitions.service import (
    create_partition_plan,
    freeze_partition_plan,
    set_partition_assignments,
)
from model_factory.projects.service import create_project
from model_factory.sources.models import ParserOptions
from model_factory.sources.persistence import SourceImportPersistence
from model_factory.teachers.service import TeacherService


MIGRATIONS = Path(__file__).parents[1] / "model_factory" / "core" / "migrations"
SHA = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64
PRICING = (
    '{"currency":"USD","input_cost_micros_per_million":1000000,'
    '"output_cost_micros_per_million":2000000}'
)


def _connection(*, through: str | None = None) -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    if through is None:
        migrate(connection, MIGRATIONS)
    else:
        connection.execute(
            """
            CREATE TABLE schema_migration(
                version TEXT PRIMARY KEY, sha256 TEXT NOT NULL, applied_at TEXT NOT NULL
            )
            """
        )
        for migration in sorted(MIGRATIONS.glob("*.sql")):
            if migration.stem > through:
                break
            connection.executescript(migration.read_text(encoding="utf-8"))
    return connection


def _identity(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def _source_fixture(tmp_path: Path, partition: str = "train") -> dict[str, object]:
    connection = _connection()
    project = create_project(connection, "MF-3 schema")
    source = SourceImportPersistence(connection, tmp_path)
    book = tmp_path / f"{partition}.txt"
    book.write_text("第一章\n唯一原句。", encoding="utf-8")
    imported = source.preflight(
        project_id=project["id"],
        request_key=f"source-{partition}",
        file_path=book,
        options=ParserOptions(chunk_min_chars=1, chunk_max_chars=200),
    )
    committed = source.commit(imported["id"], imported["revision"])
    document = connection.execute(
        "SELECT * FROM mf_source_document WHERE id = ?",
        (committed["committed_document_id"],),
    ).fetchone()
    chunk = connection.execute(
        "SELECT * FROM mf_source_chunk WHERE document_id = ? ORDER BY ordinal LIMIT 1",
        (document["id"],),
    ).fetchone()
    plan = create_partition_plan(connection, project["id"])
    plan = set_partition_assignments(
        connection,
        plan_id=plan["id"],
        expected_revision=plan["revision"],
        assignments=[{"work_id": document["work_id"], "partition": partition}],
    )
    plan = freeze_partition_plan(
        connection,
        workspace_root=tmp_path,
        plan_id=plan["id"],
        expected_revision=plan["revision"],
    )
    return {
        "connection": connection,
        "project": project,
        "document": document,
        "chunk": chunk,
        "plan": plan,
    }


def _append_source(
    connection: sqlite3.Connection, tmp_path: Path, project_id: str, suffix: str
) -> tuple[sqlite3.Row, sqlite3.Row]:
    source = SourceImportPersistence(connection, tmp_path)
    book = tmp_path / f"extra-{suffix}.txt"
    book.write_text(f"第一章 {suffix}\n额外原句。", encoding="utf-8")
    imported = source.preflight(
        project_id=project_id,
        request_key=f"extra-source-{suffix}",
        file_path=book,
        options=ParserOptions(chunk_min_chars=1, chunk_max_chars=200),
    )
    committed = source.commit(imported["id"], imported["revision"])
    document = connection.execute(
        "SELECT * FROM mf_source_document WHERE id = ?",
        (committed["committed_document_id"],),
    ).fetchone()
    chunk = connection.execute(
        "SELECT * FROM mf_source_chunk WHERE document_id = ? ORDER BY ordinal LIMIT 1",
        (document["id"],),
    ).fetchone()
    assert document is not None and chunk is not None
    return document, chunk


def _provider_and_teacher(
    connection: sqlite3.Connection,
    *,
    suffix: str,
    family: str,
    model: str,
) -> tuple[str, str]:
    provider = f"provider-{suffix}"
    snapshot = f"snapshot-{suffix}"
    teacher = f"teacher-{suffix}"
    connection.execute(
        """
        INSERT INTO mf_provider_profile(
            id, name, kind, deployment, base_url, credential_ref,
            config_json, config_sha256, enabled, revision
        ) VALUES (?, ?, 'openai_compatible', 'remote', 'https://teacher.example/v1',
                  ?, '{}', ?, 1, 1)
        """,
        (provider, provider, f"wincred:{provider}/api-key", SHA),
    )
    connection.execute(
        """
        INSERT INTO mf_provider_model_snapshot(
            id, provider_profile_id, provider_revision, resolved_base_url,
            models_json, models_sha256, raw_asset_relpath, raw_sha256,
            raw_byte_count, discovered_at
        ) VALUES (?, ?, 1, 'https://teacher.example/v1', ?, ?, ?, ?, 2, '2026-08-12T00:00:00Z')
        """,
        (snapshot, provider, f'["{model}"]', SHA_B, f"receipts/{snapshot}.json", SHA_C),
    )
    connection.execute(
        """
        INSERT INTO mf_teacher_profile(
            id, provider_profile_id, model_snapshot_id, requested_model,
            resolved_model, model_revision, model_family, params_json,
            params_sha256, probe_receipt_sha256
        ) VALUES (?, ?, ?, ?, ?, 'revision-1', ?, '{}', ?, ?)
        """,
        (teacher, provider, snapshot, model, model, family, SHA, SHA_B),
    )
    return provider, teacher


def _batch(connection: sqlite3.Connection, fixture: dict[str, object]) -> str:
    project = fixture["project"]
    plan = fixture["plan"]
    assert isinstance(project, dict) and isinstance(plan, dict)
    connection.execute(
        """
        INSERT INTO mf_distillation_batch(
            id, project_id, partition_plan_id, purpose, dataset_scope_sha256,
            prompt_bundle_sha256, schema_sha256, policy_sha256,
            validator_bundle_sha256, max_calls, max_input_tokens,
            max_output_tokens, max_cost_micros, budget_currency, pricing_json,
            pricing_snapshot_sha256, max_attempts_per_cell
        ) VALUES (
            'batch', ?, ?, 'train_candidate', ?, ?, ?, ?, ?, 2, 200, 100,
            1000, 'USD', ?, ?, 2
        )
        """,
        (project["id"], plan["id"], SHA, SHA, SHA, SHA, SHA, PRICING, SHA),
    )
    return "batch"


def _freeze_batch(
    connection: sqlite3.Connection,
    fixture: dict[str, object],
    *,
    optional_generator: bool = False,
) -> dict[str, str]:
    _, teacher_a = _provider_and_teacher(connection, suffix="a", family="qwen", model="qwen-max")
    _, teacher_b = _provider_and_teacher(
        connection, suffix="b", family="deepseek", model="deepseek-chat"
    )
    batch = _batch(connection, fixture)
    roles = {
        "candidate_generator": teacher_a,
        "quote_verifier": teacher_b,
        "classification_reviewer": teacher_b,
        "final_judge": teacher_b,
    }
    for ordinal, (role, teacher) in enumerate(roles.items(), 1):
        connection.execute(
            """
            INSERT INTO mf_teacher_role_binding(
                id, batch_id, teacher_profile_id, role, prompt_id,
                prompt_sha256, ordinal, required
            ) VALUES (?, ?, ?, ?, ?, ?, 1, 1)
            """,
            (f"role-{role}", batch, teacher, role, f"prompt-{ordinal}", SHA),
        )
    if optional_generator:
        connection.execute(
            "INSERT INTO mf_teacher_role_binding("
            "id,batch_id,teacher_profile_id,role,prompt_id,prompt_sha256,ordinal,required) "
            "VALUES ('role-difficult_sample_generator',?,'teacher-a',"
            "'difficult_sample_generator','prompt-optional',?,1,0)",
            (batch, SHA),
        )
    connection.execute(
        """
        UPDATE mf_distillation_batch
        SET state='frozen', revision=2, updated_at='frozen' WHERE id=?
        """,
        (batch,),
    )
    connection.execute(
        """
        UPDATE mf_distillation_batch
        SET state='running', revision=3, updated_at='running' WHERE id=?
        """,
        (batch,),
    )
    return {role: f"role-{role}" for role in roles}


def _attempt(
    connection: sqlite3.Connection,
    fixture: dict[str, object],
    *,
    attempt_id: str,
    role: str,
    teacher: str,
    attempt_no: int = 1,
    retry_of: str | None = None,
    review_unit_id: str | None = None,
) -> None:
    chunk = fixture["chunk"]
    document = fixture["document"]
    assert isinstance(chunk, sqlite3.Row) and isinstance(document, sqlite3.Row)
    connection.execute(
        """
        INSERT INTO mf_distillation_attempt(
            id, batch_id, role_binding_id, teacher_profile_id, chunk_id,
            attempt_no, retry_of_attempt_id, review_unit_id, request_id, state,
            request_asset_relpath, request_sha256, request_byte_count,
            resolved_model, model_revision, source_sha256, chunk_plan_sha256,
            prompt_sha256, schema_sha256, params_sha256
        ) VALUES (?, 'batch', ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?, 2,
                  ?, 'revision-1', ?, ?, ?, ?, ?)
        """,
        (
            attempt_id,
            f"role-{role}",
            teacher,
            chunk["id"],
            attempt_no,
            retry_of,
            review_unit_id,
            f"request-{attempt_id}",
            f"requests/{attempt_id}.json",
            SHA,
            "qwen-max" if teacher == "teacher-a" else "deepseek-chat",
            document["canonical_sha256"],
            SHA,
            SHA,
            SHA,
            SHA,
        ),
    )


def test_migration_rebuild_preserves_existing_atom_graph_and_adds_teacher_origin() -> None:
    connection = _connection(through="0011_mf1b_atom_candidate")
    connection.execute(
        """
        INSERT INTO mf_project(id,name,root_relpath,mode,language)
        VALUES ('p','P','p','book_atom_extraction','zh-CN')
        """
    )
    connection.execute(
        "INSERT INTO mf_source_work(id,project_id,title,identity_key) VALUES ('w','p','W',?)",
        (_identity("w"),),
    )
    connection.execute(
        """
        INSERT INTO mf_source_alias(
            id,project_id,work_id,display_name,raw_asset_relpath,raw_sha256
        ) VALUES ('alias','p','w','w.txt','assets/w.txt',?)
        """,
        (SHA,),
    )
    connection.execute(
        """
        INSERT INTO mf_source_document(
            id,project_id,work_id,alias_id,title,source_format,raw_asset_relpath,
            raw_sha256,canonical_asset_relpath,canonical_sha256,leakage_fingerprint,
            canonical_codepoints,encoding,parser_name,parser_version,metadata_json
        ) VALUES ('doc','p','w','alias','W','txt','assets/w.txt',?,
                  'assets/w.txt',?,?,10,'utf-8','fixture','1','{}')
        """,
        (SHA, SHA_B, SHA_C),
    )
    connection.execute(
        """
        INSERT INTO mf_source_node(
            id,document_id,kind,ordinal,title,char_start,char_end,body_start,body_end,
            confidence,source_slice_sha256,locator_json
        ) VALUES ('node','doc','chapter',1,'C',0,10,0,10,'confirmed',?,'{}')
        """,
        (SHA,),
    )
    connection.execute(
        """
        INSERT INTO mf_source_paragraph(
            id,node_id,document_id,ordinal,char_start,char_end,content_sha256,locator_json
        ) VALUES ('para','node','doc',1,0,10,?,'{}')
        """,
        (SHA,),
    )
    connection.execute(
        """
        INSERT INTO mf_source_chunk_plan(id,algorithm,min_chars,max_chars)
        VALUES ('cp','fixed',1,100)
        """
    )
    connection.execute(
        """
        INSERT INTO mf_source_chunk(
            id,document_id,node_id,chunk_plan_id,ordinal,char_start,char_end,
            content_sha256,source_slice_sha256
        ) VALUES ('chunk','doc','node','cp',1,0,10,?,?)
        """,
        (SHA, SHA),
    )
    connection.execute(
        """
        INSERT INTO mf_atom_attempt(
            id,project_id,document_id,chunk_id,origin,raw_asset_relpath,
            raw_sha256,raw_byte_count,state
        ) VALUES ('atom','p','doc','chunk','manual','raw/atom.json',?,2,'raw')
        """,
        (SHA,),
    )
    connection.execute(
        """
        INSERT INTO mf_atom_candidate(
            id,attempt_id,project_id,document_id,chunk_id,root_id,revision_no,
            ordinal,payload_asset_relpath,payload_sha256,payload_byte_count,binding_status
        ) VALUES (
            'candidate','atom','p','doc','chunk','candidate',1,1,
            'payload/c.json',?,2,'exact_unique'
        )
        """,
        (SHA,),
    )
    connection.executescript(
        (MIGRATIONS / "0012_mf3_teacher_distillation.sql").read_text(encoding="utf-8")
    )

    atom = connection.execute("SELECT origin FROM mf_atom_attempt WHERE id='atom'").fetchone()
    candidate = connection.execute(
        "SELECT attempt_id FROM mf_atom_candidate WHERE id='candidate'"
    ).fetchone()
    assert atom[0] == "manual"
    assert candidate[0] == "atom"
    connection.execute(
        """
        INSERT INTO mf_atom_attempt(
            id,project_id,document_id,chunk_id,origin,model_ref,raw_asset_relpath,
            raw_sha256,raw_byte_count,state
        ) VALUES (
            'teacher-atom','p','doc','chunk','teacher_batch','teacher',
            'raw/t.json',?,2,'raw'
        )
        """,
        (SHA,),
    )
    assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_snapshot_freezes_provider_revision_base_url_and_model_membership() -> None:
    connection = _connection()
    _provider_and_teacher(connection, suffix="a", family="qwen", model="qwen-max")
    connection.commit()
    snapshot = connection.execute(
        "SELECT * FROM mf_provider_model_snapshot WHERE id='snapshot-a'"
    ).fetchone()
    assert snapshot["provider_revision"] == 1
    assert snapshot["resolved_base_url"] == "https://teacher.example/v1"
    assert snapshot["models_json"] == '["qwen-max"]'
    with pytest.raises(sqlite3.IntegrityError, match="mf_teacher_profile_owner_mismatch"):
        connection.execute(
            """
            INSERT INTO mf_teacher_profile(
                id,provider_profile_id,model_snapshot_id,requested_model,resolved_model,
                model_revision,model_family,params_json,params_sha256
            ) VALUES ('bad','provider-a','snapshot-a','missing','missing','r','qwen','{}',?)
            """,
            (SHA,),
        )
    connection.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="mf_provider_model_snapshot_immutable"):
        connection.execute(
            """
            UPDATE mf_provider_model_snapshot
            SET resolved_base_url='https://changed.example/v1' WHERE id='snapshot-a'
            """
        )


def test_batch_is_train_validation_only_and_chunk_must_match_frozen_work_partition(
    tmp_path: Path,
) -> None:
    fixture = _source_fixture(tmp_path, "train")
    connection = fixture["connection"]
    assert isinstance(connection, sqlite3.Connection)
    _freeze_batch(connection, fixture)
    connection.commit()
    _attempt(
        connection,
        fixture,
        attempt_id="attempt-1",
        role="candidate_generator",
        teacher="teacher-a",
    )
    connection.commit()
    alien_document, alien_chunk = _append_source(
        connection, tmp_path, fixture["project"]["id"], "alien"
    )
    alien_fixture = {**fixture, "document": alien_document, "chunk": alien_chunk}
    with pytest.raises(
        sqlite3.IntegrityError, match="mf_distillation_attempt_owner_or_retry_invalid"
    ):
        _attempt(
            connection,
            alien_fixture,
            attempt_id="alien-attempt",
            role="candidate_generator",
            teacher="teacher-a",
        )
    connection.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "UPDATE mf_distillation_batch SET purpose='test_gold_authoring' WHERE id='batch'"
        )


def test_attempt_retry_is_append_only_and_requires_terminal_predecessor(tmp_path: Path) -> None:
    fixture = _source_fixture(tmp_path)
    connection = fixture["connection"]
    assert isinstance(connection, sqlite3.Connection)
    _freeze_batch(connection, fixture)
    _attempt(
        connection,
        fixture,
        attempt_id="attempt-1",
        role="candidate_generator",
        teacher="teacher-a",
    )
    connection.commit()
    with pytest.raises(
        sqlite3.IntegrityError, match="mf_distillation_attempt_owner_or_retry_invalid"
    ):
        _attempt(
            connection,
            fixture,
            attempt_id="attempt-2-early",
            role="candidate_generator",
            teacher="teacher-a",
            attempt_no=2,
            retry_of="attempt-1",
        )
    connection.rollback()
    connection.execute(
        """
        UPDATE mf_distillation_attempt
        SET state='cancelled',revision=2,finished_at='done' WHERE id='attempt-1'
        """
    )
    _attempt(
        connection,
        fixture,
        attempt_id="attempt-2",
        role="candidate_generator",
        teacher="teacher-a",
        attempt_no=2,
        retry_of="attempt-1",
    )
    connection.execute(
        """
        UPDATE mf_distillation_attempt
        SET state='cancelled',revision=2,finished_at='done' WHERE id='attempt-2'
        """
    )
    connection.commit()
    with pytest.raises(
        sqlite3.IntegrityError, match="mf_distillation_attempt_owner_or_retry_invalid"
    ):
        _attempt(
            connection,
            fixture,
            attempt_id="attempt-3",
            role="candidate_generator",
            teacher="teacher-a",
            attempt_no=3,
            retry_of="attempt-2",
        )
    connection.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="mf_distillation_attempt_no_delete"):
        connection.execute("DELETE FROM mf_distillation_attempt WHERE id='attempt-1'")
    assert connection.execute("SELECT count(*) FROM mf_distillation_attempt").fetchone()[0] == 2


def test_budget_reservation_is_hard_limited_and_receipts_are_append_only(tmp_path: Path) -> None:
    fixture = _source_fixture(tmp_path)
    connection = fixture["connection"]
    assert isinstance(connection, sqlite3.Connection)
    _freeze_batch(connection, fixture)
    _attempt(
        connection,
        fixture,
        attempt_id="attempt-1",
        role="candidate_generator",
        teacher="teacher-a",
    )
    _attempt(
        connection,
        fixture,
        attempt_id="attempt-2",
        role="quote_verifier",
        teacher="teacher-b",
    )
    for attempt in ("attempt-1", "attempt-2"):
        connection.execute(
            "UPDATE mf_distillation_attempt SET state='reserved',revision=2 WHERE id=?",
            (attempt,),
        )
    connection.execute(
        """
        INSERT INTO mf_distillation_budget_event(
            id,batch_id,attempt_id,event,calls,input_tokens,output_tokens,
            cost_micros,currency,pricing_snapshot_sha256
        ) VALUES ('reserve-1','batch','attempt-1','reserve',1,120,60,600,'USD',?)
        """,
        (SHA,),
    )
    connection.commit()
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='running',revision=3 WHERE id='attempt-1'"
    )
    with pytest.raises(sqlite3.IntegrityError, match="mf_distillation_attempt_transition_invalid"):
        connection.execute(
            "UPDATE mf_distillation_attempt SET state='running',revision=3 WHERE id='attempt-2'"
        )
    connection.rollback()
    with pytest.raises(
        sqlite3.IntegrityError,
        match="mf_distillation_budget_event_owner_or_limit_invalid",
    ):
        connection.execute(
            """
            INSERT INTO mf_distillation_budget_event(
                id,batch_id,attempt_id,event,calls,input_tokens,output_tokens,
                cost_micros,currency,pricing_snapshot_sha256
            ) VALUES ('reserve-2','batch','attempt-2','reserve',1,100,50,500,'USD',?)
            """,
            (SHA,),
        )
    connection.rollback()
    assert (
        connection.execute(
            "SELECT pricing_json FROM mf_distillation_batch WHERE id='batch'"
        ).fetchone()[0]
        == PRICING
    )
    with pytest.raises(sqlite3.IntegrityError, match="mf_distillation_budget_event_immutable"):
        connection.execute(
            "UPDATE mf_distillation_budget_event SET cost_micros=0 WHERE id='reserve-1'"
        )


def test_succeeded_attempt_requires_canonical_atom_link_and_settle_receipt(
    tmp_path: Path,
) -> None:
    fixture = _source_fixture(tmp_path)
    connection = fixture["connection"]
    assert isinstance(connection, sqlite3.Connection)
    _freeze_batch(connection, fixture)
    _attempt(
        connection,
        fixture,
        attempt_id="attempt-1",
        role="candidate_generator",
        teacher="teacher-a",
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='reserved',revision=2 WHERE id='attempt-1'"
    )
    connection.execute(
        """
        INSERT INTO mf_distillation_budget_event(
            id,batch_id,attempt_id,event,calls,input_tokens,output_tokens,
            cost_micros,currency,pricing_snapshot_sha256
        ) VALUES ('reserve-1','batch','attempt-1','reserve',1,120,60,600,'USD',?)
        """,
        (SHA,),
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='running',revision=3 WHERE id='attempt-1'"
    )
    connection.execute(
        """
        UPDATE mf_distillation_attempt
        SET raw_asset_relpath='raw/a.json',raw_sha256=?,raw_byte_count=2,
            parsed_asset_relpath='parsed/a.json',parsed_sha256=?,parsed_byte_count=2,
            filtered_asset_relpath='filtered/a.json',filtered_sha256=?,filtered_byte_count=2,
            parse_status='passed',validation_status='passed',revision=4
        WHERE id='attempt-1'
        """,
        (SHA, SHA, SHA),
    )
    document = fixture["document"]
    chunk = fixture["chunk"]
    assert isinstance(document, sqlite3.Row) and isinstance(chunk, sqlite3.Row)
    connection.execute(
        """
        INSERT INTO mf_atom_attempt(
            id,project_id,document_id,chunk_id,origin,model_ref,
            raw_asset_relpath,raw_sha256,raw_byte_count,
            parsed_asset_relpath,parsed_sha256,parsed_byte_count,state
        ) VALUES ('atom-1',?,?,?,'teacher_batch','qwen-max',
                  'raw/a.json',?,2,'parsed/a.json',?,2,'bound')
        """,
        (fixture["project"]["id"], document["id"], chunk["id"], SHA, SHA),
    )
    connection.commit()
    with pytest.raises(
        sqlite3.IntegrityError, match="mf_distillation_attempt_success_without_atom_link"
    ):
        connection.execute(
            """
            UPDATE mf_distillation_attempt
            SET state='succeeded',revision=5,finished_at='done'
            WHERE id='attempt-1'
            """
        )
    connection.rollback()

    # Recreate the pending canonical link after the deliberately failed transaction.
    connection.execute(
        """
        INSERT INTO mf_distillation_attempt_atom_attempt(
            distillation_attempt_id,atom_attempt_id
        ) VALUES ('attempt-1','atom-1')
        """
    )
    connection.execute(
        """
        UPDATE mf_distillation_attempt
        SET state='succeeded',revision=5,finished_at='done'
        WHERE id='attempt-1'
        """
    )
    connection.execute(
        """
        INSERT INTO mf_distillation_budget_event(
            id,batch_id,attempt_id,event,calls,input_tokens,output_tokens,
            cost_micros,currency,pricing_snapshot_sha256
        ) VALUES ('settle-1','batch','attempt-1','settle',1,100,40,400,'USD',?)
        """,
        (SHA,),
    )
    connection.commit()
    assert (
        connection.execute(
            "SELECT atom_attempt_id FROM mf_distillation_attempt_atom_attempt"
        ).fetchone()[0]
        == "atom-1"
    )
    assert (
        connection.execute(
            "SELECT calls FROM mf_distillation_budget_event WHERE event='settle'"
        ).fetchone()[0]
        == 1
    )


def test_teacher_sidecars_cannot_write_human_decision_or_cross_owner_receipts(
    tmp_path: Path,
) -> None:
    fixture = _source_fixture(tmp_path)
    connection = fixture["connection"]
    assert isinstance(connection, sqlite3.Connection)
    _freeze_batch(connection, fixture)
    with pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            """
            INSERT INTO mf_atom_decision(
                id,candidate_id,decision,authority_kind,local_reviewer_ref,
                expected_review_revision
            ) VALUES ('teacher-decision','missing','accepted','teacher','',1)
            """
        )
    connection.rollback()
    assert (
        connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='mf_atom_decision'"
        )
        .fetchone()[0]
        .count("human_local")
        == 1
    )


def test_reviewer_success_requires_role_receipt_instead_of_atom_link(tmp_path: Path) -> None:
    fixture = _source_fixture(tmp_path)
    connection = fixture["connection"]
    assert isinstance(connection, sqlite3.Connection)
    _freeze_batch(connection, fixture)
    _attempt(
        connection,
        fixture,
        attempt_id="generator-attempt",
        role="candidate_generator",
        teacher="teacher-a",
    )
    chunk = fixture["chunk"]
    document = fixture["document"]
    project = fixture["project"]
    assert isinstance(chunk, sqlite3.Row) and isinstance(document, sqlite3.Row)
    assert isinstance(project, dict)
    connection.execute(
        """
        INSERT INTO mf_atom_attempt(
            id,project_id,document_id,chunk_id,origin,model_ref,
            raw_asset_relpath,raw_sha256,raw_byte_count,
            parsed_asset_relpath,parsed_sha256,parsed_byte_count,state
        ) VALUES ('generator-atom',?,?,?,'teacher_batch','qwen-max',
                  'raw/g.json',?,2,'parsed/g.json',?,2,'bound')
        """,
        (project["id"], document["id"], chunk["id"], SHA, SHA),
    )
    connection.execute(
        """
        INSERT INTO mf_atom_candidate(
            id,attempt_id,project_id,document_id,chunk_id,root_id,revision_no,
            ordinal,payload_asset_relpath,payload_sha256,payload_byte_count,binding_status
        ) VALUES ('candidate','generator-atom',?,?,?,'root',1,0,'payload.json',?,2,'exact_unique')
        """,
        (project["id"], document["id"], chunk["id"], SHA),
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='reserved',revision=2 "
        "WHERE id='generator-attempt'"
    )
    connection.execute(
        """
        INSERT INTO mf_distillation_budget_event(
            id,batch_id,attempt_id,event,calls,input_tokens,output_tokens,
            cost_micros,currency,pricing_snapshot_sha256
        ) VALUES ('generator-reserve','batch','generator-attempt','reserve',1,10,10,10,'USD',?)
        """,
        (SHA,),
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='running',revision=3 WHERE id='generator-attempt'"
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET filtered_asset_relpath='parsed/g.json',"
        "filtered_sha256=?,filtered_byte_count=2,revision=4 WHERE id='generator-attempt'",
        (SHA,),
    )
    connection.execute(
        """
        INSERT INTO mf_distillation_attempt_atom_attempt(distillation_attempt_id,atom_attempt_id)
        VALUES ('generator-attempt','generator-atom')
        """
    )
    connection.execute(
        "INSERT INTO mf_cross_review_unit(id,batch_id,target_candidate_id,policy_sha256) "
        "VALUES ('unit','batch','candidate',?)",
        (SHA,),
    )
    _attempt(
        connection,
        fixture,
        attempt_id="review-attempt",
        role="quote_verifier",
        teacher="teacher-b",
        review_unit_id="unit",
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='reserved',revision=2 WHERE id='review-attempt'"
    )
    connection.execute(
        """
        INSERT INTO mf_distillation_budget_event(
            id,batch_id,attempt_id,event,calls,input_tokens,output_tokens,
            cost_micros,currency,pricing_snapshot_sha256
        ) VALUES ('review-reserve','batch','review-attempt','reserve',1,10,10,10,'USD',?)
        """,
        (SHA,),
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='running',revision=3 WHERE id='review-attempt'"
    )
    connection.execute(
        """
        UPDATE mf_distillation_attempt
        SET raw_asset_relpath='raw/r.json',raw_sha256=?,raw_byte_count=2,
            parsed_asset_relpath='parsed/r.json',parsed_sha256=?,parsed_byte_count=2,
            filtered_asset_relpath='filtered/r.json',filtered_sha256=?,filtered_byte_count=2,
            parse_status='passed',validation_status='passed',revision=4
        WHERE id='review-attempt'
        """,
        (SHA, SHA, SHA),
    )
    connection.commit()
    with pytest.raises(
        sqlite3.IntegrityError, match="mf_distillation_attempt_success_without_role_receipt"
    ):
        connection.execute(
            "UPDATE mf_distillation_attempt SET state='succeeded',revision=5,finished_at='done' "
            "WHERE id='review-attempt'"
        )
    connection.rollback()

    connection.execute(
        "UPDATE mf_cross_review_unit SET state='deterministic_checked',revision=2 WHERE id='unit'"
    )
    connection.execute(
        "UPDATE mf_cross_review_unit SET state='awaiting_quote_review',revision=3 WHERE id='unit'"
    )
    connection.execute(
        """
        INSERT INTO mf_cross_review_receipt(
            id,unit_id,reviewer_attempt_id,role,verdict,dimensions_json,
            rationale_asset_relpath,rationale_sha256,rationale_byte_count
        ) VALUES ('receipt','unit','review-attempt','quote_verifier','agree','{}',
                  'review/r.json',?,2)
        """,
        (SHA,),
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='succeeded',revision=5,finished_at='done' "
        "WHERE id='review-attempt'"
    )
    connection.commit()
    assert (
        connection.execute(
            "SELECT count(*) FROM mf_distillation_attempt_atom_attempt "
            "WHERE distillation_attempt_id='review-attempt'"
        ).fetchone()[0]
        == 0
    )


def test_freeze_materializes_batch_chunk_worklist(tmp_path: Path) -> None:
    fixture = _source_fixture(tmp_path)
    connection = fixture["connection"]
    assert isinstance(connection, sqlite3.Connection)
    _freeze_batch(connection, fixture)
    chunk = fixture["chunk"]
    assert isinstance(chunk, sqlite3.Row)
    rows = connection.execute(
        "SELECT chunk_id,generator_role_binding_id FROM mf_distillation_batch_chunk"
    ).fetchall()
    assert [(row["chunk_id"], row["generator_role_binding_id"]) for row in rows] == [
        (chunk["id"], "role-candidate_generator")
    ]


def test_optional_generator_cannot_bypass_frozen_worklist_by_direct_sql(tmp_path: Path) -> None:
    fixture = _source_fixture(tmp_path)
    connection = fixture["connection"]
    assert isinstance(connection, sqlite3.Connection)
    roles = _freeze_batch(connection, fixture, optional_generator=True)
    assert roles["candidate_generator"] == "role-candidate_generator"
    with pytest.raises(
        sqlite3.IntegrityError, match="mf_distillation_attempt_owner_or_retry_invalid"
    ):
        _attempt(
            connection,
            fixture,
            attempt_id="optional-generator-bypass",
            role="difficult_sample_generator",
            teacher="teacher-a",
        )


def test_reconcile_waits_for_outcome_unknown_and_marks_exhausted_cell_errors(
    tmp_path: Path,
) -> None:
    fixture = _source_fixture(tmp_path)
    connection = fixture["connection"]
    assert isinstance(connection, sqlite3.Connection)
    _freeze_batch(connection, fixture)
    _attempt(
        connection,
        fixture,
        attempt_id="attempt-1",
        role="candidate_generator",
        teacher="teacher-a",
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='reserved',revision=2 WHERE id='attempt-1'"
    )
    connection.execute(
        """
        INSERT INTO mf_distillation_budget_event(
            id,batch_id,attempt_id,event,calls,input_tokens,output_tokens,
            cost_micros,currency,pricing_snapshot_sha256
        ) VALUES ('reserve-x','batch','attempt-1','reserve',1,1,1,1,'USD',?)
        """,
        (SHA,),
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='running',revision=3 WHERE id='attempt-1'"
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='outcome_unknown',revision=4,finished_at='done' "
        "WHERE id='attempt-1'"
    )
    connection.commit()
    service = TeacherService(connection, tmp_path, credentials=None)  # type: ignore[arg-type]
    service.get_batch = lambda batch_id: dict(  # type: ignore[method-assign]
        connection.execute("SELECT * FROM mf_distillation_batch WHERE id=?", (batch_id,)).fetchone()
    )
    service.reconcile_batch("batch")
    assert (
        connection.execute("SELECT state FROM mf_distillation_batch WHERE id='batch'").fetchone()[0]
        == "running"
    )

    service.get_attempt = lambda attempt_id: dict(  # type: ignore[method-assign]
        connection.execute(
            "SELECT * FROM mf_distillation_attempt WHERE id=?", (attempt_id,)
        ).fetchone()
    )
    resolved = service.resolve_attempt_outcome(
        "attempt-1", decision="confirmed_failed", reason="外部核对确认未完成"
    )
    assert resolved["state"] == "failed"
    assert resolved["error_code"] == "outcome_confirmed_failed"
    _attempt(
        connection,
        fixture,
        attempt_id="attempt-2",
        role="candidate_generator",
        teacher="teacher-a",
        attempt_no=2,
        retry_of="attempt-1",
    )
    connection.execute(
        "UPDATE mf_distillation_attempt SET state='cancelled',revision=2,finished_at='done' "
        "WHERE id='attempt-2'"
    )
    connection.commit()
    service.reconcile_batch("batch")
    assert (
        connection.execute("SELECT state FROM mf_distillation_batch WHERE id='batch'").fetchone()[0]
        == "completed_with_errors"
    )
