import dataclasses

import pytest

from agnes.agent import MAX_RESUMES, cut_short, reply
from agnes.llm import Finish, Thinking, ToolCall
from conftest import FakeLLM

SEARCH = ToolCall(id="call_1", name="search_web", arguments='{"query": "nikkei"}')
READ = ToolCall(id="call_2", name="read_page", arguments='{"url": "https://e.com/a"}')


class Toolbox:
    tools = [{"type": "function", "function": {"name": "search_web"}}]

    def __init__(self, announce=True):
        self.announce = announce
        self.ran = []

    def describe(self, call):
        return {"type": "activity", "kind": "search", "text": call.arguments} if self.announce else None

    async def run(self, call):
        self.ran.append(call)
        return f"result of {call.name}"


def question():
    return [{"role": "system", "content": "You are Agnes."}, {"role": "user", "content": "any news?"}]


async def events(llm, messages, toolbox=None, max_steps=5):
    return [event async for event in reply(llm, messages, toolbox, max_steps)]


def text_of(got):
    return "".join(event["text"] for event in got if event["type"] == "delta")


async def test_without_tools_it_is_just_the_text():
    llm = FakeLLM("Good evening.")
    got = await events(llm, question())
    assert text_of(got) == "Good evening."
    assert llm.tools_offered == [None]


async def test_a_lookup_is_announced_run_and_its_result_shown_to_the_model():
    llm, toolbox, messages = FakeLLM([SEARCH], "The Nikkei rose."), Toolbox(), question()
    got = await events(llm, messages, toolbox)

    assert [event["type"] for event in got] == ["activity", "delta", "delta", "delta"]
    assert text_of(got) == "The Nikkei rose."
    assert toolbox.ran == [SEARCH]

    # The second request carries her tool call and what came back.
    second = llm.calls[1]
    assert second[2] == {"role": "assistant", "content": "", "tool_calls": [SEARCH.as_message()]}
    assert second[3] == {"role": "tool", "tool_call_id": "call_1", "content": "result of search_web"}
    assert messages[2:] == second[2:]  # the caller's list grew in place


async def test_the_lookup_is_announced_before_it_runs():
    order = []

    class Slow(Toolbox):
        def describe(self, call):
            order.append("announced")
            return super().describe(call)

        async def run(self, call):
            order.append("ran")
            return "result"

    await events(FakeLLM([SEARCH], "done"), question(), Slow())
    assert order == ["announced", "ran"]


async def test_several_lookups_in_one_step_all_run_in_order():
    llm, toolbox = FakeLLM([SEARCH, READ], "Here you go."), Toolbox()
    await events(llm, question(), toolbox)
    assert toolbox.ran == [SEARCH, READ]
    assert [m["role"] for m in llm.calls[1][2:]] == ["assistant", "tool", "tool"]


async def test_words_before_a_lookup_are_kept_apart_from_the_answer():
    llm = FakeLLM(["Let me check.", SEARCH], "It rose.")
    got = await events(llm, question(), Toolbox())
    assert text_of(got) == "Let me check.\n\nIt rose."


async def test_a_call_that_is_not_announced_still_runs():
    llm, toolbox = FakeLLM([SEARCH], "done"), Toolbox(announce=False)
    got = await events(llm, question(), toolbox)
    assert [event["type"] for event in got] == ["delta"]
    assert toolbox.ran == [SEARCH]


async def test_she_cannot_look_things_up_forever():
    # A model that asks for a tool every single time it is offered one.
    llm = FakeLLM([SEARCH], [SEARCH], "Fine, here is what I have.")
    toolbox = Toolbox()
    got = await events(llm, question(), toolbox, max_steps=2)

    assert len(toolbox.ran) == 2
    assert llm.tools_offered == [toolbox.tools, toolbox.tools, None]  # the last step offers none
    assert text_of(got) == "Fine, here is what I have."


# --- replies the model ends too early -----------------------------------------


@pytest.mark.parametrize(
    "ending",
    [
        "can be a bit much if you're not used",  # the real ones that prompted this
        "1. **Economic uncertainty** – The UK's economy",
        "which is a big deal.\n-",
        "physical presence.\n\n###",
        "That's a huge advantage.\n2.",
        "You've already lived there for 3",
        "Here's how I'd think about it:",
        "the weather, the food,",
        "a café",
        "```python\nprint('hi')",
    ],
)
def test_endings_that_are_plainly_unfinished(ending):
    assert cut_short("Some earlier sentence. " + ending) is True


@pytest.mark.parametrize(
    "ending",
    [
        "That's the plan.",
        "Sound good?",
        "Do it!",
        'She said "no."',
        "(more or less)",
        "It closed at **60,400**",
        "Sleep well 😴",
        "今日も楽しみだな",  # Japanese often ends a sentence with no full stop
        "そうだね。",
        "```python\nprint('hi')\n```",
        "- first\n- second.",
        "",
        "   ",
    ],
)
def test_endings_that_count_as_finished(ending):
    assert cut_short(ending) is False


async def test_a_reply_cut_mid_sentence_is_handed_back_and_finished():
    llm = FakeLLM("The downside is the weather if you're not used", [" to it.", " Still, it's home."])
    messages = question()
    got = await events_with(llm, messages, finish_cut=True)

    assert text_of(got) == "The downside is the weather if you're not used to it. Still, it's home."
    # The second request ended with her own unfinished words, for the model to continue.
    assert llm.calls[1][-1] == {"role": "assistant", "content": "The downside is the weather if you're not used"}
    assert [m["role"] for m in messages] == ["system", "user"]  # and nothing of that is left behind


async def test_it_keeps_going_until_the_reply_is_whole():
    llm = FakeLLM("One, the", [" economy,"], [" and two, the weather."])
    got = await events_with(llm, question(), finish_cut=True)
    assert text_of(got) == "One, the economy, and two, the weather."
    assert llm.calls[2][-1]["content"] == "One, the economy,"


async def test_a_finished_reply_is_left_alone():
    llm = FakeLLM("All done.")
    got = await events_with(llm, question(), finish_cut=True)
    assert text_of(got) == "All done."
    assert len(llm.calls) == 1


async def test_without_the_setting_a_cut_reply_is_not_touched():
    llm = FakeLLM("if you're not used")
    got = await events_with(llm, question(), finish_cut=False)
    assert text_of(got) == "if you're not used"
    assert len(llm.calls) == 1


async def test_if_the_model_adds_nothing_twice_running_it_is_left_as_it_is():
    llm = FakeLLM("ok cool", [], [])
    got = await events_with(llm, question(), finish_cut=True)
    assert text_of(got) == "ok cool"
    assert len(llm.calls) == 3


async def test_one_empty_attempt_is_forgiven():
    llm = FakeLLM("if you're not used", [], [" to it."])
    got = await events_with(llm, question(), finish_cut=True)
    assert text_of(got) == "if you're not used to it."


async def test_a_model_that_never_finishes_cannot_loop_forever():
    llm = FakeLLM(*(["and then,"] * 50))
    got = await events_with(llm, question(), finish_cut=True)
    assert len(llm.calls) == 1 + MAX_RESUMES
    assert text_of(got).count("and then,") == 1 + MAX_RESUMES


async def test_a_lookup_made_while_finishing_keeps_everything_she_said():
    llm = FakeLLM("The Nikkei closed at", [" a level I should", SEARCH], "It closed at 60,400.")
    toolbox, messages = Toolbox(), question()
    got = await events_with(llm, messages, toolbox, finish_cut=True)

    assert text_of(got) == "The Nikkei closed at a level I should\n\nIt closed at 60,400."
    assistant = llm.calls[2][2]
    assert assistant["content"] == "The Nikkei closed at a level I should"
    assert assistant["tool_calls"] == [SEARCH.as_message()]
    assert [m["role"] for m in llm.calls[2]] == ["system", "user", "assistant", "tool"]


async def test_an_answer_after_a_lookup_can_be_finished_too():
    llm = FakeLLM([SEARCH], "It closed at", [" 60,400."])
    got = await events_with(llm, question(), Toolbox(), finish_cut=True)
    assert text_of(got) == "It closed at 60,400."
    assert [m["role"] for m in llm.calls[2]] == ["system", "user", "assistant", "tool", "assistant"]
    assert llm.calls[2][-1]["content"] == "It closed at"


async def test_a_reply_that_hit_the_length_limit_is_not_picked_up_again():
    llm = FakeLLM(["and so the long story goes on and", Finish("length")], [" on."])
    got = await events_with(llm, question(), finish_cut=True)
    assert text_of(got) == "and so the long story goes on and"
    assert len(llm.calls) == 1


@pytest.mark.parametrize("finish_cut", [False, True])
async def test_a_reply_that_hit_the_length_limit_ends_by_saying_so(finish_cut):
    llm = FakeLLM(["A full sentence, as it happens.", Finish("length")])
    got = await events_with(llm, question(), finish_cut=finish_cut)
    assert [event["type"] for event in got] == ["delta", "limit"]


async def test_a_reply_the_model_ended_itself_does_not_mention_the_limit():
    finished = FakeLLM(["Short and done.", Finish("stop")])
    assert [event["type"] for event in await events_with(finished, question(), finish_cut=True)] == ["delta"]

    # Ended mid-sentence by choice, and adding nothing when asked to carry on.
    gave_up = FakeLLM(["cut off mid", Finish("stop")], [Finish("stop")], [Finish("stop")])
    assert [event["type"] for event in await events_with(gave_up, question(), finish_cut=True)] == ["delta"]
    assert len(gave_up.calls) == 3


async def test_the_limit_is_reported_when_it_is_hit_while_finishing_a_cut_reply():
    llm = FakeLLM(["if you're not used", Finish("stop")], [" to it, then you will find that", Finish("length")])
    got = await events_with(llm, question(), finish_cut=True)
    assert text_of(got) == "if you're not used to it, then you will find that"
    assert got[-1] == {"type": "limit"}
    assert len(llm.calls) == 2


async def test_running_into_the_limit_before_a_lookup_is_not_the_end_of_the_reply():
    llm = FakeLLM(["Let me check.", SEARCH, Finish("length")], ["The Nikkei rose.", Finish("stop")])
    got = await events_with(llm, question(), Toolbox(), finish_cut=True)
    assert "limit" not in [event["type"] for event in got]
    assert text_of(got) == "Let me check.\n\nThe Nikkei rose."


async def test_a_reply_the_model_chose_to_end_mid_sentence_is_picked_up():
    llm = FakeLLM(["if you're not used", Finish("stop")], [" to it.", Finish("stop")])
    got = await events_with(llm, question(), finish_cut=True)
    assert text_of(got) == "if you're not used to it."


async def events_with(llm, messages, toolbox=None, max_steps=5, finish_cut=False):
    return [event async for event in reply(llm, messages, toolbox, max_steps, finish_cut=finish_cut)]


# --- thinking a reply through first ---------------------------------------------


def thinker(*replies):
    llm = FakeLLM(*replies)
    llm.spec = dataclasses.replace(llm.spec, thinking={"reasoning_effort": "medium"})
    return llm


async def think(llm, messages, toolbox=None, **options):
    return [event async for event in reply(llm, messages, toolbox, think=True, **options)]


async def test_asked_to_think_the_model_is_sent_its_thinking_settings_and_the_thinking_is_announced():
    llm = thinker([Thinking(), "It ", "arrives at 17:40."])
    got = await think(llm, question())
    assert got[0] == {"type": "activity", "kind": "thinking"}
    assert text_of(got) == "It arrives at 17:40."
    assert llm.overrides == [{"reasoning_effort": "medium"}]


async def test_not_asked_to_think_the_model_is_sent_nothing_extra():
    llm = thinker("Good evening.")
    await events(llm, question())
    assert llm.overrides == [{}]


async def test_a_model_with_no_thinking_settings_just_answers():
    llm = FakeLLM("Good evening.")
    got = await think(llm, question())
    assert text_of(got) == "Good evening."
    assert llm.overrides == [{}]


async def test_she_thinks_again_after_a_lookup():
    llm = thinker([Thinking(), SEARCH], [Thinking(), "The Nikkei rose."])
    got = await think(llm, question(), Toolbox())
    assert [(event["type"], event.get("kind")) for event in got][:3] == [("activity", "thinking"), ("activity", "search"), ("activity", "thinking")]
    assert llm.overrides == [{"reasoning_effort": "medium"}] * 2


async def test_a_reply_being_picked_up_again_is_not_thought_over_a_second_time():
    llm = thinker([Thinking(), "if you're not used", Finish("stop")], [" to it.", Finish("stop")])
    got = await think(llm, question(), finish_cut=True)
    assert text_of(got) == "if you're not used to it."
    assert llm.overrides == [{"reasoning_effort": "medium"}, {}]
