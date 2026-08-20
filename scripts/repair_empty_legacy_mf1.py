from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BACKEND = ROOT / "backend"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from model_factory.core.database import (  # noqa: E402
    LEGACY_EMPTY_MF1_0010_SHA256,
    connect_database,
    repair_empty_legacy_mf1_schema,
    schema_version,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Repair the known empty pre-release MF-1 schema")
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--backup-dir", required=True, type=Path)
    parser.add_argument("--receipt", required=True, type=Path)
    return parser.parse_args()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> int:
    args = parse_args()
    database = args.database.resolve()
    backup_dir = args.backup_dir.resolve()
    receipt_path = args.receipt.resolve()
    if not database.is_file():
        raise FileNotFoundError(database)
    backup_dir.mkdir(parents=True, exist_ok=False)
    if receipt_path.exists():
        raise FileExistsError(receipt_path)

    before_sha256 = sha256(database)
    backup_database = backup_dir / database.name
    source = sqlite3.connect(f"file:{database.as_posix()}?mode=ro", uri=True)
    target = sqlite3.connect(backup_database)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    backup_check = sqlite3.connect(
        f"file:{backup_database.as_posix()}?mode=ro&immutable=1", uri=True
    )
    try:
        if str(backup_check.execute("PRAGMA quick_check").fetchone()[0]) != "ok":
            raise RuntimeError("SQLite backup integrity check failed")
        backup_receipt = backup_check.execute(
            "SELECT sha256 FROM schema_migration WHERE version = ?",
            ("0010_mf1_source_partition",),
        ).fetchone()
        if backup_receipt is None or str(backup_receipt[0]) != LEGACY_EMPTY_MF1_0010_SHA256:
            raise RuntimeError("SQLite backup does not contain the expected legacy receipt")
    finally:
        backup_check.close()

    connection = connect_database(database)
    try:
        applied_count = repair_empty_legacy_mf1_schema(
            connection,
            ROOT / "backend" / "model_factory" / "core" / "migrations",
            required_applied_sha256=LEGACY_EMPTY_MF1_0010_SHA256,
        )
        integrity = str(connection.execute("PRAGMA quick_check").fetchone()[0])
        foreign_key_errors = list(connection.execute("PRAGMA foreign_key_check"))
        final_version = schema_version(connection)
    finally:
        connection.close()
    if integrity != "ok" or foreign_key_errors:
        raise RuntimeError("database integrity failed after repair")

    receipt = {
        "schema": "model-factory-empty-legacy-mf1-repair/v1",
        "database": str(database),
        "database_sha256_before": before_sha256,
        "database_sha256_after": sha256(database),
        "backup_database": str(backup_database),
        "backup_sha256": sha256(backup_database),
        "legacy_0010_sha256": LEGACY_EMPTY_MF1_0010_SHA256,
        "applied_migration_count": applied_count,
        "final_schema_version": final_version,
        "quick_check": integrity,
        "foreign_key_errors": foreign_key_errors,
        "completed_at": datetime.now(UTC).isoformat(),
    }
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(
        json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(receipt, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
