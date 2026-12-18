"""Learning about the person: reads what they said and keeps the facts worth keeping.

This runs after the conversation, not during it. Every message they send is stored
verbatim first; later, when things are quiet, each one is shown to a model along with
what is already remembered, and the model answers with changes to make.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field

from .llm import LLMClient, LLMError
from .prompt import pick_facts
from .store import Store

log = logging.getLogger("agnes.memory")

MAX_FACT_LENGTH = 300
MAX_CHANGES = 8  # per message; more than this is a model gone off the rails

INSTRUCTIONS = """\
You keep the long-term memory of Agnes, a personal assistant, about the one person she works for.

You will be shown what is already remembered and one new message from that person. Decide what, if anything, should change in the memory.

Remember what will still matter in a month: who they are, the people and animals in their life, where they live and work, what they do, their tastes and dislikes, health, habits, possessions, plans and goals, important dates, and how they want Agnes to behave.

Do not remember: passing moods, one-off requests or questions, facts about the world in general, anything Agnes said, or anything already remembered.

Reply with JSON only, in exactly this shape:
{"add": ["..."], "update": [{"id": 12, "text": "..."}], "remove": [12]}

- "add": new facts. Each is one short sentence that makes sense on its own, about them, with no subject where that reads naturally ("Lives in Osaka", "Sister is called Maya", "Allergic to shellfish"). Write in the language they used.
- "update": replace a remembered fact, by its id, when the message changes it or makes it more precise.
- "remove": ids of remembered facts that the message says are no longer true, or that they ask Agnes to forget.

Most messages contain nothing worth remembering. For those, reply: {"add": [], "update": [], "remove": []}"""


@dataclass
class Changes:
    add: list[str] = field(default_factory=list)
    update: list[tuple[int, str]] = field(default_factory=list)
    remove: list[int] = field(default_factory=list)


def _fact_text(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text if 0 < len(text) <= MAX_FACT_LENGTH else None


def parse_changes(reply: str) -> Changes | None:
    """Read the model's JSON, tolerating code fences and chatter around it.

    Returns None when there is no usable JSON object at all. Individual entries of
    the wrong shape are dropped rather than failing the whole reply.
    """
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(reply[start : end + 1])
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None

    def items(key: str) -> list:
        value = data.get(key)
        return value if isinstance(value, list) else []

    changes = Changes()
    for entry in items("add"):
        if text := _fact_text(entry):
            changes.add.append(text)
    for entry in items("update"):
        if isinstance(entry, dict) and isinstance(entry.get("id"), int) and (text := _fact_text(entry.get("text"))):
            changes.update.append((entry["id"], text))
    for entry in items("remove"):
        if isinstance(entry, int) and not isinstance(entry, bool):
            changes.remove.append(entry)
    return changes


def describe(message: dict, shown: list[dict]) -> str:
    """What the model is given to judge one message."""
    remembered = "\n".join(f"[{fact['id']}] {fact['text']}" for fact in shown) or "Nothing yet."
    parts = [f"Already remembered:\n{remembered}"]
    if message.get("before"):
        parts.append(f'Agnes had just said:\n"""\n{message["before"][-600:]}\n"""')
    parts.append(f'Their new message:\n"""\n{message["content"]}\n"""')
    return "\n\n".join(parts)


class Digester:
    """Mines stored messages for facts. Safe to call as often as you like."""

    def __init__(self, store: Store, llm: LLMClient, facts_shown: int = 60):
        self.store = store
        self.llm = llm
        self.facts_shown = facts_shown
        self._lock = asyncio.Lock()

    async def run(self) -> int:
        """Digest everything waiting. Returns how many messages were processed.

        If the model can't be reached, the rest stay queued for next time.
        """
        done = 0
        async with self._lock:
            for message in self.store.undigested():
                try:
                    await self._digest(message)
                except LLMError as exc:
                    log.warning("memory model unavailable, will retry later: %s", exc)
                    break
                self.store.mark_digested(message["id"])
                done += 1
        return done

    async def _digest(self, message: dict) -> None:
        everything = self.store.facts()
        query = f"{message.get('before') or ''}\n{message['content']}"
        shown = pick_facts(everything, query, self.facts_shown)
        reply = await self.llm.complete(
            [
                {"role": "system", "content": INSTRUCTIONS},
                {"role": "user", "content": describe(message, shown)},
            ]
        )
        changes = parse_changes(reply)
        if changes is None:
            log.warning("could not read memory changes for message %s: %r", message["id"], reply[:200])
            return
        self._apply(changes, message["id"], shown, everything)

    def _apply(self, changes: Changes, message_id: int, shown: list[dict], everything: list[dict]) -> None:
        # The model may only touch facts it was actually shown; an id it made up
        # must not delete something real.
        visible = {fact["id"] for fact in shown}
        known = {fact["text"].casefold() for fact in everything}
        budget = MAX_CHANGES
        for fact_id in changes.remove:
            if budget and fact_id in visible:
                self.store.delete_fact(fact_id)
                visible.discard(fact_id)
                budget -= 1
                log.info("forgot fact %s", fact_id)
        for fact_id, text in changes.update:
            if budget and fact_id in visible and text.casefold() not in known:
                self.store.update_fact(fact_id, text)
                known.add(text.casefold())
                budget -= 1
                log.info("updated fact %s: %s", fact_id, text)
        for text in changes.add:
            if budget and text.casefold() not in known:
                self.store.add_fact(text, source="chat", message_id=message_id)
                known.add(text.casefold())
                budget -= 1
                log.info("learned: %s", text)
