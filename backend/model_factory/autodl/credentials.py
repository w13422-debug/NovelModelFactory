from __future__ import annotations

import os
from typing import Any, Protocol

from model_factory.autodl.profiles import AutoDLError


SERVICE_NAME = "NovelAgentModelFactory"


class CredentialStore(Protocol):
    def put(self, profile_id: str, secret: str) -> str: ...

    def get(self, credential_ref: str) -> str: ...

    def delete(self, credential_ref: str) -> None: ...


class WindowsCredentialStore:
    """Fail-closed adapter for the real Windows Credential Manager keyring backend."""

    def __init__(self, *, backend: Any | None = None, platform_name: str | None = None) -> None:
        self._backend = backend
        self._platform_name = platform_name or os.name

    def _checked_backend(self) -> Any:
        if self._platform_name != "nt":
            raise AutoDLError(
                "credential_backend_unavailable",
                "仅允许使用 Windows Credential Manager 保存凭据",
                status_code=503,
            )
        backend = self._backend
        if backend is None:
            try:
                import keyring

                backend = keyring.get_keyring()
            except Exception as error:
                raise AutoDLError(
                    "credential_backend_unavailable",
                    "Windows Credential Manager 后端不可用",
                    status_code=503,
                ) from error
        backend_type = type(backend)
        if backend_type.__module__ != "keyring.backends.Windows" or not str(
            backend_type.__name__
        ).endswith("WinVaultKeyring"):
            raise AutoDLError(
                "credential_backend_unavailable",
                "检测到非 Windows Credential Manager 的 keyring 后端，已拒绝明文降级",
                status_code=503,
            )
        try:
            if float(getattr(backend, "priority", 0)) <= 0:
                raise ValueError("keyring backend priority is zero")
        except (TypeError, ValueError) as error:
            raise AutoDLError(
                "credential_backend_unavailable",
                "Windows Credential Manager 后端未启用",
                status_code=503,
            ) from error
        self._backend = backend
        return backend

    def backend_identity(self) -> str:
        """Return the validated backend type without reading or writing a credential."""
        backend = self._checked_backend()
        backend_type = type(backend)
        return f"{backend_type.__module__}.{backend_type.__name__}"

    @staticmethod
    def _account(profile_id: str) -> str:
        if profile_id.startswith("provider/"):
            return f"{profile_id}/api-key"
        return f"autodl/{profile_id}/ssh"

    def put(self, profile_id: str, secret: str) -> str:
        if not secret:
            raise AutoDLError("credential_missing", "认证凭据不能为空")
        backend = self._checked_backend()
        account = self._account(profile_id)
        try:
            backend.set_password(SERVICE_NAME, account, secret)
        except Exception as error:
            raise AutoDLError(
                "credential_write_failed", "无法写入 Windows Credential Manager", status_code=503
            ) from error
        return f"wincred:{account}"

    def get(self, credential_ref: str) -> str:
        prefix = "wincred:"
        if not credential_ref.startswith(prefix):
            raise AutoDLError("credential_ref_invalid", "凭据引用格式无效")
        account = credential_ref[len(prefix) :]
        backend = self._checked_backend()
        try:
            secret = backend.get_password(SERVICE_NAME, account)
        except Exception as error:
            raise AutoDLError(
                "credential_read_failed", "无法读取 Windows Credential Manager", status_code=503
            ) from error
        if not secret:
            raise AutoDLError("credential_missing", "Windows Credential Manager 中没有对应凭据")
        return str(secret)

    def delete(self, credential_ref: str) -> None:
        prefix = "wincred:"
        if not credential_ref.startswith(prefix):
            return
        backend = self._checked_backend()
        try:
            backend.delete_password(SERVICE_NAME, credential_ref[len(prefix) :])
        except Exception:
            # Rollback cleanup is best effort; never expose the secret or mask the original failure.
            return
