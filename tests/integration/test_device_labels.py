"""Labels on a device count for its entities, against a real Home Assistant.

One rule (``house_catalog.async_effective_labels``) feeds three decisions: the
confirmation gate and the verify check in ``ha_control``, the local handling
guard, and the house catalog. Each case below is checked in all of them, so they
cannot drift apart.
"""

import csv
import io
from datetime import timedelta

import pytest
from homeassistant.components import conversation
from homeassistant.components.homeassistant.exposed_entities import async_expose_entity
from homeassistant.core import HomeAssistant
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import label_registry as lr
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed, async_mock_service

from custom_components.pepa_sensory_arm_house.house_catalog import (
    REBUILD_COOLDOWN,
    SENSOR_ENTITY_ID,
    async_effective_labels,
    async_get_house_catalog,
    build_catalog_csv,
)
from custom_components.pepa_sensory_arm_house.local_guard import async_all_reversible
from custom_components.pepa_sensory_arm_house.tools.ha_control import HomeAssistantControlTool
from custom_components.pepa_sensory_arm_house.verify import async_get_verify_manager

LIGHT = "light.lamp"

# where the label is -> does it count for the entity?
CASES = {
    "entity": True,
    "device": True,
    "both": True,
    "neither": False,
    "no_device": False,
    "entity_without_device": True,
    "other_device": False,
    "parent_device": False,
    "area": False,
}


@pytest.fixture
async def house(hass: HomeAssistant) -> HomeAssistant:
    """Home Assistant with Assist and the three labels created."""
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "conversation", {})
    for label in ("reverse", "verify", "volatile", "wifi"):
        lr.async_get(hass).async_create(label)
    return hass


def _device(hass: HomeAssistant, name: str, **kwargs) -> dr.DeviceEntry:
    entry = MockConfigEntry(domain="test", title=name)
    entry.add_to_hass(hass)
    return dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("test", name)}, name=name, **kwargs
    )


def _add_light(hass: HomeAssistant, case: str, label: str) -> dr.DeviceEntry | None:
    """Register an exposed light with ``label`` placed as ``case`` says."""
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    device = None
    if case not in ("no_device", "entity_without_device"):
        parent = _device(hass, "strip")
        device = _device(hass, "lamp", via_device_id=parent.id)
        other = _device(hass, "heater")
        labelled = {"device": device, "both": device, "other_device": other}.get(case)
        if case == "parent_device":
            labelled = parent
        if labelled is not None:
            devices.async_update_device(labelled.id, labels={label, "wifi"})
    entities.async_get_or_create(
        "light",
        "test",
        "lamp",
        suggested_object_id="lamp",
        original_name="Lamp",
        device_id=device.id if device else None,
    )
    if case in ("entity", "both", "entity_without_device"):
        entities.async_update_entity(LIGHT, labels={label})
    if case == "area":
        area = ar.async_get(hass).async_create("Sala", labels={label})
        devices.async_update_device(device.id, area_id=area.id)
    hass.states.async_set(LIGHT, "off", {"friendly_name": "Lamp"})
    async_expose_entity(hass, conversation.DOMAIN, LIGHT, True)
    return device


def _row(csv_text: str) -> dict[str, str]:
    return next(r for r in csv.DictReader(io.StringIO(csv_text)) if r["entity_id"] == LIGHT)


@pytest.mark.parametrize(("case", "counts"), CASES.items(), ids=CASES)
async def test_reverse_means_the_same_everywhere(
    house: HomeAssistant, case: str, counts: bool
) -> None:
    """The gate, the local guard and the catalog agree on every placement."""
    _add_light(house, case, "reverse")
    calls = async_mock_service(house, "light", "turn_on")

    result = await HomeAssistantControlTool(house, {LIGHT}).execute(
        action="turn_on", entity_id=LIGHT
    )
    assert len(calls) == (1 if counts else 0)
    assert result.get("confirmation_required", False) is not counts
    assert async_all_reversible(house, [house.states.get(LIGHT)]) is counts
    text, _ = build_catalog_csv(house, frozenset({LIGHT}))
    assert _row(text)["reverse"] == ("true" if counts else "false")


@pytest.mark.parametrize(("case", "counts"), CASES.items(), ids=CASES)
async def test_verify_follows_the_same_rule(house: HomeAssistant, case: str, counts: bool) -> None:
    """A verify label on the device starts the check, as one on the entity does."""
    _add_light(house, case, "verify")
    entities = er.async_get(house)
    entities.async_update_entity(LIGHT, labels=entities.async_get(LIGHT).labels | {"reverse"})
    async_mock_service(house, "light", "turn_on")

    result = await HomeAssistantControlTool(house, {LIGHT}).execute(
        action="turn_on", entity_id=LIGHT
    )
    manager = async_get_verify_manager(house)
    pending = manager.pending_entity_ids
    manager.async_stop_all()
    assert ("verification" in result) is counts
    assert pending == (frozenset({LIGHT}) if counts else frozenset())
    text, _ = build_catalog_csv(house, frozenset({LIGHT}))
    assert _row(text)["verify"] == ("true" if counts else "false")


async def test_mixed_request_still_goes_to_the_agent(house: HomeAssistant) -> None:
    """One target labelled by its device and one unlabelled: not all reversible."""
    _add_light(house, "device", "reverse")
    house.states.async_set("light.loose", "off")
    states = [house.states.get(LIGHT), house.states.get("light.loose")]
    assert async_all_reversible(house, states[:1]) is True
    assert async_all_reversible(house, states) is False


async def test_missing_entry_and_missing_device_fail_closed(house: HomeAssistant) -> None:
    """No registry entry, or a device that is gone, adds no labels."""
    assert async_effective_labels(house, None) == frozenset()
    _add_light(house, "device", "reverse")
    entry = er.async_get(house).async_get(LIGHT)
    assert async_effective_labels(house, entry) == {"reverse", "wifi"}
    devices = dr.async_get(house)
    devices.async_remove_device(entry.device_id)
    assert async_effective_labels(house, entry) == frozenset()


async def test_labelling_a_device_updates_the_catalog(house: HomeAssistant) -> None:
    """Adding or removing the label on a device republishes the sensor, both ways."""
    device = _add_light(house, "neither", "reverse")
    catalog = async_get_house_catalog(house)
    catalog.async_add_user("test")
    devices = dr.async_get(house)

    async def _published() -> str:
        await house.async_block_till_done()
        async_fire_time_changed(house, dt_util.utcnow() + timedelta(seconds=REBUILD_COOLDOWN + 1))
        await house.async_block_till_done()
        return _row(house.states.get(SENSOR_ENTITY_ID).attributes["csv"])["reverse"]

    assert await _published() == "false"
    devices.async_update_device(device.id, labels={"reverse"})
    assert await _published() == "true"
    devices.async_update_device(device.id, labels=set())
    assert await _published() == "false"
    catalog.async_remove_user("test")
