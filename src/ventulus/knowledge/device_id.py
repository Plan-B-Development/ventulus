"""Ids of hwmon devices on USB and SMBus, and how a saved one is followed (DEC-519).

Mirrors the daemon's ``hwmon::device_id``; both are pinned to the shared oracle
``tests/fixtures/usb_device_ids.json``.

The device segment of an hwmon id used to hold a number the kernel hands out on
two buses: a USB cooler's HID counter (``0003:1E71:2007.000A``), which rises on
every re-plug, and an SMBus chip's bus number (``8-002e``). A DEC-519 daemon names
both by what does not move: ``usb-1e71-2007-0000-15-00.0-p2.3-i1`` (model,
controller, port path, interface) and ``i2c-0000-00-14.0-p0-002e`` (controller,
adapter port, address).

:func:`resolve_saved_id` carries a saved id across, for headers and sensors alike:
a live id is itself. Otherwise every other id with the same chip, model and tail
is a candidate, live or quarantined, in either form, and the id moves only when
there is exactly one, it is live, and it is of the **other** form. So neither of
two identical coolers is guessed at, and a cooler on another port is not taken for
the saved one. Memory modules follow the same rule by their own forms
(``memory_sensor_id``).

Pump protection follows more widely than this, and only the daemon decides it: read
``stop_permitted``, never this module.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

from ventulus.knowledge.memory_sensor_id import (
    MEMORY_MODULE_CHIPS,
    parse_memory_sensor_id,
    resolve_memory_sensor_id,
)

# ASCII classes and ``fullmatch`` throughout, as in ``memory_sensor_id``: the
# daemon checks bytes. ``[^:]`` also matches a newline, as there.
_PORTS = r"[0-9]+(?:\.[0-9]+)*"
_LEGACY_USB = re.compile(r"0003:([0-9a-fA-F]{4}):([0-9a-fA-F]{4})\.[0-9a-fA-F]{4,}:(.+)", re.DOTALL)
_STABLE_USB = re.compile(
    rf"usb-([0-9a-f]{{4}})-([0-9a-f]{{4}})-[^:]+-p{_PORTS}-i[0-9]+:(.+)", re.DOTALL
)
_LEGACY_I2C = re.compile(r"[0-9]+-([0-9a-f]{4}):(.+)", re.DOTALL)
_STABLE_I2C = re.compile(r"i2c-(?![0-9]+-[0-9a-f]{4}:)[^:]+-([0-9a-f]{4}):(.+)", re.DOTALL)


@dataclass(frozen=True)
class BusId:
    chip: str
    #: ``usb`` or ``i2c``.
    bus: str
    #: The form that holds a number the kernel assigns.
    legacy: bool
    #: ``<vid>:<pid>``, or the SMBus address.
    model: str
    #: Everything after the device: ``pwm1:<label>``, ``temp1``.
    tail: str

    def matches(self, other: BusId) -> bool:
        """Whether both could be the same output of the same device."""
        return self.same_kind(other) and self.tail == other.tail

    def same_kind(self, other: BusId) -> bool:
        """Whether both could be on the same device."""
        return (self.chip, self.bus, self.model) == (other.chip, other.bus, other.model)


def parse_device_id(id_: str) -> BusId | None:
    """Parse an id whose device is on USB or SMBus; ``None`` for any other, and
    for a memory module, whose ids have a form of their own."""
    if not id_.startswith("hwmon:"):
        return None
    chip, sep, rest = id_[len("hwmon:") :].partition(":")
    if not sep or chip in MEMORY_MODULE_CHIPS:
        return None
    for pattern, legacy in ((_STABLE_USB, False), (_LEGACY_USB, True)):
        if m := pattern.fullmatch(rest):
            return BusId(chip, "usb", legacy, f"{m[1]}:{m[2]}".lower(), m[3])
    for pattern, legacy in ((_LEGACY_I2C, True), (_STABLE_I2C, False)):
        if m := pattern.fullmatch(rest):
            return BusId(chip, "i2c", legacy, m[1], m[2])
    return None


def resolve_saved_id(saved: str, live: Iterable[str], unavailable: Iterable[str]) -> str | None:
    """The live id ``saved`` refers to, or ``None`` (see the module docstring).

    ``unavailable`` are ids that are known but cannot be moved to: for a sensor, the
    ones the daemon reports quarantined **and every header**. One that sits on another
    device of the same kind blocks the move whatever output it names: the daemon lists
    a header whose device is away, and not its sensors. Required, so no caller can
    silently drop them; a header itself has none.
    """
    if parse_memory_sensor_id(saved) is not None:
        return resolve_memory_sensor_id(saved, live, unavailable)
    live = list(live)
    unavailable = list(unavailable)
    if saved in live:
        return saved
    wanted = parse_device_id(saved)
    if wanted is None:
        return None
    alike = {
        sid: p
        for sid in [*live, *unavailable]
        if (p := parse_device_id(sid)) is not None and p.same_kind(wanted)
    }
    candidates = [sid for sid, p in alike.items() if p.matches(wanted)]
    if len(candidates) != 1:
        return None
    target = candidates[0]
    if target not in live or alike[target].legacy == wanted.legacy:
        return None
    place = target.removesuffix(wanted.tail)
    if any(sid.removesuffix(alike[sid].tail) != place for sid in unavailable if sid in alike):
        return None
    return target
