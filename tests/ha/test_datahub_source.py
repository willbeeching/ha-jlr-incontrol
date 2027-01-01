"""The Data Hub as the source of every reading.

Driven through a real Home Assistant with the real link set up on the entry,
reading a fake JLR client: the same entities as ever, fed from the Data Hub's
REST status, with the stream held parked here.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from datetime import timedelta
from typing import Any

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from doubles import KEPT, Doubles, FakeDataHub  # noqa: E402
from homeassistant.config_entries import ConfigEntryState  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.jlr_incontrol import datahub_link  # noqa: E402
from custom_components.jlr_incontrol.const import DOMAIN  # noqa: E402
from custom_components.jlr_incontrol.coordinator import (  # noqa: E402
    FIRST_SNAPSHOT_TIMEOUT,
    Refresh,
)
from custom_components.jlr_incontrol.datahub import (  # noqa: E402
    DataHubAuthError,
    DataHubError,
    DataHubForbidden,
    DataHubNotFound,
    DataHubRateLimited,
)
from custom_components.jlr_incontrol.datahub_link import DataHubLink  # noqa: E402

SETTINGS = {
    "client_id": "dsas-0123456789ab",
    "private_key": "not used by the fake",
    "certificate": "",
    "refresh_token": "offline-1",
    "vehicles": [KEPT],
    "account_id": "acct-1",
}


@pytest.fixture
def hub(monkeypatch: pytest.MonkeyPatch, doubles: Doubles) -> Doubles:
    # The real link, reading the fake JLR client below.
    monkeypatch.setattr(
        "custom_components.jlr_incontrol.coordinator.DataHubLink",
        datahub_link.DataHubLink,
    )
    monkeypatch.setattr(
        datahub_link, "DataHubClient", doubles.builder("datahub", FakeDataHub)
    )

    async def parked(**kwargs: Any) -> str:
        await asyncio.Event().wait()
        return "unreachable"

    monkeypatch.setattr(datahub_link, "run_session", parked)
    return doubles


def link_entry(entry: MockConfigEntry, hass: HomeAssistant, **changes: Any) -> None:
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "datahub": {**SETTINGS, **changes}}
    )


@pytest.fixture
async def on_datahub(
    hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
) -> Doubles:
    link_entry(entry, hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield hub
    await hass.config_entries.async_unload(entry.entry_id)


class TestStatusFromTheDataHub:
    async def test_the_entities_read_the_data_hub_and_the_socket_stays_shut(
        self, hass: HomeAssistant, entry: MockConfigEntry, on_datahub: Doubles
    ) -> None:
        coordinator = entry.runtime_data
        attributes = coordinator.data["vehicles"][KEPT]["attributes"]
        assert attributes["fuelType"] == "diesel"
        assert attributes["modelYear"] == 2023
        assert attributes["numberOfDoors"] == "5"
        # Values from the Data Hub's snapshot, under the same entities as ever.
        assert float(hass.states.get("sensor.test_car_fuel_level").state) == 42
        assert hass.states.get("sensor.test_car_odometer") is not None
        window = hass.states.get("binary_sensor.test_car_window_front_left")
        assert window is not None and window.state == "off"
        status = coordinator.data["vehicles"][KEPT]["status"]
        assert status["LAST_UPDATED_TIME"] == "2026-11-07T09:00:00+00:00"
        assert status["DOOR_BOOT_LOCK_STATUS"] == "LOCKED"

    @pytest.mark.parametrize("learned", [311, 500], ids=["miles", "km"])
    @pytest.mark.parametrize("order", [(400, 249), (249, 400)])
    async def test_a_range_sent_in_both_units_never_jumps_on_the_sensor(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        on_datahub: Doubles,
        learned: int,
        order: tuple[int, int],
    ) -> None:
        # The two halves come in two messages. The sensor went from 400 to
        # 643.7 or 249 and back, by the unit learned before.
        link = entry.runtime_data.datahub

        async def state_after(clock: str, figure: int) -> float:
            signal = {
                "name": "Vehicle.Powertrain.FuelSystem.Range",
                "timestamp": f"2026-11-07T{clock}Z",
                "value": figure,
                "unit": "km",
            }
            link._on_message(
                f"account/acct-1/vehicles/{KEPT}/status", json.dumps(signal).encode()
            )
            await hass.async_block_till_done()
            return float(hass.states.get("sensor.test_car_fuel_range").state)

        status = on_datahub.datahub.status_result
        status["timestamp"] = "2026-11-07T10:00:00Z"
        status["Vehicle"]["Powertrain"]["FuelSystem"]["Range"] = 500
        await link._async_read_status()
        assert await state_after("10:00:00", learned) == 500
        # Nothing about the very first says that another is coming.
        first, second = order
        assert await state_after("10:10:00", first) == 500
        # Nor does the same one again, which JLR do send.
        assert await state_after("10:10:00", first) == 500
        assert await state_after("10:10:00", second) == 400
        assert link._range_waits == {}
        for clock in ("10:20:00", "10:30:00"):
            for figure in order:
                assert await state_after(clock, figure) == 400

    @pytest.mark.parametrize(
        ("learned", "sent", "km"), [(311, 249, 400.7), (500, 400, 400)]
    )
    async def test_a_range_sent_in_one_unit_is_shown_after_a_short_wait(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        on_datahub: Doubles,
        learned: int,
        sent: int,
        km: float,
    ) -> None:
        link = entry.runtime_data.datahub

        async def stream(clock: str, figure: int) -> float:
            signal = {
                "name": "Vehicle.Powertrain.FuelSystem.Range",
                "timestamp": f"2026-11-07T{clock}Z",
                "value": figure,
                "unit": "km",
            }
            link._on_message(
                f"account/acct-1/vehicles/{KEPT}/status", json.dumps(signal).encode()
            )
            await hass.async_block_till_done()
            return float(hass.states.get("sensor.test_car_fuel_range").state)

        status = on_datahub.datahub.status_result
        status["timestamp"] = "2026-11-07T10:00:00Z"
        status["Vehicle"]["Powertrain"]["FuelSystem"]["Range"] = 500
        await link._async_read_status()
        await stream("10:00:00", learned)
        assert await stream("10:10:00", sent) == 500
        async_fire_time_changed(
            hass,
            dt_util.utcnow() + timedelta(seconds=datahub_link.OTHER_UNIT_SECONDS + 1),
        )
        await hass.async_block_till_done()
        shown = hass.states.get("sensor.test_car_fuel_range")
        assert float(shown.state) == pytest.approx(km, abs=0.1)
        assert link._range_waits == {}
        # The same again is no news, and does not take it off show.
        assert await stream("10:10:00", sent) == pytest.approx(km, abs=0.1)
        # One still waiting when the link stops is let go of: the test harness
        # fails a timer left behind.
        await stream("10:20:00", sent - 9)
        assert link._range_waits
        await link.async_stop()
        assert link._range_waits == {}

    async def test_readings_count_as_live_while_the_link_is_healthy(
        self, hass: HomeAssistant, entry: MockConfigEntry, on_datahub: Doubles
    ) -> None:
        coordinator = entry.runtime_data
        assert coordinator.telemetry_ok
        link = coordinator.datahub
        link._status_ok_at = None
        assert not coordinator.telemetry_ok
        link.connected = True
        assert coordinator.telemetry_ok
        link.signed_out = True
        assert not coordinator.telemetry_ok

    async def test_a_snapshot_older_than_the_one_held_is_ignored(
        self, hass: HomeAssistant, entry: MockConfigEntry, on_datahub: Doubles
    ) -> None:
        coordinator = entry.runtime_data
        coordinator._handle_status(
            KEPT,
            {"LAST_UPDATED_TIME": "2026-11-01T00:00:00Z", "FUEL_LEVEL_PERC": "1"},
        )
        assert coordinator.data["vehicles"][KEPT]["status"]["FUEL_LEVEL_PERC"] == "42"
        coordinator._handle_status(
            KEPT,
            {"LAST_UPDATED_TIME": "2026-11-08T00:00:00Z", "FUEL_LEVEL_PERC": "41"},
        )
        assert coordinator.data["vehicles"][KEPT]["status"]["FUEL_LEVEL_PERC"] == "41"

    async def test_refresh_reads_the_data_hub(
        self, hass: HomeAssistant, entry: MockConfigEntry, on_datahub: Doubles
    ) -> None:
        coordinator = entry.runtime_data
        before = on_datahub.datahub.calls.count("status")
        assert await coordinator.async_refresh_vehicle(KEPT) is Refresh.DONE
        assert on_datahub.datahub.calls.count("status") == before + 1
        # The floor still applies: a second press straight after is refused.
        assert await coordinator.async_refresh_vehicle(KEPT) is Refresh.TOO_SOON

    async def test_a_refresh_that_fails_says_so(
        self, hass: HomeAssistant, entry: MockConfigEntry, on_datahub: Doubles
    ) -> None:
        coordinator = entry.runtime_data
        on_datahub.datahub.status_result = DataHubError("down")
        on_datahub.datahub._tokens = None
        assert await coordinator.async_refresh_vehicle(KEPT) is Refresh.FAILED

    async def test_a_revoked_link_keeps_what_it_read(
        self, hass: HomeAssistant, entry: MockConfigEntry, on_datahub: Doubles
    ) -> None:
        # Nothing to fall back on since 3.0.0: the repair asks for it to be
        # linked again, and the readings stay until it is.
        coordinator = entry.runtime_data
        coordinator.datahub._signed_out(DataHubAuthError("invalid_grant"))
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert KEPT in coordinator.data["vehicles"]
        assert not coordinator.telemetry_ok

    async def test_a_location_the_data_hub_gives_is_used_when_newer(
        self, hass: HomeAssistant, entry: MockConfigEntry, on_datahub: Doubles
    ) -> None:
        coordinator = entry.runtime_data
        coordinator._position[KEPT] = {
            "latitude": 1.0,
            "longitude": 2.0,
            "timestamp": "2026-11-07T09:00:00Z",
        }
        coordinator._handle_position(
            KEPT, {"latitude": 9.0, "longitude": 9.0, "timestamp": "2026-11-06T00:00Z"}
        )
        assert coordinator._position[KEPT]["latitude"] == 1.0
        coordinator._handle_position(
            KEPT, {"latitude": 3.0, "longitude": 4.0, "timestamp": "2026-11-07T10:00Z"}
        )
        assert coordinator.data["vehicles"][KEPT]["position"]["latitude"] == 3.0
        assert coordinator.data["vehicles"][KEPT]["position_trusted"]


class TestSettingUp:
    async def test_the_cars_are_the_ones_on_the_client(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The cars are the ones the owner selected at data.jlr.com.
        other = "SALZZ0000000000ZZ"
        link_entry(entry, hass, vehicles=[other])
        build = datahub_link.DataHubClient

        def other_car(*args: Any) -> Any:
            fake = build(*args)
            fake.tokens.vehicles = [other]
            return fake

        monkeypatch.setattr(datahub_link, "DataHubClient", other_car)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert set(entry.runtime_data.data["vehicles"]) == {other}
        assert await hass.config_entries.async_unload(entry.entry_id)

    async def test_no_status_from_the_data_hub_retries_setup(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(f"{Refresh.__module__}.FIRST_SNAPSHOT_TIMEOUT", 0.05)
        assert FIRST_SNAPSHOT_TIMEOUT > 0.05
        link_entry(entry, hass)
        build = datahub_link.DataHubClient

        def silent(*args: Any) -> Any:
            fake = build(*args)
            fake.status_result = DataHubForbidden("status")
            return fake

        monkeypatch.setattr(datahub_link, "DataHubClient", silent)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert "no vehicle status" in str(entry.reason)

    async def test_setup_held_back_by_ev_says_so(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The only car's EV endpoint keeps failing, so its status is held back
        # and setup gives up. Each retry starts a new link, whose own count of
        # failures never reaches its warning, so setup has to be the one that
        # says why, and not just that no status arrived.
        monkeypatch.setattr(f"{Refresh.__module__}.FIRST_SNAPSHOT_TIMEOUT", 0.05)
        link_entry(entry, hass)
        build = datahub_link.DataHubClient

        def failing(*args: Any) -> Any:
            fake = build(*args)
            fake.ev_result = DataHubError("GET ev answered 500")
            return fake

        monkeypatch.setattr(datahub_link, "DataHubClient", failing)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert "battery and charging" in str(entry.reason)
        assert "GET ev answered 500" in str(entry.reason)
        assert KEPT not in str(entry.reason)


class Steps:
    def __init__(self, limit: int) -> None:
        self.waits: list[float] = []
        self.limit = limit

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)
        if len(self.waits) >= self.limit:
            raise asyncio.CancelledError


def bare(
    hass: HomeAssistant, entry: MockConfigEntry, steps: int, **callbacks: Any
) -> tuple[DataHubLink, Steps]:
    link_entry(entry, hass)
    link = DataHubLink(hass, entry, **callbacks)
    pause = Steps(steps)
    link._pause = pause  # type: ignore[method-assign]
    return link, pause


async def status_loop(link: DataHubLink) -> None:
    with contextlib.suppress(asyncio.CancelledError):
        await link._async_status_loop()


class TestTheStatusTimer:
    async def test_every_fifteen_minutes_until_the_stream_delivers(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, pause = bare(hass, entry, 2)
        await status_loop(link)
        assert pause.waits[0] == datahub_link.STATUS_INTERVAL_UNPROVEN
        # Messages that bring nothing newer than REST are not the stream
        # working: the first drive on it went hourly on thirteen of those.
        topic = f"account/acct-1/vehicles/{KEPT}/status"
        held = json.dumps(
            {
                "name": "Vehicle.Powertrain.FuelSystem.RelativeLevel",
                "timestamp": "2026-11-07T09:00:00Z",
            }
        )
        link._on_message(topic, held.encode())
        pause.waits.clear()
        await status_loop(link)
        assert pause.waits[0] == datahub_link.STATUS_INTERVAL_UNPROVEN
        newer = held.replace("09:00", "10:00")
        link._on_message(topic, newer.encode())
        pause.waits.clear()
        await status_loop(link)
        assert pause.waits[0] == datahub_link.STATUS_INTERVAL

    def _fresh(self, link: DataHubLink, name: str, value: Any, when: str) -> None:
        link._on_message(
            f"account/acct-1/vehicles/{KEPT}/status",
            json.dumps({"name": name, "value": value, "timestamp": when}).encode(),
        )

    async def test_a_battery_read_only_from_ev_stays_at_fifteen_minutes(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        # #74: a plug-in whose stream carried everything but the battery was
        # read hourly once the stream proved itself, and its charge went stale.
        link, pause = bare(hass, entry, 1)
        hub.datahub.ev_result = EV_ANSWER
        await status_loop(link)  # learns the car's EV answer and report time
        self._fresh(
            link, "Vehicle.Powertrain.FuelSystem.RelativeLevel", 41, "2026-11-07T10:00Z"
        )
        assert link.stats["fresh"]
        pause.waits.clear()
        await status_loop(link)
        assert link.ev[KEPT] == "permitted"
        assert pause.waits == [datahub_link.STATUS_INTERVAL_UNPROVEN]
        (car,) = link.diagnostics()["vehicles"].values()
        assert car["battery_streamed"] is False

    CHARGE = "Vehicle.Powertrain.TractionBattery.StateOfCharge.Current"
    CHARGING = "Vehicle.Powertrain.TractionBattery.Charging.IsCharging"

    async def _plug_in(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> tuple[DataHubLink, Steps]:
        """A plug-in read once from REST, its stream proven on other signals."""
        link, pause = bare(hass, entry, 1)
        hub.datahub.ev_result = EV_ANSWER
        await status_loop(link)
        self._fresh(
            link, "Vehicle.Powertrain.FuelSystem.RelativeLevel", 41, "2026-11-07T10:00Z"
        )
        return link, pause

    async def _wait(self, link: DataHubLink, pause: Steps) -> float:
        pause.waits.clear()
        await status_loop(link)
        return pause.waits[0]

    async def test_a_battery_that_streams_goes_back_to_hourly(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        # Only the stand-ins are held, as from the EV endpoint, and they do.
        link, pause = await self._plug_in(hass, entry, hub)
        self._fresh(link, self.CHARGE, 70, "2026-11-07T11:00Z")
        self._fresh(link, self.CHARGING, True, "2026-11-07T11:00Z")
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL
        (car,) = link.diagnostics()["vehicles"].values()
        assert car["battery_streamed"] is True

    async def test_the_charge_alone_is_not_enough(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, pause = await self._plug_in(hass, entry, hub)
        self._fresh(link, self.CHARGE, 70, "2026-11-07T11:00Z")
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL_UNPROVEN

    @pytest.mark.parametrize(
        ("name", "value", "when"),
        [
            # A lone battery range once put the charge on the hourly rate.
            ("Vehicle.Powertrain.TractionBattery.Range", 38, "2026-11-07T11:00Z"),
            # As did a charge older than REST's, which was then rejected.
            (CHARGE, 70, "2026-11-07T08:00Z"),
            # A redelivery of what REST brought proves nothing.
            (CHARGE, 64, "2026-11-07T09:00Z"),
        ],
    )
    async def test_what_does_not_prove_the_stream(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        name: str,
        value: int,
        when: str,
    ) -> None:
        link, pause = await self._plug_in(hass, entry, hub)
        self._fresh(link, self.CHARGING, True, "2026-11-07T11:00Z")
        self._fresh(link, name, value, when)
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL_UNPROVEN
        await link.async_stop()

    async def test_the_shown_signal_must_stream_once_the_car_sends_it(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        # A charging status is what the entity shows, over the EV flag; held
        # but never newer on the stream, the flag does not stand in for it.
        link, pause = await self._plug_in(hass, entry, hub)
        status = "Vehicle.Powertrain.TractionBattery.Charging.Status"
        self._fresh(link, self.CHARGE, 70, "2026-11-07T11:00Z")
        self._fresh(link, self.CHARGING, True, "2026-11-07T11:00Z")
        self._fresh(link, status, "CHARGING", "2026-11-07T11:00Z")
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL_UNPROVEN
        self._fresh(link, status, "CHARGING", "2026-11-07T11:05Z")
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL

    async def test_a_change_the_stream_missed_goes_back_to_fifteen_minutes(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, pause = await self._plug_in(hass, entry, hub)
        self._fresh(link, self.CHARGE, 70, "2026-11-07T11:00Z")
        self._fresh(link, self.CHARGING, True, "2026-11-07T11:00Z")

        def answer(when: str, charge: float) -> dict[str, Any]:
            battery = {
                "StateOfCharge": {"Current": charge},
                "Charging": {"IsCharging": "true"},
            }
            return {
                "timestamp": when,
                "Vehicle": {"Powertrain": {"TractionBattery": battery}},
            }

        # The same readings spelled REST's way are no disagreement.
        hub.datahub.ev_result = answer("2026-11-07T12:00:00Z", 70.0)
        await link._async_read_status()
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL
        hub.datahub.ev_result = answer("2026-11-07T13:00:00Z", 76)
        await link._async_read_status()
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL_UNPROVEN
        self._fresh(link, self.CHARGE, 78, "2026-11-07T14:00Z")
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL

    async def test_the_read_that_finds_a_missed_change_acts_on_it(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        # Decided before the read, the change waited out an hour first.
        link, pause = await self._plug_in(hass, entry, hub)
        self._fresh(link, self.CHARGE, 70, "2026-11-07T11:00Z")
        self._fresh(link, self.CHARGING, True, "2026-11-07T11:00Z")
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL
        battery = {"StateOfCharge": {"Current": 76}}
        hub.datahub.ev_result = {
            "timestamp": "2026-11-07T12:00:00Z",
            "Vehicle": {"Powertrain": {"TractionBattery": battery}},
        }
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL_UNPROVEN

    @pytest.mark.parametrize("charge", [None, "NaN", 101, -1, True])
    async def test_a_charge_that_says_nothing_does_not_prove_the_stream(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles, charge: Any
    ) -> None:
        link, pause = await self._plug_in(hass, entry, hub)
        self._fresh(link, self.CHARGING, True, "2026-11-07T11:00Z")
        self._fresh(link, self.CHARGE, charge, "2026-11-07T11:00Z")
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL_UNPROVEN

    async def test_a_null_after_good_readings_goes_back_to_fifteen_minutes(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, pause = await self._plug_in(hass, entry, hub)
        self._fresh(link, self.CHARGE, 70, "2026-11-07T11:00Z")
        self._fresh(link, self.CHARGING, True, "2026-11-07T11:00Z")
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL
        self._fresh(link, self.CHARGE, None, "2026-11-07T11:05Z")
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL_UNPROVEN

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("IsCharging", None),
            ("IsCharging", "UNKNOWN"),
            ("Status", None),
            ("Status", ""),
            ("Status", "UNKNOWN"),
            ("Status", "No Message"),
        ],
    )
    async def test_a_charging_state_that_says_nothing_does_not_prove_it(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
        value: str | None,
    ) -> None:
        def over(hass: HomeAssistant, delay: float, action: Any) -> Any:
            action(None)
            return lambda: None

        # Its wait for a better one of the same report, over as it begins.
        monkeypatch.setattr(datahub_link, "async_call_later", over)
        link, pause = await self._plug_in(hass, entry, hub)
        self._fresh(link, self.CHARGE, 70, "2026-11-07T11:00Z")
        signal = f"Vehicle.Powertrain.TractionBattery.Charging.{name}"
        self._fresh(link, signal, value, "2026-11-07T11:00Z")
        self._fresh(link, signal, value, "2026-11-07T11:05Z")
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL_UNPROVEN

    async def test_a_null_displayed_charge_leaves_the_true_one_shown(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, pause = await self._plug_in(hass, entry, hub)
        shown = "Vehicle.Powertrain.TractionBattery.StateOfCharge.Displayed"
        self._fresh(link, shown, None, "2026-11-07T11:00Z")
        self._fresh(link, self.CHARGE, 70, "2026-11-07T11:00Z")
        self._fresh(link, self.CHARGING, True, "2026-11-07T11:00Z")
        assert await self._wait(link, pause) == datahub_link.STATUS_INTERVAL

    async def test_a_car_without_a_battery_goes_hourly_as_before(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        # The fake refuses the EV endpoint by default, as JLR do for a car
        # without a charge port.
        link, pause = bare(hass, entry, 1)
        await status_loop(link)
        self._fresh(
            link, "Vehicle.Powertrain.FuelSystem.RelativeLevel", 41, "2026-11-07T10:00Z"
        )
        pause.waits.clear()
        await status_loop(link)
        assert link.ev[KEPT].startswith("refused")
        assert pause.waits == [datahub_link.STATUS_INTERVAL]

    async def test_a_refused_car_is_asked_hourly_not_every_read(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, _ = bare(hass, entry, 3)
        await status_loop(link)
        assert hub.datahub.calls.count("status") == 3
        assert hub.datahub.calls.count("location") == 1
        (answer,) = link.location.values()
        assert answer.startswith("refused")
        assert link.diagnostics()["location"]

    async def test_a_permitted_car_is_located_with_every_status_read(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        # Once the car is declared at data.jlr.com, location rides on the
        # status cadence, as the portal's position did.
        link, _ = bare(hass, entry, 3)
        hub.datahub.location_result = {
            "Vehicle": {"CurrentLocation": {"Latitude": 1.5, "Longitude": 2.5}},
            "timestamp": "2026-11-07T09:00:00Z",
        }
        await status_loop(link)
        assert hub.datahub.calls.count("status") == 3
        assert hub.datahub.calls.count("location") == 3

    async def test_a_declaration_made_later_is_noticed_within_the_hour(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, _ = bare(hass, entry, 1)
        await status_loop(link)
        assert link.location[KEPT].startswith("refused")
        hub.datahub.location_result = {"Vehicle": {}}
        link._location_due[KEPT] = 0.0  # the hour has passed
        link._pause = Steps(1)  # type: ignore[method-assign]
        await status_loop(link)
        assert link.location[KEPT] == "permitted, no fix"

    async def test_a_location_when_jlr_allow_it_is_handed_on(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        positions: list[tuple[str, dict[str, Any]]] = []
        link, _ = bare(
            hass, entry, 1, on_position=lambda v, p: positions.append((v, p))
        )
        hub.datahub.location_result = {
            "Vehicle": {"CurrentLocation": {"Latitude": 1.5, "Longitude": 2.5}},
            "timestamp": "2026-11-07T09:00:00Z",
        }
        await status_loop(link)
        assert positions == [
            (
                KEPT,
                {
                    "latitude": 1.5,
                    "longitude": 2.5,
                    "heading": None,
                    "speed": None,
                    "timestamp": "2026-11-07T09:00:00Z",
                },
            )
        ]
        assert link.location[KEPT] == "permitted"

    async def test_a_location_answer_without_a_fix_is_noted(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, _ = bare(hass, entry, 1)
        hub.datahub.location_result = {"Vehicle": {}}
        await status_loop(link)
        assert link.location[KEPT] == "permitted, no fix"

    async def test_a_rate_limit_waits_as_long_as_asked(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, pause = bare(hass, entry, 1)
        hub.datahub.status_result = DataHubRateLimited(3600)
        await status_loop(link)
        assert pause.waits == [3600]

    async def test_a_failed_read_tries_again_on_the_timer(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, pause = bare(hass, entry, 2)
        hub.datahub.status_result = DataHubError("down")
        await status_loop(link)
        assert len(pause.waits) == 2
        assert link._status_ok_at is None

    async def test_an_unexpected_failure_does_not_end_the_loop(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, pause = bare(hass, entry, 2)
        hub.datahub.status_result = RuntimeError("bug")
        await status_loop(link)
        assert len(pause.waits) == 2

    async def test_a_read_on_demand_when_the_link_is_revoked(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        signed_out: list[bool] = []
        link, _ = bare(hass, entry, 1, on_signed_out=lambda: signed_out.append(True))
        hub.datahub.refresh_result = DataHubAuthError("invalid_grant")
        assert await link.async_read_now() is False
        assert link.signed_out and signed_out == [True]


class TestTheStreamLoopSurvives:
    async def test_an_unexpected_failure_backs_off_and_carries_on(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, pause = bare(hass, entry, 2)
        hub.datahub.stream_result = RuntimeError("bug")
        with contextlib.suppress(asyncio.CancelledError):
            await link._async_run()
        assert len(pause.waits) == 2
        assert pause.waits[1] > pause.waits[0]


@pytest.fixture
def hub_only(hass: HomeAssistant) -> MockConfigEntry:
    """An entry set up on the Data Hub alone: no InControl sign-in at all."""
    created = MockConfigEntry(
        domain="jlr_incontrol",
        title="JLR Data Hub",
        data={"datahub": dict(SETTINGS)},
        unique_id="acct-1",
    )
    created.add_to_hass(hass)
    return created


class TestAnEntryOnTheDataHubAlone:
    async def test_an_entry_made_before_minor_versions_runs(
        self, hass: HomeAssistant, hub_only: MockConfigEntry, hub: Doubles
    ) -> None:
        # Set up on the Data Hub by 2.x, which wrote minor version 1. The
        # migration has nothing to remove from it.
        assert await hass.config_entries.async_setup(hub_only.entry_id)
        await hass.async_block_till_done()
        assert hub_only.minor_version == 2
        assert hub_only.data["datahub"]["client_id"] == SETTINGS["client_id"]
        assert float(hass.states.get("sensor.test_car_fuel_level").state) == 42
        assert await hass.config_entries.async_unload(hub_only.entry_id)

    async def test_a_revoked_link_keeps_what_it_holds(
        self, hass: HomeAssistant, hub_only: MockConfigEntry, hub: Doubles
    ) -> None:
        assert await hass.config_entries.async_setup(hub_only.entry_id)
        await hass.async_block_till_done()
        coordinator = hub_only.runtime_data
        coordinator.datahub._signed_out(DataHubAuthError("invalid_grant"))
        await hass.async_block_till_done()
        assert not coordinator.telemetry_ok
        # Housekeeping keeps what it holds rather than asking anyone.
        held = coordinator.data["vehicles"][KEPT]["status"]
        calls = len(hub.datahub.calls)
        data = await coordinator._async_update_data()
        assert data["vehicles"][KEPT]["status"] == held
        assert len(hub.datahub.calls) == calls
        assert await hass.config_entries.async_unload(hub_only.entry_id)

    async def test_details_that_cannot_be_read_keep_what_is_held(
        self, hass: HomeAssistant, hub_only: MockConfigEntry, hub: Doubles
    ) -> None:
        assert await hass.config_entries.async_setup(hub_only.entry_id)
        await hass.async_block_till_done()
        coordinator = hub_only.runtime_data
        held = dict(coordinator._attributes[KEPT])
        # Within the day: not asked again.
        before = hub.datahub.calls.count("details")
        await coordinator._async_refresh_details(KEPT)
        assert hub.datahub.calls.count("details") == before
        # Due, and refused: what was held stays.
        coordinator._attributes_attempted.clear()
        hub.datahub.vehicle_result = DataHubError("down")
        await coordinator._async_refresh_details(KEPT)
        assert coordinator._attributes[KEPT] == held
        assert await hass.config_entries.async_unload(hub_only.entry_id)

    async def test_with_nothing_listed_yet_it_waits_rather_than_failing(
        self,
        hass: HomeAssistant,
        hub_only: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        hass.config_entries.async_update_entry(
            hub_only, data={"datahub": {**SETTINGS, "vehicles": []}}
        )
        build = datahub_link.DataHubClient

        def no_cars(*args: Any) -> Any:
            fake = build(*args)
            fake.tokens.vehicles = []
            return fake

        monkeypatch.setattr(datahub_link, "DataHubClient", no_cars)
        assert await hass.config_entries.async_setup(hub_only.entry_id)
        await hass.async_block_till_done()
        assert hub_only.runtime_data.data["vehicles"] == {}
        assert await hass.config_entries.async_unload(hub_only.entry_id)


class TestStartingUpWithAStreamThatSpeaksFirst:
    async def test_an_early_streamed_reading_does_not_cost_entities(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A restart where the stream answers before the first REST read.

        The one streamed signal was taken for the car's whole status: setup
        went ahead on it and the prune deleted every entity whose key it did
        not carry, the fuel level among them, for good.
        """
        from homeassistant.helpers import entity_registry as er

        link_entry(entry, hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        fuel = registry.async_get_entity_id(
            "sensor", "jlr_incontrol", f"{KEPT}_fuel_level"
        )
        assert fuel is not None
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()

        released = asyncio.Event()

        class SlowHub(FakeDataHub):
            async def async_status(self, vin: str, access_token: str) -> Any:
                await released.wait()
                return await super().async_status(vin, access_token)

        monkeypatch.setattr(
            datahub_link, "DataHubClient", hub.builder("datahub", SlowHub)
        )

        async def speaks_first(**kwargs: Any) -> str:
            kwargs["on_subscribed"]()
            kwargs["on_message"](
                f"account/acct-1/vehicles/{KEPT}/status",
                b'{"name": "Vehicle.TraveledDistance",'
                b' "timestamp": "2026-11-07T10:00:00Z", "value": 12346000}',
            )
            released.set()
            await asyncio.Event().wait()
            return "unreachable"

        monkeypatch.setattr(datahub_link, "run_session", speaks_first)
        # The stream now waits for the first status read, but still speaks
        # before a car's first full one when that read fails, so it is let
        # loose early here to hold the guard on what it sends.
        monkeypatch.setattr(
            DataHubLink, "_async_stream_after_first_read", DataHubLink._async_run
        )
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert registry.async_get(fuel) is not None
        state = hass.states.get(fuel)
        assert state is not None and float(state.state) == 42
        await hass.config_entries.async_unload(entry.entry_id)


EV_ANSWER = {
    "timestamp": "2026-11-07T09:00:00.000Z",
    "Vehicle": {
        "Powertrain": {
            "TractionBattery": {
                "StateOfCharge": {"Current": 64},
                "Range": 40,
                "Charging": {"IsCharging": True, "IsPlugConnected": True},
            }
        }
    },
}


def battery(tree: Any) -> dict[str, Any]:
    return {
        "timestamp": "2026-11-07T09:00:00.000Z",
        "Vehicle": {"Powertrain": {"TractionBattery": tree}},
    }


VIN_ONLY = {"VehicleIdentification": {"VIN": KEPT}}


class TestARestartWhileTheCarSaysNothing:
    """A reading missing from one answer is not the car lacking the thing.

    A hybrid restarted while its EV endpoint sent a null charge had its battery
    sensor deleted from the registry, name and settings with it. So did one
    whose charge was left out, and a status with only the VIN in it took the
    fuel level.
    """

    BATTERY = {
        "sensor": ("ev_battery", "ev_range", "ev_charging_status", "evcc_status"),
        "binary_sensor": ("ev_plugged_in", "ev_charging", "ev_cable_connected"),
    }

    async def _start(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        ev: Any,
        fuel: str | None = "PHEV Hybrid",
        level: int | None = 42,
        status: Any = None,
    ) -> None:
        class Hub(FakeDataHub):
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                super().__init__(*args, **kwargs)
                self.ev_result = ev
                self.vehicle_result["Vehicle"]["Powertrain"]["FuelType"] = fuel
                powertrain = self.status_result["Vehicle"]["Powertrain"]
                powertrain["FuelSystem"]["RelativeLevel"] = level
                if status is not None:
                    self.status_result["Vehicle"] = status

        monkeypatch.setattr(datahub_link, "DataHubClient", hub.builder("datahub", Hub))
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    def _ids(self, hass: HomeAssistant) -> dict[str, str | None]:
        registry = er.async_get(hass)
        return {
            key: registry.async_get_entity_id(platform, DOMAIN, f"{KEPT}_{key}")
            for platform, keys in self.BATTERY.items()
            for key in keys
        }

    @pytest.mark.parametrize("order", [(12, 20), (20, 12)])
    async def test_a_charging_rate_never_dips_between_its_two_units(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        order: tuple[int, int],
    ) -> None:
        # In two messages, miles first, the sensor went 12, 20, 12, 20.
        answer = {
            "timestamp": "2026-11-07T09:00:00Z",
            "Vehicle": {
                "Powertrain": {
                    "TractionBattery": {
                        "StateOfCharge": {"Current": 64},
                        "Charging": {"IsCharging": True, "ChargeRate": 20},
                    }
                }
            },
        }
        await self._start(hass, entry, hub, monkeypatch, answer)
        link = entry.runtime_data.datahub

        async def state_after(clock: str, figure: int) -> float:
            signal = {
                "name": datahub_link._CHARGE_RATE,
                "timestamp": f"2026-11-07T{clock}Z",
                "value": figure,
                "unit": "km/hr",
            }
            link._on_message(
                f"account/acct-1/vehicles/{KEPT}/ev", json.dumps(signal).encode()
            )
            await hass.async_block_till_done()
            return float(hass.states.get("sensor.test_car_charging_rate").state)

        for clock in ("10:00:00", "10:01:00", "10:02:00"):
            for figure in order:
                assert await state_after(clock, figure) == 20
        # Which way round they come may change, and it stops at once.
        for figure in reversed(order):
            assert await state_after("10:03:00", figure) == 20
        assert await state_after("10:04:00", 0) == 0
        # A second that is no match for the first is a correction, and waits
        # for nothing: the old rate stayed on show, however long was given.
        for minute, (first, second) in enumerate(((20, 5), (20, 19), (0, 5)), 5):
            await state_after(f"10:0{minute}:00", first)
            assert await state_after(f"10:0{minute}:00", second) == second
            async_fire_time_changed(
                hass,
                dt_util.utcnow()
                + timedelta(seconds=datahub_link.OTHER_UNIT_SECONDS + 1),
            )
            await hass.async_block_till_done()
            rate = hass.states.get("sensor.test_car_charging_rate")
            assert float(rate.state) == second
        # Nor is one matched with half of the pair it corrects.
        for minute, last in enumerate((8, 13), 10):
            for figure in order:
                await state_after(f"10:{minute}:00", figure)
            assert await state_after(f"10:{minute}:00", last) == last
        # Nor does half of that pair sent twice take the place of one.
        for minute, (km, miles) in enumerate(((8, 5), (13, 8)), 12):
            for figure in (*order, order[1]):
                await state_after(f"10:{minute}:00", figure)
            assert await state_after(f"10:{minute}:00", km) == km
            assert await state_after(f"10:{minute}:00", miles) == km
        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.parametrize(
        ("ev", "lost"),
        [
            (
                battery(
                    {
                        "StateOfCharge": {"Current": None},
                        "Range": 40,
                        "Charging": {"IsCharging": True, "IsPlugConnected": True},
                    }
                ),
                {"ev_battery"},
            ),
            (
                battery(
                    {
                        "Range": 40,
                        "Charging": {"IsCharging": True, "IsPlugConnected": True},
                    }
                ),
                {"ev_battery"},
            ),
            ({"timestamp": "2026-11-07T09:00:00.000Z", "Vehicle": VIN_ONLY}, None),
            (
                battery(
                    {
                        "StateOfCharge": {"Current": None},
                        "Range": None,
                        "Charging": {"IsCharging": None, "IsPlugConnected": None},
                    }
                ),
                None,
            ),
            (battery(None), None),
            (battery({}), None),
            ({"timestamp": "2026-11-07T09:00:00.000Z", "Vehicle": None}, None),
            (DataHubNotFound("GET ev answered 404"), None),
        ],
        ids=[
            "charge",
            "charge left out",
            "vin only",
            "each",
            "branch",
            "empty",
            "nothing",
            "404",
        ],
    )
    async def test_registered_battery_entities_are_kept_and_unknown(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        ev: Any,
        lost: set[str] | None,
    ) -> None:
        await self._start(hass, entry, hub, monkeypatch, EV_ANSWER)
        before = self._ids(hass)
        assert all(before.values())
        registry = er.async_get(hass)
        assert float(hass.states.get(before["ev_battery"]).state) == 64
        registry.async_update_entity(before["ev_battery"], name="My battery")
        # Twice: what one restart keeps, the next must not lose.
        for _ in range(2):
            assert await hass.config_entries.async_unload(entry.entry_id)
            await self._start(hass, entry, hub, monkeypatch, ev)
            assert self._ids(hass) == before
            assert registry.async_get(before["ev_battery"]).name == "My battery"
            for key, entity_id in before.items():
                state = hass.states.get(entity_id)
                if state and (lost is None or key in lost):
                    assert state.state == "unknown", key
        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.parametrize("status", [None, {}, VIN_ONLY, {"Cabin": None}])
    @pytest.mark.parametrize(
        ("burns", "ev"),
        [
            ("diesel", DataHubForbidden("no ev")),
            ("PHEV Hybrid", EV_ANSWER),
            ("electric", EV_ANSWER),
            # Labels that say nothing of a plug: a car the EV endpoint answers.
            ("petrol", EV_ANSWER),
            (None, EV_ANSWER),
        ],
    )
    async def test_no_entity_is_lost_to_a_status_that_leaves_things_out(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        status: Any,
        burns: str | None,
        ev: Any,
    ) -> None:
        registry = er.async_get(hass)

        def registered() -> set[str]:
            entries = er.async_entries_for_config_entry(registry, entry.entry_id)
            return {e.entity_id for e in entries}

        await self._start(hass, entry, hub, monkeypatch, ev, burns)
        before = registered()
        fuel = registry.async_get_entity_id("sensor", DOMAIN, f"{KEPT}_fuel_level")
        # An electric car has no fuel level to lose.
        assert (fuel is None) == (burns == "electric")
        if fuel:
            assert float(hass.states.get(fuel).state) == 42
        assert await hass.config_entries.async_unload(entry.entry_id)
        if isinstance(ev, dict):
            ev = {"timestamp": ev["timestamp"], "Vehicle": VIN_ONLY}
        await self._start(
            hass, entry, hub, monkeypatch, ev, burns, level=None, status=status
        )
        assert registered() == before
        if fuel:
            assert hass.states.get(fuel).state == "unknown"
        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.parametrize(
        "ev", [DataHubNotFound("GET ev answered 404"), DataHubForbidden("no ev")]
    )
    async def test_a_hybrid_called_petrol_keeps_its_battery_when_refused(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        ev: Exception,
    ) -> None:
        await self._start(hass, entry, hub, monkeypatch, EV_ANSWER, "petrol")
        before = self._ids(hass)
        assert all(before.values())
        for _ in range(2):
            assert await hass.config_entries.async_unload(entry.entry_id)
            await self._start(hass, entry, hub, monkeypatch, ev, "petrol")
            assert self._ids(hass) == before
            assert hass.states.get(before["ev_battery"]).state == "unknown"
        # And it reads again once the endpoint is back.
        assert await hass.config_entries.async_unload(entry.entry_id)
        await self._start(hass, entry, hub, monkeypatch, EV_ANSWER, "petrol")
        assert float(hass.states.get(before["ev_battery"]).state) == 64
        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.parametrize("countdown", ["UNKNOWN", None, 0, "left out"])
    async def test_a_diesel_called_petrol_keeps_its_adblue(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        countdown: Any,
    ) -> None:
        # The countdown is what overruled JLR's fuel type when it was made.
        def fluid(distance: Any) -> dict[str, Any]:
            service = {} if distance == "left out" else {"DistanceToService": distance}
            engine = {"Diesel": {"ExhaustFluid": {"Service": service}}}
            return {"Powertrain": {"CombustionEngine": engine}, "TraveledDistance": 1}

        registry = er.async_get(hass)
        refused = DataHubForbidden("no ev")
        await self._start(
            hass, entry, hub, monkeypatch, refused, "petrol", status=fluid(8400)
        )
        adblue = {
            e.entity_id
            for e in er.async_entries_for_config_entry(registry, entry.entry_id)
            if "adblue" in e.unique_id
        }
        assert adblue
        assert await hass.config_entries.async_unload(entry.entry_id)
        await self._start(
            hass, entry, hub, monkeypatch, refused, "petrol", status=fluid(countdown)
        )
        for entity_id in adblue:
            assert registry.async_get(entity_id)
            assert hass.states.get(entity_id).state != "unavailable"
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_nothing_is_lost_whatever_the_details_turn_into(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        registry = er.async_get(hass)

        def registered() -> set[str]:
            entries = er.async_entries_for_config_entry(registry, entry.entry_id)
            return {e.entity_id for e in entries}

        await self._start(hass, entry, hub, monkeypatch, EV_ANSWER)
        before = registered()
        for fuel in ("petrol", "diesel", "electric", None):
            assert await hass.config_entries.async_unload(entry.entry_id)
            refused = DataHubNotFound("GET ev answered 404")
            await self._start(
                hass, entry, hub, monkeypatch, refused, fuel, status=VIN_ONLY
            )
            assert registered() == before
        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.parametrize("fuel", ["diesel", None])
    async def test_a_missing_reading_creates_nothing(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        fuel: str | None,
    ) -> None:
        # Hardware a car does not have is null too.
        await self._start(hass, entry, hub, monkeypatch, battery(None), fuel)
        assert not any(self._ids(hass).values())
        await hass.config_entries.async_unload(entry.entry_id)


class TestBatteryFromTheEvEndpoint:
    async def test_a_plug_in_car_is_read_with_every_status_read(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        seen: list[dict[str, str]] = []
        link, _ = bare(hass, entry, 3, on_status=lambda _, s, _t: seen.append(s))
        hub.datahub.ev_result = EV_ANSWER
        await status_loop(link)
        assert hub.datahub.calls.count("ev") == 3
        # Out with the car's first status, not after it: entities are built
        # from that one, and a battery missing from it was a battery gone.
        assert seen[0]["EV_STATE_OF_CHARGE"] == "64"
        assert seen[0]["EV_CHARGING_STATUS"] == "CHARGING"
        assert seen[0]["FUEL_LEVEL_PERC"] == "42"
        assert list(link.diagnostics()["ev"].values()) == ["permitted"]

    async def test_a_car_without_a_charge_port_is_asked_daily_not_every_read(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, _ = bare(hass, entry, 3)
        await status_loop(link)
        assert hub.datahub.calls.count("status") == 3
        assert hub.datahub.calls.count("ev") == 1
        (answer,) = link.ev.values()
        assert answer.startswith("refused")
        assert link._ev_due[KEPT] - time.monotonic() > 23 * 3600

    async def test_a_passing_ev_failure_on_a_known_car_does_not_cost_the_status(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        seen: list[dict[str, str]] = []
        link, _ = bare(hass, entry, 1, on_status=lambda _, s, _t: seen.append(s))
        hub.datahub.ev_result = EV_ANSWER
        await link._async_read_status()
        hub.datahub.ev_result = DataHubError("GET ev answered 500")
        seen.clear()
        await link._async_read_status()
        # Its battery is known; the status goes out with the battery held.
        assert seen and seen[0]["FUEL_LEVEL_PERC"] == "42"
        assert seen[0]["EV_STATE_OF_CHARGE"] == "64"
        assert link.ev[KEPT] == "permitted"

    async def test_a_car_without_a_battery_answering_404_is_written_off(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        from custom_components.jlr_incontrol.datahub import DataHubNotFound

        link, _ = bare(hass, entry, 1)
        hub.datahub.ev_result = DataHubNotFound("GET ev answered 404")
        await link._async_read_status()
        assert link.ev[KEPT].startswith("refused")

    async def test_a_sign_out_on_the_ev_endpoint_is_a_sign_out(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, _ = bare(hass, entry, 1)
        hub.datahub.ev_result = DataHubAuthError("revoked")
        await status_loop(link)
        assert link.signed_out


class TestRepairsAnOwnerCanAct:
    """What only the owner can put right at data.jlr.com, said where they look."""

    def issue(self, hass: HomeAssistant, entry: MockConfigEntry, name: str) -> Any:
        from homeassistant.helpers import issue_registry as ir

        return ir.async_get(hass).async_get_issue(
            "jlr_incontrol", f"{name}_{entry.entry_id}"
        )

    def hub_only(self, hass: HomeAssistant, entry: MockConfigEntry) -> None:
        data = {
            k: v
            for k, v in entry.data.items()
            if k not in ("refresh_token", "password", "sso_cookies")
        }
        hass.config_entries.async_update_entry(entry, data=data)

    async def test_a_car_not_declared_is_named(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, _ = bare(hass, entry, 1)
        self.hub_only(hass, entry)
        await status_loop(link)
        issue = self.issue(hass, entry, "datahub_location_refused")
        assert issue is not None
        assert issue.translation_placeholders["cars"].startswith("vehicle_")
        # Declared: the next read clears it.
        hub.datahub.location_result = {"Vehicle": {}}
        link._location_due.clear()
        link._pause = Steps(1)  # type: ignore[method-assign]
        await status_loop(link)
        assert self.issue(hass, entry, "datahub_location_refused") is None

    async def test_a_car_whose_readings_are_refused_is_named(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        link, _ = bare(hass, entry, 1)
        hub.datahub.status_result = DataHubForbidden("status")
        await status_loop(link)
        assert self.issue(hass, entry, "datahub_status_refused") is not None
        hub.datahub.status_result = FakeDataHub(None, "x", "k").status_result
        await link._async_read_status()
        assert self.issue(hass, entry, "datahub_status_refused") is None

    async def test_a_certificate_running_out_is_said_a_month_ahead(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:

        link, _ = bare(hass, entry, 1)
        monkeypatch.setattr(
            datahub_link,
            "certificate_expiry",
            lambda _: dt_util.utcnow() + timedelta(days=200),
        )
        await link._async_read_status()
        assert self.issue(hass, entry, "datahub_certificate_expiring") is None
        monkeypatch.setattr(
            datahub_link,
            "certificate_expiry",
            lambda _: dt_util.utcnow() + timedelta(days=10),
        )
        await link._async_read_status()
        issue = self.issue(hass, entry, "datahub_certificate_expiring")
        assert issue is not None and issue.translation_placeholders["date"]


class TestReviewProbes:
    async def test_a_link_refused_at_startup_still_offers_linking_again(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Repairs said to link again, and the options had nowhere to do it:
        # with setup failed there is no running link to ask.
        monkeypatch.setattr(f"{Refresh.__module__}.FIRST_SNAPSHOT_TIMEOUT", 0.05)
        link_entry(entry, hass)
        data = {
            k: v
            for k, v in entry.data.items()
            if k not in ("refresh_token", "password", "sso_cookies", "username")
        }
        hass.config_entries.async_update_entry(entry, data=data)
        build = datahub_link.DataHubClient

        def revoked(*args: Any) -> Any:
            fake = build(*args)
            fake.refresh_result = DataHubAuthError("revoked")
            return fake

        monkeypatch.setattr(datahub_link, "DataHubClient", revoked)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is not ConfigEntryState.LOADED
        menu = await hass.config_entries.options.async_init(entry.entry_id)
        assert "datahub_relink" in menu["menu_options"]

    async def test_a_passing_ev_error_is_not_a_car_without_a_battery(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        seen: list[dict[str, str]] = []
        link, _ = bare(hass, entry, 1, on_status=lambda _, s, _t: seen.append(s))
        hub.datahub.ev_result = [DataHubError("GET ev answered 500"), EV_ANSWER]
        await link._async_read_status()
        # Not written off for a day, and the car's first status is held back
        # rather than going out without its battery: setup prunes by it.
        assert not link.ev.get(KEPT, "").startswith("refused")
        assert seen == []
        await link._async_read_status()
        assert hub.datahub.calls.count("ev") == 2
        assert seen and seen[-1]["EV_STATE_OF_CHARGE"] == "64"

    async def test_a_car_without_a_battery_is_still_written_off(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        seen: list[dict[str, str]] = []
        link, _ = bare(hass, entry, 1, on_status=lambda _, s, _t: seen.append(s))
        await link._async_read_status()
        assert link.ev[KEPT].startswith("refused")
        assert seen and "EV_STATE_OF_CHARGE" not in seen[-1]
