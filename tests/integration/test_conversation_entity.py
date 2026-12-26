"""Pepa as a conversation entity, set up in a real Home Assistant.

These tests load the whole integration, so they cover what the unit tests stand
in for: how requests reach the agent, that the local handling guard follows the
entity, and what lands in Home Assistant's shared chat log. Only the language
model is replaced.
"""

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components import conversation
from homeassistant.components.conversation.agent_manager import async_converse
from homeassistant.components.conversation.chat_log import DATA_CHAT_LOGS, current_chat_log
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import chat_session
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import intent
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from pytest_homeassistant.common import MockConfigEntry, async_mock_service

from custom_components.pepa_sensory_arm_house.agent import HomeAgent
from custom_components.pepa_sensory_arm_house.const import (
    CONF_CONTEXT_MODE,
    CONF_LLM_API_KEY,
    CONF_LLM_BASE_URL,
    CONF_LLM_MODEL,
    CONF_MEMORY_ENABLED,
    CONTEXT_MODE_DIRECT,
    DOMAIN,
)
from custom_components.pepa_sensory_arm_house.exceptions import ServiceUnavailableError
from custom_components.pepa_sensory_arm_house.local_guard import (
    ISSUE_NOT_GUARDING,
    async_check,
    async_get_local_guard,
)

ENTITY_ID = "conversation.pepa_sensory_arm_house"
RENAMED_ID = "conversation.pepa"
REPLY = "Hello from Pepa"


def _add_light(hass: HomeAssistant, object_id: str, name: str, *, reverse: bool) -> None:
    """Register a light, set its state and expose it to Assist."""
    registry = er.async_get(hass)
    entry = registry.async_get_or_create(
        "light", "test", object_id, suggested_object_id=object_id, original_name=name
    )
    if reverse:
        labels = lr.async_get(hass)
        if labels.async_get_label("reverse") is None:
            labels.async_create("reverse")
        registry.async_update_entity(entry.entity_id, labels={"reverse"})
    hass.states.async_set(entry.entity_id, "off", {"friendly_name": name})
    async_expose_entity(hass, conversation.DOMAIN, entry.entity_id, True)


@pytest.fixture
async def pepa(hass: HomeAssistant, enable_custom_integrations: None) -> MockConfigEntry:
    """The integration, set up the way Home Assistant does it, and two lights."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "conversation", {})
    assert await async_setup_component(hass, "intent", {})
    _add_light(hass, "lamp", "living room lamp", reverse=True)
    _add_light(hass, "heater", "bedroom heater", reverse=False)
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Pepa Sensory Arm House",
        data={
            CONF_LLM_BASE_URL: "http://llm.invalid/v1",
            CONF_LLM_API_KEY: "test",
            CONF_LLM_MODEL: "test-model",
            CONF_CONTEXT_MODE: CONTEXT_MODE_DIRECT,
            CONF_MEMORY_ENABLED: False,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def _ask(
    hass: HomeAssistant, text: str, agent_id: str = ENTITY_ID, conversation_id: str | None = None
) -> conversation.ConversationResult:
    """Send a request to an agent the way a voice assistant does."""
    return await async_converse(hass, text, conversation_id, Context(), "en", agent_id)


async def _local_attempt(
    hass: HomeAssistant, text: str, assistant_agent_id: str = ENTITY_ID
) -> intent.IntentResponse | None:
    """Run Home Assistant's prefer-local attempt for an assistant using this agent.

    The agent id is looked up exactly as the pipeline does it, so the test sees
    the id a real request would carry.
    """
    info = conversation.async_get_agent_info(hass, assistant_agent_id)
    assert info is not None
    user_input = conversation.ConversationInput(
        text=text,
        context=Context(),
        conversation_id=None,
        device_id=None,
        satellite_id=None,
        language="en",
        agent_id=info.id,
    )
    with (
        chat_session.async_get_chat_session(hass, context=user_input.context) as session,
        conversation.async_get_chat_log(hass, session, user_input) as chat_log,
    ):
        return await conversation.async_handle_intents(hass, user_input, chat_log)


def _chat_log(hass: HomeAssistant, conversation_id: str) -> list[tuple[str, str | None]]:
    """The user and assistant lines of one conversation in the shared chat log."""
    chat_log = hass.data[DATA_CHAT_LOGS][conversation_id]
    return [(c.role, c.content) for c in chat_log.content if c.role in ("user", "assistant")]


async def test_setup_adds_one_entity_and_no_warning(
    hass: HomeAssistant, pepa: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """One entity, only that registration, and no notice that this stops working."""
    entries = er.async_entries_for_config_entry(er.async_get(hass), pepa.entry_id)
    assert [e.entity_id for e in entries] == [ENTITY_ID]
    assert conversation.async_get_agent_info(hass, ENTITY_ID) is not None
    assert conversation.async_get_agent_info(hass, pepa.entry_id) is None
    assert "ConversationEntity" not in caplog.text
    assert "2027.6" not in caplog.text


async def test_control_is_not_declared(hass: HomeAssistant, pepa: MockConfigEntry) -> None:
    """Declaring it would send state questions to the language model."""
    assert not hass.states.get(ENTITY_ID).attributes["supported_features"]


async def test_reply_reaches_the_person_and_the_chat_log(
    hass: HomeAssistant, pepa: MockConfigEntry
) -> None:
    """A reply is spoken and logged once, turn after turn."""
    with patch.object(HomeAgent, "process_message", AsyncMock(return_value=REPLY)):
        first = await _ask(hass, "hi")
        second = await _ask(hass, "hi again", conversation_id=first.conversation_id)

    assert first.response.speech["plain"]["speech"] == REPLY
    assert second.conversation_id == first.conversation_id
    assert _chat_log(hass, first.conversation_id) == [
        ("user", "hi"),
        ("assistant", REPLY),
        ("user", "hi again"),
        ("assistant", REPLY),
    ]


async def test_error_message_is_logged(hass: HomeAssistant, pepa: MockConfigEntry) -> None:
    """What the person hears when the model is down is in the chat log too."""
    down = AsyncMock(side_effect=ServiceUnavailableError("down"))
    with patch.object(HomeAgent, "process_message", down):
        result = await _ask(hass, "hi")
    spoken = result.response.speech["plain"]["speech"]
    assert "temporarily unavailable" in spoken
    assert _chat_log(hass, result.conversation_id) == [("user", "hi"), ("assistant", spoken)]


async def test_reply_already_in_the_log_is_not_repeated(
    hass: HomeAssistant, pepa: MockConfigEntry
) -> None:
    """The streaming path logs its own reply; the entity must not add it again."""

    async def streamed(self, user_input):
        chat_log = current_chat_log.get()
        chat_log.async_add_assistant_content_without_tools(
            conversation.AssistantContent(agent_id=user_input.agent_id, content=REPLY)
        )
        return conversation.async_get_result_from_chat_log(user_input, chat_log)

    with patch.object(HomeAgent, "_async_process_turn", streamed):
        result = await _ask(hass, "hi")
    assert _chat_log(hass, result.conversation_id) == [("user", "hi"), ("assistant", REPLY)]


async def test_guard_is_on_for_the_entity(hass: HomeAssistant, pepa: MockConfigEntry) -> None:
    """Reversible runs locally, anything else is handed to Pepa, questions are answered."""
    on = async_mock_service(hass, "light", "turn_on")
    assert await _local_attempt(hass, "turn on the bedroom heater") is None
    assert on == []
    assert await _local_attempt(hass, "turn on the living room lamp") is not None
    assert [c.data["entity_id"] for c in on] == [["light.lamp"]]
    answer = await _local_attempt(hass, "is the bedroom heater on?")
    assert answer.response_type is intent.IntentResponseType.QUERY_ANSWER
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_NOT_GUARDING) is None


async def test_guard_follows_a_rename(hass: HomeAssistant, pepa: MockConfigEntry) -> None:
    """Renaming the entity changes the agent id; the guard must know the new one."""
    calls = async_mock_service(hass, "light", "turn_on")
    er.async_get(hass).async_update_entity(ENTITY_ID, new_entity_id=RENAMED_ID)
    await hass.async_block_till_done()

    guard = async_get_local_guard(hass)
    assert guard.agent_ids == {RENAMED_ID}
    assert await _local_attempt(hass, "turn on the bedroom heater", RENAMED_ID) is None
    assert calls == []
    assert async_check(hass, guard) == []


async def test_guard_survives_a_reload(hass: HomeAssistant, pepa: MockConfigEntry) -> None:
    """Saving the options reloads the entry; the guard comes back with it."""
    calls = async_mock_service(hass, "light", "turn_on")
    assert await hass.config_entries.async_reload(pepa.entry_id)
    await hass.async_block_till_done()

    assert async_get_local_guard(hass).agent_ids == {ENTITY_ID}
    assert await _local_attempt(hass, "turn on the bedroom heater") is None
    assert calls == []


async def test_unload_removes_the_agent_and_the_guard(
    hass: HomeAssistant, pepa: MockConfigEntry
) -> None:
    """Nothing answers for Pepa afterwards, and the intent handlers are restored."""
    assert await hass.config_entries.async_unload(pepa.entry_id)
    await hass.async_block_till_done()

    assert pepa.state is ConfigEntryState.NOT_LOADED
    assert conversation.async_get_agent_info(hass, ENTITY_ID) is None
    guard = async_get_local_guard(hass)
    assert not guard.active
    assert guard.wrapped == {}


async def test_check_reports_an_entity_the_guard_does_not_know(
    hass: HomeAssistant, pepa: MockConfigEntry
) -> None:
    """If the guard ever lost track of the entity, it must say so."""
    guard = async_get_local_guard(hass)
    assert async_check(hass, guard) == []
    guard.agent_ids = {"conversation.old_name"}
    assert async_check(hass, guard) == [f"requests not recognized for: {ENTITY_ID}"]
    guard.agent_ids = {ENTITY_ID}
