from __future__ import annotations

import hashlib
import json
import os
import shutil
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from model_factory.mf0.selection import (
    LEGACY_GENERATION_SCHEMA,
    canonical_json,
    filesystem_path,
)
from model_factory.mf0.selection_service import (
    SelectionSource,
    create_selection_generation,
    list_selection_generations,
)
from model_factory.server.app import create_app


def _selection_sources(tmp_path: Path) -> list[dict[str, str]]:
    source_dir = tmp_path / "external-novels"
    source_dir.mkdir()
    sources: list[dict[str, str]] = []
    for index in range(5):
        path = source_dir / f"作品{index + 1}.txt"
        text = "\n".join(
            f"## 第{chapter}章\n"
            + (f"作品{index + 1}人物作出决定，随后承担结果。\n" * 120).rstrip()
            for chapter in range(1, 41)
        )
        if index == 0:
            path.write_bytes(text.encode("gb18030"))
        else:
            path.write_text(text, encoding="utf-8", newline="")
        sources.append(
            {
                "path": str(path),
                "title": f"作品{index + 1}",
                "author": "测试作者",
            }
        )
    return sources


def _write_selection_epub(path: Path, work_index: int) -> bytes:
    sections = [
        ("cover.xhtml", "封面", f"COVER-MARKER-{work_index}"),
        ("catalog.xhtml", "目录", f"CATALOG-MARKER-{work_index}"),
        (
            "large-catalog.xhtml",
            "作品总览",
            "<p>目录</p><p>Content</p>"
            + "".join(
                f"<p>LARGE-CATALOG-MARKER-{work_index}-第{item}章 假目录条目</p>"
                for item in range(1, 401)
            ),
        ),
    ]
    for chapter in range(1, 13):
        body = "".join(
            f"<p>作品{work_index}正文标记{chapter}-{paragraph}，人物推进事件并承担结果。</p>"
            for paragraph in range(1, 241)
        )
        sections.append((f"chapter-{chapter}.xhtml", f"正文第{chapter}节", body))
    sections.append(("postface.xhtml", "后记", f"POSTFACE-MARKER-{work_index}"))

    manifest = "".join(
        f'<item id="s{index}" href="{name}" media-type="application/xhtml+xml"/>'
        for index, (name, _title, _body) in enumerate(sections, start=1)
    )
    spine = "".join(f'<itemref idref="s{index}"/>' for index in range(1, len(sections) + 1))
    container = (
        '<?xml version="1.0"?>'
        '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
        '<rootfiles><rootfile full-path="content.opf" '
        'media-type="application/oebps-package+xml"/></rootfiles></container>'
    )
    opf = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
        f"<manifest>{manifest}</manifest><spine>{spine}</spine></package>"
    )
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("content.opf", opf)
        for name, title, body in sections:
            archive.writestr(
                name,
                (
                    '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
                    f"<h1>{title}</h1>{body}</body></html>"
                ),
            )
    return path.read_bytes()


def _epub_selection_sources(tmp_path: Path) -> tuple[list[dict[str, str]], dict[str, bytes]]:
    source_dir = tmp_path / "external-epub-novels"
    source_dir.mkdir()
    payloads: dict[str, bytes] = {}
    sources: list[dict[str, str]] = []
    for index in range(1, 6):
        path = source_dir / f"EPUB作品{index}.epub"
        payloads[str(path)] = _write_selection_epub(path, index)
        sources.append({"path": str(path), "title": f"EPUB作品{index}", "author": "测试作者"})
    return sources, payloads


def test_selection_api_requires_explicit_permanent_never_train_confirmation(tmp_path) -> None:
    app = create_app(data_dir=tmp_path / "home")
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/mf0/selection/generations",
            json={
                "sources": _selection_sources(tmp_path),
                "target_chunks": 150,
                "confirmation": "temporary",
            },
        )
    assert response.status_code == 422
    assert not (tmp_path / "home" / "workspace" / "mf0" / "model-selection").exists()


def test_selection_api_freezes_and_lists_validated_generation(tmp_path) -> None:
    home = tmp_path / "home"
    app = create_app(data_dir=home)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/mf0/selection/generations",
            json={
                "sources": _selection_sources(tmp_path),
                "target_chunks": 150,
                "confirmation": "permanent-never-train",
            },
        )
        listing = client.get("/api/v1/mf0/selection/generations")

    assert response.status_code == 200, response.text
    result = response.json()["data"]
    assert result["status"] == "pass"
    assert result["work_count"] == 5
    assert result["chunk_count"] == 150
    assert result["partition"] == "model_selection"
    assert result["training_eligibility"] == "never"
    assert result["contract_status"] == "current"
    assert result["forbidden_uses"] == ["train", "validation", "evaluation_test", "few_shot"]

    manifest_path = Path(result["manifest_path"])
    assert manifest_path.is_file()
    assert home.resolve() in manifest_path.resolve().parents
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["state"] == "frozen"
    assert [work["input_encoding"] for work in manifest["works"]].count("gb18030") == 1
    assert all(not Path(work["input_relpath"]).is_absolute() for work in manifest["works"])

    assert listing.status_code == 200
    generations = listing.json()["data"]["generations"]
    assert len(generations) == 1
    assert generations[0]["generation_id"] == result["generation_id"]
    assert generations[0]["root_sha256"] == result["root_sha256"]
    assert generations[0]["contract_status"] == "current"

    partial_path = manifest_path.parent.parent / ".p-valid-but-unpublished"
    filesystem_path(manifest_path.parent).rename(filesystem_path(partial_path))
    app = create_app(data_dir=home)
    with TestClient(app) as client:
        unpublished_listing = client.get("/api/v1/mf0/selection/generations")
    assert unpublished_listing.status_code == 200
    assert unpublished_listing.json()["data"]["generations"] == []

    staging = home / "workspace" / "mf0" / "model-selection" / "source-staging"
    assert not staging.exists() or not any(staging.iterdir())


def test_selection_api_projects_epub_spine_body_and_freezes_original_provenance(
    tmp_path,
) -> None:
    home = tmp_path / "home"
    sources, original_payloads = _epub_selection_sources(tmp_path)
    app = create_app(data_dir=home)
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/mf0/selection/generations",
            json={
                "sources": sources,
                "target_chunks": 150,
                "confirmation": "permanent-never-train",
            },
        )

    assert response.status_code == 200, response.text
    result = response.json()["data"]
    assert result["work_count"] == 5
    assert result["chunk_count"] == 150
    manifest_path = Path(result["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    source_set_contract = manifest["contracts"]["source_set"]
    source_set = json.loads(
        (manifest_path.parent / source_set_contract["relpath"]).read_text(encoding="utf-8")
    )

    assert len(source_set["works"]) == 5
    for index, (source, frozen_work, manifest_work) in enumerate(
        zip(sources, source_set["works"], manifest["works"], strict=True), start=1
    ):
        provenance = frozen_work["source_provenance"]
        assert provenance == {
            "source_format": "epub",
            "canonicalizer_id": "mf0-epub-spine-body/v2",
            "original_sha256": hashlib.sha256(original_payloads[source["path"]]).hexdigest(),
            "original_size": len(original_payloads[source["path"]]),
            "spine_member_count": 16,
            "selected_spine_section_count": 12,
        }
        assert frozen_work["path"].endswith(".md")
        decoded = filesystem_path(
            manifest_path.parent / manifest_work["decoded_utf8_asset"]["relpath"]
        ).read_text(encoding="utf-8")
        assert f"作品{index}正文标记" in decoded
        assert f"COVER-MARKER-{index}" not in decoded
        assert f"CATALOG-MARKER-{index}" not in decoded
        assert f"LARGE-CATALOG-MARKER-{index}" not in decoded
        assert f"POSTFACE-MARKER-{index}" not in decoded


def test_selection_listing_does_not_present_a_corrupted_generation_as_frozen(tmp_path) -> None:
    home = tmp_path / "home"
    app = create_app(data_dir=home)
    with TestClient(app) as client:
        created = client.post(
            "/api/v1/mf0/selection/generations",
            json={
                "sources": _selection_sources(tmp_path),
                "target_chunks": 150,
                "confirmation": "permanent-never-train",
            },
        )
        assert created.status_code == 200, created.text
        manifest_path = Path(created.json()["data"]["manifest_path"])
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        first_member = manifest_path.parent / manifest["members"][0]["relpath"]
        filesystem_path(first_member).write_bytes(b"corrupted-after-publish")

        listing = client.get("/api/v1/mf0/selection/generations")

    assert listing.status_code == 200
    assert listing.json()["data"]["generations"] == []


def test_selection_listing_marks_a_valid_old_contract_as_superseded(tmp_path, monkeypatch) -> None:
    output_root = tmp_path / "generations"
    source_payloads = _selection_sources(tmp_path)
    result = create_selection_generation(
        sources=[
            SelectionSource(Path(item["path"]), item["title"], item["author"])
            for item in source_payloads
        ],
        output_root=output_root,
        target_chunks=150,
    )
    assert result["contract_status"] == "current"

    from model_factory.mf0 import selection_service

    current = selection_service.current_selection_contract_hashes()
    monkeypatch.setattr(
        selection_service,
        "current_selection_contract_hashes",
        lambda: {**current, "prompt": "0" * 64},
    )
    generations = list_selection_generations(output_root)
    assert len(generations) == 1
    assert generations[0]["contract_status"] == "superseded"


def test_selection_listing_never_marks_a_legacy_schema_as_current(tmp_path) -> None:
    output_root = tmp_path / "generations"
    source_payloads = _selection_sources(tmp_path)
    result = create_selection_generation(
        sources=[
            SelectionSource(Path(item["path"]), item["title"], item["author"])
            for item in source_payloads
        ],
        output_root=output_root,
        target_chunks=150,
    )
    manifest_path = Path(result["manifest_path"])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["schema"] = LEGACY_GENERATION_SCHEMA
    without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
    manifest["root_sha256"] = hashlib.sha256(canonical_json(without_root)).hexdigest()
    manifest_path.write_bytes(canonical_json(manifest) + b"\n")

    generations = list_selection_generations(output_root)
    assert len(generations) == 1
    assert generations[0]["contract_status"] == "superseded"


def test_selection_listing_elects_only_the_latest_matching_v2_generation_as_current(
    tmp_path, monkeypatch
) -> None:
    output_root = tmp_path / "generations"
    source_payloads = _selection_sources(tmp_path)
    sources = [
        SelectionSource(Path(item["path"]), item["title"], item["author"])
        for item in source_payloads
    ]
    first = create_selection_generation(sources=sources, output_root=output_root, target_chunks=150)
    time.sleep(1.1)
    second = create_selection_generation(
        sources=sources, output_root=output_root, target_chunks=150
    )

    from model_factory.mf0 import selection_service

    validation_calls = 0
    original_validate = selection_service.validate_selection_generation

    def counted_validate(manifest_path):
        nonlocal validation_calls
        validation_calls += 1
        return original_validate(manifest_path)

    monkeypatch.setattr(selection_service, "validate_selection_generation", counted_validate)

    generations = list_selection_generations(output_root)

    statuses = {item["generation_id"]: item["contract_status"] for item in generations}
    assert statuses[first["generation_id"]] == "superseded"
    assert statuses[second["generation_id"]] == "current"
    assert list(statuses.values()).count("current") == 1
    assert validation_calls == 2

    validation_calls = 0
    loaded = selection_service.get_selection_generation(
        output_root, second["generation_id"], require_current=True
    )
    assert loaded["contract_status"] == "current"
    assert validation_calls == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows extended-length path contract")
def test_selection_service_supports_a_long_windows_output_root(tmp_path) -> None:
    source_payloads = _selection_sources(tmp_path)
    sources = [
        SelectionSource(Path(item["path"]), item["title"], item["author"])
        for item in source_payloads
    ]
    first_long_component = "深" * 90
    long_anchor = tmp_path / first_long_component / ("层" * 90)
    output_root = long_anchor / "generations"
    assert len(str(output_root)) > 260

    try:
        result = create_selection_generation(
            sources=sources,
            output_root=output_root,
            target_chunks=150,
        )
        assert filesystem_path(Path(result["manifest_path"])).is_file()
        generations = list_selection_generations(output_root)
        assert [item["generation_id"] for item in generations] == [result["generation_id"]]
    finally:
        shutil.rmtree(filesystem_path(tmp_path / first_long_component), ignore_errors=True)
