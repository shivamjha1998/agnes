"""Talks to any OpenAI-compatible chat endpoint: Ollama today, whatever replaces it later."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass

import httpx

from .config import ModelSpec

Message = dict  # {"role": "system" | "user" | "assistant" | "tool", "content": "...", ...}

# Connecting is quick or it's broken; the first word can take a while if the model
# server is still loading the model.
TIMEOUT = httpx.Timeout(300, connect=10)


class LLMError(Exception):
    """The model server could not be reached or refused the request."""


@dataclass(frozen=True)
class ToolCall:
    """The model asking for a tool to be run, instead of (or before) answering."""

    id: str
    name: str
    arguments: str  # the JSON text the model wrote, which may not be valid JSON

    def as_message(self) -> dict:
        return {"id": self.id, "type": "function", "function": {"name": self.name, "arguments": self.arguments}}


@dataclass(frozen=True)
class Thinking:
    """The model has started reasoning before it answers. What it reasons is not passed on."""


@dataclass(frozen=True)
class Finish:
    """Why the model stopped: "stop" (its own choice), "length" (hit max_tokens), "tool_calls"."""

    reason: str | None


def build_payload(
    spec: ModelSpec,
    messages: list[Message],
    *,
    stream: bool,
    overrides: dict | None = None,
) -> dict:
    """The JSON body for ``POST {base_url}/chat/completions``.

    The spec's default params apply to every call; per-call overrides win over them.
    """
    return {
        **spec.params,
        **(overrides or {}),
        "model": spec.model,
        "messages": messages,
        "stream": stream,
    }


def parse_choice(line: str) -> dict | None:
    """The first choice carried by one line of a streamed response, if any.

    Lines look like ``data: {"choices":[{"delta":{"content":"Good"}}]}``. Blank
    keep-alives, the ``[DONE]`` marker and usage chunks with no choices carry nothing.
    """
    line = line.strip()
    if not line.startswith("data:"):
        return None
    data = line[len("data:") :].strip()
    if data == "[DONE]":
        return None
    choices = json.loads(data).get("choices") or []
    return choices[0] if choices else None


def parse_delta(line: str) -> dict | None:
    """What one line of a streamed response adds to the reply, if anything."""
    choice = parse_choice(line)
    return (choice.get("delta") or None) if choice else None


class LLMClient:
    """One model role, reachable over HTTP. Swap the spec and nothing else changes."""

    def __init__(self, spec: ModelSpec, http: httpx.AsyncClient):
        self.spec = spec
        self._http = http

    def _headers(self) -> dict[str, str]:
        if self.spec.api_key:
            return {"Authorization": f"Bearer {self.spec.api_key}"}
        return {}

    async def respond(
        self, messages: list[Message], tools: list[dict] | None = None, **overrides
    ) -> AsyncIterator[str | Thinking | ToolCall | Finish]:
        """Yield the reply's text piece by piece, then any tool calls, then a ``Finish``.

        A thinking model's ``reasoning`` is not part of the answer and is dropped; one
        ``Thinking`` is yielded when it begins. Tool calls arrive in fragments and are
        yielded whole, after the text.
        """
        payload = build_payload(self.spec, messages, stream=True, overrides=overrides)
        if tools:
            payload["tools"] = tools
        url = f"{self.spec.base_url}/chat/completions"
        calls: dict[int, dict] = {}
        finish = None
        thought = False
        try:
            async with self._http.stream(
                "POST", url, json=payload, headers=self._headers(), timeout=TIMEOUT
            ) as response:
                if response.status_code != 200:
                    body = (await response.aread()).decode("utf-8", "replace")
                    raise LLMError(f"{self.spec.model}: HTTP {response.status_code}: {body[:300]}")
                async for line in response.aiter_lines():
                    choice = parse_choice(line)
                    if not choice:
                        continue
                    finish = choice.get("finish_reason") or finish
                    delta = choice.get("delta") or {}
                    # Ollama calls the field "reasoning"; other servers, "reasoning_content".
                    if not thought and (delta.get("reasoning") or delta.get("reasoning_content")):
                        thought = True
                        yield Thinking()
                    if delta.get("content"):
                        yield delta["content"]
                    for position, piece in enumerate(delta.get("tool_calls") or []):
                        call = calls.setdefault(piece.get("index", position), {"id": "", "name": "", "arguments": ""})
                        function = piece.get("function") or {}
                        call["id"] = piece.get("id") or call["id"]
                        call["name"] = function.get("name") or call["name"]
                        arguments = function.get("arguments") or ""
                        call["arguments"] += arguments if isinstance(arguments, str) else json.dumps(arguments)
        except httpx.HTTPError as exc:
            raise LLMError(f"{self.spec.model} at {self.spec.base_url}: {exc!r}") from exc
        for index in sorted(calls):
            call = calls[index]
            if call["name"]:
                yield ToolCall(id=call["id"] or f"call_{index}", name=call["name"], arguments=call["arguments"])
        yield Finish(finish)

    async def stream(self, messages: list[Message], **overrides) -> AsyncIterator[str]:
        async for item in self.respond(messages, **overrides):
            if isinstance(item, str):
                yield item

    async def complete(self, messages: list[Message], **overrides) -> str:
        return "".join([piece async for piece in self.stream(messages, **overrides)])
