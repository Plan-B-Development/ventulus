"""DEC-514: the `nct7904` note on a header card."""

from __future__ import annotations

import pytest
from PySide6.QtWidgets import QLabel

from ventulus.api.models import Capabilities, ConnectionState, HwmonHeader
from ventulus.services.app_state import AppState
from ventulus.services.diagnostics_service import DiagnosticsService
from ventulus.services.header_inspector_view import build_header_inspector_views
from ventulus.services.server_fan_chips import PUMP_NOTE, TACH_NOTE
from ventulus.ui.pages.hardware_page import HardwarePage


def _header(chip: str, *, role: str = "chassis_fan", rpm: bool = False, writable: bool = True):
    return HwmonHeader(
        id=f"hwmon:{chip}:0-002d:pwm1:pwm1",
        label="pwm1",
        chip_name=chip,
        device_id="0-002d",
        pwm_index=1,
        supports_enable=True,
        is_writable=writable,
        rpm_available=rpm,
        role=role,
        stop_permitted=role != "pump",
    )


def _note(header: HwmonHeader) -> str:
    views = build_header_inspector_views(
        [header], capabilities=Capabilities(), stalled_ids=frozenset()
    )
    return views[0].handback_note


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (_header("nct7904"), [TACH_NOTE]),
        (_header("nct7904", role="pump"), [TACH_NOTE, PUMP_NOTE]),
        # A daemon before DEC-514 pairs by number: the card shows a speed.
        (_header("nct7904", rpm=True, role="pump"), []),
        (_header("nct6798"), []),
    ],
)
def test_the_note_says_what_applies_and_nothing_else(header, expected):
    assert _note(header) == " ".join(expected)


def test_the_card_shows_it(qtbot):
    state = AppState()
    state.set_connection(ConnectionState.CONNECTED)
    page = HardwarePage(state=state, diagnostics_service=DiagnosticsService(state))
    qtbot.addWidget(page)

    def shown() -> list[str]:
        return [
            label.text()
            for label in page.findChildren(QLabel)
            if label.objectName().startswith("HeaderCard_Label_handback_")
            and label.isVisibleTo(page)
        ]

    state.set_hwmon_headers([_header("nct6798", rpm=True)])
    assert shown() == []
    state.set_hwmon_headers([_header("nct7904")])
    assert shown() == [TACH_NOTE]
