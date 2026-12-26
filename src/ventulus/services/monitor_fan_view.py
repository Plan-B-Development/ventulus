"""Rows for the Hardware page's Monitor-only Fans list (DEC-514). Qt-free.

A monitor-only fan is an hwmon ``fanN_input`` with no ``pwmN``: the driver
reports its speed and offers no way to set it. The list is display only, and
its ids belong to no other surface: not to a profile, a role or an alias.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from ventulus.api.models import Capabilities, Freshness, MonitorFan
from ventulus.services.daemon_features import daemon_supports


@dataclass(frozen=True)
class MonitorFanRow:
    fan_id: str
    name: str
    chip: str
    value: str
    tooltip: str = ""


def build_monitor_fan_rows(
    fans: Iterable[MonitorFan],
    *,
    capabilities: Capabilities | None,
    freshness: Callable[[MonitorFan], Freshness],
    board_names: Mapping[str, str],
) -> list[MonitorFanRow]:
    """One row per fan, named by the board's own name, else the driver's label.

    Empty against a daemon that does not report these speeds, whatever an
    earlier connection left behind.
    """
    if daemon_supports("monitor_fans", capabilities) is not True:
        return []
    return [_row(f, freshness(f), board_names) for f in fans]


def _row(fan: MonitorFan, freshness: Freshness, board_names: Mapping[str, str]) -> MonitorFanRow:
    name = board_names.get(fan.id) or fan.label or fan.id
    chip = fan.chip_name
    if fan.rpm is None:
        return MonitorFanRow(
            fan.id, name, chip, "No reading", "The driver did not return a speed for this fan."
        )
    text = f"{fan.rpm} RPM"
    if freshness is Freshness.FRESH:
        return MonitorFanRow(fan.id, name, chip, text)
    return MonitorFanRow(
        fan.id, name, chip, f"{text} · stale", "The last speed received, not a live one."
    )
