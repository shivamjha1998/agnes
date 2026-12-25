import re
from pathlib import Path

import pytest

from agnes.config import BackupConfig, Config, MemoryConfig, ModelSpec, PowerConfig, RepliesConfig, ServerConfig, WebConfig
from agnes.store import Store


class FakeLLM:
    """Stands in for LLMClient: replays canned replies and records what it was sent.

    A reply is a string (streamed word by word) or a list of pieces. A piece may be
    text, a ToolCall the model "makes", or an exception to raise at that point.
    """

    def __init__(self, *replies):
        self.spec = ModelSpec(role="chat", base_url="http://fake/v1", model="fake-model")
        self.replies = list(replies)
        self.calls: list[list[dict]] = []  # the messages of each request, as they were at the time
        self.tools_offered: list[list[dict] | None] = []
        self.overrides: list[dict] = []  # the settings each request added to the model's usual ones

    async def respond(self, messages, tools=None, **overrides):
        self.calls.append([dict(message) for message in messages])
        self.tools_offered.append(tools)
        self.overrides.append(overrides)
        reply = self.replies.pop(0) if self.replies else "ok"
        pieces = re.findall(r"\S+\s*", reply) if isinstance(reply, str) else reply
        for piece in pieces:
            if isinstance(piece, Exception):
                raise piece
            yield piece

    async def stream(self, messages, **overrides):
        async for piece in self.respond(messages, **overrides):
            if isinstance(piece, str):
                yield piece

    async def complete(self, messages, **overrides):
        return "".join([piece async for piece in self.stream(messages, **overrides)])


@pytest.fixture
def store():
    store = Store(":memory:")
    yield store
    store.close()


@pytest.fixture
def cfg():
    return Config(
        models={"chat": ModelSpec(role="chat", base_url="http://fake/v1", model="fake-model")},
        server=ServerConfig(),
        memory=MemoryConfig(),
        power=PowerConfig(),
        web=WebConfig(),
        backup=BackupConfig(),
        replies=RepliesConfig(length="long"),  # no length note, so prompts in tests are just what each test sets up
        api_key="test-key",
        data_dir=Path("unused"),
        backup_dir=Path("unused"),
        persona="You are Agnes.",
    )
