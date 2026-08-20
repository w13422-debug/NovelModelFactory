from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from model_factory.provenance import canonical_json_bytes, content_sha256

from .errors import TeacherError


MAX_TEACHER_ASSET_BYTES = 8 * 1024 * 1024
_KINDS = {
    "catalog",
    "request",
    "raw",
    "parsed",
    "filtered",
    "validator",
    "review",
    "error",
}


@dataclass(frozen=True, slots=True)
class TeacherAsset:
    relpath: str
    sha256: str
    byte_count: int


class TeacherAssetStore:
    """Non-replacing content-addressed storage for MF-3 receipts."""

    def __init__(self, data_home: Path) -> None:
        self.data_home = data_home.expanduser().resolve()
        self.root = (self.data_home / "teacher-assets").resolve()

    def write_json(self, kind: str, value: object) -> TeacherAsset:
        return self.write_bytes(kind, canonical_json_bytes(value))

    def write_bytes(self, kind: str, raw: bytes) -> TeacherAsset:
        if kind not in _KINDS:
            raise ValueError("unsupported teacher asset kind")
        if len(raw) > MAX_TEACHER_ASSET_BYTES:
            raise TeacherError(
                "teacher_asset_too_large",
                "教师收据超过本地资产大小限制",
                status_code=422,
                details={"limit": MAX_TEACHER_ASSET_BYTES, "actual": len(raw)},
            )
        digest = content_sha256(raw)
        target = self.root / kind / digest[:2] / f"{digest}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            with target.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        except FileExistsError:
            pass
        except OSError as error:
            target.unlink(missing_ok=True)
            raise TeacherError("teacher_asset_write_failed", "无法写入教师本地资产") from error
        receipt = TeacherAsset(
            relpath=target.relative_to(self.data_home).as_posix(),
            sha256=digest,
            byte_count=len(raw),
        )
        self.read(receipt)
        return receipt

    def read(self, asset: TeacherAsset) -> bytes:
        path = self._path(asset.relpath)
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise TeacherError("teacher_asset_unreadable", "无法读取教师本地资产") from error
        if len(raw) != asset.byte_count or content_sha256(raw) != asset.sha256:
            raise TeacherError("teacher_asset_hash_mismatch", "教师本地资产哈希校验失败")
        return raw

    def read_canonical_source(
        self,
        relpath: str,
        *,
        expected_sha256: str,
        expected_codepoints: int,
    ) -> str:
        """Read one authoritative UTF-8 source without newline translation."""

        pure = PurePosixPath(relpath)
        if pure.is_absolute() or ".." in pure.parts or "\\" in relpath or ":" in relpath:
            raise TeacherError("source_asset_path_invalid", "来源 canonical 资产路径无效")
        path = (self.data_home / Path(*pure.parts)).resolve()
        source_root = (self.data_home / "source-assets").resolve()
        if not path.is_relative_to(source_root):
            raise TeacherError("source_asset_path_invalid", "来源 canonical 资产路径无效")
        try:
            raw = path.read_bytes()
            text = raw.decode("utf-8", errors="strict")
        except (OSError, UnicodeDecodeError) as error:
            raise TeacherError(
                "source_asset_unreadable", "无法读取来源 canonical UTF-8 资产"
            ) from error
        if content_sha256(raw) != expected_sha256 or len(text) != expected_codepoints:
            raise TeacherError("source_asset_hash_mismatch", "来源 canonical 资产校验失败")
        return text

    def _path(self, relpath: str) -> Path:
        pure = PurePosixPath(relpath)
        if pure.is_absolute() or ".." in pure.parts or "\\" in relpath or ":" in relpath:
            raise TeacherError("teacher_asset_path_invalid", "教师本地资产路径无效")
        path = (self.data_home / Path(*pure.parts)).resolve()
        if not path.is_relative_to(self.root):
            raise TeacherError("teacher_asset_path_invalid", "教师本地资产路径无效")
        return path
