"""DEC-514: the computer's maker and model, and a BMC only its firmware declares."""

from __future__ import annotations

import pytest

from ventulus.api.models import (
    BmcInfo,
    BoardInfo,
    HardwareDiagnosticsResult,
    parse_hardware_diagnostics,
)
from ventulus.services.app_state import AppState
from ventulus.services.diagnostics_service import DiagnosticsService
from ventulus.services.pwm_report.view import _environment_rows
from ventulus.services.system_identity import system_identity
from ventulus.ui.widgets.readiness_report import bmc_line, board_identity_line


@pytest.mark.parametrize(
    ("vendor", "model", "board", "expected"),
    [
        ("Dell Inc.", "Precision 5820 Tower", "0X8DXD", "Dell Inc. Precision 5820 Tower"),
        # HP writes its name into the model too.
        ("HP", "HP Z8 G4 Workstation", "81C7", "HP Z8 G4 Workstation"),
        (None, "Precision 5820 Tower", "0X8DXD", "Precision 5820 Tower"),
        # A self-built PC: a placeholder, or the board's own name again.
        ("ASUS", "System Product Name", "ROG STRIX", None),
        ("Gigabyte Technology Co., Ltd.", "X870E AORUS MASTER", "X870E AORUS MASTER", None),
        ("Dell Inc.", None, "0X8DXD", None),
        (None, None, "0X8DXD", None),
    ],
)
def test_the_system_is_named_only_where_the_firmware_names_one(vendor, model, board, expected):
    info = BoardInfo(vendor="V", name=board, system_vendor=vendor, system_model=model)
    assert system_identity(vendor, model, board) == expected
    line = board_identity_line(HardwareDiagnosticsResult(board=info))
    assert line == " — ".join([*([expected] if expected else []), "V", board])


def test_the_fields_are_parsed_and_an_older_daemon_has_none():
    new = parse_hardware_diagnostics(
        {"board": {"vendor": "V", "system_vendor": "Dell Inc.", "system_model": "Precision"}}
    ).board
    assert (new.system_vendor, new.system_model) == ("Dell Inc.", "Precision")
    old = parse_hardware_diagnostics({"board": {"vendor": "V"}}).board
    assert (old.system_vendor, old.system_model) == (None, None)


def test_the_pwm_report_hides_what_the_page_hides():
    def system(vendor: str, model: str) -> str:
        board = {"name": "B", "system_vendor": vendor, "system_model": model}
        return dict(_environment_rows({"board": board}))["System"]

    assert system("ASUS", "System Product Name") == "—"
    assert system("HP", "HP Z8 G4 Workstation") == "HP Z8 G4 Workstation"


def test_the_support_bundle_names_the_system(monkeypatch):
    service = DiagnosticsService(state=AppState())
    service.set_hw_diagnostics(
        HardwareDiagnosticsResult(
            board=BoardInfo(system_vendor="Dell Inc.", system_model="Precision 5820 Tower")
        )
    )
    for name in ("collect_kernel_modules", "fetch_kernel_log_amdgpu"):
        monkeypatch.setattr(DiagnosticsService, name, staticmethod(lambda: ""))
    board = service.snapshot_support_bundle().bundle["hardware_diagnostics"]["board"]
    assert (board["system_vendor"], board["system_model"]) == ("Dell Inc.", "Precision 5820 Tower")


def test_a_bmc_only_the_firmware_declares_is_shown():
    raw = {"ipmi_interfaces": [], "aspeed_pci_ids": [], "smbios_ipmi": True}
    diag = parse_hardware_diagnostics({"bmc": raw})
    assert diag.bmc == BmcInfo(smbios_ipmi=True)
    assert "SMBIOS" in bmc_line(diag)
    # Not a bool: no evidence, so no BMC is claimed.
    assert parse_hardware_diagnostics({"bmc": {**raw, "smbios_ipmi": "yes"}}).bmc is None
