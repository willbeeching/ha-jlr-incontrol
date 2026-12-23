"""Keeping identifiers out of logs and diagnostics.

Both get pasted verbatim into public GitHub issues — one already carries a
reporter's VIN, copied from a debug line this integration wrote and asked them
for. So the rule here is that nothing which identifies a car, its telematics
unit or its owner may leave the process.

Key matching is by normalised *suffix* rather than substring. The payload names
the same thing three ways (``vin``, ``fullVin``, ``TU_STATUS_IMEI``), which a
fixed list of exact keys kept missing; a substring rule instead matches
``IS_DRIVING`` because it happens to contain "VIN".
"""

from __future__ import annotations

import hmac
import re
import secrets
from collections.abc import Iterable
from typing import Any

REDACTED = "**REDACTED**"

# Compared against the key upper-cased with separators removed, so vin,
# fullVin, serial_number, serialNumber and TU_STATUS_SERIAL_NUMBER all land on
# the same rule.
_SENSITIVE_SUFFIXES = (
    "VIN",
    "IMEI",
    "SERIALNUMBER",
    "REGISTRATIONNUMBER",
    "LATITUDE",
    "LONGITUDE",
    "PORTALID",
    # The account itself, and the identifiers JLR tie to it. An email address
    # is the person; the device and user ids are the account's handles.
    "USERNAME",
    "USERID",
    "DEVICEID",
    # The Data Hub's handles on the same account: the client an owner created
    # at data.jlr.com, and the account its stream topics are addressed to.
    "CLIENTID",
    "ACCOUNTID",
    # What the owner calls the car, which may be their name or its plate, and
    # the plate under the Data Hub's own name for it. An entry that began on
    # 2.x still holds the nickname, and it went out in every download.
    "NICKNAME",
    "LICENSEPLATE",
    # Beside the model and year it narrows a car down, and explains no fault.
    "COLOUR",
    "COLOR",
    # Who the owner is and where they live. JLR have not sent these; should
    # they start, the first download is not to be how anyone finds out.
    "FIRSTNAME",
    "LASTNAME",
    "SURNAME",
    "FULLNAME",
    "OWNERNAME",
    "PHONENUMBER",
    "ADDRESS",
    "POSTCODE",
    "POSTALCODE",
)
# These are unambiguous wherever they appear in a name.
_SENSITIVE_FRAGMENTS = (
    "PASSWORD",
    "TOKEN",
    "COOKIE",
    "AUTHORIZATION",
    "SECRET",
    "EMAIL",
    # The Data Hub link's key pair. The private key is the credential; the
    # certificate is public, but it is paired with this one account.
    "PRIVATEKEY",
    "CERTIFICATE",
    "COORDINATE",
)
# Short names for a coordinate, matched whole: as a suffix LAT is in FLAT.
_SENSITIVE_NAMES = frozenset(("LAT", "LON", "LNG", "LATLON", "LATLNG"))

# A VIN is exactly 17 characters and never uses I, O or Q — they are excluded
# from the standard so they cannot be misread as 1 and 0. Catching the shape
# means a VIN embedded in a URL or an error body is redacted too, not only one
# that happens to sit under a key we recognise.
_VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")

# The device id this integration invents for itself is a uuid4, and JLR echo
# it back in places a key-based rule cannot reach: inside the STOMP topic a
# frame is addressed to (``/user/topic/DEVICE.<uuid>``), and under ``clientId``
# in the token exchange, which is not a name any suffix above matches. Catching
# the shape covers both, and nothing this integration wants to read is a uuid.
_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)

# The same for an email address and a pair of coordinates, which an error body
# may quote back. Four decimals is about ten metres: a front door.
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_COORDINATES_RE = re.compile(r"-?\d{1,3}\.\d{4,}\s*,\s*-?\d{1,3}\.\d{4,}")
# One alone, by the name before it: a query string, or JSON quoted as text.
_COORDINATE_RE = re.compile(
    r"\b((?:lat|lon)(?:itude|gitude)?|lng)(\W{1,5}?)-?\d{1,3}(?:\.\d+)?\b",
    re.IGNORECASE,
)

# Shorter than this, a known value is as likely to be part of something else,
# and is taken out only as a word of its own.
_KNOWN_LENGTH = 5
# One of digits alone, only from text with more in it than one reading, time or
# name: a plate of two digits is also a tyre pressure, and a report's minutes.
_BARE_RE = re.compile(r"[\w.:+-]*")

# What vehicle labels are keyed with. Random until setup gives this
# installation's own, so that there is never a label without a key.
_label_key = secrets.token_bytes(32)


def set_label_key(key: str) -> None:
    """Key the vehicle labels to this installation, so they outlast a restart."""
    global _label_key
    _label_key = key.encode()


def vehicle_label(vin: str) -> str:
    """A stable, non-identifying name for a vehicle, for logs and diagnostics.

    A digest rather than the last few characters of the VIN: that tail is the
    serial, which narrows a car a long way when the make and model are sitting
    next to it. Being stable it still lets one car be followed across a log
    and a diagnostics dump.

    Keyed, because a plain digest of a VIN can be guessed: the model and year
    in the same dump leave little of it unknown but a six-digit serial, and
    trying them all takes seconds.
    """
    if not vin:
        return "vehicle_unknown"
    return f"vehicle_{hmac.new(_label_key, vin.encode(), 'sha256').hexdigest()[:6]}"


def _is_sensitive(key: Any) -> bool:
    """Whether a mapping key names something that must not be reported."""
    if not isinstance(key, str):
        return False
    normalised = "".join(c for c in key.upper() if c.isalnum())
    return (
        normalised in _SENSITIVE_NAMES
        or normalised.endswith(_SENSITIVE_SUFFIXES)
        or any(fragment in normalised for fragment in _SENSITIVE_FRAGMENTS)
    )


def scrub_text(text: str) -> str:
    """Replace anything shaped like an identifier in free text.

    That is a VIN, a uuid, an email address or a pair of coordinates.

    By shape, because the identifiers that have actually escaped did so
    embedded in a value — a URL, a topic name, an error body — where there is
    no key to match on.
    """
    for shape in (_VIN_RE, _UUID_RE, _EMAIL_RE, _COORDINATES_RE):
        text = shape.sub(REDACTED, text)
    return _COORDINATE_RE.sub(rf"\1\2{REDACTED}", text)


def scrub_known(value: Any, known: Iterable[Any]) -> Any:
    """Redact these exact values wherever they appear in a JSON-shaped value.

    For identifiers with no shape to go by, such as an account id or a plate,
    where they turn up under a key that does not name them: an error body.
    A plate can be two characters long, and those were once let through.
    """
    # Longest first, so that one inside another does not leave the rest of it.
    texts = sorted({str(k).strip() for k in known if k} - {""}, key=len, reverse=True)
    if not texts:
        return value
    long = [re.escape(t) for t in texts if len(t) >= _KNOWN_LENGTH]
    short = {
        t: rf"(?<!\w){re.escape(t)}(?!\w)" for t in texts if len(t) < _KNOWN_LENGTH
    }
    words = [pattern for t, pattern in short.items() if not t.isdigit()]
    digits = [pattern for t, pattern in short.items() if t.isdigit()]
    anywhere = (
        re.compile("|".join(long + words), re.IGNORECASE) if long + words else None
    )
    in_text = re.compile("|".join(digits)) if digits else None

    def clean(text: str) -> str:
        if anywhere:
            text = anywhere.sub(REDACTED, text)
        if in_text and not _BARE_RE.fullmatch(text):
            text = in_text.sub(REDACTED, text)
        return text

    def walk(item: Any) -> Any:
        if isinstance(item, dict):
            return {walk(k): walk(v) for k, v in item.items()}
        if isinstance(item, (list, tuple)):
            return [walk(i) for i in item]
        return clean(item) if isinstance(item, str) else item

    return walk(value)


def scrub(value: Any) -> Any:
    """Recursively redact identifiers from a JSON-shaped value.

    Applied to whole payloads rather than named fields, because the shape of
    what JLR sends is not ours to predict: an unrecognised message logged to
    find out what it is must not carry a VIN while we look.
    """
    if isinstance(value, dict):
        # Keys as well as values. A VIN in key position is precisely how the
        # first leak happened: ``last_push`` was keyed by VIN, so the redaction
        # applied to everything under it never saw them.
        return {
            (scrub_text(key) if isinstance(key, str) else key): (
                REDACTED if _is_sensitive(key) else scrub(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [scrub(item) for item in value]
    if isinstance(value, str):
        return scrub_text(value)
    return value
