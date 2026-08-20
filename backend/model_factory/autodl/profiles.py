from __future__ import annotations

import ipaddress
import re
import shlex
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


HOST_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}")
SAFE_NAME_PATTERN = re.compile(r"[^\x00-\x1f\x7f]{1,80}")
FINGERPRINT_PATTERN = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
ALGORITHM_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9@._+-]{0,79}")


class AutoDLError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 422,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.details = details or {}


@dataclass(frozen=True, slots=True)
class ParsedSshCommand:
    host: str
    port: int
    username: str
    identity_file: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "identity_file": self.identity_file,
        }


@dataclass(frozen=True, slots=True)
class RemoteProfile:
    id: str
    name: str
    host: str
    port: int
    username: str
    auth_kind: str
    credential_ref: str | None
    identity_file: str | None
    known_hosts_relpath: str
    hostkey_algorithm: str | None
    hostkey_sha256: str | None
    hostkey_confirmed_at: str | None
    instance_marker: str | None
    enabled: bool
    revision: int
    created_at: str
    updated_at: str

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "RemoteProfile":
        return cls(
            id=str(row["id"]),
            name=str(row["name"]),
            host=str(row["host"]),
            port=int(row["port"]),
            username=str(row["username"]),
            auth_kind=str(row["auth_kind"]),
            credential_ref=str(row["credential_ref"]) if row["credential_ref"] else None,
            identity_file=str(row["identity_file"]) if row["identity_file"] else None,
            known_hosts_relpath=str(row["known_hosts_relpath"]),
            hostkey_algorithm=(str(row["hostkey_algorithm"]) if row["hostkey_algorithm"] else None),
            hostkey_sha256=str(row["hostkey_sha256"]) if row["hostkey_sha256"] else None,
            hostkey_confirmed_at=(
                str(row["hostkey_confirmed_at"]) if row["hostkey_confirmed_at"] else None
            ),
            instance_marker=str(row["instance_marker"]) if row["instance_marker"] else None,
            enabled=bool(row["enabled"]),
            revision=int(row["revision"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def public_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "host": self.host,
            "port": self.port,
            "username": self.username,
            "auth_kind": self.auth_kind,
            "has_credential": self.credential_ref is not None,
            "identity_file": self.identity_file,
            "known_hosts_relpath": self.known_hosts_relpath,
            "hostkey_algorithm": self.hostkey_algorithm,
            "hostkey_sha256": self.hostkey_sha256,
            "hostkey_confirmed_at": self.hostkey_confirmed_at,
            "instance_marker": self.instance_marker,
            "enabled": self.enabled,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _strip_windows_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
        return value[1:-1]
    return value


def _valid_host(host: str) -> bool:
    candidate = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        return bool(HOST_PATTERN.fullmatch(candidate)) and ".." not in candidate


def _validate_endpoint(host: str, port: int, username: str) -> None:
    if not _valid_host(host) or host.startswith("-"):
        raise AutoDLError("ssh_command_invalid", "SSH 主机名或 IP 地址无效")
    if not 1 <= port <= 65535:
        raise AutoDLError("ssh_command_invalid", "SSH 端口必须在 1 到 65535 之间")
    if not USERNAME_PATTERN.fullmatch(username) or username.startswith("-"):
        raise AutoDLError("ssh_command_invalid", "SSH 用户名无效")


def parse_ssh_command(command: str) -> ParsedSshCommand:
    if not command.strip() or any(ord(character) < 32 for character in command):
        raise AutoDLError("ssh_command_invalid", "SSH 命令为空或包含控制字符")
    try:
        tokens = [_strip_windows_quotes(token) for token in shlex.split(command, posix=False)]
    except ValueError as error:
        raise AutoDLError("ssh_command_invalid", "SSH 命令引号不完整") from error
    if not tokens or Path(tokens[0]).name.lower() not in {"ssh", "ssh.exe"}:
        raise AutoDLError("ssh_command_invalid", "只接受以 ssh 开头的连接命令")

    port = 22
    username_from_option: str | None = None
    identity_file: str | None = None
    destination: str | None = None
    seen_options: set[str] = set()
    index = 1
    while index < len(tokens):
        token = tokens[index]
        if token in {"-4", "-6", "-T"}:
            index += 1
            continue
        if token in {"-p", "-i", "-l"}:
            if token in seen_options:
                raise AutoDLError("ssh_command_invalid", f"SSH 选项 {token} 重复出现")
            seen_options.add(token)
            if index + 1 >= len(tokens):
                raise AutoDLError("ssh_command_invalid", f"SSH 选项 {token} 缺少参数")
            value = tokens[index + 1]
            if token == "-p":
                try:
                    port = int(value)
                except ValueError as error:
                    raise AutoDLError("ssh_command_invalid", "SSH 端口不是整数") from error
            elif token == "-i":
                if not value or any(ord(character) < 32 for character in value):
                    raise AutoDLError("ssh_command_invalid", "SSH 私钥路径无效")
                identity_file = value
            else:
                username_from_option = value
            index += 2
            continue
        if token.startswith("-"):
            raise AutoDLError(
                "ssh_command_unsupported_option",
                f"第一版不接受 SSH 选项：{token}",
            )
        if destination is not None:
            raise AutoDLError(
                "ssh_command_remote_command_forbidden", "禁止在连接命令后附加远程命令"
            )
        destination = token
        index += 1

    if destination is None:
        raise AutoDLError("ssh_command_invalid", "SSH 命令缺少 user@host")
    if destination.count("@") > 1:
        raise AutoDLError("ssh_command_invalid", "SSH 目标格式无效")
    if "@" in destination:
        username, host = destination.rsplit("@", 1)
        if username_from_option and username_from_option != username:
            raise AutoDLError("ssh_command_invalid", "SSH 用户名出现冲突")
    else:
        username = username_from_option or "root"
        host = destination
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    _validate_endpoint(host, port, username)
    return ParsedSshCommand(host=host, port=port, username=username, identity_file=identity_file)


def create_profile(
    connection: sqlite3.Connection,
    *,
    name: str,
    host: str,
    port: int,
    username: str,
    auth_kind: str,
    credential_ref: str | None,
    identity_file: str | None,
    profile_id: str | None = None,
) -> RemoteProfile:
    normalized_name = name.strip()
    if not SAFE_NAME_PATTERN.fullmatch(normalized_name):
        raise AutoDLError("profile_invalid", "实例名称必须是 1 到 80 个可见字符")
    _validate_endpoint(host, port, username)
    if auth_kind not in {"password", "private_key"}:
        raise AutoDLError("profile_invalid", "认证方式只能是 password 或 private_key")
    if auth_kind == "password" and (not credential_ref or identity_file):
        raise AutoDLError("profile_invalid", "密码认证必须保存凭据且不能指定私钥")
    if auth_kind == "private_key" and not identity_file:
        raise AutoDLError("profile_invalid", "私钥认证必须指定私钥文件")
    if auth_kind == "private_key":
        identity_path = Path(identity_file).expanduser()
        if any(ord(character) < 32 for character in identity_file) or not identity_path.is_file():
            raise AutoDLError("identity_file_missing", "指定的SSH私钥文件不存在")
    profile_id = profile_id or f"autodl-{uuid.uuid4().hex}"
    if not re.fullmatch(r"autodl-[0-9a-f]{32}", profile_id):
        raise AutoDLError("profile_invalid", "实例 ID 格式无效")
    known_hosts_relpath = f"ssh/known-hosts/{profile_id}"
    try:
        connection.execute(
            """
            INSERT INTO remote_instance_profile(
                id, name, host, port, username, auth_kind, credential_ref, identity_file,
                known_hosts_relpath
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                profile_id,
                normalized_name,
                host,
                port,
                username,
                auth_kind,
                credential_ref,
                identity_file,
                known_hosts_relpath,
            ),
        )
        connection.commit()
    except sqlite3.IntegrityError as error:
        raise AutoDLError("profile_conflict", "实例名称已经存在", status_code=409) from error
    return get_profile(connection, profile_id)


def get_profile(connection: sqlite3.Connection, profile_id: str) -> RemoteProfile:
    row = connection.execute(
        "SELECT * FROM remote_instance_profile WHERE id = ?", (profile_id,)
    ).fetchone()
    if row is None:
        raise AutoDLError("profile_not_found", "AutoDL 实例配置不存在", status_code=404)
    return RemoteProfile.from_row(row)


def list_profiles(connection: sqlite3.Connection) -> list[RemoteProfile]:
    return [
        RemoteProfile.from_row(row)
        for row in connection.execute(
            "SELECT * FROM remote_instance_profile ORDER BY created_at DESC, id DESC"
        )
    ]


def confirm_host_key(
    connection: sqlite3.Connection,
    profile_id: str,
    *,
    algorithm: str,
    fingerprint: str,
) -> RemoteProfile:
    if not ALGORITHM_PATTERN.fullmatch(algorithm) or not FINGERPRINT_PATTERN.fullmatch(fingerprint):
        raise AutoDLError("host_key_invalid", "主机指纹格式无效")
    current = get_profile(connection, profile_id)
    if current.hostkey_sha256 is not None:
        if current.hostkey_algorithm == algorithm and current.hostkey_sha256 == fingerprint:
            return current
        raise AutoDLError(
            "host_key_changed",
            "已确认的主机指纹发生变化，当前版本禁止覆盖，请新建实例配置",
            status_code=409,
        )
    confirmed_at = datetime.now(UTC).isoformat()
    cursor = connection.execute(
        """
        UPDATE remote_instance_profile
        SET hostkey_algorithm = ?, hostkey_sha256 = ?, hostkey_confirmed_at = ?,
            revision = revision + 1, updated_at = ?
        WHERE id = ? AND hostkey_sha256 IS NULL
        """,
        (algorithm, fingerprint, confirmed_at, confirmed_at, profile_id),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        raise AutoDLError("host_key_conflict", "主机指纹确认发生并发冲突", status_code=409)
    connection.commit()
    return get_profile(connection, profile_id)


def bind_instance_marker(
    connection: sqlite3.Connection, profile_id: str, marker: str
) -> RemoteProfile:
    if not re.fullmatch(r"[0-9a-f]{32}", marker):
        raise AutoDLError("instance_marker_invalid", "远端实例标记格式无效")
    current = get_profile(connection, profile_id)
    if current.instance_marker is not None:
        if current.instance_marker != marker:
            raise AutoDLError(
                "instance_marker_mismatch",
                "远端实例标记与本机记录不一致",
                status_code=409,
            )
        return current
    now = datetime.now(UTC).isoformat()
    cursor = connection.execute(
        """
        UPDATE remote_instance_profile
        SET instance_marker = ?, revision = revision + 1, updated_at = ?
        WHERE id = ? AND instance_marker IS NULL
        """,
        (marker, now, profile_id),
    )
    if cursor.rowcount != 1:
        connection.rollback()
        raise AutoDLError(
            "instance_marker_conflict", "远端实例标记绑定发生并发冲突", status_code=409
        )
    connection.commit()
    return get_profile(connection, profile_id)
