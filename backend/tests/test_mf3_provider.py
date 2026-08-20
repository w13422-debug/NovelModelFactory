from __future__ import annotations

import json

import httpx
import pytest

from model_factory.teachers.errors import TeacherError
from model_factory.teachers.provider import (
    complete_json,
    discover_models,
    discovery_targets,
    parse_model_catalog,
)


def _factory(handler):
    def create() -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(handler))

    return create


def test_catalog_parser_filters_deduplicates_and_sorts_model_ids() -> None:
    assert parse_model_catalog(
        {
            "data": [
                {"id": "z-model"},
                {"id": "A/model"},
                {"id": "a/MODEL"},
                {"id": "bad model"},
                {"other": "ignored"},
            ]
        }
    ) == ("A/model", "z-model")


def test_discovery_prefers_v1_and_returns_validated_base_and_raw_receipt() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json={"data": [{"id": "teacher-a"}]})

    result = discover_models(
        "openai_compatible",
        "https://teacher.example",
        "sk-top-secret",
        client_factory=_factory(handler),
    )

    assert [str(item.url) for item in requests] == ["https://teacher.example/v1/models"]
    assert requests[0].headers["Authorization"] == "Bearer sk-top-secret"
    assert result.base_url == "https://teacher.example/v1"
    assert result.models == ("teacher-a",)
    assert json.loads(result.raw_body) == {"data": [{"id": "teacher-a"}]}


def test_discovery_falls_back_to_root_without_leaking_secret() -> None:
    requests: list[httpx.Request] = []
    secret = "sk-never-echo-this"

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/models":
            return httpx.Response(404, text=f"wrong path {secret}")
        return httpx.Response(200, json=[{"id": "fallback-model"}])

    result = discover_models(
        "openai_compatible",
        "https://teacher.example",
        secret,
        client_factory=_factory(handler),
    )

    assert [item.url.path for item in requests] == ["/v1/models", "/models"]
    assert result.base_url == "https://teacher.example"
    assert result.models == ("fallback-model",)


@pytest.mark.parametrize(
    "url",
    [
        "file:///tmp/provider",
        "https://user:pass@example.com/v1",
        "https://example.com/v1?token=secret",
        "https://example.com/v1#fragment",
    ],
)
def test_discovery_rejects_unsafe_base_urls(url: str) -> None:
    with pytest.raises(TeacherError, match="Base URL"):
        discovery_targets("openai_compatible", url)


def test_catalog_oversize_content_length_is_rejected_before_body_read() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            headers={"content-length": str(2 * 1024 * 1024 + 1)},
            content=b"{}",
        )

    with pytest.raises(TeacherError) as raised:
        discover_models(
            "openai_compatible",
            "https://teacher.example/v1",
            "sk-secret",
            client_factory=_factory(handler),
        )
    assert raised.value.code == "provider_response_too_large"


def test_completion_preserves_provider_raw_usage_and_candidate_content() -> None:
    candidate = {"schema": "book-atom-candidate/v1", "items": []}
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            headers={"x-request-id": "provider-request-1"},
            json={
                "id": "completion-1",
                "model": "teacher-resolved-v2",
                "choices": [{"message": {"content": json.dumps(candidate)}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 11},
            },
        )

    result = complete_json(
        base_url="https://teacher.example/v1",
        api_key="sk-secret",
        model="teacher-alias",
        messages=[{"role": "user", "content": "中文小说段落"}],
        temperature=0.1,
        max_output_tokens=2048,
        client_factory=_factory(handler),
    )

    assert captured[0].url.path == "/v1/chat/completions"
    request_body = json.loads(captured[0].content)
    assert request_body["model"] == "teacher-alias"
    assert request_body["response_format"] == {"type": "json_object"}
    assert json.loads(result.content) == candidate
    assert json.loads(result.raw_body)["id"] == "completion-1"
    assert result.resolved_model == "teacher-resolved-v2"
    assert result.provider_request_id == "provider-request-1"
    assert result.input_tokens == 120
    assert result.output_tokens == 11


def test_provider_error_redacts_transient_secret() -> None:
    secret = "sk-this-must-never-escape"

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(500, text=f"debug Authorization: Bearer {secret}")

    with pytest.raises(TeacherError) as raised:
        complete_json(
            base_url="https://teacher.example/v1",
            api_key=secret,
            model="teacher",
            messages=[{"role": "user", "content": "x"}],
            temperature=0,
            max_output_tokens=64,
            client_factory=_factory(handler),
        )
    assert secret not in str(raised.value)
    assert raised.value.retryable is True
    assert raised.value.receipt["raw_body"] == f"debug Authorization: Bearer {secret}".encode()
    assert raised.value.receipt["provider_status"] == 500


def test_invalid_completion_preserves_private_raw_receipt() -> None:
    raw = b'{"id":"broken","choices":[]}'

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(200, headers={"x-request-id": "broken-1"}, content=raw)

    with pytest.raises(TeacherError) as raised:
        complete_json(
            base_url="https://teacher.example/v1",
            api_key="sk-secret",
            model="teacher",
            messages=[{"role": "user", "content": "x"}],
            temperature=0,
            max_output_tokens=64,
            client_factory=_factory(handler),
        )
    assert raised.value.code == "provider_completion_invalid"
    assert raised.value.receipt["raw_body"] == raw
    assert raised.value.receipt["provider_request_id"] == "broken-1"
