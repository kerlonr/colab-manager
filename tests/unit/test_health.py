from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from app.infra.health import HttpOllamaHealthChecker


def _patch_async_client(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    real_async_client = httpx.AsyncClient

    def _patched(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr("app.infra.health.httpx.AsyncClient", _patched)


@pytest.mark.asyncio
async def test_health_tags_exact_and_latest_matching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    payload: dict[str, Any] = {"models": [{"name": "qwen3:14b"}]}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json=payload)
        return httpx.Response(404)

    _patch_async_client(monkeypatch, _handler)
    checker = HttpOllamaHealthChecker(host="127.0.0.1")

    res_exact = await checker.check(port=11434, expected_model="qwen3:14b")
    assert res_exact.ok is True
    assert res_exact.endpoint == "http://127.0.0.1:11434/api/tags"
    assert res_exact.models == ["qwen3:14b"]
    assert res_exact.detail == "OK"

    payload = {"models": [{"name": "devstral:latest"}]}
    res_implicit_latest = await checker.check(port=11434, expected_model="devstral")
    assert res_implicit_latest.ok is True
    assert res_implicit_latest.models == ["devstral:latest"]

    payload = {"models": [{"model": "devstral"}]}
    res_explicit_latest = await checker.check(port=11434, expected_model="devstral:latest")
    assert res_explicit_latest.ok is True
    assert res_explicit_latest.models == ["devstral"]

    payload = {"models": []}
    res_any = await checker.check(port=11434, expected_model="")
    assert res_any.ok is True


@pytest.mark.asyncio
async def test_health_tags_expected_model_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:14b"}]})
        return httpx.Response(404)

    _patch_async_client(monkeypatch, _handler)
    checker = HttpOllamaHealthChecker(host="127.0.0.1")

    res = await checker.check(port=11434, expected_model="devstral")
    assert res.ok is False
    assert res.endpoint == "http://127.0.0.1:11434/api/tags"
    assert res.models == ["qwen3:14b"]
    assert "devstral" in res.detail


@pytest.mark.asyncio
async def test_health_fallback_to_v1_models_on_tags_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mode = "tags_404"
    seen_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path == "/api/tags":
            if mode == "tags_timeout":
                raise httpx.ReadTimeout("tags timed out", request=request)
            return httpx.Response(404)
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "devstral:latest"}]})
        return httpx.Response(404)

    _patch_async_client(monkeypatch, _handler)
    checker = HttpOllamaHealthChecker(host="127.0.0.1")

    res_ok = await checker.check(port=11434, expected_model="devstral")
    assert seen_paths == ["/api/tags", "/v1/models"]
    assert res_ok.ok is True
    assert res_ok.endpoint == "http://127.0.0.1:11434/v1/models"
    assert res_ok.models == ["devstral:latest"]

    seen_paths.clear()
    mode = "tags_timeout"
    res_missing = await checker.check(port=11434, expected_model="other-model")
    assert seen_paths == ["/api/tags", "/v1/models"]
    assert res_missing.ok is False
    assert res_missing.endpoint == "http://127.0.0.1:11434/v1/models"


@pytest.mark.asyncio
async def test_health_non_200_on_both_endpoints(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(500, text="Internal Server Error")

    _patch_async_client(monkeypatch, _handler)
    checker = HttpOllamaHealthChecker(host="127.0.0.1")

    res = await checker.check(port=11434, expected_model="devstral")
    assert seen_paths == ["/api/tags", "/v1/models"]
    assert res.ok is False
    assert res.endpoint == "http://127.0.0.1:11434/v1/models"
    assert "HTTP 500" in res.detail


@pytest.mark.asyncio
async def test_health_invalid_json_and_non_dict_payloads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mode = "invalid_json"

    def _handler(_request: httpx.Request) -> httpx.Response:
        if mode == "invalid_json":
            return httpx.Response(200, content=b"{invalid-json")
        if mode == "non_dict":
            return httpx.Response(200, json=["unexpected", "list"])
        return httpx.Response(200, json={"models": "not-a-list", "data": "not-a-list"})

    _patch_async_client(monkeypatch, _handler)
    checker = HttpOllamaHealthChecker(host="127.0.0.1")

    res_invalid = await checker.check(port=11434, expected_model="devstral")
    assert res_invalid.ok is False
    assert res_invalid.endpoint == "http://127.0.0.1:11434/api/tags"
    assert res_invalid.detail

    mode = "non_dict"
    res_non_dict = await checker.check(port=11434, expected_model="devstral")
    assert res_non_dict.ok is False
    assert res_non_dict.endpoint == "http://127.0.0.1:11434/v1/models"
    assert "HTTP 200" in res_non_dict.detail

    mode = "bad_shape"
    res_bad_shape = await checker.check(port=11434, expected_model="devstral")
    assert res_bad_shape.ok is False
    assert res_bad_shape.endpoint == "http://127.0.0.1:11434/v1/models"


@pytest.mark.asyncio
async def test_health_network_connect_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        raise httpx.ConnectError("Connection refused", request=request)

    _patch_async_client(monkeypatch, _handler)
    checker = HttpOllamaHealthChecker(host="127.0.0.1")

    res = await checker.check(port=11434, expected_model="devstral")
    assert seen_paths == ["/api/tags", "/v1/models"]
    assert res.ok is False
    assert res.endpoint == "http://127.0.0.1:11434/api/tags"
    assert "Connection refused" in res.detail
