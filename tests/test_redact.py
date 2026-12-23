"""Nothing identifying may reach a log or a diagnostics download.

These are regression tests for a real leak: a reporter's VIN reached a public
issue because a debug line printed it and the maintainer asked for the log, and
the telematics IMEI shipped in clear in every diagnostics download because the
redaction named ``imei`` while the payload calls it ``TU_STATUS_IMEI``.
"""

from __future__ import annotations

import json
from hashlib import sha256

import pytest
from jlr import redact
from jlr.redact import (
    REDACTED,
    scrub,
    scrub_known,
    scrub_text,
    set_label_key,
    vehicle_label,
)

VIN = "SALEA6AU6P2152296"
OTHER_VIN = "SADHA2B14M1617505"


class TestVehicleLabel:
    @pytest.fixture(autouse=True)
    def fixed_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Random until setup, and a label can end in a VIN's digits by chance.
        monkeypatch.setattr(redact, "_label_key", b"a key for these tests")

    def test_is_stable_for_a_car(self) -> None:
        assert vehicle_label(VIN) == vehicle_label(VIN)

    def test_distinguishes_cars(self) -> None:
        assert vehicle_label(VIN) != vehicle_label(OTHER_VIN)

    def test_does_not_contain_the_vin_or_any_part_of_it(self) -> None:
        label = vehicle_label(VIN)
        assert VIN not in label
        # Not even the tail, which is the serial and narrows a car a long way
        # when the make and model are sitting next to it.
        assert VIN[-4:] not in label
        assert VIN[-6:] not in label

    def test_cannot_be_found_by_trying_vins(self) -> None:
        # A plain digest could: the model and year beside it leave a serial
        # number to guess.
        assert vehicle_label(VIN) != (f"vehicle_{sha256(VIN.encode()).hexdigest()[:6]}")

    def test_is_the_installation_s_own(self) -> None:
        set_label_key("one")
        first = vehicle_label(VIN)
        set_label_key("two")
        assert vehicle_label(VIN) != first
        set_label_key("one")
        assert vehicle_label(VIN) == first

    def test_survives_a_missing_vin(self) -> None:
        assert vehicle_label("") == "vehicle_unknown"


class TestSensitiveKeys:
    def test_redacts_the_names_the_payload_actually_uses(self) -> None:
        # The exact keys that defeated the previous field-name approach.
        payload = {
            "vin": VIN,
            "fullVin": VIN,
            "TU_STATUS_IMEI": "359972461763135",
            "TU_STATUS_SERIAL_NUMBER": "207VIHJB69057",
            "registrationNumber": "AB12 CDE",
            "serial_number": "abc",
            "latitude": 51.5,
            "longitude": -0.1,
            "portal_id": "ENC123",
            "nickname": "Sam's car",
            "LicensePlate": "AB12 CDE",
            "colour": "Fuji White",
            "firstName": "Sam",
            "homeAddress": "1 High Street",
        }
        assert all(value == REDACTED for value in scrub(payload).values())

    def test_redacts_credentials_wherever_they_appear(self) -> None:
        scrubbed = scrub(
            {
                "refresh_token": "t",
                "sso_cookies": {"SSOSession": "s"},
                "Authorization": "Bearer x",
                "password": "hunter2",
            }
        )
        assert all(value == REDACTED for value in scrubbed.values())

    def test_leaves_ordinary_telemetry_alone(self) -> None:
        # A substring rule would redact IS_DRIVING because it contains "VIN".
        payload = {
            "IS_DRIVING": "TRUE",
            "BATTERY_STATUS": "BATTERY_1_1",
            "DOOR_IS_ALL_DOORS_LOCKED": "TRUE",
            "ODOMETER_MILES": "18513",
        }
        assert scrub(payload) == payload


class TestVinShapedText:
    def test_catches_a_vin_with_no_key_to_recognise(self) -> None:
        # An unrecognised message is logged whole precisely because its shape
        # is unknown; it must not carry a VIN while we work out what it is.
        assert VIN not in scrub_text(f"GET /vehicles/{VIN}/status -> 498")

    def test_recurses_through_nested_payloads(self) -> None:
        nested = {"a": [{"b": {"c": f"vehicle {VIN} refused"}}]}
        assert VIN not in json.dumps(scrub(nested))

    def test_leaves_values_that_only_look_long_alone(self) -> None:
        # 17 characters but not VIN-shaped: version strings keep their meaning.
        assert scrub_text("L8B2-70712-AAC") == "L8B2-70712-AAC"


class TestOwnerShapedText:
    def test_catches_an_email_address(self) -> None:
        assert scrub_text("no account for sam.x+jlr@example.co.uk.") == (
            f"no account for {REDACTED}."
        )

    def test_catches_a_pair_of_coordinates(self) -> None:
        assert scrub_text("at 51.50072, -0.12462 now") == f"at {REDACTED} now"

    @pytest.mark.parametrize("text", ["13.1", "3.0.3, 2026.12.3", "GET answered 404"])
    def test_leaves_other_numbers_alone(self, text: str) -> None:
        assert scrub_text(text) == text


class TestCoordinates:
    @pytest.mark.parametrize(
        "payload",
        [
            {"lat": 51.5, "lng": -0.12},
            {"startCoordinates": "51.5 -0.12"},
            {"error": "GET /near?lat=51.5&lon=-0.12 answered 500"},
            {"error": '{"latitude": 51.5, "longitude": -0.12}'},
        ],
    )
    def test_are_masked_however_they_are_written(self, payload: dict) -> None:
        text = json.dumps(scrub(payload))
        assert "51.5" not in text
        assert "0.12" not in text

    @pytest.mark.parametrize(
        "payload",
        [
            {"DOOR_BOOT_POSITION": "CLOSED"},
            {"Vehicle.Cabin.Door.Row1.DriverSide.Window.Position": "none"},
            {"location": {"vehicle_1a2b3c": "permitted"}},
            {"position_stale": False},
            {"Vehicle.CurrentLocation.Heading": 270},
            {"TYRE_FLAT": 0},
            {"note": "platform 12, flat 3"},
        ],
    )
    def test_what_only_sounds_like_one_is_left(self, payload: dict) -> None:
        assert scrub(payload) == payload


class TestKnownValues:
    def test_go_wherever_they_are(self) -> None:
        value = {"a": ["refused for ACC-778899"], "acc-778899": 1, "n": 2}
        assert scrub_known(value, ["ACC-778899"]) == {
            "a": [f"refused for {REDACTED}"],
            REDACTED: 1,
            "n": 2,
        }

    def test_the_longest_goes_first(self) -> None:
        assert scrub_known("acct-12345-eu", ["12345", "acct-12345-eu"]) == REDACTED

    @pytest.mark.parametrize(
        "text",
        ["No match for A1 today", "a1: not found", '{"plate":"A1"}', "for (A1)."],
    )
    def test_a_short_plate_goes_from_text(self, text: str) -> None:
        cleaned = scrub_known({"last_error": text}, ["A1"])["last_error"]
        assert "a1" not in cleaned.lower()
        assert REDACTED in cleaned

    @pytest.mark.parametrize(
        "text", ["code A12 for BA1 and DATA1", "no answer from A_A1", "A11 and 1A1"]
    )
    def test_a_short_plate_inside_a_word_is_left(self, text: str) -> None:
        assert scrub_known(text, ["A1"]) == text

    @pytest.mark.parametrize(
        "reading", ["23", "2.3", "23.5", "2026-12-23T10:23:00+00:00", "Tyre.23"]
    )
    def test_a_short_plate_does_not_take_a_reading(self, reading: str) -> None:
        # Two digits are a plate in places, and readings are text here.
        assert scrub_known({"TYRE": reading}, ["23"]) == {"TYRE": reading}

    def test_short_and_long_go_together(self) -> None:
        assert scrub_known("A1 on acct-12345", ["acct-12345", "A1"]) == (
            f"{REDACTED} on {REDACTED}"
        )

    @pytest.mark.parametrize(
        ("plate", "text", "expected"),
        [
            ("A1", "No match for A1 today", f"No match for {REDACTED} today"),
            ("A1", "plate=a1, refused", f"plate={REDACTED}, refused"),
            ("A1", "A1", REDACTED),
            ("51", "No match for 51 today", f"No match for {REDACTED} today"),
        ],
    )
    def test_takes_a_short_plate_as_a_word(
        self, plate: str, text: str, expected: str
    ) -> None:
        assert scrub_known({"error": text}, [plate]) == {"error": expected}

    @pytest.mark.parametrize(
        ("plate", "value"),
        [
            ("A1", "error BA1C at 0xA10, TYPE_A1_B"),
            ("A1", "3f2ca1"),
            ("51", {"EV_STATE_OF_CHARGE": "51", "at": "2026-11-07T09:51:00+00:00"}),
            ("51", "answered 510 after 1.5151 s"),
        ],
    )
    def test_leaves_the_same_characters_in_anything_else(
        self, plate: str, value: object
    ) -> None:
        assert scrub_known(value, [plate]) == value

    def test_one_missing_or_too_short_to_tell_takes_nothing(self) -> None:
        assert scrub_known({"model": "Range"}, [None, "", "ang"]) == {"model": "Range"}


class TestUuidShapedText:
    """The device id, which a key-based rule keeps missing.

    It is a uuid4 this integration generates for itself, and JLR hand it back
    in two places no suffix in the sensitive list matches: inside the STOMP
    topic a frame is addressed to, and under ``clientId`` in the token
    exchange. Neither is a key that names an identifier; both carry one.
    """

    DEVICE = "3f2c9a71-5d84-4c1e-9a30-6b7d8e5f4a21"

    def test_catches_a_device_id_embedded_in_a_topic(self) -> None:
        assert self.DEVICE not in scrub_text(f"/user/topic/DEVICE.{self.DEVICE}")

    def test_catches_a_device_id_under_an_unrecognised_key(self) -> None:
        # "clientId" normalises to CLIENTID, which ends in no sensitive
        # suffix — so before the shape rule this went out in full.
        assert self.DEVICE not in json.dumps(scrub({"clientId": self.DEVICE}))

    def test_leaves_ordinary_values_alone(self) -> None:
        assert scrub_text("KEY_REMOVED 2026-08-26T08:12:41.589Z") == (
            "KEY_REMOVED 2026-08-26T08:12:41.589Z"
        )


class TestDiagnosticsShape:
    def test_no_identifier_survives_a_realistic_dump(self) -> None:
        """The whole point: serialise a dump and grep it for the real values."""
        dump = scrub(
            {
                "telemetry": {"last_push": {VIN: "2026-09-01T22:00:31Z"}},
                "vehicles": {
                    vehicle_label(VIN): {
                        "attributes": {
                            "model": "Defender",
                            "nickname": "Sam's car",
                            "registrationNumber": "AB12 CDE",
                        },
                        "status": {
                            "TU_STATUS_IMEI": "359972461763135",
                            "TU_STATUS_SERIAL_NUMBER": "207VIHJB69057",
                            "ODOMETER_MILES": "18513",
                        },
                        "position": {"latitude": 51.5, "longitude": -0.1},
                    }
                },
            }
        )
        serialised = json.dumps(dump)
        for secret in (
            VIN,
            "Sam's car",
            "AB12 CDE",
            "359972461763135",
            "207VIHJB69057",
            "51.5",
            "-0.1",
        ):
            assert secret not in serialised, f"{secret} survived redaction"
        # And the dump is still worth having.
        assert "Defender" in serialised
        assert "18513" in serialised
