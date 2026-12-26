"""Conversation platform: the entity Home Assistant's voice assistants talk to.

The entity is deliberately thin. It hands each turn to the entry's ``HomeAgent``,
which does the thinking, and takes care of what belongs to being an entity:

- The local handling guard follows the entity. The guard recognizes requests for
  Pepa by the entity id, so it is switched on when the entity is added, moved
  when the entity is renamed, and switched off when the entity is removed. See
  local_guard.py and docs/LOCAL_HANDLING_GUARD.md.
- Every reply ends up in Home Assistant's shared chat log. The streaming path
  writes there by itself; replies that take another path are added here.

Conversation history (what the model reads) is separate: conversation_history.py.
"""

from __future__ import annotations

from typing import Literal

from homeassistant.components import conversation as ha_conversation
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MATCH_ALL
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import local_guard
from .agent import HomeAgent
from .const import DOMAIN


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add the conversation entity of one config entry."""
    agent: HomeAgent = hass.data[DOMAIN][entry.entry_id]["agent"]
    async_add_entities([PepaConversationEntity(entry, agent)])


class PepaConversationEntity(ha_conversation.ConversationEntity):
    """Pepa, as Home Assistant's voice assistants see her."""

    # Not declared on purpose: ConversationEntityFeature.CONTROL. With it, Home
    # Assistant stops answering state questions ("is the lamp on?") locally and
    # sends them to the language model, which is slower.

    def __init__(self, entry: ConfigEntry, agent: HomeAgent) -> None:
        """Initialize the entity for one config entry."""
        self._agent = agent
        self._attr_unique_id = entry.entry_id
        self._attr_name = entry.title

    @property
    def supported_languages(self) -> list[str] | Literal["*"]:
        """Every language: understanding is up to the language model."""
        return MATCH_ALL

    async def async_added_to_hass(self) -> None:
        """Guard Home Assistant's local handling for requests to this entity."""
        await super().async_added_to_hass()
        local_guard.async_enable(self.hass, self.entity_id)

    @callback
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Keep the guard on through a rename: add the new id, then drop the old."""
        super().async_entity_id_changed(old_entity_id)
        local_guard.async_enable(self.hass, self.entity_id)
        local_guard.async_disable(self.hass, old_entity_id)

    async def async_will_remove_from_hass(self) -> None:
        """Stop guarding: requests can no longer reach this entity."""
        local_guard.async_disable(self.hass, self.entity_id)
        await super().async_will_remove_from_hass()

    async def _async_handle_message(
        self,
        user_input: ha_conversation.ConversationInput,
        chat_log: ha_conversation.ChatLog,
    ) -> ha_conversation.ConversationResult:
        """Hand the turn to the agent and make sure the reply is in the chat log."""
        before = len(chat_log.content)
        result = await self._agent.async_process(user_input)
        self._async_log_reply(chat_log, before, result)
        return result

    @callback
    def _async_log_reply(
        self,
        chat_log: ha_conversation.ChatLog,
        before: int,
        result: ha_conversation.ConversationResult,
    ) -> None:
        """Add the spoken reply to the chat log unless this turn already did."""
        speech = result.response.speech.get("plain", {}).get("speech")
        if not speech:
            return
        if len(chat_log.content) > before:
            last = chat_log.content[-1]
            if isinstance(last, ha_conversation.AssistantContent) and last.content == speech:
                return
        chat_log.async_add_assistant_content_without_tools(
            ha_conversation.AssistantContent(agent_id=self.entity_id, content=speech)
        )
