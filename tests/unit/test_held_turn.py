"""Tests for what one turn holds, and how it ends (held_turn).

The rule under test: a held action survives its turn only if its question
passed, and the person got exactly that question.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.pepa_sensory_arm_house import awaiting_reply
from custom_components.pepa_sensory_arm_house import held_turn as held_turn_module
from custom_components.pepa_sensory_arm_house.awaiting_reply import async_get_awaiting_replies
from custom_components.pepa_sensory_arm_house.confirmation import (
    EVENT_PEPA_CONFIRM,
    HeldAction,
    async_get_confirmation_gate,
)
from custom_components.pepa_sensory_arm_house.held_turn import current_turn, held_turn
from custom_components.pepa_sensory_arm_house.question_check import build_facts
from custom_components.pepa_sensory_arm_house.request_origin import (
    CHANNEL_SATELLITE,
    RequestOrigin,
)

ORIGIN = RequestOrigin(
    channel=CHANNEL_SATELLITE, satellite_id="assist_satellite.sala", language="en"
)
GOOD = "Should I turn off Heater?"
BAD = "I turned off Heater."
NOT_DONE = "I didn't do anything with Heater. Please ask me again."


@pytest.fixture
def hass():
    hass = MagicMock()
    hass.data = {}
    hass.config.language = "en"

    async def run_in_executor(func, *args):
        return func(*args)

    hass.async_add_executor_job = run_in_executor
    with patch.object(awaiting_reply, "async_call_later", return_value=MagicMock()):
        yield hass


@pytest.fixture
def clock():
    """The time the question clock sees; the tests move it by hand."""
    with patch.object(held_turn_module, "time") as fake:
        fake.monotonic.return_value = 100.0
        yield fake.monotonic


def _action(name="Heater", action="turn_off", parameters=None):
    entity_id = f"switch.{name.lower()}"
    return HeldAction(
        entity_id=entity_id,
        action=action,
        parameters=parameters or {},
        facts=build_facts(entity_id=entity_id, name=name, action=action, parameters=parameters),
        run=AsyncMock(return_value={"success": True}),
    )


def _hold(hass, turn, held=None):
    async_get_confirmation_gate(hass).async_hold(held or _action(), turn, ORIGIN)


def _events(hass):
    return [
        call.args[1]
        for call in hass.bus.async_fire.call_args_list
        if call.args[0] == EVENT_PEPA_CONFIRM
    ]


def _outcomes(hass):
    return [event["outcome"] for event in _events(hass)]


def _awaiting(hass):
    return async_get_awaiting_replies(hass).is_awaiting(ORIGIN)


async def _stream(*deltas):
    for delta in deltas:
        yield delta


async def _collect(stream):
    return [delta async for delta in stream]


async def test_passed_question_waits_for_the_answer(hass, clock):
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        clock.return_value = 101.5
        assert await turn.async_review(GOOD) == GOOD
        assert not _awaiting(hass)
        turn.async_finish(GOOD)
    assert _awaiting(hass)
    held, passed = _events(hass)
    assert held["outcome"] == "held"
    assert passed["outcome"] == "question_passed"
    assert passed["timeout_s"] == 10
    assert passed["question_ms"] == 1500
    assert passed["mixed"] is False


async def test_rejected_question_is_cancelled(hass):
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        turn.acted = True
        assert await turn.async_review(BAD) == NOT_DONE
        assert not turn.holding
        turn.async_finish(NOT_DONE)
    assert not _awaiting(hass)
    event = _events(hass)[-1]
    assert event["outcome"] == "question_failed"
    assert {"claim", "question"} <= set(event["reasons"])
    assert event["mixed"] is True
    assert BAD not in str(_events(hass))


async def test_a_broken_check_approves_nothing(hass):
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        with patch.object(held_turn_module, "check_question", side_effect=RuntimeError("x")):
            assert await turn.async_review(GOOD) == NOT_DONE
    assert _events(hass)[-1]["reasons"] == ["error"]
    assert not _awaiting(hass)


async def test_empty_reply(hass):
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        assert await turn.async_review("  ") == NOT_DONE
    assert _outcomes(hass) == ["held", "question_missing"]


async def test_error_after_the_check_cancels(hass):
    """The person got something else than the question that passed."""
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        await turn.async_review(GOOD)
        turn.async_finish("Something unexpected went wrong.")
    assert not _awaiting(hass)
    assert _outcomes(hass) == ["held", "question_missing"]


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_a_turn_that_breaks_leaves_nothing(hass, error):
    with pytest.raises(error):
        with held_turn(hass, ORIGIN) as turn:
            _hold(hass, turn)
            await turn.async_review(GOOD)
            raise error
    assert current_turn() is None
    assert not _awaiting(hass)
    assert _outcomes(hass) == ["held", "question_missing"]


async def test_two_actions_cancel_both(hass):
    model = AsyncMock()
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        _hold(hass, turn, _action("Gate"))
        assert await turn.async_call_model(model) == {}
        speech = await turn.async_review("")
    model.assert_not_called()
    assert speech == (
        "I didn't do anything with Heater or Gate. Please ask me for one thing at a time."
    )
    assert _outcomes(hass) == ["held", "held", "too_many", "too_many"]
    assert not _awaiting(hass)


async def test_the_same_call_again_counts_once(hass):
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        _hold(hass, turn)
        assert await turn.async_review(GOOD) == GOOD
        turn.async_finish(GOOD)
    assert _outcomes(hass) == ["held", "question_passed"]


async def test_other_parameters_are_another_action(hass):
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn, _action(action="set_value", parameters={"value": 1}))
        _hold(hass, turn, _action(action="set_value", parameters={"value": 2}))
        await turn.async_review(GOOD)
    assert _outcomes(hass)[-1] == "too_many"


async def test_slow_model_without_streaming(hass):
    async def never():
        await asyncio.Event().wait()

    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        with patch.object(turn, "_time_left", return_value=0.01):
            assert await turn.async_call_model(never) == {}
        assert await turn.async_review("") == NOT_DONE
    assert _outcomes(hass) == ["held", "question_timeout"]


async def test_time_already_up_does_not_call_the_model(hass, clock):
    """A slow tool can use up the time; the model is not asked in vain."""
    model = AsyncMock()
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        clock.return_value = 105.0
        assert await turn.async_call_model(model) == {}
        assert await turn.async_review("") == NOT_DONE
    model.assert_not_called()
    event = _events(hass)[-1]
    assert (event["outcome"], event["question_ms"]) == ("question_timeout", 5000)


async def test_stream_passes_untouched_when_nothing_is_held(hass):
    deltas = [{"role": "assistant"}, {"content": "Hel"}, {"content": "lo"}]
    with held_turn(hass, ORIGIN) as turn:
        assert await _collect(turn.async_filter_stream(_stream(*deltas))) == deltas


async def test_stream_speaks_only_the_checked_reply(hass):
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        stream = _stream({"role": "assistant"}, {"content": "I turned "}, {"content": "it off."})
        assert await _collect(turn.async_filter_stream(stream)) == [
            {"role": "assistant"},
            {"content": NOT_DONE},
        ]


async def test_stream_drops_words_that_come_with_another_tool_call(hass):
    call = MagicMock()
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        stream = _stream({"role": "assistant"}, {"content": BAD}, {"tool_calls": [call]})
        assert await _collect(turn.async_filter_stream(stream)) == [
            {"role": "assistant"},
            {"tool_calls": [call]},
        ]
        assert turn.holding


async def test_slow_stream(hass):
    closed = asyncio.Event()

    async def slow():
        try:
            yield {"role": "assistant"}
            yield {"content": "Should I "}
            await asyncio.Event().wait()
        finally:
            closed.set()

    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        with patch.object(turn, "_time_left", return_value=0.01):
            deltas = await _collect(turn.async_filter_stream(slow()))
    assert deltas == [{"role": "assistant"}, {"content": NOT_DONE}]
    assert closed.is_set()
    assert _outcomes(hass) == ["held", "question_timeout"]


@pytest.mark.parametrize(("spoken", "expected"), [(True, NOT_DONE), (False, GOOD)])
async def test_restart_after_a_broken_stream(hass, spoken, expected):
    """Once she has begun to speak, a new question is shown but never heard."""
    with held_turn(hass, ORIGIN) as turn:
        if spoken:
            await _collect(turn.async_filter_stream(_stream({"content": "Let me see."})))
        _hold(hass, turn)
        turn.async_restart()
        assert _outcomes(hass) == ["held", "question_missing"]
        _hold(hass, turn)
        speech = await turn.async_review(GOOD)
        turn.async_finish(speech)
    assert speech == expected
    assert _awaiting(hass) is not spoken


async def test_out_of_rounds(hass):
    model = AsyncMock()
    with held_turn(hass, ORIGIN) as turn:
        _hold(hass, turn)
        turn.async_give_up()
        assert await turn.async_call_model(model) == {}
        assert await turn.async_review("") == NOT_DONE
    model.assert_not_called()
    assert _outcomes(hass) == ["held", "question_missing"]
