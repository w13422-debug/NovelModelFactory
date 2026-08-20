from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from model_factory.projects.errors import Mf1DataError
from model_factory.provenance import canonical_json_bytes, content_sha256


MAX_CANDIDATE_ASSET_BYTES = 8 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class CandidateAsset:
    relpath: str
    sha256: str
    byte_count: int


class CandidateAssetStore:
    """Small non-replacing CAS dedicated to candidate JSON artifacts."""

    def __init__(self, data_home: Path) -> None:
        self.data_home = data_home.expanduser().resolve()
        self.root = (self.data_home / "candidate-assets").resolve()

    def write_json(self, kind: str, value: object) -> CandidateAsset:
        return self.write_bytes(kind, canonical_json_bytes(value))

    def write_bytes(self, kind: str, raw: bytes) -> CandidateAsset:
        if kind not in {"raw", "parsed", "payload"}:
            raise ValueError("unsupported candidate asset kind")
        if len(raw) > MAX_CANDIDATE_ASSET_BYTES:
            raise Mf1DataError(
                "candidate_asset_too_large",
                "候选响应超过本地资产大小限制",
                status_code=422,
                details={"limit": MAX_CANDIDATE_ASSET_BYTES, "actual": len(raw)},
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
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass
            raise Mf1DataError("candidate_asset_write_failed", "无法写入候选本地资产") from error
        receipt = CandidateAsset(
            relpath=target.relative_to(self.data_home).as_posix(),
            sha256=digest,
            byte_count=len(raw),
        )
        self.read(receipt)
        return receipt

    def read(self, asset: CandidateAsset) -> bytes:
        path = self._path(asset.relpath)
        try:
            raw = path.read_bytes()
        except OSError as error:
            raise Mf1DataError("candidate_asset_unreadable", "无法读取候选本地资产") from error
        if len(raw) != asset.byte_count or content_sha256(raw) != asset.sha256:
            raise Mf1DataError("candidate_asset_hash_mismatch", "候选本地资产哈希校验失败")
        return raw

    def _path(self, relpath: str) -> Path:
        pure = PurePosixPath(relpath)
        if pure.is_absolute() or ".." in pure.parts or "\\" in relpath or ":" in relpath:
            raise Mf1DataError("candidate_asset_path_invalid", "候选本地资产路径无效")
        path = (self.data_home / Path(*pure.parts)).resolve()
        if not path.is_relative_to(self.root):
            raise Mf1DataError("candidate_asset_path_invalid", "候选本地资产路径无效")
        return path
