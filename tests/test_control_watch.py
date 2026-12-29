"""DEC-515: alerts for fan control that is not happening.

A daemon that started before the graphics driver ran a machine for 88 minutes with
two fan roles uncontrolled, and nothing named them. Each rule is tested at its
builder and through ``AppState``, whose ledger is what the views read.
"""

from __future__ import annotations

import pytest

from ventulus.api.models import (
    ConnectionState,
    DaemonStatus,
    SkippedControl,
    UndetectedGpu,
    parse_status,
)
from ventulus.services.alerts_view import next_action_for_warning
from ventulus.services.app_state import AppState
from ventulus.services.control_watch import (
    UNCONTROLLED_ALERT_AFTER_MS,
    missing_sensor_name,
    uncontrolled_role_alert,
    undetected_gpu_alert,
)

EDGE = "hwmon:amdgpu:0000:03:00.0:edge"


def _skip(for_ms: int = UNCONTROLLED_ALERT_AFTER_MS, **kw) -> SkippedControl:
    fields = {
        "control_id": "c1",
        "control_name": "GPU Fan",
        "reason": "sensor_unavailable",
        "missing_sensors": [EDGE],
    }
    return SkippedControl(skipped_for_ms=for_ms, **{**fields, **kw})


def _poll(state: AppState, **status) -> dict[str, str]:
    """One poll; the present alerts as key → detail."""
    state.set_connection(ConnectionState.CONNECTED)
    state.set_status(DaemonStatus(**status))
    state.set_sensors([])
    state.set_fans([])
    return {o.key: o.detail for o in state.alerts.present()}


class TestUncontrolledRole:
    def test_it_waits_until_the_condition_has_lasted(self):
        assert uncontrolled_role_alert(_skip(UNCONTROLLED_ALERT_AFTER_MS - 1), []) is None
        assert uncontrolled_role_alert(_skip(), []) is not None

    def test_the_title_does_not_change_while_it_lasts(self):
        first = uncontrolled_role_alert(_skip(), ["x"])
        later = uncontrolled_role_alert(_skip(UNCONTROLLED_ALERT_AFTER_MS * 400), ["x"])
        assert first == later

    @pytest.mark.parametrize("reason", ["backend_unavailable", "a_newer_reason"])
    def test_every_reason_raises_it_known_or_not(self, reason):
        alert = uncontrolled_role_alert(_skip(reason=reason, missing_sensors=[]), [])
        assert "GPU Fan" in alert.title
        assert "Missing sensor" not in alert.detail

    def test_app_state_names_the_role_and_sensor_then_clears(self, qtbot):
        state = AppState()
        present = _poll(state, skipped_controls=[_skip()])
        detail = present["uncontrolled:c1"]
        assert "GPU Fan" in detail
        assert missing_sensor_name(EDGE, {}) in detail
        assert "uncontrolled:c1" not in _poll(state)
        assert [o.key for o in state.alerts.recovered()] == ["uncontrolled:c1"]

    def test_two_roles_are_two_alerts(self, qtbot):
        present = _poll(
            AppState(),
            skipped_controls=[_skip(), _skip(control_id="c2", control_name="GPU-Fans")],
        )
        assert {"uncontrolled:c1", "uncontrolled:c2"} <= set(present)


class TestMissingSensorName:
    def test_a_graphics_card_sensor_says_so(self):
        name = missing_sensor_name(EDGE, {})
        assert "graphics card" in name and "edge" in name
        assert "graphics card" in missing_sensor_name("nvidia_gpu:0000:0a:00.0:temp", {})

    def test_other_sensors_keep_their_label_and_chip(self):
        assert missing_sensor_name("hwmon:nct6798:pci0:SYSTIN", {}) == "SYSTIN (nct6798)"
        assert "0x51" in missing_sensor_name("hwmon:spd5118:0000:00:14.0-p0-0051:temp1", {})
        board = {"hwmon:it8696:pci0:temp3": "PCIEX16"}
        assert missing_sensor_name("hwmon:it8696:pci0:temp3", board) == "PCIEX16"

    @pytest.mark.parametrize("odd", ["", "ghost", "hwmon:", "hwmon:amdgpu"])
    def test_an_id_it_cannot_read_is_shown_as_sent(self, odd):
        assert missing_sensor_name(odd, {}) == odd


class TestUndetectedGpu:
    def test_app_state_raises_and_clears_it(self, qtbot):
        state = AppState()
        card = UndetectedGpu(pci_bdf="0000:03:00.0", driver="amdgpu")
        present = _poll(state, undetected_gpus=[card])
        assert "0000:03:00.0" in present["gpu_undetected:0000:03:00.0"]
        assert "gpu_undetected:0000:03:00.0" not in _poll(state)

    def test_each_driver_gets_its_own_fix(self):
        fixes = {
            undetected_gpu_alert(UndetectedGpu(pci_bdf="b", driver=d)).detail
            for d in ("amdgpu", "nvidia", "future")
        }
        assert len(fixes) == 3


def test_both_alerts_suggest_a_next_step():
    for key in ("uncontrolled:c1", "gpu_undetected:0000:03:00.0"):
        assert next_action_for_warning({"_key": key, "source": "control"})


class TestParsing:
    def test_the_fields_are_read(self):
        status = parse_status(
            {
                "gpu_inventory_revision": 3,
                "undetected_gpus": [
                    {"pci_bdf": "0000:03:00.0", "driver": "amdgpu", "undetected_for_ms": 31000}
                ],
                "skipped_controls": [
                    {"control_id": "c", "skipped_for_ms": 5, "missing_sensors": [EDGE]}
                ],
            }
        )
        assert status.gpu_inventory_revision == 3
        assert status.undetected_gpus == [UndetectedGpu("0000:03:00.0", "amdgpu", 31000)]
        assert status.skipped_controls[0].missing_sensors == [EDGE]

    def test_an_older_daemon_reports_nothing(self):
        status = parse_status({"skipped_controls": [{"control_id": "c"}]})
        assert status.gpu_inventory_revision is None
        assert status.undetected_gpus == []
        assert status.skipped_controls[0].missing_sensors == []

    def test_malformed_values_do_not_reach_the_poll_path(self, qtbot):
        status = parse_status(
            {
                "gpu_inventory_revision": "3",
                "undetected_gpus": "x",
                "skipped_controls": [
                    {"control_id": "c", "skipped_for_ms": "9", "missing_sensors": [1, EDGE]}
                ],
            }
        )
        assert status.gpu_inventory_revision is None
        assert status.undetected_gpus == []
        entry = status.skipped_controls[0]
        assert (entry.skipped_for_ms, entry.missing_sensors) == (0, [EDGE])
        _poll(AppState(), skipped_controls=status.skipped_controls)
