from __future__ import annotations

import re
import sqlite3
import uuid
from typing import Any

from model_factory.projects.errors import Mf1DataError


_SHA256 = re.compile(r"[0-9a-f]{64}")


def _project_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "root_relpath": str(row["root_relpath"]),
        "mode": str(row["mode"]),
        "language": str(row["language"]),
        "revision": int(row["revision"]),
        "created_at": str(row["created_at"]),
    }


def _work_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "project_id": str(row["project_id"]),
        "title": str(row["title"]),
        "author": str(row["author"]),
        "identity_key": str(row["identity_key"]),
        "status": str(row["status"]),
        "created_at": str(row["created_at"]),
    }


def create_project(connection: sqlite3.Connection, name: str) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise Mf1DataError("project_name_required", "项目名称不能为空", status_code=422)
    if len(clean_name) > 160:
        raise Mf1DataError("project_name_too_long", "项目名称不能超过 160 个字符", status_code=422)
    project_id = f"project-{uuid.uuid4().hex}"
    try:
        connection.execute(
            """
            INSERT INTO mf_project(id, name, root_relpath, mode, language)
            VALUES (?, ?, ?, 'book_atom_extraction', 'zh-CN')
            """,
            (project_id, clean_name, f"projects/{project_id}"),
        )
        connection.commit()
    except sqlite3.Error as error:
        connection.rollback()
        raise Mf1DataError("project_create_failed", "无法创建项目") from error
    return get_project(connection, project_id)


def get_project(connection: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    row = connection.execute("SELECT * FROM mf_project WHERE id = ?", (project_id,)).fetchone()
    if row is None:
        raise Mf1DataError("project_not_found", "项目不存在", status_code=404)
    return _project_dict(row)


def list_projects(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT * FROM mf_project ORDER BY created_at, id"
    ).fetchall()
    return [_project_dict(row) for row in rows]


def create_source_work(
    connection: sqlite3.Connection,
    *,
    project_id: str,
    title: str,
    author: str,
    identity_key: str,
) -> dict[str, Any]:
    get_project(connection, project_id)
    clean_title = title.strip()
    clean_author = author.strip()
    if not clean_title:
        raise Mf1DataError("source_work_title_required", "作品标题不能为空", status_code=422)
    if len(clean_title) > 300 or len(clean_author) > 200:
        raise Mf1DataError("source_work_metadata_too_long", "作品标题或作者过长", status_code=422)
    if _SHA256.fullmatch(identity_key) is None:
        raise Mf1DataError(
            "source_work_identity_invalid", "作品 identity_key 必须是小写 SHA-256", status_code=422
        )
    existing = connection.execute(
        "SELECT * FROM mf_source_work WHERE project_id = ? AND identity_key = ?",
        (project_id, identity_key),
    ).fetchone()
    if existing is not None:
        return _work_dict(existing)
    work_id = f"work-{uuid.uuid4().hex}"
    try:
        connection.execute(
            """
            INSERT INTO mf_source_work(id, project_id, title, author, identity_key)
            VALUES (?, ?, ?, ?, ?)
            """,
            (work_id, project_id, clean_title, clean_author, identity_key),
        )
        connection.commit()
    except sqlite3.Error as error:
        connection.rollback()
        raise Mf1DataError("source_work_create_failed", "无法登记来源作品") from error
    return get_source_work(connection, work_id)


def get_source_work(connection: sqlite3.Connection, work_id: str) -> dict[str, Any]:
    row = connection.execute("SELECT * FROM mf_source_work WHERE id = ?", (work_id,)).fetchone()
    if row is None:
        raise Mf1DataError("source_work_not_found", "来源作品不存在", status_code=404)
    return _work_dict(row)


def list_source_works(
    connection: sqlite3.Connection, project_id: str
) -> list[dict[str, Any]]:
    get_project(connection, project_id)
    work_rows = connection.execute(
        """
        SELECT * FROM mf_source_work
        WHERE project_id = ?
        ORDER BY created_at, id
        """,
        (project_id,),
    ).fetchall()
    document_rows = connection.execute(
        """
        SELECT id AS document_id, work_id, source_format, canonical_sha256
        FROM mf_source_document
        WHERE project_id = ?
        ORDER BY work_id, created_at, id
        """,
        (project_id,),
    ).fetchall()
    documents_by_work: dict[str, list[dict[str, Any]]] = {}
    for row in document_rows:
        documents_by_work.setdefault(str(row["work_id"]), []).append(
            {
                "document_id": row["document_id"],
                "source_format": row["source_format"],
                "canonical_sha256": row["canonical_sha256"],
            }
        )

    works: list[dict[str, Any]] = []
    for row in work_rows:
        documents = documents_by_work.get(str(row["id"]), [])
        first_document = documents[0] if documents else None
        works.append(
            {
                **_work_dict(row),
                "documents": documents,
                "document_id": (
                    first_document["document_id"] if first_document is not None else None
                ),
                "source_format": (
                    first_document["source_format"] if first_document is not None else None
                ),
                "canonical_sha256": (
                    first_document["canonical_sha256"] if first_document is not None else None
                ),
            }
        )
    return works
