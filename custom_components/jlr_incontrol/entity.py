"""Shared entities for JLR InControl."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import JlrCoordinator

_LOGGER = logging.getLogger(__name__)


def async_add_vehicle_entities(
    entry: ConfigEntry,
    platform: Platform,
    coordinator: JlrCoordinator,
    async_add_entities: Callable[[Sequence[Entity]], None],
    build: Callable[[str], Sequence[Entity]],
    possible: Callable[[str], Sequence[Entity]] | None = None,
    protected: Callable[[str], set[str]] | None = None,
) -> None:
    """Create entities per vehicle, now and whenever a new one turns up.

    Platforms used to run exactly once, at setup. A car added to the account
    afterwards was picked up by housekeeping and read, and
    its data then arrived for entities that had never been created — so it
    stayed invisible until the user reloaded the integration.

    Sequence rather than list in the callback's return: list is invariant, so
    a platform returning its own entity type would not satisfy list[Entity].

    A vehicle counts as done only once it has actually produced entities. That
    matters because most of them are gated on the status keys a given model
    reports, so a car whose first snapshot has not landed yet builds nothing
    and is simply reconsidered on the next update, rather than being marked
    done and left with no sensors at all.

    ``build`` decides what a car is given, on what it reports and what JLR say
    it is. ``possible`` is everything the platform can still make, whatever the
    car, and what of that is already registered is kept: the registry is the
    record of what the car was once seen to have. Judging it again on each
    restart would delete sensors, names and settings with them, for a reading
    null or left out of one answer, or for JLR's word on what the car burns,
    which was wrong of a diesel Range Rover.
    """
    built: set[str] = set()
    registry = er.async_get(coordinator.hass)

    @callback
    def _add_missing() -> None:
        fresh: list[Entity] = []
        for vin in coordinator.data.get("vehicles", {}):
            if vin in built:
                continue
            entities = list(build(vin))
            if entities:
                built.add(vin)
                have = {entity.unique_id for entity in entities}
                entities.extend(
                    entity
                    for entity in (possible(vin) if possible else ())
                    if entity.unique_id not in have
                    and entity.unique_id
                    and registry.async_get_entity_id(platform, DOMAIN, entity.unique_id)
                )
                _prune(
                    coordinator,
                    entry,
                    platform,
                    vin,
                    entities,
                    protected(vin) if protected else set(),
                )
                fresh.extend(entities)
        if fresh:
            async_add_entities(fresh)

    _add_missing()
    entry.async_on_unload(coordinator.async_add_listener(_add_missing))


@callback
def _prune(
    coordinator: JlrCoordinator,
    entry: ConfigEntry,
    platform: Platform,
    vin: str,
    entities: Sequence[Entity],
    protected: set[str],
) -> None:
    """Delete registry entries nothing can fill any more.

    An entity a previous version created and this one cannot is left in the
    registry, where it shows up forever as a greyed-out `restored` entity that
    will never take a value again.

    Only that. Until 3.0.2 this also deleted what the car's latest status left
    out and what its details seemed to rule out, and neither can be relied on.
    An entity a car does not need is untidy and can be disabled; one deleted in
    error does not come back as it was.

    ``protected`` are ids made elsewhere, after this has run. And only ever
    called for a vehicle that has just produced entities, so a car whose
    snapshot has not landed yet is left completely alone.
    """
    keep = {entity.unique_id for entity in entities} | protected
    registry = er.async_get(coordinator.hass)
    prefix = f"{vin}_"
    for registered in er.async_entries_for_config_entry(registry, entry.entry_id):
        if registered.domain != platform or registered.unique_id in keep:
            continue
        if not registered.unique_id.startswith(prefix):
            continue
        _LOGGER.info("Removing %s: nothing provides it any more", registered.entity_id)
        registry.async_remove(registered.entity_id)


def is_electric(attributes: dict[str, Any]) -> bool:
    """Return True when the vehicle is a pure BEV."""
    return str(attributes.get("fuelType", "")).lower() == "electric"


def has_no_engine(attributes: dict[str, Any], status: dict[str, Any]) -> bool:
    """True for a car with nothing to burn, on its fuel type or its readings.

    The Data Hub's fuel type can be null (a Defender's was), and an I-Pace on
    the Data Hub showed a fuel-fired heater it does not have. With no fuel
    type, a car that reports a battery charge and no fuel level is taken as
    electric; a plug-in hybrid reports both.
    """
    if is_electric(attributes):
        return True
    if attributes.get("fuelType"):
        return False
    return "EV_STATE_OF_CHARGE" in status and "FUEL_LEVEL_PERC" not in status


def is_not_diesel(attributes: dict[str, Any], status: dict[str, Any]) -> bool:
    """True only when the car is known to burn something other than diesel.

    For AdBlue, which only a diesel has. Petrol cars still send its keys, so
    presence alone put an AdBlue range on a petrol car. A car whose fuel type
    is not known keeps them: hiding a diesel's warnings on a guess is worse
    than a petrol car showing an AdBlue reading it does not need.

    The car's own AdBlue outranks the fuel type. The Data Hub called a 2019
    Range Rover SDV8 petrol while it counted down 8400 km to its AdBlue
    service, and 2.0.0 hid that diesel's AdBlue on JLR's word.
    """
    fuel = str(attributes.get("fuelType") or "").lower()
    if not fuel or "diesel" in fuel:
        return False
    try:
        counting_down = float(
            status.get("EXT_EXHAUST_FLUID_DISTANCE_TO_SERVICE_KM", "")
        )
    except (TypeError, ValueError):
        counting_down = 0.0
    return counting_down <= 0


def is_convertible(attributes: dict[str, Any]) -> bool:
    """True only when the body type says soft-top.

    Every car reports the convertible roof key, hard-tops included, so its
    presence means nothing. Only the Data Hub's vehicle details carry a body
    type; a car without one has never had this entity and does not gain it.
    """
    body = str(attributes.get("bodyType") or "").lower()
    return any(word in body for word in ("convertible", "cabrio"))


def is_electrified(attributes: dict[str, Any], status: dict[str, Any]) -> bool:
    """True for anything with a charge port (BEV or plug-in hybrid).

    ICE cars still report several EV_* status keys with UNKNOWN sentinels
    (seen live on a diesel L460, including EV_CHARGING_STATUS), so key
    presence alone would create phantom EV entities. EV_STATE_OF_CHARGE is
    the one key verified absent on ICE and present on real EVs — use its
    presence as the fallback discriminator for unexpected fuelType strings.
    """
    fuel = str(attributes.get("fuelType", "")).lower()
    if "electric" in fuel or "hybrid" in fuel:
        return True
    return "EV_STATE_OF_CHARGE" in status


class JlrVehicleEntity(CoordinatorEntity[JlrCoordinator]):
    """Base entity bound to a single vehicle (by VIN)."""

    _attr_has_entity_name = True

    # Whether this entity's value stops meaning anything when the link has not
    # read successfully for hours. Most readings do. A location carries its own
    # age (position_trusted) and an action needs no reading at all, so those
    # set this False rather than inheriting a dependency they do not have.
    _requires_telemetry = True

    def __init__(self, coordinator: JlrCoordinator, vin: str) -> None:
        super().__init__(coordinator)
        self._vin = vin

    @property
    def _vehicle(self) -> dict[str, Any]:
        vehicle: dict[str, Any] = self.coordinator.data.get("vehicles", {}).get(
            self._vin, {}
        )
        return vehicle

    @property
    def _attributes(self) -> dict[str, Any]:
        attributes: dict[str, Any] = self._vehicle.get("attributes", {})
        return attributes

    @property
    def is_electric(self) -> bool:
        """Whether this vehicle is a pure BEV."""
        return is_electric(self._attributes)

    @property
    def _position(self) -> dict[str, Any]:
        position: dict[str, Any] = self._vehicle.get("position", {})
        return position

    def _status_value(self, key: str) -> Any:
        """Read a value from the flattened vehicle status dict."""
        return self._vehicle.get("status", {}).get(key)

    @property
    def available(self) -> bool:
        """Available while the vehicle is known and this entity's source is up.

        The coordinator's own success flag only covers housekeeping, which
        keeps succeeding while status reads fail — so it is not on its own a
        statement about whether these values mean anything.

        Not every entity needs the link healthy. Requiring it for all of them
        once hid a location fetched minutes earlier, and greyed out the
        refresh button at the moment someone would reach for it. Location's
        honesty signal is ``position_trusted``, about the age of the fix.
        """
        if not super().available:
            return False
        if self._vin not in self.coordinator.data.get("vehicles", {}):
            return False
        return self.coordinator.telemetry_ok or not self._requires_telemetry

    @property
    def device_info(self) -> DeviceInfo:
        attrs = self._attributes
        # The brand comes from the VIN when the endpoint that knows better is
        # blocked, so it is safe to lean on; the model often is not there.
        brand = attrs.get("vehicleBrand") or "Vehicle"
        model = attrs.get("vehicleType") or attrs.get("model")
        # Two cars on one account would otherwise both be called "Land Rover".
        # The VIN's last four is how the V5C and JLR's own app shorten it.
        name = attrs.get("nickname") or model or f"{brand} {self._vin[-4:]}"
        return DeviceInfo(
            identifiers={(DOMAIN, self._vin)},
            manufacturer=brand,
            model=model,
            name=name,
            serial_number=self._vin,
        )


class JlrDataHubEntity(JlrVehicleEntity):
    """An entity about the Data Hub link itself rather than a reading.

    Still a coordinator entity, for the device and for the vehicle list; its
    values come from the link, which tells it when they change.
    """

    _requires_telemetry = False

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        link = self.coordinator.datahub
        if link is not None:
            self.async_on_remove(link.async_add_listener(self.async_write_ha_state))
