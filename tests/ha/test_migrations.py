"""Entities from earlier versions that must not be left behind.

Every one of these was created by a version of this integration that has since
learned better. Left in the registry they sit permanently unavailable, which
reads as a fault rather than as something that was removed on purpose.
"""

from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from doubles import KEPT, SOLD, Doubles  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
)

from custom_components.jlr_incontrol.const import DOMAIN  # noqa: E402


def plant(hass: HomeAssistant, entry: MockConfigEntry, domain: str, key: str) -> str:
    """Create an entity the way an older version would have."""
    return (
        er.async_get(hass)
        .async_get_or_create(domain, DOMAIN, f"{KEPT}_{key}", config_entry=entry)
        .entity_id
    )


def survives(hass: HomeAssistant, entity_id: str) -> bool:
    return er.async_get(hass).async_get(entity_id) is not None


class TestCommandsThatCanNoLongerRun:
    @pytest.mark.parametrize(
        "key",
        ["honk_flash", "update_from_vehicle", "force_charge_on", "force_charge_off"],
    )
    async def test_a_removed_button_is_deleted(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        doubles: Doubles,
        key: str,
    ) -> None:
        stale = plant(hass, entry, "button", key)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert not survives(hass, stale)

    async def test_the_old_charge_now_switch_is_deleted(
        self, hass: HomeAssistant, entry: MockConfigEntry, doubles: Doubles
    ) -> None:
        # It became a tri-state sensor: a switch could not tell "no override"
        # from "charging actively suppressed" (#6).
        stale = plant(hass, entry, "switch", "charge_now")
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert not survives(hass, stale)

    async def test_the_surviving_button_is_left_alone(
        self, hass: HomeAssistant, entry: MockConfigEntry, loaded: Doubles
    ) -> None:
        assert er.async_get(hass).async_get_entity_id(
            "button", DOMAIN, f"{KEPT}_refresh"
        )


class TestEntitiesTheCarsDetailsRuleOut:
    """Not made for the car, but not deleted from it either.

    They were, and JLR's details can be wrong: they called a diesel petrol,
    which is enough to cost it its AdBlue.
    """

    async def test_rear_door_sensors_stay_on_a_car_called_a_two_door(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        doubles: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from doubles import FakeLink

        async def attributes(self: FakeLink, vin: str) -> dict:
            return {
                "vehicleBrand": "Jaguar",
                "fuelType": "Petrol",
                "nickname": "Test Car",
                "numberOfDoors": "2",
            }

        monkeypatch.setattr(FakeLink, "async_vehicle_details", attributes)
        kept = plant(hass, entry, "binary_sensor", "door_rear_left")
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get(kept).state != "unavailable"
        registry = er.async_get(hass)
        for key in ("door_rear_right", "window_rear_left"):
            uid = f"{KEPT}_{key}"
            assert registry.async_get_entity_id("binary_sensor", DOMAIN, uid) is None

    @pytest.mark.parametrize("key", ["ev_charging", "ev_plugged_in"])
    async def test_charging_sensors_stay_on_a_car_said_to_have_no_plug(
        self, hass: HomeAssistant, entry: MockConfigEntry, doubles: Doubles, key: str
    ) -> None:
        kept = plant(hass, entry, "binary_sensor", key)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert hass.states.get(kept).state == "unknown"
        other = {"ev_charging": "ev_plugged_in", "ev_plugged_in": "ev_charging"}[key]
        registry = er.async_get(hass)
        uid = f"{KEPT}_{other}"
        assert registry.async_get_entity_id("binary_sensor", DOMAIN, uid) is None


class TestEntitiesTheCarStoppedReporting:
    """The general case the hand-maintained removal lists could never cover.

    What nothing can send any more goes. What is only missing from the answer
    in hand stays: it was deleted too, until one partial answer from the Data
    Hub took a hybrid's battery sensor and a car's fuel level with it.
    """

    @pytest.mark.parametrize(
        ("platform", "key"),
        [
            # Not made by this version at all.
            ("sensor", "from_an_old_version"),
            ("binary_sensor", "from_an_old_version"),
            # Made from a key only the InControl socket sent.
            ("binary_sensor", "ev_preconditioning"),
        ],
    )
    async def test_an_entity_nothing_can_fill_goes(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        doubles: Doubles,
        platform: str,
        key: str,
    ) -> None:
        stale = plant(hass, entry, platform, key)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert not survives(hass, stale)

    @pytest.mark.parametrize(
        ("platform", "key"),
        [("sensor", "adblue_range"), ("binary_sensor", "adblue_warning")],
    )
    async def test_an_entity_missing_from_one_answer_stays_as_unknown(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        doubles: Doubles,
        platform: str,
        key: str,
    ) -> None:
        kept = plant(hass, entry, platform, key)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert survives(hass, kept)
        assert hass.states.get(kept).state == "unknown"

    async def test_a_sensor_the_car_does_send_survives(
        self, hass: HomeAssistant, entry: MockConfigEntry, loaded: Doubles
    ) -> None:
        assert er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, f"{KEPT}_odometer"
        )

    async def test_another_domain_is_not_swept_up(
        self, hass: HomeAssistant, entry: MockConfigEntry, loaded: Doubles
    ) -> None:
        # Nothing on the sensor platform is called "doors", so a prune that
        # forgot to filter by domain would take the binary sensor with it.
        assert er.async_get(hass).async_get_entity_id(
            "binary_sensor", DOMAIN, f"{KEPT}_doors_locked"
        )

    async def test_a_disabled_entity_is_not_mistaken_for_an_orphan(
        self, hass: HomeAssistant, entry: MockConfigEntry, loaded: Doubles
    ) -> None:
        # All info is created disabled, so it has a registry entry and no
        # state. Judging "did we build this?" by the state machine would
        # delete it on every restart.
        registered = er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, f"{KEPT}_all_info"
        )
        assert registered
        assert er.async_get(hass).async_get(registered).disabled

    async def test_a_vehicle_that_is_not_on_the_account_is_left_alone(
        self, hass: HomeAssistant, entry: MockConfigEntry, doubles: Doubles
    ) -> None:
        # Deciding a car has no AdBlue sensor requires having read its status.
        # A VIN the account no longer lists is a car nothing is known about,
        # and its history is not this code's to delete.
        stale = (
            er.async_get(hass)
            .async_get_or_create(
                "sensor", DOMAIN, f"{SOLD}_odometer", config_entry=entry
            )
            .entity_id
        )
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert survives(hass, stale)

    async def test_a_car_that_has_not_reported_yet_keeps_everything(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        doubles: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A silent car reports no status keys, which is not the same thing.

        This is the case that makes the whole approach safe or not: a flat 12V
        or no signal must read as "not known yet" rather than "has none of
        them", or one bad night deletes a car's history.
        """
        from doubles import FakeLink

        built = FakeLink.__init__

        def two_cars(self: FakeLink, *args: Any, **kwargs: Any) -> None:
            built(self, *args, **kwargs)
            self.vehicles = [KEPT, SOLD]

        def only_one_answers(self: FakeLink) -> None:
            self.started = True
            self.connected = True
            self.push(KEPT)

        monkeypatch.setattr(FakeLink, "__init__", two_cars)
        monkeypatch.setattr(FakeLink, "async_start", only_one_answers)
        # Setup genuinely waits this out, in real seconds.
        monkeypatch.setattr(
            "custom_components.jlr_incontrol.coordinator.FIRST_SNAPSHOT_TIMEOUT", 0.05
        )

        silent = (
            er.async_get(hass)
            .async_get_or_create(
                "sensor", DOMAIN, f"{SOLD}_adblue_range", config_entry=entry
            )
            .entity_id
        )
        talkative = plant(hass, entry, "sensor", "from_an_old_version")

        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        assert survives(hass, silent)
        assert not survives(hass, talkative)


class TestTheEvJudgementIsNotEvidenceEnoughToDelete:
    """Deleting on what the car says is fine; deleting on a guess is not.

    The EV entities are gated on is_electrified,
    which reads fuelType where it can and otherwise looks for
    EV_STATE_OF_CHARGE. JLR currently walls the attributes endpoint behind
    Approov, so on a live account fuelType is usually absent and the fallback
    is all there is. Good enough not to create an entity; nowhere near good
    enough to delete one and its history.
    """

    @pytest.fixture
    def no_fuel_type(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from doubles import FakeLink

        async def attributes(self: FakeLink, vin: str) -> dict[str, Any]:
            return {"vehicleBrand": "Jaguar", "nickname": "Test Car"}

        monkeypatch.setattr(FakeLink, "async_vehicle_details", attributes)

    @pytest.mark.parametrize("key", ["ev_battery", "ev_charging_status"])
    async def test_an_ev_sensor_survives_when_the_fuel_type_is_unknown(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        doubles: Doubles,
        no_fuel_type: None,
        key: str,
    ) -> None:
        stale = plant(hass, entry, "sensor", key)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert survives(hass, stale)

    async def test_an_ev_binary_sensor_survives_when_the_fuel_type_is_unknown(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        doubles: Doubles,
        no_fuel_type: None,
    ) -> None:
        stale = plant(hass, entry, "binary_sensor", "ev_charging")
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert survives(hass, stale)

    async def test_it_stays_once_the_car_says_what_it_burns(
        self, hass: HomeAssistant, entry: MockConfigEntry, doubles: Doubles
    ) -> None:
        # The default fake reports fuelType Diesel. That was taken as the car's
        # own word, but it is JLR's label, and labels have been wrong.
        kept = plant(hass, entry, "sensor", "ev_battery")
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert survives(hass, kept)
        assert hass.states.get(kept).state == "unknown"

    async def test_the_protection_does_not_spare_everything_else(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        doubles: Doubles,
        no_fuel_type: None,
    ) -> None:
        # An unknown fuel type changes nothing for what no version makes.
        stale = plant(hass, entry, "sensor", "from_an_old_version")
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert not survives(hass, stale)
