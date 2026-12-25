"""One reply from Agnes, which may involve her looking things up along the way."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import AsyncIterator

from .llm import Finish, LLMClient, Message, Thinking, ToolCall

MAX_RESUMES = 6  # times one reply may be picked up again after the model stopped early
_BARE_MARKER = re.compile(r"(^|\n)[ \t]*(\d{1,3}[.)]|[-*+•]|#{1,6})[ \t]*$")
_DANGLING = set(",;:-–—(/[{&+=")


def cut_short(text: str) -> bool:
    """Whether a reply reads as having stopped before it was finished.

    Deliberately cautious: it flags only endings that are almost never intended (a
    Latin letter or digit, a comma or dash, an open code block, a list number with
    nothing after it). Sentences in scripts written without final punctuation, and
    replies ending in an emoji, are taken as finished.
    """
    text = text.rstrip()
    if not text:
        return False
    if text.count("```") % 2:
        return True
    if _BARE_MARKER.search(text):
        return True
    last = text[-1]
    if last in _DANGLING:
        return True
    return last.isascii() and last.isalnum() or unicodedata.name(last, "").startswith("LATIN")


async def reply(
    llm: LLMClient,
    messages: list[Message],
    toolbox=None,
    max_steps: int = 5,
    finish_cut: bool = False,
    think: bool = False,
) -> AsyncIterator[dict]:
    """The reply as a stream of events.

    ``{"type": "delta", "text": ...}`` is the next piece of what she says, and
    ``{"type": "activity", ...}`` announces a lookup just before it starts, or with
    ``"kind": "thinking"`` that she has begun to think before she speaks.
    ``{"type": "limit"}`` comes last when the reply ran into the length limit, so
    what was streamed stops wherever she had got to.
    ``messages`` grows in place with each tool call and its result.

    ``toolbox`` needs ``tools`` (the specs offered to the model), ``describe(call)``
    (the activity event for a call, or None) and ``run(call)`` (its result, as text
    for the model).

    With ``finish_cut``, a reply the model ends mid-sentence is handed back to it as
    an unfinished assistant message, and what it adds is streamed on seamlessly.
    That needs a model server that continues a trailing assistant message.

    With ``think``, the model is sent its thinking settings as well, if it has any.
    """
    said_before_lookup = False
    saying = ""  # what she has said since the last lookup: the message being written now
    steps = resumes = 0
    handed_back = False  # the last entry of `messages` is `saying`, given back to be continued
    stalled = False  # the previous attempt to continue produced nothing
    while True:
        # Once the lookups are used up she is offered no tools, so a reply can't end on one.
        tools = toolbox.tools if toolbox and steps < max_steps else None
        text, calls, why = "", [], None
        # A reply being picked up again is already under way: there is nothing left to think over.
        extra = llm.spec.thinking if think and not handed_back else {}
        async for item in llm.respond(messages, tools=tools, **extra):
            if isinstance(item, ToolCall):
                calls.append(item)
                continue
            if isinstance(item, Thinking):
                yield {"type": "activity", "kind": "thinking"}
                continue
            if isinstance(item, Finish):
                why = item.reason
                continue
            if said_before_lookup and not saying and not text:
                yield {"type": "delta", "text": "\n\n"}  # keeps "Let me check." apart from the answer
            text += item
            yield {"type": "delta", "text": item}
        saying += text
        if handed_back:
            messages.pop()
            handed_back = False

        if calls:
            steps += 1
            messages.append({"role": "assistant", "content": saying, "tool_calls": [c.as_message() for c in calls]})
            for call in calls:
                notice = toolbox.describe(call)
                if notice:
                    yield notice
                messages.append({"role": "tool", "tool_call_id": call.id, "content": await toolbox.run(call)})
            said_before_lookup = said_before_lookup or bool(saying)
            saying = ""
            stalled = False
            continue

        # The model says it is done. If it plainly isn't, let it carry on from here.
        # One attempt that adds nothing is forgiven (ending early is partly chance);
        # two in a row means it really does want to stop.
        # A reply that ran into the length limit is not picked up again: the limit is
        # there to bound how long she can go on.
        made_progress = bool(text)
        chose_to_stop = why != "length"
        if finish_cut and chose_to_stop and resumes < MAX_RESUMES and cut_short(saying) and (made_progress or not stalled):
            resumes += 1
            stalled = not made_progress
            messages.append({"role": "assistant", "content": saying})
            handed_back = True
            continue
        if not chose_to_stop:
            yield {"type": "limit"}
        return
