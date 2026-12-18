import json

from agnes.llm import LLMError
from agnes.memory import Digester, describe, parse_changes
from conftest import FakeLLM


def changes(**kwargs) -> str:
    return json.dumps({"add": [], "update": [], "remove": [], **kwargs})


def said(store, text, before=None):
    cid = store.create_conversation()
    if before:
        store.add_message(cid, "assistant", before)
    return store.add_message(cid, "user", text)


# --- parse_changes -----------------------------------------------------------


def test_reads_plain_json():
    parsed = parse_changes('{"add": ["Lives in Osaka"], "update": [{"id": 3, "text": "Has two cats"}], "remove": [7]}')
    assert parsed.add == ["Lives in Osaka"]
    assert parsed.update == [(3, "Has two cats")]
    assert parsed.remove == [7]


def test_reads_json_wrapped_in_a_code_fence_and_chatter():
    parsed = parse_changes('Sure!\n```json\n{"add": ["Vegetarian"], "update": [], "remove": []}\n```\nDone.')
    assert parsed.add == ["Vegetarian"]


def test_missing_keys_mean_no_changes():
    parsed = parse_changes("{}")
    assert (parsed.add, parsed.update, parsed.remove) == ([], [], [])


def test_text_with_no_json_object_is_unreadable():
    assert parse_changes("I couldn't find anything.") is None
    assert parse_changes('{"add": [') is None
    assert parse_changes("[1, 2]") is None


def test_entries_of_the_wrong_shape_are_dropped_not_fatal():
    parsed = parse_changes(
        json.dumps(
            {
                "add": ["  Plays   chess ", "", 42, None, "x" * 301],
                "update": [{"id": "3", "text": "bad id"}, {"id": 4}, {"id": 5, "text": "Good"}, "junk"],
                "remove": [7, "8", True, None],
            }
        )
    )
    assert parsed.add == ["Plays chess"]
    assert parsed.update == [(5, "Good")]
    assert parsed.remove == [7]


# --- what the model is shown -------------------------------------------------


def test_the_model_sees_known_facts_with_ids_and_the_reply_being_answered():
    text = describe(
        {"content": "Osaka", "before": "Where did you grow up?"},
        [{"id": 12, "text": "Has a cat"}],
    )
    assert "[12] Has a cat" in text
    assert "Where did you grow up?" in text
    assert text.rstrip().endswith('Osaka\n"""')


def test_with_nothing_remembered_it_says_so():
    assert "Nothing yet." in describe({"content": "hi", "before": None}, [])


# --- Digester ----------------------------------------------------------------


async def test_new_facts_are_stored_with_where_they_came_from(store):
    message = said(store, "I live in Osaka and my sister is called Maya")
    llm = FakeLLM(changes(add=["Lives in Osaka", "Sister is called Maya"]))

    assert await Digester(store, llm).run() == 1

    facts = store.facts()
    assert [f["text"] for f in facts] == ["Lives in Osaka", "Sister is called Maya"]
    assert {f["source"] for f in facts} == {"chat"}
    assert {f["message_id"] for f in facts} == {message["id"]}
    assert store.undigested() == []


async def test_a_fact_can_be_corrected_and_another_forgotten(store):
    home = store.add_fact("Lives in Tokyo")
    job = store.add_fact("Works at a bank")
    said(store, "I moved to Osaka last month, and I quit the bank")
    llm = FakeLLM(changes(update=[{"id": home["id"], "text": "Lives in Osaka"}], remove=[job["id"]]))

    await Digester(store, llm).run()

    assert [f["text"] for f in store.facts()] == ["Lives in Osaka"]


async def test_something_already_known_is_not_stored_twice(store):
    store.add_fact("Lives in Osaka")
    said(store, "as you know I live in Osaka")
    await Digester(store, FakeLLM(changes(add=["lives in osaka", "Likes ramen", "Likes ramen"]))).run()
    assert [f["text"] for f in store.facts()] == ["Lives in Osaka", "Likes ramen"]


async def test_the_model_cannot_touch_facts_it_was_not_shown(store):
    kept = [store.add_fact(f"Fact number {n}") for n in range(3)]
    said(store, "nothing relevant")
    llm = FakeLLM(changes(remove=[999, kept[0]["id"]], update=[{"id": 998, "text": "Invented"}]))

    # Only one fact is shown (the most recently updated); the others are out of reach.
    await Digester(store, llm, facts_shown=1).run()

    assert [f["text"] for f in store.facts()] == ["Fact number 0", "Fact number 1", "Fact number 2"]


async def test_a_runaway_reply_is_capped(store):
    said(store, "tell me everything")
    await Digester(store, FakeLLM(changes(add=[f"Invented fact {n}" for n in range(50)]))).run()
    assert len(store.facts()) == 8


async def test_an_unreadable_reply_changes_nothing_and_is_not_retried(store):
    said(store, "hello there")
    assert await Digester(store, FakeLLM("no idea, sorry")).run() == 1
    assert store.facts() == []
    assert store.undigested() == []


async def test_if_the_model_is_down_messages_wait_for_next_time(store):
    said(store, "I live in Osaka")
    said(store, "I have a cat")
    digester = Digester(store, FakeLLM([LLMError("model asleep")]))

    assert await digester.run() == 0
    assert len(store.undigested()) == 2

    digester.llm = FakeLLM(changes(add=["Lives in Osaka"]), changes(add=["Has a cat"]))
    assert await digester.run() == 2
    assert [f["text"] for f in store.facts()] == ["Lives in Osaka", "Has a cat"]


async def test_each_message_is_judged_with_the_facts_learned_from_the_one_before(store):
    said(store, "I live in Osaka")
    said(store, "I have a cat")
    llm = FakeLLM(changes(add=["Lives in Osaka"]), changes())
    await Digester(store, llm).run()
    second_request = llm.calls[1][1]["content"]
    assert "Lives in Osaka" in second_request
