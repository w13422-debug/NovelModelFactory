from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from model_factory.server.app import create_app


def test_source_import_http_vertical_slice_survives_restart(tmp_path: Path) -> None:
    home = tmp_path / "home"
    source_path = tmp_path / "中文来源.txt"
    source_path.write_text("第一章 初见\n少年说：我会回来。\n第二段证据。\n", encoding="utf-8")

    app = create_app(data_dir=home)
    with TestClient(app) as client:
        project = client.post("/api/v1/projects", json={"name": "来源 HTTP"}).json()["data"][
            "project"
        ]
        payload = {
            "request_key": "source-http-001",
            "path": str(source_path),
            "title": "中文来源",
            "author": "作者",
            "source_format": "txt",
        }
        created = client.post(
            f"/api/v1/projects/{project['id']}/sources/preflight", json=payload
        )
        assert created.status_code == 200, created.text
        session = created.json()["data"]["import"]
        assert session["state"] == "preflight"
        assert session["nodes"]
        assert client.post(
            f"/api/v1/projects/{project['id']}/sources/preflight", json=payload
        ).json()["data"]["import"]["id"] == session["id"]

        tree = client.get(f"/api/v1/source-imports/{session['id']}/tree")
        assert tree.status_code == 200
        assert tree.json()["data"]["revision"] == session["revision"]
        committed_response = client.post(
            f"/api/v1/source-imports/{session['id']}/commit",
            json={"expected_revision": session["revision"]},
        )
        assert committed_response.status_code == 200, committed_response.text
        committed = committed_response.json()["data"]["import"]
        document_id = committed["committed_document_id"]

    with TestClient(create_app(data_dir=home)) as client:
        formal = client.get(f"/api/v1/sources/{document_id}/tree")
        assert formal.status_code == 200, formal.text
        data = formal.json()["data"]
        assert [item["text"] for item in data["paragraphs"]] == [
            "少年说：我会回来。",
            "第二段证据。",
        ]
        assert data["chunks"]
        assert all(item["document_id"] == document_id for item in data["chunks"])
        assert all(item["paragraph_ids"] for item in data["chunks"])
        paragraph = client.get(f"/api/v1/source-paragraphs/{data['paragraphs'][0]['id']}")
        assert paragraph.status_code == 200
        assert paragraph.json()["data"]["paragraph"] == data["paragraphs"][0]
        works = client.get(f"/api/v1/projects/{project['id']}/sources").json()["data"][
            "works"
        ]
        assert works[0]["document_id"] == document_id


def test_source_api_block_gate_stale_and_request_id(tmp_path: Path) -> None:
    source_path = tmp_path / "empty.txt"
    source_path.write_bytes(b"")
    with TestClient(create_app(data_dir=tmp_path / "home")) as client:
        project = client.post("/api/v1/projects", json={"name": "阻断门"}).json()["data"][
            "project"
        ]
        created = client.post(
            f"/api/v1/projects/{project['id']}/sources/preflight",
            json={
                "request_key": "source-block-001",
                "path": str(source_path),
                "title": "空来源",
                "author": "",
                "source_format": "txt",
            },
        ).json()["data"]["import"]
        blocked = client.post(
            f"/api/v1/source-imports/{created['id']}/commit",
            json={"expected_revision": created["revision"]},
            headers={"X-Request-ID": "mf1-source-block"},
        )
        assert blocked.status_code == 422
        assert blocked.json()["error"]["code"] == "import_blocking_issue_open"
        assert blocked.json()["error"]["request_id"] == "mf1-source-block"

        issue = created["issues"][0]
        decided = client.post(
            f"/api/v1/source-imports/{created['id']}/issues/{issue['id']}/decision",
            json={"expected_revision": created["revision"], "decision": "accepted"},
        )
        assert decided.status_code == 200
        stale = client.patch(
            f"/api/v1/source-imports/{created['id']}/nodes/not-present",
            json={"expected_revision": created["revision"], "title": "旧 revision"},
        )
        assert stale.status_code == 409
        assert stale.json()["error"]["code"] == "import_session_stale"


def test_source_api_explicitly_rejects_legacy_kind_updates(tmp_path: Path) -> None:
    source_path = tmp_path / "legacy-kind.txt"
    source_path.write_text("第一章 开始\n正文。\n", encoding="utf-8")
    with TestClient(create_app(data_dir=tmp_path / "home")) as client:
        project = client.post("/api/v1/projects", json={"name": "类型只读"}).json()["data"][
            "project"
        ]
        created = client.post(
            f"/api/v1/projects/{project['id']}/sources/preflight",
            json={
                "request_key": "legacy-kind-001",
                "path": str(source_path),
                "title": "类型只读",
                "author": "",
                "source_format": "txt",
            },
        ).json()["data"]["import"]
        node = created["nodes"][0]

        rejected = client.patch(
            f"/api/v1/source-imports/{created['id']}/nodes/{node['id']}",
            json={
                "expected_revision": created["revision"],
                "title": node["title"],
                "kind": "volume" if node["kind"] == "chapter" else "chapter",
            },
        )

        assert rejected.status_code == 422
        error = rejected.json()["error"]
        assert error["code"] == "request_validation_error"
        assert error["details"]["issues"] == [
            {
                "location": ["body"],
                "message": "MF-1A 审核阶段不允许修改节点类型",
                "type": "import_node_kind_immutable",
            }
        ]
        unchanged = client.get(f"/api/v1/source-imports/{created['id']}").json()["data"][
            "import"
        ]
        assert unchanged["revision"] == created["revision"]
        assert unchanged["nodes"][0]["kind"] == node["kind"]
