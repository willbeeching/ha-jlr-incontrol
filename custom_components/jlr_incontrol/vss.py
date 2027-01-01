"""The Data Hub's signal names, translated to the status keys the entities read.

The Data Hub and the telemetry socket are the same data under two naming
schemes. Laid side by side for two cars in November 2026, every value matched
exactly — the same strings, the same raw numbers, the same units — so this is a
renaming, not a conversion. Every sensor, binary sensor and freshness rule
written against the socket's keys keeps working unchanged, and so do the
entity ids and their history.

Three things are derived rather than renamed: the odometer in miles (the Data
Hub sends metres only), the boot's lock word (the Data Hub's REST answer says
TRUE/FALSE where the socket also sent LOCKED/UNLOCKED, and its stream says
LOCKED/UNLOCKED), and LAST_UPDATED_TIME, which the
socket never reliably carried and the Data Hub stamps on every snapshot.

"DriverSide" in the Data Hub is the socket's LEFT, even on a right-hand-drive
car: a UK Range Rover reported its driver-side window open on the Data Hub and
WINDOW_FRONT_LEFT_STATUS open on the socket, at the same moment.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

METRES_PER_MILE = 1609.344
KM_PER_MILE = 1.609344

_BATTERY = "Vehicle.Powertrain.TractionBattery."
CHARGE_DISPLAYED = f"{_BATTERY}StateOfCharge.Displayed"
CHARGE_CURRENT = f"{_BATTERY}StateOfCharge.Current"
_CHARGING_STATUS = f"{_BATTERY}Charging.Status"
_CHARGING_METHOD = f"{_BATTERY}Charging.Method"
_IS_CHARGING = f"{_BATTERY}Charging.IsCharging"
# One flag under two names, the stream's and the EV endpoint's.
_PLUG_NAMES = (
    f"{_BATTERY}Charging.ChargingPort.AnyPosition.IsChargingCableConnected",
    f"{_BATTERY}Charging.IsPlugConnected",
)
# The displayed and true charge differ by a few points on a healthy car, so
# the true charge replaces the displayed one only once it has moved more than
# this from the value that went with it: swapping on every read would make
# the battery level flap.
_CHARGE_STEP = 2.0

_DOORS = (
    ("Row1.DriverSide", "FRONT_LEFT"),
    ("Row1.PassengerSide", "FRONT_RIGHT"),
    ("Row2.DriverSide", "REAR_LEFT"),
    ("Row2.PassengerSide", "REAR_RIGHT"),
)
# Seats with a powered fold, as the Data Hub names them -> where they sit.
# DriverSide is LEFT here as it is for the doors.
_SEATS = (
    ("Row1.PassengerSide.Backrest", "FRONT_RIGHT"),
    ("Row2.DriverSide.Backrest", "REAR_LEFT"),
    ("Row2.PassengerSide.Backrest", "REAR_RIGHT"),
    ("Row2.Middle.Armrest", "REAR_ARMREST"),
    ("Row2.Middle.SkiHatch", "SKI_HATCH"),
    ("Row3.DriverSide.Backrest", "THIRD_ROW_LEFT"),
    ("Row3.PassengerSide.Backrest", "THIRD_ROW_RIGHT"),
)
_WHEELS = (
    ("Row1.Wheel.Left", "FRONT_LEFT"),
    ("Row1.Wheel.Right", "FRONT_RIGHT"),
    ("Row2.Wheel.Left", "REAR_LEFT"),
    ("Row2.Wheel.Right", "REAR_RIGHT"),
)

# Data Hub signal (without the leading "Vehicle.") -> socket status key.
RENAMES: dict[str, str] = {
    # Openings and locks
    "Body.Door.Lock.Status": "DOOR_IS_ALL_DOORS_LOCKED",
    "Body.Trunk.Rear.IsLocked": "DOOR_IS_BOOT_LOCKED",
    "Body.Trunk.Rear.IsOpen": "DOOR_BOOT_POSITION",
    "Body.Hood.IsLocked": "DOOR_ENGINE_HOOD_LOCK_STATUS",
    "Body.Hood.IsOpen": "DOOR_ENGINE_HOOD_POSITION",
    "Body.Roof.IsOpen": "IS_SUNROOF_OPEN",
    "Body.Convertible.IsOpen": "IS_CAB_OPEN",
    "Body.Lights.Beam.Low.IsOn": "IS_HEAD_LIGHTS_ON",
    **{
        f"Cabin.Door.{door}.IsLocked": f"DOOR_{key}_LOCK_STATUS" for door, key in _DOORS
    },
    **{f"Cabin.Door.{door}.IsOpen": f"DOOR_{key}_POSITION" for door, key in _DOORS},
    **{
        f"Cabin.Door.{door}.Window.Position": f"WINDOW_{key}_STATUS"
        for door, key in _DOORS
    },
    # Security
    "Body.Security.Alarm.Mode": "THEFT_ALARM_STATUS",
    "Body.Security.IsEngineBlocked": "ENGINE_BLOCK",
    "Body.Security.IsPanicAlarmTriggered": "IS_PANIC_ALARM_TRIGGERED",
    "Body.Crash.Airbag.IsFired": "SRS_STATUS",
    "Body.Crash.Front.IsImpactDetected": "FRONT_IMPACT_DETECTED",
    "Connectivity.PrivacyMode": "PRIVACY_SWITCH",
    # Tyres
    **{
        f"Chassis.Axle.{wheel}.Tire.Pressure": f"TYRE_PRESSURE_{key}"
        for wheel, key in _WHEELS
    },
    **{
        f"Chassis.Axle.{wheel}.Tire.IsPressureLow": f"TYRE_STATUS_{key}"
        for wheel, key in _WHEELS
    },
    # Fluids and warnings
    "Chassis.Brake.FluidLevel.IsLevelLow": "BRAKE_FLUID_WARN",
    "Body.Windshield.Front.WasherFluid.IsLevelLow": "WASHER_FLUID_WARN",
    "Powertrain.CombustionEngine.EngineCoolant.IsLevelLow": "ENG_COOLANT_LEVEL_WARN",
    "Powertrain.CombustionEngine.EngineCoolant.Temperature": "ENGINE_COOLANT_TEMP",
    "Powertrain.CombustionEngine.EngineOil.IsLevelLow": "EXT_OIL_LEVEL_WARN",
    "Powertrain.CombustionEngine.DieselExhaustFluid.IsLevelLow": (
        "EXT_EXHAUST_FLUID_WARN"
    ),
    "Powertrain.CombustionEngine.DieselExhaustFluid.Level": (
        "EXT_EXHAUST_FLUID_VOLUME_REFILL_LITRESX10"
    ),
    "Powertrain.CombustionEngine.Diesel.ExhaustFluid.Service.DistanceToService": (
        "EXT_EXHAUST_FLUID_DISTANCE_TO_SERVICE_KM"
    ),
    "Powertrain.CombustionEngine.Diesel.ParticulateFilter.IsLevelLow": (
        "EXT_PARTICULATE_FILTER_WARN"
    ),
    # Fuel, distance, service
    "Powertrain.FuelSystem.RelativeLevel": "FUEL_LEVEL_PERC",
    "Powertrain.FuelSystem.AbsoluteLevel": "FUEL_LEVEL_LITRES",
    "Powertrain.FuelSystem.Range": "DISTANCE_TO_EMPTY_FUEL",
    "Powertrain.Range": "DISTANCE_TO_EMPTY_TOTAL",
    "Service.DistanceToService": "EXT_KILOMETERS_TO_SERVICE",
    "System.DriveCycle.Status": "VEHICLE_STATE_TYPE",
    "System.Lifecycle.Mode": "VEHICLE_LIFECYCLE_MODE",
    # 12 V battery
    "LowVoltageBattery.CurrentVoltage": "BATTERY_VOLTAGE",
    "LowVoltageBattery.StateOfCharge": "BATTERY_STATUS_12V_SOC",
    "LowVoltageBattery.IsBatteryLow": "BATTERY_STATUS",
    "LowVoltageBattery.StateOfChargeEstimate": "BATTERY_STATUS_12V_ESTIMATE",
    "LowVoltageBattery.StateOfHealth": "BATTERY_STATUS_12V_HEALTH",
    # Climate
    "Cabin.HVAC.AirConditioning.Status": "CLIMATE_STATUS_OPERATING_STATUS",
    "Cabin.HVAC.AirConditioning.TimeRemaining": "CLIMATE_STATUS_REMAINING_RUNTIME",
    "Cabin.HVAC.AirConditioning.VentingTime": "CLIMATE_STATUS_VENTING_TIME",
    "Cabin.HVAC.AirConditioning.FuelFiredHeater.TimeRemaining": (
        "CLIMATE_STATUS_FFH_REMAINING_RUNTIME"
    ),
    "Cabin.HVAC.Schedule.IsActive": "CLIMATE_STATUS_TIMER_ACTIVATION_STATUS",
    **{
        f"Cabin.HVAC.Schedule.{slot}.{part}": f"CLIMATE_STATUS_TIMER{n}_{part.upper()}"
        for slot, n in (("Primary", 1), ("Secondary", 2))
        for part in ("Day", "Hour", "Minute", "Month")
    },
    "Cabin.HVAC.Cleaning.IsCycleActive": "CAC_OPERATING_STATE",
    "Cabin.HVAC.Cleaning.CycleTimeRemaining": "CAC_CYCLE_TIME",
    "Cabin.HVAC.Cleaning.LastCycleStatus": "CAC_LAST_CYCLE_STATUS",
    # The rest are the Data Hub's alone: the socket had no key for them, so
    # these names are new, in its style.
    "Cabin.HVAC.IsAirConditioningActive": "AIR_CONDITIONING_ACTIVE",
    "Cabin.HVAC.AirConditioning.Mode": "CLIMATE_MODE",
    "Cabin.HVAC.AirConditioning.PrioritySetting": "CLIMATE_PRIORITY",
    "Cabin.HVAC.AirConditioning.FuelFiredHeater.Setting": "CLIMATE_FFH_SETTING",
    "Cabin.HVAC.Cleaning.CycleStartTime": "CAC_CYCLE_START_TIME",
    "Cabin.HVAC.Cleaning.LastCompletedCycle": "CAC_LAST_COMPLETED_CYCLE",
    "Cabin.HVAC.Cleaning.LastCycle.Error": "CAC_LAST_CYCLE_ERROR",
    # Departure timer
    **{
        f"Schedule.Departure.{part}": f"DEPARTURE_TIMER_{word}"
        for part, word in (
            ("IsSet", "IS_SET"),
            ("Year", "YEAR"),
            ("Month", "MONTH"),
            ("Day", "DAY"),
            ("Hour", "HOUR"),
            ("Minute", "MINUTE"),
        )
    },
    # Seats
    **{f"Cabin.Seat.{seat}.IsFolded": f"SEAT_{key}_FOLDED" for seat, key in _SEATS},
    **{
        f"Cabin.Seat.{seat}.IsMovementInhibited": f"SEAT_{key}_INHIBITED"
        for seat, key in _SEATS
    },
    # Electric. From JLR's catalog rather than a car: neither car this was
    # checked against is electric, so these are the one part not yet matched
    # value for value against the socket.
    "Powertrain.TractionBattery.StateOfCharge.Displayed": "EV_STATE_OF_CHARGE",
    "Powertrain.TractionBattery.Charging.Status": "EV_CHARGING_STATUS",
    "Powertrain.TractionBattery.Charging.Method": "EV_CHARGING_METHOD",
    "Powertrain.TractionBattery.Charging.IsCharging": "EV_IS_CHARGING",
    "Powertrain.TractionBattery.Charging.ChargingPort.AnyPosition."
    "IsChargingCableConnected": "EV_IS_PLUGGED_IN",
    # The same answer under the name the EV endpoint uses.
    "Powertrain.TractionBattery.Charging.IsPlugConnected": "EV_IS_PLUGGED_IN",
    "Powertrain.TractionBattery.Charging.Mode": "EV_CHARGING_MODE",
    "Powertrain.TractionBattery.Charging.TimeToComplete": (
        "EV_MINUTES_TO_FULLY_CHARGED"
    ),
    "Powertrain.TractionBattery.Charging.TimeToBulkCharged": (
        "EV_MINUTES_TO_BULK_CHARGED"
    ),
    "Powertrain.TractionBattery.Charging.ChargeNowSetting": "EV_CHARGE_NOW_SETTING",
    "Powertrain.TractionBattery.Charging.Session.Energy": (
        "EV_ENERGY_CONSUMED_LAST_CHARGE_KWH"
    ),
    "Powertrain.TractionBattery.BatteryConditioning.IsActive": (
        "EV_IS_PRECONDITIONING"
    ),
    "Powertrain.TractionBattery.StateOfCharge.Current": "EV_STATE_OF_CHARGE_ACTUAL",
    "Powertrain.TractionBattery.Charging.ChargeLimit": "EV_CHARGE_LIMIT",
    "Powertrain.TractionBattery.Charging.ChargeLimitSetting.OneOffValue": (
        "EV_CHARGE_LIMIT_ONE_OFF"
    ),
    "Powertrain.TractionBattery.Charging.ChargeLimitSetting.OneOffMode": (
        "EV_CHARGE_LIMIT_ONE_OFF_MODE"
    ),
    "Powertrain.TractionBattery.Charging.ChargeLimitSetting.PermanentMode": (
        "EV_CHARGE_LIMIT_PERMANENT_MODE"
    ),
    "Powertrain.TractionBattery.Charging.ChargeRate": "EV_CHARGING_RATE_KM_PER_HOUR",
    "Powertrain.TractionBattery.Charging.StateOfChargeRate": (
        "EV_CHARGING_RATE_SOC_PER_HOUR"
    ),
    "Powertrain.TractionBattery.Charging.ChargingModeChoice": (
        "EV_CHARGING_MODE_CHOICE"
    ),
    **{
        f"Powertrain.TractionBattery.RangeEstimation.Consumption.SpeedBracket.SB{n}": (
            f"EV_CONSUMPTION_SPEED_BAND_{n}"
        )
        for n in range(1, 8)
    },
    **{
        f"Powertrain.TractionBattery.RangeEstimation.{part}": key
        for part, key in (
            ("Consumption.Ascent", "EV_CONSUMPTION_ASCENT"),
            ("Consumption.Descent", "EV_CONSUMPTION_DESCENT"),
            ("Consumption.Stationary", "EV_CONSUMPTION_STATIONARY"),
            ("UsableEnergy.Initial", "EV_USABLE_ENERGY_INITIAL"),
            ("UsableEnergy.Regenerative", "EV_USABLE_ENERGY_REGENERATIVE"),
            ("UsableEnergy.Revised", "EV_USABLE_ENERGY_REVISED"),
        )
    },
}


def _text(value: Any) -> str:
    """A value as the socket would have sent it: always a string."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    return str(value)


def _number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


_NOT_CHARGING = (
    "NOTCONNECTED",
    "PAUSED",
    "FULLYCHARGED",
    "WAITINGTOCHARGE",
    "NOTCHARGING",
    "FAULT",
    # Plugged in, with the wallbox not yet giving power.
    "INITIALIZATION",
)
# The words for no reading at all. Any other word not known here is a status
# nobody has seen yet, and is passed on so that it gets reported.
_NO_READING = ("", "UNKNOWN", "NO MESSAGE")


def _says(name: str, value: Any) -> tuple[bool | None, bool | None]:
    """What one charging signal says: (plugged in, charging), None for neither."""
    word = _text(value).upper()
    if name == _CHARGING_STATUS:
        method = _METHOD_BY_CHARGING_STATUS.get(word)
        plugged = None if method is None else method == "WIRED"
        if word == "CHARGING":
            return plugged, True
        return plugged, False if word in _NOT_CHARGING else None
    if name == _CHARGING_METHOD:
        if word == "NOTCONNECTED":
            return False, False
        return (True if word in ("WIRED", "WIRELESS") else None), None
    if name == _IS_CHARGING:
        if word == "TRUE":
            return True, True
        return None, False if word == "FALSE" else None
    if word == "TRUE":
        return True, None
    return (False, False) if word == "FALSE" else (None, None)


def status_weight(value: Any) -> int:
    """How much a charging status says: 2 for a state, 1 for unplugged, 0 nothing.

    An I-Pace streams its charging status twice in every report, stamped the
    same millisecond. The last was kept, and read not connected all through a
    charge, until each EV read put charging back (#92). Of two for one time the
    one that says more is the one that knows.
    """
    # None as text is "NONE", a status nobody has heard of.
    word = "" if value is None else _text(value).upper()
    if word in _NO_READING:
        return 0
    return 1 if word == "NOTCONNECTED" else 2


def _disagree(first: bool | None, second: bool | None) -> bool:
    return first is not None and second is not None and first != second


def outranked_readings(held: Mapping[str, Mapping[str, Any]]) -> set[str]:
    """The held readings a newer one contradicts.

    ``held`` is name -> {"value", "time", ...}. REST's EV endpoint and the
    stream say the same things under different names, so keeping the newest
    per name is not enough: a streamed "CHARGING" status, which REST never
    sends, would hide every later REST "not charging" for good. A reading
    without a time is neither outranked nor outranks, two of the same time
    are both kept, and one that says nothing outranks nothing. A charging
    status that says nothing gives way to a newer flag that does: it is the
    one shown, so a streamed "UNKNOWN" would hide every read after it.
    """
    times: dict[str, Any] = {name: entry.get("time") for name, entry in held.items()}

    def newer(first: str, second: str) -> bool:
        a, b = times.get(first), times.get(second)
        return a is not None and b is not None and a > b

    said = _charging_said(held)
    outranked: set[str] = set()
    for name, (plugged, charging) in said.items():
        for other, (other_plugged, other_charging) in said.items():
            if newer(other, name) and (
                _disagree(plugged, other_plugged)
                or _disagree(charging, other_charging)
                or (
                    name in _PLUG_NAMES
                    and other in _PLUG_NAMES
                    and other_plugged is not None
                )
                # A FAULT says nothing about the plug, and must not outlive
                # the cable.
                or (
                    name == _CHARGING_STATUS
                    and other_plugged is False
                    and _text(held[name].get("value")).upper() != "NOTCONNECTED"
                )
                or (
                    name == _CHARGING_STATUS
                    and (plugged, charging) == (None, None)
                    and other_charging is not None
                )
            ):
                outranked.add(name)

    charge: Any = held.get(CHARGE_CURRENT, {}).get("value")
    shown = held.get(CHARGE_DISPLAYED)
    if (
        shown is not None
        and newer(CHARGE_CURRENT, CHARGE_DISPLAYED)
        and usable_battery(CHARGE_CURRENT, charge)
    ):
        # With no true charge known to go with it, the newer reading wins.
        beside: Any = shown.get("beside")
        if (
            not usable_battery(CHARGE_CURRENT, beside)
            or abs(float(charge) - float(beside)) > _CHARGE_STEP
        ):
            outranked.add(CHARGE_DISPLAYED)
    return outranked


def _charging_said(
    held: Mapping[str, Mapping[str, Any]],
) -> dict[str, tuple[bool | None, bool | None]]:
    names = (_CHARGING_STATUS, _CHARGING_METHOD, _IS_CHARGING, *_PLUG_NAMES)
    return {n: _says(n, e.get("value")) for n, e in held.items() if n in names}


def current_values(held: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The held signals' values, as the newest readings have it.

    A contradicted flag takes the newest answer given, rather than leaving its
    entity unknown; anything else contradicted is left out. So is a reading
    that says nothing where another can stand in for it: a displayed charge of
    -1 was shown over a valid true charge of 65.
    """
    outranked = outranked_readings(held)
    said = _charging_said(held)
    values = {name: entry.get("value") for name, entry in held.items()}

    def latest(which: int) -> bool | None:
        """The newest (plugged in, charging)[which] that any reading gave."""
        facts: list[tuple[Any, bool | None]] = [
            (held[name].get("time"), fact[which])
            for name, fact in said.items()
            if fact[which] is not None and held[name].get("time") is not None
        ]
        if not facts:
            return None
        last = max(when for when, _ in facts)
        return all(fact for when, fact in facts if when == last)

    # Of the plug's two names the older one, or one saying nothing beside one
    # that does, simply goes: both fill the same key, and order would decide.
    plugs = [name for name in _PLUG_NAMES if name in held]
    spoken = [name for name in plugs if said[name][0] is not None]
    for name in plugs:
        newer_name = any(
            other != name
            and held[other].get("time") is not None
            and held[name].get("time") is not None
            and held[other]["time"] > held[name]["time"]
            for other in spoken
        )
        if newer_name or (spoken and name not in spoken):
            del values[name]
    for name in outranked:
        if name not in values:
            continue
        if name in _PLUG_NAMES:
            values[name] = latest(0)
        elif name == _IS_CHARGING:
            values[name] = latest(1)
        else:
            del values[name]
    # The method and the status are rebuilt from the plug flag where they are
    # left out (_charging_in_socket_terms), so there has to be one. An I-Pace
    # reports nothing about its plug but the status (#61).
    if outranked & {_CHARGING_STATUS, _CHARGING_METHOD} and not any(
        name in values and said[name][0] is not None for name in _PLUG_NAMES
    ):
        plugged = latest(0)
        if plugged is not None:
            values[_PLUG_NAMES[1]] = plugged

    for name in (CHARGE_CURRENT, CHARGE_DISPLAYED):
        value = values.get(name)
        if value is None or usable_battery(name, value):
            continue
        # Said to be unknown rather than left out when nothing stands in: a
        # car with no charge at all reads as one with no battery, and is not
        # given its battery entities when first set up.
        values[name] = "UNKNOWN"
        if name == CHARGE_DISPLAYED and usable_battery(
            CHARGE_CURRENT, values.get(CHARGE_CURRENT)
        ):
            del values[name]
    if _text(values.get(_CHARGING_STATUS)).upper() in _NO_READING:
        flags = [_text(values.get(n)).upper() for n in (_IS_CHARGING, *_PLUG_NAMES)]
        charging, plugs_say = flags[0], flags[1:]
        # Only where _charging_in_socket_terms has enough to say instead.
        if (
            charging == "TRUE"
            or "FALSE" in plugs_say
            or (charging == "FALSE" and "TRUE" in plugs_say)
        ):
            del values[_CHARGING_STATUS]
    return values


# The boot's lock as each source says it. Only REST's were known at first, and a
# Range Rover Sport's boot lock read unknown from each streamed lock or unlock
# until the next read. Any other word stays out: a guess is wrong one way or
# the other.
_BOOT_LOCK_WORDS = {
    "TRUE": "LOCKED",
    "FALSE": "UNLOCKED",
    "LOCKED": "LOCKED",
    "UNLOCKED": "UNLOCKED",
}


def to_status(signals: Mapping[str, Any], reported: str | None) -> dict[str, str]:
    """Socket-shaped status from Data Hub signals.

    ``signals`` maps full signal names ("Vehicle.…") to values. Signals with
    no socket equivalent are left out rather than invented a key, and a value
    of None is left out too: the socket omitted what a car did not report, and
    the entities treat a missing key as "this car does not have it".
    """
    status: dict[str, str] = {}
    for name, value in signals.items():
        if value is None:
            continue
        key = RENAMES.get(name.removeprefix("Vehicle."))
        if key is not None:
            status[key] = _text(value)

    metres = _number(signals.get("Vehicle.TraveledDistance"))
    if metres is not None:
        # The socket carried metres under both names, and whole miles
        # truncated: 12,345,000 m is 7,670.86 miles, and arrived as 7670.
        status["ODOMETER"] = status["ODOMETER_METER"] = str(int(metres))
        status["ODOMETER_MILES"] = str(int(metres // METRES_PER_MILE))

    boot = _BOOT_LOCK_WORDS.get(status.get("DOOR_IS_BOOT_LOCKED", "").upper())
    if boot is not None:
        status["DOOR_BOOT_LOCK_STATUS"] = boot

    range_km = _number(signals.get("Vehicle.Powertrain.TractionBattery.Range"))
    if range_km is not None:
        status["EV_RANGE_ON_BATTERY_KM"] = str(int(range_km))
        status["EV_RANGE_ON_BATTERY_MILES"] = str(round(range_km / KM_PER_MILE))

    # The stream sends its booleans as text, in either case.
    for flag in ("EV_IS_CHARGING", "EV_IS_PLUGGED_IN"):
        if flag in status:
            status[flag] = status[flag].upper()
    _charging_in_socket_terms(status)

    if reported:
        status["LAST_UPDATED_TIME"] = reported
    return status


# The plug, where a car's charging status is all it says about it. Each of
# these can only be said of a car on a cable, or of one off it; FAULT and
# UNKNOWN say neither, and are left out. INITIALIZATION is a car plugged in
# with the wallbox not yet giving power, as an I-Pace showed live (#1).
_METHOD_BY_CHARGING_STATUS = {
    "NOTCONNECTED": "NOTCONNECTED",
    **dict.fromkeys(
        (
            "CHARGING",
            "BULKCHARGED",
            "FULLYCHARGED",
            "PAUSED",
            "WAITINGTOCHARGE",
            "INITIALIZATION",
            "NOTCHARGING",
        ),
        "WIRED",
    ),
}


def _charging_in_socket_terms(status: dict[str, str]) -> None:
    """Fill the socket's charging keys from the EV endpoint, where it lacks them.

    The EV endpoint has no charging status, no displayed charge and no
    charging method; it has the true charge, a plugged-in flag, a charging
    flag and a mode. The entities, and the check that decides whether a car
    has a charge port at all, read the socket's three keys. So where the car
    did not send them, they are put into the socket's words from what it did
    send — each only from a value that says the same thing, never a guess:

    - the charge shown is the true charge when no displayed one comes;
    - plugged in is WIRED and unplugged NOTCONNECTED, as the socket said,
      and with no plugged-in flag either, the charging status says which
      where it can only mean one;
    - charging is CHARGING, a fault is FAULT, unplugged is NOTCONNECTED, and
      plugged in without charging is NOTCHARGING, its own word, because the
      socket's nearer ones (paused, waiting, fully charged) each say why and
      the EV endpoint does not.
    """
    if "EV_STATE_OF_CHARGE" not in status and "EV_STATE_OF_CHARGE_ACTUAL" in status:
        status["EV_STATE_OF_CHARGE"] = status["EV_STATE_OF_CHARGE_ACTUAL"]
    plugged = status.get("EV_IS_PLUGGED_IN")
    if "EV_CHARGING_METHOD" not in status and plugged in ("TRUE", "FALSE"):
        status["EV_CHARGING_METHOD"] = "WIRED" if plugged == "TRUE" else "NOTCONNECTED"
    if "EV_CHARGING_STATUS" not in status:
        charging = status.get("EV_IS_CHARGING")
        if status.get("EV_CHARGING_MODE", "").upper() == "FAULT":
            status["EV_CHARGING_STATUS"] = "FAULT"
        elif charging == "TRUE":
            status["EV_CHARGING_STATUS"] = "CHARGING"
        elif plugged == "FALSE":
            status["EV_CHARGING_STATUS"] = "NOTCONNECTED"
        elif plugged == "TRUE" and charging == "FALSE":
            status["EV_CHARGING_STATUS"] = "NOTCHARGING"
    if "EV_CHARGING_METHOD" not in status:
        # An I-Pace sent its charging status and nothing else about the plug,
        # no method and no plugged-in flag from either endpoint, so it had no
        # Plugged in and no EVCC status (#61). The status says it alone.
        method = _METHOD_BY_CHARGING_STATUS.get(
            status.get("EV_CHARGING_STATUS", "").upper()
        )
        if method is not None:
            status["EV_CHARGING_METHOD"] = method


# Status keys worked out from a signal, beyond the one it is renamed to.
_ALSO_FILLS = {
    "Vehicle.TraveledDistance": ("ODOMETER", "ODOMETER_METER", "ODOMETER_MILES"),
    "Vehicle.Body.Trunk.Rear.IsLocked": ("DOOR_BOOT_LOCK_STATUS",),
    f"{_BATTERY}Range": ("EV_RANGE_ON_BATTERY_KM", "EV_RANGE_ON_BATTERY_MILES"),
    CHARGE_CURRENT: ("EV_STATE_OF_CHARGE",),
    **dict.fromkeys(
        (_CHARGING_STATUS, _IS_CHARGING, *_PLUG_NAMES),
        ("EV_CHARGING_STATUS", "EV_CHARGING_METHOD"),
    ),
}


# Every status key the Data Hub can fill. One missing from an answer may be in
# the next; one not here never comes.
FILLABLE_KEYS = frozenset(RENAMES.values()).union(*_ALSO_FILLS.values())


def usable_battery(name: str, value: Any) -> bool:
    """Whether a charge or charging reading says anything.

    The charge, or Charging.Status or Charging.IsCharging. A null charge
    counted as the battery streaming, and the reads that had the real figure
    went hourly.
    """
    if name in (CHARGE_DISPLAYED, CHARGE_CURRENT):
        number = _number(value)
        return number is not None and 0 <= number <= 100
    return _says(name, value) != (None, None)


def to_position(body: Mapping[str, Any]) -> dict[str, Any] | None:
    """The location endpoint's answer, shaped like the portal's position.

    None when there is no fix in it. The fix's own time is preferred over the
    response's, which is when the location was last updated rather than when
    the car was last located.
    """
    vehicle = body.get("Vehicle")
    if not isinstance(vehicle, Mapping):
        return None
    current = vehicle.get("CurrentLocation")
    if not isinstance(current, Mapping):
        return None
    latitude = _number(current.get("Latitude"))
    longitude = _number(current.get("Longitude"))
    if latitude is None or longitude is None:
        return None
    return {
        "latitude": latitude,
        "longitude": longitude,
        "heading": _number(current.get("Heading")),
        "speed": _number(vehicle.get("Speed")),
        "timestamp": current.get("Timestamp") or body.get("timestamp"),
    }


LATITUDE = "Vehicle.CurrentLocation.Latitude"
LONGITUDE = "Vehicle.CurrentLocation.Longitude"
POSITION_SIGNALS = frozenset(
    (LATITUDE, LONGITUDE, "Vehicle.CurrentLocation.Heading", "Vehicle.Speed")
)


def signals_to_position(
    signals: Mapping[str, Any], when: str | None
) -> dict[str, Any] | None:
    """A fix from the stream's separate signals, shaped as ``to_position``'s.

    The stream sends one signal per value where REST nests them, so this is the
    same fix read from dotted names. ``when`` is the fix's own time.
    """
    latitude = _number(signals.get(LATITUDE))
    longitude = _number(signals.get(LONGITUDE))
    if latitude is None or longitude is None:
        return None
    return {
        "latitude": latitude,
        "longitude": longitude,
        "heading": _number(signals.get("Vehicle.CurrentLocation.Heading")),
        "speed": _number(signals.get("Vehicle.Speed")),
        "timestamp": when,
    }


def to_attributes(body: Mapping[str, Any]) -> dict[str, Any]:
    """Vehicle details, under the attribute names the entities read.

    The same names the old attributes endpoint and the portal used, so the
    device name, the manufacturer and the electric check read them unchanged.
    No nickname: the Data Hub does not carry one, and the portal's (when it is
    signed in) is kept.
    """
    vehicle = body.get("Vehicle")
    if not isinstance(vehicle, Mapping):
        return {}
    identity = vehicle.get("VehicleIdentification")
    identity = identity if isinstance(identity, Mapping) else {}
    powertrain = vehicle.get("Powertrain")
    powertrain = powertrain if isinstance(powertrain, Mapping) else {}
    model = identity.get("Model")
    found: dict[str, Any] = {
        "vehicleBrand": identity.get("Brand"),
        "vehicleType": model,
        "model": model,
        "modelYear": identity.get("Year"),
        "registrationNumber": identity.get("LicensePlate"),
        "fuelType": powertrain.get("FuelType"),
    }
    exterior = vehicle.get("Exterior")
    if isinstance(exterior, Mapping):
        # Spelled both ways across JLR's own docs and answers.
        found["colour"] = exterior.get("Colour") or exterior.get("Color")
    # "5 Door SWB" says how many doors; "90 Standard" does not, and the rear
    # door sensors are then kept, as they are for any car that does not say.
    body_type = identity.get("BodyType")
    if isinstance(body_type, str):
        found["bodyType"] = body_type
        match = re.search(r"(\d+)\s*Door", body_type, re.IGNORECASE)
        if match:
            found["numberOfDoors"] = match.group(1)
    return {key: value for key, value in found.items() if value not in (None, "")}
