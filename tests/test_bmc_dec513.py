"""DEC-513: a management controller (BMC) found by the daemon, and the
workstation-board notes that go with it.

The daemon reports presence and words the advice; the GUI parses it, shows it,
and routes the two readiness codes to the header test.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from ventulus.api.models import (
    BmcInfo,
    BoardInfo,
    HardwareDiagnosticsResult,
    HwmonChipInfo,
    HwmonDiagnostics,
    ReadinessItem,
    parse_hardware_diagnostics,
)
from ventulus.services.app_state import AppState
from ventulus.services.diagnostics_service import DiagnosticsService
from ventulus.services.duty_drift import NO_DRIFT
from ventulus.ui import cooling_readiness as cr
from ventulus.ui.hwmon_guidance import lookup_vendor_quirks
from ventulus.ui.widgets.readiness_report import (
    EVIDENCE_NOT_OBSERVED,
    EVIDENCE_OBSERVED,
    EVIDENCE_REFERENCE,
    EVIDENCE_UNVERIFIED,
    bmc_line,
    board_notes,
    build_readiness_report_html,
)

ASUS = "ASUSTeK COMPUTER INC."


def test_the_bmc_object_parses_and_absent_or_empty_means_none():
    diag = parse_hardware_diagnostics(
        {"bmc": {"ipmi_interfaces": ["ipmi0"], "aspeed_pci_ids": ["1a03:1150", "1a03:2000"]}}
    )
    assert diag.bmc == BmcInfo(["ipmi0"], ["1a03:1150", "1a03:2000"])
    # One kind of evidence is enough: an ASPEED part with no IPMI module loaded.
    assert parse_hardware_diagnostics({"bmc": {"aspeed_pci_ids": ["1a03:2000"]}}).bmc == BmcInfo(
        [], ["1a03:2000"]
    )
    # An older daemon, a malformed object, and one with nothing usable in it.
    for payload in (
        {},
        {"bmc": None},
        {"bmc": []},
        {"bmc": {}},
        {"bmc": {"ipmi_interfaces": "ipmi0", "aspeed_pci_ids": [7, ""]}},
    ):
        assert parse_hardware_diagnostics(payload).bmc is None, payload


def test_the_report_shows_the_evidence_only_when_there_is_a_bmc():
    diag = HardwareDiagnosticsResult(bmc=BmcInfo(["ipmi0"], ["1a03:2000"]))
    line = bmc_line(diag)
    assert "ipmi0" in line and "1a03:2000" in line
    html = build_readiness_report_html(diag, duty_drift=NO_DRIFT)
    assert "Management controller (BMC)" in html and "1a03:2000" in html

    without = replace(diag, bmc=None)
    assert bmc_line(without) is None
    assert "Management controller" not in build_readiness_report_html(without, duty_drift=NO_DRIFT)


@pytest.mark.parametrize("found", [BmcInfo([], ["1a03:2000"]), None])
def test_the_support_bundle_carries_the_bmc_or_null(monkeypatch, found):
    service = DiagnosticsService(state=AppState())
    service.set_hw_diagnostics(HardwareDiagnosticsResult(bmc=found))
    for name in ("collect_kernel_modules", "fetch_kernel_log_amdgpu"):
        monkeypatch.setattr(DiagnosticsService, name, staticmethod(lambda: ""))
    bundle = service.snapshot_support_bundle().bundle
    expected = (
        {"ipmi_interfaces": [], "aspeed_pci_ids": ["1a03:2000"], "smbios_ipmi": False}
        if found
        else None
    )
    assert json.loads(json.dumps(bundle["hardware_diagnostics"]["bmc"])) == expected


def test_both_bmc_codes_route_to_the_header_test_and_their_guide_section():
    for code in ("bmc_present", "bmc_may_own_fans"):
        item = cr._item_from(ReadinessItem(code=code, severity="warning"))
        assert item.action.target == "pwm_verify", code
        assert cr.group_for(code) == cr.GROUP_FANS, code
        assert item.doc_url.endswith("#management-controller-bmc"), code


def _ids(board: str, *, cpu: str, chip: str = "nct6798") -> set[str]:
    return {q.id for q in lookup_vendor_quirks(ASUS, chip, cpu_vendor=cpu, board_name=board)}


def test_the_workstation_notes_match_their_boards_and_no_others():
    w680, wrx80 = "asus-w680-ace-workstation", "asus-wrx80e-sage-bmc-owned-fans"
    for board in ("Pro WS W680-ACE", "Pro WS W680-ACE IPMI"):
        assert w680 in _ids(board, cpu="Intel")
    for board in ("Pro WS WRX80E-SAGE SE WIFI", "Pro WS WRX80E-SAGE SE WIFI II"):
        assert wrx80 in _ids(board, cpu="AMD")
    for board in ("Pro WS W790-ACE", "ROG STRIX Z790-E GAMING WIFI", "Pro WS WRX90E-SAGE SE"):
        for cpu in ("Intel", "AMD"):
            assert not {w680, wrx80} & _ids(board, cpu=cpu), board


def _diag(board: str, cpu: str) -> HardwareDiagnosticsResult:
    return HardwareDiagnosticsResult(
        hwmon=HwmonDiagnostics(
            chips_detected=[HwmonChipInfo(chip_name="nct6798", expected_driver="nct6775")],
            total_headers=7,
            writable_headers=7,
        ),
        board=BoardInfo(vendor=ASUS, name=board),
        cpu_vendor=cpu,
    )


def _evidence(board: str, cpu: str, quirk_id: str, verified: bool | None) -> str:
    notes = board_notes(_diag(board, cpu), pwm_control_verified=verified)
    return next(n.evidence for n in notes if n.quirk.id == quirk_id)


def test_the_wrx80e_warning_is_settled_by_a_test_on_this_machine():
    """One owner's report is not this machine: unverified until a header test
    says which way it went. The W680-ACE note claims nothing to settle."""
    board, quirk = "Pro WS WRX80E-SAGE SE WIFI", "asus-wrx80e-sage-bmc-owned-fans"
    assert _evidence(board, "AMD", quirk, None) == EVIDENCE_UNVERIFIED
    assert _evidence(board, "AMD", quirk, False) == EVIDENCE_OBSERVED
    assert _evidence(board, "AMD", quirk, True) == EVIDENCE_NOT_OBSERVED
    assert (
        _evidence("Pro WS W680-ACE", "Intel", "asus-w680-ace-workstation", None)
        == EVIDENCE_REFERENCE
    )
