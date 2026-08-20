from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path

import pytest

from model_factory.core.database import (
    LEGACY_EMPTY_MF1_0010_SHA256,
    LegacyMigrationError,
    MigrationError,
    connect_database,
    migrate,
    repair_empty_legacy_mf1_schema,
    schema_version,
)

ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS = ROOT / "backend" / "model_factory" / "core" / "migrations"
LEGACY_0010 = (
    ROOT
    / "dist"
    / "NovelModelFactory"
    / "_internal"
    / "model_factory"
    / "core"
    / "migrations"
    / "0010_mf1_source_partition.sql"
)


def _legacy_database(path: Path) -> sqlite3.Connection:
    connection = connect_database(path)
    connection.execute(
        "CREATE TABLE schema_migration(version TEXT PRIMARY KEY, sha256 TEXT NOT NULL)"
    )
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        if migration.stem >= "0010_mf1_source_partition":
            break
        connection.executescript(migration.read_text(encoding="utf-8"))
        connection.execute(
            "INSERT INTO schema_migration(version, sha256) VALUES (?, ?)",
            (migration.stem, __import__("hashlib").sha256(migration.read_bytes()).hexdigest()),
        )
    connection.executescript(LEGACY_0010.read_text(encoding="utf-8"))
    connection.execute(
        "INSERT INTO schema_migration(version, sha256) VALUES (?, ?)",
        ("0010_mf1_source_partition", LEGACY_EMPTY_MF1_0010_SHA256),
    )
    connection.commit()
    return connection


def test_repairs_only_known_empty_legacy_mf1_schema(tmp_path) -> None:
    connection = _legacy_database(tmp_path / "model-factory.sqlite3")
    try:
        applied = repair_empty_legacy_mf1_schema(
            connection,
            MIGRATIONS,
            required_applied_sha256=LEGACY_EMPTY_MF1_0010_SHA256,
        )
        assert applied == 9
        assert schema_version(connection) == "0018_mf0_selection_chunk_lifecycle"
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        assert list(connection.execute("PRAGMA foreign_key_check")) == []
        assert connection.execute(
            "SELECT sha256 FROM schema_migration WHERE version = '0010_mf1_source_partition'"
        ).fetchone()[0] != LEGACY_EMPTY_MF1_0010_SHA256
    finally:
        connection.close()


def test_refuses_legacy_mf1_repair_when_any_table_contains_data(tmp_path) -> None:
    connection = _legacy_database(tmp_path / "model-factory.sqlite3")
    connection.execute(
        "INSERT INTO mf_project(id, name, root_relpath, mode, language) VALUES (?, ?, ?, ?, ?)",
        ("project-1", "fixture", "projects/fixture", "book_atom_extraction", "zh-CN"),
    )
    connection.commit()
    with pytest.raises(LegacyMigrationError, match="tables contain data"):
        repair_empty_legacy_mf1_schema(
            connection,
            MIGRATIONS,
            required_applied_sha256=LEGACY_EMPTY_MF1_0010_SHA256,
        )
    assert schema_version(connection) == "0010_mf1_source_partition"
    connection.close()


def test_normal_migration_still_refuses_unknown_hash_drift(tmp_path) -> None:
    connection = _legacy_database(tmp_path / "model-factory.sqlite3")
    connection.execute(
        "UPDATE schema_migration SET sha256 = ? WHERE version = '0010_mf1_source_partition'",
        ("0" * 64,),
    )
    connection.commit()
    with pytest.raises(MigrationError, match="hash changed after apply"):
        migrate(connection, MIGRATIONS)
    connection.close()


def test_repair_rolls_back_entire_schema_when_a_later_migration_fails(tmp_path) -> None:
    connection = _legacy_database(tmp_path / "model-factory.sqlite3")
    repair_migrations = tmp_path / "migrations"
    repair_migrations.mkdir()
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        shutil.copy2(migration, repair_migrations / migration.name)
    broken = repair_migrations / "0011_mf1b_atom_candidate.sql"
    broken.write_text(
        broken.read_text(encoding="utf-8")
        + "\nINSERT INTO table_that_does_not_exist(value) VALUES (1);\n",
        encoding="utf-8",
    )

    before_objects = list(
        connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        )
    )
    before_receipts = list(
        connection.execute("SELECT version, sha256 FROM schema_migration ORDER BY version")
    )
    with pytest.raises(sqlite3.Error, match="table_that_does_not_exist"):
        repair_empty_legacy_mf1_schema(
            connection,
            repair_migrations,
            required_applied_sha256=LEGACY_EMPTY_MF1_0010_SHA256,
        )

    assert list(
        connection.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        )
    ) == before_objects
    assert list(
        connection.execute("SELECT version, sha256 FROM schema_migration ORDER BY version")
    ) == before_receipts
    assert int(connection.execute("PRAGMA foreign_keys").fetchone()[0]) == 1
    connection.close()
