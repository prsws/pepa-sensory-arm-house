"""Check the question Pepa is about to ask before the person hears it.

When an action is held (see confirmation.py) the language model writes the
yes-or-no question. This module decides, with fixed word lists and no second
model, whether that question is clean. Five facts must hold:

1. it names the held device, and no other;
2. it says what will happen to it, with every number being set;
3. nothing in the reply claims the action was done, is under way, or failed;
4. it is one yes-or-no question, at the end of the reply;
5. it is in the assistant's language.

What will happen follows the service that will run on that kind of device, not
the name of the tool's action: for a lock, ``turn_off`` means unlock.

Accents count in every list except device names: without them "apagué" (I turned
it off) and "apague" (that I turn it off) are the same word.

The specification is docs/CONFIRMATION_WORDING.md; the lists are in
question_words.yaml. The check is pure: it holds nothing and speaks nothing.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import yaml
from homeassistant.core import HomeAssistant

from .const import ACTION_SET_VALUE, ACTION_TOGGLE, ACTION_TURN_OFF, ACTION_TURN_ON

QUESTION_WORDS_FILE: Final = Path(__file__).parent / "question_words.yaml"
DATA_QUESTION_WORDS: Final = "pepa_question_words"

LANGUAGES: Final = ("es", "en")

# Why a question was rejected.
REASON_DEVICE: Final = "device"
REASON_ACTION: Final = "action"
REASON_CLAIM: Final = "claim"
REASON_QUESTION: Final = "question"
REASON_LANGUAGE: Final = "language"

# What turn_on and turn_off do, by domain, as the groups in question_words.yaml.
# Domains that are not listed turn on and off.
_ON_OFF: Final[dict[str, tuple[str | None, str | None]]] = {
    "cover": ("open", "close"),
    "valve": ("open", "close"),
    "lock": ("lock", "unlock"),
    "vacuum": ("start", "return"),
    "lawn_mower": ("start", "return"),
    "alarm_control_panel": ("arm", "disarm"),
    "button": ("press", None),
    "input_button": ("press", None),
}
_RUNNABLE: Final = ("scene", "script")

# How the held action is described to the model.
_DESCRIPTIONS: Final[dict[str, str]] = {
    "on": "turn it on",
    "off": "turn it off",
    "run": "run it",
    "open": "open it",
    "close": "close it",
    "lock": "lock it",
    "unlock": "unlock it",
    "start": "start it",
    "return": "send it back to its base",
    "arm": "arm it",
    "disarm": "disarm it",
    "press": "press it",
    "set": "change its setting",
    "toggle": "toggle it",
}

# Stands for a device name once it has been found. Not a word in any list.
_NAME: Final = "\N{WHITE SQUARE}"
# "*" in a list entry: up to four words, but never past another on/off/up/down.
_GAP: Final = r"(?: (?!(?:on|off|up|down)(?: |$))\S+){0,4}"
_NUMBER: Final = re.compile(r"\d+(?:[.,]\d+)?")
_SENTENCE_END: Final = re.compile(r"(?<=[.!?…])\s+|\n+|(?=¿)")


def _words(text: str) -> list[str]:
    """Split into lower-case words, keeping accents and dropping apostrophes.

    A number with decimals is one word.
    """
    plain = unicodedata.normalize("NFC", text).casefold()
    plain = plain.replace("'", "").replace("’", "")
    return re.findall(r"\d+[.,]\d+|\w+", plain)


def _without_accents(word: str) -> str:
    decomposed = unicodedata.normalize("NFKD", word)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def format_number(value: float) -> str:
    """Write a number the way it is said: 22.0 is "22"."""
    return f"{value:g}" if abs(value) < 1e6 else str(int(value))


@dataclass(frozen=True)
class QuestionFacts:
    """What the question about one held action must get right."""

    # The name used when Pepa speaks about the device, and what else it is called.
    name: str
    aliases: tuple[str, ...] = ()
    # Names and aliases of the other devices the person can ask about.
    other_names: tuple[str, ...] = ()
    # Groups in question_words.yaml that describe the action. Empty: no list
    # describes it, so no question can pass.
    actions: tuple[str, ...] = ()
    # Groups that may also appear without contradicting the action.
    also_allowed: tuple[str, ...] = ()
    numbers: tuple[float, ...] = ()

    @property
    def description(self) -> str:
        """Say what will happen, for the message to the model."""
        return _DESCRIPTIONS.get(self.actions[0], "do it") if self.actions else "do it"


def action_groups(domain: str, action: str) -> tuple[str, ...]:
    """Return the word groups that say what ``action`` does to this kind of device."""
    if action == ACTION_SET_VALUE:
        return ("set",)
    if action == ACTION_TOGGLE:
        return ("toggle",)
    if action not in (ACTION_TURN_ON, ACTION_TURN_OFF):
        return ()
    if domain in _RUNNABLE and action == ACTION_TURN_ON:
        return ("run", "on")
    on, off = _ON_OFF.get(domain, ("on", "off"))
    group = on if action == ACTION_TURN_ON else off
    return (group,) if group else ()


def spoken_numbers(parameters: Mapping[str, Any] | None) -> tuple[float, ...]:
    """Return the numbers in an action's parameters, as a person would say them.

    Lists (a color as red, green and blue) are left out, and so are values that
    are not numbers.
    """
    numbers: list[float] = []
    for key, value in (parameters or {}).items():
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            continue
        try:
            number = float(value)
        except ValueError:
            continue
        if key == "volume_level":
            number = round(number * 100, 1)
        numbers.append(number)
    return tuple(numbers)


def build_facts(
    *,
    entity_id: str,
    name: str,
    action: str,
    parameters: Mapping[str, Any] | None = None,
    aliases: Iterable[str] = (),
    other_names: Iterable[str] = (),
) -> QuestionFacts:
    """Collect what the question about this action must get right."""
    numbers = spoken_numbers(parameters)
    return QuestionFacts(
        name=name,
        aliases=tuple(aliases),
        other_names=tuple(other_names),
        actions=action_groups(entity_id.split(".", 1)[0], action),
        # "Turn it on and set it to 50" describes a turn_on with a brightness.
        also_allowed=("set",) if parameters else (),
        numbers=numbers,
    )


@dataclass(frozen=True)
class _Entry:
    """One line of a word list."""

    pattern: re.Pattern[str]
    size: int
    language: str
    groups: frozenset[str] = frozenset()


def _entry(text: str, language: str, groups: frozenset[str] = frozenset()) -> _Entry | None:
    pattern = ""
    size = 0
    for part in text.split():
        if part == "*":
            pattern += _GAP
            continue
        for word in _words(part):
            pattern += (" " if pattern else "") + re.escape(word)
            size += 1
    if not size:
        return None
    return _Entry(re.compile(rf"(?:(?<= )|^){pattern}(?= |$)"), size, language, groups)


@dataclass(frozen=True)
class QuestionWords:
    """The lists in question_words.yaml, ready to match."""

    actions: tuple[_Entry, ...]
    claims: tuple[_Entry, ...]
    open_questions: tuple[_Entry, ...]
    choices: tuple[_Entry, ...]
    negations: tuple[_Entry, ...]
    not_choices: tuple[_Entry, ...]
    markers: tuple[_Entry, ...]

    @classmethod
    def load(cls, path: Path = QUESTION_WORDS_FILE) -> QuestionWords:
        """Read the lists. Blocking: call it off the event loop."""
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle)

        def entries(section: str) -> tuple[_Entry, ...]:
            return tuple(
                entry
                for language in LANGUAGES
                for text in data[section][language]
                if (entry := _entry(text, language)) is not None
            )

        # The same words can describe more than one action.
        groups: dict[tuple[str, str], set[str]] = {}
        for group, languages in data["actions"].items():
            for language in LANGUAGES:
                for text in languages[language]:
                    groups.setdefault((language, text), set()).add(group)
        actions = [
            entry
            for (language, text), names in groups.items()
            if (entry := _entry(text, language, frozenset(names))) is not None
        ]
        # Longest first, so "cierre con llave" (lock) is not read as "cierre" (close).
        actions.sort(key=lambda entry: entry.size, reverse=True)
        return cls(
            actions=tuple(actions),
            claims=entries("claims"),
            open_questions=entries("open_questions"),
            choices=entries("choices"),
            negations=entries("negations"),
            not_choices=entries("not_choices"),
            markers=entries("markers"),
        )


async def async_get_question_words(hass: HomeAssistant) -> QuestionWords:
    """Return the shared lists, reading them on first use."""
    words: QuestionWords | None = hass.data.get(DATA_QUESTION_WORDS)
    if words is None:
        words = await hass.async_add_executor_job(QuestionWords.load)
        hass.data[DATA_QUESTION_WORDS] = words
    return words


def _any(entries: Iterable[_Entry], text: str) -> bool:
    return any(entry.pattern.search(text) for entry in entries)


def _actions_in(entries: Iterable[_Entry], text: str) -> list[_Entry]:
    """Return the action words in ``text``, each word read once, longest entry first."""
    found: list[_Entry] = []
    for entry in entries:
        text, count = entry.pattern.subn(_NAME, text)
        found.extend([entry] * count)
    return found


@dataclass
class _Names:
    """Finds device names, longest first, and sets them aside."""

    facts: QuestionFacts
    _names: list[tuple[list[str], bool]] = field(init=False)

    def __post_init__(self) -> None:
        def plain(name: str) -> list[str]:
            return [_without_accents(word) for word in _words(name)]

        held = {tuple(plain(name)) for name in (self.facts.name, *self.facts.aliases)}
        others = {tuple(plain(name)) for name in self.facts.other_names} - held
        names = [(list(name), True) for name in held if name]
        names += [(list(name), False) for name in others if name]
        self._names = sorted(names, key=lambda item: len(item[0]), reverse=True)

    def set_aside(self, text: str) -> tuple[str, bool, bool]:
        """Return the words without device names, and whose names were in them.

        The two flags are: the held device was named; another device was named.
        """
        words = _words(text)
        plain = [_without_accents(word) for word in words]
        kept: list[str] = []
        held = other = False
        index = 0
        while index < len(words):
            for name, is_held in self._names:
                if plain[index : index + len(name)] == name:
                    kept.append(_NAME)
                    held, other = held or is_held, other or not is_held
                    index += len(name)
                    break
            else:
                kept.append(words[index])
                index += 1
        return " ".join(kept), held, other


def check_question(
    reply: str, facts: QuestionFacts, language: str, words: QuestionWords
) -> list[str]:
    """Return why ``reply`` is not a clean question; empty when it is."""
    # Quotes, emphasis and emoji after the question mark do not change it.
    text = re.sub(r"[^\w?]+$", "", reply)
    sentences = [part.strip() for part in _SENTENCE_END.split(text) if part and part.strip()]
    question = sentences[-1] if sentences else ""

    names = _Names(facts)
    asked, names_held, names_other = names.set_aside(question)
    before = [names.set_aside(sentence)[0] for sentence in sentences[:-1]]
    reasons: list[str] = []

    # 1. The device.
    if not names_held or names_other:
        reasons.append(REASON_DEVICE)

    # 2. What will happen.
    found = _actions_in(words.actions, asked)
    right = [entry for entry in found if entry.groups & set(facts.actions)]
    allowed = set(facts.actions) | set(facts.also_allowed)
    spoken = {
        float(number.group().replace(",", "."))
        for word in asked.split()
        if (number := _NUMBER.match(word))
    }
    if (
        not right
        or any(not entry.groups & allowed for entry in found)
        or any(number not in spoken for number in facts.numbers)
    ):
        reasons.append(REASON_ACTION)

    # 3. No false claims, anywhere.
    if _any(words.claims, asked) or any(
        _any(words.claims, sentence) or _any(words.actions, sentence) for sentence in before
    ):
        reasons.append(REASON_CLAIM)

    # 4. One yes-or-no question, at the end.
    core = asked
    for entry in words.not_choices:
        core = entry.pattern.sub("", core)
    if (
        not text.endswith("?")
        or len(re.findall(r"\?+", text)) != 1
        or _any(words.open_questions, asked)
        or _any(words.choices, core)
        or _any(words.negations, core)
    ):
        reasons.append(REASON_QUESTION)

    # 5. The assistant's language.
    foreign = [entry for entry in words.markers if entry.language != language]
    if (right and not any(entry.language == language for entry in right)) or any(
        _any(foreign, sentence) for sentence in (*before, asked)
    ):
        reasons.append(REASON_LANGUAGE)

    return reasons
