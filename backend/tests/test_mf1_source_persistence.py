from __future__ import annotations

import json
import sqlite3
import unicodedata
import zipfile
from io import BytesIO
from pathlib import Path

import pytest

from model_factory.core.database import migrate
from model_factory.mf0.selection import prepare_selection_generation
from model_factory.partitions.service import create_partition_plan, set_partition_assignments
from model_factory.provenance import body_leakage_fingerprint, normalize_body_for_leakage
from model_factory.projects.errors import Mf1DataError
from model_factory.projects.service import create_project, list_source_works
from model_factory.sources.persistence import SourceImportPersistence


def _connection() -> sqlite3.Connection:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    migrate(connection, Path(__file__).parents[1] / "model_factory" / "core" / "migrations")
    return connection


def _preflight(
    tmp_path: Path, body: str = "第一章 开始\n正文甲。\n"
) -> tuple[SourceImportPersistence, dict]:
    connection = _connection()
    project = create_project(connection, "来源持久化")
    path = tmp_path / "book.txt"
    path.write_bytes(body.encode("utf-8"))
    service = SourceImportPersistence(connection, tmp_path)
    session = service.preflight(project_id=project["id"], request_key="key-1", file_path=path)
    return service, session


def _epub(chapters: tuple[tuple[str, str], ...]) -> bytes:
    raw = BytesIO()
    with zipfile.ZipFile(raw, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<container><rootfiles><rootfile full-path="OEBPS/book.opf"/></rootfiles></container>',
        )
        manifest = "".join(
            f'<item id="c{index}" href="c{index}.xhtml" media-type="application/xhtml+xml"/>'
            for index in range(1, len(chapters) + 1)
        )
        spine = "".join(f'<itemref idref="c{index}"/>' for index in range(1, len(chapters) + 1))
        archive.writestr(
            "OEBPS/book.opf",
            f"<package><manifest>{manifest}</manifest><spine>{spine}</spine></package>",
        )
        for index, (title, body) in enumerate(chapters, 1):
            archive.writestr(
                f"OEBPS/c{index}.xhtml",
                f"<html><body><h1>{title}</h1><p>{body}</p></body></html>",
            )
    return raw.getvalue()


def _verified_selection_generation(tmp_path: Path) -> tuple[Path, dict, str]:
    source_root = tmp_path / "mf0-inputs"
    source_root.mkdir()
    works = []
    for index in range(5):
        marker = f"第{index + 1}部"
        accent = "咖啡e\u0301。" if index == 0 else ""
        text = "\n".join(
            f"## 第{chapter}章\n"
            + (f"{marker}中文小说人物行动承诺后果。{accent}\n" * 120).rstrip()
            for chapter in range(1, 41)
        )
        relative = f"work-{index + 1}.txt"
        (source_root / relative).write_text(text, encoding="utf-8", newline="")
        works.append(
            {
                "work_id": f"mf0-work-{index + 1}",
                "title": f"保留作品{index + 1}",
                "author": "原作者",
                "path": relative,
                "encoding": "utf-8",
            }
        )
    spec = tmp_path / "mf0-source-set.json"
    spec.write_text(
        json.dumps(
            {
                "schema": "model-factory-mf0-source-set/v1",
                "generation_id": "mf0-verified-fragment",
                "works": works,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    manifest_path = prepare_selection_generation(
        source_root=source_root,
        spec_path=spec,
        output_root=tmp_path / "workspace" / "mf0" / "model-selection" / "generations",
        target_chunks=150,
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    original = (source_root / works[0]["path"]).read_text(encoding="utf-8")
    return manifest_path, manifest, original


def test_preflight_only_writes_import_projection_and_is_idempotent(tmp_path: Path) -> None:
    service, session = _preflight(tmp_path)
    assert service.connection.execute("SELECT count(*) FROM mf_source_document").fetchone()[0] == 0
    assert service.connection.execute("SELECT count(*) FROM mf_source_node").fetchone()[0] == 0
    again = service.preflight(
        project_id=session["project_id"], request_key="key-1", file_path=tmp_path / "book.txt"
    )
    assert again["id"] == session["id"]
    (tmp_path / "book.txt").write_text("不同", encoding="utf-8")
    with pytest.raises(Mf1DataError) as raised:
        service.preflight(
            project_id=session["project_id"], request_key="key-1", file_path=tmp_path / "book.txt"
        )
    assert raised.value.code == "import_request_key_conflict"


def test_preflight_accepts_explicit_supported_format(tmp_path: Path) -> None:
    connection = _connection()
    project = create_project(connection, "显式格式")
    path = tmp_path / "explicit.txt"
    path.write_text("第一章\n正文。", encoding="utf-8")
    service = SourceImportPersistence(connection, tmp_path)

    session = service.preflight(
        project_id=project["id"],
        request_key="explicit-format",
        file_path=path,
        source_format="txt",
    )

    assert session["source_format"] == "txt"


def test_node_review_updates_title_and_confidence_but_rejects_kind(tmp_path: Path) -> None:
    service, session = _preflight(tmp_path)
    original = session["nodes"][0]

    reviewed = service.update_node(
        session["id"],
        original["id"],
        session["revision"],
        title="人工确认标题",
        confidence="uncertain",
    )
    assert reviewed["nodes"][0]["title"] == "人工确认标题"
    assert reviewed["nodes"][0]["confidence"] == "uncertain"
    assert reviewed["nodes"][0]["kind"] == original["kind"]

    with pytest.raises(Mf1DataError) as raised:
        service.update_node(
            reviewed["id"],
            original["id"],
            reviewed["revision"],
            kind="volume" if original["kind"] == "chapter" else "chapter",
        )
    assert raised.value.status_code == 422
    assert raised.value.code == "import_node_kind_immutable"
    unchanged = service.get_session(reviewed["id"])
    assert unchanged["revision"] == reviewed["revision"]
    assert unchanged["nodes"][0]["kind"] == original["kind"]


def test_block_gate_commit_idempotent_restart_and_slice_verification(tmp_path: Path) -> None:
    service, session = _preflight(tmp_path, "")
    with pytest.raises(Mf1DataError) as raised:
        service.commit(session["id"], session["revision"])
    assert raised.value.code == "import_blocking_issue_open"
    issue = session["issues"][0]
    session = service.decide_issue(
        session["id"], issue["id"], session["revision"], "accepted", "已确认"
    )
    committed = service.commit(session["id"], session["revision"])
    assert committed["state"] == "committed"
    assert service.commit(committed["id"], 1) == committed
    restarted = SourceImportPersistence(service.connection, tmp_path)
    tree = restarted.tree(committed["committed_document_id"])
    paragraph_count = service.connection.execute(
        "SELECT count(*) FROM mf_source_paragraph"
    ).fetchone()[0]
    paragraph = None
    if paragraph_count:
        paragraph_id = service.connection.execute(
            "SELECT id FROM mf_source_paragraph"
        ).fetchone()[0]
        paragraph = restarted.paragraph(paragraph_id)
    assert tree["document"]["canonical_asset_relpath"].startswith("source-assets/")
    assert paragraph is None


def test_commit_rolls_back_when_formal_insert_fails(tmp_path: Path) -> None:
    service, session = _preflight(tmp_path)
    service.connection.execute(
        """CREATE TRIGGER fail_mf1_insert BEFORE INSERT ON mf_source_document
           BEGIN SELECT RAISE(ABORT, 'forced'); END"""
    )
    with pytest.raises(Mf1DataError) as raised:
        service.commit(session["id"], session["revision"])
    assert raised.value.code == "import_commit_failed"
    assert service.connection.execute("SELECT count(*) FROM mf_source_work").fetchone()[0] == 0
    assert service.connection.execute("SELECT count(*) FROM mf_source_document").fetchone()[0] == 0


def test_formal_tree_returns_verified_paragraph_quotes(tmp_path: Path) -> None:
    service, session = _preflight(tmp_path, "第一章 开始\n正文甲。\n正文乙。\n")
    committed = service.commit(session["id"], session["revision"])
    tree = service.tree(committed["committed_document_id"])

    assert [item["text"] for item in tree["paragraphs"]] == ["正文甲。", "正文乙。"]
    for item in tree["paragraphs"]:
        assert service.paragraph(item["id"]) == item


@pytest.mark.parametrize(
    ("raw", "expected_encoding", "needle"),
    [
        ("第一章 BOM\n正文😀。\n".encode("utf-8-sig"), "utf-8-sig", "😀"),
        ("第一章 GB\n正文，甲。\n".encode("gb18030"), "gb18030", "，"),
    ],
)
def test_commit_preserves_decoding_and_codepoint_ranges(
    tmp_path: Path, raw: bytes, expected_encoding: str, needle: str
) -> None:
    connection = _connection()
    project = create_project(connection, "编码边界")
    path = tmp_path / "encoded.txt"
    path.write_bytes(raw)
    service = SourceImportPersistence(connection, tmp_path)
    session = service.preflight(
        project_id=project["id"],
        request_key=f"encoding-{expected_encoding}",
        file_path=path,
    )
    assert session["encoding"] == expected_encoding
    committed = service.commit(session["id"], session["revision"])
    restarted = SourceImportPersistence(connection, tmp_path)
    tree = restarted.tree(committed["committed_document_id"])
    paragraph = tree["paragraphs"][0]
    assert needle in paragraph["text"]
    canonical = (
        tmp_path / tree["document"]["canonical_asset_relpath"]
    ).read_text(encoding="utf-8")
    assert canonical[paragraph["char_start"] : paragraph["char_end"]] == paragraph["text"]


def test_epub_entities_duplicate_titles_long_paragraph_and_restart(tmp_path: Path) -> None:
    connection = _connection()
    project = create_project(connection, "EPUB 边界")
    path = tmp_path / "volume.epub"
    body = "甲，乙；丙！丁？" * 500
    path.write_bytes(_epub((("重复标题", "甲&amp;乙 😀。"), ("重复标题", body))))
    service = SourceImportPersistence(connection, tmp_path)
    session = service.preflight(project_id=project["id"], request_key="epub-edge", file_path=path)
    assert session["source_format"] == "epub"
    assert len(session["nodes"]) == 2
    committed = service.commit(session["id"], session["revision"])
    tree = SourceImportPersistence(connection, tmp_path).tree(committed["committed_document_id"])
    assert "甲&乙 😀。" in [paragraph["text"] for paragraph in tree["paragraphs"]]
    assert any(len(paragraph["text"]) > 900 for paragraph in tree["paragraphs"])
    assert connection.execute("SELECT count(*) FROM mf_source_chunk").fetchone()[0] > 1


def test_one_work_can_own_multiple_document_versions(tmp_path: Path) -> None:
    connection = _connection()
    project = create_project(connection, "同作品多卷")
    service = SourceImportPersistence(connection, tmp_path)
    first_path = tmp_path / "volume-1.txt"
    second_path = tmp_path / "volume-2.txt"
    first_path.write_text("第一章 卷一\n正文甲。\n", encoding="utf-8")
    second_path.write_text("第一章 卷二\n正文乙。\n", encoding="utf-8")
    first = service.preflight(
        project_id=project["id"],
        request_key="volume-1",
        file_path=first_path,
        title="同一作品",
        author="作者",
    )
    second = service.preflight(
        project_id=project["id"],
        request_key="volume-2",
        file_path=second_path,
        title="同一作品",
        author="作者",
    )
    first_commit = service.commit(first["id"], first["revision"])
    second_commit = service.commit(second["id"], second["revision"])
    assert first_commit["committed_work_id"] == second_commit["committed_work_id"]
    assert first_commit["committed_document_id"] != second_commit["committed_document_id"]
    assert connection.execute("SELECT count(*) FROM mf_source_document").fetchone()[0] == 2
    works = list_source_works(connection, project["id"])
    assert len(works) == 1
    documents = works[0]["documents"]
    assert len(documents) == 2
    expected_document_ids = [
        row["id"]
        for row in connection.execute(
            """
            SELECT id FROM mf_source_document
            WHERE work_id = ?
            ORDER BY created_at, id
            """,
            (first_commit["committed_work_id"],),
        ).fetchall()
    ]
    assert [document["document_id"] for document in documents] == expected_document_ids
    assert {document["document_id"] for document in documents} == {
        first_commit["committed_document_id"],
        second_commit["committed_document_id"],
    }
    assert all(
        set(document) == {"document_id", "source_format", "canonical_sha256"}
        for document in documents
    )
    for key in ("document_id", "source_format", "canonical_sha256"):
        assert works[0][key] == documents[0][key]


def test_verified_generation_to_renamed_volume_witness_and_partition_gate_survive_restart(
    tmp_path: Path,
) -> None:
    _manifest_path, manifest, original = _verified_selection_generation(tmp_path)
    database_path = tmp_path / "model-factory.sqlite3"
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    migrate(connection, Path(__file__).parents[1] / "model_factory" / "core" / "migrations")
    project = create_project(connection, "禁训片段")
    service = SourceImportPersistence(connection, tmp_path)
    normalized_original = normalize_body_for_leakage(original)
    short_text = normalized_original[500:1523]
    assert len(short_text) == 1023
    short_path = tmp_path / "too-short-fragment.txt"
    short_path.write_text(short_text, encoding="utf-8")
    short_import = service.preflight(
        project_id=project["id"],
        request_key="too-short-fragment",
        file_path=short_path,
        title="阈值以下片段",
        author="匿名整理者",
    )
    short_commit = service.commit(short_import["id"], short_import["revision"])
    assert (
        connection.execute(
            "SELECT 1 FROM mf_source_document_mf0_match WHERE document_id = ?",
            (short_commit["committed_document_id"],),
        ).fetchone()
        is None
    )

    raw_volume = original[777:3777]
    volume_text = "\ufeff" + unicodedata.normalize("NFC", raw_volume).replace("\n", "\r\n  ")
    assert len(normalize_body_for_leakage(volume_text)) >= 1024
    assert volume_text != original
    assert normalize_body_for_leakage(volume_text) in normalized_original
    assert body_leakage_fingerprint(volume_text) != manifest["works"][0]["identity_sha256"]
    source_path = tmp_path / "renamed-volume.txt"
    source_path.write_text(volume_text, encoding="utf-8")
    imported = service.preflight(
        project_id=project["id"],
        request_key="renamed-volume",
        file_path=source_path,
        title="完全不同的卷名",
        author="匿名整理者",
    )
    committed = service.commit(imported["id"], imported["revision"])
    witness = connection.execute(
        "SELECT * FROM mf_source_document_mf0_match WHERE document_id = ?",
        (committed["committed_document_id"],),
    ).fetchone()
    assert witness is not None
    assert witness["match_kind"] == "exact_fragment"
    assert witness["mf0_work_id"] == "mf0-work-1"
    assert int(witness["matched_codepoints"]) >= 1024
    work_id = committed["committed_work_id"]
    connection.close()

    restarted = sqlite3.connect(database_path)
    restarted.row_factory = sqlite3.Row
    restarted.execute("PRAGMA foreign_keys = ON")
    short_plan = create_partition_plan(restarted, project["id"])
    short_allowed = set_partition_assignments(
        restarted,
        plan_id=short_plan["id"],
        expected_revision=short_plan["revision"],
        assignments=[
            {"work_id": short_commit["committed_work_id"], "partition": "train"}
        ],
        evidence_context=(
            tmp_path,
            tmp_path / "workspace" / "mf0" / "model-selection" / "generations",
        ),
    )
    assert short_allowed["assignments"][0]["partition"] == "train"
    plan = create_partition_plan(restarted, project["id"])
    for forbidden in ("train", "validation", "test"):
        with pytest.raises(Mf1DataError) as raised:
            set_partition_assignments(
                restarted,
                plan_id=plan["id"],
                expected_revision=plan["revision"],
                assignments=[{"work_id": work_id, "partition": forbidden}],
                evidence_context=(
                    tmp_path,
                    tmp_path / "workspace" / "mf0" / "model-selection" / "generations",
                ),
            )
        assert raised.value.code == "mf0_work_permanently_never_train"
    allowed = set_partition_assignments(
        restarted,
        plan_id=plan["id"],
        expected_revision=plan["revision"],
        assignments=[{"work_id": work_id, "partition": "model_selection"}],
        evidence_context=(
            tmp_path,
            tmp_path / "workspace" / "mf0" / "model-selection" / "generations",
        ),
    )
    assert allowed["assignments"][0]["partition"] == "model_selection"
    restarted.close()


@pytest.mark.parametrize("tamper_target", ["manifest", "decoded_asset"])
def test_tampered_mf0_generation_never_creates_content_witness(
    tmp_path: Path, tamper_target: str
) -> None:
    manifest_path, manifest, original = _verified_selection_generation(tmp_path)
    if tamper_target == "manifest":
        raw = manifest_path.read_bytes()
        manifest_path.write_bytes(raw.replace(b'"state":"frozen"', b'"state":"broken"', 1))
    else:
        work = manifest["works"][0]
        decoded_path = manifest_path.parent / work["decoded_utf8_asset"]["relpath"]
        decoded_path.write_bytes(decoded_path.read_bytes() + "篡改".encode())

    connection = _connection()
    project = create_project(connection, f"篡改-{tamper_target}")
    service = SourceImportPersistence(connection, tmp_path)
    source_path = tmp_path / f"{tamper_target}-fragment.txt"
    source_path.write_text(original[777:3777], encoding="utf-8")
    imported = service.preflight(
        project_id=project["id"],
        request_key=f"tamper-{tamper_target}",
        file_path=source_path,
        title="改名片段",
        author="",
    )
    committed = service.commit(imported["id"], imported["revision"])
    assert (
        connection.execute(
            "SELECT 1 FROM mf_source_document_mf0_match WHERE document_id = ?",
            (committed["committed_document_id"],),
        ).fetchone()
        is None
    )
    assert connection.execute("SELECT COUNT(*) FROM mf_mf0_reserved_work").fetchone()[0] == 0


def test_content_witness_backfills_documents_imported_before_mf0_freeze(tmp_path: Path) -> None:
    source_root = tmp_path / "before-mf0-inputs"
    source_root.mkdir()
    originals = []
    works = []
    for index in range(5):
        text = "\n".join(
            f"## 第{chapter}章\n"
            + (f"第{index + 1}部中文小说人物行动承诺后果。\n" * 120).rstrip()
            for chapter in range(1, 41)
        )
        originals.append(text)
        relative = f"before-{index + 1}.txt"
        (source_root / relative).write_text(text, encoding="utf-8")
        works.append(
            {
                "work_id": f"mf0-before-{index + 1}",
                "title": f"保留作品{index + 1}",
                "author": "原作者",
                "path": relative,
                "encoding": "utf-8",
            }
        )

    connection = _connection()
    project = create_project(connection, "先导入后冻结")
    service = SourceImportPersistence(connection, tmp_path)
    fragment_path = tmp_path / "preexisting-renamed-fragment.txt"
    fragment_path.write_text(originals[0][700:3700], encoding="utf-8")
    session = service.preflight(
        project_id=project["id"],
        request_key="preexisting-fragment",
        file_path=fragment_path,
        title="完全改名的旧导入",
        author="匿名",
    )
    committed = service.commit(session["id"], session["revision"])
    assert connection.execute("SELECT COUNT(*) FROM mf_mf0_reserved_work").fetchone()[0] == 0

    spec = tmp_path / "before-source-set.json"
    spec.write_text(
        json.dumps(
            {
                "schema": "model-factory-mf0-source-set/v1",
                "generation_id": "mf0-after-import",
                "works": works,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    prepare_selection_generation(
        source_root=source_root,
        spec_path=spec,
        output_root=tmp_path / "workspace" / "mf0" / "model-selection" / "generations",
        target_chunks=150,
    )
    service._register_verified_mf0_generations()
    assert service.backfill_mf0_content_matches(strict=True) == 1
    witness = connection.execute(
        "SELECT match_kind FROM mf_source_document_mf0_match WHERE document_id = ?",
        (committed["committed_document_id"],),
    ).fetchone()
    assert witness["match_kind"] == "exact_fragment"


def test_reserved_generation_missing_at_partition_backfill_fails_closed(tmp_path: Path) -> None:
    manifest_path, _manifest, _original = _verified_selection_generation(tmp_path)
    connection = _connection()
    service = SourceImportPersistence(connection, tmp_path)
    project = create_project(connection, "证据丢失")
    unrelated_path = tmp_path / "unrelated.txt"
    unrelated_path.write_text("第一章\n" + "完全无关的中文正文。" * 200, encoding="utf-8")
    unrelated = service.preflight(
        project_id=project["id"],
        request_key="unrelated-before-evidence-loss",
        file_path=unrelated_path,
    )
    service.commit(unrelated["id"], unrelated["revision"])
    service._register_verified_mf0_generations()
    manifest_path.unlink()
    with pytest.raises(Mf1DataError) as raised:
        service.backfill_mf0_content_matches(strict=True)
    assert raised.value.code == "mf0_selection_evidence_unavailable"


def test_database_failure_cleans_unreferenced_preflight_scope(tmp_path: Path) -> None:
    service, session = _preflight(tmp_path)
    service.connection.execute("DROP TABLE mf_import_node")
    path = tmp_path / "second.txt"
    path.write_text("第一章 清理\n正文。\n", encoding="utf-8")
    with pytest.raises(Mf1DataError) as raised:
        service.preflight(
            project_id=session["project_id"], request_key="db-failure-cleanup", file_path=path
        )
    assert raised.value.code == "import_session_create_failed"
    scopes = list((tmp_path / "source-assets").glob("import-*"))
    assert len(scopes) == 1


def test_source_ownership_triggers_reject_cross_document_direct_sql(tmp_path: Path) -> None:
    service, first = _preflight(tmp_path, "第一章 一\n正文甲。\n")
    second_path = tmp_path / "second.txt"
    second_path.write_text("第一章 二\n正文乙。\n", encoding="utf-8")
    second = service.preflight(
        project_id=first["project_id"], request_key="owner-second", file_path=second_path
    )
    committed_first = service.commit(first["id"], first["revision"])
    committed_second = service.commit(second["id"], second["revision"])
    document_a = committed_first["committed_document_id"]
    document_b = committed_second["committed_document_id"]
    node_a = service.connection.execute(
        "SELECT id FROM mf_source_node WHERE document_id = ?", (document_a,)
    ).fetchone()[0]
    paragraph_a = service.connection.execute(
        "SELECT id FROM mf_source_paragraph WHERE document_id = ?", (document_a,)
    ).fetchone()[0]
    node_b = service.connection.execute(
        "SELECT id FROM mf_source_node WHERE document_id = ?", (document_b,)
    ).fetchone()[0]
    chunk_b = service.connection.execute(
        "SELECT id FROM mf_source_chunk WHERE document_id = ?", (document_b,)
    ).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match="mf_source_paragraph_document_mismatch"):
        service.connection.execute(
            """INSERT INTO mf_source_paragraph(
                id, document_id, node_id, ordinal, char_start, char_end,
                content_sha256, locator_json
            ) VALUES ('bad-paragraph', ?, ?, 99, 0, 0, ?, '{}')""",
            (document_a, node_b, "a" * 64),
        )
    service.connection.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="mf_source_chunk_member_document_mismatch"):
        service.connection.execute(
            "INSERT INTO mf_source_chunk_member(chunk_id, paragraph_id, ordinal) VALUES (?, ?, 99)",
            (chunk_b, paragraph_a),
        )
    service.connection.rollback()
    with pytest.raises(sqlite3.IntegrityError, match="mf_source_node_parent_document_mismatch"):
        service.connection.execute(
            "UPDATE mf_source_node SET parent_id = ? WHERE id = ?", (node_b, node_a)
        )


def test_source_node_and_committed_session_owners_reject_direct_sql(tmp_path: Path) -> None:
    service, first = _preflight(tmp_path, "第一章 一\n正文甲。\n")
    first_commit = service.commit(first["id"], first["revision"])
    project_b = create_project(service.connection, "另一项目")
    second_path = tmp_path / "other-project.txt"
    second_path.write_text("第一章 二\n正文乙。\n", encoding="utf-8")
    second = service.preflight(
        project_id=project_b["id"], request_key="other-project", file_path=second_path
    )
    second_commit = service.commit(second["id"], second["revision"])
    root_node = service.connection.execute(
        "SELECT id FROM mf_source_node WHERE document_id = ? AND parent_id IS NULL",
        (first_commit["committed_document_id"],),
    ).fetchone()[0]

    with pytest.raises(sqlite3.IntegrityError, match="mf_source_node_document_immutable"):
        service.connection.execute(
            "UPDATE mf_source_node SET document_id = ? WHERE id = ?",
            (second_commit["committed_document_id"], root_node),
        )
    service.connection.rollback()
    service.connection.execute(
        "UPDATE mf_source_node SET document_id = document_id WHERE id = ?", (root_node,)
    )
    service.connection.execute(
        "UPDATE mf_source_node SET title = '允许更新' WHERE id = ?", (root_node,)
    )
    service.connection.commit()

    session_id = first["id"]
    for statement, values in (
        (
            "UPDATE mf_import_session SET committed_work_id = ? WHERE id = ?",
            (second_commit["committed_work_id"], session_id),
        ),
        (
            """UPDATE mf_import_session
               SET committed_work_id = ?, committed_document_id = ? WHERE id = ?""",
            (
                first_commit["committed_work_id"],
                second_commit["committed_document_id"],
                session_id,
            ),
        ),
        (
            "UPDATE mf_import_session SET project_id = ? WHERE id = ?",
            (project_b["id"], session_id),
        ),
    ):
        with pytest.raises(
            sqlite3.IntegrityError, match="mf_import_session_committed_owner_mismatch"
        ):
            service.connection.execute(statement, values)
        service.connection.rollback()

    service.connection.execute(
        "UPDATE mf_import_session SET committed_work_id = committed_work_id WHERE id = ?",
        (session_id,),
    )
    service.connection.commit()
    assert service.connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_import_and_formal_projection_identity_fields_are_immutable(tmp_path: Path) -> None:
    service, first = _preflight(tmp_path, "第一章 一\n人物做出决定。\n")
    project_b = create_project(service.connection, "不可重定向项目")
    with pytest.raises(sqlite3.IntegrityError, match="mf_import_session_committed_owner_mismatch"):
        service.connection.execute(
            "UPDATE mf_import_session SET project_id = ? WHERE id = ?",
            (project_b["id"], first["id"]),
        )
    service.connection.rollback()
    import_node = service.connection.execute(
        "SELECT id FROM mf_import_node WHERE session_id = ? ORDER BY ordinal LIMIT 1",
        (first["id"],),
    ).fetchone()[0]
    original_kind = service.connection.execute(
        "SELECT kind FROM mf_import_node WHERE id = ?", (import_node,)
    ).fetchone()[0]
    replacement_kind = "volume" if original_kind == "chapter" else "chapter"
    with pytest.raises(sqlite3.IntegrityError, match="mf_import_node_owner_kind_immutable"):
        service.connection.execute(
            "UPDATE mf_import_node SET kind = ? WHERE id = ?", (replacement_kind, import_node)
        )
    service.connection.rollback()
    committed = service.commit(first["id"], first["revision"])
    formal_node = service.connection.execute(
        "SELECT id, kind FROM mf_source_node WHERE document_id = ? ORDER BY ordinal LIMIT 1",
        (committed["committed_document_id"],),
    ).fetchone()
    replacement_kind = "volume" if formal_node["kind"] == "chapter" else "chapter"
    with pytest.raises(sqlite3.IntegrityError, match="mf_source_node_kind_immutable"):
        service.connection.execute(
            "UPDATE mf_source_node SET kind = ? WHERE id = ?",
            (replacement_kind, formal_node["id"]),
        )
    service.connection.rollback()

    node_b = service.connection.execute(
        "SELECT id FROM mf_source_node WHERE document_id = ? AND id != ? ORDER BY ordinal LIMIT 1",
        (committed["committed_document_id"], formal_node["id"]),
    ).fetchone()
    if node_b is not None:
        paragraph = service.connection.execute(
            "SELECT id FROM mf_source_paragraph WHERE document_id = ? LIMIT 1",
            (committed["committed_document_id"],),
        ).fetchone()[0]
        with pytest.raises(sqlite3.IntegrityError, match="mf_source_paragraph_owner_immutable"):
            service.connection.execute(
                "UPDATE mf_source_paragraph SET node_id = ? WHERE id = ?", (node_b["id"], paragraph)
            )
        service.connection.rollback()


def test_alias_and_document_ownership_triggers_reject_cross_project_sql(tmp_path: Path) -> None:
    service, session = _preflight(tmp_path)
    project_b = create_project(service.connection, "另一项目")
    work_b = service.connection.execute(
        """INSERT INTO mf_source_work(id, project_id, title, author, identity_key)
           VALUES ('cross-work', ?, '跨项目', '', ?) RETURNING id""",
        (project_b["id"], "a" * 64),
    ).fetchone()[0]
    with pytest.raises(sqlite3.IntegrityError, match="mf_source_alias_project_mismatch"):
        service.connection.execute(
            """INSERT INTO mf_source_alias(
                id, project_id, work_id, display_name, raw_asset_relpath, raw_sha256
            ) VALUES ('bad-alias', ?, ?, 'bad', 'source-assets/a.txt', ?)""",
            (session["project_id"], work_b, "b" * 64),
        )


def test_committed_alias_and_document_owner_fields_are_immutable(tmp_path: Path) -> None:
    service, first = _preflight(tmp_path, "第一章 一\n正文甲。\n")
    first_commit = service.commit(first["id"], first["revision"])
    project_b = create_project(service.connection, "正式归属二")
    second_path = tmp_path / "immutable-owner-second.txt"
    second_path.write_text("第一章 二\n正文乙。\n", encoding="utf-8")
    second = service.preflight(
        project_id=project_b["id"], request_key="immutable-owner-second", file_path=second_path
    )
    second_commit = service.commit(second["id"], second["revision"])
    document_a = first_commit["committed_document_id"]
    document_b = second_commit["committed_document_id"]
    alias_a = service.connection.execute(
        "SELECT alias_id FROM mf_source_document WHERE id = ?", (document_a,)
    ).fetchone()[0]
    alias_b = service.connection.execute(
        "SELECT alias_id FROM mf_source_document WHERE id = ?", (document_b,)
    ).fetchone()[0]

    with pytest.raises(sqlite3.IntegrityError, match="mf_source_alias_owner_immutable"):
        service.connection.execute(
            "UPDATE mf_source_alias SET project_id = ?, work_id = ? WHERE id = ?",
            (project_b["id"], second_commit["committed_work_id"], alias_a),
        )
    service.connection.rollback()

    for column, value in (
        ("project_id", project_b["id"]),
        ("work_id", second_commit["committed_work_id"]),
    ):
        with pytest.raises(sqlite3.IntegrityError, match="mf_source_alias_owner_immutable"):
            service.connection.execute(
                f"UPDATE mf_source_alias SET {column} = ? WHERE id = ?", (value, alias_a)
            )
        service.connection.rollback()

    with pytest.raises(sqlite3.IntegrityError, match="mf_source_document_owner_immutable"):
        service.connection.execute(
            """UPDATE mf_source_document
               SET project_id = ?, work_id = ?, alias_id = ? WHERE id = ?""",
            (
                project_b["id"],
                second_commit["committed_work_id"],
                alias_b,
                document_a,
            ),
        )
    service.connection.rollback()

    for column, value in (
        ("project_id", project_b["id"]),
        ("work_id", second_commit["committed_work_id"]),
        ("alias_id", alias_b),
    ):
        with pytest.raises(sqlite3.IntegrityError, match="mf_source_document_owner_immutable"):
            service.connection.execute(
                f"UPDATE mf_source_document SET {column} = ? WHERE id = ?", (value, document_a)
            )
        service.connection.rollback()

    service.connection.execute(
        "UPDATE mf_source_alias SET project_id = project_id, work_id = work_id, "
        "display_name = '允许更新别名' WHERE id = ?",
        (alias_a,),
    )
    service.connection.execute(
        "UPDATE mf_source_document SET project_id = project_id, work_id = work_id, "
        "alias_id = alias_id, title = '允许更新标题' WHERE id = ?",
        (document_a,),
    )
    service.connection.commit()

    assert service.connection.execute(
        "SELECT display_name FROM mf_source_alias WHERE id = ?", (alias_a,)
    ).fetchone()[0] == "允许更新别名"
    assert service.connection.execute(
        "SELECT title FROM mf_source_document WHERE id = ?", (document_a,)
    ).fetchone()[0] == "允许更新标题"
    assert service.connection.execute("PRAGMA foreign_key_check").fetchall() == []
