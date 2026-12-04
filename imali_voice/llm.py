"""Streaming replies from any OpenAI-compatible chat endpoint.

The demo runs on Njere Engine, Ebenworks' own model gateway, which speaks this protocol; any other
compatible endpoint works by changing ``LLM_BASE_URL``, ``LLM_API_KEY`` and ``LLM_MODEL``.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from typing import Any, Protocol

import httpx


class ChatModel(Protocol):
    def stream(self, messages: Sequence[dict[str, str]]) -> AsyncIterator[str]: ...


class OpenAICompatible:
    def __init__(self, base_url: str, api_key: str, model: str, max_tokens: int = 1024,
                 temperature: float = 0.3, client: httpx.AsyncClient | None = None,
                 extra_body: dict[str, Any] | None = None) -> None:
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.extra_body = dict(extra_body or {})
        self._headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        # One client per process keeps the TLS connection to the gateway warm between turns.
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=5.0),
                                                   limits=httpx.Limits(max_keepalive_connections=8))
        self.last_provider: str | None = None
        self.last_finish: str | None = None     # "stop", or "length" when the token cap cut the reply

    async def stream(self, messages: Sequence[dict[str, str]]) -> AsyncIterator[str]:
        body: dict[str, Any] = {"model": self.model, "messages": list(messages), "stream": True,
                                "max_tokens": self.max_tokens, "temperature": self.temperature, **self.extra_body}
        async with self._client.stream("POST", self.url, headers=self._headers, json=body) as r:
            if r.status_code != 200:
                detail = (await r.aread())[:200]
                raise RuntimeError(f"model endpoint answered {r.status_code}: {detail!r}")
            self.last_provider = r.headers.get("x-njere-provider")
            self.last_finish = None
            async for line in r.aiter_lines():
                if not line.startswith("data:"):
                    continue
                data = line[5:].strip()
                if data == "[DONE]":
                    return
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                for choice in chunk.get("choices") or []:
                    if choice.get("finish_reason"):
                        self.last_finish = choice["finish_reason"]
                    piece = (choice.get("delta") or {}).get("content")
                    if piece:
                        yield piece

    async def warm(self) -> None:
        """Open the connection before the first turn needs it."""
        try:
            await self._client.head(self.url.rsplit("/chat/completions", 1)[0] + "/models",
                                    headers=self._headers)
        except httpx.HTTPError:
            pass


class ScriptedModel:
    """A stand-in model for tests and the offline simulator: replies come from a list, token by token."""

    def __init__(self, replies: Sequence[str], first_token_s: float = 0.0, per_token_s: float = 0.0) -> None:
        self.replies = list(replies)
        self.first_token_s = first_token_s
        self.per_token_s = per_token_s
        self.seen: list[list[dict[str, str]]] = []

    async def stream(self, messages: Sequence[dict[str, str]]) -> AsyncIterator[str]:
        self.seen.append([dict(m) for m in messages])
        reply = self.replies.pop(0) if self.replies else 'ACTION {"outcome": "none"}\nSorry, could you say that again?'
        if self.first_token_s:
            await asyncio.sleep(self.first_token_s)
        for i, token in enumerate(_tokens(reply)):
            if i and self.per_token_s:
                await asyncio.sleep(self.per_token_s)
            yield token


def _tokens(text: str) -> list[str]:
    """Split like a model streams: words with their leading space, and the newline on its own."""
    out: list[str] = []
    for i, line in enumerate(text.split("\n")):
        if i:
            out.append("\n")
        words = line.split(" ")
        out.extend(w if j == 0 else " " + w for j, w in enumerate(words) if w or j == 0)
    return [t for t in out if t]
