"""DEC-511 (`DRV-d`): the ASUS ROG Ryujin III pump source.

The Ryujin is a liquid cooler, and a Ryujin III whose kernel has no
``pwm1_enable`` cannot have its pump given back to its motherboard header: the
Hardware page says so on the pump's card (and, for the kernels where a fan write
moved the pump too, on the fan's), from ``/hwmon/headers`` alone. The daemon
side of the rule is ``hwmon::aio::ryujin_pumps_without_hand_back``.
"""

from __future__ import annotations

from PySide6.QtWidgets import QLabel

from ventulus.api.models import Capabilities, ConnectionState, FanReading, HwmonHeader
from ventulus.knowledge.sensor_knowledge import is_liquid_cooler_chip
from ventulus.services.app_state import AppState
from ventulus.services.cooler_handback import (
    FAN_NOTE,
    PUMP_NOTE,
    ryujin_devices_without_pump_hand_back,
    ryujin_handback_note,
)
from ventulus.services.diagnostics_service import DiagnosticsService
from ventulus.services.header_inspector_view import build_header_inspector_views
from ventulus.ui.pages.hardware_page import HardwarePage

III, II = "0003:0B05:1ADA.0004", "0003:0B05:1988.0001"


def _ryujin(device: str, idx: int, *, enable: bool = False, chip: str = "rog_ryujin"):
    label = {1: "Pump speed", 2: "Internal fan speed", 3: "Controller fan 1 speed"}[idx]
    return HwmonHeader(
        id=f"hwmon:{chip}:{device}:pwm{idx}:{label}",
        label=label,
        chip_name=chip,
        device_id=device,
        pwm_index=idx,
        supports_enable=enable,
        is_writable=True,
        is_aio=True,
        role="pump" if idx == 1 else "radiator_fan",
    )


def _iii(enable: bool = False) -> list[HwmonHeader]:
    return [_ryujin(III, 1, enable=enable), _ryujin(III, 2)]


def _ii() -> list[HwmonHeader]:
    return [_ryujin(II, 1), _ryujin(II, 2), _ryujin(II, 3)]


def test_the_ryujin_is_a_liquid_cooler():
    assert is_liquid_cooler_chip("rog_ryujin")
    assert is_liquid_cooler_chip("ROG_RYUJIN")


def test_only_a_ryujin_iii_without_pwm1_enable_cannot_hand_its_pump_back():
    assert ryujin_devices_without_pump_hand_back(_iii()) == {III}
    # Linux 7.5's pwm1_enable: handed back as found, nothing to warn about.
    assert ryujin_devices_without_pump_hand_back(_iii(enable=True)) == frozenset()
    # A Ryujin II (it has a pwm3) has no pump source to lose.
    assert ryujin_devices_without_pump_hand_back(_ii()) == frozenset()
    # Per device: the II beside a III does not hide the III.
    assert ryujin_devices_without_pump_hand_back(_ii() + _iii()) == {III}
    # Not another cooler's pwm1.
    kraken = [_ryujin("x", 1, chip="z53"), _ryujin("x", 2, chip="z53")]
    assert ryujin_devices_without_pump_hand_back(kraken) == frozenset()


def test_the_note_names_the_pump_and_the_fan_and_nothing_else():
    devices = ryujin_devices_without_pump_hand_back(_ii() + _iii())
    pump, fan = _iii()
    assert ryujin_handback_note(pump, devices) == PUMP_NOTE
    assert ryujin_handback_note(fan, devices) == FAN_NOTE
    for header in _ii():
        assert ryujin_handback_note(header, devices) == ""


def test_the_views_carry_the_note_only_where_it_applies():
    """The plural builder decides it over every header, so a card for one
    header knows what the device's other headers say."""
    caps = Capabilities()
    caps.control.header_roles = True
    views = {
        v.header_id: v
        for v in build_header_inspector_views(_iii() + _ii(), capabilities=caps, stalled_ids=())
    }
    pump, fan = _iii()
    assert views[pump.id].handback_note == PUMP_NOTE
    assert views[fan.id].handback_note == FAN_NOTE
    assert all(views[h.id].handback_note == "" for h in _ii())

    with_switch = build_header_inspector_views(_iii(enable=True), capabilities=caps, stalled_ids=())
    assert [v.handback_note for v in with_switch] == ["", ""]


def _label(card) -> QLabel:
    (label,) = [
        w
        for w in card.findChildren(QLabel)
        if w.objectName().startswith("HeaderCard_Label_handback_")
    ]
    return label


def test_the_hardware_page_warns_on_the_pump_card(qtbot):
    """Through the page: the headers reach the card through ``HardwarePage``,
    and the label is shown only on the Ryujin III's channels."""
    state = AppState()
    state.set_hwmon_headers(_iii() + _ii())
    state.set_connection(ConnectionState.CONNECTED)
    caps = Capabilities()
    caps.control.header_roles = True
    state.set_capabilities(caps)
    state.set_fans([FanReading(id=h.id, source="hwmon") for h in _iii() + _ii()])
    page = HardwarePage(state=state, diagnostics_service=DiagnosticsService(state), client=None)
    qtbot.addWidget(page)
    page.show()
    page._refresh_cooling_section()

    pump, fan = _iii()
    pump_label = _label(page._header_cards[pump.id])
    assert pump_label.isVisibleTo(page._header_cards[pump.id])
    assert pump_label.text() == PUMP_NOTE
    assert _label(page._header_cards[fan.id]).text() == FAN_NOTE
    ii_pump = page._header_cards[_ii()[0].id]
    assert not _label(ii_pump).isVisibleTo(ii_pump)

    # The kernel gains pwm1_enable (a 7.5 boot): the warning goes.
    state.set_hwmon_headers(_iii(enable=True) + _ii())
    page._refresh_cooling_section()
    card = page._header_cards[pump.id]
    assert not _label(card).isVisibleTo(card)
