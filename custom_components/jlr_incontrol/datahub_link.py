"""The running link to the JLR Data Hub: where every reading comes from.

The coordinator hands it callbacks and it delivers status in the shape the
old InControl socket used (see vss.py), so the entities did not change when
the source did. Location comes from the Data Hub for each car declared at
data.jlr.com, read with every status update; a car JLR refuse is asked hourly.

The sources, all of them JLR's documented API:

- REST status, read when the link starts and then on a timer: every fifteen
  minutes until the stream has shown it delivers, hourly after that.
- The MQTT stream, held open continuously. JLR push signals as the car sends
  them, each stamped with when it sent them.
- Journeys, for the last one's distance, duration and average speed: read a
  few minutes after the stream sends the fix that ends a journey, and every
  few hours in case it did not.

Politeness is the same rule as the socket's: a floor between connection
attempts, backoff on failure, and nothing that retries in a loop when the
answer cannot change (a link the owner has revoked).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import random
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from homeassistant.util.ssl import client_context

from .const import (
    CONF_DATAHUB,
    DATAHUB_ACCOUNT_ID,
    DATAHUB_ALLOWED,
    DATAHUB_CERTIFICATE,
    DATAHUB_CLIENT_ID,
    DATAHUB_PRIVATE_KEY,
    DATAHUB_REFRESH_TOKEN,
    DATAHUB_RENEW_WITHIN,
    DATAHUB_VEHICLES,
    DOMAIN,
    ISSUE_DATAHUB_CERTIFICATE,
    ISSUE_DATAHUB_LOCATION_REFUSED,
    ISSUE_DATAHUB_STATUS_REFUSED,
    ISSUE_DATAHUB_STREAM_OFF,
)
from .datahub import (
    DataHubAuthError,
    DataHubClient,
    DataHubError,
    DataHubForbidden,
    DataHubNotFound,
    DataHubRateLimited,
    Tokens,
    certificate_expiry,
)
from .ranges import RangeLog
from .redact import vehicle_label
from .stream import (
    SUBSCRIPTION_STAGE,
    TIME_LIMIT,
    MqttDropped,
    MqttError,
    MqttRejected,
    run_session,
)
from .vss import (
    CHARGE_CURRENT,
    CHARGE_DISPLAYED,
    LATITUDE,
    LONGITUDE,
    POSITION_SIGNALS,
    RENAMES,
    _text,
    current_values,
    outranked_readings,
    signals_to_position,
    status_weight,
    to_attributes,
    to_position,
    to_status,
    usable_battery,
)

_LOGGER = logging.getLogger(__name__)

# The developer docs name the first; the portal shows the second, which did
# not resolve in public DNS when this was written (November 2026). Both are
# kept because the portal is JLR's own word on it and may yet go live;
# whichever connects is remembered.
BROKERS = ("stream-data.jlr-vcdp.com", "stream-data.b2b-prod.jlr-vcdp.com")
BROKER_PORT = 8883
# AWS IoT, which carries the stream, also takes a username and password on
# 443 when the TLS handshake asks for the "mqtt" protocol. Tried only after
# every login on the documented port has been turned down.
ALPN_PORT = 443

# The broker closes a session at one hour. Leaving at 55 minutes reconnects on
# our schedule rather than mid-message on theirs.
SESSION_SECONDS = 55 * 60
# Minimum gap between connection attempts, except after a session that ran to
# our own time limit. The docs warn that rapid reconnects are rate-limited; this
# keeps a broker that closes us instantly from becoming a tight loop.
RECONNECT_FLOOR = 30.0
RECONNECT_CEILING = 15 * 60.0
# A session shorter than this counts as a failure for backoff purposes.
HEALTHY_SESSION = 60.0
# REST status, alongside the stream. The stream carries changes; this is the
# full snapshot, and the only source while the stream is switched off.
STATUS_INTERVAL = 60 * 60.0
# Until the stream has delivered a reading newer than the car's last report,
# REST is the only source of change, and it replaces a socket that pushed
# within minutes. Fifteen minutes is the
# housekeeping cadence this integration already keeps, for two requests.
STATUS_INTERVAL_UNPROVEN = 15 * 60.0
# Location is refused per car until the owner declares how the car is used at
# data.jlr.com (sole user, shared user, other drivers' consent). A refused car
# is asked hourly, so a declaration made later is noticed, and no more often;
# a permitted one is read with its status, as the portal's position was.
LOCATION_INTERVAL = 60 * 60.0
# Battery and charging come from their own endpoint, which JLR refuse for a car
# without a charge port. Read with each status read for a car that answers; a
# car that is refused is asked again daily rather than every read, since what
# it is refused for is its hardware, not anything an owner can change.
EV_REFUSED_RETRY = 24 * 60 * 60.0
# A car whose EV endpoint has never answered has its status held back until
# one does, so a first status without battery data cannot delete a plug-in's
# battery entities. That is right for a failure in passing and silent for a
# permanent one, so warn once after this many consecutive failures. The count
# resets on any answer, permitted or refused.
EV_FAILURES_BEFORE_WARNING = 3
# Journeys. The stream sends a fix only when a journey ends (about 34 seconds
# after, measured November 2026), so a new fix is the cue to read the journey
# it ended, a few minutes later so JLR have it filed. Five was enough on a Range
# Rover: the journey was listed at the first read. The timer is the fallback
# for a stream that is off or missed one, and slow: a journey is history, not
# a reading anyone acts on in the minute. Refused, as journeys were to owners
# until November 2026, they are asked again daily.
JOURNEY_SETTLE = 5 * 60.0
JOURNEY_INTERVAL = 6 * 60 * 60.0
JOURNEY_REFUSED_RETRY = 24 * 60 * 60.0
# A read after a fix that finds nothing newer than the car's last journey has
# most likely beaten JLR to filing it; asked once more, this much later, rather
# than left to the six-hour timer.
JOURNEY_UNFILED_RETRY = 30 * 60.0
# The journeys kept per car, newest first: JLR's page size, and what owners
# asked for to build a trip history on a dashboard (#63).
RECENT_JOURNEYS = 20
_KM_PER_MILE = 1.609344
# How long without a good status read before the link stops vouching for the
# readings. Three missed hourly reads: one failure is not an outage.
HEALTHY_FOR = 3 * 60 * 60.0
# After every way of logging in has been turned down. The broker answered and
# said no five times; asking again in minutes would only add to the refusals.
# Measured in November 2026: the stream refused every login for owner
# accounts, and the broker the portal names was not yet in public DNS.
REJECTED_RETRY = 6 * 60 * 60.0
# The topic layouts that add a car's "ev" category, each with the layout it is
# without it. JLR file every TractionBattery signal under "ev", so without it
# no battery reading streams (#74).
_WITHOUT_EV = {
    "each car, status, position and EV": "each car, status and position",
    "each car, status and EV": "each car, status",
}
_WITH_EV = {base: with_ev for with_ev, base in _WITHOUT_EV.items()}
# A displayed charge and a true charge sent this close together belong to
# each other; see vss.current_values.
_CHARGE_TOGETHER = 60.0


def _category(topic: str) -> str:
    """A topic's category, never the topic: it holds the account id and VIN."""
    parts = topic.split("/")
    if parts[2] != "vehicles":
        return "#"  # the whole account
    return parts[4] if len(parts) > 4 else "no category"


def _ev_topic_cars(topics: list[str]) -> set[str]:
    """The cars whose "ev" topic is among these."""
    return {topic.split("/")[3] for topic in topics if topic.endswith("/ev")}


@dataclass(frozen=True)
class _Login:
    """One way of presenting ourselves to the broker."""

    username: str
    own_id: bool
    label: str
    port: int = BROKER_PORT

    def client_id(self, entry_id: str, started: float) -> str:
        """The username itself, or an id of our own unique to this session."""
        if self.own_id:
            return self.username
        return f"ha-{entry_id[:8]}-{int(started)}"


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    return dt_util.parse_datetime(value)


def _in_km(measure: Any, units: dict[str, float]) -> float | None:
    """A ``{value, unit}`` pair from journeys, in km or km/h, or None."""
    if not isinstance(measure, dict):
        return None
    scale = units.get(str(measure.get("unit") or "").lower())
    try:
        value = float(measure.get("value", ""))
    except (TypeError, ValueError):
        return None
    return None if scale is None else round(value * scale, 2)


_BATTERY = "Vehicle.Powertrain.TractionBattery."
# The signal the charge and charging entities show, each before the one that
# stands in for it (vss.RENAMES, _charging_in_socket_terms): what has to arrive
# on the stream before the EV endpoint can be read less often.
_BATTERY_PAIRS = (
    (f"{_BATTERY}StateOfCharge.Displayed", f"{_BATTERY}StateOfCharge.Current"),
    (f"{_BATTERY}Charging.Status", f"{_BATTERY}Charging.IsCharging"),
)

_DISTANCE_UNITS = {"km": 1.0, "mi": _KM_PER_MILE, "miles": _KM_PER_MILE}
_SPEED_UNITS = {
    "km/h": 1.0,
    "kmh": 1.0,
    "mph": _KM_PER_MILE,
    "mi/h": _KM_PER_MILE,
}


# What a journey's energyUsed is, by its unit. JLR's spec gives kWh or litres:
# electricity used, or fuel burned.
_ENERGY_USED = {
    "kwh": ("energy_used", 1.0),
    "wh": ("energy_used", 0.001),
    "litres": ("fuel_used", 1.0),
    "liters": ("fuel_used", 1.0),
    "l": ("fuel_used", 1.0),
}


def _energy_used(measure: Any) -> dict[str, float]:
    """A journey's energyUsed, under the name its unit says it is."""
    if not isinstance(measure, dict):
        return {}
    known = _ENERGY_USED.get(str(measure.get("unit") or "").lower())
    try:
        value = float(measure.get("value", ""))
    except (TypeError, ValueError):
        return {}
    return {known[0]: round(value * known[1], 3)} if known else {}


def journey_shape(item: dict[str, Any], prefix: str = "") -> list[str]:
    """A journey's field names, nested ones dotted, and never their values.

    For diagnostics. JLR's spec lists eight fields; a car that gets more
    shows them here, which is how they can be mapped without anyone having
    to post what they drove.
    """
    names: list[str] = []
    for key, value in item.items():
        name = f"{prefix}{key}"
        names.append(name)
        if isinstance(value, dict):
            names.extend(journey_shape(value, f"{name}."))
    return sorted(names)


def latest_journey(items: Any) -> dict[str, Any] | None:
    """The journey that ended last, for the last-journey sensors.

    Without where it started or ended: those sensors are single readings.
    The car's recent journeys, places included, are in ``recent_journeys``.
    """
    latest: dict[str, Any] | None = None
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        ended = _parse_time(item.get("endTime"))
        if ended is None or (latest and ended <= latest["ended"]):
            continue
        try:
            duration: float | None = float(item.get("duration", ""))
        except (TypeError, ValueError):
            duration = None
        latest = {
            "ended": ended,
            "started": _parse_time(item.get("startTime")),
            "duration": duration,
            "distance": _in_km(item.get("distance"), _DISTANCE_UNITS),
            "average_speed": _in_km(item.get("averageSpeed"), _SPEED_UNITS),
            **_energy_used(item.get("energyUsed")),
            "shape": journey_shape(item),
        }
    return latest


def _place(location: Any) -> dict[str, float] | None:
    """A journey's start or end as numbers; JLR send them as text."""
    if not isinstance(location, dict):
        return None
    try:
        latitude = _finite(float(location.get("latitude", "")))
        longitude = _finite(float(location.get("longitude", "")))
    except (TypeError, ValueError):
        return None
    if latitude is None or longitude is None:
        return None
    return {"latitude": latitude, "longitude": longitude}


def recent_journeys(items: Any, limit: int = RECENT_JOURNEYS) -> list[dict[str, Any]]:
    """The car's most recent journeys, newest first, where they went included.

    Owners asked for a trip history like JLR's own app shows (#63), with
    where each journey started and ended. Units are in the names, since an
    attribute is not converted the way a sensor's state is: kilometres,
    km/h, minutes, kWh and litres, whatever JLR sent them in.
    """
    found: dict[str, dict[str, Any]] = {}
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        ended = _parse_time(item.get("endTime"))
        if ended is None:
            continue
        started = _parse_time(item.get("startTime"))
        try:
            minutes: float | None = round(float(item.get("duration", "")) / 60, 1)
        except (TypeError, ValueError):
            minutes = None
        used = {
            {"energy_used": "energy_used_kwh", "fuel_used": "fuel_used_l"}[key]: value
            for key, value in _energy_used(item.get("energyUsed")).items()
        }
        journey_id = item.get("journeyId")
        entry = {
            "journey_id": str(journey_id) if journey_id is not None else None,
            "started": started.isoformat() if started else None,
            "ended": ended.isoformat(),
            "duration_min": minutes,
            "distance_km": _in_km(item.get("distance"), _DISTANCE_UNITS),
            "average_speed_kmh": _in_km(item.get("averageSpeed"), _SPEED_UNITS),
            **used,
            "start": _place(item.get("startLocation")),
            "end": _place(item.get("endLocation")),
        }
        # Pages can overlap if JLR add a journey between two reads of them.
        found[_journey_key(entry)] = entry
    return sorted(found.values(), key=_ended, reverse=True)[:limit]


def _journey_key(journey: dict[str, Any]) -> str:
    """What makes two copies of a journey the same journey.

    JLR's own id, which stays put while the rest is filled in: keyed by its
    times, a journey whose start time arrived on the next read was counted
    twice. Its end time when there is no id.
    """
    return str(journey.get("journey_id") or journey["ended"])


def _merge_recent(
    held: list[dict[str, Any]], read: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The journeys held and the journeys just read, newest first, twenty.

    A journey in both is the one just read, in case JLR filled in a field
    since. Nothing held is dropped except to keep twenty: a read can only
    add, so one that finishes late, or misses the older page, cannot take
    a newer journey back out.
    """
    merged = {_journey_key(j): j for j in held}
    for journey in read:
        if journey.get("journey_id"):
            # A copy held from before JLR gave it an id, found by when it
            # ended, not by the text: 19:30+01:00 is 18:30Z, and was kept as
            # a second trip.
            ended = _ended(journey)
            for key in [
                key
                for key, held_one in merged.items()
                if not held_one.get("journey_id") and _ended(held_one) == ended
            ]:
                del merged[key]
            merged[_journey_key(journey)] = journey
            continue
        # And the other way: an answer that left the id out. The trip held
        # with the same end time is this one, and keeps its id, unless two
        # end then and it cannot be told which.
        ended = _ended(journey)
        same = [key for key, held_one in merged.items() if _ended(held_one) == ended]
        if len(same) == 1:
            kept = merged[same[0]].get("journey_id")
            merged[same[0]] = {**journey, "journey_id": kept}
        else:
            merged[_journey_key(journey)] = journey
    return sorted(merged.values(), key=_ended, reverse=True)[:RECENT_JOURNEYS]


def _ended(journey: dict[str, Any]) -> datetime:
    """When a held journey ended, as a time: as text, +01:00 sorts wrong."""
    return _parse_time(journey["ended"]) or datetime.min.replace(tzinfo=dt_util.UTC)


def _flatten(tree: Any, prefix: str = "") -> dict[str, Any]:
    """The nested VSS tree REST returns, as dotted signal names."""
    flat: dict[str, Any] = {}
    if isinstance(tree, dict):
        for key, value in tree.items():
            name = f"{prefix}.{key}" if prefix else key
            if isinstance(value, dict):
                flat.update(_flatten(value, name))
            else:
                flat[name] = value
    return flat


def _stream_signals(decoded: Any) -> list[dict[str, Any]]:
    """The signals in one stream message, in the documented per-signal shape.

    JLR's streaming guide shows one signal per message and flags its own
    schema as unconfirmed ("mirrors the REST signal shape"). The first drive
    on the stream brought thirteen messages and not one reading newer than
    REST already had, so a message shaped like the REST snapshot (a nested
    ``Vehicle`` tree under one ``timestamp``) is read as well, and anything
    else is described in diagnostics. That description is how the real shape
    was found: see _as_signal.
    """
    if isinstance(decoded, dict) and "name" not in decoded and "Vehicle" in decoded:
        when = decoded.get("timestamp")
        return [
            {"name": name, "value": value, "timestamp": when}
            for name, value in _flatten(decoded["Vehicle"], "Vehicle").items()
            if name != "Vehicle.VehicleIdentification.VIN"
        ]
    items = decoded if isinstance(decoded, list) else [decoded]
    return [_as_signal(item) for item in items if isinstance(item, dict)]


# What the broker really sends, measured on a Defender in Australia: lists of
# {dataType, description, signalName, signalTimestamp, signalValue, unit,
# vssIdentifier}, none of which the documented name/value/timestamp read.
_NUMERIC_TYPES = ("int", "long", "float", "double", "decimal", "number")


def _as_signal(item: dict[str, Any]) -> dict[str, Any]:
    """One streamed signal in the documented shape, whichever shape it came in."""
    if "name" in item or not ({"vssIdentifier", "signalName"} & item.keys()):
        return item
    names = [item.get("vssIdentifier"), item.get("signalName")]
    named = [n for n in names if isinstance(n, str) and n]
    vss = [n for n in named if n.startswith("Vehicle.")]
    chosen = vss or named
    return {
        "name": chosen[0] if chosen else None,
        "value": _signal_value(item.get("signalValue"), item.get("dataType")),
        "timestamp": _signal_time(item.get("signalTimestamp")),
        "unit": item.get("unit"),
    }


# How long an unplugging waits for another status of the same report. An I-Pace
# sends two, one of them not connected all through a charge (#92), and nothing in
# the first says that there is another: shown until the second came, it could have
# set off an automation. Every car's waits, as the first time is as bad as any.
OTHER_STATUS_SECONDS = 10.0
_CHARGING_STATUS = f"{_BATTERY}Charging.Status"
_CHARGE_RATE = "Vehicle.Powertrain.TractionBattery.Charging.ChargeRate"

# Distances, in the unit REST sends each one in, which is the unit the status
# keys were built on. The stream names its own unit; for these it is "km",
# and the numbers agree with REST's. Converted on the way in, so everything
# after sees one unit.
_REST_DISTANCE_METRES = {
    "Vehicle.Powertrain.FuelSystem.Range": 1000.0,
    "Vehicle.Powertrain.Range": 1000.0,
    "Vehicle.Powertrain.TractionBattery.Range": 1000.0,
    "Vehicle.Service.DistanceToService": 1000.0,
    "Vehicle.Powertrain.CombustionEngine.Diesel.ExhaustFluid.Service."
    "DistanceToService": 1000.0,
    # Range added per hour, which comes in either unit as the ranges do (#75).
    _CHARGE_RATE: 1000.0,
}
_UNIT_METRES = {
    **dict.fromkeys(("m", "meter", "meters", "metre", "metres"), 1.0),
    **dict.fromkeys(("km", "kilometer", "kilometers", "kilometre", "kilometres"), 1e3),
    **dict.fromkeys(("mi", "mile", "miles"), _KM_PER_MILE * 1000),
    # The charging rate's, each per hour.
    **dict.fromkeys(("km/h", "km/hr", "kmh", "kph"), 1e3),
    **dict.fromkeys(("mph", "mi/h", "mi/hr"), _KM_PER_MILE * 1000),
}
_MILE_METRES = _KM_PER_MILE * 1000
# How long a streamed range waits for the same one in the other unit. Some cars
# send each in km and in miles, and nothing in the first of the two says that
# there is another: 400 km was shown as 643.7 until its 249 miles came.
OTHER_UNIT_SECONDS = 10.0
_UNCONVERTIBLE = object()

# The odometer is the exception: its unit on the stream cannot be read from
# the stream. Always labelled "km", it has arrived in miles (a Defender's
# 19156 against REST's 30.8 million metres, which read 11 miles in
# 3.0.0-beta.2) and in metres (a Defender's 22,144,000, which 2.1.4 took as
# kilometres and showed a thousand times too high), and on one car in both,
# a day apart. So it is placed against the odometer already held instead.
_ODOMETER = "Vehicle.TraveledDistance"
_ODOMETER_SCALES = (1.0, 1000.0, _MILE_METRES)
# How far ahead of the held odometer a streamed one may be and still be
# believed. REST reads at least hourly; nobody drives 1,000 km in that time,
# and the wrong scales put the reading thousands of km away or behind.
_ODOMETER_AHEAD = 1_000_000
# And no further ahead than the car could have driven since the held reading,
# by the car's own times. A tolerance on rounding alone always has an edge:
# REST at 1,001 km and a streamed 1000 eighty seconds later fell just outside
# it, and 1000 miles, 608 km on, was taken instead.
_ODOMETER_SPEED = 250 / 3.6


def _finite(value: Any) -> float | None:
    """A number as a finite float, or None.

    NaN, an infinity, and an integer too big for a float are not readings,
    and each raised once it reached rounding: the rest of the message was
    lost and the stream session closed with it.

    A number sent as text is one. Read as nothing, a REST range goes into its
    log as a null, which outranks the stream and teaches it no unit. That is
    the likely reason a Range Rover Sport PHEV lost all of its ranges and its
    distance to service from its first read on 3.0.3 (#75): the answer itself
    was not seen, but text gives exactly that.
    """
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _place_odometer(
    value: Any, held: Any, elapsed: float | None, slack: float
) -> tuple[int, float, bool] | None:
    """A streamed odometer in metres, by the scale that fits the held one.

    Each scale it has been seen in is tried. A reading at or within one of
    its own units below the held odometer is that same odometer, rounded or
    truncated to whole kilometres or miles, and keeps the held figure: with
    REST at 1,000.8 km, a streamed 1000 km is the car standing still, and
    taking it as 1000 miles instead put the odometer 608 km ahead. Otherwise
    the scale that puts it least ahead is taken, if the car could have
    driven that far in the ``elapsed`` seconds since the held figure was last
    placed (none known counts as none passed), and never more than
    _ODOMETER_AHEAD. ``slack`` is how far the car may be past the held
    figure, a unit of the coarsest reading since it was precise: a whole mile
    that ticked the odometer over, or confirmed it, is up to a mile behind
    the car, and a precise reading a moment later may be that far ahead.

    None of which is taken when another scale puts the reading nearer, only
    behind: that is the one it was sent in, by a car whose figures disagree by
    more than a rounding. With 622 miles held, 1,001.012 km, a streamed 1000
    was 12 metres too far behind to be the same distance in kilometres, and
    three hours on passed as 1,000 miles, 608 km ahead.

    Returns the metres, the scale the reading was taken in, and whether it
    moved the odometer on rather than confirming the held figure; None when
    no scale fits, or there is nothing held to place it against: the held
    odometer stands, and REST brings the next one.
    """
    number, odometer = _finite(value), _finite(held)
    if number is None or odometer is None:
        return None
    driven = max(elapsed or 0.0, 0.0) * _ODOMETER_SPEED
    fits: list[tuple[float, float, int]] = []
    behind = math.inf
    for scale in _ODOMETER_SCALES:
        metres = number * scale
        if not math.isfinite(metres):
            continue
        # A metre past a whole mileage: rounded to the nearest metre, half of
        # them came back a mile short once truncated to whole miles again,
        # and the sensor dipped each time REST and the stream took turns.
        placed = math.floor(metres) + 1 if scale == _MILE_METRES else round(metres)
        # One unit of its own scale beyond the drive, as well as the held
        # figure's: a whole kilometre or mile ticks over as soon as the car
        # moves at all.
        ahead = min(driven + scale + slack, _ODOMETER_AHEAD)
        # Ordered by how far it moves the odometer, then by scale, so a
        # confirmation to the metre wins over one to the kilometre or mile.
        if odometer - scale < placed <= odometer:
            fits.append((0.0, scale, round(odometer)))
        elif odometer < placed <= odometer + ahead:
            fits.append((placed - odometer, scale, placed))
        elif placed < odometer:
            behind = min(behind, odometer - placed)
    if not fits:
        return None
    gap, scale, metres = min(fits)
    if gap > behind:
        return None
    return metres, scale, gap > 0


def _only_rounded_down(reading: Any, shown: Any) -> bool:
    """Whether an odometer is the one on show, rounded further down.

    REST gives some cars whole kilometres where the stream gave whole miles. A
    Range Rover Sport streamed 7,671 miles, REST answered 12,345 km, which is
    7,670.8, and the sensor went back a mile. Miles may be rounded up by half of
    one and kilometres cut off by a whole one, which together are more than a mile;
    any more than that is a correction, and REST's to make.

    Only what is shown is kept. The lower figure is held beside it as
    ``placed``, and the next streamed reading is judged against that: judged
    against the one shown, REST's own 1,000 km was too far below 622 miles to
    be the same distance, and was taken as 1,000 miles, 608 km on.
    """
    number, odometer = _finite(reading), _finite(shown)
    if number is None or odometer is None:
        return False
    return 0 < odometer - number <= _MILE_METRES / 2 + 1000 + 1


def _same_value(held: Any, read: Any) -> bool:
    """Whether REST's value and the streamed one say the same thing.

    Each spells them its own way: 51 and 51.0, True and "TRUE".
    """
    first, second = _finite(held), _finite(read)
    if first is not None and second is not None:
        return first == second
    return _text(held).upper() == _text(read).upper()


def _labelled_km(unit: Any) -> bool:
    return _UNIT_METRES.get(str(unit or "").strip().lower()) == 1000.0


def _in_rest_units(name: str, value: Any, unit: Any) -> Any:
    """A streamed distance in the unit REST uses for it.

    No unit, or REST's own, passes unchanged. A unit not known here is
    _UNCONVERTIBLE: a number in an unknown unit is a wrong reading, and the
    next REST read brings the right one. A range labelled "km" is not to be
    believed either, and does not come here; see ranges.py.
    """
    rest = _REST_DISTANCE_METRES.get(name)
    if rest is None or not unit or isinstance(value, bool):
        return value
    sent = _UNIT_METRES.get(str(unit).strip().lower())
    number = _finite(value)
    if sent is None or number is None:
        return _UNCONVERTIBLE
    if sent == rest:
        return value
    # Checked again once scaled: 1e308 miles is finite, and infinite as km,
    # which then raised when the status was written out.
    converted = number * sent / rest
    return round(converted, 1) if math.isfinite(converted) else _UNCONVERTIBLE


def _signal_value(value: Any, data_type: Any) -> Any:
    """A number sent as text, as the number REST would have sent."""
    kind = str(data_type or "").lower()
    if isinstance(value, str) and any(word in kind for word in _NUMERIC_TYPES):
        try:
            number = float(value)
        except ValueError:
            return value
        return int(number) if number.is_integer() else number
    return value


def _signal_time(value: Any) -> Any:
    """A signal's time as ISO text; epoch numbers are read as UTC.

    Also an epoch number sent as text, which is neither a JSON number nor a
    date. That is what the broker sends: an I-Pace's streamed fixes came
    with signalTimestamp "1794167909000", milliseconds as text, which 2.0.3
    could not read, so each was stored untimed, never counted as news, and
    dropped before the tracker.
    """
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value.strip())
    if isinstance(value, str):
        return _text_time(value)
    if isinstance(value, bool) or not isinstance(value, int | float):
        return value
    seconds = value / 1000 if value > 1e11 else value
    return datetime.fromtimestamp(seconds, dt_util.UTC).isoformat()


def _text_time(value: str) -> str:
    """A time in text, in whichever server convention JLR's broker uses.

    Their REST answers use ISO 8601. Not knowing the stream's, the common
    server defaults are read too: Java's zone suffix (``...Z[UTC]``), Go's
    ``2026-11-08 20:14:01.46 +0000 UTC``, and Java's Date text. A time with
    no zone is taken as UTC, as everything else JLR send is, because a time
    without one cannot be compared with the zoned times held and the message
    would fail. Anything else is passed back for untimed_format to show.
    """
    text = value.strip()
    if text.endswith("]") and "[" in text:
        text = text[: text.rindex("[")]
    words = text.split()
    if len(words) in (3, 4) and words[2][:1] in "+-":
        text = f"{words[0]}T{words[1]}{words[2]}"
    parsed = dt_util.parse_datetime(text)
    if parsed is None:
        try:
            parsed = datetime.strptime(text, "%a %b %d %H:%M:%S %Z %Y")
        except ValueError:
            return value
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.UTC)
    return parsed.isoformat()


def _time_format(value: Any) -> str:
    """The shape of a time that could not be read, with every digit a 9."""
    if not isinstance(value, str):
        return type(value).__name__
    return "".join("9" if c.isdigit() else c for c in value)[:40]


def _shape(decoded: Any) -> str:
    """What a message looked like, by key names alone, for diagnostics.

    Never the values: a message the parser cannot read may still carry a
    position or a VIN.
    """
    if isinstance(decoded, dict):
        return "{" + ", ".join(sorted(str(key) for key in decoded)[:12]) + "}"
    if isinstance(decoded, list):
        inner = _shape(decoded[0]) if decoded else ""
        return f"[{len(decoded)}] {inner}".strip()
    return type(decoded).__name__


@dataclass
class _StatusWait:
    """A charging status held off show, and what ends its wait."""

    value: Any
    unit: Any
    cancel: CALLBACK_TYPE = lambda: None


class DataHubLink:
    """Sign-in upkeep, REST status and the stream, for one config entry."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        *,
        on_status: (
            Callable[[str, dict[str, str], dict[str, datetime]], None] | None
        ) = None,
        on_position: Callable[[str, dict[str, Any]], None] | None = None,
        on_signed_out: Callable[[], None] | None = None,
    ) -> None:
        self.hass = hass
        self.entry = entry
        self._on_status = on_status
        self._on_position = on_position
        self._on_signed_out = on_signed_out
        settings: dict[str, Any] = entry.data[CONF_DATAHUB]
        self.client = DataHubClient(
            async_get_clientsession(hass),
            settings[DATAHUB_CLIENT_ID],
            settings[DATAHUB_PRIVATE_KEY],
        )
        self.client.on_rate_limited = self._slow_down
        self.client.before_request = self._hold_for_rate_limit
        self.vehicles: list[str] = list(settings.get(DATAHUB_VEHICLES, []))
        self.account_id: str | None = settings.get(DATAHUB_ACCOUNT_ID)
        self._tokens: Tokens | None = None
        self._token_lock = asyncio.Lock()
        # What is failing right now ("reads", "stream"), so an outage is said
        # once on the way down and once on the way back rather than at every
        # retry, which was up to four warnings an hour each for as long as it
        # lasted.
        self._down: set[str] = set()
        self._task: asyncio.Task[None] | None = None
        self._status_task: asyncio.Task[None] | None = None
        self._journey_task: asyncio.Task[None] | None = None
        self._listeners: list[CALLBACK_TYPE] = []

        self.connected = False
        self.signed_out = False
        # None until the stream has been tried; False when the portal has not
        # had it switched on, which is a setting the owner can change.
        self.stream_enabled: bool | None = None
        self.broker: str | None = None
        self._login: _Login | None = None
        # A login the broker accepted, even if the subscription then was not.
        self._accepted: _Login | None = None
        # The topic layout that the broker let us subscribe with.
        self._shape: str | None = None
        # The cars position was asked for when that layout was chosen.
        self._shape_position: set[str] = set()
        # What JLR last answered per car for "ev" and "position", kept in the
        # entry so that a restart need not wait to be told again. Not loaded
        # into self.ev, which holds a car's first status back until its EV
        # endpoint has answered in this run: an old answer there would let a
        # status without battery data through.
        self._allowed: dict[str, dict[str, bool]] = {
            vin: dict(answers)
            for vin, answers in (settings.get(DATAHUB_ALLOWED) or {}).items()
        }
        # The topics of the current or last subscription, for diagnostics.
        self._topics: list[str] = []
        # Until when each car's "ev" topic is left out, after the broker
        # refused a subscription with it in: a refusal costs the connection,
        # which would otherwise be paid at every hourly session.
        self._ev_topic_due: dict[str, float] = {}
        # What the stream token says it may carry. Nobody has documented the
        # claim, so it is only reported, never acted on.
        self._stream_categories: list[str] = []
        # Set once the first status and location reads have finished, however
        # they went. They say which cars have an EV endpoint and may be
        # located, and so which topics to ask for.
        self._first_read = asyncio.Event()
        self._alpn_context: ssl.SSLContext | None = None
        # The newest time the car itself reported, per VIN, from either source.
        self.reports: dict[str, datetime] = {}
        # The same without the battery's, from the "ev" topic or the EV
        # endpoint, which is what the stream is judged on: a report split
        # across topics, battery first, left its status "no newer" than the
        # report and never fresh.
        self._status_reports: dict[str, datetime] = {}
        # Latest value and vehicle time per signal, per VIN. Names and times go
        # into diagnostics; the values stay here.
        self.signals: dict[str, dict[str, dict[str, Any]]] = {}
        self.forbidden: dict[str, list[str]] = {}
        self.stats: dict[str, Any] = {
            "sessions": 0,
            "messages": 0,
            # Messages that moved a car's last report forward, after its first
            # full snapshot. Only these show the stream is ahead of REST;
            # a redelivery of what REST already brought is not.
            "fresh": 0,
            # Messages with no signal the parser could place, and the key
            # names of the last one.
            "unread": 0,
            "unread_shape": None,
            # Signals whose time could not be read, and the shape of the last
            # such time. A signal without one never counts as news.
            "untimed": 0,
            "untimed_format": None,
            # The unit the stream named for each signal, names only, so the
            # next unit nobody has seen yet is in diagnostics, not a guess.
            "units": {},
            # Values dropped: distances in a unit not known here, ranges whose
            # unit is not known yet or that something newer stands over,
            # odometers no scale placed near the one held, and numbers that are
            # not finite.
            "unconverted": 0,
            "last_message": None,
            "last_session_seconds": None,
            "last_session_end": None,
            "last_error": None,
        }
        # When a status read last succeeded, on the monotonic clock.
        self._status_ok_at: float | None = None
        # What JLR said the last time each car's location was asked for.
        self.location: dict[str, str] = {}
        self._location_due: dict[str, float] = {}
        self.ev: dict[str, str] = {}
        # The battery signals each car's stream has delivered as a reading
        # newer than the one held. A car without them is read at the unproven
        # rate however well the stream does on its other signals (#74). Any
        # TractionBattery signal once counted, and a lone battery range, or a
        # stale charge that was then rejected, put the charge on the hourly
        # rate for good. A REST read that finds the stream missed a change
        # takes the name back out.
        self._battery_streamed: dict[str, set[str]] = {}
        # Each car's distances, as streamed and as read, and which unit the
        # stream turns out to send them in.
        self._ranges: dict[str, dict[str, RangeLog]] = {}
        # Charging statuses waiting for a better one of their report, each by
        # its car and the report's time. A report's own: taken as a sign that no
        # more would come for the one before, a second one's not connected showed
        # the first's, when JLR had only delivered the two across each other.
        self._status_waits: dict[tuple[str, datetime], _StatusWait] = {}
        # What ends each wait for a range in its other unit.
        self._range_waits: dict[tuple[str, str, datetime], CALLBACK_TYPE] = {}
        self._status_refused: set[str] = set()
        self._ev_due: dict[str, float] = {}
        # Consecutive transient failures per car, so a permanent one is said
        # out loud once instead of holding the car back in silence.
        self._ev_failures: dict[str, int] = {}
        # Cars held back because their EV endpoint has failed without ever
        # answering, with the last failure. Setup names them when it gives
        # up, since each retry starts a new link and the count above with it.
        self.ev_waiting: dict[str, str] = {}
        # Cars with a full REST snapshot behind their signals. Until a car has
        # one, what the stream has sent is a few signals, not its status.
        self._read_in_full: set[str] = set()
        # When the stream may next be tried, after a round of rejections.
        self._stream_after = 0.0
        # The last journey per car, and what JLR said when last asked.
        self.journeys: dict[str, dict[str, Any]] = {}
        # Until when JLR asked for no more reads, on the monotonic clock. One
        # for every read, so a trip's journey read keeps the timer's wait.
        self._rest_paused_until = 0.0
        # Each car's last RECENT_JOURNEYS, newest first; in memory only, and
        # read again after a restart with the first journeys read.
        self.recent_journeys: dict[str, list[dict[str, Any]]] = {}
        self.journey_access: dict[str, str] = {}
        self._journeys_due: dict[str, float] = {}
        # The newest fix each car has had a journey read for, and the cars
        # waiting for their read after one.
        self._journey_fix: dict[str, datetime] = {}
        # Cars waiting on a read after a fix: when it is due, on the monotonic
        # clock, and whether a read that finds nothing new may try once more.
        self._journeys_after_fix: dict[str, tuple[float, bool]] = {}
        # Set by a new fix, so a wait for a later read is cut short and the
        # earlier deadline taken: half an hour into a retry, a fresh fix was
        # otherwise read after the retry, not five minutes after itself.
        self._journeys_wake = asyncio.Event()

    # -- lifecycle --------------------------------------------------------

    @callback
    def async_start(self) -> None:
        """Start the status timer and the stream. Returns at once.

        Safe to call twice: the second call finds both running and leaves
        them alone, so setup can start it early when it is the status source
        and again unconditionally once the platforms are up.
        """
        if self._task is not None:
            return
        self._status_task = self.entry.async_create_background_task(
            self.hass, self._async_status_loop(), f"{DOMAIN} data hub status"
        )
        self._task = self.entry.async_create_background_task(
            self.hass, self._async_stream_after_first_read(), f"{DOMAIN} data hub"
        )

    async def _async_stream_after_first_read(self) -> None:
        """The stream, once it is known which topics to ask for."""
        if not self._topics_known():
            await self._first_read.wait()
        await self._async_run()

    def _topics_known(self) -> bool:
        """Whether the last run's answers cover every car on the link.

        Only with an access token from this run, because that is what brings
        the current list of cars. One taken off the client since would be in
        every layout, and a broker that refused them all is left for hours.

        A car refused position is asked about again first. Declaring it and
        then restarting is the obvious thing to do, and the old refusal would
        leave its position out for the whole of the first session.
        """
        return self._token_in_hand() is not None and all(
            "ev" in answers and answers.get("position")
            for answers in (self._allowed.get(vin, {}) for vin in self.vehicles)
        )

    async def async_stop(self) -> None:
        """Stop both loops and any journey read waiting, and close the stream."""
        for task in (self._task, self._status_task, self._journey_task):
            if task is not None:
                task.cancel()
                # Whatever the task died of, an unload must still finish.
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._task = self._status_task = self._journey_task = None
        for cancel in self._range_waits.values():
            cancel()
        self._range_waits.clear()
        for wait in self._status_waits.values():
            wait.cancel()
        self._status_waits.clear()
        self._set_connected(False)

    @property
    def healthy(self) -> bool:
        """Whether the readings this link delivered can still be vouched for."""
        if self.signed_out:
            return False
        if self.connected:
            return True
        return (
            self._status_ok_at is not None
            and time.monotonic() - self._status_ok_at < HEALTHY_FOR
        )

    @callback
    def async_add_listener(self, update: CALLBACK_TYPE) -> CALLBACK_TYPE:
        """Call ``update`` whenever something an entity shows has changed."""
        self._listeners.append(update)

        @callback
        def remove() -> None:
            self._listeners.remove(update)

        return remove

    @callback
    def _notify(self) -> None:
        for update in list(self._listeners):
            update()

    def _set_connected(self, connected: bool) -> None:
        if self.connected != connected:
            self.connected = connected
            self._notify()

    # -- the loop ---------------------------------------------------------

    def _battery_streams(self, vin: str) -> bool:
        """Whether the stream has delivered what the battery entities show."""
        held = self.signals.get(vin, {})
        streamed = self._battery_streamed.get(vin, set())
        # Judged on the values the entities are given, so that the two cannot
        # differ: a displayed charge of -1 was on show while the true charge
        # behind it counted as the battery streaming. A flag that a newer
        # reading has overtaken is given that one's answer, and is behind.
        values = current_values(held)
        outranked = outranked_readings(held)

        def streams(pair: tuple[str, str]) -> bool:
            shown = next((n for n in pair if values.get(n) is not None), None)
            return (
                shown in streamed
                and shown not in outranked
                and usable_battery(shown, values[shown])
            )

        # Nor is a battery range that waits on REST streaming, for want of its
        # unit or because the figure could be in either.
        electric = self._ranges.get(vin, {}).get(f"{_BATTERY}Range")
        if electric is not None and electric.waiting:
            return False
        return all(streams(pair) for pair in _BATTERY_PAIRS)

    def _battery_awaits_stream(self) -> bool:
        """Whether a car's battery still depends on the EV endpoint."""
        return any(
            self.ev.get(vin) == "permitted" and not self._battery_streams(vin)
            for vin in self.vehicles
        )

    async def _async_status_loop(self) -> None:
        """REST status on a timer, and location with it."""
        while not self.signed_out:
            retry_after = 0.0
            try:
                try:
                    await self._async_read_status()
                    await self._async_probe_location()
                finally:
                    # Failed or not: the stream must not wait on a good read.
                    self._first_read.set()
                await self._async_read_journeys()
            except DataHubAuthError as err:
                self._signed_out(err)
                return
            except DataHubRateLimited as err:
                self._slow_down(err)
                self._went_down(
                    "reads", f"asked to slow down for {err.retry_after:.0f}s"
                )
                retry_after = err.retry_after
            except DataHubError as err:
                self._went_down("reads", str(err))
            except Exception:  # noqa: BLE001 - a background loop must not die
                _LOGGER.exception("unexpected failure reading Data Hub status")
            else:
                self._came_back("reads")
            # Worked out after the read: it is the read that finds the stream
            # missed a change of charge, and decided before it, that waited
            # out an hour first.
            await self._pause(max(retry_after, self._status_interval()))

    def _status_interval(self) -> float:
        """How long until the next status read."""
        # The stream proving itself on doors and tyres says nothing about the
        # battery: a Range Rover Sport PHEV streamed everything but
        # TractionBattery, so its charge, read from the EV endpoint with each
        # status read, was up to an hour old while charging (#74). Fifteen
        # minutes is no more than the rate already used before the stream
        # proves itself. The read covers every car on the link, so on a mixed
        # account the others are read at that rate too.
        if self.stats["fresh"] and not self._battery_awaits_stream():
            return STATUS_INTERVAL
        return STATUS_INTERVAL_UNPROVEN

    async def _async_run(self) -> None:
        """The stream: connect, hold, reconnect politely."""
        delay = RECONNECT_FLOOR
        while not self.signed_out:
            try:
                if (
                    self.stream_enabled is False
                    or time.monotonic() < self._stream_after
                ):
                    # Nothing to connect to until the owner flips the toggle,
                    # or the broker turned every login down. Status carries
                    # on on its own timer meanwhile.
                    await self._pause(STATUS_INTERVAL)
                    if self.stream_enabled is False:
                        self.stream_enabled = None
                    continue
                lasted, renewing = await self._async_stream_once()
                if renewing:
                    # We left on schedule, so go straight back: waiting out the
                    # floor cost half a minute of stream every hour. It cannot
                    # become a tight loop, as it takes a full session to get
                    # here. Not opened before the old one closes, because the
                    # broker accepts one client id and MQTT drops the older of
                    # two connections that share it.
                    delay = RECONNECT_FLOOR
                    continue
                delay = (
                    RECONNECT_FLOOR
                    if lasted >= HEALTHY_SESSION
                    else min(delay * 2, RECONNECT_CEILING)
                )
            except DataHubAuthError as err:
                self._signed_out(err)
                return
            except DataHubRateLimited as err:
                self._went_down(
                    "stream", f"asked to slow down for {err.retry_after:.0f}s"
                )
                # Doubles as other failures do: a short or missing Retry-After,
                # taken alone, was retried every minute for as long as JLR kept
                # refusing. Theirs is the least to wait, past the ceiling too.
                delay = max(err.retry_after, min(delay * 2, RECONNECT_CEILING))
            except MqttRejected as err:
                self.stats["last_error"] = str(err)
                self._stream_after = time.monotonic() + REJECTED_RETRY
                _LOGGER.warning(
                    "Data Hub stream turned down every way of logging in (%s); "
                    "trying again in %.0f hours. Status still updates on a timer",
                    err,
                    REJECTED_RETRY / 3600,
                )
                continue
            except (DataHubError, MqttError) as err:
                self.stats["last_error"] = str(err)
                delay = min(delay * 2, RECONNECT_CEILING)
                self._went_down("stream", f"{err}; retrying in {delay:.0f}s")
            except Exception:  # noqa: BLE001 - a background loop must not die
                delay = min(delay * 2, RECONNECT_CEILING)
                _LOGGER.exception("unexpected failure in the Data Hub stream")
            # Whatever brought us here, there is no session: a renewal that
            # failed before reaching the broker still reads connected.
            self._set_connected(False)
            # Jitter, so a fleet of installations that all lost the broker at
            # the same moment do not all come back at the same moment.
            await self._pause(delay * random.uniform(1.0, 1.2))

    async def _pause(self, seconds: float) -> None:
        """Every wait in the loop, in one place a test can stand in for."""
        await asyncio.sleep(seconds)

    def _went_down(self, what: str, reason: str) -> None:
        """Say a failure once at info, as the quality scale asks, then quietly.

        Status falls back to the stream and the stream to status, and the
        entities only go unavailable hours later, so a failure is news but
        not yet a fault: info, not warning.
        """
        if what in self._down:
            _LOGGER.debug("Data Hub %s still failing: %s", what, reason)
            return
        self._down.add(what)
        _LOGGER.info(
            "Data Hub %s failing: %s. Retrying; this is said again only once "
            "it recovers",
            what,
            reason,
        )

    def _came_back(self, what: str) -> None:
        if what in self._down:
            self._down.discard(what)
            _LOGGER.info("Data Hub %s working again", what)

    def _signed_out(self, err: Exception) -> None:
        _LOGGER.warning(
            "JLR Data Hub no longer accepts this link (%s). Home Assistant will "
            "ask for it to be linked again.",
            err,
        )
        self.signed_out = True
        self._set_connected(False)
        if self._on_signed_out is not None:
            self._on_signed_out()
        # The link itself has gone, which is what the owner needs to hear.
        ir.async_delete_issue(
            self.hass, DOMAIN, f"{ISSUE_DATAHUB_STREAM_OFF}_{self.entry.entry_id}"
        )
        # A reauth rather than the repair this used to raise. The repair could
        # only describe the linking steps and leave the owner to find them in
        # the options; the reauth flow is those steps, on the integration's
        # card, and keeps every entity.
        self.entry.async_start_reauth(self.hass)
        self._notify()

    def _token_in_hand(self) -> str | None:
        if self._tokens and self._tokens.expires_at - time.time() > 30:
            return self._tokens.access_token
        return None

    async def _async_access_token(self) -> str:
        """A live access token, renewing it if it is nearly spent.

        One renewal at a time. JLR rotate the refresh token on every use, and
        the status timer, a Refresh press and a journey read after a fix can
        all find the token spent at once. Two renewals with the same refresh
        token and the second is refused as invalid_grant, which reads as the
        owner having revoked the link and signs it out.

        Every REST read starts here, so a rate limit JLR set is held here for
        all of them: the timer, a read after a trip and a Refresh press each
        answer it as the 429 they would otherwise have been sent. Held only
        where it was met, the timer read during a cooldown a trip's read had
        been given, and a trip's read slept through one the timer was given.
        """
        self._hold_for_rate_limit()
        if (token := self._token_in_hand()) is not None:
            return token
        async with self._token_lock:
            # Renewed by whoever held the lock while this waited.
            if (token := self._token_in_hand()) is not None:
                return token
            # Or rate limited by them: checked before the wait for the lock
            # only, a second read sent its own renewal straight after the
            # first was told to wait an hour.
            self._hold_for_rate_limit()
            settings: dict[str, Any] = self.entry.data[CONF_DATAHUB]
            tokens = await self.client.async_refresh(settings[DATAHUB_REFRESH_TOKEN])
            self._tokens = tokens
            if tokens.vehicles:
                self.vehicles = tokens.vehicles
                # Kept, a car taken off the link and put back would start on
                # the answers it had before it went.
                self._allowed = {
                    v: a for v, a in self._allowed.items() if v in self.vehicles
                }
            if tokens.account_id:
                self.account_id = tokens.account_id
            self._persist(tokens)
            return tokens.access_token

    def _persist(self, tokens: Tokens) -> None:
        """Keep the rotated refresh token, and what it says the link covers.

        The old refresh token stops working once spent, so a renewal that is
        not written down is a restart away from asking the owner to approve
        the link again on their phone.
        """
        settings: dict[str, Any] = dict(self.entry.data[CONF_DATAHUB])
        updated = {
            **settings,
            DATAHUB_REFRESH_TOKEN: tokens.refresh_token
            or settings[DATAHUB_REFRESH_TOKEN],
            DATAHUB_VEHICLES: self.vehicles,
            DATAHUB_ACCOUNT_ID: self.account_id,
        }
        if DATAHUB_ALLOWED in settings:
            updated[DATAHUB_ALLOWED] = self._allowed_to_keep()
        if updated != settings:
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self.entry.data, CONF_DATAHUB: updated}
            )

    def _note_allowed(self, vin: str, category: str, allowed: bool) -> None:
        """Keep JLR's answer for the next start, when it has changed.

        Not one for a car taken off the link while it was being asked about:
        the answer came after the car was forgotten, and brought it back.
        """
        if vin not in self.vehicles:
            return
        if self._allowed.get(vin, {}).get(category) is allowed:
            return
        self._allowed.setdefault(vin, {})[category] = allowed
        settings = {
            **self.entry.data[CONF_DATAHUB],
            DATAHUB_ALLOWED: self._allowed_to_keep(),
        }
        self.hass.config_entries.async_update_entry(
            self.entry, data={**self.entry.data, CONF_DATAHUB: settings}
        )

    def _allowed_to_keep(self) -> dict[str, dict[str, bool]]:
        """The answers as the entry is given them.

        Copies: the entry keeps what it is handed, and a shared dictionary
        would compare equal at the next change and never be written.
        """
        return {
            vin: dict(answers)
            for vin, answers in self._allowed.items()
            if vin in self.vehicles
        }

    async def async_read_now(self, vin: str | None = None) -> bool:
        """One status and location read on demand, for the Refresh button.

        True only if the car's status was adopted, or any car's when none is
        named. A car refusing status, or a status held back until its EV
        endpoint answers, is not a refresh, and the button turns False into an
        error rather than silence. It is that car's button: another car on the
        account answering does not make the press a success.

        Location is read here as well, because the timer reads it with every
        status: without it a press moves the status and leaves the pin where it
        was until the next tick. Journeys keep their own clock, so a press does
        not add two requests a car for a reading that is already taken after
        every end-of-journey fix.
        """
        try:
            adopted = await self._async_read_status()
        except DataHubAuthError as err:
            self._signed_out(err)
            return False
        except DataHubError as err:
            _LOGGER.debug("Data Hub status read on demand failed: %s", err)
            return False
        try:
            await self._async_probe_location()
        except DataHubAuthError as err:
            self._signed_out(err)
            return False
        except DataHubError as err:
            # Status is the half a press is for; a location JLR refuse is
            # already a repair, so a passing failure is worth a line, not a
            # press that reports failure after doing its job.
            _LOGGER.debug("Data Hub location read on demand failed: %s", err)
        return vin in adopted if vin is not None else bool(adopted)

    async def async_vehicle_details(self, vin: str) -> dict[str, Any]:
        """One car's details, as attributes. Raises DataHubError."""
        token = await self._async_access_token()
        return to_attributes(await self.client.async_vehicle(vin, token))

    async def _async_probe_location(self) -> None:
        """Ask for each car's location, and hand on any that is given."""
        now = time.monotonic()
        due = [v for v in self.vehicles if now >= self._location_due.get(v, 0.0)]
        if not due:
            return
        token = await self._async_access_token()
        for vin in due:
            try:
                body = await self.client.async_location(vin, token)
            except DataHubForbidden as err:
                answer = f"refused: {err}"
            else:
                position = to_position(body)
                answer = "permitted" if position else "permitted, no fix"
                if position and self._on_position is not None:
                    self._on_position(vin, position)
            if answer != self.location.get(vin):
                _LOGGER.log(
                    logging.INFO if answer.startswith("permitted") else logging.DEBUG,
                    "Data Hub location for %s: %s",
                    vehicle_label(vin),
                    answer,
                )
            self.location[vin] = answer
            self._note_allowed(vin, "position", answer.startswith("permitted"))
            self._location_due[vin] = (
                0.0 if answer.startswith("permitted") else now + LOCATION_INTERVAL
            )
        refused = {v for v, a in self.location.items() if a.startswith("refused")}
        self._set_issue(
            ISSUE_DATAHUB_LOCATION_REFUSED,
            bool(refused),
            cars=self._car_names(refused),
        )

    async def _async_read_journeys(self, vins: set[str] | None = None) -> None:
        """Read the recent journeys of the cars named, or of each one due.

        JLR list journeys oldest first, twenty to a page, and say how many
        pages there are, so the newest is on the last page: one request while
        a car has twenty journeys or fewer, two after, and three when the
        last page is short of the twenty kept. The first page is kept in the
        reckoning in case JLR ever list newest first.
        """
        now = time.monotonic()
        due = [
            v
            for v in self.vehicles
            if (
                v in vins if vins is not None else now >= self._journeys_due.get(v, 0.0)
            )
        ]
        if not due:
            return
        token = await self._async_access_token()
        changed = False
        limited: DataHubRateLimited | None = None
        for vin in due:
            try:
                first = await self.client.async_journeys(vin, token)
                items = list(first.get("items") or [])
                pages = (first.get("page") or {}).get("totalPages")
                if isinstance(pages, int) and pages > 1:
                    last = await self.client.async_journeys(vin, token, pages - 1)
                    newest = list(last.get("items") or [])
                    if pages > 2 and len(newest) < RECENT_JOURNEYS:
                        older, limited = await self._async_older_journeys(
                            vin, token, pages
                        )
                        items += older
                    items += newest
            except DataHubAuthError:
                raise
            except DataHubRateLimited as err:
                self._slow_down(err)
                raise
            except (DataHubForbidden, DataHubNotFound) as err:
                answer = f"refused: {err}"
                self._journeys_due[vin] = now + JOURNEY_REFUSED_RETRY
                # Said at info once: from 16 December 2026 JLR answered 404 to
                # every car, and at debug only, owners lost their last journey
                # with nothing in the log to say why.
                self._went_down(f"journeys for {vehicle_label(vin)}", answer)
            except DataHubError as err:
                # Left due, so the next status read tries again.
                self._went_down(f"journeys for {vehicle_label(vin)}", str(err))
                continue
            else:
                answer = "permitted"
                self._came_back(f"journeys for {vehicle_label(vin)}")
                self._journeys_due[vin] = now + JOURNEY_INTERVAL
                latest = latest_journey(items)
                held = self.journeys.get(vin)
                if latest and (held is None or latest["ended"] > held["ended"]):
                    self.journeys[vin] = latest
                    changed = True
                # Merged into what is held, never put in its place: a read
                # that ends after a newer one, or that could not fetch the
                # older page, would otherwise roll the list back behind the
                # last-journey sensors.
                held_recent = self.recent_journeys.get(vin, [])
                recent = _merge_recent(held_recent, recent_journeys(items))
                if recent and recent != held_recent:
                    self.recent_journeys[vin] = recent
                    changed = True
                elif (
                    vin not in self.recent_journeys
                    and isinstance(first.get("items"), list)
                    and not items
                ):
                    # JLR answered that there are none: a count of 0, not an
                    # unknown one, as it read after an outage.
                    self.recent_journeys[vin] = []
                    changed = True
            if answer != self.journey_access.get(vin):
                _LOGGER.debug(
                    "Data Hub journeys for %s: %s", vehicle_label(vin), answer
                )
            self.journey_access[vin] = answer
            if limited is not None:
                # No more cars asked for once JLR have said to slow down.
                break
        if changed:
            self._notify()
        if limited is not None:
            # Raised once what was read is kept, so the poller still waits as
            # long as JLR asked: swallowed, a 60-minute Retry-After on the
            # older page was followed by the next read 15 minutes later.
            self._slow_down(limited)
            raise limited

    def _hold_for_rate_limit(self) -> None:
        """Raise the 429 a read would be sent, while JLR's wait lasts."""
        if (left := self._rest_paused_until - time.monotonic()) > 0:
            raise DataHubRateLimited(left)

    def _slow_down(self, err: DataHubRateLimited) -> None:
        """Hold every read until JLR's Retry-After has passed."""
        self._rest_paused_until = max(
            self._rest_paused_until, time.monotonic() + err.retry_after
        )

    async def _async_older_journeys(
        self, vin: str, token: str, pages: int
    ) -> tuple[list[Any], DataHubRateLimited | None]:
        """The page before the last, to make the recent journeys up to twenty.

        Only history: the newest journey is on the last page, which is already
        read. A failure here lost it as well once, and the last-journey
        sensors stayed on the trip before; it now costs only the backfill.
        A refused link still signs out, and a rate limit is handed back for
        the caller to raise once the newest journey is kept.
        """
        try:
            older = await self.client.async_journeys(vin, token, pages - 2)
        except DataHubAuthError:
            raise
        except DataHubRateLimited as err:
            return [], err
        except DataHubError as err:
            _LOGGER.debug(
                "Data Hub older journeys for %s failed: %s", vehicle_label(vin), err
            )
            return [], None
        return list(older.get("items") or []), None

    def _journey_ended(self, vin: str, fix_time: datetime | None) -> None:
        """A fix arrived on the stream: read the journey it ended, shortly.

        Only for a fix that is news, and a repeat is told by its own time: the
        stream redelivers the last fix on every reconnect, hourly, stamped as
        before. Guessing from how soon after the held journey's end it came
        took a second trip ending minutes after the first for a repeat, at ten
        minutes and then at two, and never read it. The price is one read per
        car when the link starts, for the first fix it hears, which may be the
        redelivered one.
        """
        if fix_time is None or self.journey_access.get(vin, "").startswith("refused"):
            return
        if vin in self._journey_fix and fix_time <= self._journey_fix[vin]:
            return
        self._journey_fix[vin] = fix_time
        # Its own five minutes from its own fix, and a fresh retry with it.
        self._journeys_after_fix[vin] = (time.monotonic() + JOURNEY_SETTLE, True)
        self._journeys_wake.set()
        if self._journey_task is None or self._journey_task.done():
            self._journey_task = self.entry.async_create_background_task(
                self.hass, self._async_journeys_shortly(), f"{DOMAIN} journeys"
            )

    async def _async_journeys_shortly(self) -> None:
        """Read each waiting car when its own fix is five minutes old.

        One task for every car, sleeping until the earliest is due and then
        reading only the cars that are, so a fix that comes in during a wait
        keeps its full five minutes rather than riding the first fix's read
        early. A car whose read found nothing newer than its last journey is
        put back once, half an hour on: JLR had most likely not filed it yet.
        """
        while self._journeys_after_fix and not self.signed_out:
            # Not before a rate limit has passed, wherever it was met: a trip
            # five minutes into a 60-minute Retry-After was read straight
            # away. The car is read when it ends, rather than dropped.
            target = max(
                min(due for due, _ in self._journeys_after_fix.values()),
                self._rest_paused_until,
            )
            if not await self._wait_for_journeys(target):
                # A fix came in during the wait: work the deadlines out again.
                continue
            if self._rest_paused_until > target:
                # A limit set, or lengthened, while this slept: wait it out,
                # which costs the car none of its own retry.
                continue
            # Chosen by due time, not by the clock now: a fix that arrived
            # during the wait is due later and waits its own turn.
            ready = {
                vin: retry
                for vin, (due, retry) in self._journeys_after_fix.items()
                if due <= target
            }
            for vin in ready:
                del self._journeys_after_fix[vin]
            before = {vin: self.journeys.get(vin, {}).get("ended") for vin in ready}
            try:
                await self._async_read_journeys(set(ready))
            except DataHubAuthError as err:
                self._signed_out(err)
                return
            except DataHubRateLimited:
                # Back in line for when the limit has passed, once: a car met
                # by a second limit is left to the timer, as any other
                # failure is, rather than asking at every Retry-After.
                for vin, retry in ready.items():
                    if retry:
                        self._journeys_after_fix.setdefault(
                            vin, (self._rest_paused_until, False)
                        )
                continue
            except DataHubError as err:
                # The status loop's timer reads them later.
                _LOGGER.debug("Data Hub journeys after a fix failed: %s", err)
                continue
            for vin, retry in ready.items():
                found = self.journeys.get(vin, {}).get("ended") != before[vin]
                if found or not retry or vin in self._journeys_after_fix:
                    # Read it, or tried twice, or a newer fix has its own turn.
                    continue
                if self.journey_access.get(vin) != "permitted":
                    # Refused, and asked again daily: a retry naming the car
                    # would go round that. Failed in passing, and the timer
                    # has it.
                    continue
                self._journeys_after_fix[vin] = (
                    time.monotonic() + JOURNEY_UNFILED_RETRY,
                    False,
                )

    async def _wait_for_journeys(self, target: float) -> bool:
        """Wait until ``target``. False if a new fix cut the wait short."""
        self._journeys_wake.clear()
        sleeper = asyncio.ensure_future(
            self._pause(max(0.0, target - time.monotonic()))
        )
        waker = asyncio.ensure_future(self._journeys_wake.wait())
        try:
            await asyncio.wait({sleeper, waker}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (sleeper, waker):
                if not task.done():
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
        if sleeper.cancelled():
            return False
        sleeper.result()  # a failure in the wait is the caller's to see
        return True

    def _emit(self, vin: str) -> None:
        """Hand the car's current signals on, in the socket's shape.

        Not before the car's first REST snapshot. The stream and that read
        start together, and a streamed signal that won the race was handed on
        as the car's whole status: setup went ahead on one key and the prune
        deleted every entity it did not carry. What the stream sends first is
        kept, and goes out with the snapshot.
        """
        if self._on_status is None or vin not in self._read_in_full:
            return
        reported = self.reports.get(vin)
        values = current_values(self.signals[vin])
        # The times go with the values they belong to. Read from the link
        # instead, a REST answer that had moved them on while it waited for
        # the EV endpoint paired the held armed alarm with its disarm's time.
        self._on_status(
            vin,
            to_status(values, reported.isoformat() if reported else None),
            self._key_times(vin),
        )

    async def _async_read_status(self) -> set[str]:
        """Read every car's status. The cars whose status was adopted.

        ``answered`` is what the health timestamp means: JLR answered. A car
        whose EV read held its status back answered without being adopted, and
        the Refresh button must not call that a success.
        """
        token = await self._async_access_token()
        answered = False
        adopted: set[str] = set()
        for vin in self.vehicles:
            try:
                body = await self.client.async_status(vin, token)
            except DataHubForbidden as err:
                _LOGGER.debug("Data Hub status for %s: %s", vehicle_label(vin), err)
                self._status_refused.add(vin)
                continue
            self._status_refused.discard(vin)
            answered = True
            self._merge(vin, body)
            if not await self._async_read_ev(vin, token):
                continue
            self._read_in_full.add(vin)
            adopted.add(vin)
            _LOGGER.debug(
                "Data Hub status for %s: reported %s, %d signals",
                vehicle_label(vin),
                self.reports.get(vin),
                len(self.signals.get(vin, {})),
            )
            self._emit(vin)
        if answered:
            self._status_ok_at = time.monotonic()
        self._set_issue(
            ISSUE_DATAHUB_STATUS_REFUSED,
            bool(self._status_refused),
            cars=self._car_names(self._status_refused),
        )
        self._check_certificate()
        self._notify()
        return adopted

    def _set_issue(self, issue: str, active: bool, **placeholders: str) -> None:
        """Raise or clear one of this link's repairs."""
        issue_id = f"{issue}_{self.entry.entry_id}"
        if not active:
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=issue,
            translation_placeholders={"title": self.entry.title, **placeholders},
        )

    def _car_names(self, vins: set[str]) -> str:
        """The cars as the owner knows them, for a repair to name."""
        registry = dr.async_get(self.hass)
        # The entry-scoped lookup where core has it; the identifiers one is
        # deprecated from 2026.10 and logs saying so.
        by_identifier = getattr(registry, "async_get_device_by_identifier", None)
        names = []
        for vin in vins:
            if by_identifier is not None:
                device = by_identifier((DOMAIN, vin), self.entry.entry_id)
            else:
                device = registry.async_get_device(identifiers={(DOMAIN, vin)})
            name = device and (device.name_by_user or device.name)
            names.append(name or vehicle_label(vin))
        return ", ".join(sorted(names))

    def _check_certificate(self) -> None:
        """Say when the client's certificate is close to running out.

        A year after linking JLR stop accepting it, and the link goes with
        it. Nothing on JLR's side warns, so this does, a month ahead.
        """
        certificate = self.entry.data[CONF_DATAHUB].get(DATAHUB_CERTIFICATE)
        try:
            expires = certificate_expiry(certificate)
        except (TypeError, ValueError):
            return
        self._set_issue(
            ISSUE_DATAHUB_CERTIFICATE,
            expires - dt_util.utcnow() < DATAHUB_RENEW_WITHIN,
            date=dt_util.as_local(expires).date().isoformat(),
        )

    def _merge(self, vin: str, body: dict[str, Any], *, battery: bool = False) -> None:
        """A REST answer's signals into what is held, newer values kept.

        ``battery`` marks the EV endpoint's answer. Its time says nothing of
        the car's status: counted as one, it made every status the stream then
        brought "no newer", and the stream never proved itself.
        """
        snapshot = _parse_time(body.get("timestamp"))
        signals = self.signals.setdefault(vin, {})
        flat = _flatten(body.get("Vehicle"), "Vehicle")
        for name, value in flat.items():
            if name == "Vehicle.VehicleIdentification.VIN":
                continue
            if name in _REST_DISTANCE_METRES and snapshot:
                # A null too: an older figure is not to come back over it.
                self._range(vin, name).read(snapshot, _finite(value))
                self._show_range(vin, name)
                continue
            held = signals.get(name, {})
            seen = held.get("time")
            # A value stamped later than this answer is newer.
            if seen and snapshot and seen > snapshot:
                continue
            # A newer answer that disagrees means the stream missed a change.
            if (
                seen
                and snapshot
                and snapshot > seen
                and not _same_value(held["value"], value)
            ):
                self._battery_streamed.get(vin, set()).discard(name)
            if name == _ODOMETER and _only_rounded_down(value, held.get("value")):
                # Rounded, so the car may be that much past REST's figure.
                signals[name] = {
                    "value": held["value"],
                    "time": snapshot,
                    "placed": value,
                    "slack": _MILE_METRES,
                }
                continue
            signals[name] = {"value": value, "time": snapshot}
        self._note_charge_beside(vin)
        if snapshot:
            self._note_report(vin, snapshot)
            if not battery:
                self._note_status_report(vin, snapshot)

    def _note_charge_beside(self, vin: str) -> None:
        """Keep, with the displayed charge, the true charge that goes with it.

        It is what a later true charge is measured against, to tell a car that
        has charged from the usual gap between the two. Never a true charge
        from well after the displayed one: a 55 streamed two hours late was
        paired with the 80 already read since, and shown over it.
        """
        held = self.signals.get(vin, {})
        shown, true = held.get(CHARGE_DISPLAYED), held.get(CHARGE_CURRENT)
        if not shown or not true or not shown["time"] or not true["time"]:
            return
        if not usable_battery(CHARGE_CURRENT, true["value"]):
            return
        if (true["time"] - shown["time"]).total_seconds() <= _CHARGE_TOGETHER:
            shown["beside"] = true["value"]

    async def _async_read_ev(self, vin: str, token: str) -> bool:
        """Battery and charging, from the endpoint that carries them.

        The status snapshot has none of it: JLR's catalog marks every traction
        battery signal stream-only, so a plug-in car read from REST alone had
        no charge, range or charging state until the stream delivered, and its
        battery entities were pruned as no longer reported. An owner on a
        Range Rover Sport plug-in hybrid reported exactly that.

        False holds the car's status back: the EV endpoint failed in passing
        and has never answered for this car, so whether it has a battery is
        not known, and a first status without one is what setup prunes the
        battery entities by. The next read tries again.
        """
        now = time.monotonic()
        if now < self._ev_due.get(vin, 0.0):
            return True
        try:
            body = await self.client.async_ev(vin, token)
        except (DataHubAuthError, DataHubRateLimited):
            raise
        except (DataHubForbidden, DataHubNotFound) as err:
            # What JLR answer for a car without a charge port. Only these:
            # a 500 once wrote a plug-in car off for a day.
            answer = f"refused: {err}"
            self._ev_due[vin] = now + EV_REFUSED_RETRY
        except DataHubError as err:
            failures = self._ev_failures.get(vin, 0) + 1
            self._ev_failures[vin] = failures
            if vin not in self.ev:
                self.ev_waiting[vin] = str(err)
            if failures == EV_FAILURES_BEFORE_WARNING and vin not in self.ev:
                _LOGGER.warning(
                    "Data Hub EV data for %s has failed %d times (%s). Its status "
                    "is held back until that endpoint answers, because a first "
                    "status without battery data would delete the car's battery "
                    "entities and their history",
                    vehicle_label(vin),
                    failures,
                    err,
                )
            else:
                _LOGGER.debug(
                    "Data Hub EV data for %s failed, trying again next read: %s",
                    vehicle_label(vin),
                    err,
                )
            return vin in self.ev
        else:
            self._merge(vin, body, battery=True)
            answer = "permitted"
            self._ev_due[vin] = 0.0
        self._ev_failures.pop(vin, None)
        self.ev_waiting.pop(vin, None)
        if answer != self.ev.get(vin):
            _LOGGER.debug("Data Hub EV data for %s: %s", vehicle_label(vin), answer)
        self.ev[vin] = answer
        self._note_allowed(vin, "ev", answer == "permitted")
        return True

    def _note_report(self, vin: str, when: datetime) -> bool:
        if vin not in self.reports or when > self.reports[vin]:
            self.reports[vin] = when
            return True
        return False

    def _note_status_report(self, vin: str, when: datetime) -> bool:
        if vin not in self._status_reports or when > self._status_reports[vin]:
            self._status_reports[vin] = when
            return True
        return False

    async def _async_stream_once(self) -> tuple[float, bool]:
        """One session. Returns how long it lasted, and whether it ran its length.

        One that did is renewed at once, and shows as connected meanwhile.
        """
        try:
            stream = await self.client.async_stream_token()
        except DataHubForbidden:
            if self.stream_enabled is not False:
                _LOGGER.info(
                    "Data Hub stream is not switched on for this client; turn it "
                    "on at data.jlr.com to receive updates as they happen"
                )
            self.stream_enabled = False
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"{ISSUE_DATAHUB_STREAM_OFF}_{self.entry.entry_id}",
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=ISSUE_DATAHUB_STREAM_OFF,
                translation_placeholders={"title": self.entry.title},
            )
            self._notify()
            return 0.0, False
        self.stream_enabled = True
        self._stream_categories = list(stream.categories)
        ir.async_delete_issue(
            self.hass, DOMAIN, f"{ISSUE_DATAHUB_STREAM_OFF}_{self.entry.entry_id}"
        )
        account = stream.account_id or self.account_id
        if not account:
            raise DataHubError("the stream token names no account")
        context: ssl.SSLContext = client_context()
        hosts = (self.broker,) if self.broker else BROKERS
        last_error: MqttError | None = None
        for host in hosts:
            # How this host's attempts ended: "refused" (it answered and
            # said no, so the other host would only refuse too) or
            # "unreachable" (try the other host).
            verdict = "refused"
            for login in self._logins():
                login_refused = False
                for shape, topics in self._topic_sets(account):
                    started = time.monotonic()
                    renewing = False
                    try:
                        reason = await run_session(
                            host=host,
                            port=login.port,
                            ssl_context=(
                                context
                                if login.port == BROKER_PORT
                                else await self._alpn()
                            ),
                            client_id=login.client_id(self.entry.entry_id, started),
                            username=login.username,
                            password=stream.access_token,
                            topics=topics,
                            on_message=self._on_message,
                            on_subscribed=partial(
                                self._on_subscribed, host, login, shape, topics
                            ),
                            on_refused=self._on_refused,
                            max_seconds=SESSION_SECONDS,
                        )
                        # The reason as well as the time, which has connecting
                        # in it: a broker that hung up seconds before the limit
                        # looked like a full session, and was gone back to at
                        # once.
                        renewing = (
                            reason == TIME_LIMIT
                            and time.monotonic() - started >= SESSION_SECONDS
                        )
                    except MqttDropped as err:
                        last_error = err
                        self.stats["last_rejection"] = f"{login.label}, {shape}: {err}"
                        _LOGGER.debug(
                            "Data Hub broker %s, %s, %s: %s",
                            host,
                            login.label,
                            shape,
                            err,
                        )
                        if err.stage == SUBSCRIPTION_STAGE:
                            # The login was accepted; only the topics were
                            # not. Keep this login, try the next layout.
                            self._accepted = login
                            for vin in _ev_topic_cars(topics):
                                self._ev_topic_due[vin] = (
                                    time.monotonic() + EV_REFUSED_RETRY
                                )
                            continue
                        login_refused = True
                        break
                    except MqttRejected as err:
                        last_error = err
                        self.stats["last_rejection"] = f"{login.label}: {err}"
                        _LOGGER.debug(
                            "Data Hub broker %s, %s: %s", host, login.label, err
                        )
                        login_refused = True
                        break
                    except MqttError as err:
                        last_error = err
                        if self.broker:
                            raise
                        _LOGGER.debug("Data Hub broker %s: %s", host, err)
                        verdict = "unreachable"
                        break
                    finally:
                        # Left on schedule, the next session follows at once:
                        # the stream sensor read disconnected every hour for
                        # what is not an outage. _async_run says so if the
                        # renewal then fails.
                        if not renewing:
                            self._set_connected(False)
                    lasted = time.monotonic() - started
                    self.stats["last_session_seconds"] = round(lasted)
                    self.stats["last_session_end"] = reason
                    _LOGGER.debug(
                        "Data Hub stream session ended after %.0fs: %s", lasted, reason
                    )
                    return lasted, renewing
                if not login_refused:
                    # Either every layout failed with a login the broker
                    # accepted, so another login could only do worse, or the
                    # host was unreachable.
                    break
            if verdict == "refused":
                # Turned down by a broker that answered: the other host would
                # only be more refusals for JLR to count.
                break
        assert last_error is not None
        raise last_error

    def _topic_sets(self, account: str) -> list[tuple[str, list[str]]]:
        """The topic layouts to subscribe with, best guess first.

        Measured in November 2026: the broker accepted a login and then hung
        up on the docs' own example filter, one ``…/vehicles/{vin}/#`` per car.
        The docs show the topic three ways in three places, and AWS IoT drops
        the whole connection when any filter in a subscription is not allowed,
        so each layout is its own connection, tried once, and the one that
        works is kept. Kept by what it is without "ev", so that a car whose EV
        endpoint answers later gets it at the next session.

        The layout is chosen afresh when JLR's answers on position change. One
        car refused had cost every car its position, and leaving that car out
        may be all it takes. And one that had worked with no car's position in
        it was kept as the layout with position: the first car allowed it was
        then asked for with nothing to fall back to, and a broker that refused
        it left the stream off for six hours.
        """
        layouts = self._all_topic_sets(account)
        position = set(self._position_cars())
        if position != self._shape_position:
            self._shape = None
        if self._shape is None:
            self._shape_position = position
            # With position left out for every car, the layouts with and
            # without it are the same, and a refusal would be asked for twice.
            distinct: list[tuple[str, list[str]]] = []
            for layout in layouts:
                if layout[1] not in [topics for _, topics in distinct]:
                    distinct.append(layout)
            return distinct
        base = _WITHOUT_EV.get(self._shape, self._shape)
        return [s for s in layouts if s[0] in (base, _WITH_EV.get(base))]

    def _ev_cars(self) -> list[str]:
        """The cars to ask the stream for battery data."""
        now = time.monotonic()
        return [
            v
            for v in self.vehicles
            if self._allowed.get(v, {}).get("ev")
            and self._ev_topic_due.get(v, 0.0) <= now
        ]

    def _position_cars(self) -> list[str]:
        """The cars to ask the stream for position: all but those refused it.

        A car JLR have not answered for yet is asked for, as every car was
        when the answer was not looked at.
        """
        return [
            v
            for v in self.vehicles
            if self._allowed.get(v, {}).get("position") is not False
        ]

    def _all_topic_sets(self, account: str) -> list[tuple[str, list[str]]]:
        vins = self.vehicles
        if not vins:
            return [("whole account", [f"account/{account}/#"])]
        ev = self._ev_cars()
        position = self._position_cars()

        def each(*categories: str, with_ev: bool = False) -> list[str]:
            return [
                f"account/{account}/vehicles/{v}/{category}"
                for v in vins
                for category in (*categories, *(("ev",) if with_ev else ()))
                if (category != "position" or v in position)
                and (category != "ev" or v in ev)
            ]

        # The ones that name exact categories go first: wildcards were measured
        # to cost a dropped connection, and every restart would pay for them
        # again. AWS IoT drops the connection over any filter it does not
        # allow, and a car not declared for location may be one, so position is
        # not asked for a car JLR refuse it for, and each layout with position
        # is followed by ones without. "ev" is asked only for a car whose EV
        # endpoint answers, and status and position without it comes before
        # status with it: a refused "ev" must not cost position.
        exact: list[tuple[str, list[str]]] = []
        for categories, label in (
            (("status", "position"), "each car, status and position"),
            (("status",), "each car, status"),
        ):
            if ev:
                exact.append((_WITH_EV[label], each(*categories, with_ev=True)))
            exact.append((label, each(*categories)))
        return [
            *exact,
            (
                "each car, all categories",
                [f"account/{account}/vehicles/{v}/#" for v in vins],
            ),
            (
                "each car, no category",
                [f"account/{account}/vehicles/{v}" for v in vins],
            ),
            ("whole account", [f"account/{account}/#"]),
            (
                "account id in capitals",
                [f"account/{account.upper()}/vehicles/{v}/#" for v in vins],
            ),
            ("first car only", [f"account/{account}/vehicles/{vins[0]}/#"]),
        ]

    def _logins(self) -> list[_Login]:
        """The ways of logging in to try, best guess first.

        The docs give a username and say to keep whatever client id a tool
        generates. The portal shows the username in capitals — but it shows
        that whole panel in capitals, the broker's hostname included — and AWS
        IoT policies commonly tie the client id to the identity. So four
        combinations, then the other port AWS IoT accepts a password on, each
        tried once until one works, after which only that one is used. The
        client id as both username and MQTT client id is the one that worked
        in November 2026, and leads.
        """
        if self._login is not None:
            return [self._login]
        if self._accepted is not None:
            return [self._accepted]
        issued = self.client.client_id
        # The one JLR's broker was measured to accept goes first. Second, it
        # cost a refused connection on every restart, since what worked is
        # only remembered for as long as Home Assistant is running.
        logins = [
            _Login(issued, own_id=True, label="username as issued, as client id"),
            _Login(issued, own_id=False, label="username as issued"),
        ]
        if issued.upper() != issued:
            logins += [
                _Login(issued.upper(), own_id=False, label="username in capitals"),
                _Login(
                    issued.upper(),
                    own_id=True,
                    label="username in capitals, as client id",
                ),
            ]
        logins.append(
            _Login(issued, own_id=False, label="port 443 with ALPN", port=ALPN_PORT)
        )
        return logins

    async def _alpn(self) -> ssl.SSLContext:
        """A context that asks for "mqtt" in the handshake, made once.

        Its own, not the shared client context: setting ALPN on that one
        would change every other TLS connection Home Assistant makes.
        """
        if self._alpn_context is None:

            def build() -> ssl.SSLContext:
                context = ssl.create_default_context()
                context.set_alpn_protocols(["mqtt"])
                return context

            self._alpn_context = await self.hass.async_add_executor_job(build)
        return self._alpn_context

    def _on_subscribed(
        self, host: str, login: _Login, shape: str, topics: list[str]
    ) -> None:
        if self.broker != host or self._login != login or self._shape != shape:
            _LOGGER.info(
                "Data Hub stream connected (%s, %s, %s)", host, login.label, shape
            )
        self.broker = host
        self._login = login
        self._shape = shape
        self._topics = topics
        # Accepted after all: it was position that had been refused.
        for vin in _ev_topic_cars(topics):
            self._ev_topic_due.pop(vin, None)
        self._came_back("stream")
        self.stats["sessions"] += 1
        self._set_connected(True)

    def _on_refused(self, refused: list[str]) -> None:
        """Filters the broker turned down while keeping the connection.

        Nothing is retried: the reads carry on at their rate for whatever does
        not arrive. They are only no longer listed as subscribed.
        """
        self._topics = [topic for topic in self._topics if topic not in refused]
        _LOGGER.debug(
            "Data Hub stream refused: %s",
            ", ".join(sorted({_category(topic) for topic in refused})),
        )

    def _on_message(self, topic: str, payload: bytes) -> None:
        self.stats["messages"] += 1
        self.stats["last_message"] = dt_util.utcnow().isoformat(timespec="seconds")
        # account/{account}/vehicles/{vin}/{category}
        parts = topic.split("/")
        vin = parts[3] if len(parts) > 3 and parts[2] == "vehicles" else None
        try:
            decoded = json.loads(payload)
        except ValueError:
            self._unread(parts[-1], "not JSON")
            return
        snapshot_held = vin in self._read_in_full
        changed = False
        # Not battery messages: "fresh" lets status reads go hourly, and a
        # parked car charging says nothing of its doors and tyres streaming.
        battery = parts[-1] == "ev"
        fresh = False
        moved = False
        placed = False
        for item in _stream_signals(decoded):
            if vin is None:
                continue
            name = item.get("name")
            when = _parse_time(item.get("timestamp"))
            if not isinstance(name, str):
                continue
            # Both spellings are read as the same signal, so they are held as
            # one: kept apart, a newer disarm under the full name lost to an
            # older armed reading under the short one, while its time was the
            # newer, and Central locking read locked on a disarmed car.
            if not name.startswith("Vehicle."):
                name = f"Vehicle.{name}"
            placed = True
            if when is None:
                self.stats["untimed"] += 1
                self.stats["untimed_format"] = _time_format(item.get("timestamp"))
            if name in _REST_DISTANCE_METRES:
                # Late or not: an older one still says which unit they are in.
                if item.get("unit"):
                    self.stats["units"][name] = str(item["unit"])
                if when and self._streamed_range(vin, name, item, when):
                    if self._note_report(vin, when):
                        changed = True
                    if not battery and self._note_status_report(vin, when):
                        fresh = True
                else:
                    self.stats["unconverted"] += 1
                continue
            held = self.signals.get(vin, {}).get(name, {}).get("time")
            if held and (when is None or when < held):
                # Delivered late: JLR send out of order. An "unlocked" from
                # an hour ago replaced a newer "locked" while the newer time
                # stayed on the car, which is a wrong reading made to look
                # current. A value the same age is taken; it is a redelivery.
                continue
            unit = item.get("unit")
            before = self.signals.get(vin, {}).get(name, {})
            if unit:
                self.stats["units"][name] = str(unit)
            value: Any = item.get("value")
            odometer_set: dict[str, Any] = {}
            if isinstance(value, float) and not math.isfinite(value):
                # NaN or an infinity, from text such as "NaN" or "1e400".
                # Not a reading of anything; the held value stands.
                value = _UNCONVERTIBLE
            elif name == _ODOMETER:
                last = self.signals.get(vin, {}).get(name, {})
                since = last.get("since", last.get("time"))
                elapsed = (when - since).total_seconds() if when and since else None
                placement = _place_odometer(
                    value,
                    last.get("placed", last.get("value")),
                    elapsed,
                    last.get("slack", 1.0),
                )
                if placement is None:
                    value = _UNCONVERTIBLE
                else:
                    value, scale, moved_on = placement
                    # Every reading that fits says where the car was at its
                    # time, so the speed check counts from here. One that
                    # confirms the held figure in whole kilometres or miles
                    # says only that the car is within one of them past it,
                    # and widens the allowance by that much instead: a
                    # precise kilometre on, two seconds after a whole-mile
                    # confirmation, was dropped as 1 km in two seconds.
                    # Left at REST's 09:00 instead, after a reading confirmed
                    # 1,001 km to the metre at 12:00, 1000 two seconds later
                    # passed as 1000 miles, 608 km on.
                    slack = scale
                    if not moved_on and scale != 1.0:
                        slack = max(scale, last.get("slack", 1.0))
                    odometer_set = {"since": when, "slack": slack}
                    if _only_rounded_down(value, last.get("value")):
                        odometer_set["placed"] = value
                        value = last["value"]
            else:
                value = _in_rest_units(name, value, unit)
            if value is _UNCONVERTIBLE:
                self.stats["unconverted"] += 1
                _LOGGER.debug(
                    "Data Hub %s %s not taken, in %s", vehicle_label(vin), name, unit
                )
                continue
            if name == _CHARGING_STATUS and when:
                if when == held and status_weight(value) < status_weight(
                    before["value"]
                ):
                    self._log_statuses(vin, before["value"], value)
                    continue
                if self._status_waits_for_another(vin, when, value, unit):
                    # Not shown yet, but the car did report.
                    if self._note_report(vin, when):
                        changed = True
                    if not battery and self._note_status_report(vin, when):
                        fresh = True
                    continue
            # A redelivery is the same reading, and keeps the true charge that
            # went with it: taken afresh it was paired with a newer REST one,
            # and put the old displayed charge back on show.
            beside = (
                {"beside": before["beside"]}
                if "beside" in before and before["time"] == when
                else {}
            )
            self.signals.setdefault(vin, {})[name] = {
                "value": value,
                "time": when,
                "unit": unit,
                **odometer_set,
                **beside,
            }
            # Only a reading taken, and newer than one held: not one dropped
            # above, and not a redelivery, which proves nothing.
            if (
                when
                and held
                and when > held
                and (
                    not any(name in pair for pair in _BATTERY_PAIRS)
                    or usable_battery(name, value)
                )
            ):
                self._battery_streamed.setdefault(vin, set()).add(name)
            if when and self._note_report(vin, when):
                changed = True
            if when and not battery and self._note_status_report(vin, when):
                fresh = True
            moved = moved or name in POSITION_SIGNALS
            _LOGGER.debug(
                "Data Hub %s %s at %s", vehicle_label(vin), name, item.get("timestamp")
            )
        if not placed:
            self._unread(parts[-1], _shape(decoded))
            return
        if vin is not None:
            self._note_charge_beside(vin)
        if fresh and snapshot_held:
            self.stats["fresh"] += 1
        if changed:
            self._notify()
        if vin is not None and vin in self.signals:
            self._emit(vin)
            if moved:
                self._emit_position(vin)

    def _status_waits_for_another(
        self, vin: str, when: datetime, value: Any, unit: Any
    ) -> bool:
        """Whether a charging status is held off show, for one that says more.

        One that says a car is off its cable, or nothing, where something else is
        on show. One of the same time that says more takes its place, and a state
        ends the wait. The same again is JLR sending it twice, and does not.
        """
        weight = status_weight(value)
        if waiting := self._status_waits.get((vin, when)):
            self._log_statuses(vin, waiting.value, value)
            if weight == 2:
                waiting.cancel()
                del self._status_waits[vin, when]
                return False
            if weight > status_weight(waiting.value):
                waiting.value = value
            return True
        # As it is shown, which may be worked out from the charging and plug
        # flags of a car that has sent no status: judged on the status alone, the
        # first not connected of one of those was shown at once.
        shown = to_status(current_values(self.signals.get(vin, {})), None)
        if weight in (2, status_weight(shown.get("EV_CHARGING_STATUS"))):
            return False
        wait = self._status_waits[vin, when] = _StatusWait(value, unit)
        wait.cancel = async_call_later(
            self.hass,
            OTHER_STATUS_SECONDS,
            partial(self._status_came_alone, vin, when),
        )
        return True

    @callback
    def _status_came_alone(self, vin: str, when: datetime, _: Any) -> None:
        """Nothing better followed, so it is taken, unless overtaken since."""
        wait = self._status_waits.pop((vin, when))
        signals = self.signals.setdefault(vin, {})
        held = signals.get(_CHARGING_STATUS, {})
        seen = held.get("time")
        # One of the same time only where it says as much: an UNKNOWN shown while
        # this waited kept a real unplugging from ever being shown.
        if seen and (
            seen > when
            or (
                seen == when
                and status_weight(held["value"]) >= status_weight(wait.value)
            )
        ):
            return
        signals[_CHARGING_STATUS] = {
            "value": wait.value,
            "time": when,
            "unit": wait.unit,
        }
        if seen and usable_battery(_CHARGING_STATUS, wait.value):
            self._battery_streamed.setdefault(vin, set()).add(_CHARGING_STATUS)
        self._emit(vin)

    @staticmethod
    def _log_statuses(vin: str, first: Any, second: Any) -> None:
        # Nothing else shows what a car that sends two has sent (#92).
        _LOGGER.debug(
            "Data Hub %s sent two charging statuses for one time: %s and %s",
            vehicle_label(vin),
            first,
            second,
        )

    def _range(self, vin: str, name: str) -> RangeLog:
        logs = self._ranges.setdefault(vin, {})
        if name not in logs:
            logs[name] = RangeLog(rate=name == _CHARGE_RATE)
        return logs[name]

    def _streamed_range(
        self, vin: str, name: str, item: dict[str, Any], when: datetime
    ) -> bool:
        """Take in a streamed range. True if it is the one to show.

        A label of km may mean miles, and so may none. Any other has not been
        wrong. What is not a number says nothing, and is left out.

        One that would be shown in a unit learned earlier is shown only once
        there has been time for the same one in the other unit to follow.
        """
        unit, value = item.get("unit"), item.get("value")
        doubtful = not unit or _labelled_km(unit)
        number = _finite(value if doubtful else _in_rest_units(name, value, unit))
        if number is None:
            return False
        log = self._range(vin, name)
        # A redelivery has had its wait: waiting again took it off show.
        new = doubtful and not log.has_streamed(when)
        (log.streamed if doubtful else log.labelled)(when, number)
        shown = log.shown()
        alone = log.is_alone(when)
        if new and alone:
            log.hold(when)
            self._range_waits[vin, name, when] = async_call_later(
                self.hass,
                OTHER_UNIT_SECONDS,
                partial(self._range_came_alone, vin, name, when),
            )
        elif not alone and (cancel := self._range_waits.pop((vin, name, when), None)):
            # Another has come. Not the same one again, which says nothing.
            cancel()
            log.release(when)
        self._show_range(vin, name)
        return shown is not None and shown[1] == when

    @callback
    def _range_came_alone(self, vin: str, name: str, when: datetime, _: Any) -> None:
        """No other unit followed, so it is shown in the one learned."""
        self._range_waits.pop((vin, name, when), None)
        self._range(vin, name).release(when)
        before = self.signals.get(vin, {}).get(name)
        self._show_range(vin, name)
        if self.signals.get(vin, {}).get(name) != before:
            self._emit(vin)

    def _show_range(self, vin: str, name: str) -> None:
        """Hold the figure the log says to show, or none if it has none.

        One shown before may have been set aside since: of two for one time,
        the first stayed on show.
        """
        signals = self.signals.setdefault(vin, {})
        if (shown := self._range(vin, name).shown()) is None:
            # An answer with no time never went into the log, and stays.
            if signals.get(name, {}).get("time"):
                del signals[name]
            return
        km, when = shown
        signals[name] = {
            "value": int(km) if km is not None and km.is_integer() else km,
            "time": when,
        }

    def _unread(self, category: str, shape: str) -> None:
        self.stats["unread"] += 1
        self.stats["unread_shape"] = shape
        _LOGGER.debug("Data Hub message on %s not read: %s", category, shape)

    def _emit_position(self, vin: str) -> None:
        """Hand on a fix the stream delivered, once both halves agree.

        Latitude and longitude are separate signals, and may come in separate
        messages; a new latitude paired with the last fix's longitude would be
        a place the car never was. They are one reading, so they carry one
        time, and a fix is handed on only when the two times match.
        """
        if self._on_position is None:
            return
        held = self.signals[vin]
        latitude, longitude = held.get(LATITUDE), held.get(LONGITUDE)
        if latitude is None or longitude is None:
            return
        if latitude["time"] != longitude["time"]:
            return
        when = latitude["time"]
        values = {name: entry["value"] for name, entry in held.items()}
        position = signals_to_position(values, when.isoformat() if when else None)
        if position is not None:
            self._on_position(vin, position)
            self._journey_ended(vin, when)

    # -- reporting --------------------------------------------------------

    def _key_times(self, vin: str) -> dict[str, datetime]:
        """When the car sent the reading behind each status key, by its clock.

        The newest of the signals named for a key; a key with none timed is
        left out.
        """
        times: dict[str, datetime] = {}
        for name, entry in self.signals.get(vin, {}).items():
            key = RENAMES.get(name.removeprefix("Vehicle."))
            when = entry.get("time")
            if key is None or when is None:
                continue
            if key not in times or when > times[key]:
                times[key] = when
        return times

    def _categories(self, vin: str) -> list[str]:
        """What is subscribed for a car, categories only."""
        return sorted(
            {
                _category(topic)
                for topic in self._topics
                if topic.split("/")[2] != "vehicles" or topic.split("/")[3] == vin
            }
        )

    def diagnostics(self) -> dict[str, Any]:
        """What the link has seen, without identifiers.

        And without values, but for the ranges: a figure is what tells miles
        from kilometres.
        """
        return {
            "connected": self.connected,
            "signed_out": self.signed_out,
            "stream_enabled": self.stream_enabled,
            "healthy": self.healthy,
            "location": {vehicle_label(v): a for v, a in self.location.items()},
            "ev": {vehicle_label(v): a for v, a in self.ev.items()},
            "journeys": {vehicle_label(v): a for v, a in self.journey_access.items()},
            "broker": self.broker,
            "login": self._login.label if self._login else None,
            "accepted_login": self._accepted.label if self._accepted else None,
            "topics": self._shape,
            "stream_categories": self._stream_categories,
            "stats": dict(self.stats),
            # The X-RateLimit-* headers last seen. None: JLR have never sent one.
            "rate_limit": (
                dict(self.client.rate_limit) if self.client.rate_limit else None
            ),
            "vehicles": {
                vehicle_label(vin): {
                    "last_report": self.reports.get(vin),
                    "topics": self._categories(vin),
                    "battery_streamed": self._battery_streams(vin),
                    # Which unit the stream sends each range in, where the
                    # car has sent any: "unknown" until REST has said, "both"
                    # where each comes in km and again in miles.
                    "range_units": {
                        name: (
                            "both"
                            if log.in_both
                            else {True: "miles", False: "km", None: "unknown"}[
                                log.in_miles
                            ]
                        )
                        for name, log in sorted(self._ranges.get(vin, {}).items())
                        if log.in_both or log.in_miles is not None or log.unsettled
                    },
                    # And what that was judged from, the times above all: only
                    # a streamed one and a read of the same second say.
                    "range_reports": {
                        name: log.latest()
                        for name, log in sorted(self._ranges.get(vin, {}).items())
                    },
                    # The latest fix's time on its own key: under the signal
                    # names it is redacted with the coordinates it belongs to.
                    "fix_time": self.signals.get(vin, {}).get(LATITUDE, {}).get("time"),
                    "last_journey_end": self.journeys.get(vin, {}).get("ended"),
                    "journey_shape": self.journeys.get(vin, {}).get("shape"),
                    "signals": {
                        name: entry.get("time")
                        for name, entry in sorted(self.signals.get(vin, {}).items())
                    },
                }
                for vin in self.vehicles
            },
        }
