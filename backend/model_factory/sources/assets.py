from __future__ import annotations

import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path

from model_factory.provenance import content_sha256

from .limits import DEFAULT_LIMITS, ImportLimits, require_original_size

_SAFE_SCOPE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_EXTENSIONS = {".txt": "txt", ".epub": "epub"}


@dataclass(frozen=True, slots=True)
class StoredAsset:
    source_format: str
    file_name: str
    relpath: str
    sha256: str
    byte_count: int


class ContentAddressedAssetStore:
    """Independent Model Factory CAS; it never opens Novel-Agent data or DBs."""

    def __init__(self, data_home: Path, limits: ImportLimits | None = None) -> None:
        self.data_home = data_home.expanduser().resolve()
        self.root = (self.data_home / "source-assets").resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.limits = limits or DEFAULT_LIMITS

    def put(self, scope_id: str, file_name: str, raw: bytes) -> StoredAsset:
        scope = self._scope(scope_id)
        suffix = Path(file_name).suffix.lower()
        try:
            source_format = _EXTENSIONS[suffix]
        except KeyError as error:
            raise ValueError("MF-1A CAS only accepts TXT and EPUB") from error
        require_original_size(raw, self.limits)
        digest = content_sha256(raw)
        target = scope / f"{digest}{suffix}"
        if target.exists():
            if content_sha256(target.read_bytes()) != digest:
                raise ValueError("content-addressed asset collision or corruption")
        else:
            part = scope / f".{uuid.uuid4().hex}.part"
            try:
                with part.open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                try:
                    os.rename(part, target)
                except FileExistsError:
                    if content_sha256(target.read_bytes()) != digest:
                        raise ValueError("content-addressed asset collision or corruption")
            finally:
                part.unlink(missing_ok=True)
        return StoredAsset(
            source_format=source_format,
            file_name=Path(file_name).name,
            relpath=target.relative_to(self.data_home).as_posix(),
            sha256=digest,
            byte_count=len(raw),
        )

    def read(self, scope_id: str, asset: StoredAsset) -> bytes:
        scope = self._scope(scope_id)
        path = (self.data_home / asset.relpath).resolve()
        if not path.is_relative_to(scope):
            raise ValueError("asset path escapes its source scope")
        raw = path.read_bytes()
        if len(raw) != asset.byte_count or content_sha256(raw) != asset.sha256:
            raise ValueError("stored source asset failed hash/size validation")
        return raw

    def remove_scope(self, scope_id: str) -> None:
        """Remove an unreferenced per-session CAS scope after a failed preflight.

        Callers own the database-reference check.  Scope IDs are constrained by
        ``_scope`` and the resolved directory must remain directly under the
        CAS root, so this cannot remove an arbitrary input path.
        """

        if not _SAFE_SCOPE.fullmatch(scope_id):
            raise ValueError("unsafe source scope ID")
        scope = (self.root / scope_id).resolve()
        if scope.parent != self.root or not scope.is_relative_to(self.root):
            raise ValueError("source scope escapes asset root")
        if scope.exists():
            shutil.rmtree(scope)

    def _scope(self, scope_id: str) -> Path:
        if not _SAFE_SCOPE.fullmatch(scope_id):
            raise ValueError("unsafe source scope ID")
        scope = (self.root / scope_id).resolve()
        if not scope.is_relative_to(self.root):
            raise ValueError("source scope escapes asset root")
        scope.mkdir(parents=True, exist_ok=True)
        resolved = scope.resolve()
        if not resolved.is_relative_to(self.root):
            raise ValueError("source scope resolves outside asset root")
        return resolved
