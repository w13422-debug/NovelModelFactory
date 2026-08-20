from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest

from model_factory.mf0.contracts import (
    PROMPT_PATH,
    RESPONSE_SCHEMA_PATH,
    load_model_lock,
    load_selection_gate,
)
from model_factory.mf0.selection import (
    SelectionPreparationError,
    canonical_json,
    candidate_spans,
    load_source_set,
    prepare_selection_generation,
    validate_selection_generation,
)
from model_factory.mf0.novel_structure import (
    NovelStructureError,
    chapter_chunk_spans,
    detect_chapters,
)


def _write_source_set(tmp_path: Path) -> tuple[Path, Path]:
    source_root = tmp_path / "sources"
    source_root.mkdir()
    works = []
    for index in range(5):
        relative = f"作品{index + 1}.txt"
        text = "\n".join(
            f"## 第{chapter}章\n"
            + (f"作品{index + 1}人物作出决定，随后承担结果。\n" * 120).rstrip()
            for chapter in range(1, 51)
        )
        (source_root / relative).write_text(text, encoding="utf-8", newline="")
        works.append(
            {
                "work_id": f"work-{index + 1:02d}",
                "title": f"作品{index + 1}",
                "author": "测试作者",
                "path": relative,
                "encoding": "utf-8",
            }
        )
    spec = tmp_path / "source-set.json"
    spec.write_text(
        json.dumps(
            {
                "schema": "model-factory-mf0-source-set/v1",
                "generation_id": "unit-selection-001",
                "works": works,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return source_root, spec


def test_frozen_contracts_have_exact_roles_and_never_train_gate() -> None:
    lock = load_model_lock()
    gate = load_selection_gate()
    assert lock["default_candidate_id"] == "qwen25-7b-instruct"
    assert lock["challenger_candidate_id"] == "qwen3-8b-nonthinking"
    assert all(len(candidate["revision"]) == 40 for candidate in lock["candidates"])
    assert gate["partition"] == "model_selection"
    assert gate["training_eligibility"] == "never"
    assert gate["paired_bootstrap"]["unit"] == "work_id"
    assert gate["raw_output_contract"] == "book-atom-candidate/v1"
    assert gate["secondary_metrics"]["subject_accuracy"]["normalization"] == {
        "id": "zh-subject-mentions-exact/v1",
        "unit": "deduplicated_sorted_name_role_pairs",
        "name_operations": ["unicode_nfc", "strip_outer_unicode_whitespace"],
        "role_operations": ["exact_enum"],
        "alias_resolution": "disabled",
    }


def test_book_atom_candidate_contract_matches_the_frozen_v1_design() -> None:
    schema = json.loads(RESPONSE_SCHEMA_PATH.read_text(encoding="utf-8"))
    assert schema["$id"] == "novel-agent://schemas/book-atom-candidate/v1"
    assert schema["required"] == ["schema", "items"]
    assert schema["properties"]["schema"] == {"const": "book-atom-candidate/v1"}
    item = schema["properties"]["items"]["items"]
    assert set(item["required"]) == set(item["properties"])
    assert item["properties"]["atom_kind"]["enum"] == [
        "dialogue",
        "character_voice",
        "action",
        "signature_action",
        "decision",
        "promise",
        "concealment",
        "inner_monologue",
        "emotion",
        "relationship_change",
        "conflict",
        "setup",
        "foreshadow",
        "payoff",
        "suspense",
        "hook",
        "climax",
        "rhythm",
        "description",
        "scene_turn",
        "other",
    ]
    assert item["properties"]["subject_mentions"]["items"]["properties"]["role"][
        "enum"
    ] == ["speaker", "actor", "target", "observer"]
    forbidden = {
        "char_start",
        "char_end",
        "quote_sha256",
        "prompt_eligible",
        "promotion_authorized",
        "importance",
    }
    assert forbidden.isdisjoint(item["properties"])

    prompt = PROMPT_PATH.read_text(encoding="utf-8")
    assert '"schema":"book-atom-candidate/v1"' in prompt
    assert "paragraph_id_hint" in prompt
    assert "subject_mentions" in prompt
    assert all(name in prompt for name in forbidden)


def test_chunk_spans_are_exact_non_overlapping_source_slices() -> None:
    text = ("开端。人物行动，承诺会回来。\n" * 500).rstrip()
    spans = candidate_spans(text, target_chars=200, minimum_chars=100, maximum_chars=300)
    assert len(spans) > 10
    assert all(0 <= start < end <= len(text) for start, end in spans)
    assert all(first[1] <= second[0] for first, second in zip(spans, spans[1:], strict=False))
    assert all(text[start:end] == text[start:end].strip() for start, end in spans)


def test_source_set_rejects_probable_extension_a_mojibake(tmp_path) -> None:
    source_root, spec = _write_source_set(tmp_path)
    corrupted = "\n".join(
        f"## 第{chapter}章\n" + (("\u3400\u3401\u3402\u3403" * 900) + "。")
        for chapter in range(1, 6)
    )
    (source_root / "作品1.txt").write_text(corrupted, encoding="utf-8", newline="")

    with pytest.raises(SelectionPreparationError, match="probable.*mojibake|may be mojibake"):
        load_source_set(source_root, spec)


def test_structure_excludes_front_and_tail_matter_and_never_crosses_chapters() -> None:
    text = "\n".join(
        [
            "# 测试书",
            "# 版权信息",
            "不得进入正式选段。" * 600,
            "# 前言",
            "也不得进入正式选段。" * 600,
        ]
        + [
            f"## 第{chapter}章\n" + (f"第{chapter}章连续正文。\n" * 400).rstrip()
            for chapter in range(1, 6)
        ]
        + ["# 编辑后记", "不得进入正式选段。" * 600]
    )
    detector, chapters = detect_chapters(text, "work-structure")
    assert detector == "markdown_numbered"
    assert len(chapters) == 5
    assert chapters[0].heading_start_cp > text.index("# 前言")
    assert chapters[-1].body_end_cp == text.index("# 编辑后记")
    assert all(
        first.body_end_cp <= second.heading_start_cp
        for first, second in zip(chapters, chapters[1:])
    )


def test_structure_supports_bare_han_and_body_bracket_chapters() -> None:
    han_titles = [
        "一", "二", "三", "四", "五", "六", "七", "八", "九", "十",
        "十一", "十二", "十三", "十四", "十五", "十六", "十七", "十八", "十九", "二十",
    ]
    bare = "\n".join(
        f"## {title}\n" + ("连续正文。\n" * 300).rstrip()
        for title in han_titles
    )
    detector, chapters = detect_chapters(bare, "work-bare-han")
    assert detector == "markdown_bare_han"
    assert len(chapters) == 20

    bracketed = "\n".join(
        f"正文【{chapter:03d}】 标题\n" + ("连续正文。\n" * 300).rstrip()
        for chapter in range(1, 25)
    )
    detector, chapters = detect_chapters(bracketed, "work-bracketed")
    assert detector == "body_bracketed"
    assert len(chapters) == 24


def test_structure_recovers_a_reliable_later_title_prefix_run() -> None:
    text = "\n".join(
        [
            f"正文【{chapter:03d}】 标题\n" + ("连续正文。\n" * 300).rstrip()
            for chapter in range(1, 25)
        ]
        + ["正文 第25章", ("连续正文。\n" * 300).rstrip()]
        + [
            f"作品名【{chapter:03d}】 标题\n" + ("连续正文。\n" * 300).rstrip()
            for chapter in range(26, 50)
        ]
    )
    detector, chapters = detect_chapters(text, "work-alternate-prefix")
    assert detector == "body_bracketed"
    assert len(chapters) == 49
    assert chapters[24].sequence == 25
    assert chapters[-1].sequence == 49


def test_structure_excludes_chapter_tail_asides_and_raw_tail_headings() -> None:
    body = ("连续正文。\n" * 300).rstrip()
    text = "\n".join(
        [f"正文【{chapter:03d}】 标题\n{body}" for chapter in range(1, 25)]
        + [
            "正文【025】 标题",
            body,
            "－－－－－－题外话－－－－－－",
            "求月票和推广内容。" * 500,
            "作品名【番外】：不进入正文",
            "番外内容。" * 500,
        ]
    )
    _, chapters = detect_chapters(text, "work-tail-exclusions")
    assert chapters[-1].body_end_cp == text.index("－－－－－－题外话－－－－－－")
    assert all(
        "题外话" not in text[item.start_cp : item.end_cp]
        and "求月票" not in text[item.start_cp : item.end_cp]
        for chapter in chapters
        for item in chapter_chunk_spans(text, chapter)
    )


def test_structure_drops_watermarked_chunk_without_cleaning_source_text() -> None:
    body = "人物继续行动并承担结果。\n" * 260
    text = "".join(
        [
            "## 第1章 正文\n" + body,
            "## 第2章 正文\n" + body + "[阅读文字版，请上爬書網]\n" + body,
            "## 第3章 正文\n" + body,
        ]
    )
    _, chapters = detect_chapters(text, "work-watermark")
    chunks = [item for chapter in chapters for item in chapter_chunk_spans(text, chapter)]

    assert chunks
    assert all(
        "阅读文字版" not in text[item.start_cp : item.end_cp]
        and "爬書網" not in text[item.start_cp : item.end_cp]
        for item in chunks
    )


def test_structure_fails_closed_on_an_unbounded_final_chapter() -> None:
    text = "\n".join(
        [
            f"正文【{chapter:03d}】 标题\n" + ("连续正文。\n" * 300).rstrip()
            for chapter in range(1, 25)
        ]
        + ["正文【025】 标题", "无法证明边界的内容。" * 10_000]
    )
    with pytest.raises(NovelStructureError, match="unbounded final chapter region"):
        detect_chapters(text, "work-unbounded-tail")


def test_structure_fails_closed_without_reliable_chapters() -> None:
    with pytest.raises(NovelStructureError, match="refusing fixed-window fallback"):
        detect_chapters("没有任何可靠章节标题。" * 5000, "work-unmarked")


def test_prepare_selection_generation_freezes_200_exact_chunks(tmp_path) -> None:
    source_root, spec = _write_source_set(tmp_path)
    manifest_path = prepare_selection_generation(
        source_root=source_root,
        spec_path=spec,
        output_root=tmp_path / "generations",
        target_chunks=200,
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["state"] == "frozen"
    assert manifest["work_count"] == 5
    assert manifest["chunk_count"] == 200
    assert manifest["paragraph_count"] >= 200
    assert manifest["training_eligibility"] == "never"
    assert manifest["forbidden_uses"] == ["train", "validation", "evaluation_test", "few_shot"]
    assert len({chunk["chunk_id"] for chunk in manifest["chunks"]}) == 200
    assert all(chunk["partition"] == "model_selection" for chunk in manifest["chunks"])
    assert all(chunk["paragraph_ids"] for chunk in manifest["chunks"])
    assert set(manifest["contracts"]) == {
        "model_lock",
        "selection_gate",
        "response_schema",
        "prompt",
        "structure_policy",
        "source_set",
    }
    assert all(
        (manifest_path.parent / item["relpath"]).is_file()
        for item in manifest["contracts"].values()
    )

    work_by_id = {work["work_id"]: work for work in manifest["works"]}
    generation_dir = manifest_path.parent
    for chunk in manifest["chunks"]:
        decoded_asset = work_by_id[chunk["work_id"]]["decoded_utf8_asset"]["relpath"]
        source = (generation_dir / decoded_asset).read_text(encoding="utf-8")
        quote = (generation_dir / chunk["relpath"]).read_text(encoding="utf-8")
        assert source[chunk["start_cp"] : chunk["end_cp"]] == quote
        assert hashlib.sha256(quote.encode("utf-8")).hexdigest() == chunk["quote_sha256"]
        assert chunk["chapter_body_start_cp"] <= chunk["start_cp"]
        assert chunk["end_cp"] <= chunk["chapter_body_end_cp"]

    receipt = validate_selection_generation(manifest_path)
    assert receipt["status"] == "pass"
    assert receipt["work_count"] == 5
    assert receipt["chunk_count"] == 200

    with pytest.raises(SelectionPreparationError, match="cannot be replaced"):
        prepare_selection_generation(
            source_root=source_root,
            spec_path=spec,
            output_root=tmp_path / "generations",
            target_chunks=200,
        )

    policy_mutations = [
        (lambda item: item.__setitem__("forbidden_uses", ["train"]), "forbidden uses"),
        (
            lambda item: item["works"][0].__setitem__("training_eligibility", "train"),
            "work is not model-selection never-train",
        ),
        (
            lambda item: item["chunks"][0].__setitem__("partition", "train"),
            "chunk is not model-selection never-train",
        ),
        (
            lambda item: item.__setitem__("response_schema_sha256", "0" * 64),
            "frozen contract hash mismatch: response_schema",
        ),
    ]
    for mutate, message in policy_mutations:
        changed = deepcopy(manifest)
        mutate(changed)
        without_root = {key: value for key, value in changed.items() if key != "root_sha256"}
        changed["root_sha256"] = hashlib.sha256(canonical_json(without_root)).hexdigest()
        manifest_path.write_bytes(canonical_json(changed) + b"\n")
        with pytest.raises(SelectionPreparationError, match=message):
            validate_selection_generation(manifest_path)
    manifest_path.write_bytes(canonical_json(manifest) + b"\n")


def test_prepare_selection_generation_preserves_crlf_coordinate_space(tmp_path) -> None:
    source_root, spec = _write_source_set(tmp_path)
    for source_path in source_root.glob("*.txt"):
        text = source_path.read_text(encoding="utf-8")
        source_path.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))

    manifest_path = prepare_selection_generation(
        source_root=source_root,
        spec_path=spec,
        output_root=tmp_path / "generations",
        target_chunks=150,
    )
    manifest = json.loads(manifest_path.read_bytes().decode("utf-8"))
    generation_dir = manifest_path.parent
    work_by_id = {work["work_id"]: work for work in manifest["works"]}
    assert all(
        b"\r\n"
        in (
            generation_dir / work["decoded_utf8_asset"]["relpath"]
        ).read_bytes()
        for work in manifest["works"]
    )
    for chunk in manifest["chunks"]:
        source_bytes = (
            generation_dir
            / work_by_id[chunk["work_id"]]["decoded_utf8_asset"]["relpath"]
        ).read_bytes()
        source = source_bytes.decode("utf-8")
        quote = (generation_dir / chunk["relpath"]).read_bytes().decode("utf-8")
        assert source[chunk["start_cp"] : chunk["end_cp"]] == quote

    assert validate_selection_generation(manifest_path)["status"] == "pass"


def test_validation_rejects_tampered_chunk(tmp_path) -> None:
    source_root, spec = _write_source_set(tmp_path)
    manifest_path = prepare_selection_generation(
        source_root=source_root,
        spec_path=spec,
        output_root=tmp_path / "generations",
        target_chunks=150,
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    chunk_path = manifest_path.parent / manifest["chunks"][0]["relpath"]
    chunk_path.write_text("被篡改的内容", encoding="utf-8")
    with pytest.raises(SelectionPreparationError, match="hash mismatch"):
        validate_selection_generation(manifest_path)


def test_validation_rederives_nonempty_paragraph_envelope(tmp_path) -> None:
    source_root, spec = _write_source_set(tmp_path)
    manifest_path = prepare_selection_generation(
        source_root=source_root,
        spec_path=spec,
        output_root=tmp_path / "generations",
        target_chunks=150,
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    chunk = manifest["chunks"][0]
    input_path = manifest_path.parent / chunk["input_relpath"]
    payload = json.loads(input_path.read_text(encoding="utf-8"))
    payload["paragraphs"] = []
    input_bytes = canonical_json(payload) + b"\n"
    input_path.write_bytes(input_bytes)
    input_hash = hashlib.sha256(input_bytes).hexdigest()
    chunk["input_sha256"] = input_hash
    chunk["paragraph_ids"] = []
    # Rebind the modified member and root so this is not merely a hash-tamper test.
    for member in manifest["members"]:
        if member["relpath"] == chunk["input_relpath"]:
            member["sha256"] = input_hash
    manifest["paragraph_count"] = sum(len(item["paragraph_ids"]) for item in manifest["chunks"])
    without_root = {key: value for key, value in manifest.items() if key != "root_sha256"}
    manifest["root_sha256"] = hashlib.sha256(canonical_json(without_root)).hexdigest()
    manifest_path.write_bytes(canonical_json(manifest) + b"\n")
    with pytest.raises(SelectionPreparationError, match="paragraphs are missing"):
        validate_selection_generation(manifest_path)


def test_prepare_rejects_target_outside_preregistered_range(tmp_path) -> None:
    source_root, spec = _write_source_set(tmp_path)
    with pytest.raises(SelectionPreparationError, match="150..300"):
        prepare_selection_generation(
            source_root=source_root,
            spec_path=spec,
            output_root=tmp_path / "generations",
            target_chunks=149,
        )


def test_prepare_rejects_same_decoded_work_with_encoding_or_bom_difference(tmp_path) -> None:
    source_root = tmp_path / "sources"
    source_root.mkdir()
    shared = ("相同小说正文。人物采取行动。\n" * 6000).rstrip()
    works = []
    for index in range(5):
        path = source_root / f"work-{index}.txt"
        text = shared if index < 2 else (f"作品{index}。不同正文。\n" * 6000).rstrip()
        if index == 1:
            text = "\ufeff" + text
        path.write_text(text, encoding="utf-8", newline="")
        works.append(
            {
                "work_id": f"work-{index}",
                "title": f"作品{index}",
                "author": "作者",
                "path": path.name,
                "encoding": "utf-8",
            }
        )
    spec = tmp_path / "source-set.json"
    spec.write_text(
        json.dumps(
            {
                "schema": "model-factory-mf0-source-set/v1",
                "generation_id": "duplicate-identity-test",
                "works": works,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    with pytest.raises(SelectionPreparationError, match="normalized source identity"):
        prepare_selection_generation(
            source_root=source_root,
            spec_path=spec,
            output_root=tmp_path / "generations",
            target_chunks=150,
        )
