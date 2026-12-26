"""What one turn holds, and the only way it can end up waiting for a yes.

The confirmation gate (confirmation.py) holds an action that cannot be undone.
From that moment until the turn ends, this module stands between the language
model and the person:

- the model's words are collected instead of being spoken
  (``async_filter_stream`` when streaming, ``async_call_model`` when not);
- the finished reply is checked (question_check.py). A clean question is passed
  on; otherwise the held action is cancelled and a fixed sentence takes its place;
- the user's answer is awaited only if the turn ends with exactly the question
  that passed (``async_finish``).

One rule covers everything else: a held action survives its turn only if its
question passed. However the turn ends (an error, an empty reply, a restart
without streaming, a cancelled task), leaving ``held_turn`` cancels what is left.

The turn lives in a context variable, like the request origin, so the tool calls
a turn starts find the turn they belong to. The specification is
docs/CONFIRMATION_WORDING.md.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from homeassistant.components.conversation import AssistantContentDeltaDict
from homeassistant.core import HomeAssistant, callback

from .confirmation import (
    OUTCOME_QUESTION_FAILED,
    OUTCOME_QUESTION_MISSING,
    OUTCOME_QUESTION_PASSED,
    OUTCOME_QUESTION_TIMEOUT,
    OUTCOME_TOO_MANY,
    HeldAction,
    async_get_confirmation_gate,
    cancelled_sentence,
    clamp_question_timeout,
    reply_language,
)
from .question_check import async_get_question_words, check_question
from .request_origin import RequestOrigin

_LOGGER = logging.getLogger(__name__)

# The reason given when the check itself broke: nothing passes then.
REASON_ERROR = "error"


class HeldTurn:
    """The actions one turn holds, and the state of the question about them."""

    def __init__(self, hass: HomeAssistant, origin: RequestOrigin | None) -> None:
        """Start with nothing held."""
        self._hass = hass
        self._origin = origin
        self._held: list[HeldAction] = []
        self._held_since = 0.0
        self._question_ms = 0
        # The question that passed, word for word.
        self._approved: str | None = None
        # Set when the outcome no longer depends on what the model says.
        self._decided: str | None = None
        # Words already went out to the person in this turn.
        self._words_out = False
        # The person can no longer hear a new reply in this turn.
        self._unheard = False
        # Another action ran in this turn.
        self.acted = False

    @property
    def holding(self) -> bool:
        """Return whether an action is held and its question is not settled."""
        return bool(self._held) and self._approved is None

    @callback
    def async_add(self, held: HeldAction) -> bool:
        """Hold an action. Returns False when exactly this action is already held."""
        if any(held.same_as(other) for other in self._held):
            return False
        if not self._held:
            self._held_since = time.monotonic()
        self._held.append(held)
        if len(self._held) > 1:
            self._decided = OUTCOME_TOO_MANY
        return True

    @callback
    def async_give_up(self) -> None:
        """Stop waiting for a question: the turn has no tool rounds left."""
        if self.holding and self._decided is None:
            self._decided = OUTCOME_QUESTION_MISSING

    @callback
    def async_restart(self) -> None:
        """Streaming failed and the turn starts again without it.

        Home Assistant no longer speaks a reply that does not come through the
        stream once it has started to speak, so after that no question can be
        heard in this turn.
        """
        self._async_cancel(OUTCOME_QUESTION_MISSING)
        self._unheard = self._words_out

    async def async_call_model(
        self, call: Callable[[], Awaitable[dict[str, Any]]]
    ) -> dict[str, Any]:
        """Call the model without streaming, within the time a question has.

        Returns an empty response when the outcome no longer depends on the
        model: ``async_review`` then has the sentence to say.
        """
        if not self.holding:
            return await call()
        if self._settled():
            return {}
        try:
            async with asyncio.timeout(self._time_left()):
                return await call()
        except TimeoutError:
            self._decided = OUTCOME_QUESTION_TIMEOUT
            return {}

    async def async_filter_stream(
        self, deltas: AsyncIterable[AssistantContentDeltaDict]
    ) -> AsyncGenerator[AssistantContentDeltaDict, None]:
        """Pass a model's reply on to the chat log, or hold its words back.

        While nothing is held, everything passes as it comes. While something is
        held, the words are collected: they are dropped if the model calls another
        tool, and checked if this is its reply.
        """
        if not self.holding:
            async for delta in deltas:
                if delta.get("content"):
                    self._words_out = True
                yield delta
            return

        words: list[str] = []
        tool_calls: list[Any] = []
        if not self._settled():
            try:
                async with asyncio.timeout(self._time_left()):
                    async for delta in deltas:
                        words.append(delta.get("content") or "")
                        tool_calls.extend(delta.get("tool_calls") or [])
            except TimeoutError:
                self._decided = OUTCOME_QUESTION_TIMEOUT
                tool_calls = []

        yield {"role": "assistant"}
        if tool_calls:
            yield {"tool_calls": tool_calls}
            return
        reply = await self.async_review("".join(words))
        self._words_out = True
        yield {"content": reply}

    async def async_review(self, reply: str) -> str:
        """Return what the person hears: the model's question, or a fixed sentence."""
        if not self.holding:
            return reply
        self._question_ms = self._elapsed_ms()
        language = reply_language(self._hass, self._origin)
        outcome = self._decided
        reasons: list[str] | None = None
        if outcome is None and self._unheard:
            outcome = OUTCOME_QUESTION_MISSING
        if outcome is None and not reply.strip():
            outcome = OUTCOME_QUESTION_MISSING
        if outcome is None:
            try:
                words = await async_get_question_words(self._hass)
                reasons = check_question(reply, self._held[0].facts, language, words)
            except Exception:  # noqa: BLE001 - a broken check must not approve anything
                _LOGGER.exception("Could not check the question; cancelling")
                reasons = [REASON_ERROR]
            if not reasons:
                self._approved = reply
                return reply
            outcome = OUTCOME_QUESTION_FAILED
            _LOGGER.debug("Question rejected (%s): %s", ", ".join(reasons), reply)

        sentence = cancelled_sentence(
            language, [held.name for held in self._held], too_many=outcome == OUTCOME_TOO_MANY
        )
        self._async_cancel(outcome, reasons)
        return sentence

    @callback
    def async_finish(self, speech: str | None) -> None:
        """End the turn with what the person hears.

        Waits for a yes only if that is, word for word, the question that passed:
        an error after the check can still replace it.
        """
        if self._approved is None or speech != self._approved:
            self._async_cancel(OUTCOME_QUESTION_MISSING)
            return
        held = self._held[0]
        gate = async_get_confirmation_gate(self._hass)
        timeout = gate.async_await_answer(held, self._origin)
        if timeout is None:
            self._async_cancel(OUTCOME_QUESTION_MISSING)
            return
        self._async_fire(OUTCOME_QUESTION_PASSED, held, timeout_s=timeout)
        self._async_reset()

    @callback
    def _async_cancel(self, outcome: str, reasons: list[str] | None = None) -> None:
        """Drop everything held, with one event for each action."""
        if self._held and not self._question_ms:
            self._question_ms = self._elapsed_ms()
        for held in self._held:
            _LOGGER.info("Cancelled %s on %s: %s", held.action, held.entity_id, outcome)
            if reasons is None:
                self._async_fire(outcome, held)
            else:
                self._async_fire(outcome, held, reasons=reasons)
        self._async_reset()

    @callback
    def _async_reset(self) -> None:
        self._held = []
        self._approved = None
        self._decided = None
        self._question_ms = 0

    @callback
    def _async_fire(self, outcome: str, held: HeldAction, **extra: Any) -> None:
        async_get_confirmation_gate(self._hass).async_fire(
            outcome,
            self._origin,
            held,
            question_ms=self._question_ms,
            mixed=self.acted,
            **extra,
        )

    def _settled(self) -> bool:
        """Return whether asking the model again could no longer change the outcome."""
        if self._decided is None and self._time_left() <= 0:
            self._decided = OUTCOME_QUESTION_TIMEOUT
        return self._decided is not None

    def _elapsed_ms(self) -> int:
        return int((time.monotonic() - self._held_since) * 1000)

    def _time_left(self) -> float:
        limit = clamp_question_timeout(self._held[0].question_timeout_s)
        return limit - (time.monotonic() - self._held_since)


_current_turn: ContextVar[HeldTurn | None] = ContextVar("pepa_held_turn", default=None)


def current_turn() -> HeldTurn | None:
    """Return the turn being processed, or None where nobody can be asked."""
    return _current_turn.get()


@contextmanager
def held_turn(hass: HomeAssistant, origin: RequestOrigin | None) -> Iterator[HeldTurn]:
    """Open a turn; whatever it still holds at the end is cancelled."""
    turn = HeldTurn(hass, origin)
    token = _current_turn.set(turn)
    try:
        yield turn
    finally:
        _current_turn.reset(token)
        turn.async_finish(None)
