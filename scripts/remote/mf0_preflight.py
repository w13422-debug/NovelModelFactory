#!/usr/bin/env python3
from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib
import importlib.metadata
import json
import os
import platform
import re
import shutil
import socket
import ssl
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

try:
    import fcntl
except ImportError:  # pragma: no cover - the remote runner is Linux-only.
    fcntl = None

FIXED_RUNTIME_PACKAGES = {
    "torch": "2.6.0",
    "torchvision": "0.21.0",
    "torchaudio": "2.6.0",
    "transformers": "4.57.1",
    "datasets": "4.0.0",
    "accelerate": "1.11.0",
    "peft": "0.18.1",
    "trl": "0.24.0",
    "torchdata": "0.11.0",
    "bitsandbytes": "0.45.5",
    "cmake": "3.31.6",
}
FIXED_EXTRA_PACKAGES = {"safetensors": "0.8.0"}
FIXED_PREFLIGHT_PACKAGES = {**FIXED_RUNTIME_PACKAGES, **FIXED_EXTRA_PACKAGES}
PACKAGES = tuple(FIXED_PREFLIGHT_PACKAGES)
LOCAL_BUILD_VERSION_PACKAGES = {"torch", "torchvision", "torchaudio"}
RUN_ID_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{2,79}$")
NVCC_RELEASE_PATTERN = re.compile(r"\brelease\s+([0-9]+\.[0-9]+)\b", re.IGNORECASE)
FIXED_TOOLCHAIN_LOCK_SHA256 = (
    "5069af43f83809911b27ee84b0971709f30cf4ef83c542a6b42d60509b498ba9"
)
FIXED_REQUIREMENTS_LOCK_SHA256 = (
    "d2212169c10890ff11b4802334fcdc3024f8f87894c07c0a71f36af717eee1ec"
)
FIXED_MODEL_LOCK_SHA256 = (
    "f892b42cd51879826e8672b89ecb71df5ac3f503c88a396ac643bee59b5a0746"
)
FIXED_CUDA_TOOLKIT_MAJOR_MINOR = "12.4"
EXPECTED_TOOLCHAIN_LOCK_SHA256 = FIXED_TOOLCHAIN_LOCK_SHA256
EXPECTED_REQUIREMENTS_LOCK_SHA256 = FIXED_REQUIREMENTS_LOCK_SHA256


def _public_distribution_version(value: object) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return value.partition("+")[0]


SENSITIVE_QUERY_KEYS = {
    "access_token",
    "api_key",
    "auth",
    "key",
    "password",
    "signature",
    "token",
}
SENSITIVE_QUERY_MARKERS = (
    "accesskey",
    "apikey",
    "credential",
    "password",
    "secret",
    "signature",
    "token",
)
URL_PATTERN = re.compile(r"https?://[^\s]+", re.IGNORECASE)
HF_TOKEN_PATTERN = re.compile(r"\bhf_[A-Za-z0-9]{8,}\b")
NETWORK_SCHEMA = "model-factory-network-preflight/v1"
NETWORK_CHECK_IDS = (
    "git.llama_factory.revision",
    "git.llama_cpp.revision",
    "pypi.cmake.version",
    "hf.qwen25_7b.revision",
    "hf.qwen3_8b.revision",
)
NETWORK_STAGES = ("configuration", "dns", "tcp", "tls", "http_semantic")
MAX_SEMANTIC_BODY_BYTES = 4 * 1024 * 1024
REMOTE_ROOT = Path("/root/autodl-tmp/novel-model-factory-v1")


class InstanceBusyError(RuntimeError):
    """Raised when another phase owns the single remote instance slot."""


def redact_sensitive_text(value: str) -> str:
    """Remove URL credentials and common access tokens from diagnostic output."""

    def redact_url(match: re.Match[str]) -> str:
        raw = match.group(0)
        trailing = ""
        while raw and raw[-1] in ",;)]}":
            trailing = raw[-1] + trailing
            raw = raw[:-1]
        try:
            parsed = urlsplit(raw)
            host = parsed.hostname or ""
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            if parsed.port is not None:
                host = f"{host}:{parsed.port}"
            if parsed.username is not None or parsed.password is not None:
                host = f"***@{host}"

            def sensitive_key(key: str) -> bool:
                lowered = key.lower()
                compact = re.sub(r"[^a-z0-9]", "", lowered)
                return lowered in SENSITIVE_QUERY_KEYS or any(
                    marker in compact for marker in SENSITIVE_QUERY_MARKERS
                )

            query = urlencode(
                [
                    (key, "***" if sensitive_key(key) else item)
                    for key, item in parse_qsl(parsed.query, keep_blank_values=True)
                ]
            )
            fragment = parsed.fragment
            if "=" in fragment:
                fragment = urlencode(
                    [
                        (key, "***" if sensitive_key(key) else item)
                        for key, item in parse_qsl(fragment, keep_blank_values=True)
                    ]
                )
            elif fragment and sensitive_key(fragment):
                fragment = "***"
            return (
                urlunsplit((parsed.scheme, host, parsed.path, query, fragment))
                + trailing
            )
        except (TypeError, ValueError):
            return "<redacted-url>" + trailing

    return HF_TOKEN_PATTERN.sub("hf_***", URL_PATTERN.sub(redact_url, value))


def command(arguments: list[str], *, timeout: int = 20) -> dict[str, Any]:
    executable = shutil.which(arguments[0])
    if executable is None:
        return {
            "available": False,
            "argv": [redact_sensitive_text(item) for item in arguments],
            "exit_code": None,
            "stdout": "",
            "stderr": "",
        }
    try:
        result = subprocess.run(
            [executable, *arguments[1:]],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return {
            "available": True,
            "executable": executable,
            "argv": [redact_sensitive_text(item) for item in arguments],
            "exit_code": result.returncode,
            "stdout": redact_sensitive_text(result.stdout.strip()),
            "stderr": redact_sensitive_text(result.stderr.strip()),
        }
    except (OSError, subprocess.TimeoutExpired) as error:
        return {
            "available": True,
            "executable": executable,
            "argv": [redact_sensitive_text(item) for item in arguments],
            "exit_code": None,
            "stdout": "",
            "stderr": redact_sensitive_text(f"{type(error).__name__}: {error}"),
        }


def _canonical_sha256(value: object) -> str:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@contextlib.contextmanager
def _instance_lock():
    """Own the same non-blocking instance slot as every other remote phase."""

    if fcntl is None:
        raise RuntimeError("flock_unavailable")
    lock_path = REMOTE_ROOT / "locks" / "instance.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = lock_path.open("a+b")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise InstanceBusyError("instance_busy") from error
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def _safe_https_parts(value: str) -> tuple[str, str]:
    """Validate a credential-free HTTPS URL and return origin plus path."""

    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("unsafe_https_resource")
    host = parsed.hostname
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    if parsed.port is not None and parsed.port != 443:
        host = f"{host}:{parsed.port}"
    return f"https://{host}", parsed.path or "/"


def _safe_request_path(value: str) -> str:
    """Allow only the frozen Git smart-HTTP query; reject arbitrary query material."""

    parsed = urlsplit(value)
    if (
        not value.startswith("/")
        or parsed.fragment
        or (parsed.query and parsed.query != "service=git-upload-pack")
    ):
        raise ValueError("unsafe_request_path")
    return value


def _resource(
    *,
    check_id: str,
    kind: str,
    origin: str,
    path: str,
    path_template: str,
    expected: str,
    required: bool,
    probe: dict[str, Any] | None = None,
) -> dict[str, Any]:
    exact = {
        "id": check_id,
        "kind": kind,
        "origin": origin,
        "path": path,
        "expected": expected,
    }
    return {
        **exact,
        "probe": probe or {},
        "path_template": path_template,
        "required": required,
        "resource_sha256": _canonical_sha256(exact),
    }


def _load_network_resources(
    phase: str, toolchain_lock_path: Path | None, model_lock_path: Path | None
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    if phase not in {"host", "training"}:
        raise ValueError("network_phase_invalid")
    if toolchain_lock_path is None or model_lock_path is None:
        raise ValueError("network_lock_missing")
    toolchain_raw = toolchain_lock_path.read_bytes()
    model_raw = model_lock_path.read_bytes()
    toolchain_sha = hashlib.sha256(toolchain_raw).hexdigest()
    model_sha = hashlib.sha256(model_raw).hexdigest()
    if (
        toolchain_sha != FIXED_TOOLCHAIN_LOCK_SHA256
        or model_sha != FIXED_MODEL_LOCK_SHA256
    ):
        raise ValueError("network_lock_sha256_mismatch")
    toolchain = json.loads(toolchain_raw.decode("utf-8"))
    model = json.loads(model_raw.decode("utf-8"))
    components = toolchain["components"]
    candidates = {item["id"]: item for item in model["candidates"]}
    resources: list[dict[str, Any]] = []
    git_required = phase == "host"
    for check_id, component_id in (
        ("git.llama_factory.revision", "llama_factory"),
        ("git.llama_cpp.revision", "llama_cpp"),
    ):
        component = components[component_id]
        clone_origin, clone_path = _safe_https_parts(component["clone_url"])
        if clone_origin != "https://github.com":
            raise ValueError("unsupported_git_origin")
        repository_path = clone_path.removesuffix(".git").rstrip("/")
        revision = component["revision"]
        resources.append(
            _resource(
                check_id=check_id,
                kind="git_revision",
                origin=clone_origin,
                path=f"{repository_path}.git/info/refs?service=git-upload-pack",
                path_template=f"{repository_path}.git/info/refs?service=git-upload-pack",
                expected=revision,
                required=git_required,
                probe={
                    "repository_url": component["clone_url"],
                    "repository_path": repository_path,
                },
            )
        )
    package_name = "cmake"
    package_version = toolchain["runtime"]["required_packages"][package_name]
    resources.append(
        _resource(
            check_id="pypi.cmake.version",
            kind="pypi_wheel_download",
            origin="https://pypi.org",
            path=f"/pypi/{package_name}/{quote(package_version, safe='')}/json",
            path_template="/pypi/{package}/{version}/json -> files.pythonhosted.org/{wheel}",
            expected=package_version,
            required=phase == "host",
            probe={"package": package_name},
        )
    )
    for check_id, candidate_id in (
        ("hf.qwen25_7b.revision", "qwen25-7b-instruct"),
        ("hf.qwen3_8b.revision", "qwen3-8b-nonthinking"),
    ):
        candidate = candidates[candidate_id]
        repository = candidate["repository"]
        revision = candidate["revision"]
        resources.append(
            _resource(
                check_id=check_id,
                kind="hf_revision",
                origin="https://huggingface.co",
                path=f"/{repository}/resolve/{quote(revision, safe='')}/config.json",
                path_template=f"/{repository}/resolve/{{revision}}/config.json",
                expected=revision,
                required=True,
                probe={"repository": repository},
            )
        )
    if tuple(item["id"] for item in resources) != NETWORK_CHECK_IDS:
        raise ValueError("network_resource_set_invalid")
    scope = {
        "phase": phase,
        "toolchain_lock_sha256": toolchain_sha,
        "model_lock_sha256": model_sha,
        "model_candidate_scope": ["qwen25-7b-instruct", "qwen3-8b-nonthinking"],
        "resources": [
            {
                "id": item["id"],
                "required": item["required"],
                "resource_sha256": item["resource_sha256"],
            }
            for item in resources
        ],
    }
    return scope, resources


def _stage_map() -> dict[str, dict[str, Any]]:
    return {name: {"status": "not_run", "error_code": None} for name in NETWORK_STAGES}


def _http_error_code(status_code: int) -> str:
    return {
        401: "http_unauthorized",
        403: "http_forbidden",
        404: "http_not_found",
        405: "http_method_not_allowed",
        429: "http_rate_limited",
    }.get(status_code, "http_status_unexpected")


def _semantic_matches(
    resource: dict[str, Any], body: bytes, *, final_url: str
) -> bool:
    if resource["kind"] == "git_revision":
        prefix = b"001e# service=git-upload-pack\n"
        return body.startswith(prefix) and resource["expected"].encode() in body
    if resource["kind"] == "pypi_wheel_download":
        return (
            body.startswith(b"PK\x03\x04")
            and urlsplit(final_url).hostname == "files.pythonhosted.org"
        )
    if resource["kind"] == "hf_revision":
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return False
        parsed = urlsplit(final_url)
        return (
            isinstance(payload, dict)
            and parsed.scheme == "https"
            and parsed.hostname == "huggingface.co"
            and parsed.path.endswith("/config.json")
            and resource["expected"] in parsed.path
        )
    return False


def _pypi_wheel_url(resource: dict[str, Any], body: bytes) -> str | None:
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    info = payload.get("info") if isinstance(payload, dict) else None
    urls = payload.get("urls") if isinstance(payload, dict) else None
    if not isinstance(info, dict) or info.get("version") != resource["expected"]:
        return None
    if not isinstance(urls, list):
        return None
    for item in urls:
        if not isinstance(item, dict) or item.get("packagetype") != "bdist_wheel":
            continue
        filename = item.get("filename")
        url = item.get("url")
        if not isinstance(filename, str) or not filename.lower().endswith(".whl"):
            continue
        try:
            origin, path = _safe_https_parts(str(url))
        except ValueError:
            continue
        if origin == "https://files.pythonhosted.org":
            return origin + path
    return None


def _probe_resource(
    resource: dict[str, Any], *, timeout: float = 10.0
) -> dict[str, Any]:
    stages = _stage_map()
    check = {
        "id": resource["id"],
        "kind": resource["kind"],
        "required": resource["required"],
        "origin": None,
        "path_template": resource["path_template"],
        "resource_sha256": resource["resource_sha256"],
        "status": "fail",
        "failed_stage": "configuration",
        "stages": stages,
    }
    try:
        origin, _ = _safe_https_parts(resource["origin"])
        request_path = resource["path"]
        _safe_request_path(request_path)
        host = urlsplit(origin).hostname
        if not host:
            raise ValueError("origin_host_missing")
    except (TypeError, ValueError):
        stages["configuration"] = {
            "status": "fail",
            "error_code": "configuration_invalid",
        }
        return check
    check["origin"] = origin
    stages["configuration"] = {"status": "pass", "error_code": None}
    try:
        socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError:
        stages["dns"] = {"status": "fail", "error_code": "dns_unavailable"}
        check["failed_stage"] = "dns"
        return check
    stages["dns"] = {"status": "pass", "error_code": None}
    try:
        with socket.create_connection((host, 443), timeout=timeout):
            pass
    except OSError:
        stages["tcp"] = {"status": "fail", "error_code": "tcp_unreachable"}
        check["failed_stage"] = "tcp"
        return check
    stages["tcp"] = {"status": "pass", "error_code": None}
    try:
        context = ssl.create_default_context()
        with (
            socket.create_connection((host, 443), timeout=timeout) as raw_socket,
            context.wrap_socket(raw_socket, server_hostname=host),
        ):
            pass
    except (OSError, ssl.SSLError):
        stages["tls"] = {"status": "fail", "error_code": "tls_failed"}
        check["failed_stage"] = "tls"
        return check
    stages["tls"] = {"status": "pass", "error_code": None}
    urls = [origin + resource["path"]]
    if resource["kind"] == "git_revision":
        ls_remote = command(
            [
                "git",
                "ls-remote",
                "--exit-code",
                str(resource["probe"]["repository_url"]),
                "HEAD",
            ],
            timeout=max(timeout, 30.0),
        )
        if (
            not ls_remote.get("available")
            or ls_remote.get("exit_code") != 0
            or str(resource["expected"]) not in str(ls_remote.get("stdout", ""))
        ):
            stages["http_semantic"] = {
                "status": "fail",
                "error_code": "git_revision_unreachable",
            }
            check["failed_stage"] = "http_semantic"
            return check
    request = Request(
        urls[0],
        method="GET",
        headers={
            "Accept": "application/json, application/x-git-upload-pack-advertisement;q=0.9",
            "User-Agent": "Novel-Model-Factory/1",
        },
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            status_code = int(response.status)
            body = response.read(MAX_SEMANTIC_BODY_BYTES + 1)
            final_url = response.geturl()
    except HTTPError as error:
        status_code = int(error.code)
        body = b""
    except (OSError, URLError, ValueError):
        stages["http_semantic"] = {
            "status": "fail",
            "error_code": "http_transport_failed",
        }
        check["failed_stage"] = "http_semantic"
        return check
    if not 200 <= status_code < 300:
        stages["http_semantic"] = {
            "status": "fail",
            "status_code": status_code,
            "error_code": _http_error_code(status_code),
        }
        check["failed_stage"] = "http_semantic"
        return check
    if resource["kind"] == "pypi_wheel_download" and 200 <= status_code < 300:
        wheel_url = _pypi_wheel_url(resource, body)
        if wheel_url is None:
            semantic_error = "semantic_mismatch"
        else:
            urls.append(wheel_url)
            try:
                with urlopen(
                    Request(
                        wheel_url,
                        method="GET",
                        headers={
                            "Range": "bytes=0-3",
                            "User-Agent": "Novel-Model-Factory/1",
                        },
                    ),
                    timeout=timeout,
                ) as response:
                    status_code = int(response.status)
                    body = response.read(4)
                    final_url = response.geturl()
            except HTTPError as error:
                status_code = int(error.code)
                body = b""
                final_url = wheel_url
            except (OSError, URLError, ValueError):
                semantic_error = "http_transport_failed"
            else:
                semantic_error = None
    else:
        semantic_error = None
    if semantic_error is not None:
        pass
    elif len(body) > MAX_SEMANTIC_BODY_BYTES:
        semantic_error = "response_too_large"
    elif not _semantic_matches(resource, body, final_url=final_url):
        semantic_error = "semantic_mismatch"
    else:
        semantic_error = None
    stages["http_semantic"] = {
        "status": "pass" if semantic_error is None else "fail",
        "status_code": status_code,
        "error_code": semantic_error,
    }
    if semantic_error is not None:
        check["failed_stage"] = "http_semantic"
        return check
    check["status"] = "pass"
    check["failed_stage"] = None
    return check


def network_checks(
    phase: str, toolchain_lock_path: Path | None, model_lock_path: Path | None
) -> tuple[dict[str, Any], list[str]]:
    try:
        scope, resources = _load_network_resources(
            phase, toolchain_lock_path, model_lock_path
        )
    except (
        OSError,
        UnicodeDecodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ):
        scope = {
            "phase": phase,
            "toolchain_lock_sha256": None,
            "model_lock_sha256": None,
            "model_candidate_scope": ["qwen25-7b-instruct", "qwen3-8b-nonthinking"],
            "resources": [],
        }
        return {
            "schema": NETWORK_SCHEMA,
            "phase": phase,
            "scope": scope,
            "scope_sha256": _canonical_sha256(scope),
            "status": "fail",
            "checks": [],
            "error_code": "network_contract_invalid",
        }, ["network_contract_invalid"]
    checks = [_probe_resource(resource) for resource in resources]
    required_failures = [
        check for check in checks if check["required"] and check["status"] != "pass"
    ]
    failures = [
        f"network:{check['id']}:{check['failed_stage']}:{check['stages'][check['failed_stage']]['error_code']}"
        for check in required_failures
    ]
    return {
        "schema": NETWORK_SCHEMA,
        "phase": phase,
        "scope": scope,
        "scope_sha256": _canonical_sha256(scope),
        "status": "pass" if not required_failures else "fail",
        "checks": checks,
        "error_code": None
        if not required_failures
        else "required_network_check_failed",
    }, failures


def nvcc_toolkit_record() -> dict[str, Any]:
    """Record the system CUDA toolkit release in a receipt-friendly structure."""

    record = command(["nvcc", "--version"])
    version_text = f"{record.get('stdout', '')}\n{record.get('stderr', '')}"
    match = NVCC_RELEASE_PATTERN.search(version_text)
    record["toolkit_major_minor"] = match.group(1) if match is not None else None
    return record


def package_checks() -> dict[str, dict[str, Any]]:
    """Collect exact distribution versions from the active venv.

    ``cmake`` is installed as a Python distribution but has no importable Python module;
    its ``importable`` field instead means that the distribution is present and the
    selected CMake CLI probe succeeded.  The receipt declares that alternate meaning.
    """

    checks: dict[str, dict[str, Any]] = {}
    for name in PACKAGES:
        try:
            version = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            checks[name] = {
                "version": None,
                "importable": False,
                "error": "distribution_missing",
            }
            continue
        if name == "cmake":
            checks[name] = {
                "version": version,
                "importable": False,
                "availability_semantics": "distribution_present_and_cmake_cli_usable",
            }
            continue
        try:
            module = importlib.import_module(name)
            checks[name] = {
                "version": version,
                "importable": True,
                "module_version": str(getattr(module, "__version__", version)),
                "availability_semantics": "distribution_present_and_module_importable",
            }
        except Exception as error:  # noqa: BLE001 - third-party import failures are receipt data
            checks[name] = {
                "version": version,
                "importable": False,
                "error": f"{type(error).__name__}: {error}",
                "availability_semantics": "distribution_present_and_module_importable",
            }
    return checks


def git_checkout(path: Path | None, expected_revision: str) -> dict[str, Any]:
    if path is None:
        return {
            "path": None,
            "expected_revision": expected_revision,
            "status": "missing",
        }
    resolved = path.expanduser().resolve()
    head = command(["git", "-C", str(resolved), "rev-parse", "HEAD"])
    dirty = command(["git", "-C", str(resolved), "status", "--porcelain"])
    clean = dirty["exit_code"] == 0 and not dirty["stdout"]
    matches = head["exit_code"] == 0 and head["stdout"] == expected_revision
    return {
        "path": str(resolved),
        "expected_revision": expected_revision,
        "actual_revision": head["stdout"] if head["exit_code"] == 0 else None,
        "clean": clean,
        "status": "pass" if matches and clean else "fail",
        "head_command": head,
        "status_command": dirty,
    }


def toolchain_checks(
    lock_path: Path | None,
    expected_lock_sha256: str | None,
    llama_factory_dir: Path | None,
    llama_cpp_dir: Path | None,
    ms_swift_dir: Path | None,
    lighteval_dir: Path | None,
    requirements_lock: Path | None = None,
    expected_requirements_lock_sha256: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    if lock_path is None or not lock_path.is_file():
        return {"lock_path": None, "status": "fail"}, ["toolchain_lock_missing"]
    raw = lock_path.read_bytes()
    actual_lock_sha256 = hashlib.sha256(raw).hexdigest()
    supplied_expected = expected_lock_sha256.lower() if expected_lock_sha256 else None
    if (
        supplied_expected != EXPECTED_TOOLCHAIN_LOCK_SHA256
        or actual_lock_sha256 != EXPECTED_TOOLCHAIN_LOCK_SHA256
    ):
        return {
            "lock_path": str(lock_path.resolve()),
            "lock_sha256": actual_lock_sha256,
            "expected_lock_sha256": expected_lock_sha256,
            "runner_embedded_lock_sha256": EXPECTED_TOOLCHAIN_LOCK_SHA256,
            "status": "fail",
        }, ["toolchain_lock_sha256_mismatch"]
    try:
        lock = json.loads(raw.decode("utf-8"))
        if lock.get("schema") != "model-factory-mf0-toolchain-lock/v1":
            raise ValueError("unexpected toolchain lock schema")
        if (
            lock.get("language") != "zh-CN"
            or lock.get("capability") != "book_atom_extraction"
        ):
            raise ValueError("toolchain lock is outside the fixed Chinese-novel scope")
        if lock.get("platform") != "linux":
            raise ValueError("toolchain lock platform must be linux")
        toolchain = lock["components"]
    except (
        UnicodeDecodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ) as error:
        return {
            "lock_path": str(lock_path.resolve()),
            "status": "fail",
            "error": f"{type(error).__name__}: {error}",
        }, ["toolchain_lock_invalid"]

    failures: list[str] = []
    strict_runtime = (
        EXPECTED_TOOLCHAIN_LOCK_SHA256 == FIXED_TOOLCHAIN_LOCK_SHA256
        and actual_lock_sha256 == FIXED_TOOLCHAIN_LOCK_SHA256
    )
    runtime: dict[str, Any] | None = (
        lock.get("runtime") if isinstance(lock, dict) else None
    )
    requirements_receipt: dict[str, Any] = {"status": "not_checked"}
    if strict_runtime:
        if (
            not isinstance(runtime, dict)
            or runtime.get("python")
            != {"implementation": "CPython", "major_minor": "3.11"}
            or runtime.get("cuda")
            != {"toolkit_major_minor": "12.4", "torch_runtime_major_minor": "12.4"}
            or runtime.get("required_packages") != FIXED_RUNTIME_PACKAGES
        ):
            failures.append("toolchain_runtime_invalid")
        requirements_metadata = (
            runtime.get("requirements_lock") if isinstance(runtime, dict) else None
        )
        if (
            not isinstance(requirements_metadata, dict)
            or requirements_metadata.get("filename") != "python-requirements.lock.txt"
            or requirements_metadata.get("sha256") != FIXED_REQUIREMENTS_LOCK_SHA256
            or requirements_metadata.get("install_arguments") != ["--require-hashes"]
            or requirements_metadata.get("python_platform") != "x86_64-manylinux_2_28"
        ):
            failures.append("toolchain_requirements_metadata_invalid")
        if requirements_lock is None or not requirements_lock.is_file():
            requirements_receipt = {"status": "fail", "path": None}
            failures.append("requirements_lock_missing")
        else:
            requirements_raw = requirements_lock.read_bytes()
            requirements_actual = hashlib.sha256(requirements_raw).hexdigest()
            requirements_expected = (
                expected_requirements_lock_sha256.lower()
                if isinstance(expected_requirements_lock_sha256, str)
                else None
            )
            requirements_receipt = {
                "status": "pass"
                if (
                    requirements_lock.name == "python-requirements.lock.txt"
                    and requirements_actual == FIXED_REQUIREMENTS_LOCK_SHA256
                    and requirements_expected == FIXED_REQUIREMENTS_LOCK_SHA256
                )
                else "fail",
                "path": str(requirements_lock.resolve()),
                "sha256": requirements_actual,
                "expected_sha256": expected_requirements_lock_sha256,
                "runner_embedded_sha256": FIXED_REQUIREMENTS_LOCK_SHA256,
            }
            if requirements_receipt["status"] != "pass":
                failures.append("requirements_lock_sha256_mismatch")
    requested = {
        "llama_factory": llama_factory_dir,
        "llama_cpp": llama_cpp_dir,
        "ms_swift_fallback": ms_swift_dir,
        "lighteval_sidecar": lighteval_dir,
    }
    required = {"llama_factory", "llama_cpp"}
    checkouts: dict[str, Any] = {}
    for name, path in requested.items():
        entry = toolchain.get(name) if isinstance(toolchain, dict) else None
        if not isinstance(entry, dict) or not isinstance(entry.get("revision"), str):
            failures.append(f"toolchain_lock_entry_invalid:{name}")
            continue
        if path is None and name not in required:
            checkouts[name] = {"status": "not_requested"}
            continue
        checkouts[name] = git_checkout(path, entry["revision"])
        if checkouts[name]["status"] != "pass":
            failures.append(f"toolchain_checkout_invalid:{name}")
    return {
        "lock_path": str(lock_path.resolve()),
        "lock_sha256": actual_lock_sha256,
        "expected_lock_sha256": expected_lock_sha256,
        "runner_embedded_lock_sha256": EXPECTED_TOOLCHAIN_LOCK_SHA256,
        "requirements_lock": requirements_receipt,
        "runtime": runtime if strict_runtime else {"status": "legacy_test_not_checked"},
        "checkouts": checkouts,
        "status": "pass" if not failures else "fail",
    }, failures


def training_cli_checks(
    llama_factory_dir: Path | None,
    llama_cpp_dir: Path | None,
    llamafactory_cli: str,
    llama_cli: Path | None,
    expected_llama_cpp_revision: str | None,
) -> tuple[dict[str, Any], list[str]]:
    checks: dict[str, Any] = {}
    failures: list[str] = []
    factory_help = command([llamafactory_cli, "--help"], timeout=60)
    checks["llamafactory_cli"] = factory_help
    if factory_help["exit_code"] != 0:
        failures.append("llamafactory_cli_unavailable")
    expected_bin = Path(sys.executable).resolve().parent
    resolved_factory_cli = factory_help.get("executable")
    if (
        resolved_factory_cli
        and Path(resolved_factory_cli).resolve().parent != expected_bin
    ):
        failures.append("llamafactory_cli_not_in_active_python_environment")
    for subcommand in ("train", "export"):
        subcommand_help = command([llamafactory_cli, subcommand, "--help"], timeout=60)
        checks[f"llamafactory_{subcommand}"] = subcommand_help
        if subcommand_help["exit_code"] != 0:
            failures.append(f"llamafactory_{subcommand}_unavailable")
    import_check = command(
        [
            sys.executable,
            "-c",
            "import llamafactory,pathlib;print(pathlib.Path(llamafactory.__file__).resolve())",
        ],
        timeout=60,
    )
    checks["llamafactory_import"] = import_check
    if llama_factory_dir is None or import_check["exit_code"] != 0:
        failures.append("llamafactory_import_unavailable")
    else:
        source_root = llama_factory_dir.expanduser().resolve()
        imported_path = Path(import_check["stdout"]).resolve()
        if imported_path != source_root and source_root not in imported_path.parents:
            failures.append("llamafactory_import_not_from_locked_checkout")

    if llama_cli is None:
        checks["llama_cli"] = {"status": "missing"}
        failures.append("llama_cli_missing")
    else:
        resolved_llama_cli = llama_cli.expanduser().resolve()
        llama_version = command([str(resolved_llama_cli), "--version"], timeout=60)
        checks["llama_cli"] = llama_version
        if llama_version["exit_code"] != 0:
            failures.append("llama_cli_unavailable")
        revision = (
            expected_llama_cpp_revision.lower()
            if isinstance(expected_llama_cpp_revision, str)
            and re.fullmatch(r"[0-9a-fA-F]{40}", expected_llama_cpp_revision)
            else None
        )
        version_text = (
            f"{llama_version.get('stdout', '')}\n"
            f"{llama_version.get('stderr', '')}"
        ).lower()
        reported_revisions = set(
            re.findall(r"(?<![0-9a-f])[0-9a-f]{7,40}(?![0-9a-f])", version_text)
        )
        checks["llama_cli"]["expected_revision"] = revision
        checks["llama_cli"]["reported_revision_tokens"] = sorted(reported_revisions)
        if revision is None:
            failures.append("llama_cpp_expected_revision_missing")
        elif not any(revision.startswith(token) for token in reported_revisions):
            failures.append("llama_cli_revision_mismatch")
        if llama_cpp_dir is None:
            failures.append("llama_cpp_checkout_missing_for_cli")
        else:
            source_root = llama_cpp_dir.expanduser().resolve()
            if (
                resolved_llama_cli != source_root
                and source_root not in resolved_llama_cli.parents
            ):
                failures.append("llama_cli_not_from_locked_checkout")
    return {"status": "pass" if not failures else "fail", "checks": checks}, failures


def torch_runtime() -> dict[str, Any]:
    try:
        import torch

        devices = []
        for index in range(torch.cuda.device_count()):
            properties = torch.cuda.get_device_properties(index)
            devices.append(
                {
                    "index": index,
                    "name": properties.name,
                    "total_memory_bytes": properties.total_memory,
                    "compute_capability": f"{properties.major}.{properties.minor}",
                }
            )
        return {
            "importable": True,
            "version": torch.__version__,
            "cuda_version": torch.version.cuda,
            "cuda_available": torch.cuda.is_available(),
            "devices": devices,
        }
    except (ImportError, OSError, RuntimeError) as error:
        return {"importable": False, "error": f"{type(error).__name__}: {error}"}


def build_receipt(
    workspace: Path,
    phase: str,
    run_id: str,
    *,
    toolchain_lock: Path | None = None,
    model_lock: Path | None = None,
    expected_toolchain_lock_sha256: str | None = None,
    requirements_lock: Path | None = None,
    expected_requirements_lock_sha256: str | None = None,
    llama_factory_dir: Path | None = None,
    llama_cpp_dir: Path | None = None,
    ms_swift_dir: Path | None = None,
    lighteval_dir: Path | None = None,
    llamafactory_cli: str = "llamafactory-cli",
    llama_cli: Path | None = None,
    cmake: Path | None = None,
) -> tuple[dict[str, Any], list[str]]:
    workspace.mkdir(parents=True, exist_ok=True)
    disk = shutil.disk_usage(workspace)
    packages = package_checks()
    nvidia = command(
        [
            "nvidia-smi",
            "--query-gpu=index,name,uuid,driver_version,memory.total",
            "--format=csv,noheader,nounits",
        ]
    )
    cmake_executable = str(cmake) if cmake is not None else "cmake"
    tools = {
        name: command(
            [cmake_executable, "--version"]
            if name == "cmake"
            else [name, "--version"]
            if name != "tmux"
            else [name, "-V"]
        )
        for name in ("git", "tmux", "gcc", "cmake")
    }
    tools["nvcc"] = nvcc_toolkit_record()
    cmake_package = packages.get("cmake")
    if isinstance(cmake_package, dict):
        cmake_package["cmake_cli"] = tools["cmake"]
        cmake_package["importable"] = (
            cmake_package.get("version") is not None
            and tools["cmake"].get("available") is True
            and tools["cmake"].get("exit_code") == 0
        )
    failures: list[str] = []
    network, network_failures = network_checks(phase, toolchain_lock, model_lock)
    failures.extend(network_failures)
    if platform.system() != "Linux":
        failures.append("platform_not_linux")
    if sys.version_info[:2] != (3, 11):
        failures.append("python_version_mismatch")
    if not nvidia["available"] or nvidia["exit_code"] != 0 or not nvidia["stdout"]:
        failures.append("nvidia_smi_unavailable")
    else:
        memory_values = []
        for line in nvidia["stdout"].splitlines():
            try:
                memory_values.append(int(line.rsplit(",", 1)[1].strip()))
            except (IndexError, ValueError):
                failures.append("nvidia_smi_memory_parse_failed")
                break
        if memory_values and max(memory_values) < 22000:
            failures.append("single_gpu_vram_below_22000_mib")
    if disk.free < 120 * 1024**3:
        failures.append("free_disk_below_120_gib")
    for required in ("git", "tmux"):
        if not tools[required]["available"] or tools[required]["exit_code"] != 0:
            failures.append(f"{required}_unavailable")
    torch_info = torch_runtime()
    pip_freeze = command([sys.executable, "-m", "pip", "freeze"], timeout=60)
    toolchain: dict[str, Any] = {"status": "not_checked_in_host_phase"}
    training_clis: dict[str, Any] = {"status": "not_checked_in_host_phase"}
    if phase == "training":
        for required in ("nvcc", "gcc", "cmake"):
            if not tools[required]["available"] or tools[required]["exit_code"] != 0:
                failures.append(f"{required}_unavailable")
        if tools["nvcc"].get("toolkit_major_minor") != FIXED_CUDA_TOOLKIT_MAJOR_MINOR:
            failures.append("nvcc_toolkit_12_4_mismatch")
        if set(packages) != set(FIXED_PREFLIGHT_PACKAGES):
            failures.append("python_package_set_mismatch")
        for name, expected_version in FIXED_PREFLIGHT_PACKAGES.items():
            check = packages.get(name)
            if not isinstance(check, dict) or check.get("version") is None:
                failures.append(f"python_package_missing:{name}")
            else:
                actual_version = check.get("version")
                version_matches = (
                    _public_distribution_version(actual_version) == expected_version
                    if name in LOCAL_BUILD_VERSION_PACKAGES
                    else actual_version == expected_version
                )
                if not version_matches:
                    failures.append(f"python_package_version_mismatch:{name}")
                if not check.get("importable"):
                    failures.append(f"python_package_not_importable:{name}")
        if (
            not torch_info.get("importable")
            or torch_info.get("cuda_available") is not True
            or _public_distribution_version(torch_info.get("version"))
            != FIXED_RUNTIME_PACKAGES["torch"]
            or not isinstance(torch_info.get("cuda_version"), str)
            or not torch_info["cuda_version"].startswith("12.4")
        ):
            failures.append("torch_cuda_12_4_unavailable")
        if pip_freeze["exit_code"] != 0 or not pip_freeze["stdout"]:
            failures.append("pip_freeze_failed")
        toolchain, toolchain_failures = toolchain_checks(
            toolchain_lock,
            expected_toolchain_lock_sha256,
            llama_factory_dir,
            llama_cpp_dir,
            ms_swift_dir,
            lighteval_dir,
            requirements_lock,
            expected_requirements_lock_sha256,
        )
        failures.extend(toolchain_failures)
        training_clis, cli_failures = training_cli_checks(
            llama_factory_dir,
            llama_cpp_dir,
            llamafactory_cli,
            llama_cli,
            toolchain.get("checkouts", {})
            .get("llama_cpp", {})
            .get("expected_revision"),
        )
        failures.extend(cli_failures)

    receipt = {
        "schema": "model-factory-autodl-preflight/v1",
        "run_id": run_id,
        "phase": phase,
        "status": "pass" if not failures else "fail",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "workspace": {
            "path": str(workspace.resolve()),
            "free_bytes": disk.free,
            "total_bytes": disk.total,
        },
        "environment": {
            "cuda_visible_devices": os.environ.get("CUDA_VISIBLE_DEVICES"),
            "virtual_env": os.environ.get("VIRTUAL_ENV"),
            "conda_prefix": os.environ.get("CONDA_PREFIX"),
        },
        "runtime_requirements": {
            "python_major_minor": "3.11",
            "torch_cuda_major_minor": "12.4",
            "packages": FIXED_PREFLIGHT_PACKAGES,
        },
        "nvidia_smi": nvidia,
        "tools": tools,
        "python_packages": packages,
        "torch_runtime": torch_info,
        "pip_freeze": pip_freeze,
        "network": network,
        "toolchain": toolchain,
        "training_clis": training_clis,
        "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "failures": failures,
    }
    return receipt, failures


def _failure_receipt(
    *, phase: str, run_id: str, error_code: str
) -> tuple[dict[str, Any], list[str]]:
    """Return the same top-level contract when preflight cannot enter the instance slot."""

    scope = {
        "phase": phase,
        "toolchain_lock_sha256": None,
        "model_lock_sha256": None,
        "model_candidate_scope": ["qwen25-7b-instruct", "qwen3-8b-nonthinking"],
        "resources": [],
    }
    failures = [error_code]
    return {
        "schema": "model-factory-autodl-preflight/v1",
        "run_id": run_id,
        "phase": phase,
        "status": "fail",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "platform": {},
        "disk": {},
        "tools": {},
        "network": {
            "schema": NETWORK_SCHEMA,
            "phase": phase,
            "scope": scope,
            "scope_sha256": _canonical_sha256(scope),
            "status": "fail",
            "checks": [],
            "error_code": error_code,
        },
        "packages": {},
        "pip_freeze": {},
        "torch": {},
        "toolchain": {},
        "training_clis": {},
        "runner_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "failures": failures,
    }, failures


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Collect a real AutoDL MF-0 preflight receipt"
    )
    parser.add_argument("--workspace", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--phase", choices=("host", "training"), default="host")
    parser.add_argument("--toolchain-lock", type=Path)
    parser.add_argument("--model-lock", required=True, type=Path)
    parser.add_argument("--expected-toolchain-lock-sha256")
    parser.add_argument("--requirements-lock", type=Path)
    parser.add_argument("--expected-requirements-lock-sha256")
    parser.add_argument("--llama-factory-dir", type=Path)
    parser.add_argument("--llama-cpp-dir", type=Path)
    parser.add_argument("--ms-swift-dir", type=Path)
    parser.add_argument("--lighteval-dir", type=Path)
    parser.add_argument("--llamafactory-cli", default="llamafactory-cli")
    parser.add_argument("--llama-cli", type=Path)
    parser.add_argument("--cmake", type=Path)
    arguments = parser.parse_args()
    if not RUN_ID_PATTERN.fullmatch(arguments.run_id):
        parser.error("--run-id must be a stable 3-80 character identifier")
    if arguments.output.exists():
        parser.error("--output already exists; receipts are nonreplace")
    if arguments.phase == "training":
        if not (
            isinstance(arguments.expected_toolchain_lock_sha256, str)
            and re.fullmatch(
                r"[0-9a-fA-F]{64}", arguments.expected_toolchain_lock_sha256
            )
        ):
            parser.error("training phase requires --expected-toolchain-lock-sha256")
        if not (
            isinstance(arguments.expected_requirements_lock_sha256, str)
            and re.fullmatch(
                r"[0-9a-fA-F]{64}", arguments.expected_requirements_lock_sha256
            )
        ):
            parser.error("training phase requires --expected-requirements-lock-sha256")
        if arguments.requirements_lock is None:
            parser.error("training phase requires --requirements-lock")
    try:
        with _instance_lock():
            receipt, failures = build_receipt(
                arguments.workspace,
                arguments.phase,
                arguments.run_id,
                toolchain_lock=arguments.toolchain_lock,
                model_lock=arguments.model_lock,
                expected_toolchain_lock_sha256=arguments.expected_toolchain_lock_sha256,
                requirements_lock=arguments.requirements_lock,
                expected_requirements_lock_sha256=arguments.expected_requirements_lock_sha256,
                llama_factory_dir=arguments.llama_factory_dir,
                llama_cpp_dir=arguments.llama_cpp_dir,
                ms_swift_dir=arguments.ms_swift_dir,
                lighteval_dir=arguments.lighteval_dir,
                llamafactory_cli=arguments.llamafactory_cli,
                llama_cli=arguments.llama_cli,
                cmake=arguments.cmake,
            )
    except (InstanceBusyError, RuntimeError) as error:
        if not isinstance(error, InstanceBusyError) and str(error) != "flock_unavailable":
            raise
        receipt, failures = _failure_receipt(
            phase=arguments.phase,
            run_id=arguments.run_id,
            error_code=(
                "instance_busy" if isinstance(error, InstanceBusyError) else "linux_required"
            ),
        )
    arguments.output.parent.mkdir(parents=True, exist_ok=True)
    temporary = (
        arguments.output.parent / f".{arguments.output.name}.partial-{uuid.uuid4().hex}"
    )
    rendered = (json.dumps(receipt, ensure_ascii=False, indent=2) + "\n").encode(
        "utf-8"
    )
    try:
        with temporary.open("xb") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, arguments.output)
    finally:
        temporary.unlink(missing_ok=True)
    print(arguments.output)
    return 0 if not failures else 2


if __name__ == "__main__":
    raise SystemExit(main())
