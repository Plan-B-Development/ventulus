"""DEC-514: live speeds of monitor-only fans (`/poll` `monitor_fans[]`)."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from ventulus.api.client import DaemonClient
from ventulus.api.models import (
    Capabilities,
    ConnectionState,
    ControlCapability,
    DaemonStatus,
    MonitorFan,
    parse_monitor_fans,
)
from ventulus.services.app_state import AppState
from ventulus.services.diagnostics_service import DiagnosticsService
from ventulus.services.polling import PollingService, _PollWorker
from ventulus.ui.pages.hardware_page import HardwarePage

FAN_ID = "hwmon:hp_wmi_sensors:wmi:fan1:CPU Fan"


def _fan(**kw) -> MonitorFan:
    base = {"id": FAN_ID, "chip_name": "hp_wmi_sensors", "label": "CPU Fan", "rpm": 900}
    return MonitorFan(**{**base, "age_ms": 100, **kw})


def _caps(supported: bool = True) -> Capabilities:
    return Capabilities(control=ControlCapability(monitor_fans=supported))


@pytest.fixture
def page(qtbot):
    state = AppState()
    state.set_connection(ConnectionState.CONNECTED)
    state.set_capabilities(_caps())
    widget = HardwarePage(state=state, diagnostics_service=DiagnosticsService(state))
    qtbot.addWidget(widget)
    return widget, state


def _listed(widget) -> bool:
    return widget.findChild(QWidget, "Hardware_Box_monitorFans").isVisibleTo(widget)


def _texts(widget) -> list[tuple[str, str]]:
    count = len(widget._monitor_values)
    return [
        tuple(
            widget.findChild(QLabel, f"Hardware_Label_monitorFan{part}_{i}").text()
            for part in ("Name", "Value")
        )
        for i in range(count)
    ]


def test_parse_keeps_a_failed_read_apart_from_zero():
    fans = parse_monitor_fans(
        {"monitor_fans": [{"id": "a", "rpm": 0, "age_ms": 5, "future": 1}, {"id": "b"}, "junk"]}
    )
    assert [(f.id, f.rpm) for f in fans] == [("a", 0), ("b", None)]


@pytest.mark.parametrize("body", [{}, {"monitor_fans": None}, {"monitor_fans": "x"}])
def test_an_older_or_malformed_body_is_no_monitor_fans(body):
    assert parse_monitor_fans(body) == []


def test_a_poll_carries_them_to_state_and_not_into_the_fans(tmp_path, monkeypatch):
    client = DaemonClient(socket_path=str(tmp_path / "x.sock"))
    body = {"status": {}, "sensors": [], "fans": [], "monitor_fans": [{"id": FAN_ID, "rpm": 900}]}
    monkeypatch.setattr(client, "_get", lambda *_a, **_k: body)
    worker = _PollWorker("unused.sock")
    worker._client = MagicMock()
    worker._client.poll.return_value = client.poll()
    client.close()
    emitted: list = []
    worker.monitor_fans_ready.connect(emitted.append)
    worker.poll()
    assert [[f.rpm for f in fans] for fans in emitted] == [[900]]

    # The service hands that signal to AppState, and only to its own list.
    state = AppState()
    service = PollingService(state, str(tmp_path / "x.sock"))
    try:
        service._worker.monitor_fans_ready.emit(emitted[0])
        QApplication.processEvents()
        assert [f.rpm for f in state.monitor_fans] == [900]
        assert state.fans == []
    finally:
        service.shutdown()


def test_the_page_shows_live_zero_and_unread_fans(page):
    widget, state = page
    assert not _listed(widget)
    state.set_monitor_fans(
        [_fan(), _fan(id="b", label="Rear Fan", rpm=0), _fan(id="c", label="Side", rpm=None)]
    )
    assert _listed(widget)
    values = [value for _name, value in _texts(widget)]
    assert values == ["900 RPM", "0 RPM", "No reading"]
    assert _texts(widget)[0][0] == "CPU Fan · hp_wmi_sensors"

    # A new speed keeps the row; a different fan replaces the list.
    label = widget.findChild(QLabel, "Hardware_Label_monitorFanValue_0")
    state.set_monitor_fans([_fan(rpm=1200), *state.monitor_fans[1:]])
    assert label.text() == "1200 RPM"
    state.set_monitor_fans([_fan(id="d", label="PSU", rpm=300)])
    assert _texts(widget) == [("PSU · hp_wmi_sensors", "300 RPM")]
    state.set_monitor_fans([])
    assert not _listed(widget)


def test_an_old_reading_and_a_lost_connection_read_stale(page):
    widget, state = page
    state.set_monitor_fans([_fan(age_ms=60_000)])
    assert _texts(widget)[0][1] == "900 RPM · stale"
    state.set_monitor_fans([_fan()])
    assert _texts(widget)[0][1] == "900 RPM"
    state.set_connection(ConnectionState.DISCONNECTED)
    assert _texts(widget)[0][1] == "900 RPM · stale"


def test_a_daemon_without_the_capability_shows_no_list(page):
    widget, state = page
    state.set_monitor_fans([_fan()])
    assert _listed(widget)
    state.set_capabilities(_caps(False))
    assert not _listed(widget)


def test_the_boards_name_is_used_where_it_has_one(page):
    widget, state = page
    state.board_channel_names = {FAN_ID: "SYS_FAN4"}
    state.set_monitor_fans([_fan()])
    assert _texts(widget)[0][0].startswith("SYS_FAN4 · ")


def test_the_support_bundle_carries_them(tmp_path):
    state = AppState()
    state.set_status(DaemonStatus(overall_status="ok"))
    state.set_monitor_fans([_fan()])
    path = tmp_path / "bundle.json"
    DiagnosticsService(state).export_support_bundle(path)
    assert '"rpm": 900' in path.read_text()
