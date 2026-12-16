from __future__ import annotations

import time
from typing import Any, Protocol

import httpx

from app.domain.models import OllamaHealthResult


class OllamaHealthChecker(Protocol):
    """Protocol for probing an Ollama / OpenAI-compatible server."""

    async def check(
        self,
        *,
        port: int,
        expected_model: str = "",
        timeout: float = 5.0,
    ) -> OllamaHealthResult: ...


def _model_matches(available: list[str], expected: str) -> bool:
    if not expected:
        return True
    candidates = {expected}
    if ":" not in expected:
        candidates.add(f"{expected}:latest")
    elif expected.endswith(":latest"):
        candidates.add(expected[: -len(":latest")])
    return any(model in candidates for model in available)


def _extract_tags_models(payload: Any) -> list[str] | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("models"), list):
        return None
    names: list[str] = []
    for item in payload["models"]:
        if isinstance(item, dict):
            name = item.get("name") or item.get("model")
            if isinstance(name, str) and name:
                names.append(name)
    return names


def _extract_v1_models(payload: Any) -> list[str] | None:
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        return None
    names: list[str] = []
    for item in payload["data"]:
        if isinstance(item, dict):
            name = item.get("id")
            if isinstance(name, str) and name:
                names.append(name)
    return names


class HttpOllamaHealthChecker:
    """Probe Ollama via /api/tags with fallback to /v1/models."""

    def __init__(self, host: str = "127.0.0.1") -> None:
        self.host = host

    async def check(
        self,
        *,
        port: int,
        expected_model: str = "",
        timeout: float = 5.0,
    ) -> OllamaHealthResult:
        base_url = f"http://{self.host}:{port}"
        tags_url = f"{base_url}/api/tags"
        v1_url = f"{base_url}/v1/models"

        try:
            async with httpx.AsyncClient(timeout=timeout) as client:
                try:
                    resp = await client.get(tags_url)
                    if resp.status_code == 200:
                        models = _extract_tags_models(resp.json())
                        if models is not None:
                            return self._build_result(
                                endpoint=tags_url,
                                expected_model=expected_model,
                                models=models,
                            )
                except (httpx.HTTPError, ValueError):
                    pass

                resp_v1 = await client.get(v1_url)
                if resp_v1.status_code == 200:
                    models = _extract_v1_models(resp_v1.json())
                    if models is not None:
                        return self._build_result(
                            endpoint=v1_url,
                            expected_model=expected_model,
                            models=models,
                        )
                return OllamaHealthResult(
                    ok=False,
                    endpoint=v1_url,
                    expected_model=expected_model,
                    detail=f"Health probe returned HTTP {resp_v1.status_code}",
                    checked_at=time.time(),
                )
        except (httpx.HTTPError, ValueError) as exc:
            return OllamaHealthResult(
                ok=False,
                endpoint=tags_url,
                expected_model=expected_model,
                detail=str(exc),
                checked_at=time.time(),
            )

    @staticmethod
    def _build_result(
        *,
        endpoint: str,
        expected_model: str,
        models: list[str],
    ) -> OllamaHealthResult:
        matched = _model_matches(models, expected_model)
        detail = "OK" if matched else f"Expected model '{expected_model}' not found in {models}"
        return OllamaHealthResult(
            ok=matched,
            endpoint=endpoint,
            expected_model=expected_model,
            models=models,
            detail=detail,
            checked_at=time.time(),
        )
