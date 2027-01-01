"""Every reading the Data Hub sends, as an entity.

Driven end to end: a Data Hub snapshot in JLR's own nested shape goes through
the translation, the coordinator and the platforms of a running Home
Assistant, and what comes out is read back from the state machine. The values
are made up, in the shapes JLR's catalog gives.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import timedelta
from itertools import permutations, product
from typing import Any

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from doubles import KEPT, Doubles, FakeDataHub  # noqa: E402
from homeassistant.const import EVENT_STATE_CHANGED, STATE_UNKNOWN  # noqa: E402
from homeassistant.core import HomeAssistant, callback  # noqa: E402
from homeassistant.helpers import entity_registry as er  # noqa: E402
from homeassistant.helpers.entity import Entity  # noqa: E402
from homeassistant.util import dt as dt_util  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
    async_fire_time_changed,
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


def seat(folded: str, held: str) -> dict[str, Any]:
    return {"IsFolded": folded, "IsMovementInhibited": held}


VEHICLE: dict[str, Any] = {
    "VehicleIdentification": {"VIN": KEPT},
    "TraveledDistance": 12345000,
    "Body": {
        "Hood": {"IsLocked": "LOCKED"},
        "Convertible": {"IsOpen": "FALSE"},
        "Lights": {"Beam": {"Low": {"IsOn": "TRUE"}}},
        "Security": {
            "Alarm": {"Mode": "ALARM_ARMED"},
            "IsEngineBlocked": "NORMAL_UNBLOCKED",
            "IsPanicAlarmTriggered": "UNKNOWN",
        },
        "Crash": {
            "Airbag": {"IsFired": "SRS_NOT_DEPLOYED"},
            "Front": {"IsImpactDetected": "FALSE"},
        },
    },
    "Connectivity": {"PrivacyMode": "FALSE"},
    "Chassis": {
        "Axle": {
            "Row1": {
                "Wheel": {
                    "Left": {"Tire": {"IsPressureLow": "NORMAL"}},
                    "Right": {"Tire": {"IsPressureLow": "LOW"}},
                }
            }
        }
    },
    "LowVoltageBattery": {
        "IsBatteryLow": "BATTERY_1_1",
        "StateOfHealth": "NONE",
        "StateOfChargeEstimate": "ACCURATE",
    },
    "System": {"Lifecycle": {"Mode": "CUSTOMER"}},
    "Cabin": {
        "HVAC": {
            "IsAirConditioningActive": "FALSE",
            "AirConditioning": {
                "Status": "OFF",
                "Mode": "TIMED",
                "PrioritySetting": "PRIORITIZE_COMFORT",
                "TimeRemaining": 30,
                "VentingTime": 30,
                "FuelFiredHeater": {"Setting": "ENABLED", "TimeRemaining": 0},
            },
            "Schedule": {
                "IsActive": "TRUE",
                "Primary": {"Month": 11, "Day": 9, "Hour": 6, "Minute": 45},
                "Secondary": {"Month": 0, "Day": 0, "Hour": 0, "Minute": 0},
            },
            "Cleaning": {
                "IsCycleActive": "INACTIVE",
                "CycleTimeRemaining": 40,
                "LastCycleStatus": "NO_LAST_CYCLE",
                "LastCycle": {"Error": "NONE"},
            },
        },
        "Seat": {
            "Row1": {"PassengerSide": {"Backrest": seat("UNFOLDED", "NOTINHIBITED")}},
            "Row2": {
                "DriverSide": {"Backrest": seat("FOLDED", "NOTINHIBITED")},
                "PassengerSide": {"Backrest": seat("MIDTRAVELSTATIONARY", "INHIBITED")},
                "Middle": {
                    "Armrest": seat("UNFOLDED", "NOTINHIBITED"),
                    "SkiHatch": seat("SOMETHING_NEW", "NOTINHIBITED"),
                },
            },
        },
    },
    "Schedule": {
        "Departure": {
            "IsSet": "TRUE",
            "Year": 2026,
            "Month": 11,
            "Day": 8,
            "Hour": 7,
            "Minute": 30,
        }
    },
    "Powertrain": {
        "Range": 640,
        "FuelSystem": {"RelativeLevel": 42, "AbsoluteLevel": 33, "Range": 500},
        "CombustionEngine": {
            "DieselExhaustFluid": {"Level": 80},
            "Diesel": {"ParticulateFilter": {"IsLevelLow": "CLEAR"}},
        },
    },
}

ELECTRIC: dict[str, Any] = {
    "VehicleIdentification": {"VIN": KEPT},
    "TraveledDistance": 12345000,
    # What an I-Pace sent with no fuel-fired heater and no departure timer.
    "Cabin": {
        "HVAC": {
            "AirConditioning": {
                "FuelFiredHeater": {"Setting": "DISABLED", "TimeRemaining": 27}
            }
        }
    },
    "Schedule": {
        "Departure": {
            "IsSet": "TRUE",
            "Year": 2000,
            "Month": 1,
            "Day": 1,
            "Hour": 0,
            "Minute": 0,
        }
    },
    "Powertrain": {
        # An electric car can still send the fuel signals, empty, and an
        # I-Pace sends an engine oil warning.
        "FuelSystem": {"AbsoluteLevel": 0},
        "CombustionEngine": {"EngineOil": {"IsLevelLow": "NORMAL"}},
        "TractionBattery": {
            "StateOfCharge": {"Displayed": 80, "Current": 78},
            "Range": 300,
            "BatteryConditioning": {"IsActive": "TRUE"},
            "Charging": {
                "Status": "CHARGING",
                "Method": "WIRED",
                "IsCharging": "TRUE",
                "ChargingPort": {"AnyPosition": {"IsChargingCableConnected": "TRUE"}},
                "TimeToBulkCharged": 45,
                "Session": {"Energy": 12},
                "ChargeLimit": 90,
                "ChargeLimitSetting": {
                    "OneOffValue": 100,
                    "OneOffMode": "INACTIVE",
                    "PermanentMode": "ACTIVE",
                },
                "ChargeRate": 40,
                "StateOfChargeRate": 9.5,
                "ChargingModeChoice": "TimedChargingNotActive",
            },
            "RangeEstimation": {
                "Consumption": {
                    "SpeedBracket": {f"SB{n}": 100 + 20 * n for n in range(1, 8)},
                    "Ascent": 300.0,
                    "Descent": 120.0,
                    "Stationary": 0.1,
                },
                # As JLR send them: usable in hundredths of a kWh,
                # regenerated in Wh (measured on an I-Pace).
                "UsableEnergy": {
                    "Initial": 8450,
                    "Regenerative": 2500,
                    "Revised": 8300,
                },
            },
        },
    },
}


# A diesel the Data Hub calls petrol, as it did a 2019 Range Rover SDV8: its
# AdBlue service countdown is the car's own word that it has AdBlue.
MISLABELLED_DIESEL: dict[str, Any] = {
    **VEHICLE,
    "Powertrain": {
        **VEHICLE["Powertrain"],
        "CombustionEngine": {
            **VEHICLE["Powertrain"]["CombustionEngine"],
            "DieselExhaustFluid": {"Level": 0, "IsLevelLow": "NORMAL"},
            "Diesel": {
                "ParticulateFilter": {"IsLevelLow": "CLEAR"},
                "ExhaustFluid": {"Service": {"DistanceToService": 8400}},
            },
        },
    },
}


@pytest.fixture
def snapshot() -> dict[str, Any]:
    return VEHICLE


@pytest.fixture
def fuel(snapshot: dict[str, Any]) -> str:
    return "electric" if snapshot is ELECTRIC else "diesel"


@pytest.fixture
def body() -> str:
    return "5 Door"


@pytest.fixture
def ev_answer() -> dict[str, Any] | None:
    """What the EV endpoint answers; None keeps the fake's refusal."""
    return None


@pytest.fixture
def every_entity_on(monkeypatch: pytest.MonkeyPatch) -> None:
    # Most of these are off by default, and an entity that is off has no
    # state to read. Core's own tests switch them on the same way.
    monkeypatch.setattr(
        Entity, "entity_registry_enabled_default", property(lambda self: True)
    )


@pytest.fixture
async def car(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    doubles: Doubles,
    monkeypatch: pytest.MonkeyPatch,
    every_entity_on: None,
    snapshot: dict[str, Any],
    fuel: str,
    body: str,
    ev_answer: dict[str, Any] | None,
) -> AsyncIterator[None]:
    """A car on the Data Hub, every entity switched on, holding ``snapshot``."""

    class Hub(FakeDataHub):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            self.status_result = {
                "timestamp": "2026-11-07T09:00:00.000Z",
                "Vehicle": snapshot,
            }
            self.vehicle_result["Vehicle"]["Powertrain"] = {"FuelType": fuel}
            self.vehicle_result["Vehicle"]["Exterior"] = {"Colour": "Santorini Black"}
            self.vehicle_result["Vehicle"]["VehicleIdentification"]["BodyType"] = body
            if ev_answer is not None:
                self.ev_result = ev_answer

    # The real link, reading the fake JLR client.
    monkeypatch.setattr(
        "custom_components.jlr_incontrol.coordinator.DataHubLink",
        datahub_link.DataHubLink,
    )
    monkeypatch.setattr(datahub_link, "DataHubClient", doubles.builder("datahub", Hub))

    async def parked(**kwargs: Any) -> str:
        await asyncio.Event().wait()
        return "unreachable"

    monkeypatch.setattr(datahub_link, "run_session", parked)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "datahub": dict(SETTINGS)}
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    yield
    await hass.config_entries.async_unload(entry.entry_id)


def state_id(hass: HomeAssistant, platform: str, key: str) -> str | None:
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{KEPT}_{key}")


def state(hass: HomeAssistant, platform: str, key: str) -> str | None:
    entity_id = state_id(hass, platform, key)
    if entity_id is None:
        return None
    found = hass.states.get(entity_id)
    return None if found is None else found.state


def local(hass: HomeAssistant, key: str) -> tuple[int, ...]:
    value = state(hass, "sensor", key)
    parsed = dt_util.parse_datetime(value or "")
    assert parsed is not None, value
    when = dt_util.as_local(parsed)
    return (when.year, when.month, when.day, when.hour, when.minute)


@pytest.mark.usefixtures("car")
class TestTheCarsOwnReadings:
    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            ("fuel_volume", "33.0"),
            # Tenths of a litre on the wire.
            ("adblue_to_refill", "8.0"),
            ("engine_immobiliser", "Normal unblocked"),
            ("lifecycle_mode", "Customer"),
            ("battery_12v_status", "Battery 1 1"),
            ("battery_12v_health", "None"),
            ("battery_12v_estimate", "Accurate"),
            ("climate_mode", "timed"),
            ("climate_priority", "comfort"),
            ("climate_run_time", "30.0"),
            ("climate_venting_time", "30.0"),
            ("heater_time_remaining", "0.0"),
            ("air_cleaning_cycle_time", "40.0"),
            ("air_cleaning_last_cycle", "No last cycle"),
            ("air_cleaning_last_error", "None"),
            ("colour", "Santorini Black"),
            ("seat_front_right", "unfolded"),
            ("seat_rear_left", "folded"),
            ("seat_rear_right", "part_folded"),
            ("rear_armrest", "unfolded"),
        ],
    )
    def test_a_sensor(self, hass: HomeAssistant, key: str, expected: str) -> None:
        assert state(hass, "sensor", key) == expected

    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            ("bonnet_lock", "off"),
            ("headlights", "on"),
            # UNKNOWN from the car is unknown here, not "no panic".
            ("panic_alarm", STATE_UNKNOWN),
            ("airbag_deployed", "off"),
            ("front_impact", "off"),
            ("privacy_mode", "off"),
            ("particulate_filter_warning", "off"),
            ("tyre_warning_fl", "off"),
            ("tyre_warning_fr", "on"),
            ("climate", "off"),
            ("air_conditioning", "off"),
            ("climate_timer", "on"),
            ("departure_timer", "on"),
            ("heater_enabled", "on"),
            ("air_cleaning", "off"),
            ("seat_rear_left_held", "off"),
            ("seat_rear_right_held", "on"),
        ],
    )
    def test_a_binary_sensor(
        self, hass: HomeAssistant, key: str, expected: str
    ) -> None:
        assert state(hass, "binary_sensor", key) == expected

    def test_the_departure_timer_is_one_time(self, hass: HomeAssistant) -> None:
        # Read off the car's clock, which is the owner's: Home Assistant's
        # time zone, not UTC.
        assert local(hass, "departure_time") == (2026, 11, 8, 7, 30)

    def test_a_climate_timer_takes_the_year_nearest_now(
        self, hass: HomeAssistant
    ) -> None:
        # No year comes with it, so only the rest can be checked here.
        assert local(hass, "climate_timer_1")[1:] == (11, 9, 6, 45)

    def test_an_unset_timer_reads_unknown_not_new_year(
        self, hass: HomeAssistant
    ) -> None:
        assert state(hass, "sensor", "climate_timer_2") == STATE_UNKNOWN

    def test_a_fold_position_outside_the_catalog_is_unknown(
        self, hass: HomeAssistant
    ) -> None:
        assert state(hass, "sensor", "ski_hatch") == STATE_UNKNOWN

    def test_a_reading_the_car_does_not_send_has_no_entity(
        self, hass: HomeAssistant
    ) -> None:
        # No third row on this car, so no third-row entities.
        assert state(hass, "sensor", "seat_third_row_left") is None
        assert state(hass, "binary_sensor", "seat_third_row_left_held") is None

    def test_a_car_with_no_charge_port_gets_none_of_the_electric_ones(
        self, hass: HomeAssistant
    ) -> None:
        assert state(hass, "sensor", "ev_charge_limit") is None


@pytest.mark.usefixtures("car")
class TestWhatIsLeftOff:
    """A reading that means nothing for this kind of car has no entity."""

    def test_a_diesel_has_no_total_range_or_soft_top(self, hass: HomeAssistant) -> None:
        # Its total range is its fuel range, and a hard-top still reports the
        # convertible roof key.
        assert state(hass, "sensor", "total_range") is None
        assert state(hass, "binary_sensor", "convertible_roof") is None
        assert state(hass, "sensor", "adblue_to_refill") is not None

    @pytest.mark.parametrize("fuel", ["petrol"])
    def test_a_petrol_car_has_no_adblue(self, hass: HomeAssistant) -> None:
        # It sends the AdBlue keys all the same.
        assert state(hass, "sensor", "adblue_to_refill") is None
        assert state(hass, "binary_sensor", "particulate_filter_warning") is not None

    @pytest.mark.parametrize("fuel", ["petrol"])
    @pytest.mark.parametrize("snapshot", [MISLABELLED_DIESEL])
    def test_a_diesel_called_petrol_keeps_its_adblue(self, hass: HomeAssistant) -> None:
        assert state(hass, "sensor", "adblue_range") == "8400.0"
        assert state(hass, "sensor", "adblue_to_refill") == "0.0"
        assert state(hass, "binary_sensor", "adblue_warning") == "off"

    @pytest.mark.parametrize("fuel", ["petrol plug-in hybrid"])
    def test_a_hybrid_has_its_combined_range(self, hass: HomeAssistant) -> None:
        assert state(hass, "sensor", "total_range") == "640.0"

    @pytest.mark.parametrize("body", ["2 Door Convertible"])
    def test_a_soft_top_has_its_roof(self, hass: HomeAssistant) -> None:
        assert state(hass, "binary_sensor", "convertible_roof") == "off"


@pytest.mark.usefixtures("car")
@pytest.mark.parametrize("snapshot", [ELECTRIC])
class TestAnElectricCar:
    @pytest.mark.parametrize(
        ("key", "expected"),
        [
            ("ev_time_to_bulk", "45.0"),
            ("ev_energy_last_charge", "12.0"),
            ("ev_charge_limit", "90.0"),
            ("ev_charge_limit_one_off", "100.0"),
            ("ev_charge_limit_one_off_mode", "Inactive"),
            ("ev_charge_limit_permanent_mode", "Active"),
            ("ev_charging_mode", "Timed charging not active"),
            ("ev_charging_rate", "40.0"),
            ("ev_charging_rate_percent", "9.5"),
            ("ev_battery_actual", "78.0"),
            # 120 Wh/km is 12 kWh/100 km.
            ("ev_consumption_band_1", "12.0"),
            ("ev_consumption_band_7", "24.0"),
            ("ev_consumption_ascent", "300.0"),
            ("ev_consumption_descent", "120.0"),
            # 0.1 Wh every second is 360 W.
            ("ev_consumption_standing", "360.0"),
            ("ev_usable_energy", "84.5"),
            ("ev_usable_energy_regenerative", "2.5"),
            ("ev_usable_energy_revised", "83.0"),
        ],
    )
    def test_a_sensor(self, hass: HomeAssistant, key: str, expected: str) -> None:
        assert state(hass, "sensor", key) == expected

    @pytest.mark.parametrize(
        "key", ["ev_charging_flag", "ev_cable_connected", "ev_battery_conditioning"]
    )
    def test_a_binary_sensor(self, hass: HomeAssistant, key: str) -> None:
        assert state(hass, "binary_sensor", key) == "on"

    def test_a_fuel_reading_is_not_made_for_it(self, hass: HomeAssistant) -> None:
        assert state(hass, "sensor", "fuel_volume") is None

    # A Defender's fuel type came back null; a car that reports a battery and
    # no fuel level is still known to have nothing to burn.
    @pytest.mark.parametrize("fuel", ["electric", None])
    def test_a_fuel_fired_heater_is_not_made_for_it(self, hass: HomeAssistant) -> None:
        assert state(hass, "sensor", "heater_time_remaining") is None
        assert state(hass, "binary_sensor", "heater_enabled") is None
        assert state(hass, "binary_sensor", "oil_level_warning") is None

    def test_the_placeholder_departure_is_no_timer(self, hass: HomeAssistant) -> None:
        # It read "26 years ago" on an I-Pace.
        assert state(hass, "sensor", "departure_time") == STATE_UNKNOWN


def ev_endpoint(charging: bool, plugged: bool, **extra: Any) -> dict[str, Any]:
    """The EV endpoint's answer, in the shape JLR's API spec gives it."""
    return {
        "timestamp": "2026-11-07T09:00:00Z",
        "Vehicle": {
            "Powertrain": {
                "TractionBattery": {
                    "StateOfCharge": {"Current": 64},
                    "Range": 40,
                    "Charging": {
                        "IsCharging": charging,
                        "IsPlugConnected": plugged,
                        "ChargeLimit": 80,
                        **extra,
                    },
                }
            }
        },
    }


ARMED_AND_LOCKED: dict[str, Any] = {
    "VehicleIdentification": {"VIN": KEPT},
    "TraveledDistance": 12345000,
    "Body": {
        "Door": {"Lock": {"Status": "TRUE"}},
        "Security": {"Alarm": {"Mode": "ALARM_ARMED"}},
    },
    "Cabin": {"Door": {"Row1": {"DriverSide": {"IsLocked": "LOCKED"}}}},
}


@pytest.mark.usefixtures("car")
@pytest.mark.parametrize("snapshot", [ARMED_AND_LOCKED])
class TestAnUnlockAheadOfItsDisarm:
    """#65 review: each reading is kept as it last came, from its own report.

    An unlock streamed before the disarm read locked, on the strength of an
    alarm reading older than it.
    """

    async def test_the_newer_unlock_stands(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        assert state(hass, "binary_sensor", "doors_locked") == "off"
        link = entry.runtime_data.datahub
        assert link is not None
        for name, value in (
            ("Vehicle.Body.Door.Lock.Status", "FALSE"),
            ("Vehicle.Cabin.Door.Row1.DriverSide.IsLocked", "UNLOCKED"),
        ):
            message = {
                "name": name,
                "value": value,
                "timestamp": "2026-11-07T09:05:00Z",
            }
            link._on_message(
                f"account/acct-1/vehicles/{KEPT}/status", json.dumps(message).encode()
            )
        await hass.async_block_till_done()
        assert state(hass, "binary_sensor", "doors_locked") == "on"
        assert state(hass, "binary_sensor", "door_front_left_lock") == "on"

    async def test_a_read_in_progress_does_not_lend_its_times(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        # A REST answer moves the link's readings on before it waits for the
        # EV endpoint. An entity refreshed in that wait paired the held armed
        # alarm with its pending disarm's newer time, and read locked.
        link = entry.runtime_data.datahub
        assert link is not None
        message = {
            "name": "Vehicle.Body.Door.Lock.Status",
            "value": "FALSE",
            "timestamp": "2026-11-07T09:05:00Z",
        }
        link._on_message(
            f"account/acct-1/vehicles/{KEPT}/status", json.dumps(message).encode()
        )
        await hass.async_block_till_done()
        assert state(hass, "binary_sensor", "doors_locked") == "on"

        link._merge(
            KEPT,
            {
                "timestamp": "2026-11-07T09:10:00Z",
                "Vehicle": {"Body": {"Security": {"Alarm": {"Mode": "ALARM_OFF"}}}},
            },
        )
        entry.runtime_data.async_update_listeners()
        await hass.async_block_till_done()
        assert state(hass, "binary_sensor", "doors_locked") == "on"

    async def test_a_signal_under_either_spelling_is_one_signal(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        # Held apart, the older armed reading under the short name won the
        # value while the newer disarm's time stood for it.
        link = entry.runtime_data.datahub
        assert link is not None
        for name, value, when in (
            ("Vehicle.Body.Security.Alarm.Mode", "ALARM_OFF", "09:10"),
            ("Body.Security.Alarm.Mode", "ALARM_ARMED", "09:05"),
            ("Vehicle.Body.Door.Lock.Status", "FALSE", "09:06"),
        ):
            message = {
                "name": name,
                "value": value,
                "timestamp": f"2026-11-07T{when}:00Z",
            }
            link._on_message(
                f"account/acct-1/vehicles/{KEPT}/status", json.dumps(message).encode()
            )
        await hass.async_block_till_done()
        assert state(hass, "binary_sensor", "alarm") == "off"
        assert state(hass, "binary_sensor", "doors_locked") == "on"

    async def test_one_report_saying_both_reads_locked(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        # What the I-Pace in #65 sent as it went to sleep.
        link = entry.runtime_data.datahub
        assert link is not None
        for name, value in (
            ("Vehicle.Body.Security.Alarm.Mode", "ALARM_ARMED"),
            ("Vehicle.Body.Door.Lock.Status", "FALSE"),
        ):
            message = {
                "name": name,
                "value": value,
                "timestamp": "2026-11-07T09:05:00Z",
            }
            link._on_message(
                f"account/acct-1/vehicles/{KEPT}/status", json.dumps(message).encode()
            )
        await hass.async_block_till_done()
        assert state(hass, "binary_sensor", "doors_locked") == "off"


def send_statuses(link: Any, clock: str, *messages: tuple[str | None, ...]) -> None:
    """Charging statuses of one report, each tuple in a message of its own."""
    for words in messages:
        message = [
            {
                "dataType": "string",
                "vssIdentifier": datahub_link._CHARGING_STATUS,
                "signalTimestamp": f"2026-11-07T{clock}Z",
                "signalValue": word,
            }
            for word in words
        ]
        link._on_message(
            f"account/acct-1/vehicles/{KEPT}/ev", json.dumps(message).encode()
        )


def published(hass: HomeAssistant) -> list[str]:
    """Every state the three entities go on to publish, as it happens."""
    seen: list[str] = []
    entities = {
        state_id(hass, platform, key): key
        for platform, key in (
            ("sensor", "ev_charging_status"),
            ("binary_sensor", "ev_plugged_in"),
            ("sensor", "evcc_status"),
        )
    }

    @callback
    def changed(event: Any) -> None:
        if key := entities.get(event.data["entity_id"]):
            seen.append(f"{key}={event.data['new_state'].state}")

    hass.bus.async_listen(EVENT_STATE_CHANGED, changed)
    return seen


async def wait_over(hass: HomeAssistant) -> None:
    async_fire_time_changed(
        hass,
        dt_util.utcnow() + timedelta(seconds=datahub_link.OTHER_STATUS_SECONDS + 1),
    )
    await hass.async_block_till_done()


def charging_status_only(status: str) -> dict[str, Any]:
    """An I-Pace's battery with its charging status and nothing on the plug."""
    return {
        "VehicleIdentification": {"VIN": KEPT},
        "TraveledDistance": 12345000,
        "Powertrain": {
            "TractionBattery": {
                "StateOfCharge": {"Displayed": 51},
                "Charging": {"Status": status, "ChargeRate": 0},
            }
        },
    }


@pytest.mark.usefixtures("car")
@pytest.mark.parametrize("fuel", ["electric"])
@pytest.mark.parametrize(
    "ev_answer",
    [
        {
            "timestamp": "2026-11-07T09:00:00Z",
            "Vehicle": {"Powertrain": {"TractionBattery": {"Range": 174}}},
        }
    ],
)
class TestACarThatSaysNothingOfThePlug:
    """#61: an I-Pace with no Plugged in and no EVCC status to switch on.

    Neither endpoint said whether it was plugged in, only its charging status,
    and both entities are made only for a car that says.
    """

    @pytest.mark.parametrize(
        ("snapshot", "plugged", "letter"),
        [
            (charging_status_only("INITIALIZATION"), "on", "B"),
            (charging_status_only("CHARGING"), "on", "C"),
            (charging_status_only("NOTCONNECTED"), "off", "A"),
        ],
    )
    def test_the_charging_status_says(
        self, hass: HomeAssistant, plugged: str, letter: str
    ) -> None:
        assert state(hass, "binary_sensor", "ev_plugged_in") == plugged
        assert state(hass, "sensor", "evcc_status") == letter

    @pytest.mark.parametrize("snapshot", [charging_status_only("CHARGING")])
    async def test_two_statuses_in_one_report_never_show_it_unplugged(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        # #92: not connected from each report until the next EV read. Every order
        # of up to four, each in a message of its own, over a charge: what is
        # shown on the way counts, as an automation acts on it.
        link = entry.runtime_data.datahub
        assert link is not None
        seen = published(hass)
        minute = 0
        words = ("CHARGING", "NOTCONNECTED", "UNKNOWN", None)
        for count in (1, 2, 3, 4):
            for sent in product(words, repeat=count):
                minute += 2
                clock = f"{10 + minute // 60:02}:{minute % 60:02}"
                send_statuses(link, f"{clock}:00", ("CHARGING",))
                await hass.async_block_till_done()
                assert state(hass, "sensor", "ev_charging_status") == "charging"
                seen.clear()
                for word in sent:
                    send_statuses(link, f"{clock}:30", (word,))
                    await hass.async_block_till_done()
                # Nothing until it is known whether another is coming.
                assert seen == [], sent
                await wait_over(hass)
                if "CHARGING" in sent:
                    assert seen == [], sent
                elif "NOTCONNECTED" in sent:
                    assert sorted(seen) == [
                        "ev_charging_status=not_connected",
                        "ev_plugged_in=off",
                        "evcc_status=A",
                    ], sent
                else:
                    assert "ev_plugged_in=off" not in seen, sent
                assert link._status_waits == {}

    @pytest.mark.parametrize("snapshot", [charging_status_only("CHARGING")])
    @pytest.mark.parametrize(
        ("sent", "status"),
        [
            (("CHARGING", "NOTCONNECTED"), "charging"),
            (("NOTCONNECTED", "CHARGING"), "charging"),
            (("FULLYCHARGED", "NOTCONNECTED"), "fully_charged"),
            (("NOTCONNECTED", "FULLYCHARGED"), "fully_charged"),
            # Two that both know: the last given, as for any reading.
            (("CHARGING", "PAUSED"), "paused"),
        ],
    )
    async def test_two_statuses_in_one_message(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        sent: tuple[str, ...],
        status: str,
    ) -> None:
        link = entry.runtime_data.datahub
        assert link is not None
        seen = published(hass)
        for clock in ("10:00:00", "10:05:00"):
            send_statuses(link, clock, sent)
            await hass.async_block_till_done()
            assert state(hass, "sensor", "ev_charging_status") == status
            assert link._status_waits == {}
        assert "ev_plugged_in=off" not in seen

    @pytest.mark.parametrize("snapshot", [charging_status_only("CHARGING")])
    async def test_unplugging_shows_once_with_no_more_to_come(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        link = entry.runtime_data.datahub
        assert link is not None
        seen = published(hass)
        unplugged = [
            "ev_charging_status=not_connected",
            "ev_plugged_in=off",
            "evcc_status=A",
        ]
        # Both of the report's say so, then ten seconds.
        send_statuses(link, "10:05:00", ("NOTCONNECTED", "NOTCONNECTED"))
        await hass.async_block_till_done()
        assert seen == []
        # A late one from before it changes nothing, nor leaves a wait behind.
        send_statuses(link, "10:04:00", ("NOTCONNECTED",))
        await wait_over(hass)
        assert sorted(seen) == unplugged
        held = link.signals[KEPT][datahub_link._CHARGING_STATUS]
        assert held["time"].minute == 5
        # And it is not waited for twice.
        seen.clear()
        send_statuses(link, "10:05:00", ("NOTCONNECTED",))
        send_statuses(link, "10:10:00", ("NOTCONNECTED",))
        await wait_over(hass)
        assert seen == []
        # Two reports in a row that say so are one unplugging.
        send_statuses(link, "10:15:00", ("CHARGING",))
        await hass.async_block_till_done()
        seen.clear()
        send_statuses(link, "10:20:00", ("NOTCONNECTED",))
        send_statuses(link, "10:20:05", ("NOTCONNECTED",))
        await hass.async_block_till_done()
        assert seen == []
        await wait_over(hass)
        assert sorted(seen) == unplugged

    @pytest.mark.parametrize("snapshot", [charging_status_only("CHARGING")])
    @pytest.mark.parametrize("before", ["CHARGING", "NOTCONNECTED", "UNKNOWN", None])
    async def test_the_order_of_a_reports_statuses_decides_nothing(
        self, hass: HomeAssistant, entry: MockConfigEntry, before: str | None
    ) -> None:
        # From unknown, an unplugging was lost where another unknown came first
        # and shown where it came second.
        link = entry.runtime_data.datahub
        assert link is not None
        seen = published(hass)
        reads = {
            "CHARGING": ("charging", "on"),
            "NOTCONNECTED": ("not_connected", "off"),
        }
        words = ("CHARGING", "NOTCONNECTED", "UNKNOWN", None)
        minute = 0
        for count in (1, 2, 3):
            for sent in product(words, repeat=count):
                minute += 2
                clock = f"{10 + minute // 60:02}:{minute % 60:02}"
                send_statuses(link, f"{clock}:00", (before,))
                await wait_over(hass)
                nothing = (STATE_UNKNOWN, STATE_UNKNOWN)
                assert self._read(hass) == reads.get(before, nothing)
                seen.clear()
                for word in sent:
                    send_statuses(link, f"{clock}:30", (word,))
                    await hass.async_block_till_done()
                await wait_over(hass)
                best = next((word for word in words[:2] if word in sent), None)
                assert self._read(hass) == reads.get(best, nothing), sent
                # And never unplugged on the way to anything else.
                if best != "NOTCONNECTED":
                    assert "ev_plugged_in=off" not in seen, sent
                assert link._status_waits == {}

    @staticmethod
    def _read(hass: HomeAssistant) -> tuple[str | None, str | None]:
        return (
            state(hass, "sensor", "ev_charging_status"),
            state(hass, "binary_sensor", "ev_plugged_in"),
        )

    @pytest.mark.parametrize("snapshot", [charging_status_only("CHARGING")])
    async def test_reports_delivered_across_each_other_wait_each_for_their_own(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        # A newer report's not connected was taken to end the older one's wait,
        # and showed it: JLR had only delivered the two across each other.
        link = entry.runtime_data.datahub
        assert link is not None
        seen = published(hass)
        both, off = ("CHARGING", "NOTCONNECTED"), ("NOTCONNECTED", "NOTCONNECTED")
        minute = 0
        for older, newer in product((both, off), repeat=2):
            messages = [*((0, w) for w in older), *((1, w) for w in newer)]
            for order in sorted(set(permutations(messages))):
                minute += 3
                clock = [
                    f"{10 + m // 60:02}:{m % 60:02}:00" for m in (minute, minute + 1)
                ]
                base = f"{10 + (minute - 1) // 60:02}:{(minute - 1) % 60:02}:00"
                send_statuses(link, base, ("CHARGING",))
                await hass.async_block_till_done()
                assert state(hass, "sensor", "ev_charging_status") == "charging"
                seen.clear()
                for report, word in order:
                    send_statuses(link, clock[report], (word,))
                    await hass.async_block_till_done()
                assert seen == [], order
                await wait_over(hass)
                # What the newer of the two says, and only where it does.
                assert seen.count("ev_plugged_in=off") == (newer is off), order
                assert seen.count("ev_plugged_in=on") == 0, order
                assert link._status_waits == {}

    @pytest.mark.parametrize("snapshot", [charging_status_only("CHARGING")])
    @pytest.mark.parametrize(
        ("read", "plugged"), [("09:55:00", "off"), ("10:00:00", "on")]
    )
    async def test_a_read_of_the_report_settles_it(
        self, hass: HomeAssistant, entry: MockConfigEntry, read: str, plugged: str
    ) -> None:
        link = entry.runtime_data.datahub
        assert link is not None
        send_statuses(link, "10:00:00", ("NOTCONNECTED",))
        link._merge(
            KEPT,
            {
                "timestamp": f"2026-11-07T{read}Z",
                "Vehicle": {
                    "Powertrain": {
                        "TractionBattery": {"Charging": {"Status": "CHARGING"}}
                    }
                },
            },
            battery=True,
        )
        await wait_over(hass)
        assert state(hass, "binary_sensor", "ev_plugged_in") == plugged

    @pytest.mark.parametrize("snapshot", [charging_status_only("CHARGING")])
    async def test_a_wait_ends_with_the_link(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        link = entry.runtime_data.datahub
        assert link is not None
        send_statuses(link, "10:00:00", ("NOTCONNECTED",))
        assert link._status_waits
        # The test harness fails a timer left behind.
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert link._status_waits == {}

    @pytest.mark.parametrize("snapshot", [charging_status_only("FAULT")])
    async def test_a_fault_first_reads_unknown_then_the_plug(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        # Made on the method alone, a fault at the first read built neither,
        # and nothing built them when charging followed.
        assert state(hass, "binary_sensor", "ev_plugged_in") == STATE_UNKNOWN
        assert state(hass, "sensor", "evcc_status") == STATE_UNKNOWN

        link = entry.runtime_data.datahub
        assert link is not None
        message = {
            "name": "Vehicle.Powertrain.TractionBattery.Charging.Status",
            "value": "CHARGING",
            "timestamp": "2026-11-07T10:00:00Z",
        }
        link._on_message(
            f"account/acct-1/vehicles/{KEPT}/status", json.dumps(message).encode()
        )
        await hass.async_block_till_done()
        assert state(hass, "binary_sensor", "ev_plugged_in") == "on"
        assert state(hass, "sensor", "evcc_status") == "C"

    @pytest.mark.parametrize("snapshot", [charging_status_only("FAULT")])
    async def test_a_reload_in_a_fault_keeps_them(
        self, hass: HomeAssistant, entry: MockConfigEntry
    ) -> None:
        # A reload during a fault deleted both, with the names given them.
        registry = er.async_get(hass)
        ids = {
            platform: registry.async_get_entity_id(platform, DOMAIN, f"{KEPT}_{key}")
            for platform, key in (
                ("binary_sensor", "ev_plugged_in"),
                ("sensor", "evcc_status"),
            )
        }
        for entity_id in ids.values():
            assert entity_id is not None
            registry.async_update_entity(entity_id, name="Wallbox")

        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        for entity_id in ids.values():
            kept = registry.async_get(entity_id)
            assert kept is not None
            assert kept.name == "Wallbox"


@pytest.mark.usefixtures("car")
@pytest.mark.parametrize("fuel", ["petrol plug-in hybrid"])
@pytest.mark.parametrize(
    ("ev_answer", "shown"),
    [
        (ev_endpoint(True, True), "charging"),
        (ev_endpoint(False, True), "not_charging"),
    ],
)
async def test_a_status_worked_out_from_the_flags_is_not_lost_for_a_moment(
    hass: HomeAssistant, entry: MockConfigEntry, shown: str
) -> None:
    """A car that has sent no status, until the stream's first two.

    The wait was for a status of the car's own on show. With none, the first not
    connected was shown until the second came.
    """
    link = entry.runtime_data.datahub
    assert link is not None
    assert datahub_link._CHARGING_STATUS not in link.signals[KEPT]
    assert state(hass, "sensor", "ev_charging_status") == shown
    seen = published(hass)
    send_statuses(link, "10:00:00", ("NOTCONNECTED",))
    await hass.async_block_till_done()
    assert seen == []
    send_statuses(link, "10:00:00", ("CHARGING",))
    await hass.async_block_till_done()
    assert "ev_plugged_in=off" not in seen
    assert state(hass, "sensor", "ev_charging_status") == "charging"
    # Alone it is an unplugging like any other.
    seen.clear()
    send_statuses(link, "10:05:00", ("NOTCONNECTED",))
    await hass.async_block_till_done()
    assert seen == []
    await wait_over(hass)
    assert state(hass, "binary_sensor", "ev_plugged_in") == "off"
    assert state(hass, "sensor", "evcc_status") == "A"


@pytest.mark.usefixtures("car")
@pytest.mark.parametrize("fuel", ["petrol plug-in hybrid"])
class TestAPlugInHybridOnTheEvEndpoint:
    """The battery from the EV endpoint, the status snapshot having none.

    What an owner on a Range Rover Sport plug-in hybrid reported: on the Data
    Hub the battery, charging status and time to full were gone, because the
    status snapshot carries none of them and nothing asked the EV endpoint.
    """

    @pytest.mark.parametrize("ev_answer", [ev_endpoint(True, True)])
    def test_charging(self, hass: HomeAssistant) -> None:
        assert state(hass, "sensor", "ev_battery") == "64.0"
        assert state(hass, "sensor", "ev_charging_status") == "charging"
        assert state(hass, "sensor", "ev_charge_limit") == "80.0"
        assert state(hass, "binary_sensor", "ev_charging") == "on"
        assert state(hass, "binary_sensor", "ev_plugged_in") == "on"
        assert state(hass, "sensor", "evcc_status") == "C"

    @pytest.mark.parametrize("ev_answer", [ev_endpoint(False, True)])
    def test_plugged_in_and_not_charging(self, hass: HomeAssistant) -> None:
        assert state(hass, "sensor", "ev_charging_status") == "not_charging"
        assert state(hass, "binary_sensor", "ev_charging") == "off"
        assert state(hass, "binary_sensor", "ev_plugged_in") == "on"
        assert state(hass, "sensor", "evcc_status") == "B"

    @pytest.mark.parametrize("ev_answer", [ev_endpoint(False, False)])
    def test_unplugged(self, hass: HomeAssistant) -> None:
        assert state(hass, "sensor", "ev_charging_status") == "not_connected"
        assert state(hass, "binary_sensor", "ev_plugged_in") == "off"
        assert state(hass, "sensor", "evcc_status") == "A"

    @pytest.mark.parametrize(
        "ev_answer",
        [ev_endpoint(False, False, ChargeRate=0, StateOfChargeRate=-1)],
    )
    def test_a_negative_rate_is_no_rate(self, hass: HomeAssistant) -> None:
        # What a Range Rover Sport plug-in hybrid sent sitting full and not
        # charging: -1 %/h, which read as the battery draining by the hour.
        assert state(hass, "sensor", "ev_charging_rate_percent") == STATE_UNKNOWN
        # A real zero stays a zero.
        assert state(hass, "sensor", "ev_charging_rate") == "0.0"
