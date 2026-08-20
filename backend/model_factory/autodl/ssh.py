from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import posixpath
import re
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Protocol

import paramiko

from model_factory.autodl.profiles import AutoDLError, RemoteProfile


REMOTE_ROOT = "/root/autodl-tmp/novel-model-factory-v1"
INSTANCE_MARKER_PATH = f"{REMOTE_ROOT}/instance.json"


@dataclass(frozen=True, slots=True)
class HostKeyProbe:
    algorithm: str
    fingerprint: str
    key_base64: str

    @classmethod
    def from_key(cls, key: paramiko.PKey) -> "HostKeyProbe":
        digest = base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode("ascii")
        return cls(
            algorithm=key.get_name(),
            fingerprint=f"SHA256:{digest.rstrip('=')}",
            key_base64=key.get_base64(),
        )


@dataclass(frozen=True, slots=True)
class ExecResult:
    exit_code: int
    stdout: bytes
    stderr: bytes


class RemoteSession(Protocol):
    def read_bytes(self, path: str) -> bytes: ...

    def stat_size(self, path: str) -> int: ...

    def read_range(self, path: str, offset: int, length: int) -> bytes: ...

    def exists(self, path: str, *, after_launch: bool = False) -> bool: ...

    def mkdir_p(self, path: str) -> None: ...

    def write_exclusive(self, path: str, data: bytes) -> None: ...

    def run(self, command: str, *, timeout: float) -> ExecResult: ...

    def close(self) -> None: ...


class SshBackend(Protocol):
    def probe_host_key(self, profile: RemoteProfile) -> HostKeyProbe: ...

    def connect(
        self,
        profile: RemoteProfile,
        *,
        secret: str | None,
        known_hosts_path: Path,
    ) -> RemoteSession: ...


def endpoint_name(profile: RemoteProfile) -> str:
    return profile.host if profile.port == 22 else f"[{profile.host}]:{profile.port}"


def _classify_transport_error(error: BaseException, *, after_launch: bool = False) -> AutoDLError:
    if isinstance(error, paramiko.BadHostKeyException):
        return AutoDLError(
            "host_key_changed",
            "远端主机指纹与已确认记录不一致",
            status_code=409,
        )
    if isinstance(error, (paramiko.AuthenticationException, paramiko.PasswordRequiredException)):
        return AutoDLError("ssh_auth_failed", "SSH 认证失败", status_code=401)
    if isinstance(error, (socket.timeout, TimeoutError)):
        return AutoDLError(
            "remote_unknown" if after_launch else "ssh_timeout",
            "SSH 命令执行超时，远端状态需要重新核对"
            if after_launch
            else "SSH 连接超时",
            status_code=504,
        )
    if isinstance(error, (socket.gaierror, ConnectionRefusedError, NoRouteToHostError)):
        return AutoDLError("ssh_unreachable", "无法连接 AutoDL SSH 地址", status_code=502)
    if isinstance(error, (EOFError, OSError, paramiko.SSHException)):
        return AutoDLError(
            "remote_unknown" if after_launch else "ssh_unreachable",
            "SSH 连接中断，远端状态需要重新核对" if after_launch else "SSH 连接失败",
            status_code=502,
        )
    return AutoDLError(
        "remote_unknown" if after_launch else "ssh_unreachable",
        "远端状态未知" if after_launch else "SSH 操作失败",
        status_code=502,
    )


class NoRouteToHostError(OSError):
    """Marker used only for consistent exception classification in tests/adapters."""


class ParamikoRemoteSession:
    def __init__(self, client: paramiko.SSHClient) -> None:
        self._client = client
        self._sftp = client.open_sftp()

    @staticmethod
    def _safe_remote_path(path: str) -> str:
        normalized = posixpath.normpath(path)
        if normalized != REMOTE_ROOT and not normalized.startswith(f"{REMOTE_ROOT}/"):
            raise AutoDLError("remote_path_invalid", "远端路径越过 Model Factory 工作目录")
        return normalized

    def read_bytes(self, path: str) -> bytes:
        safe = self._safe_remote_path(path)
        try:
            with self._sftp.open(safe, "rb") as handle:
                return bytes(handle.read())
        except Exception as error:
            raise _classify_transport_error(error, after_launch=True) from error

    def stat_size(self, path: str) -> int:
        safe = self._safe_remote_path(path)
        try:
            size = self._sftp.stat(safe).st_size
            if not isinstance(size, int) or isinstance(size, bool) or size < 0:
                raise OSError("remote file has no valid size")
            return size
        except Exception as error:
            raise _classify_transport_error(error, after_launch=True) from error

    def read_range(self, path: str, offset: int, length: int) -> bytes:
        if (
            not isinstance(offset, int)
            or isinstance(offset, bool)
            or offset < 0
            or not isinstance(length, int)
            or isinstance(length, bool)
            or length <= 0
        ):
            raise ValueError("offset must be non-negative and length must be positive")
        safe = self._safe_remote_path(path)
        try:
            with self._sftp.open(safe, "rb") as handle:
                handle.seek(offset)
                return bytes(handle.read(length))
        except Exception as error:
            raise _classify_transport_error(error, after_launch=True) from error

    def exists(self, path: str, *, after_launch: bool = False) -> bool:
        safe = self._safe_remote_path(path)
        try:
            self._sftp.stat(safe)
            return True
        except FileNotFoundError:
            return False
        except OSError as error:
            if getattr(error, "errno", None) == 2:
                return False
            raise _classify_transport_error(error, after_launch=after_launch) from error
        except Exception as error:
            raise _classify_transport_error(error, after_launch=after_launch) from error

    def mkdir_p(self, path: str) -> None:
        safe = self._safe_remote_path(path)
        current = ""
        for part in PurePosixPath(safe).parts:
            if part == "/":
                current = "/"
                continue
            current = posixpath.join(current, part)
            try:
                self._sftp.stat(current)
            except OSError as error:
                if getattr(error, "errno", None) != 2:
                    raise _classify_transport_error(error) from error
                try:
                    self._sftp.mkdir(current)
                except OSError as mkdir_error:
                    # A parallel controller may have created it between stat and mkdir.
                    try:
                        self._sftp.stat(current)
                    except OSError:
                        raise _classify_transport_error(mkdir_error) from mkdir_error

    def write_exclusive(self, path: str, data: bytes) -> None:
        safe = self._safe_remote_path(path)
        self.mkdir_p(posixpath.dirname(safe))
        try:
            with self._sftp.open(safe, "x") as handle:
                handle.write(data)
                handle.flush()
        except OSError as error:
            if getattr(error, "errno", None) == errno.EEXIST:
                raise AutoDLError(
                    "remote_write_conflict", "远端不可变文件已存在", status_code=409
                ) from error
            # OpenSSH SFTP v3 commonly reports O_EXCL collisions as the generic
            # SSH_FX_FAILURE, which Paramiko exposes without errno.  A successful
            # stat after the failed exclusive open is the only reliable adapter-
            # level evidence that this is a replay race rather than transport loss.
            try:
                self._sftp.stat(safe)
            except OSError:
                pass
            else:
                raise AutoDLError(
                    "remote_write_conflict", "远端不可变文件已存在", status_code=409
                ) from error
            raise _classify_transport_error(error) from error
        except Exception as error:
            raise _classify_transport_error(error) from error

    def run(self, command: str, *, timeout: float) -> ExecResult:
        channel: paramiko.Channel | None = None
        try:
            deadline = time.monotonic() + timeout
            transport = self._client.get_transport()
            if transport is None or not transport.is_active():
                raise paramiko.SSHException("SSH transport is not active")
            channel = transport.open_session(timeout=max(0.001, deadline - time.monotonic()))
            channel.settimeout(max(0.001, deadline - time.monotonic()))
            request_done = threading.Event()
            request_error: list[BaseException] = []

            def request_exec() -> None:
                try:
                    channel.exec_command(command)
                except BaseException as error:  # forwarded on the request thread
                    request_error.append(error)
                finally:
                    request_done.set()

            request_thread = threading.Thread(
                target=request_exec,
                name="model-factory-paramiko-exec-request",
                daemon=True,
            )
            request_thread.start()
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not request_done.wait(remaining):
                channel.close()
                raise socket.timeout("remote exec request deadline exceeded")
            if request_error:
                raise request_error[0]
            stdout_chunks: list[bytes] = []
            stderr_chunks: list[bytes] = []
            while True:
                while channel.recv_ready():
                    if time.monotonic() >= deadline:
                        raise socket.timeout(
                            "remote command deadline exceeded while reading stdout"
                        )
                    stdout_chunks.append(channel.recv(65536))
                while channel.recv_stderr_ready():
                    if time.monotonic() >= deadline:
                        raise socket.timeout(
                            "remote command deadline exceeded while reading stderr"
                        )
                    stderr_chunks.append(channel.recv_stderr(65536))
                if channel.exit_status_ready():
                    while channel.recv_ready():
                        stdout_chunks.append(channel.recv(65536))
                    while channel.recv_stderr_ready():
                        stderr_chunks.append(channel.recv_stderr(65536))
                    exit_code = channel.recv_exit_status()
                    return ExecResult(
                        exit_code=exit_code,
                        stdout=b"".join(stdout_chunks),
                        stderr=b"".join(stderr_chunks),
                    )
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout("remote command deadline exceeded")
                time.sleep(min(0.05, remaining))
        except Exception as error:
            if channel is not None:
                channel.close()
            raise _classify_transport_error(error, after_launch=True) from error

    def close(self) -> None:
        try:
            self._sftp.close()
        finally:
            self._client.close()


class ParamikoSshBackend:
    def __init__(self, *, connect_timeout: float = 12.0, command_timeout: float = 180.0) -> None:
        self.connect_timeout = connect_timeout
        self.command_timeout = command_timeout

    def probe_host_key(self, profile: RemoteProfile) -> HostKeyProbe:
        sock: socket.socket | None = None
        transport: paramiko.Transport | None = None
        try:
            sock = socket.create_connection((profile.host, profile.port), self.connect_timeout)
            transport = paramiko.Transport(sock)
            transport.banner_timeout = self.connect_timeout
            transport.start_client(timeout=self.connect_timeout)
            return HostKeyProbe.from_key(transport.get_remote_server_key())
        except Exception as error:
            raise _classify_transport_error(error) from error
        finally:
            if transport is not None:
                transport.close()
            elif sock is not None:
                sock.close()

    def connect(
        self,
        profile: RemoteProfile,
        *,
        secret: str | None,
        known_hosts_path: Path,
    ) -> ParamikoRemoteSession:
        verify_known_host(profile, known_hosts_path)
        client = paramiko.SSHClient()
        client.load_host_keys(str(known_hosts_path))
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
        connect_arguments: dict[str, Any] = {
            "hostname": profile.host,
            "port": profile.port,
            "username": profile.username,
            "timeout": self.connect_timeout,
            "banner_timeout": self.connect_timeout,
            "auth_timeout": self.connect_timeout,
            "allow_agent": False,
            "look_for_keys": False,
        }
        if profile.auth_kind == "password":
            connect_arguments["password"] = secret
        else:
            connect_arguments["key_filename"] = profile.identity_file
            connect_arguments["passphrase"] = secret
        try:
            client.connect(**connect_arguments)
            transport = client.get_transport()
            if transport is None or not transport.is_active():
                raise paramiko.SSHException("SSH transport is not active")
            actual = HostKeyProbe.from_key(transport.get_remote_server_key())
            if (
                actual.algorithm != profile.hostkey_algorithm
                or actual.fingerprint != profile.hostkey_sha256
            ):
                raise AutoDLError(
                    "host_key_changed",
                    "认证连接返回了不同的主机指纹",
                    status_code=409,
                )
            transport.set_keepalive(20)
            return ParamikoRemoteSession(client)
        except AutoDLError:
            client.close()
            raise
        except Exception as error:
            client.close()
            raise _classify_transport_error(error) from error


def write_confirmed_host_key(
    known_hosts_path: Path, profile: RemoteProfile, probe: HostKeyProbe
) -> None:
    known_hosts_path.parent.mkdir(parents=True, exist_ok=True)
    endpoint = endpoint_name(profile)
    keys = paramiko.HostKeys()
    if known_hosts_path.is_file():
        try:
            keys.load(str(known_hosts_path))
        except (OSError, paramiko.SSHException) as error:
            raise AutoDLError(
                "known_hosts_invalid", "本机 known_hosts 文件损坏", status_code=409
            ) from error
    existing = keys.lookup(endpoint)
    if existing:
        for algorithm, key in existing.items():
            current = HostKeyProbe.from_key(key)
            if algorithm != probe.algorithm or current.fingerprint != probe.fingerprint:
                raise AutoDLError(
                    "host_key_changed",
                    "本机 known_hosts 已记录另一枚主机指纹",
                    status_code=409,
                )
    try:
        key = paramiko.PKey.from_type_string(
            probe.algorithm, base64.b64decode(probe.key_base64.encode("ascii"))
        )
    except Exception as error:
        raise AutoDLError("host_key_invalid", "无法解析远端主机公钥") from error
    keys.add(endpoint, probe.algorithm, key)
    temporary = known_hosts_path.with_name(f".{known_hosts_path.name}.p-{uuid.uuid4().hex}")
    try:
        keys.save(str(temporary))
        with temporary.open("r+b") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, known_hosts_path)
    finally:
        temporary.unlink(missing_ok=True)


def verify_known_host(profile: RemoteProfile, known_hosts_path: Path) -> None:
    if not profile.hostkey_algorithm or not profile.hostkey_sha256:
        raise AutoDLError(
            "host_key_confirmation_required",
            "必须先确认远端主机指纹",
            status_code=409,
        )
    if not known_hosts_path.is_file():
        raise AutoDLError("known_hosts_missing", "本机 known_hosts 记录缺失", status_code=409)
    keys = paramiko.HostKeys(str(known_hosts_path))
    found = keys.lookup(endpoint_name(profile))
    key = found.get(profile.hostkey_algorithm) if found else None
    if key is None:
        raise AutoDLError(
            "known_hosts_mismatch", "本机 known_hosts 与数据库记录不一致", status_code=409
        )
    actual = HostKeyProbe.from_key(key)
    if actual.fingerprint != profile.hostkey_sha256:
        raise AutoDLError(
            "known_hosts_mismatch", "本机 known_hosts 与数据库记录不一致", status_code=409
        )


def ensure_instance_marker(session: RemoteSession, expected: str | None) -> str:
    if session.exists(INSTANCE_MARKER_PATH):
        try:
            payload = json.loads(session.read_bytes(INSTANCE_MARKER_PATH).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as error:
            raise AutoDLError(
                "instance_marker_invalid", "远端实例标记文件损坏", status_code=409
            ) from error
        if not isinstance(payload, dict):
            raise AutoDLError(
                "instance_marker_invalid", "远端实例标记文件格式错误", status_code=409
            )
        marker = payload.get("marker")
        if (
            payload.get("schema") != "model-factory-autodl-instance/v1"
            or not isinstance(marker, str)
            or re.fullmatch(r"[0-9a-f]{32}", marker) is None
        ):
            raise AutoDLError(
                "instance_marker_invalid", "远端实例标记文件格式错误", status_code=409
            )
    else:
        if expected is not None:
            raise AutoDLError(
                "instance_marker_mismatch",
                "已绑定实例的远端标记文件消失，拒绝自动重建",
                status_code=409,
            )
        marker = uuid.uuid4().hex
        rendered = (
            json.dumps(
                {
                    "schema": "model-factory-autodl-instance/v1",
                    "marker": marker,
                    "created_at": datetime.now(UTC).isoformat(),
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        session.write_exclusive(INSTANCE_MARKER_PATH, rendered)
    if expected is not None and marker != expected:
        raise AutoDLError(
            "instance_marker_mismatch",
            "远端实例标记与本机记录不一致",
            status_code=409,
        )
    return marker
