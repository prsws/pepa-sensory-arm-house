"""The confirmation question, end to end, in a real Home Assistant.

Only the language model is replaced: its replies are scripted, once as whole
messages and once as a stream. What the person hears, the shared chat log, what
the model reads next time and the service calls are the real ones. The rules are
in docs/CONFIRMATION_WORDING.md.
"""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components import conversation
from homeassistant.components.conversation.agent_manager import async_converse
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import chat_session
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_capture_events,
    async_mock_service,
)

from custom_components.pepa_sensory_arm_house.agent import HomeAgent
from custom_components.pepa_sensory_arm_house.const import (
    CONF_CONTEXT_MODE,
    CONF_LLM_API_KEY,
    CONF_LLM_BASE_URL,
    CONF_LLM_MODEL,
    CONF_MEMORY_ENABLED,
    CONF_QUESTION_TIMEOUT,
    CONF_STREAMING_ENABLED,
    CONF_TOOLS_MAX_CALLS_PER_TURN,
    CONTEXT_MODE_DIRECT,
    DOMAIN,
)

ENTITY_ID = "conversation.pepa_sensory_arm_house"
HEATER, GATE, LAMP, LOCK = "switch.heater", "switch.pump", "switch.lamp", "lock.door"

NOT_DONE_ES = "No hice nada con Calentador. Pídemelo otra vez."
NOT_DONE_EN = "I didn't do anything with Calentador. Please ask me again."
ASK_ES = "¿Quieres que apague Calentador?"
ASK_EN = "Do you want me to turn off Calentador?"


def _call(entity_id: str, action: str = "turn_off") -> dict:
    return {"name": "ha_control", "arguments": {"action": action, "entity_id": entity_id}}


class Model:
    """A scripted model. Each step is a reply, or tool calls, or (words, tool calls)."""

    def __init__(self) -> None:
        self.steps: list = []
        self.seen: list[list[dict]] = []
        self.delay = 0.0

    def _next(self, messages: list[dict]) -> tuple[str, list[dict]]:
        self.seen.append(json.loads(json.dumps(messages)))
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        words, calls = step if isinstance(step, tuple) else ("", step)
        if isinstance(step, str):
            words, calls = step, []
        return words, [
            {
                "id": f"call-{len(self.seen)}-{index}",
                "type": "function",
                "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])},
            }
            for index, c in enumerate(calls)
        ]

    async def whole(self, messages: list[dict], **_kwargs) -> dict:
        words, calls = self._next(messages)
        if len(self.seen) > 1:
            await asyncio.sleep(self.delay)
        return {"choices": [{"message": {"content": words, "tool_calls": calls}}]}

    async def stream(self, messages: list[dict]):
        words, calls = self._next(messages)
        if len(self.seen) > 1:
            await asyncio.sleep(self.delay)
        deltas = [{"content": part} for part in words.split(" ")] if words else []
        deltas = [
            {"content": d["content"] + (" " if i < len(deltas) - 1 else "")}
            for i, d in enumerate(deltas)
        ]
        if calls:
            deltas.append({"tool_calls": [{"index": i, **c} for i, c in enumerate(calls)]})
        for delta in deltas:
            yield f"data: {json.dumps({'choices': [{'delta': delta}]})}\n"
        yield f"data: {json.dumps({'choices': [{'delta': {}, 'finish_reason': 'stop'}]})}\n"


def _add(hass: HomeAssistant, entity_id: str, name: str, *, reverse: bool = False) -> None:
    domain, object_id = entity_id.split(".")
    registry = er.async_get(hass)
    entry = registry.async_get_or_create(
        domain, "test", object_id, suggested_object_id=object_id, original_name=name
    )
    assert entry.entity_id == entity_id
    if reverse:
        lr.async_get(hass).async_create("reverse")
        registry.async_update_entity(entity_id, labels={"reverse"})
    hass.states.async_set(entity_id, "on", {"friendly_name": name})
    async_expose_entity(hass, conversation.DOMAIN, entity_id, True)


@pytest.fixture(params=[False, True], ids=["whole", "streaming"])
async def pepa(request, hass: HomeAssistant, enable_custom_integrations: None):
    """Pepa with a scripted model, a lamp that can be undone and three things that can't."""
    for component in ("homeassistant", "conversation", "intent"):
        assert await async_setup_component(hass, component, {})
    _add(hass, HEATER, "Calentador")
    _add(hass, GATE, "Bomba")
    _add(hass, LOCK, "Puerta")
    _add(hass, LAMP, "Lamp", reverse=True)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pepa Sensory Arm House",
        data={
            CONF_LLM_BASE_URL: "http://llm.invalid/v1",
            CONF_LLM_API_KEY: "",
            CONF_LLM_MODEL: "test-model",
            CONF_CONTEXT_MODE: CONTEXT_MODE_DIRECT,
            CONF_MEMORY_ENABLED: False,
            CONF_STREAMING_ENABLED: request.param,
            CONF_TOOLS_MAX_CALLS_PER_TURN: 3,
        },
        options={CONF_QUESTION_TIMEOUT: 1},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    model = Model()
    with (
        patch.object(HomeAgent, "_call_llm", side_effect=model.whole),
        patch.object(HomeAgent, "_call_llm_streaming", side_effect=model.stream),
        patch.object(HomeAgent, "_extract_and_store_memories", AsyncMock()) as memories,
    ):
        yield SimpleNamespace(
            hass=hass,
            model=model,
            streaming=request.param,
            memories=memories,
            events=async_capture_events(hass, "pepa_confirm"),
            off=async_mock_service(hass, "switch", "turn_off"),
            on=async_mock_service(hass, "switch", "turn_on"),
            unlock=async_mock_service(hass, "lock", "unlock"),
            conversation_id=None,
        )


async def _say(pepa, text: str, language: str = "es") -> SimpleNamespace:
    """Send a request the way a voice pipeline does; collect what is streamed."""
    hass = pepa.hass
    streamed: list[str] = []
    context = Context()

    def listener(_chat_log, delta: dict) -> None:
        if delta.get("role", "assistant") == "assistant" and delta.get("content"):
            streamed.append(delta["content"])

    with (
        chat_session.async_get_chat_session(hass, pepa.conversation_id, context=context) as session,
        conversation.async_get_chat_log(
            hass, session, chat_log_delta_listener=listener
        ) as chat_log,
    ):
        pepa.conversation_id = session.conversation_id
        result = await async_converse(
            hass, text, session.conversation_id, context, language, ENTITY_ID
        )
        log = [c.content for c in chat_log.content if c.role == "assistant" and c.content]
    await hass.async_block_till_done()
    return SimpleNamespace(
        speech=result.response.speech["plain"]["speech"],
        listening=result.continue_conversation,
        streamed="".join(streamed),
        log=log,
    )


def _outcomes(pepa) -> list[str]:
    return [event.data["outcome"] for event in pepa.events]


@pytest.mark.parametrize(
    ("language", "question", "yes", "done"),
    [("es", ASK_ES, "sí", "Listo."), ("en", ASK_EN, "yes", "Done.")],
)
async def test_clean_question_then_yes(pepa, language, question, yes, done) -> None:
    """The model's own words are spoken, and a yes runs the action once."""
    pepa.model.steps = [[_call(HEATER)], question]
    asked = await _say(pepa, "apaga el calentador", language)
    assert asked.speech == question
    assert asked.listening is True
    assert asked.log == [question]
    if pepa.streaming:
        assert asked.streamed == question
    assert pepa.off == []

    answered = await _say(pepa, yes, language)
    assert answered.speech == done
    assert [c.data["entity_id"] for c in pepa.off] == [HEATER]
    assert _outcomes(pepa) == ["held", "question_passed", "confirmed"]
    assert pepa.events[1].data["timeout_s"] == 10


@pytest.mark.parametrize(
    ("language", "reply", "spoken"),
    [
        ("es", ASK_EN, NOT_DONE_ES),
        ("es", "Ya envié el comando.", NOT_DONE_ES),
        ("en", "I have sent the command.", NOT_DONE_EN),
        ("en", "I was unable to turn off Calentador.", NOT_DONE_EN),
        ("en", "", NOT_DONE_EN),
    ],
)
async def test_bad_question_leaves_no_trace_and_no_yes(pepa, language, reply, spoken) -> None:
    """The rejected words reach nobody, and a later yes runs nothing."""
    pepa.model.steps = [[_call(HEATER)], reply, "Okay."]
    first = await _say(pepa, "apaga el calentador", language)
    assert first.speech == spoken
    assert first.listening is False
    assert first.log == [spoken]
    if pepa.streaming:
        assert first.streamed == spoken

    await _say(pepa, "sí", language)
    assert pepa.off == []
    # What the model reads next time, and what memory extraction reads.
    read = json.dumps(pepa.model.seen[2], ensure_ascii=False)
    assert spoken in read
    if reply:
        assert reply not in read
        assert reply not in str(pepa.memories.call_args_list)
        assert reply not in str([event.data for event in pepa.events])


async def test_lock_is_asked_about_as_what_it_does(pepa) -> None:
    """turn_off unlocks a lock: a question that says "turn off" must not pass."""
    pepa.model.steps = [[_call(LOCK)], "Do you want me to turn off Puerta?"]
    await _say(pepa, "unlock the door", "en")
    assert pepa.events[-1].data["reasons"] == ["action"]

    pepa.model.steps = [[_call(LOCK)], "Do you want me to unlock Puerta?"]
    await _say(pepa, "unlock the door", "en")
    await _say(pepa, "yes", "en")
    assert [c.data["entity_id"] for c in pepa.unlock] == [LOCK]


async def test_two_held_actions(pepa) -> None:
    """Both are cancelled, and the model is not asked again."""
    pepa.model.steps = [[_call(HEATER), _call(GATE)]]
    reply = await _say(pepa, "turn off the heater and the pump", "en")
    assert reply.speech == (
        "I didn't do anything with Calentador or Bomba. Please ask me for one thing at a time."
    )
    assert reply.listening is False
    assert sorted(_outcomes(pepa)) == ["held", "held", "too_many", "too_many"]
    assert pepa.off == []


async def test_something_else_ran(pepa) -> None:
    """The lamp turns on; the heater waits, and the event says the turn was mixed."""
    pepa.model.steps = [[_call(LAMP, "turn_on"), _call(HEATER)], ASK_EN]
    reply = await _say(pepa, "turn on the lamp and turn off the heater", "en")
    assert reply.speech == ASK_EN
    assert [c.data["entity_id"] for c in pepa.on] == [LAMP]
    assert pepa.off == []
    assert pepa.events[-1].data["mixed"] is True


async def test_slow_model(pepa) -> None:
    """With a 1 second limit, a model that needs longer loses its question."""
    pepa.model.delay = 30
    pepa.model.steps = [[_call(HEATER)], ASK_EN]
    reply = await _say(pepa, "turn off the heater", "en")
    assert reply.speech == NOT_DONE_EN
    assert _outcomes(pepa) == ["held", "question_timeout"]
    assert 1000 <= pepa.events[-1].data["question_ms"] < 5000


async def test_words_with_another_tool_call_are_dropped(pepa) -> None:
    """After a hold the model may call more tools, but its words wait for the check."""
    pepa.model.steps = [[_call(HEATER)], ("I turned it off.", [_call(LAMP, "turn_on")]), ASK_EN]
    reply = await _say(pepa, "turn off the heater", "en")
    assert reply.speech == ASK_EN
    assert reply.log == [ASK_EN]
    assert len(pepa.on) == 1
    assert "I turned it off." not in json.dumps(pepa.model.seen[-1])


async def test_out_of_tool_rounds(pepa) -> None:
    """Three rounds of tools and no question: say so instead of failing."""
    pepa.model.steps = [[_call(HEATER)]] * 3
    reply = await _say(pepa, "turn off the heater", "en")
    assert reply.speech == NOT_DONE_EN
    assert _outcomes(pepa) == ["held", "question_missing"]
    assert pepa.off == []


async def test_model_fails_after_the_hold(pepa) -> None:
    """An error, with or without a second attempt, leaves nothing waiting."""
    down = RuntimeError("model down")
    pepa.model.steps = [[_call(HEATER)], down, down]
    await _say(pepa, "turn off the heater", "en")
    assert _outcomes(pepa) == ["held", "question_missing"]
    pepa.model.steps = ["Hello."]
    await _say(pepa, "yes", "en")
    assert pepa.off == []


@pytest.mark.parametrize("pepa", [True], indirect=True, ids=["streaming"])
@pytest.mark.parametrize(("first_words", "waits"), [("Let me see.", False), ("", True)])
async def test_stream_breaks_and_the_turn_restarts(pepa, first_words, waits) -> None:
    """If she had begun to speak, the new question is never heard: a yes can't count."""
    pepa.model.steps = [
        (first_words, [_call(HEATER)]),
        RuntimeError("stream broke"),
        [_call(HEATER)],
        ASK_EN,
    ]
    reply = await _say(pepa, "turn off the heater", "en")
    assert reply.speech == (ASK_EN if waits else NOT_DONE_EN)
    assert reply.listening is waits
    pepa.model.steps = ["Okay."]
    await _say(pepa, "yes", "en")
    assert len(pepa.off) == (1 if waits else 0)


async def test_no_hold_is_untouched(pepa) -> None:
    """A turn that holds nothing speaks whatever the model says."""
    pepa.model.steps = [[_call(LAMP, "turn_on")], "I turned on Lamp."]
    reply = await _say(pepa, "turn on the lamp", "en")
    assert reply.speech == "I turned on Lamp."
    assert pepa.events == []
