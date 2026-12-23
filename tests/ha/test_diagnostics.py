"""A diagnostics download gets pasted into a public GitHub issue.

One already has, carrying a reporter's VIN. Everything leaving here is
scrubbed as a whole structure rather than by a list of field names — the list
was tried, it named ``imei`` and ``serialNumber`` while the payload calls them
``TU_STATUS_IMEI`` and ``TU_STATUS_SERIAL_NUMBER``, and a permanent hardware
identifier shipped in clear in every download for as long as that lasted.
"""

from __future__ import annotations

import asyncio
import json

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from doubles import KEPT, REGISTRATION, Doubles, FakeDataHub  # noqa: E402
from homeassistant.core import HomeAssistant  # noqa: E402
from pytest_homeassistant_custom_component.common import (  # noqa: E402
    MockConfigEntry,
)

from custom_components.jlr_incontrol import datahub_link  # noqa: E402
from custom_components.jlr_incontrol.diagnostics import (  # noqa: E402
    async_get_config_entry_diagnostics,
)
from custom_components.jlr_incontrol.redact import vehicle_label  # noqa: E402


async def dump(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    """The whole download as text, which is how it reaches an issue."""
    return json.dumps(await async_get_config_entry_diagnostics(hass, entry))


class TestNothingIdentifyingGetsOut:
    @pytest.mark.parametrize(
        "secret",
        [
            KEPT,
            "356938035643809",
            "TU-000-111-222",
            REGISTRATION,
        ],
        ids=["vin", "imei", "tu-serial", "registration"],
    )
    async def test_it_is_not_in_the_download(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        loaded: Doubles,
        secret: str,
    ) -> None:
        assert secret not in await dump(hass, entry)

    async def test_the_vin_is_not_a_key_either(
        self, hass: HomeAssistant, entry: MockConfigEntry, loaded: Doubles
    ) -> None:
        # The first leak was in key position: a map keyed by VIN, so the
        # redaction applied to everything under it never saw them.
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        assert KEPT not in diagnostics["vehicles"]
        assert KEPT not in json.dumps(diagnostics)

    async def test_nor_is_what_the_owner_calls_the_car(
        self, hass: HomeAssistant, entry: MockConfigEntry, loaded: Doubles
    ) -> None:
        # An entry that began on 2.x still holds the portal's nickname.
        (vehicle,) = entry.runtime_data.data["vehicles"].values()
        vehicle["attributes"]["nickname"] = "Sam's car"
        assert "Sam's car" not in await dump(hass, entry)

    async def test_nor_are_the_account_and_the_car_quoted_in_an_error(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        loaded: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        settings = {"account_id": "acct-778899", "client_id": "client-112233"}
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "datahub": settings}
        )
        error = f"acct-778899 client-112233 {KEPT.lower()} {REGISTRATION} refused"
        monkeypatch.setattr(
            entry.runtime_data.datahub,
            "diagnostics",
            lambda: {"stats": {"last_error": error}},
        )
        text = await dump(hass, entry)
        for secret in (*settings.values(), KEPT.lower(), REGISTRATION):
            assert secret not in text
        assert "refused" in text

    async def test_nor_is_a_plate_of_two_characters(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        loaded: Doubles,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        (vehicle,) = entry.runtime_data.data["vehicles"].values()
        vehicle["attributes"]["registrationNumber"] = "A1"
        monkeypatch.setattr(
            entry.runtime_data.datahub,
            "diagnostics",
            lambda: {"stats": {"last_error": "No match for A1 today, code A12"}},
        )
        found = await async_get_config_entry_diagnostics(hass, entry)
        assert found["datahub"]["stats"]["last_error"] == (
            "No match for **REDACTED** today, code A12"
        )

    async def test_the_label_is_the_same_after_a_restart(
        self, hass: HomeAssistant, entry: MockConfigEntry, loaded: Doubles
    ) -> None:
        before = vehicle_label(KEPT)
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert vehicle_label(KEPT) == before

    async def test_one_car_is_still_followable_through_the_dump(
        self, hass: HomeAssistant, entry: MockConfigEntry, loaded: Doubles
    ) -> None:
        # A stable label, not a random one: the point of the download is being
        # able to follow a single vehicle through it.
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        (label,) = diagnostics["vehicles"]
        assert label.startswith("vehicle_")


class TestItIsStillWorthDownloading:
    async def test_it_says_where_the_data_came_from(
        self, hass: HomeAssistant, entry: MockConfigEntry, loaded: Doubles
    ) -> None:
        # Without this a dump of empty vehicles looks the same whether the
        # link is down, the car is, or the entry is waiting to be linked.
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        assert diagnostics["source"] == {
            "waiting_for_datahub": False,
            "trusted": True,
            "vehicles": 1,
        }
        assert diagnostics["datahub"] == {"connected": True, "healthy": True}

    async def test_the_status_that_is_not_identifying_survives(
        self, hass: HomeAssistant, entry: MockConfigEntry, loaded: Doubles
    ) -> None:
        diagnostics = await async_get_config_entry_diagnostics(hass, entry)
        (vehicle,) = diagnostics["vehicles"].values()
        assert vehicle["status"]["ODOMETER"] == "123456"
        assert vehicle["attributes"]["vehicleBrand"] == "Jaguar"

    @pytest.mark.parametrize(
        "sent",
        [
            None,
            # Made-up values: a reset in epoch seconds, then in milliseconds,
            # which redaction must leave readable.
            {"limit": "100", "remaining": "99", "reset": "1800000000"},
            {"reset": "1800000000000"},
        ],
        ids=["never-sent", "seconds", "milliseconds"],
    )
    async def test_the_rate_limit_headers_come_through(
        self,
        hass: HomeAssistant,
        entry: MockConfigEntry,
        doubles: Doubles,
        monkeypatch: pytest.MonkeyPatch,
        sent: dict[str, str] | None,
    ) -> None:
        # The real link over the fake client: the fake link answers its own.
        monkeypatch.setattr(
            "custom_components.jlr_incontrol.coordinator.DataHubLink",
            datahub_link.DataHubLink,
        )
        monkeypatch.setattr(
            datahub_link, "DataHubClient", doubles.builder("datahub", FakeDataHub)
        )

        async def parked(**kwargs: object) -> str:
            await asyncio.Event().wait()
            return "unreachable"

        monkeypatch.setattr(datahub_link, "run_session", parked)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        entry.runtime_data.datahub.client.rate_limit = sent
        found = await async_get_config_entry_diagnostics(hass, entry)
        assert found["datahub"]["rate_limit"] == sent
        assert await hass.config_entries.async_unload(entry.entry_id)
