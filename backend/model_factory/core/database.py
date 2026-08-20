from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path


class MigrationError(RuntimeError):
    """Raised when an already applied migration no longer matches its hash."""


class LegacyMigrationError(MigrationError):
    """Raised when a known pre-release schema needs an explicit repair operation."""


LEGACY_EMPTY_MF1_0010_SHA256 = "e186ea15818c6463eefca0ba34d3df38442cd306f3ef34126e86238915aae22e"
LEGACY_EMPTY_MF1_TABLES = (
    "mf_import_issue",
    "mf_import_node",
    "mf_import_session",
    "mf_source_chunk_member",
    "mf_source_chunk",
    "mf_source_chunk_plan",
    "mf_source_paragraph",
    "mf_source_node",
    "mf_source_document_mf0_match",
    "mf_source_document",
    "mf_source_alias",
    "mf_work_partition_assignment_snapshot",
    "mf_work_partition_assignment",
    "mf_work_partition_plan",
    "mf_mf0_reserved_work",
    "mf_source_work",
    "mf_project",
)
LEGACY_EMPTY_MF1_OPTIONAL_TABLES = {
    "mf_source_document_mf0_match",
    "mf_work_partition_assignment_snapshot",
}


def connect_database(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")
    connection.execute("PRAGMA busy_timeout = 5000")
    return connection


def migrate(connection: sqlite3.Connection, migrations_dir: Path) -> int:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migration (
            version TEXT PRIMARY KEY,
            sha256 TEXT NOT NULL,
            applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
        )
        """
    )
    applied = {
        str(row["version"]): str(row["sha256"])
        for row in connection.execute("SELECT version, sha256 FROM schema_migration")
    }
    count = 0
    for migration_path in sorted(migrations_dir.glob("*.sql")):
        version = migration_path.stem
        raw = migration_path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        if version in applied:
            if applied[version] != digest:
                if (
                    version == "0010_mf1_source_partition"
                    and applied[version] == LEGACY_EMPTY_MF1_0010_SHA256
                ):
                    raise LegacyMigrationError(
                        "known empty pre-release MF-1 schema requires explicit repair: "
                        f"{version}"
                    )
                raise MigrationError(f"migration hash changed after apply: {version}")
            continue
        script = raw.decode("utf-8")
        # sqlite3.executescript() implicitly commits any open transaction before
        # it starts. Put BEGIN/receipt/COMMIT inside the same script so a failed
        # DDL statement cannot leave a half-applied migration with no receipt.
        quoted_version = "'" + version.replace("'", "''") + "'"
        quoted_digest = "'" + digest.replace("'", "''") + "'"
        atomic_script = (
            "BEGIN IMMEDIATE;\n"
            + script
            + "\nINSERT INTO schema_migration(version, sha256) VALUES ("
            + quoted_version
            + ", "
            + quoted_digest
            + ");\nCOMMIT;"
        )
        try:
            connection.executescript(atomic_script)
        except sqlite3.Error:
            connection.rollback()
            raise
        count += 1
    return count


def repair_empty_legacy_mf1_schema(
    connection: sqlite3.Connection,
    migrations_dir: Path,
    *,
    required_applied_sha256: str,
) -> int:
    """Recreate a known empty pre-release MF-1 schema before normal migration.

    This is deliberately narrow: the caller must provide the exact legacy receipt,
    every MF-1 table must exist and be empty, and SQLite integrity checks must pass.
    MF-0 tables and files are outside this repair operation.
    """

    if required_applied_sha256 != LEGACY_EMPTY_MF1_0010_SHA256:
        raise LegacyMigrationError("unsupported legacy MF-1 migration receipt")
    receipt = connection.execute(
        "SELECT sha256 FROM schema_migration WHERE version = ?",
        ("0010_mf1_source_partition",),
    ).fetchone()
    if receipt is None or str(receipt["sha256"]) != required_applied_sha256:
        raise LegacyMigrationError("legacy MF-1 migration receipt changed before repair")
    integrity = str(connection.execute("PRAGMA quick_check").fetchone()[0])
    foreign_key_errors = list(connection.execute("PRAGMA foreign_key_check"))
    if integrity != "ok" or foreign_key_errors:
        raise LegacyMigrationError("database integrity failed before legacy MF-1 repair")

    existing_tables = {
        str(row["name"])
        for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    required_tables = set(LEGACY_EMPTY_MF1_TABLES) - LEGACY_EMPTY_MF1_OPTIONAL_TABLES
    missing_tables = required_tables - existing_tables
    if missing_tables:
        raise LegacyMigrationError(
            "legacy MF-1 schema is incomplete: " + ", ".join(sorted(missing_tables))
        )
    repair_tables = [table for table in LEGACY_EMPTY_MF1_TABLES if table in existing_tables]
    nonempty_tables = [
        table
        for table in repair_tables
        if int(connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]) != 0
    ]
    if nonempty_tables:
        raise LegacyMigrationError(
            "legacy MF-1 repair refused because tables contain data: "
            + ", ".join(nonempty_tables)
        )

    repair_migrations = [
        path
        for path in sorted(migrations_dir.glob("*.sql"))
        if path.stem >= "0010_mf1_source_partition"
    ]
    if not repair_migrations or repair_migrations[0].stem != "0010_mf1_source_partition":
        raise LegacyMigrationError("current MF-1 migration chain is incomplete")

    previous_foreign_keys = int(connection.execute("PRAGMA foreign_keys").fetchone()[0])
    atomic_script = "BEGIN IMMEDIATE;\n"
    for table in repair_tables:
        atomic_script += f'DROP TABLE "{table}";\n'
    atomic_script += (
        "DELETE FROM schema_migration "
        "WHERE version >= '0010_mf1_source_partition';\n"
    )
    for migration_path in repair_migrations:
        version = migration_path.stem
        raw = migration_path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        quoted_version = "'" + version.replace("'", "''") + "'"
        quoted_digest = "'" + digest.replace("'", "''") + "'"
        atomic_script += raw.decode("utf-8")
        atomic_script += (
            "\nINSERT INTO schema_migration(version, sha256) VALUES ("
            + quoted_version
            + ", "
            + quoted_digest
            + ");\n"
        )
    atomic_script += "COMMIT;"
    try:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.executescript(atomic_script)
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.execute(f"PRAGMA foreign_keys = {previous_foreign_keys}")
    return len(repair_migrations)
def schema_version(connection: sqlite3.Connection) -> str:
    row = connection.execute("SELECT MAX(version) AS version FROM schema_migration").fetchone()
    return str(row["version"] or "none")
