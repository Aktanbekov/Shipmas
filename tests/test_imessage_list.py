"""The iMessage list, offline: no Linq, no credentials, real SQLite."""

from __future__ import annotations

from middleman.imessage import brain, store


def say(key: str, text: str, **kw) -> str | None:
    return store.handle_text(key, text, channel="web", **kw).outcome.reply


def test_add_then_got_and_whats_left() -> None:
    chat = store.chat_key("chat-A")
    say(chat, "Add milk and eggs")
    assert store.open_items(chat) == ["milk", "eggs"]
    assert say(chat, "Got milk. What's left?") == "Just eggs."
    assert store.open_items(chat) == ["eggs"]


def test_each_chat_keeps_its_own_list() -> None:
    a, b = store.chat_key("chat-A"), store.chat_key("chat-B")
    say(a, "Add milk and eggs")
    say(b, "Add bread")
    assert say(b, "What's left?") == "Just bread."
    assert say(a, "What's left?") == "2 left: milk and eggs."


def test_duplicate_event_is_handled_once() -> None:
    chat = store.chat_key("chat-A")
    for _ in range(2):  # Linq retries deliver the same event id
        if store.claim_event("evt-1"):
            say(chat, "Add milk")
    assert store.open_items(chat) == ["milk"]
    assert store.claim_event("evt-2")


def test_released_event_can_be_retried() -> None:
    assert store.claim_event("evt-9")
    store.release_event("evt-9")
    assert store.claim_event("evt-9")


def test_shipmas_idea_list() -> None:
    chat = store.chat_key("chat-C")
    reply = say(chat, "Add idea: Korea without Korean, and dorm costs in Turkey")
    assert reply == "Added Korea without Korean and dorm costs in Turkey. 2 on your list."
    assert say(chat, "Posted the Korea one. What's left?") == "Just dorm costs in Turkey."


def test_ideas_keep_their_and() -> None:
    chat = store.chat_key("chat-D")
    say(chat, "Idea: pros and cons of studying in Turkey")
    assert store.open_items(chat) == ["pros and cons of studying in Turkey"]


def test_owner_ideas_reach_the_project_queue() -> None:
    from middleman import ideas, projects

    pid = projects.active_project_id()
    chat = store.chat_key("owner-chat")
    say(chat, "Add idea: scholarship deadlines you will miss", owner_project=pid)
    top = ideas.top_ideas(pid)
    assert [i.title for i in top] == ["scholarship deadlines you will miss"]
    assert top[0].source == "imessage"
    say(chat, "Posted scholarship deadlines", owner_project=pid)
    assert ideas.top_ideas(pid) == []


def test_unknown_text_is_offered_and_yes_adds_it() -> None:
    chat = store.chat_key("chat-E")
    assert say(chat, "Can I study in Korea without Korean?") == \
        'Add "Can I study in Korea without Korean" to your list? Reply YES.'
    assert say(chat, "yes") == "Added Can I study in Korea without Korean. 1 on your list."


def test_stop_mutes_until_start() -> None:
    chat = store.chat_key("chat-F")
    assert say(chat, "STOP") == brain.STOP_REPLY
    assert say(chat, "Add milk") is None
    assert say(chat, "hi") is None  # only START undoes STOP
    assert say(chat, "START") == brain.START_REPLY
    assert say(chat, "Add milk") == "Added milk. 1 on your list."


def test_replies_are_redacted_in_turns() -> None:
    chat = store.chat_key("chat-G")
    say(chat, "Add milk and eggs")
    say(chat, "Got milk. What's left?")
    turns = store.recent_turns(5)
    assert turns[0]["inbound"] == "cross off 1 · what's left"
    assert turns[0]["reply"] == "Just ‹item›."
    assert "milk" not in str(turns) and "eggs" not in str(turns)


def test_brain_edge_cases() -> None:
    items = [brain.Item(1, "almond milk"), brain.Item(2, "oat milk"), brain.Item(3, "eggs")]
    out = brain.respond("Got milk", items)
    assert out.done == [] and out.reply == "Which one: almond milk and oat milk?"
    out = brain.respond("Got everything", items)
    assert out.done == [1, 2, 3] and out.reply == "Crossed off almond milk, oat milk and eggs. Your list is empty."
    out = brain.respond("Add eggs", items)
    assert out.add == [] and out.reply == "Already on your list: eggs."
    out = brain.respond("Remove bread", items)
    assert out.reply == "Couldn't find bread on your list."
    assert brain.respond("Eggs are done", items).done == [3]
    assert brain.respond("We need tomatoes, onions and garlic", []).add == ["tomatoes", "onions", "garlic"]
