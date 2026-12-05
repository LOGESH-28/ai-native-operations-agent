"""OpenAI-compatible Chat Completions adapter (provider/model/temperature/timeout/key all configurable)."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Protocol

import httpx

from app.config import Settings


class LLMError(Exception):
    """kind: timeout | rate_limit | transport | http | bad_response"""

    def __init__(self, kind: str, detail: str = "", retry_after: float | None = None, status: int | None = None):
        super().__init__(f"{kind}: {detail}")
        self.kind = kind
        self.detail = detail
        self.retry_after = retry_after
        self.status = status


@dataclass
class LLMResponse:
    message: dict  # assistant message exactly as returned (untrusted)
    finish_reason: str | None
    usage: dict | None
    model: str | None


def _provider_message(resp: "httpx.Response") -> str:
    """Short, bounded provider error text for diagnostics (never the request body or headers)."""
    try:
        err = resp.json().get("error")
        msg = err.get("message") if isinstance(err, dict) else err
        code = err.get("code") if isinstance(err, dict) else None
        text = f"{code}: {msg}" if code else str(msg)
    except Exception:
        text = resp.text
    return " ".join(str(text).split())[:300]


class LLMClient(Protocol):
    async def chat(self, messages: list[dict], tools: list[dict], timeout: float, json_final: bool = False) -> LLMResponse: ...


class OpenAICompatClient:
    def __init__(self, settings: Settings, client: httpx.AsyncClient | None = None):
        self._s = settings
        self._client = client or httpx.AsyncClient()

    async def chat(self, messages: list[dict], tools: list[dict], timeout: float, json_final: bool = False) -> LLMResponse:
        s = self._s
        payload: dict = {"model": s.llm_model, "messages": messages}
        if not json_final:
            # Tools are declared only while a tool call is still legitimate. In the final-answer phase none is
            # allowed, and declaring them makes some models (e.g. gpt-oss on Groq) try to "call" a tool named
            # json to emit the answer, which the provider rejects with 400 tool_use_failed.
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        if s.llm_temperature is not None:
            payload["temperature"] = s.llm_temperature
        if s.llm_max_tokens is not None:
            payload["max_tokens"] = s.llm_max_tokens
        if s.llm_json_mode and json_final:
            payload["response_format"] = {"type": "json_object"}
        try:
            resp = await asyncio.wait_for(
                self._client.post(
                    s.llm_base_url.rstrip("/") + "/chat/completions",
                    json=payload,
                    headers={"Authorization": "Bearer " + s.llm_api_key, "User-Agent": "ai-native-ops-agent/1.0"},
                    timeout=timeout,
                ),
                timeout=timeout,
            )
        except (asyncio.TimeoutError, httpx.TimeoutException):
            raise LLMError("timeout", f"model call exceeded {timeout:.1f}s")
        except httpx.HTTPError as e:
            raise LLMError("transport", type(e).__name__)
        if resp.status_code == 429:
            try:
                ra = max(0.0, min(float(resp.headers.get("Retry-After", "1")), 60.0))
            except ValueError:
                ra = 1.0
            raise LLMError("rate_limit", "provider rate limit", ra, 429)
        if resp.status_code >= 500:
            raise LLMError("transport", f"provider status {resp.status_code}", status=resp.status_code)
        if resp.status_code != 200:
            raise LLMError("http", f"provider status {resp.status_code}: {_provider_message(resp)}", status=resp.status_code)
        try:
            body = resp.json()
            choice = body["choices"][0]
            msg = choice["message"]
            if not isinstance(msg, dict):
                raise TypeError
        except (ValueError, KeyError, IndexError, TypeError):
            raise LLMError("bad_response", "provider returned an unexpected shape")
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else None
        return LLMResponse(msg, choice.get("finish_reason"), usage, body.get("model") if isinstance(body.get("model"), str) else None)