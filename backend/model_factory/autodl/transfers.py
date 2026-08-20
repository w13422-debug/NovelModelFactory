from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass
from pathlib import Path

from model_factory.autodl.profiles import AutoDLError
from model_factory.autodl.ssh import RemoteSession


DEFAULT_DOWNLOAD_CHUNK_SIZE = 8 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class DownloadResult:
    path: Path
    size: int
    sha256: str
    resumed_from: int


def _valid_sha256(value: str) -> bool:
    return len(value) == 64 and all(character in "0123456789abcdef" for character in value)


def _hash_file(path: Path, chunk_size: int) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            size += len(chunk)
            digest.update(chunk)
    return size, digest.hexdigest()


def _matching_file(path: Path, expected_size: int, expected_sha256: str, chunk_size: int) -> bool:
    if not path.is_file() or path.stat().st_size != expected_size:
        return False
    return _hash_file(path, chunk_size) == (expected_size, expected_sha256)


def _publish_nonreplace(
    partial_path: Path,
    destination: Path,
    *,
    expected_size: int,
    expected_sha256: str,
    chunk_size: int,
) -> None:
    try:
        # Both names are siblings, so a hard-link is an atomic, same-filesystem
        # nonreplace publish on the supported Windows/NTFS target.
        os.link(partial_path, destination)
    except FileExistsError as error:
        if _matching_file(destination, expected_size, expected_sha256, chunk_size):
            partial_path.unlink(missing_ok=True)
            return
        raise AutoDLError(
            "artifact_publish_conflict",
            "本地产物路径已存在不同内容",
            status_code=409,
        ) from error
    partial_path.unlink()


def download_verified_file(
    session: RemoteSession,
    remote_path: str,
    destination: Path,
    *,
    expected_size: int,
    expected_sha256: str,
    chunk_size: int = DEFAULT_DOWNLOAD_CHUNK_SIZE,
) -> DownloadResult:
    """Resume one immutable remote file and publish it only after full hash verification."""

    if not isinstance(expected_size, int) or isinstance(expected_size, bool) or expected_size < 0:
        raise ValueError("expected_size must be a non-negative integer")
    if not _valid_sha256(expected_sha256):
        raise ValueError("expected_sha256 must be a lowercase SHA-256 digest")
    if not isinstance(chunk_size, int) or isinstance(chunk_size, bool) or chunk_size <= 0:
        raise ValueError("chunk_size must be a positive integer")

    destination = Path(destination)
    if destination.exists():
        if _matching_file(destination, expected_size, expected_sha256, chunk_size):
            return DownloadResult(destination, expected_size, expected_sha256, expected_size)
        raise AutoDLError(
            "artifact_publish_conflict",
            "本地产物路径已存在不同内容",
            status_code=409,
        )

    remote_size = session.stat_size(remote_path)
    if remote_size != expected_size:
        raise AutoDLError(
            "artifact_remote_size_mismatch",
            "远端产物大小与冻结清单不一致",
            status_code=409,
            details={"expected_size": expected_size, "actual_size": remote_size},
        )

    destination.parent.mkdir(parents=True, exist_ok=True)
    partial_path = destination.with_name(f"{destination.name}.partial")
    if partial_path.exists() and not partial_path.is_file():
        raise AutoDLError(
            "artifact_partial_invalid",
            "断点文件不是普通文件",
            status_code=409,
        )
    resumed_from = partial_path.stat().st_size if partial_path.exists() else 0
    if resumed_from > expected_size:
        partial_path.unlink()
        resumed_from = 0

    digest = hashlib.sha256()
    if resumed_from:
        with partial_path.open("rb") as existing:
            while chunk := existing.read(chunk_size):
                digest.update(chunk)

    offset = resumed_from
    try:
        with partial_path.open("ab") as output:
            while offset < expected_size:
                requested = min(chunk_size, expected_size - offset)
                chunk = session.read_range(remote_path, offset, requested)
                if len(chunk) != requested:
                    raise AutoDLError(
                        "artifact_remote_read_truncated",
                        "远端产物分块读取提前结束",
                        status_code=502,
                        details={
                            "offset": offset,
                            "expected_bytes": requested,
                            "actual_bytes": len(chunk),
                        },
                    )
                output.write(chunk)
                digest.update(chunk)
                offset += len(chunk)
            output.flush()
            os.fsync(output.fileno())
    except BaseException:
        # A successfully written prefix is intentionally retained for the next attempt.
        raise

    actual_sha256 = digest.hexdigest()
    if actual_sha256 != expected_sha256:
        # A complete but invalid partial can never make forward progress. Remove it so the next
        # attempt starts from a clean remote snapshot rather than repeating the same failure.
        partial_path.unlink(missing_ok=True)
        raise AutoDLError(
            "artifact_download_hash_mismatch",
            "下载产物的 SHA-256 与冻结清单不一致",
            status_code=409,
            details={"expected_sha256": expected_sha256, "actual_sha256": actual_sha256},
        )

    _publish_nonreplace(
        partial_path,
        destination,
        expected_size=expected_size,
        expected_sha256=expected_sha256,
        chunk_size=chunk_size,
    )
    return DownloadResult(destination, expected_size, expected_sha256, resumed_from)
