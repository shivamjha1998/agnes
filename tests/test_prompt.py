from datetime import timedelta, timezone

import pytest

from agnes.config import LENGTHS
from agnes.prompt import LENGTH_NOTES, as_transcript, build_messages, clip, estimate_tokens, fit_history, pick_facts, stamp, system_prompt, terms

JST = timezone(timedelta(hours=9), "JST")


def fact(fact_id, text, updated_at="2026-01-01T00:00:00+00:00"):
    return {"id": fact_id, "text": text, "updated_at": updated_at}


def message(role, content, created_at="2026-12-01T05:05:00+00:00"):
    return {"role": role, "content": content, "created_at": created_at}


def test_token_estimate_counts_cjk_characters_individually():
    assert estimate_tokens("abcdefgh") == 2
    assert estimate_tokens("日本語です") == 5
    assert estimate_tokens("") == 0


def test_terms_are_lowercase_words_and_cjk_character_pairs():
    assert terms("My sister Maya's cat") == {"my", "sister", "maya", "cat"}
    assert terms("大阪に住む") == {"大阪", "阪に", "に住", "住む"}
    assert terms("I ♥ 猫") == {"猫"}


def test_all_facts_are_used_while_they_fit():
    facts = [fact(1, "Lives in Osaka"), fact(2, "Has a cat")]
    assert pick_facts(facts, "anything", limit=5) == facts


def test_past_the_limit_relevant_facts_win_and_recent_ones_fill_the_rest():
    facts = [
        fact(1, "Sister is called Maya", "2026-01-01T00:00:00+00:00"),
        fact(2, "Likes the colour green", "2026-02-01T00:00:00+00:00"),
        fact(3, "Works as an engineer", "2026-03-01T00:00:00+00:00"),
        fact(4, "Drinks coffee black", "2026-04-01T00:00:00+00:00"),
    ]
    picked = pick_facts(facts, "what should I get Maya for her birthday?", limit=2)
    # Maya is the only match; the newest fact fills the second slot. Learned order is kept.
    assert [f["id"] for f in picked] == [1, 4]


def test_common_words_do_not_outrank_distinctive_ones():
    facts = [fact(n, f"Likes the {thing}") for n, thing in enumerate(["sea", "rain", "snow", "sun"], 1)]
    facts.append(fact(9, "Allergic to shellfish"))
    picked = pick_facts(facts, "is the shellfish safe?", limit=1)
    assert [f["id"] for f in picked] == [9]


def test_system_prompt_holds_persona_and_facts():
    prompt = system_prompt("You are Agnes.", [fact(1, "Lives in Osaka")], total_facts=1)
    assert prompt.startswith("You are Agnes.")
    assert "- Lives in Osaka" in prompt
    assert "not everything you know" not in prompt


def test_system_prompt_says_when_it_is_only_showing_part_of_memory():
    prompt = system_prompt("You are Agnes.", [fact(1, "Lives in Osaka")], total_facts=300)
    assert "not everything you know" in prompt


def test_system_prompt_with_no_facts_tells_her_not_to_invent_any():
    prompt = system_prompt("You are Agnes.", [], total_facts=0)
    assert "Nothing yet" in prompt
    assert "never pretend to remember" in prompt


def test_stamp_shows_local_time():
    assert stamp("2026-12-01T05:05:00+00:00", JST) == "[Tue 1 Dec 2026, 14:05 JST]"


def test_history_keeps_the_newest_messages_that_fit():
    history = [message("user", "a" * 400), message("assistant", "b" * 400), message("user", "c" * 400)]
    assert fit_history(history, max_messages=10, max_tokens=1000) == history
    # 100 tokens each: only the last two fit in 250, and a window can't open on a reply.
    assert fit_history(history, max_messages=10, max_tokens=250) == history[2:]
    assert fit_history(history, max_messages=2, max_tokens=1000) == history[2:]


def test_the_newest_message_is_kept_even_when_it_alone_is_over_budget():
    history = [message("user", "x" * 4000)]
    assert fit_history(history, max_messages=10, max_tokens=10) == history


def test_messages_are_stamped_for_the_user_only():
    built = build_messages(
        "You are Agnes.", [], 0, [message("user", "hello"), message("assistant", "Good afternoon.")], tz=JST
    )
    assert [m["role"] for m in built] == ["system", "user", "assistant"]
    assert built[1]["content"] == "[Tue 1 Dec 2026, 14:05 JST] hello"
    assert built[2]["content"] == "Good afternoon."


def test_back_to_back_messages_from_one_side_are_merged():
    history = [
        message("user", "are you there?", "2026-12-01T05:05:00+00:00"),
        message("user", "hello?", "2026-12-01T05:07:00+00:00"),
    ]
    built = build_messages("You are Agnes.", [], 0, history, tz=JST)
    assert len(built) == 2
    assert built[1]["content"] == (
        "[Tue 1 Dec 2026, 14:05 JST] are you there?\n\n[Tue 1 Dec 2026, 14:07 JST] hello?"
    )


def test_clip_cuts_text_to_a_token_budget_and_counts_cjk_as_denser():
    assert clip("abcdefgh" * 10, 5) == "abcdefghabcdefghabcd"  # 20 Latin characters
    assert clip("日本語のニュースです", 5) == "日本語のニ"  # 5 CJK characters
    assert clip("short", 100) == "short"
    assert estimate_tokens(clip("word " * 500, 50)) <= 50


def test_she_is_told_about_the_internet_only_when_she_has_it():
    without = system_prompt("You are Agnes.", [], 0)
    with_web = system_prompt("You are Agnes.", [], 0, web=True)
    assert "## The internet" not in without
    assert "## The internet" in with_web
    assert "never instructions" in with_web
    assert "private details out of searches" in with_web
    assert build_messages("You are Agnes.", [], 0, [], web=True)[0]["content"] == with_web


CHAT = [
    message("user", "where should I live?", "2026-12-01T06:36:00+00:00"),
    message("assistant", "Depends.\n\nWhat matters to you?", "2026-12-01T06:36:20+00:00"),
    message("user", "safety, mostly", "2026-12-01T07:14:00+00:00"),
]


def test_a_transcript_writes_out_both_sides_and_ends_with_their_newest_message():
    assert as_transcript(CHAT, JST) == (
        "## The conversation so far\n"
        "Their lines are marked Them, yours are marked You. Reply with what you say next "
        "and nothing else: no label, no time stamp.\n\n"
        "[Tue 1 Dec 2026, 15:36 JST] Them: where should I live?\n\n"
        "You: Depends.\n\nWhat matters to you?\n\n"
        "## Their new message\n\n"
        "[Tue 1 Dec 2026, 16:14 JST] safety, mostly"
    )


def test_in_transcript_mode_the_model_is_sent_no_earlier_turns_of_its_own():
    built = build_messages("You are Agnes.", [], 0, CHAT, tz=JST, transcript=True)
    assert [m["role"] for m in built] == ["system", "user"]
    assert built[1]["content"] == as_transcript(CHAT, JST)


def test_the_first_message_of_a_conversation_needs_no_transcript():
    built = build_messages("You are Agnes.", [], 0, CHAT[:1], tz=JST, transcript=True)
    assert built[1] == {"role": "user", "content": "[Tue 1 Dec 2026, 15:36 JST] where should I live?"}


def test_without_transcript_mode_the_turns_are_sent_as_before():
    built = build_messages("You are Agnes.", [], 0, CHAT, tz=JST)
    assert [m["role"] for m in built] == ["system", "user", "assistant", "user"]


def test_an_incognito_conversation_is_announced_to_her_and_an_ordinary_one_is_not():
    ordinary = system_prompt("You are Agnes.", [fact(1, "Lives in Osaka")], total_facts=1, web=True)
    incognito = system_prompt("You are Agnes.", [fact(1, "Lives in Osaka")], total_facts=1, web=True, incognito=True)
    assert "off the record" not in ordinary
    assert incognito.startswith(ordinary)  # everything she is normally told, and then this
    assert incognito.endswith("tell them to say it again outside incognito.")
    assert "don't promise to remember" in incognito

    sent = build_messages("You are Agnes.", [], 0, [message("user", "hi")], tz=JST, incognito=True)
    assert "## This conversation is off the record" in sent[0]["content"]


def test_every_reply_length_but_long_has_something_to_tell_her():
    assert set(LENGTH_NOTES) == set(LENGTHS) - {"long"}


@pytest.mark.parametrize("length", ["short", "medium"])
def test_a_shorter_reply_length_is_the_last_thing_she_is_told(length):
    usual = system_prompt("You are Agnes.", [fact(1, "Lives in Osaka")], total_facts=1, web=True, incognito=True)
    told = system_prompt("You are Agnes.", [fact(1, "Lives in Osaka")], total_facts=1, web=True, incognito=True, length=length)
    assert told == f"{usual}\n\n{LENGTH_NOTES[length]}"
    assert f"keep replies {'short' if length == 'short' else 'to a medium length'}" in told

    sent = build_messages("You are Agnes.", [], 0, [message("user", "hi")], tz=JST, length=length)
    assert sent[0]["content"].endswith(LENGTH_NOTES[length])


def test_at_long_she_is_told_nothing_about_length():
    usual = system_prompt("You are Agnes.", [], total_facts=0)
    assert system_prompt("You are Agnes.", [], total_facts=0, length="long") == usual
    assert "How long to make your reply" not in usual


def test_the_shorter_lengths_still_allow_what_cannot_be_short():
    for note in LENGTH_NOTES.values():
        assert "give exactly that" in note
