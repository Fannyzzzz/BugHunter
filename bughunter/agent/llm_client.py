"""OpenAI-compatible Function Calling LLM client with token accounting and transient retry."""
from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .credentials import load_credentials
from .transport import TransportError, is_transient_error, post_json


DEFAULT_MODEL = "kimi-k3.1-pro"


def default_temperature_for(model: str) -> float:
    """Per-model sampling temperature. Volcano Ark rejects anything but 0.6 for kimi-k3.1-pro (HTTP 400)."""
    if "kimi" in str(model).lower():
        return 0.6
    return 0.0


@dataclass
class LLMResponse:
    content: str
    tool_calls: List[Dict[str, Any]]
    assistant_message: Dict[str, Any]
    usage: Dict[str, int] = field(default_factory=dict)


class OpenAIChatClient:
    """Thin client speaking standard OpenAI /chat/completions with native `tools` support."""

    def __init__(
        self,
        model: Optional[str] = None,
        credential_path: Optional[Path] = None,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
    ) -> None:
        if not (base_url and api_key) and not (
            os.environ.get("BUGHUNTER_API_BASE") and os.environ.get("BUGHUNTER_API_KEY")
        ):
            load_credentials(credential_path)

        self.base = (base_url or os.environ.get("BUGHUNTER_API_BASE", "")).rstrip("/")
        self.key = api_key or os.environ.get("BUGHUNTER_API_KEY", "")
        self.model = model or os.environ.get("BUGHUNTER_MODEL") or DEFAULT_MODEL
        if not self.base or not self.key:
            raise ValueError("BUGHUNTER_API_BASE and BUGHUNTER_API_KEY are required")
        self.total_usage: Dict[str, int] = {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "llm_calls": 0,
        }

    @property
    def name(self) -> str:
        return f"openai-compatible/{self.model}"

    def _endpoint(self) -> str:
        base = self.base
        if base.endswith("/api/plan"):
            base += "/v3"
        elif not base.endswith(("/v1", "/v3")):
            base += "/v1"
        return base + "/chat/completions"

    def _default_temperature(self) -> float:
        return default_temperature_for(self.model)

    def chat(
        self,
        messages: List[Dict[str, Any]],
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: str = "auto",
        timeout: float = 45.0,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        payload: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "temperature": self._default_temperature(),
            "max_tokens": max_tokens,
            "thinking": {"type": "disabled"},
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice

        endpoint = self._endpoint()
        last_exc: Optional[Exception] = None
        resp: Dict[str, Any] = {}
        for attempt in range(4):
            try:
                resp = post_json(endpoint, payload, self.key, timeout=timeout)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
                if attempt < 3 and is_transient_error(exc):
                    time.sleep(1.0 * (2 ** attempt))
                    continue
                raise
        if last_exc is not None:
            raise last_exc

        choices = resp.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise TransportError("invalid_choices_in_llm_response")

        msg = choices[0].get("message") or {}
        content = str(msg.get("content") or "").strip()
        raw_tool_calls = msg.get("tool_calls") or []
        tool_calls: List[Dict[str, Any]] = []
        for tc in raw_tool_calls:
            if not isinstance(tc, dict) or "function" not in tc:
                continue
            fn = tc["function"] or {}
            tool_calls.append(
                {
                    "id": str(tc.get("id") or f"call_{len(tool_calls) + 1}"),
                    "type": "function",
                    "function": {
                        "name": str(fn.get("name") or ""),
                        "arguments": fn.get("arguments")
                        if isinstance(fn.get("arguments"), str)
                        else str(fn.get("arguments") or "{}"),
                    },
                }
            )

        assistant_msg: Dict[str, Any] = {"role": "assistant", "content": content}
        if tool_calls:
            assistant_msg["tool_calls"] = tool_calls

        raw_usage = resp.get("usage") or {}
        usage: Dict[str, int] = {}
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if isinstance(raw_usage.get(k), int):
                usage[k] = raw_usage[k]
                self.total_usage[k] += raw_usage[k]
        self.total_usage["llm_calls"] += 1

        return LLMResponse(
            content=content,
            tool_calls=tool_calls,
            assistant_message=assistant_msg,
            usage=usage,
        )
