"""What an ``nct7904`` server fan controller cannot tell (DEC-514).

It has more tachometer inputs than PWM outputs, and the board maker wires them
freely, so ``fanN`` is not the speed of the fan ``pwmN`` drives. The daemon
therefore gives its headers no tachometer (``hwmon::chip_db::tachs_are_unpaired``)
and lists every speed as a monitor-only fan.

Qt-free on purpose (the view-model convention).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ventulus.api.models import HwmonHeader

TACH_NOTE = (
    "This chip has more speed inputs than fan outputs, and nothing says which one belongs "
    "to this header, so no speed is shown here. Its speeds are listed under Monitor-only "
    "Fans. To find the one this header moves, run “ventulus-diag discover” in a terminal."
)

PUMP_NOTE = (
    "Because this header has no speed reading, Ventulus cannot notice this pump stopping. "
    "Watch the coolant or CPU temperature instead."
)


def server_fan_chip_note(header: HwmonHeader, *, pump_protected: bool) -> str:
    """The card's warning for ``header``, or ``""``.

    Follows ``rpm_available``: a daemon before DEC-514 still pairs by number, and
    there the card does show a speed.
    """
    if (header.chip_name or "").lower() != "nct7904" or header.rpm_available:
        return ""
    return f"{TACH_NOTE} {PUMP_NOTE}" if pump_protected else TACH_NOTE
