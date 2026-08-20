from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from model_factory.server.app import create_app


def _import_source(client: TestClient, project_id: str, path: Path, key: str) -> dict:
    created = client.post(
        f"/api/v1/projects/{project_id}/sources/preflight",
        json={
            "request_key": key,
            "path": str(path),
            "title": path.stem,
            "author": "",
            "source_format": "txt",
        },
    )
    assert created.status_code == 200, created.text
    session = created.json()["data"]["import"]
    committed = client.post(
        f"/api/v1/source-imports/{session['id']}/commit",
        json={"expected_revision": session["revision"]},
    )
    assert committed.status_code == 200, committed.text
    document_id = committed.json()["data"]["import"]["committed_document_id"]
    tree = client.get(f"/api/v1/sources/{document_id}/tree").json()["data"]
    return {
        "document_id": document_id,
        "chunk_id": tree["chunks"][0]["id"],
        "work_id": tree["document"]["work_id"],
    }


def test_mf2_api_shapes_and_explicit_confirmations(tmp_path: Path) -> None:
    train = tmp_path / "train.txt"
    validation = tmp_path / "validation.txt"
    train.write_text("第一章\n青灯映着归人。\n", encoding="utf-8")
    validation.write_text("第一章\n雪落在孤城。\n", encoding="utf-8")
    with TestClient(create_app(data_dir=tmp_path / "home")) as client:
        project = client.post("/api/v1/projects", json={"name": "MF2 API"}).json()["data"][
            "project"
        ]
        train_source = _import_source(client, project["id"], train, "mf2-train")
        validation_source = _import_source(client, project["id"], validation, "mf2-validation")
        plan = client.post(f"/api/v1/projects/{project['id']}/partition-plans").json()["data"][
            "plan"
        ]
        saved = client.put(
            f"/api/v1/partition-plans/{plan['id']}/assignments",
            json={
                "expected_revision": plan["revision"],
                "assignments": [
                    {
                        "work_id": train_source["work_id"],
                        "partition": "train",
                        "reason": "整书训练",
                    },
                    {
                        "work_id": validation_source["work_id"],
                        "partition": "validation",
                        "reason": "整书验证",
                    },
                ],
            },
        ).json()["data"]["plan"]
        frozen = client.post(
            f"/api/v1/partition-plans/{plan['id']}/freeze",
            json={
                "expected_revision": saved["revision"],
                "confirmation": "freeze-work-partition-plan",
            },
        ).json()["data"]["plan"]

        records: list[dict] = []
        for source in (train_source, validation_source):
            missing = client.post(
                f"/api/v1/projects/{project['id']}/sample-records",
                json={"chunk_id": source["chunk_id"], "candidate_ids": []},
            )
            assert missing.status_code == 422
            created = client.post(
                f"/api/v1/projects/{project['id']}/sample-records",
                json={
                    "chunk_id": source["chunk_id"],
                    "candidate_ids": [],
                    "confirmation": "create-sample-record",
                },
            )
            assert created.status_code == 200, created.text
            record = created.json()["data"]["record"]
            assert set(record) >= {
                "id",
                "root_id",
                "revision_no",
                "candidate_ids",
                "candidates",
                "is_current",
                "eligibility",
            }
            approved = client.post(
                f"/api/v1/sample-records/{record['id']}/decisions",
                json={
                    "expected_review_revision": 1,
                    "decision": "accepted",
                    "reason": "合法空样本",
                    "authority_kind": "human_local",
                    "local_reviewer_ref": "author",
                    "confirmation": "approve-human-local-sample-record",
                },
            )
            assert approved.status_code == 200, approved.text
            records.append(approved.json()["data"]["record"])

        eligibility_response = client.get(
            f"/api/v1/projects/{project['id']}/training-eligibility",
            params={"partition_plan_id": frozen["id"]},
        )
        assert eligibility_response.status_code == 200
        eligibility = eligibility_response.json()["data"]["eligibility"]
        assert set(eligibility) == {
            "schema",
            "project_id",
            "partition_plan_id",
            "partition_plan_root_sha256",
            "eligible",
            "blockers",
            "warnings",
            "records",
            "diagnostics",
        }
        assert set(eligibility["diagnostics"]) == {
            "source_hash_duplicates",
            "work_identity_mapping",
            "alias_edition_mapping",
            "chinese_ngram_contamination",
            "quote_chunk_overlap",
            "distributions",
            "sealed_test_assignments",
        }
        assert all(
            set(reason) >= {"code", "message", "details"} for reason in eligibility["warnings"]
        )

        published = client.post(
            f"/api/v1/projects/{project['id']}/datasets/publish",
            json={
                "partition_plan_id": frozen["id"],
                "confirmation": "publish-immutable-training-dataset",
            },
        )
        assert published.status_code == 200, published.text
        dataset = published.json()["data"]["dataset"]
        assert set(dataset) >= {"id", "state", "root_sha256", "splits", "members", "validations"}
        downstream = client.get("/api/v1/mf0/qlora/datasets").json()["data"]["datasets"]
        assert len(downstream) == 1
        assert downstream[0]["id"] == dataset["id"]
        assert downstream[0]["root_sha256"] == dataset["root_sha256"]
        assert downstream[0]["member_count"] == len(dataset["members"])

        repeated = client.post(
            f"/api/v1/projects/{project['id']}/datasets/publish",
            json={
                "partition_plan_id": frozen["id"],
                "confirmation": "publish-immutable-training-dataset",
            },
        )
        assert repeated.status_code == 200, repeated.text
        assert repeated.json()["data"]["dataset"]["id"] == dataset["id"]
        repeated_downstream = client.get("/api/v1/mf0/qlora/datasets").json()["data"][
            "datasets"
        ]
        assert len(repeated_downstream) == 1
        assert repeated_downstream[0]["id"] == dataset["id"]
        assert repeated_downstream[0]["root_sha256"] == dataset["root_sha256"]
        assert repeated_downstream[0]["member_count"] == len(dataset["members"])

        validation_result = client.post(
            f"/api/v1/datasets/{dataset['id']}/validate",
            json={"confirmation": "validate-immutable-training-dataset"},
        ).json()["data"]["validation"]
        assert set(validation_result) == {
            "schema",
            "dataset_id",
            "result",
            "errors",
            "root_sha256",
            "manifest_sha256",
            "diagnostics",
        }
        manifest = client.get(f"/api/v1/datasets/{dataset['id']}/manifest").json()["data"]
        assert manifest["manifest"]["schema"] == "training-dataset-manifest/v1"


def test_legacy_external_manifest_path_is_fail_closed(tmp_path: Path) -> None:
    with TestClient(create_app(data_dir=tmp_path / "home")) as client:
        response = client.post(
            "/api/v1/mf0/qlora/datasets/import",
            json={
                "manifest_path": str(tmp_path / "external" / "manifest.json"),
                "confirmation": "import-training-dataset",
            },
        )
    assert response.status_code == 404
