"""Last-journey sensors, from the Data Hub's journeys, in a running core.

Set up on the Data Hub with the stream parked, as in test_datahub_source.
JLR refused journeys to owners until November 2026, so a car whose journeys
are refused must gain no sensors, and a car whose journeys arrive after the
rest of its sensors must not lose them to the prune on the next restart.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from doubles import KEPT, SOLD, Doubles, FakeDataHub  # noqa: E402
from homeassistant.components.sensor import SensorExtraStoredData  # noqa: E402
from homeassistant.core import HomeAssistant, State  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.helpers import restore_state  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    mock_restore_cache_with_extra_data,
)

from custom_components.jlr_incontrol import datahub_link  # noqa: E402
from custom_components.jlr_incontrol.const import DOMAIN  # noqa: E402

SETTINGS = {
    "client_id": "dsas-0123456789ab",
    "private_key": "not used by the fake",
    "certificate": "",
    "refresh_token": "offline-1",
    "vehicles": [KEPT],
    "account_id": "acct-1",
}

# Made-up values in the shape JLR send.
ANSWER = {
    "items": [
        {
            "journeyId": "10000001",
            "startTime": "2026-11-08T18:00:00Z",
            "endTime": "2026-11-08T18:30:00Z",
            "duration": 1800,
            "distance": {"value": 32.19, "unit": "km"},
            "averageSpeed": {"value": 64.37, "unit": "km/h"},
            "startLocation": {"latitude": "51.5000", "longitude": "-0.1200"},
            "endLocation": {"latitude": "51.6000", "longitude": "-0.1300"},
        }
    ],
    "page": {"totalElements": 1, "totalPages": 1, "currentPage": 0, "pageSize": 20},
}

SENSORS = (
    "sensor.test_car_last_journey_distance",
    "sensor.test_car_last_journey_duration",
    "sensor.test_car_last_journey_average_speed",
    "sensor.test_car_last_journey_ended",
)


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


async def set_up(hass: HomeAssistant, entry: MockConfigEntry, **options: Any) -> None:
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "datahub": dict(SETTINGS)}, options=options
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    # The journeys read follows the status and location reads in the link's
    # own task, which core does not wait for.
    for _ in range(20):
        if entry.runtime_data.datahub.journey_access:
            break
        await asyncio.sleep(0)
    await hass.async_block_till_done()


class TestLastJourney:
    async def test_a_car_with_journeys_shows_its_last(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        distance, duration, speed, ended = (hass.states.get(e) for e in SENSORS)
        assert float(distance.state) == pytest.approx(32.19)
        assert distance.attributes["unit_of_measurement"] == "km"
        assert float(duration.state) == 30
        assert duration.attributes["unit_of_measurement"] == "min"
        assert float(speed.state) == pytest.approx(64.37)
        assert ended.state == "2026-11-08T18:30:00+00:00"
        assert ended.attributes["started"] == "2026-11-08T18:00:00+00:00"
        # The last-journey sensors are single readings, not where it went.
        assert "51.6" not in repr([hass.states.get(e) for e in SENSORS])
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_distance_and_speed_follow_the_distance_option(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry, distance_unit="miles")
        distance = hass.states.get(SENSORS[0])
        speed = hass.states.get(SENSORS[2])
        assert distance.attributes["unit_of_measurement"] == "mi"
        assert float(distance.state) == pytest.approx(20.0, abs=0.01)
        assert speed.attributes["unit_of_measurement"] == "mph"
        assert float(speed.state) == pytest.approx(40.0, abs=0.01)
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_a_car_refused_journeys_gains_no_sensors(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        await set_up(hass, entry)
        assert entry.runtime_data.datahub.journey_access[KEPT].startswith("refused")
        assert all(hass.states.get(e) is None for e in SENSORS)
        # The rest of the car is there as ever.
        assert hass.states.get("sensor.test_car_fuel_level") is not None
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_the_sensors_outlive_a_restart_that_has_not_read_them_yet(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        # Next time round JLR fail to answer: the status builds the car and
        # prunes before any journey is read.
        monkeypatch.setattr(FakeDataHub, "journeys", datahub_link.DataHubError("500"))
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        for key in (
            "last_journey_distance",
            "last_journey_duration",
            "last_journey_average_speed",
            "last_journey_end",
        ):
            assert registry.async_get_entity_id("sensor", DOMAIN, f"{KEPT}_{key}")
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_a_journey_read_later_adds_the_sensors_then(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        await set_up(hass, entry)
        link = entry.runtime_data.datahub
        assert hass.states.get(SENSORS[0]) is None
        before = len(hass.states.async_entity_ids("sensor"))
        link.client.journeys_result = ANSWER
        await link._async_read_journeys({KEPT})
        await hass.async_block_till_done()
        assert float(hass.states.get(SENSORS[0]).state) == pytest.approx(32.19)
        # A newer journey updates the sensors already there, adding none.
        newer = {**ANSWER["items"][0], "endTime": "2026-11-09T08:00:00Z"}
        newer["distance"] = {"value": 5.0, "unit": "km"}
        link.client.journeys_result = {**ANSWER, "items": [newer]}
        await link._async_read_journeys({KEPT})
        await hass.async_block_till_done()
        assert float(hass.states.get(SENSORS[0]).state) == 5.0
        # Four last-journey sensors and the recent journeys.
        assert len(hass.states.async_entity_ids("sensor")) == before + 5
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_changing_the_option_later_reaches_them(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry, distance_unit="km")
        assert hass.states.get(SENSORS[0]).attributes["unit_of_measurement"] == "km"
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        await set_up(hass, entry, distance_unit="miles")
        assert hass.states.get(SENSORS[0]).attributes["unit_of_measurement"] == "mi"
        assert hass.states.get(SENSORS[2]).attributes["unit_of_measurement"] == "mph"
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_energy_used_appears_only_once_jlr_send_it(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        energy = "sensor.test_car_last_journey_energy_used"
        fuel = "sensor.test_car_last_journey_fuel_used"
        assert hass.states.get(energy) is None
        assert hass.states.get(fuel) is None
        link = entry.runtime_data.datahub
        newer = {
            **ANSWER["items"][0],
            "endTime": "2026-11-09T08:00:00Z",
            "energyUsed": {"value": 6.25, "unit": "kWh"},
        }
        link.client.journeys_result = {**ANSWER, "items": [newer]}
        await link._async_read_journeys({KEPT})
        await hass.async_block_till_done()
        state = hass.states.get(energy)
        assert float(state.state) == 6.25
        assert state.attributes["unit_of_measurement"] == "kWh"
        assert hass.states.get(fuel) is None
        # A later journey without it leaves the sensor there, reading unknown
        # rather than a zero JLR never sent.
        plain = {**ANSWER["items"][0], "endTime": "2026-11-10T08:00:00Z"}
        link.client.journeys_result = {**ANSWER, "items": [plain]}
        await link._async_read_journeys({KEPT})
        await hass.async_block_till_done()
        assert hass.states.get(energy).state == "unknown"
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_a_journey_for_a_car_not_yet_known_waits_for_the_car(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        # The link can hold a car the coordinator has not taken on yet; its
        # sensors would have no device to belong to.
        await set_up(hass, entry)
        link = entry.runtime_data.datahub
        before = len(hass.states.async_entity_ids("sensor"))
        link.journeys[SOLD] = {"ended": None, "distance": 1.0}
        link._notify()
        await hass.async_block_till_done()
        assert len(hass.states.async_entity_ids("sensor")) == before
        await hass.config_entries.async_unload(entry.entry_id)


RECENT = "sensor.test_car_recent_journeys"


class TestRecentJourneys:
    """The trip history owners asked for (#63), places included."""

    async def test_the_car_gains_its_recent_journeys(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        state = hass.states.get(RECENT)
        assert state.state == "1"
        (journey,) = state.attributes["journeys"]
        assert journey["ended"] == "2026-11-08T18:30:00+00:00"
        assert journey["start"] == {"latitude": 51.5, "longitude": -0.12}
        assert journey["end"] == {"latitude": 51.6, "longitude": -0.13}
        assert journey["distance_km"] == pytest.approx(32.19)
        # Shown on the entity, and nowhere a diagnostics download carries.
        from custom_components.jlr_incontrol.diagnostics import (
            async_get_config_entry_diagnostics,
        )

        report = await async_get_config_entry_diagnostics(hass, entry)
        assert "51.6" not in repr(report)
        assert "-0.13" not in repr(report)
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_a_failed_older_page_still_moves_both_on(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # The older page failing once held the last journey at the trip
        # before; both sensors now take the newest, and agree.
        from custom_components.jlr_incontrol.datahub import DataHubError

        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        link = entry.runtime_data.datahub
        newer = {**ANSWER["items"][0], "endTime": "2026-11-09T08:00:00Z"}
        newer["journeyId"] = "10000002"
        newer["distance"] = {"value": 42.0, "unit": "km"}
        page = {"totalElements": 41, "totalPages": 3, "currentPage": 0}
        link.client.journeys_result = [
            {**ANSWER, "page": page},
            {"items": [newer], "page": page},
            DataHubError("500"),
        ]
        await link._async_read_journeys({KEPT})
        await hass.async_block_till_done()
        assert float(hass.states.get(SENSORS[0]).state) == 42.0
        journeys = hass.states.get(RECENT).attributes["journeys"]
        assert journeys[0]["distance_km"] == 42.0
        assert journeys[0]["ended"] == hass.states.get(SENSORS[3]).state
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_a_car_refused_journeys_gains_none(
        self, hass: HomeAssistant, entry: MockConfigEntry, hub: Doubles
    ) -> None:
        await set_up(hass, entry)
        assert hass.states.get(RECENT) is None

    async def test_it_outlives_a_restart_that_has_not_read_them_yet(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # Built after the status that prunes: without protection it went
        # on every restart, history and all, as the last-journey ones did.
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        assert hass.states.get(RECENT) is not None
        assert await hass.config_entries.async_unload(entry.entry_id)
        monkeypatch.setattr(FakeDataHub, "journeys", None)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert er.async_get(hass).async_get(RECENT) is not None
        await hass.config_entries.async_unload(entry.entry_id)


class TestNoJourneys:
    """An answer of none is a count of 0, not an unknown one."""

    EMPTY = {"items": [], "page": {"totalPages": 0}}

    async def _restart_with(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        monkeypatch: pytest.MonkeyPatch,
        answer: dict[str, Any],
    ) -> None:
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        monkeypatch.setattr(FakeDataHub, "journeys", answer)
        await set_up(hass, entry)

    async def test_a_registered_sensor_reads_nought(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await self._restart_with(hass, entry, monkeypatch, self.EMPTY)
        state = hass.states.get(RECENT)
        assert state.state == "0"
        assert state.attributes["journeys"] == []
        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.parametrize(
        "answer", [{"page": {"totalPages": 1}}, {"items": [{"journeyId": "1"}]}]
    )
    async def test_an_answer_that_cannot_be_read_stays_unknown(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        answer: dict[str, Any],
    ) -> None:
        await self._restart_with(hass, entry, monkeypatch, answer)
        assert hass.states.get(RECENT).state == "unknown"
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_an_empty_answer_clears_nothing_held(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        link = entry.runtime_data.datahub
        link.client.journeys_result = self.EMPTY
        await link._async_read_journeys({KEPT})
        await hass.async_block_till_done()
        assert hass.states.get(RECENT).state == "1"
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_a_car_that_never_had_one_gains_no_sensor(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(FakeDataHub, "journeys", self.EMPTY)
        await set_up(hass, entry)
        assert entry.runtime_data.datahub.recent_journeys == {KEPT: []}
        assert hass.states.get(RECENT) is None
        await hass.config_entries.async_unload(entry.entry_id)


async def test_the_list_is_kept_out_of_the_recorder(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hub: Doubles,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Twenty journeys at every change would grow the database for no use,
    # and an attribute over 16 KB is dropped from it anyway. The recorder
    # leaves out whatever a state's own info names here.
    monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
    await set_up(hass, entry)
    state = hass.states.get(RECENT)
    assert "journeys" in state.attributes
    assert state.state_info is not None
    assert "journeys" in state.state_info["unrecorded_attributes"]
    await hass.config_entries.async_unload(entry.entry_id)


_AS_3_0_1 = object()


def _restored(
    entity_id: str, value: Any, journey_ended: Any = _AS_3_0_1, **attributes: Any
) -> tuple[Any, Any]:
    """One entity's last state and extra data, as core.restore_state holds.

    Without ``journey_ended``, the data is shaped as 3.0.1 stored it.
    """
    extra = SensorExtraStoredData(value, None).as_dict()
    if journey_ended is not _AS_3_0_1:
        extra["journey_ended"] = journey_ended
    return (
        State(entity_id, "" if value is None else str(value), attributes),
        extra,
    )


# A journey that ended after ANSWER's, as restored.
LATER = "2026-12-10T09:30:00+00:00"


def _all_restored(ended: str, **extra: Any) -> tuple[Any, ...]:
    return (
        _restored(SENSORS[0], 12.5, **extra),
        _restored(SENSORS[1], 1200.0, **extra),
        _restored(SENSORS[2], 37.5, **extra),
        _restored(
            SENSORS[3],
            datetime.fromisoformat(ended),
            started="2026-12-10T09:10:00+00:00",
            **extra,
        ),
    )


class TestRestart:
    """JLR answered 404 to every car's journeys from 16 December 2026."""

    async def _register_then_restart(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        monkeypatch.setattr(
            FakeDataHub, "journeys", datahub_link.DataHubNotFound("404")
        )

    async def test_a_registered_car_keeps_its_sensors_and_values(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await self._register_then_restart(hass, entry, monkeypatch)
        ended = datetime(2026, 12, 10, 9, 30, tzinfo=UTC)
        mock_restore_cache_with_extra_data(
            hass,
            (
                _restored(SENSORS[0], 12.5),
                _restored(SENSORS[1], 1200.0),
                _restored(SENSORS[2], 37.5),
                _restored(
                    SENSORS[3],
                    ended,
                    started="2026-12-10T09:10:00+00:00",
                ),
            ),
        )
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.runtime_data.datahub.journey_access[KEPT].startswith("refused")
        distance, duration, speed, end = (hass.states.get(e) for e in SENSORS)
        assert float(distance.state) == 12.5
        assert float(duration.state) == 20
        assert float(speed.state) == 37.5
        assert end.state == "2026-12-10T09:30:00+00:00"
        assert end.attributes["started"] == "2026-12-10T09:10:00+00:00"
        # Not restored: its list holds coordinates, which stay off disk.
        recent = hass.states.get(RECENT)
        assert recent.state == "unknown"
        assert recent.attributes["journeys"] == []
        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.parametrize("shape", ["3.0.2", "3.0.1"])
    async def test_an_older_answer_does_not_replace_a_newer_restored_journey(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        shape: str,
    ) -> None:
        # 3.0.1 stored no end with each value, so the others are protected
        # through the end sensor's stored state.
        await self._register_then_restart(hass, entry, monkeypatch)
        extra = {"journey_ended": LATER} if shape == "3.0.2" else {}
        mock_restore_cache_with_extra_data(hass, _all_restored(LATER, **extra))
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        assert entry.runtime_data.datahub.journeys[KEPT]
        distance, duration, speed, end = (hass.states.get(e) for e in SENSORS)
        assert float(distance.state) == 12.5
        assert float(duration.state) == 20
        assert float(speed.state) == 37.5
        assert end.state == LATER
        assert end.attributes["started"] == "2026-12-10T09:10:00+00:00"
        await hass.config_entries.async_unload(entry.entry_id)

    @pytest.mark.parametrize(
        "ended",
        [
            "2026-11-08T17:00:00+00:00",
            # The same journey, read again.
            "2026-11-08T18:30:00+00:00",
            "not a time",
            None,
        ],
    )
    async def test_an_answer_no_older_than_the_restored_one_replaces_it(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        ended: str | None,
    ) -> None:
        await self._register_then_restart(hass, entry, monkeypatch)
        mock_restore_cache_with_extra_data(
            hass, (_restored(SENSORS[0], 12.5, journey_ended=ended),)
        )
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        assert float(hass.states.get(SENSORS[0]).state) == pytest.approx(32.19)
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_the_end_is_stored_with_each_value_and_outlives_restarts(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(FakeDataHub, "journeys", ANSWER)
        await set_up(hass, entry)
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        stored = restore_state.async_get(hass).last_states
        for entity_id in SENSORS:
            data = stored[entity_id].extra_data.as_dict()
            assert data["journey_ended"] == "2026-11-08T18:30:00+00:00"
        older = {**ANSWER["items"][0], "endTime": "2026-11-07T08:00:00Z"}
        older["distance"] = {"value": 5.0, "unit": "km"}
        monkeypatch.setattr(FakeDataHub, "journeys", {**ANSWER, "items": [older]})
        # Twice: what is stored while showing restored values must protect
        # them again.
        for _ in range(2):
            await set_up(hass, entry)
            distance = hass.states.get(SENSORS[0])
            assert float(distance.state) == pytest.approx(32.19)
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()

    async def test_a_later_read_replaces_the_restored_values(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        await self._register_then_restart(hass, entry, monkeypatch)
        mock_restore_cache_with_extra_data(hass, (_restored(SENSORS[0], 12.5),))
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert float(hass.states.get(SENSORS[0]).state) == 12.5
        link = entry.runtime_data.datahub
        link.client.journeys_result = ANSWER
        await link._async_read_journeys({KEPT})
        await hass.async_block_till_done()
        assert float(hass.states.get(SENSORS[0]).state) == pytest.approx(32.19)
        ended = hass.states.get(SENSORS[3])
        assert ended.attributes["started"] == "2026-11-08T18:00:00+00:00"
        assert hass.states.get(RECENT).state == "1"
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_a_car_that_never_had_them_gains_none_when_refused(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            FakeDataHub, "journeys", datahub_link.DataHubNotFound("404")
        )
        await set_up(hass, entry)
        assert all(hass.states.get(e) is None for e in (*SENSORS, RECENT))
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_a_refusal_is_said_once_and_so_is_the_recovery(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=datahub_link.__name__)
        await set_up(hass, entry)
        link = entry.runtime_data.datahub
        for _ in range(2):
            await link._async_read_journeys({KEPT})

        def said(text: str) -> list[logging.LogRecord]:
            return [
                r
                for r in caplog.records
                if r.levelno == logging.INFO and text in r.getMessage()
            ]

        assert len(said("journeys for")) == 1
        assert "failing" in said("journeys for")[0].getMessage()
        link.client.journeys_result = ANSWER
        await link._async_read_journeys({KEPT})
        assert len(said("working again")) == 1
        assert "journeys for" in said("working again")[0].getMessage()
        await hass.config_entries.async_unload(entry.entry_id)

    async def test_a_failed_read_is_said_once_too(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        hub: Doubles,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.INFO, logger=datahub_link.__name__)
        await set_up(hass, entry)
        link = entry.runtime_data.datahub
        link.client.journeys_result = datahub_link.DataHubError("500")
        for _ in range(2):
            await link._async_read_journeys({KEPT})
        failing = [
            r
            for r in caplog.records
            if r.levelno == logging.INFO and "journeys for" in r.getMessage()
        ]
        assert len(failing) == 1
        await hass.config_entries.async_unload(entry.entry_id)
