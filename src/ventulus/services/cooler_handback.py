"""Where Ventulus cannot give an ASUS ROG Ryujin III pump back (DEC-511, `DRV-d`).

The Ryujin III's pump either follows the PWM of the motherboard header its 4-pin
cable is plugged into, or runs at the duty set over USB. Writing the pump's
``pwm1`` selects USB (Linux 7.3.5 and 7.4; before that a ``pwm2`` write did too),
and the only switch back is ``pwm1_enable``, which arrives in Linux 7.5. On a
kernel without it, the daemon cannot hand the pump back as it found it: after
Ventulus stops, the pump stays on USB at the duty the daemon's exit floor leaves,
until the cooler loses power. The user chose to keep the pump controllable and
say so (2026-11-27).

Told apart from ``/hwmon/headers`` alone, as the ``dell_smm`` switch is
(DEC-403): a ``rog_ryujin`` device whose ``pwm1`` has no enable file
(``supports_enable``) and which has no ``pwm3`` (the Ryujin II's fan controller;
the Ryujin II has no pump source to lose). The daemon applies the same rule
(``hwmon::aio::ryujin_pumps_without_hand_back``) and logs it at startup.

Qt-free on purpose (the view-model convention).
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ventulus.api.models import HwmonHeader

ROG_RYUJIN_CHIP = "rog_ryujin"

PUMP_NOTE = (
    "This kernel cannot give the pump back to its motherboard header. Once Ventulus "
    "sets the pump's speed, the cooler runs it at the speed set over USB instead of "
    "following the header its 4-pin cable is plugged into, and it stays that way after "
    "Ventulus stops, at the speed Ventulus left it, until the cooler loses power "
    "(switching the power supply off resets it; a reboot may not). Linux 7.5 adds the "
    "switch that lets Ventulus give the pump back as it found it."
)

FAN_NOTE = (
    "On Linux before 7.3.5 (and early 7.4 release candidates), setting this fan's "
    "speed also moves the pump to USB control, which this kernel cannot undo: see "
    "the pump's card."
)


def _is_ryujin(header: HwmonHeader) -> bool:
    return (header.chip_name or "").lower() == ROG_RYUJIN_CHIP


def ryujin_devices_without_pump_hand_back(headers: Iterable[HwmonHeader]) -> frozenset[str]:
    """The device ids of every Ryujin III whose pump cannot be handed back."""
    ryujin = [h for h in headers if _is_ryujin(h)]
    with_controller = {h.device_id for h in ryujin if h.pwm_index == 3}
    return frozenset(
        h.device_id
        for h in ryujin
        if h.pwm_index == 1 and not h.supports_enable and h.device_id not in with_controller
    )


def ryujin_handback_note(header: HwmonHeader, devices: frozenset[str]) -> str:
    """The card's warning for ``header``, or ``""``.

    ``devices`` is :func:`ryujin_devices_without_pump_hand_back` over every
    header, computed once by the caller.
    """
    if not _is_ryujin(header) or header.device_id not in devices:
        return ""
    if header.pwm_index == 1:
        return PUMP_NOTE
    if header.pwm_index == 2:
        return FAN_NOTE
    return ""
