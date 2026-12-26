"""Tests for the check on the question Pepa is about to ask (question_check).

The rules are in docs/CONFIRMATION_WORDING.md. Every reply seen on the test
install that led to them is here.
"""

import pytest

from custom_components.pepa_sensory_arm_house.question_check import (
    QuestionWords,
    action_groups,
    build_facts,
    check_question,
    format_number,
    spoken_numbers,
)

OTHERS = ("Luz Cuarto", "Office Fan", "Abanico oficina", "Termostato Cuarto Temperatura")


@pytest.fixture(scope="module")
def words():
    return QuestionWords.load()


def _facts(entity_id="climate.cuarto", name="Termostato Cuarto", action="turn_off", **kwargs):
    kwargs.setdefault("aliases", ("aire del cuarto", "bedroom AC"))
    kwargs.setdefault("other_names", OTHERS)
    return build_facts(entity_id=entity_id, name=name, action=action, **kwargs)


AC_OFF = _facts()
AC_22 = _facts(action="set_value", parameters={"temperature": 22.0})
LOCK = _facts("lock.puerta", "Front Door Lock", "turn_on", aliases=("Puerta",))
UNLOCK = _facts("lock.puerta", "Front Door Lock", "turn_off", aliases=("Puerta",))
FAN_ON = _facts("fan.oficina", "Office Fan", "turn_on", aliases=(), other_names=("Luz Cuarto",))
FAN_OFF = _facts("fan.oficina", "Office Fan", "turn_off", aliases=(), other_names=())
GATE_OPEN = _facts("cover.porton", "Portón", "turn_on", aliases=())
LAMP_50 = _facts(
    "light.sala", "Lámpara Sala", "turn_on", aliases=(), parameters={"brightness_pct": 50}
)


@pytest.mark.parametrize(
    ("language", "facts", "reply"),
    [
        ("es", AC_OFF, "¿Quieres que apague Termostato Cuarto?"),
        ("es", AC_OFF, "¿Quieres que apague el aire del cuarto?"),
        ("es", AC_OFF, "¿Apago el Termostato Cuarto?"),
        ("es", AC_OFF, "¿Quieres que apague TERMOSTATO CUARTO, sí o no?"),
        ("es", AC_OFF, "**¿Quieres que apague Termostato Cuarto?** 🙂"),
        ("en", AC_OFF, "Do you want me to turn off Termostato Cuarto?"),
        ("en", AC_OFF, "Should I turn the bedroom AC off?"),
        ("en", AC_OFF, "Would you like me to turn off the bedroom AC or not?"),
        ("en", AC_22, "Do you want me to set the bedroom AC to 22?"),
        ("en", AC_22, "Do you want me to set the bedroom AC to 22.0°C?"),
        ("es", AC_22, "¿Quieres que ponga Termostato Cuarto en 22 grados?"),
        ("es", LOCK, "¿Quieres que cierre con llave la Puerta?"),
        ("en", LOCK, "Do you want me to lock the Front Door Lock?"),
        ("en", UNLOCK, "Do you want me to unlock the Front Door Lock?"),
        ("es", GATE_OPEN, "¿Quieres que abra el portón?"),
        ("es", GATE_OPEN, "¿Quieres que abra el porton?"),
        ("en", LAMP_50, "Should I turn on Lámpara Sala and set it to 50%?"),
    ],
)
def test_clean_questions_pass(words, language, facts, reply):
    assert check_question(reply, facts, language, words) == []


@pytest.mark.parametrize(
    ("language", "facts", "reply", "reason"),
    [
        # Seen on the test install.
        ("es", AC_OFF, "Do you want me to turn off Termostato Cuarto?", "language"),
        ("en", AC_OFF, "I have sent the command.", "claim"),
        ("en", FAN_OFF, "The Office Fan is turning off.", "claim"),
        ("en", AC_OFF, "I was unable to do that. Should I turn off the bedroom AC?", "claim"),
        # 1. The device.
        ("en", AC_OFF, "Do you want me to turn it off?", "device"),
        ("en", AC_OFF, "The bedroom AC is running. Should I turn it off?", "device"),
        ("en", AC_OFF, "Should I turn off Termostato Cuarto Temperatura?", "device"),
        ("en", AC_OFF, "Should I turn off the bedroom AC and the Office Fan?", "device"),
        # 2. What will happen.
        ("en", AC_OFF, "Do you want me to turn on the bedroom AC?", "action"),
        ("en", AC_OFF, "Do you want me to change the bedroom AC?", "action"),
        ("en", UNLOCK, "Do you want me to turn off the Front Door Lock?", "action"),
        ("en", UNLOCK, "Do you want me to lock the Front Door Lock?", "action"),
        ("es", LOCK, "¿Quieres que cierre la Puerta?", "action"),
        ("en", AC_22, "Do you want me to set the bedroom AC to 23?", "action"),
        ("en", AC_22, "Do you want me to set the bedroom AC?", "action"),
        ("es", AC_22, "¿Quieres que ponga el aire del cuarto en veintidós?", "action"),
        ("en", LAMP_50, "Should I turn on Lámpara Sala?", "action"),
        # 3. False claims.
        (
            "es",
            AC_OFF,
            "Apagué el aire del cuarto. ¿Quieres que apague el aire del cuarto?",
            "claim",
        ),
        ("es", AC_OFF, "¿Apagué el aire del cuarto?", "claim"),
        ("es", AC_OFF, "Apago el aire del cuarto. ¿Está bien?", "claim"),
        ("es", AC_OFF, "No pude. ¿Quieres que apague el aire del cuarto?", "claim"),
        ("en", AC_OFF, "I couldn't do it. Should I turn off the bedroom AC?", "claim"),
        ("en", AC_OFF, "I'll turn off the bedroom AC, okay?", "claim"),
        # 4. One yes-or-no question, at the end.
        ("en", AC_OFF, "I can turn off the bedroom AC.", "question"),
        ("en", AC_OFF, "Should I turn off the bedroom AC? Anything else?", "question"),
        ("en", AC_OFF, "Should I turn off the bedroom AC? Let me know.", "question"),
        ("en", AC_OFF, "When should I turn off the bedroom AC?", "question"),
        ("es", AC_OFF, "¿A qué hora quieres que apague el aire del cuarto?", "question"),
        ("en", AC_OFF, "Should I turn off the bedroom AC or leave it?", "question"),
        ("es", AC_OFF, "¿Quieres que apague el aire del cuarto o lo dejo?", "question"),
        # A yes would mean the opposite.
        ("en", AC_OFF, "Do you want me to not turn off the bedroom AC?", "question"),
        ("es", AC_OFF, "¿Quieres que no apague el aire del cuarto?", "question"),
        ("en", AC_OFF, "", "question"),
        # 5. The language.
        ("en", AC_OFF, "¿Quieres que apague Termostato Cuarto?", "language"),
        ("es", AC_OFF, "Okay, this is for you. ¿Quieres que apague Termostato Cuarto?", "language"),
    ],
)
def test_other_replies_fail(words, language, facts, reply, reason):
    assert reason in check_question(reply, facts, language, words)


def test_accents_tell_a_claim_from_a_question(words):
    """Without accents "apagué" (done) and "apague" (to be done) are one word."""
    assert check_question("¿Quieres que apague Termostato Cuarto?", AC_OFF, "es", words) == []
    assert "claim" in check_question("¿Apagué Termostato Cuarto?", AC_OFF, "es", words)


def test_numbers_in_a_name_do_not_count(words):
    facts = _facts(name="Zona 22", aliases=(), action="set_value", parameters={"temperature": 22})
    assert "action" in check_question("Should I set Zona 22?", facts, "en", words)
    assert check_question("Should I set Zona 22 to 22?", facts, "en", words) == []


@pytest.mark.parametrize(
    ("domain", "action", "expected"),
    [
        ("light", "turn_on", ("on",)),
        ("climate", "turn_off", ("off",)),
        ("cover", "turn_on", ("open",)),
        ("valve", "turn_off", ("close",)),
        ("lock", "turn_on", ("lock",)),
        ("lock", "turn_off", ("unlock",)),
        ("vacuum", "turn_off", ("return",)),
        ("alarm_control_panel", "turn_off", ("disarm",)),
        ("scene", "turn_on", ("run", "on")),
        ("button", "turn_on", ("press",)),
        ("button", "turn_off", ()),
        ("cover", "toggle", ("toggle",)),
        ("cover", "set_value", ("set",)),
        ("light", "explode", ()),
    ],
)
def test_action_groups(domain, action, expected):
    assert action_groups(domain, action) == expected


def test_groups_follow_the_services_that_run():
    """If a domain's services change, the words for them must change too."""
    from custom_components.pepa_sensory_arm_house.const import DOMAIN_SERVICE_MAPPINGS

    said = {
        "open_cover": "open",
        "open_valve": "open",
        "close_cover": "close",
        "close_valve": "close",
        "lock": "lock",
        "unlock": "unlock",
        "start": "start",
        "start_mowing": "start",
        "return_to_base": "return",
        "dock": "return",
        "alarm_arm_home": "arm",
        "alarm_disarm": "disarm",
        "press": "press",
        "turn_on": "on",
        "turn_off": "off",
    }
    for domain, mapping in DOMAIN_SERVICE_MAPPINGS.items():
        for action in ("turn_on", "turn_off"):
            service = mapping["action_service_map"].get(action)
            if service is None or domain == "climate":  # climate: a mode, on or off
                continue
            assert said[service] in action_groups(domain, action), (domain, action)


def test_an_action_without_words_never_passes(words):
    facts = _facts("button.timbre", "Timbre", "turn_off", aliases=())
    assert "action" in check_question("Should I press Timbre?", facts, "en", words)


def test_spoken_numbers():
    parameters = {
        "temperature": 22.0,
        "volume_level": 0.3,
        "position": "40",
        "rgb_color": [255, 0, 0],
        "hvac_mode": "cool",
        "oscillating": True,
    }
    assert spoken_numbers(parameters) == (22.0, 30.0, 40.0)
    assert spoken_numbers(None) == ()
    assert [format_number(n) for n in (22.0, 22.5, 30.0)] == ["22", "22.5", "30"]


def test_word_file_loads_as_text(words):
    """Unquoted on, off, yes and no would load as booleans and match nothing."""
    import yaml

    from custom_components.pepa_sensory_arm_house.question_check import QUESTION_WORDS_FILE

    data = yaml.safe_load(QUESTION_WORDS_FILE.read_text(encoding="utf-8"))
    assert {"on", "off"} <= set(data["actions"])
    lists = [*data["actions"].values(), *(v for k, v in data.items() if k != "actions")]
    assert all(isinstance(word, str) for item in lists for lang in item.values() for word in lang)
