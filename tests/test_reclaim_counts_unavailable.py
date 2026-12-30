"""``hwmon.enable_revert_counts_unavailable``: unread is not zero (`IPC-c`).

While a motherboard fan write has not returned, the daemon sends the hardware
report without its BIOS-reclaim counts: both maps are empty and the flag is set
(DEC-505, `docs/08`). Every view that reads the counts must then say they are
unknown, and nothing may act on the empty maps as if they were a clean reading.

Payloads go through ``parse_hardware_diagnostics``, so each test covers the
parser as well as the view.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest
from PySide6.QtWidgets import QLabel, QPushButton

from tests.pwm_report_fixtures import CPU, fan
from ventulus.api.models import (
    ConnectionState,
    FanReading,
    HwmonHeader,
    parse_fans,
    parse_hardware_diagnostics,
)
from ventulus.services.app_settings_service import AppSettingsService
from ventulus.services.app_state import AppState
from ventulus.services.diagnostics_service import DiagnosticsService
from ventulus.services.duty_drift import NO_DRIFT, duty_drift_state
from ventulus.services.fan_tool_check import FanToolState, FanToolUnit
from ventulus.services.system_state_view import build_system_state_vm
from ventulus.ui.components.badges import StatusPill
from ventulus.ui.components.gauges import RadialGauge
from ventulus.ui.pages.hardware_page import HardwarePage
from ventulus.ui.pages.system_state_page import SystemStatePage
from ventulus.ui.widgets.readiness_report import build_readiness_report_html, readiness_verdict

HEADER = "hwmon:nct6779:nct6775.656:pwm1:CPU_FAN"
READ_NONE = {"enable_revert_counts": {}}
UNREAD = {"enable_revert_counts": {}, "enable_revert_counts_unavailable": True}
COUNTED = {"enable_revert_counts": {HEADER: 3}}


def _diag(counts: dict, *, thermal: str = "normal", writable: int = 5):
    """A machine with nothing wrong with it but what ``counts`` says."""
    return parse_hardware_diagnostics(
        {
            "hwmon": {
                "chips_detected": [
                    {"chip_name": "nct6779", "expected_driver": "nct6775", "header_count": 5}
                ],
                "total_headers": 5,
                "writable_headers": writable,
                **counts,
            },
            "board": {"vendor": "", "name": "Generic"},
            "thermal_safety": {"state": thermal, "cpu_sensor_found": True},
        }
    )


def _vm(counts: dict, **kwargs):
    return build_system_state_vm(_diag(counts), duty_drift=kwargs.pop("drift", NO_DRIFT), **kwargs)


# ── The view model ──────────────────────────────────────────────────────────


def test_an_older_daemon_that_omits_the_flag_has_read_its_counts():
    assert _diag(READ_NONE).hwmon.enable_revert_counts_unavailable is False
    assert _diag(UNREAD).hwmon.enable_revert_counts_unavailable is True


def test_the_monitor_separates_unread_from_zero_and_from_counted():
    unread, zero, counted = (_vm(c).interference for c in (UNREAD, READ_NONE, COUNTED))
    assert (unread.title, unread.severity_state) == ("Reclaim Counts Unavailable", "neutral")
    assert unread.counts_unavailable is True
    assert "Refresh" in unread.explanation
    assert (zero.title, zero.severity_state) == ("No Interference Detected", "ok")
    assert (counted.has_contention, counted.highest_count) == (True, 3)
    assert not zero.counts_unavailable and not counted.counts_unavailable


def test_another_writer_does_not_turn_unread_into_no_reclaim():
    """Both overrides rename a quiet monitor "No BIOS/EC Reclaim Detected"."""
    drift = duty_drift_state(parse_fans({"fans": [fan(CPU, corrections=2)]}), lambda fid: fid)
    tools = FanToolState(
        True, (FanToolUnit("coolercontrold.service", "CoolerControl", "active", "enabled"),)
    )
    # Precondition: each override does fire on counts that were read.
    for kwargs in ({"drift": drift}, {"fan_tools": tools}):
        assert _vm(READ_NONE, **kwargs).interference.title == "No BIOS/EC Reclaim Detected"
        assert _vm(UNREAD, **kwargs).interference.title == "Reclaim Counts Unavailable"
    both = _vm(UNREAD, drift=drift, fan_tools=tools).interference
    assert both.corrections_line and both.fan_tools_line, "the other readings must stay"


def test_the_health_label_claims_ready_only_on_counts_it_has():
    assert (_vm(READ_NONE).issue_count_label, _vm(READ_NONE).issue_count_state) == (
        "SYSTEM READY",
        "ok",
    )
    assert (_vm(UNREAD).issue_count_label, _vm(UNREAD).issue_count_state) == (
        "RECLAIM COUNTS UNAVAILABLE",
        "neutral",
    )


def test_a_real_problem_still_outranks_the_unread_counts():
    vm = build_system_state_vm(_diag(UNREAD, writable=0), duty_drift=NO_DRIFT)
    assert vm.issues_requiring_attention >= 1, "precondition: something is wrong"
    assert vm.issue_count_label == f"{vm.issues_requiring_attention} ACTION REQUIRED"


# ── The full report ─────────────────────────────────────────────────────────


def test_the_full_report_opens_with_the_same_answer_as_the_page():
    text, cls = readiness_verdict(_diag(READ_NONE), duty_drift=NO_DRIFT)
    assert text.startswith("✓ System ready") and cls == "SuccessChip"
    text, cls = readiness_verdict(_diag(UNREAD), duty_drift=NO_DRIFT)
    assert text.startswith("Reclaim counts unavailable") and cls != "SuccessChip"


def test_a_thermal_emergency_still_leads_the_report_when_counts_are_unread():
    _text, cls = readiness_verdict(_diag(UNREAD, thermal="emergency"), duty_drift=NO_DRIFT)
    assert cls == "CriticalChip"


@pytest.mark.parametrize(("counts", "shown"), [(UNREAD, True), (READ_NONE, False)])
def test_the_report_says_when_the_counts_are_missing(counts, shown):
    html = build_readiness_report_html(_diag(counts), duty_drift=NO_DRIFT)
    assert ("reclaim counts could not be read" in html) is shown


# ── The rendered pages ──────────────────────────────────────────────────────


def _system_state_page(qtbot, counts: dict):
    state = AppState()
    state.set_connection(ConnectionState.CONNECTED)
    settings = AppSettingsService()
    page = SystemStatePage(
        state=state,
        diagnostics_service=DiagnosticsService(state),
        settings_service=settings,
        client=None,
    )
    qtbot.addWidget(page)
    page._render(_diag(counts))
    return page, settings


def _monitor(page) -> tuple[str, str]:
    gauge = page.findChild(RadialGauge, "SystemState_Gauge_reverts")
    return gauge._center_text, gauge.state()


def test_the_gauge_shows_no_number_for_counts_it_does_not_have(qtbot):
    page, _settings = _system_state_page(qtbot, READ_NONE)
    assert _monitor(page) == ("0", "ok")
    healthy = page.findChild(QLabel, "SystemState_Label_noIssues").text()

    page._render(_diag(UNREAD))
    assert _monitor(page) == ("—", "neutral")
    labels = [
        label.text()
        for label in page.findChildren(QLabel, "SystemState_Label_noIssues")
        if label.text() != healthy
    ]
    assert labels and "could not be read" in labels[-1]
    pills = {pill.text() for pill in page.findChildren(StatusPill)}
    assert "RECLAIM COUNTS UNAVAILABLE" in pills and "SYSTEM READY" not in pills

    page._render(_diag(COUNTED))
    assert _monitor(page)[0] == "3"


def test_an_unread_report_does_not_delete_a_dismissal(qtbot):
    """Pruning PERSISTS its result, so one unread report lost the choice."""
    page, settings = _system_state_page(qtbot, COUNTED)
    btn = page.findChild(QPushButton, "SystemState_IssueCardDismissBtn_bios_revert")
    assert btn is not None, "precondition: an active reclaim must be dismissable"
    btn.click()
    stored = list(settings.settings.dismissed_health_items)
    assert stored, "precondition: the dismissal was stored"

    page._render(_diag(UNREAD))
    assert settings.settings.dismissed_health_items == stored

    # A report that did read its counts, and found none, still prunes.
    page._render(_diag(READ_NONE))
    assert settings.settings.dismissed_health_items == []


def _reclaim_row(page) -> str:
    rows = {r.label: r.value for r in page._header_cards[HEADER]._view.capability_rows}
    return rows["BIOS/EC reclaim"]


def test_the_hardware_page_says_unknown_until_the_counts_are_read(qtbot):
    state = AppState()
    state.set_hwmon_headers([HwmonHeader(id=HEADER, label="CPU_FAN", chip_name="nct6779")])
    state.set_connection(ConnectionState.CONNECTED)
    state.set_fans([FanReading(id=HEADER, source="hwmon")])
    diagnostics = DiagnosticsService(state)
    page = HardwarePage(state=state, diagnostics_service=diagnostics, client=None)
    qtbot.addWidget(page)

    page._refresh_cooling_section()
    assert _reclaim_row(page) == "Unknown", "no report has arrived yet"
    for counts, expected in (
        (READ_NONE, "Not observed"),
        (UNREAD, "Unknown"),
        (COUNTED, "3 time(s)"),
    ):
        diagnostics.set_hw_diagnostics(_diag(counts))
        page._refresh_cooling_section()
        assert _reclaim_row(page) == expected


# ── The support bundle ──────────────────────────────────────────────────────


@pytest.mark.parametrize(("counts", "expected"), [(UNREAD, True), (READ_NONE, False)])
def test_the_support_bundle_says_whether_the_counts_were_read(tmp_path, counts, expected):
    svc = DiagnosticsService(state=AppState())
    svc.last_hw_diagnostics = _diag(counts)
    path = tmp_path / "support.json"
    with patch(
        "ventulus.services.diagnostics_service.subprocess.run", side_effect=FileNotFoundError
    ):
        svc.export_support_bundle(path)
    hwmon = json.loads(path.read_text())["hardware_diagnostics"]["hwmon"]
    assert hwmon["enable_revert_counts_unavailable"] is expected
