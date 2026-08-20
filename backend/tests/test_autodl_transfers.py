from __future__ import annotations

import hashlib
import io
import os
from pathlib import Path

import pytest

from model_factory.autodl.profiles import AutoDLError
from model_factory.autodl.ssh import REMOTE_ROOT, ParamikoRemoteSession
from model_factory.autodl.transfers import download_verified_file


REMOTE_ARTIFACT = f"{REMOTE_ROOT}/artifacts/model.gguf"


class MemoryRemoteSession:
    def __init__(self, content: bytes, *, fail_on_call: int | None = None) -> None:
        self.content = content
        self.fail_on_call = fail_on_call
        self.read_calls: list[tuple[int, int]] = []
        self.stat_calls = 0

    def stat_size(self, path: str) -> int:
        assert path == REMOTE_ARTIFACT
        self.stat_calls += 1
        return len(self.content)

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        assert path == REMOTE_ARTIFACT
        self.read_calls.append((offset, length))
        if self.fail_on_call == len(self.read_calls):
            raise AutoDLError("remote_unknown", "fixture transport interruption")
        return self.content[offset : offset + length]


def _sha256(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def test_download_streams_chunks_and_nonreplace_publishes_verified_file(tmp_path: Path) -> None:
    content = bytes(range(251)) * 5
    session = MemoryRemoteSession(content)
    destination = tmp_path / "models" / "model.gguf"

    result = download_verified_file(
        session,
        REMOTE_ARTIFACT,
        destination,
        expected_size=len(content),
        expected_sha256=_sha256(content),
        chunk_size=257,
    )

    assert result.path == destination
    assert result.size == len(content)
    assert result.sha256 == _sha256(content)
    assert result.resumed_from == 0
    assert destination.read_bytes() == content
    assert not destination.with_name("model.gguf.partial").exists()
    assert session.read_calls == [
        (offset, min(257, len(content) - offset)) for offset in range(0, len(content), 257)
    ]


def test_interrupted_download_retains_prefix_and_next_attempt_resumes_by_partial_size(
    tmp_path: Path,
) -> None:
    content = b"0123456789" * 100
    destination = tmp_path / "model.gguf"
    first = MemoryRemoteSession(content, fail_on_call=3)

    with pytest.raises(AutoDLError, match="fixture transport interruption"):
        download_verified_file(
            first,
            REMOTE_ARTIFACT,
            destination,
            expected_size=len(content),
            expected_sha256=_sha256(content),
            chunk_size=128,
        )

    partial = destination.with_name("model.gguf.partial")
    assert partial.read_bytes() == content[:256]
    assert not destination.exists()

    resumed = MemoryRemoteSession(content)
    result = download_verified_file(
        resumed,
        REMOTE_ARTIFACT,
        destination,
        expected_size=len(content),
        expected_sha256=_sha256(content),
        chunk_size=128,
    )

    assert result.resumed_from == 256
    assert resumed.read_calls[0] == (256, 128)
    assert destination.read_bytes() == content
    assert not partial.exists()


def test_oversized_partial_is_discarded_before_restart(tmp_path: Path) -> None:
    content = b"fresh-content"
    destination = tmp_path / "model.gguf"
    partial = destination.with_name("model.gguf.partial")
    partial.write_bytes(b"stale-and-longer-than-expected")
    session = MemoryRemoteSession(content)

    result = download_verified_file(
        session,
        REMOTE_ARTIFACT,
        destination,
        expected_size=len(content),
        expected_sha256=_sha256(content),
        chunk_size=5,
    )

    assert result.resumed_from == 0
    assert session.read_calls[0] == (0, 5)
    assert destination.read_bytes() == content


def test_remote_size_or_completed_hash_mismatch_never_publishes(tmp_path: Path) -> None:
    content = b"remote-content"
    destination = tmp_path / "model.gguf"
    session = MemoryRemoteSession(content)

    with pytest.raises(AutoDLError) as wrong_size:
        download_verified_file(
            session,
            REMOTE_ARTIFACT,
            destination,
            expected_size=len(content) + 1,
            expected_sha256=_sha256(content),
            chunk_size=4,
        )
    assert wrong_size.value.code == "artifact_remote_size_mismatch"
    assert session.read_calls == []

    with pytest.raises(AutoDLError) as wrong_hash:
        download_verified_file(
            session,
            REMOTE_ARTIFACT,
            destination,
            expected_size=len(content),
            expected_sha256="0" * 64,
            chunk_size=4,
        )
    assert wrong_hash.value.code == "artifact_download_hash_mismatch"
    assert not destination.exists()
    assert not destination.with_name("model.gguf.partial").exists()


def test_existing_destination_is_idempotent_only_for_exact_identity(tmp_path: Path) -> None:
    content = b"already-downloaded"
    destination = tmp_path / "model.gguf"
    destination.write_bytes(content)
    session = MemoryRemoteSession(content)

    result = download_verified_file(
        session,
        REMOTE_ARTIFACT,
        destination,
        expected_size=len(content),
        expected_sha256=_sha256(content),
        chunk_size=3,
    )
    assert result.resumed_from == len(content)
    assert session.stat_calls == 0
    assert session.read_calls == []

    with pytest.raises(AutoDLError) as conflict:
        download_verified_file(
            session,
            REMOTE_ARTIFACT,
            destination,
            expected_size=len(content),
            expected_sha256="1" * 64,
            chunk_size=3,
        )
    assert conflict.value.code == "artifact_publish_conflict"
    assert destination.read_bytes() == content


def test_atomic_publish_race_accepts_identical_winner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = b"race-content"
    destination = tmp_path / "model.gguf"
    real_link = os.link

    def raced_link(source: Path, target: Path) -> None:
        Path(target).write_bytes(Path(source).read_bytes())
        real_link(source, target)

    monkeypatch.setattr(os, "link", raced_link)
    result = download_verified_file(
        MemoryRemoteSession(content),
        REMOTE_ARTIFACT,
        destination,
        expected_size=len(content),
        expected_sha256=_sha256(content),
        chunk_size=4,
    )

    assert result.sha256 == _sha256(content)
    assert destination.read_bytes() == content
    assert not destination.with_name("model.gguf.partial").exists()


def test_paramiko_session_exposes_bounded_stat_and_range_reads() -> None:
    content = b"abcdefghijklmnopqrstuvwxyz"

    class Handle(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    class Attributes:
        st_size = len(content)

    class Sftp:
        @staticmethod
        def stat(path: str) -> Attributes:
            assert path == REMOTE_ARTIFACT
            return Attributes()

        @staticmethod
        def open(path: str, mode: str) -> Handle:
            assert path == REMOTE_ARTIFACT
            assert mode == "rb"
            return Handle(content)

    session = object.__new__(ParamikoRemoteSession)
    session._sftp = Sftp()

    assert session.stat_size(REMOTE_ARTIFACT) == len(content)
    assert session.read_range(REMOTE_ARTIFACT, 5, 7) == b"fghijkl"
    with pytest.raises(ValueError):
        session.read_range(REMOTE_ARTIFACT, -1, 1)
    with pytest.raises(ValueError):
        session.read_range(REMOTE_ARTIFACT, 0, 0)
