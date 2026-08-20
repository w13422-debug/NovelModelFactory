from __future__ import annotations

import hashlib
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from model_factory.projects.errors import Mf1DataError
from model_factory.provenance import canonical_json_bytes


@dataclass(frozen=True, slots=True)
class ImmutableAsset:
    relpath: str
    sha256: str
    byte_count: int


def sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def canonical_line(value: object) -> bytes:
    return canonical_json_bytes(value) + b"\n"


def safe_child(root: Path, relpath: str) -> Path:
    pure = PurePosixPath(relpath)
    if (
        pure.is_absolute()
        or not pure.parts
        or any(part in {"", ".", ".."} for part in pure.parts)
        or "\\" in relpath
        or ":" in relpath
    ):
        raise Mf1DataError("training_dataset_asset_path_invalid", "数据集资产路径无效")
    base = root.resolve()
    path = base.joinpath(*pure.parts).resolve()
    if not path.is_relative_to(base):
        raise Mf1DataError("training_dataset_asset_path_invalid", "数据集资产路径越界")
    return path


class SampleRecordAssetStore:
    def __init__(self, data_home: Path) -> None:
        self.data_home = data_home.resolve()
        self.root = (self.data_home / "sample-record-assets").resolve()

    def write(self, value: object) -> ImmutableAsset:
        raw = canonical_json_bytes(value)
        digest = sha256(raw)
        path = self.root / digest[:2] / f"{digest}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with path.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            pass
        if path.read_bytes() != raw:
            raise Mf1DataError("sample_record_asset_conflict", "样本记录资产发生内容冲突")
        return ImmutableAsset(path.relative_to(self.data_home).as_posix(), digest, len(raw))

    def read(self, asset: ImmutableAsset) -> bytes:
        path = safe_child(self.data_home, asset.relpath)
        if not path.is_relative_to(self.root):
            raise Mf1DataError("sample_record_asset_path_invalid", "样本记录资产路径无效")
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise Mf1DataError("sample_record_asset_unreadable", "无法读取样本记录资产") from error
        if len(raw) != asset.byte_count or sha256(raw) != asset.sha256:
            raise Mf1DataError("sample_record_asset_hash_mismatch", "样本记录资产校验失败")
        return raw


class DatasetGenerationPublisher:
    """Publish a complete generation by one non-replacing directory rename."""

    def __init__(self, workspace_root: Path) -> None:
        self.workspace_root = workspace_root.resolve()

    def publish(self, project_relpath: str, dataset_id: str, files: dict[str, bytes]) -> Path:
        project_root = safe_child(self.workspace_root, project_relpath)
        parent = project_root / "training-datasets"
        parent.mkdir(parents=True, exist_ok=True)
        final = parent / dataset_id
        if final.exists():
            expected_paths = set(files)
            actual_paths = {
                path.relative_to(final).as_posix() for path in final.rglob("*") if path.is_file()
            }
            if actual_paths != expected_paths:
                raise Mf1DataError(
                    "training_dataset_generation_conflict",
                    "相同数据集 generation 已存在不同文件闭包",
                    status_code=409,
                )
            for relpath, expected in files.items():
                target = safe_child(final, relpath)
                if not target.is_file() or target.read_bytes() != expected:
                    raise Mf1DataError(
                        "training_dataset_generation_conflict",
                        "相同数据集 generation 已存在不同内容",
                        status_code=409,
                    )
            return final
        partial = parent / f".p-{uuid.uuid4().hex}"
        partial.mkdir()
        try:
            for relpath, raw in sorted(files.items()):
                target = safe_child(partial, relpath)
                target.parent.mkdir(parents=True, exist_ok=True)
                with target.open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
            partial.rename(final)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        return final
