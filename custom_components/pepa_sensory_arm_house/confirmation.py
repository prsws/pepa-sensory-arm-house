"""Ask before acting on what cannot be undone.

An entity is reversible only when it, or its device, carries the user-declared
``reverse`` label. Without it the entity is not reversible: that is Pepa's default, so a new
or forgotten device fails closed.

For an entity that is not reversible, ``ha_control`` does not call the service.
It hands the action to the confirmation gate, which:

1. holds the exact action (entity, service and data) for the rest of the turn
   (see held_turn) and tells the model to ask the user a yes-or-no question;
2. once that question has been checked and handed over, waits for the user's next
   words from the same satellite or conversation (see awaiting_reply), for a
   configurable time (1 to 60 s, default 10 s);
3. decides in code, not in the model, whether those words are a yes:
   - yes: runs exactly the held action and answers with a fixed sentence;
   - no: cancels it and says so;
   - anything else: cancels it silently and the turn goes to the model as usual.

The model cannot approve anything: it only phrases the question, and code checks
the question before the person hears it (see question_check). An action whose
question did not pass is cancelled at the end of its turn. The rules are in
docs/CONFIRMATION_WORDING.md.

Requests that arrive through the integration's service (automations, scripts,
other arms) cannot be confirmed, because nobody is there to answer. They are
refused, whoever sent them: the Sensory Arm's authority limits bind every caller.

The decision is made by a ``ReplyDecider``. The one in use matches the whole
reply against fixed word lists in ``confirm_words.yaml``. A decision model can
take its place later (see ``ModelReplyDecider``).

Every step fires a ``pepa_confirm`` event. Nothing failed when an action is held
or cancelled, so no notification is created.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol

import yaml
from homeassistant.core import HomeAssistant, callback

from .awaiting_reply import async_get_awaiting_replies, origin_key
from .question_check import QuestionFacts, format_number
from .request_origin import RequestOrigin
from .verify_alert import _language as reply_language

if TYPE_CHECKING:
    from .held_turn import HeldTurn

_LOGGER = logging.getLogger(__name__)

DATA_CONFIRMATION_GATE: Final = "pepa_confirmation_gate"

KIND_CONFIRM: Final = "confirm"
EVENT_PEPA_CONFIRM: Final = "pepa_confirm"

# Seconds to wait for the answer: configurable within these limits.
CONFIRM_TIMEOUT_MIN: Final = 1
CONFIRM_TIMEOUT_MAX: Final = 60
CONFIRM_TIMEOUT_DEFAULT: Final = 10

# Seconds the model has to write the question: configurable within these limits.
QUESTION_TIMEOUT_MIN: Final = 1
QUESTION_TIMEOUT_MAX: Final = 30
QUESTION_TIMEOUT_DEFAULT: Final = 5

DECISION_YES: Final = "yes"
DECISION_NO: Final = "no"
DECISION_OTHER: Final = "other"

# pepa_confirm outcomes.
OUTCOME_HELD: Final = "held"
OUTCOME_REFUSED: Final = "refused"
OUTCOME_CONFIRMED: Final = "confirmed"
OUTCOME_DECLINED: Final = "declined"
OUTCOME_CANCELLED: Final = "cancelled"
OUTCOME_FAILED: Final = "failed"
OUTCOME_QUESTION_PASSED: Final = "question_passed"
OUTCOME_QUESTION_FAILED: Final = "question_failed"
OUTCOME_QUESTION_TIMEOUT: Final = "question_timeout"
OUTCOME_QUESTION_MISSING: Final = "question_missing"
OUTCOME_TOO_MANY: Final = "too_many"
# Plus the awaiting_reply drop reasons: expired, replaced, stopped.

CONFIRM_WORDS_FILE: Final = Path(__file__).parent / "confirm_words.yaml"

_SENTENCES: Final[dict[str, dict[str, str]]] = {
    "es": {
        "done": "Listo.",
        "started": "Dale, ya lo mandé. Te aviso si no termina.",
        "sent": "Enviado.",
        "declined": "Ok, no lo hago.",
        "failed": "No pude hacerlo.",
        "not_done": "No hice nada con {names}.",
        "ask_again": "Pídemelo otra vez.",
        "one_at_a_time": "Pídeme una cosa a la vez.",
    },
    "en": {
        "done": "Done.",
        "started": "On it. I'll tell you if it doesn't finish.",
        "sent": "Sent.",
        "declined": "Okay, I won't.",
        "failed": "I couldn't do it.",
        "not_done": "I didn't do anything with {names}.",
        "ask_again": "Please ask me again.",
        "one_at_a_time": "Please ask me for one thing at a time.",
    },
}

# How the assistant's language is named to the model.
_LANGUAGE_NAMES: Final[dict[str, str]] = {"es": "Spanish", "en": "English"}


def _clamp(value: Any, low: int, high: int, default: int) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, seconds))


def clamp_timeout(value: Any) -> int:
    """Return a usable wait in seconds (1 to 60; the default when unreadable)."""
    return _clamp(value, CONFIRM_TIMEOUT_MIN, CONFIRM_TIMEOUT_MAX, CONFIRM_TIMEOUT_DEFAULT)


def clamp_question_timeout(value: Any) -> int:
    """Return a usable time for the question (1 to 30; the default when unreadable)."""
    return _clamp(value, QUESTION_TIMEOUT_MIN, QUESTION_TIMEOUT_MAX, QUESTION_TIMEOUT_DEFAULT)


def cancelled_sentence(language: str, names: Sequence[str], *, too_many: bool = False) -> str:
    """Say that nothing was done with these devices, and what to do now."""
    sentences = _SENTENCES[language]
    names = list(dict.fromkeys(names))
    joined = names[0]
    if len(names) > 1 and language == "es":
        joined = ", con ".join(names[:-1]) + f" ni con {names[-1]}"
    elif len(names) > 1:
        joined = ", ".join(names[:-1]) + f" or {names[-1]}"
    then = sentences["one_at_a_time" if too_many else "ask_again"]
    return f"{sentences['not_done'].format(names=joined)} {then}"


@dataclass(frozen=True)
class HeldAction:
    """One action that waits for the user's yes."""

    entity_id: str
    action: str
    parameters: dict[str, Any]
    # What the question about it must get right.
    facts: QuestionFacts
    # Performs exactly this action once the user confirms it.
    run: Callable[[], Awaitable[dict[str, Any]]]
    timeout_s: Any = None
    question_timeout_s: Any = None

    @property
    def name(self) -> str:
        """The name Pepa uses for the device."""
        return self.facts.name

    @property
    def base(self) -> dict[str, Any]:
        """The part every event about this action carries."""
        return {"entity_id": self.entity_id, "action": self.action}

    def same_as(self, other: HeldAction) -> bool:
        """Return whether both would do exactly the same."""
        return (self.entity_id, self.action, self.parameters) == (
            other.entity_id,
            other.action,
            other.parameters,
        )


def normalize(text: str) -> str:
    """Lower-case, drop accents and punctuation, and collapse spaces."""
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    plain = plain.replace("'", "").replace("’", "")
    return " ".join(re.sub(r"[^\w]+", " ", plain).split())


class ReplyDecider(Protocol):
    """Decides whether a reply is a yes, a no, or something else."""

    async def async_decide(self, text: str, language: str | None) -> str:
        """Return DECISION_YES, DECISION_NO or DECISION_OTHER."""


class WordListDecider:
    """Matches the whole reply against the fixed lists in confirm_words.yaml."""

    def __init__(self, hass: HomeAssistant, path: Path = CONFIRM_WORDS_FILE) -> None:
        """Initialize; the lists are read on first use, off the event loop."""
        self._hass = hass
        self._path = path
        self._yes: frozenset[str] | None = None
        self._no: frozenset[str] = frozenset()

    def _load(self) -> tuple[frozenset[str], frozenset[str]]:
        with open(self._path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}

        def _phrases(section: Any) -> frozenset[str]:
            phrases: set[str] = set()
            if isinstance(section, dict):
                for words in section.values():
                    for word in words or ():
                        normalized = normalize(str(word))
                        if normalized:
                            phrases.add(normalized)
            return frozenset(phrases)

        return _phrases(data.get("yes")), _phrases(data.get("no"))

    async def async_decide(self, text: str, language: str | None) -> str:
        """Return the decision for ``text`` (both languages are always accepted)."""
        if self._yes is None:
            self._yes, self._no = await self._hass.async_add_executor_job(self._load)
        reply = normalize(text)
        if reply in self._yes:
            return DECISION_YES
        if reply in self._no:
            return DECISION_NO
        return DECISION_OTHER


class ModelReplyDecider:
    """Placeholder for a decision model that classifies the reply.

    Not wired in. A model could read replies the word lists miss ("sí, pero
    rápido"), but it must keep the same contract: anything it is not sure is a
    yes is DECISION_OTHER, so a doubtful reply still cancels.
    """

    async def async_decide(self, text: str, language: str | None) -> str:
        """Not implemented yet."""
        raise NotImplementedError("A decision model for replies is not built yet")


class ConfirmationGate:
    """Holds actions that cannot be undone until the user confirms them."""

    def __init__(self, hass: HomeAssistant, decider: ReplyDecider | None = None) -> None:
        """Initialize with the word-list decider unless another is given."""
        self._hass = hass
        self.decider: ReplyDecider = decider or WordListDecider(hass)

    @callback
    def async_hold(
        self, held: HeldAction, turn: HeldTurn | None, origin: RequestOrigin | None
    ) -> dict[str, Any]:
        """Hold the action for this turn and return what the model is told.

        Nothing is awaited from the user yet: that starts when the turn ends with
        a question that passed (see held_turn).
        """
        if turn is None or origin_key(origin) is None:
            self.async_fire(OUTCOME_REFUSED, origin, held)
            _LOGGER.info(
                "Refused %s on %s: cannot be confirmed from here", held.action, held.entity_id
            )
            return {
                "success": False,
                "confirmation_required": True,
                **held.base,
                "message": (
                    f"Not done. {held.name} is not marked as reversible, so it needs a person's "
                    f"confirmation, and this request came through a channel where nobody can "
                    f"confirm it. Report that it was not done and needs a person to confirm."
                ),
            }

        if turn.async_add(held):
            self.async_fire(OUTCOME_HELD, origin, held)
            _LOGGER.info("Held %s on %s for confirmation", held.action, held.entity_id)
        return {
            "success": False,
            "confirmation_required": True,
            **held.base,
            "message": self._instructions(held, origin),
        }

    def _instructions(self, held: HeldAction, origin: RequestOrigin | None) -> str:
        """Tell the model how to ask, in terms that pass the question check."""
        language = _LANGUAGE_NAMES[reply_language(self._hass, origin)]
        numbers = ", ".join(format_number(number) for number in held.facts.numbers)
        with_numbers = f", with these numbers in digits: {numbers}" if numbers else ""
        return (
            f"Not done yet: it needs the user's yes. Reply with one yes-or-no question in "
            f'{language} and nothing else. The question must say "{held.name}" and that you '
            f"would {held.facts.description}{with_numbers}. Do not say it was done or that it "
            f"failed. Do not call ha_control again for this request: the user's answer is "
            f"handled automatically."
        )

    @callback
    def async_await_answer(self, held: HeldAction, origin: RequestOrigin | None) -> int | None:
        """Start waiting for the user's yes or no. Returns the wait in seconds.

        Returns None if nobody can answer; nothing is awaited then.
        """
        timeout = clamp_timeout(held.timeout_s)

        @callback
        def _on_drop(reason: str) -> None:
            self.async_fire(reason, origin, held)

        async def _on_reply(text: str) -> str | None:
            return await self._async_on_reply(text, origin, held)

        awaiting = async_get_awaiting_replies(self._hass)
        if not awaiting.async_expect(origin, KIND_CONFIRM, _on_reply, timeout, _on_drop):
            return None
        return timeout

    async def _async_on_reply(
        self, text: str, origin: RequestOrigin | None, held: HeldAction
    ) -> str | None:
        language = reply_language(self._hass, origin)
        sentences = _SENTENCES[language]
        try:
            decision = await self.decider.async_decide(text, origin.language if origin else None)
        except Exception:  # noqa: BLE001 - a broken decider must not approve anything
            _LOGGER.exception("Could not decide the confirmation reply; cancelling")
            decision = DECISION_OTHER

        if decision == DECISION_NO:
            self.async_fire(OUTCOME_DECLINED, origin, held)
            return sentences["declined"]
        if decision != DECISION_YES:
            self.async_fire(OUTCOME_CANCELLED, origin, held)
            return None

        try:
            result = await held.run()
        except Exception as err:  # noqa: BLE001 - say it out loud instead of failing the turn
            _LOGGER.error("Confirmed %s on %s failed: %s", held.action, held.entity_id, err)
            self.async_fire(OUTCOME_FAILED, origin, held, error=str(err))
            return sentences["failed"]

        self.async_fire(OUTCOME_CONFIRMED, origin, held)
        verification = result.get("verification")
        if verification == "pending":
            return sentences["started"]
        if verification == "unverifiable":
            return sentences["sent"]
        return sentences["done"]

    @callback
    def async_fire(
        self, outcome: str, origin: RequestOrigin | None, held: HeldAction, **extra: Any
    ) -> None:
        """Fire a pepa_confirm event about this action."""
        self._hass.bus.async_fire(
            EVENT_PEPA_CONFIRM,
            {
                "outcome": outcome,
                **held.base,
                "channel": origin.channel if origin else None,
                "satellite_id": origin.satellite_id if origin else None,
                "conversation_id": origin.conversation_id if origin else None,
                **extra,
            },
        )


def async_get_confirmation_gate(hass: HomeAssistant) -> ConfirmationGate:
    """Return the shared confirmation gate, creating it on first use."""
    gate: ConfirmationGate | None = hass.data.get(DATA_CONFIRMATION_GATE)
    if gate is None:
        gate = ConfirmationGate(hass)
        hass.data[DATA_CONFIRMATION_GATE] = gate
    return gate
