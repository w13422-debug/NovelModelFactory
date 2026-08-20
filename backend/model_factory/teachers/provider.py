from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

import httpx

from .errors import TeacherError
from .redact import redact


MAX_ERROR_BYTES = 64 * 1024
MAX_CATALOG_BYTES = 2 * 1024 * 1024
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_MODEL_COUNT = 1_024
MAX_MODEL_ID_LENGTH = 160
_MODEL_ID = re.compile(r"^[A-Za-z0-9./_:-]+$")
_DEFAULT_BASES = {
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "ollama": "http://127.0.0.1:11434/v1",
}

ClientFactory = Callable[[], httpx.Client]


@dataclass(frozen=True, slots=True)
class DiscoveredModels:
    base_url: str
    models: tuple[str, ...]
    raw_body: bytes


@dataclass(frozen=True, slots=True)
class CompletionResult:
    content: str
    raw_body: bytes
    resolved_model: str
    provider_request_id: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int


def _client_factory() -> httpx.Client:
    return httpx.Client(
        timeout=httpx.Timeout(connect=20.0, read=300.0, write=30.0, pool=10.0),
        follow_redirects=False,
    )


def validated_base_url(kind: str, base_url: str | None) -> str:
    raw = (base_url or _DEFAULT_BASES.get(kind, "")).strip().rstrip("/")
    if not raw:
        raise TeacherError(
            "provider_base_url_required", "请填写 Provider Base URL", status_code=422
        )
    parts = urlsplit(raw)
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise TeacherError(
            "provider_base_url_invalid", "Base URL 必须是有效的 HTTP API 地址", status_code=422
        )
    if parts.username or parts.password or parts.query or parts.fragment:
        raise TeacherError(
            "provider_base_url_invalid",
            "Base URL 不能包含账号、密码、查询参数或片段",
            status_code=422,
        )
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path or "", "", "")).rstrip("/")


def discovery_targets(kind: str, base_url: str | None) -> tuple[tuple[str, str], ...]:
    if kind not in {"openai", "deepseek", "openai_compatible", "ollama"}:
        raise TeacherError("provider_kind_invalid", "不支持的 Provider 类型", status_code=422)
    base = validated_base_url(kind, base_url)
    for suffix in ("/chat/completions", "/models"):
        if base.endswith(suffix):
            base = base[: -len(suffix)].rstrip("/")
    if (urlsplit(base).path or "/") == "/":
        return ((f"{base}/v1", f"{base}/v1/models"), (base, f"{base}/models"))
    return ((base, f"{base}/models"),)


def parse_model_catalog(value: Any) -> tuple[str, ...]:
    if isinstance(value, list):
        entries = value
    elif isinstance(value, dict) and isinstance(value.get("data"), list):
        entries = value["data"]
    elif isinstance(value, dict) and isinstance(value.get("models"), list):
        entries = value["models"]
    else:
        raise TeacherError(
            "provider_catalog_invalid", "模型目录缺少 data 或 models 数组", status_code=502
        )
    if len(entries) > MAX_MODEL_COUNT * 4:
        raise TeacherError(
            "provider_catalog_too_many_models", "Provider 返回的模型数量超过上限", status_code=502
        )
    models: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        raw = (
            entry
            if isinstance(entry, str)
            else entry.get("id", entry.get("name"))
            if isinstance(entry, dict)
            else None
        )
        if not isinstance(raw, str):
            continue
        model = raw.removeprefix("models/").strip()
        key = model.casefold()
        if (
            not model
            or len(model) > MAX_MODEL_ID_LENGTH
            or not _MODEL_ID.fullmatch(model)
            or key in seen
        ):
            continue
        seen.add(key)
        models.append(model)
        if len(models) == MAX_MODEL_COUNT:
            break
    if not models:
        raise TeacherError("provider_catalog_empty", "Provider 没有返回可用模型", status_code=502)
    return tuple(sorted(models, key=str.casefold))


def _bounded(response: httpx.Response, limit: int, label: str) -> bytes:
    header = response.headers.get("content-length")
    if header:
        try:
            if int(header) > limit:
                raise TeacherError(
                    "provider_response_too_large", f"Provider {label}超过大小上限", status_code=502
                )
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_bytes():
        total += len(chunk)
        if total > limit:
            raise TeacherError(
                "provider_response_too_large", f"Provider {label}超过大小上限", status_code=502
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _raise_status(
    response: httpx.Response,
    body: bytes,
    api_key: str,
    *,
    latency_ms: int | None = None,
) -> None:
    if response.is_success:
        return
    detail = redact(body[:MAX_ERROR_BYTES].decode("utf-8", "replace"), api_key).strip()
    status = response.status_code
    message = {
        401: "API Key 无效",
        403: "API Key 没有访问权限",
        404: "Provider API 地址不存在",
        429: "Provider 速率或额度受限",
    }.get(status, f"Provider HTTP {status}" + (f"：{detail}" if detail else ""))
    raise TeacherError(
        "provider_http_error",
        message,
        status_code=502,
        retryable=status == 429 or status >= 500,
        details={"provider_status": status},
        receipt={
            "raw_body": body,
            "provider_status": status,
            "provider_request_id": str(response.headers.get("x-request-id") or ""),
            "latency_ms": latency_ms,
        },
    )


def discover_models(
    kind: str,
    base_url: str | None,
    api_key: str,
    *,
    client_factory: ClientFactory | None = None,
) -> DiscoveredModels:
    if kind != "ollama" and not api_key.strip():
        raise TeacherError("provider_credential_required", "请先填写 API Key", status_code=422)
    last_error: TeacherError | None = None
    factory = client_factory or _client_factory
    for index, (resolved_base, models_url) in enumerate(discovery_targets(kind, base_url)):
        try:
            with (
                factory() as client,
                client.stream(
                    "GET",
                    models_url,
                    headers={
                        "Accept": "application/json",
                        **({"Authorization": f"Bearer {api_key}"} if api_key else {}),
                    },
                ) as response,
            ):
                raw = _bounded(response, MAX_CATALOG_BYTES, "模型目录")
                _raise_status(response, raw, api_key)
                try:
                    payload = json.loads(raw)
                except (json.JSONDecodeError, UnicodeDecodeError) as error:
                    raise TeacherError(
                        "provider_catalog_invalid_json",
                        "Provider 返回了无效模型目录 JSON",
                        status_code=502,
                    ) from error
                return DiscoveredModels(resolved_base, parse_model_catalog(payload), raw)
        except httpx.HTTPError as error:
            last_error = TeacherError(
                "provider_unreachable",
                f"无法连接 Provider：{type(error).__name__}",
                status_code=502,
                retryable=True,
            )
        except TeacherError as error:
            last_error = error
        if index + 1 == len(discovery_targets(kind, base_url)) or (
            last_error
            and not last_error.retryable
            and last_error.details.get("provider_status") == 429
        ):
            break
    assert last_error is not None
    raise last_error


def complete_json(
    *,
    base_url: str,
    api_key: str,
    model: str,
    messages: list[dict[str, str]],
    temperature: float,
    max_output_tokens: int,
    client_factory: ClientFactory | None = None,
) -> CompletionResult:
    url = validated_base_url("openai_compatible", base_url).rstrip("/") + "/chat/completions"
    body = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_output_tokens,
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    started = time.perf_counter()
    try:
        with (
            (client_factory or _client_factory)() as client,
            client.stream("POST", url, headers=headers, json=body) as response,
        ):
            raw = _bounded(response, MAX_RESPONSE_BYTES, "生成响应")
            latency_ms = max(0, round((time.perf_counter() - started) * 1000))
            _raise_status(response, raw, api_key, latency_ms=latency_ms)
    except httpx.HTTPError as error:
        raise TeacherError(
            "provider_unreachable",
            f"无法连接 Provider：{type(error).__name__}",
            status_code=502,
            retryable=True,
            receipt={
                "error_type": type(error).__name__,
                "latency_ms": max(0, round((time.perf_counter() - started) * 1000)),
            },
        ) from error
    try:
        payload = json.loads(raw)
        choices = payload.get("choices")
        content = choices[0]["message"]["content"]
        if not isinstance(content, str):
            raise TypeError
    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
        raise TeacherError(
            "provider_completion_invalid",
            "Provider 响应缺少模型正文",
            status_code=502,
            receipt={
                "raw_body": raw,
                "provider_request_id": str(response.headers.get("x-request-id") or ""),
                "latency_ms": latency_ms,
            },
        ) from error
    usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    return CompletionResult(
        content=content,
        raw_body=raw,
        resolved_model=str(payload.get("model") or model),
        provider_request_id=str(response.headers.get("x-request-id") or payload.get("id") or ""),
        input_tokens=int(usage["prompt_tokens"])
        if isinstance(usage.get("prompt_tokens"), int)
        else None,
        output_tokens=int(usage["completion_tokens"])
        if isinstance(usage.get("completion_tokens"), int)
        else None,
        latency_ms=latency_ms,
    )
