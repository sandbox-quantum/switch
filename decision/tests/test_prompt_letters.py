"""Rooms of up to 25 agents, and attachments in the prompt. Requests that fit
the old limit and carry no attachments are byte-identical to what the service
sent before (prompt_golden_main.json, taken from the code before either
change), apart from the people-talking facts and rule (people_state), which
are added on purpose and switched off here to compare."""

import json
import math
from pathlib import Path

import pytest

from switch_decision import backends, prompt
from switch_decision.backends import ModelServerError, read_letter_logprobs
from switch_decision.models import DecideRequest
from switch_decision.prompt import (
    AGENT_LETTERS,
    NONE,
    NONE_LETTER,
    HistoryLimits,
    lettered_options,
)
from tests.helpers import settings_for

# The defaults: the room's latest 8 messages and the thread's latest 30.
LIMITS = HistoryLimits(recent=8, thread=30)

GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "prompt_golden_main.json").read_text()
)


def _bodies(r: DecideRequest, n: str) -> dict:
    s = settings_for(history_limit=8)
    return {
        f"letter_{n}": backends.letter_request(r, s)[0],
        f"bedrock_{n}": backends.bedrock_request(
            r, settings_for(history_limit=8, model="eu.anthropic.claude-haiku-5-5")
        ),
        f"anthropic_{n}": backends.anthropic_request(
            r, settings_for(history_limit=8, model="claude-haiku-5-5")
        ),
        f"systemone_{n}": prompt.systemone_request(r, "m", LIMITS),
        f"gemini_{n}": prompt.gemini_decision_request(
            r, "gemini-decision-1", LIMITS, "nobody"
        ),
        f"ollama_{n}": prompt.build_messages(r, LIMITS),
    }


@pytest.mark.parametrize("n", ["1", "5", "13"])
def test_small_rooms_get_the_same_request_bytes_as_before(n, monkeypatch):
    monkeypatch.setattr(prompt, "people_state", lambda req, limits: [])
    r = DecideRequest(**GOLDEN["requests"][n])
    for key, body in _bodies(r, n).items():
        assert json.dumps(body, sort_keys=True) == json.dumps(
            GOLDEN["bodies"][key], sort_keys=True
        ), key


def _agents(n: int) -> list[str]:
    return [f"agent-{i:02d}" for i in range(n)]


def test_the_letters_skip_n_which_stays_none():
    assert AGENT_LETTERS == "ABCDEFGHIJKLMOPQRSTUVWXYZ"
    assert NONE_LETTER not in AGENT_LETTERS and len(AGENT_LETTERS) == 25


@pytest.mark.parametrize("n", [14, 25])
def test_large_rooms_are_lettered_past_m_with_n_as_none(n):
    options = lettered_options(_agents(n))
    assert options[NONE_LETTER] == NONE
    letters = [k for k in options if k != NONE_LETTER]
    assert "".join(letters) == AGENT_LETTERS[:n]
    assert options["M"] == "agent-12" and options["O"] == "agent-13"
    # N is listed last, after every agent, as it always was.
    assert list(options)[-1] == NONE_LETTER


def test_a_25_agent_prompt_lists_every_letter():
    names = _agents(25)
    r = DecideRequest(
        room={"name": "big"},
        message={"sender": "sara", "text": "who handles topic 24?"},
        agents=[{"name": a, "description": f"topic {a}"} for a in names],
    )
    body, letters = backends.letter_request(r, settings_for())
    user = body["messages"][1]["content"]
    assert "O) agent-13: topic agent-13" in user
    assert "Z) agent-24: topic agent-24" in user
    assert user.index("Z) agent-24") < user.index("N) none:")
    assert letters["Z"] == "agent-24"


def test_26_agents_is_a_classified_failure_naming_the_limit():
    r = DecideRequest(
        room={"name": "too-big"},
        message={"sender": "sara", "text": "anyone?"},
        agents=[{"name": a, "description": "d"} for a in _agents(26)],
    )
    with pytest.raises(ModelServerError) as caught:
        backends.letter_request(r, settings_for())
    assert caught.value.kind == "model_server_error"
    assert "at most 25 agents can be lettered, got 26" in str(caught.value)


def test_25_options_with_only_some_letters_in_the_top_20():
    """With 25 agents and none, at most 20 letters come back; the others get
    no probability, and the leader and its share are right."""
    options = lettered_options(_agents(25))
    # 20 tokens, N among them; A and V to Z are missing.
    present = list("QBCDEFGHIJKLMNOPRSTU")
    top = [{"token": letter, "logprob": -5.0} for letter in present]
    top[0] = {"token": "Q", "logprob": -0.1}  # Q (agent-15) leads
    top[1] = {"token": " B", "logprob": -2.5}  # a leading space still counts
    answer = read_letter_logprobs(
        {"choices": [{"logprobs": {"content": [{"top_logprobs": top}]}}]}, options
    )
    masses = {
        "Q": math.exp(-0.1),
        "B": math.exp(-2.5),
        **{letter: math.exp(-5.0) for letter in present if letter not in ("B", "Q")},
    }
    total = sum(masses.values())
    assert answer.choice == "agent-15"
    assert answer.confidence == pytest.approx(masses["Q"] / total)
    assert answer.runner_up == pytest.approx(masses["B"] / total)
    # Letters past T never appeared: nothing for them in the reason's top three.
    assert "agent-24" not in answer.reason


# ── attachments ─────────────────────────────────────────────────────────────


def _with_attachments(**kw) -> DecideRequest:
    base = {
        "room": {"name": "eng"},
        "message": {
            "sender": "sara",
            "text": "why is this page blank?",
            "attachments": [{"name": "screenshot.png", "kind": "image"}],
        },
        "agents": [{"name": "web-bot", "description": "the web app"}],
        "recent": [
            {
                "sender": "tom",
                "text": "report.pdf",
                "attachments": [{"name": "report.pdf", "kind": "file"}],
            },
            {
                "sender": "tom",
                "text": "two shots",
                "attachments": [
                    {"name": "a.png", "kind": "image"},
                    {"name": "b.png", "kind": "image"},
                ],
            },
            {"sender": "ann", "text": "morning"},
        ],
    }
    base.update(kw)
    return DecideRequest(**base)


def test_the_latest_message_says_what_it_carries():
    state = prompt.build_state(_with_attachments(), LIMITS)
    assert state.endswith(
        "- sara [person]: why is this page blank? (attached: image screenshot.png)"
    )


def test_a_file_only_context_message_is_shown_as_the_attachment():
    state = prompt.build_state(_with_attachments(), LIMITS)
    assert "- tom [person]: (attached: file report.pdf)" in state
    assert "report.pdf (attached" not in state
    assert "- tom [person]: two shots (attached: image a.png, image b.png)" in state
    assert "- ann [person]: morning\n" in state


def test_a_message_of_several_file_names_is_shown_as_its_attachments():
    r = _with_attachments(
        recent=[
            {
                "sender": "tom",
                "text": "a.png, b.pdf",
                "attachments": [
                    {"name": "a.png", "kind": "image"},
                    {"name": "b.pdf", "kind": "file"},
                ],
            }
        ]
    )
    assert "- tom [person]: (attached: image a.png, file b.pdf)" in prompt.build_state(
        r, LIMITS
    )


def test_attachments_reach_every_prompt_shape():
    r = _with_attachments()
    body, _ = backends.letter_request(r, settings_for())
    assert "(attached: image screenshot.png)" in body["messages"][1]["content"]
    assert (
        "(attached: file report.pdf)"
        in prompt.systemone_request(r, "m", LIMITS)["state"]
    )
    assert "(attached: file report.pdf)" in prompt.gemini_input(r, LIMITS)


def test_no_attachments_means_no_attachment_text():
    r = _with_attachments(
        message={"sender": "sara", "text": "why is this page blank?"}, recent=[]
    )
    assert "attached" not in prompt.build_state(r, LIMITS)


def test_an_attachment_kind_must_be_image_or_file():
    with pytest.raises(ValueError):
        DecideRequest(
            room={"name": "r"},
            message={
                "sender": "s",
                "text": "t",
                "attachments": [{"name": "x", "kind": "video"}],
            },
            agents=[{"name": "a", "description": "d"}],
        )


# ── the thread's own history limit ──────────────────────────────────────────


def _threaded(thread_items: int, recent_items: int) -> DecideRequest:
    return DecideRequest(
        room={"name": "eng"},
        message={"sender": "sara", "text": "and now?", "thread_id": "t1"},
        agents=[{"name": "deploy-bot", "description": "CI and deploys"}],
        thread=[
            {"sender": "tom", "text": f"thread line {i}"} for i in range(thread_items)
        ],
        recent=[
            {"sender": "ann", "text": f"room line {i}"} for i in range(recent_items)
        ],
    )


def test_a_thread_of_eight_or_fewer_is_asked_as_before():
    for n in (0, 3, 8):
        r = _threaded(n, 12)
        old = HistoryLimits(recent=8, thread=8)
        assert (
            backends.letter_request(r, settings_for(history_limit=8))[0]
            == (
                backends.letter_request(
                    r, settings_for(history_limit=8, thread_history_limit=8)
                )[0]
            )
        )
        assert prompt.build_state(r, LIMITS) == prompt.build_state(r, old)


def test_the_thread_keeps_its_latest_30_and_the_room_its_latest_8():
    state = prompt.build_state(_threaded(40, 12), LIMITS)
    assert "thread line 9\n" not in state and "thread line 10\n" in state
    assert "thread line 39" in state
    assert "room line 3\n" not in state and "room line 4\n" in state
    twelve = prompt.build_state(_threaded(12, 0), LIMITS)
    assert all(f"thread line {i}\n" in twelve for i in range(12))
