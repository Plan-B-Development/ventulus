"""Alerts for fan control that is not happening (DEC-515). Qt-free.

Two conditions the daemon reports on ``/status``:

* a fan role it is not commanding (``skipped_controls[]``). The Controls page
  marks the card; this says it where the user is looking, with the role and the
  sensor it is missing by name.
* a graphics card whose driver is bound but which the daemon has not detected
  (``undetected_gpus[]``, daemon newer than 5.9.1).
"""

from __future__ import annotations

from collections.abc import Mapping

from ventulus.api.models import SkippedControl, UndetectedGpu
from ventulus.knowledge.sensor_knowledge import sensor_display_name
from ventulus.services.controls_view import skipped_control_feedback
from ventulus.services.cooling_watch import CoolingAlert

#: How long a role must have been listed as uncontrolled before it is an alert.
#: Longer than the daemon takes to notice a card whose driver came up late, so an
#: ordinary start does not raise one.
UNCONTROLLED_ALERT_AFTER_MS = 10_000

#: Chips whose sensors belong to a graphics card.
_GPU_CHIPS = frozenset({"amdgpu", "i915", "nouveau", "xe"})

#: ``undetected_gpus[].driver`` → what to do, after "the daemon keeps looking".
_UNDETECTED_FIX: dict[str, str] = {
    "amdgpu": "check the kernel log for amdgpu errors and restart the computer.",
    # systemd resolves the drop-in's `DeviceAllow=/dev/nvidia0` when the unit starts.
    "nvidia": (
        "restart the ventulusd service: it may use only the /dev/nvidia* files that existed "
        "when it started. Then check that the driver's libnvidia-ml library is installed."
    ),
}


def missing_sensor_name(sensor_id: str, board_names: Mapping[str, str]) -> str:
    """A name for a sensor that has no reading, and so no label, from its id:
    ``hwmon:amdgpu:0000:03:00.0:edge`` is the graphics card's ``edge``."""
    if sensor_id.startswith("nvidia_gpu:"):
        return "graphics card temperature"
    source, _, rest = sensor_id.partition(":")
    chip, _, tail = rest.partition(":")
    label = tail.rpartition(":")[2]
    if source != "hwmon" or not label:
        return sensor_id
    name = sensor_display_name(sensor_id, label, peers=(), board_names=board_names)
    if name != label:
        return name  # a memory module, or the board's own name for it
    if chip in _GPU_CHIPS:
        return f"graphics card {label} ({chip})"
    return f"{label} ({chip})"


def uncontrolled_role_alert(entry: SkippedControl, sensor_names: list[str]) -> CoolingAlert | None:
    """The alert for one role the daemon is not commanding, or ``None`` while it
    has not lasted. ``sensor_names`` are the names of ``entry.missing_sensors``.

    The title stays the same for as long as the condition lasts: views redraw
    when it changes, so it carries no duration.
    """
    if entry.skipped_for_ms < UNCONTROLLED_ALERT_AFTER_MS:
        return None
    name = entry.control_name or entry.control_id
    _, detail = skipped_control_feedback(entry.reason, 0, name)
    if sensor_names:
        noun = "sensor" if len(sensor_names) == 1 else "sensors"
        detail = f"{detail} Missing {noun}: {', '.join(sensor_names)}."
    return CoolingAlert(
        key=f"uncontrolled:{entry.control_id}",
        level="warning",
        title=f"Fan role '{name}' is not controlled",
        detail=detail,
    )


def undetected_gpu_alert(card: UndetectedGpu) -> CoolingAlert:
    """The alert for a card with a driver but no detected sensors or fan."""
    fix = _UNDETECTED_FIX.get(card.driver, f"check the kernel log for {card.driver} errors.")
    return CoolingAlert(
        key=f"gpu_undetected:{card.pci_bdf}",
        level="warning",
        title=f"Graphics card {card.pci_bdf} not detected",
        detail=(
            f"The graphics card at {card.pci_bdf} is present and its driver ({card.driver}) is "
            "loaded, but the daemon has not detected it, so its temperatures and fan are "
            f"unavailable. The daemon keeps looking. If this alert stays, {fix}"
        ),
    )
