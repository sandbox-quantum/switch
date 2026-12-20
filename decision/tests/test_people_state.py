"""The people-talking context: when the latest message is part of an exchange
between people, so it is for nobody even if an agent spoke earlier."""

from switch_decision.models import Agent, DecideRequest, Incoming, Message, Room
from switch_decision.prompt import (
    CONVERSATION_RULE,
    LETTER_SYSTEM,
    PEOPLE_RULE,
    SYSTEM,
    SYSTEM_CONVERSATION_RULE,
    HistoryLimits,
    build_messages,
    build_state,
    conversation_state,
    gemini_input,
    letter_messages,
    people_state,
)

L8 = HistoryLimits(recent=8, thread=30)

AGENTS = [
    Agent(name="deploy-bot", description="deploys releases"),
    Agent(name="docs-writer", description="writes documentation"),
]


def P(sender, text, to=()):
    return Message(sender=sender, sender_kind="person", text=text, addressed=list(to))


def A(sender, text, to=()):
    return Message(sender=sender, sender_kind="agent", text=text, addressed=list(to))


def req(text, *, thread=(), recent=(), sender="nora"):
    return DecideRequest(
        room=Room(name="releases"),
        message=Incoming(sender=sender, text=text, thread_id="t1" if thread else None),
        agents=AGENTS,
        thread=list(thread),
        recent=list(recent),
    )


DEPLOYED = A("deploy-bot", "Deployed 1.4.2 to staging.")


def test_a_reply_to_another_person_in_an_agents_thread():
    r = req(
        "nor in staging",
        thread=[DEPLOYED, P("nora", "I don't see the new page", ["sam"])],
    )
    facts = people_state(r, L8)
    assert (
        "- nora's own previous message was to sam, a person, not to an agent." in facts
    )
    assert any("deploy-bot last spoke 2 messages ago" in f for f in facts)


def test_an_answer_to_the_person_who_just_spoke():
    r = req(
        "approved",
        thread=[DEPLOYED, P("sam", "can someone approve the pin PR?")],
    )
    facts = people_state(r, L8)
    assert (
        "- The message just before this one is from sam, a person, to no one in "
        "particular, not to any agent." in facts
    )


def test_the_senders_own_run_is_looked_through():
    r = req(
        "or is that the new one?",
        thread=[DEPLOYED, P("sam", "looks fine to me", ["nora"]), P("nora", "hmm")],
    )
    facts = people_state(r, L8)
    assert (
        "- Before nora's own messages above, the last message is from sam, a person, "
        "to nora, not to any agent." in facts
    )
    assert (
        "- nora's current back-and-forth is with sam, a person, not an agent." in facts
    )


def test_someone_told_an_agent_to_stop_answering():
    r = req(
        "anyway, where were we",
        thread=[DEPLOYED, P("sam", "bot please stop responding here")],
    )
    assert (
        "- In this conversation sam told deploy-bot to stop answering."
        in people_state(r, L8)
    )


def test_stop_named_by_the_last_part_of_the_agents_name():
    r = req(
        "ok",
        recent=[P("sam", "writer, stop answering in this channel"), DEPLOYED],
    )
    assert (
        "- In this conversation sam told docs-writer to stop answering."
        in people_state(r, L8)
    )


def test_stop_about_something_else_is_not_a_stop():
    r = req(
        "ok", recent=[DEPLOYED, P("sam", "stop the canary rollout", ["deploy-bot"])]
    )
    assert not any("stop answering" in f for f in people_state(r, L8))


def test_continuations_get_no_people_facts():
    # The agent just answered the sender, or a person spoke to the agent: the
    # prompt is what it was before.
    answered = req(
        "ok and prod?", thread=[P("nora", "deploy please", ["deploy-bot"]), DEPLOYED]
    )
    to_agent = req(
        "same for prod", recent=[DEPLOYED, P("nora", "thanks", ["deploy-bot"])]
    )
    for r in (answered, to_agent):
        assert people_state(r, L8) == []
    assert letter_messages(answered, L8)[0][0]["content"] == LETTER_SYSTEM.replace(
        "\n\nAnswer with the letter", f"\n{CONVERSATION_RULE}\n\nAnswer with the letter"
    )


def test_people_rule_rides_with_the_facts_in_every_prompt():
    r = req("approved", thread=[DEPLOYED, P("sam", "can someone approve?")])
    assert people_state(r, L8)
    assert PEOPLE_RULE in letter_messages(r, L8)[0][0]["content"]
    assert PEOPLE_RULE in build_messages(r, L8)[0]["content"]
    assert "Conversation state:" in build_state(r, L8)
    assert "a person, to no one in particular" in gemini_input(r, L8)


def test_no_facts_no_rule():
    r = req("can someone rerun the deploy?")
    assert people_state(r, L8) == []
    assert build_messages(r, L8)[0]["content"] == SYSTEM
    assert letter_messages(r, L8)[0][0]["content"] == LETTER_SYSTEM


def test_both_rules_when_both_kinds_of_fact_hold():
    # The sender was going back and forth with the agent, then a person spoke.
    r = req(
        "and the changelog?",
        thread=[P("nora", "deploy please", ["deploy-bot"]), DEPLOYED, P("sam", "nice")],
    )
    assert conversation_state(r, L8)
    assert people_state(r, L8)
    system = build_messages(r, L8)[0]["content"]
    assert SYSTEM_CONVERSATION_RULE in system and PEOPLE_RULE in system


def test_a_message_to_a_person_ends_the_back_and_forth_with_an_agent():
    r = req(
        "nor in staging",
        thread=[
            P("nora", "deploy please", ["deploy-bot"]),
            DEPLOYED,
            P("nora", "hm", ["sam"]),
        ],
    )
    assert not any("back-and-forth with agents" in f for f in conversation_state(r, L8))


def test_an_empty_thread_reads_the_room():
    r = DecideRequest(
        room=Room(name="releases"),
        message=Incoming(sender="nora", text="approved", thread_id="t1"),
        agents=AGENTS,
        thread=[],
        recent=[DEPLOYED, P("sam", "can someone approve?")],
    )
    assert people_state(r, L8)
