from __future__ import annotations

import hashlib
import json
from functools import partial
from pathlib import Path

from fastapi.testclient import TestClient

from model_factory.projects.service import create_source_work
from model_factory.server.app import create_app


def _identity(seed: str) -> str:
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def test_project_and_partition_http_vertical_slice(tmp_path: Path) -> None:
    app = create_app(data_dir=tmp_path)
    with TestClient(app) as client:
        created_response = client.post("/api/v1/projects", json={"name": " 中文拆书项目 "})
        assert created_response.status_code == 200, created_response.text
        project = created_response.json()["data"]["project"]
        assert project["name"] == "中文拆书项目"
        assert client.get("/api/v1/projects").json()["data"]["projects"] == [project]

        assert client.portal is not None
        work = client.portal.call(
            partial(
                create_source_work,
                app.state.database,
                project_id=project["id"],
                title="测试作品",
                author="作者",
                identity_key=_identity("测试作品"),
            )
        )
        plan_response = client.post(f"/api/v1/projects/{project['id']}/partition-plans")
        assert plan_response.status_code == 200, plan_response.text
        plan = plan_response.json()["data"]["plan"]
        saved_response = client.put(
            f"/api/v1/partition-plans/{plan['id']}/assignments",
            json={
                "expected_revision": plan["revision"],
                "assignments": [
                    {"work_id": work["id"], "partition": "train", "reason": "正式训练"}
                ],
            },
        )
        assert saved_response.status_code == 200, saved_response.text
        saved = saved_response.json()["data"]["plan"]
        frozen_response = client.post(
            f"/api/v1/partition-plans/{plan['id']}/freeze",
            json={
                "expected_revision": saved["revision"],
                "confirmation": "freeze-work-partition-plan",
            },
        )
        assert frozen_response.status_code == 200, frozen_response.text
        frozen = frozen_response.json()["data"]["plan"]
        assert frozen["state"] == "frozen"
        manifest_path = tmp_path / "workspace" / frozen["manifest_relpath"]
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        assert payload["assignments"][0]["work_id"] == work["id"]

        replay = client.post(
            f"/api/v1/partition-plans/{plan['id']}/freeze",
            json={"expected_revision": 1, "confirmation": "freeze-work-partition-plan"},
        )
        assert replay.status_code == 200
        assert replay.json()["data"]["plan"] == frozen


def test_mf1_http_errors_have_stable_code_and_request_id(tmp_path: Path) -> None:
    with TestClient(create_app(data_dir=tmp_path)) as client:
        missing = client.get(
            "/api/v1/projects/project-missing/partition-plans",
            headers={"X-Request-ID": "mf1-error-001"},
        )
        bad_confirmation = client.post(
            "/api/v1/partition-plans/plan-missing/freeze",
            json={"expected_revision": 1, "confirmation": "wrong"},
            headers={"X-Request-ID": "mf1-error-002"},
        )

    assert missing.status_code == 404
    assert missing.json()["error"] == {
        "code": "project_not_found",
        "message": "项目不存在",
        "details": {},
        "request_id": "mf1-error-001",
    }
    assert bad_confirmation.status_code == 422
    assert bad_confirmation.json()["error"]["code"] == "request_validation_error"
    assert bad_confirmation.json()["error"]["request_id"] == "mf1-error-002"
