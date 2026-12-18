from agnes.store import MIGRATIONS, Store


def test_a_conversation_is_named_after_the_first_thing_said(store):
    cid = store.create_conversation()
    assert store.conversation(cid)["title"] is None
    store.add_message(cid, "user", "  What's   the plan\nfor tomorrow? ")
    store.add_message(cid, "assistant", "Dentist at nine.", model="m1")
    store.add_message(cid, "user", "And after?")
    assert store.conversation(cid)["title"] == "What's the plan for tomorrow?"


def test_messages_come_back_oldest_first_and_limit_keeps_the_newest(store):
    cid = store.create_conversation()
    for n in range(5):
        store.add_message(cid, "user", f"message {n}")
    assert [m["content"] for m in store.messages(cid)] == [f"message {n}" for n in range(5)]
    assert [m["content"] for m in store.messages(cid, limit=2)] == ["message 3", "message 4"]


def test_assistant_messages_record_the_model_that_wrote_them(store):
    cid = store.create_conversation()
    assert store.add_message(cid, "assistant", "Hello.", model="model-a")["model"] == "model-a"
    assert store.add_message(cid, "user", "Hi")["model"] is None


def test_conversations_list_most_recently_active_first_with_message_counts(store, monkeypatch):
    ticks = iter(f"2026-12-01T10:00:{second:02d}+00:00" for second in range(60))
    monkeypatch.setattr("agnes.store.now_iso", lambda: next(ticks))

    older, newer = store.create_conversation(), store.create_conversation()
    assert [c["id"] for c in store.conversations()] == [newer, older]

    store.add_message(older, "user", "one")  # talking in the older one makes it the latest
    store.add_message(older, "assistant", "two")
    listed = store.conversations()
    assert [(c["id"], c["messages"]) for c in listed] == [(older, 2), (newer, 0)]
    assert [c["id"] for c in store.conversations(limit=1)] == [older]


def test_undigested_lists_user_messages_with_what_agnes_said_before(store):
    cid = store.create_conversation()
    opening = store.add_message(cid, "user", "hello")
    store.add_message(cid, "assistant", "Where did you grow up?")
    answer = store.add_message(cid, "user", "Osaka")

    pending = store.undigested()
    assert [(m["id"], m["before"]) for m in pending] == [
        (opening["id"], None),
        (answer["id"], "Where did you grow up?"),
    ]
    assert store.count_undigested() == 2

    store.mark_digested(opening["id"])
    assert [m["id"] for m in store.undigested()] == [answer["id"]]
    assert store.count_undigested() == 1


def test_facts_can_be_added_changed_and_deleted(store):
    fact = store.add_fact("  Lives in Osaka ")
    assert (fact["text"], fact["source"]) == ("Lives in Osaka", "you")

    assert store.update_fact(fact["id"], "Lives in Kyoto") is True
    assert store.fact(fact["id"])["text"] == "Lives in Kyoto"
    assert store.update_fact(999, "nope") is False

    assert store.delete_fact(fact["id"]) is True
    assert store.delete_fact(fact["id"]) is False
    assert store.facts() == []


def test_deleting_a_conversation_removes_its_messages_but_keeps_what_was_learned(store):
    cid = store.create_conversation()
    message = store.add_message(cid, "user", "I live in Osaka")
    fact = store.add_fact("Lives in Osaka", source="chat", message_id=message["id"])

    assert store.delete_conversation(cid) is True
    assert store.messages(cid) == []
    assert store.fact(fact["id"])["text"] == "Lives in Osaka"
    assert store.fact(fact["id"])["message_id"] is None
    assert store.delete_conversation(cid) is False


def test_everything_survives_closing_and_reopening_the_file(tmp_path):
    path = tmp_path / "nested" / "agnes.db"
    first = Store(path)
    cid = first.create_conversation()
    first.add_message(cid, "user", "remember me")
    first.add_fact("Has a cat called Miso")
    first.close()

    second = Store(path)  # also proves migrations don't run twice
    assert second.db.execute("PRAGMA user_version").fetchone()[0] == len(MIGRATIONS)
    assert [m["content"] for m in second.messages(cid)] == ["remember me"]
    assert [f["text"] for f in second.facts()] == ["Has a cat called Miso"]
    second.close()
