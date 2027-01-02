"""DEC-519: what was saved for a USB cooler or SMBus chip follows the device.

The daemon names both by where they sit instead of by a number the kernel hands
out. Tests here pin:

* the GUI's parser and rule agree with the daemon's, on the shared oracle;
* fan names, notes, chart settings and profile members saved against the old form
  follow the header when the headers arrive, and only to the one it must mean;
* nothing is published that the user did not save.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ventulus.api.models import HwmonHeader, SensorReading
from ventulus.knowledge.device_id import parse_device_id, resolve_saved_id
from ventulus.services.fan_alias_seed import _is_raw_id
from ventulus.services.profile_service import (
    ControlMember,
    CurveConfig,
    LogicalControl,
    Profile,
    follow_member_ids,
)
from ventulus.services.pwm_report.compare import rename_key
from ventulus.services.saved_id_migration import find_header_id_moves

FIXTURE = Path(__file__).parent / "fixtures" / "usb_device_ids.json"
_ORACLE = json.loads(FIXTURE.read_text())
_DAEMON_FIXTURE = (
    Path(__file__).parents[2]
    / "ventulusd"
    / "daemon"
    / "tests"
    / "fixtures"
    / "usb_device_ids.json"
)

SAVED = "hwmon:nzxtsmart2:0003:1E71:2007.000A:pwm1:pwm1"
SAVED_2 = "hwmon:nzxtsmart2:0003:1E71:2007.0003:pwm1:pwm1"
PORT_2 = "hwmon:nzxtsmart2:usb-1e71-2007-0000-15-00.0-p2-i0:pwm1:pwm1"
PORT_3 = "hwmon:nzxtsmart2:usb-1e71-2007-0000-15-00.0-p3-i0:pwm1:pwm1"
BOARD = "hwmon:it8696:it87.2624:pwm1:pwm1"


# ── the shared oracle ───────────────────────────────────────────────────


@pytest.mark.parametrize("case", _ORACLE["parse"], ids=lambda c: c["id"])
def test_parse_matches_the_cross_stack_oracle(case):
    got = parse_device_id(case["id"])
    assert (None if got is None else vars(got)) == case["expect"]


@pytest.mark.parametrize("case", _ORACLE["resolve"], ids=lambda c: c["why"])
def test_resolve_matches_the_cross_stack_oracle(case):
    got = resolve_saved_id(case["saved"], case["live"], case.get("unavailable", []))
    assert got == case["expect"]


def test_the_oracle_contains_every_form_and_real_moves():
    forms = {(c["expect"]["bus"], c["expect"]["legacy"]) for c in _ORACLE["parse"] if c["expect"]}
    assert forms == {("usb", True), ("usb", False), ("i2c", True), ("i2c", False)}
    moved = [c for c in _ORACLE["resolve"] if c["expect"] not in (None, c["saved"])]
    assert len(moved) >= 4


@pytest.mark.parametrize("case", _ORACLE["meet"], ids=lambda c: f"{c['moved']}+{c['live']}")
@pytest.mark.parametrize("swapped", [False, True])
def test_the_member_kept_matches_the_cross_stack_oracle(case, swapped):
    pair = [(SAVED, case["moved"]), (PORT_2, case["live"])]
    p = _profile(pair[::-1] if swapped else pair)
    follow_member_ids(p, [PORT_2])
    assert _members(p) == [[(PORT_2, case["keep"])]]


@pytest.mark.skipif(not _DAEMON_FIXTURE.exists(), reason="daemon repo not checked out")
def test_device_id_fixture_copies_are_byte_identical():
    assert FIXTURE.read_bytes() == _DAEMON_FIXTURE.read_bytes()


@pytest.mark.parametrize("header", [PORT_2, "hwmon:nct7802:i2c-0000-00-14.0-p0-002e:pwm1:pwm1"])
def test_the_new_ids_split_on_colons(header):
    """Two parsers count ``:`` segments, which the old USB form broke."""
    assert rename_key(header) == header.rpartition(":")[0]
    assert _is_raw_id("pwm1", header)


# ── profile members ─────────────────────────────────────────────────────


def _profile(*controls: list[tuple[str, str]]) -> Profile:
    return Profile(
        id="p",
        name="P",
        controls=[
            LogicalControl(
                id=f"c{n}",
                name=f"c{n}",
                members=[
                    ControlMember(source="hwmon", member_id=i, member_label=label)
                    for i, label in members
                ],
            )
            for n, members in enumerate(controls)
        ],
    )


def _members(profile: Profile) -> list[list[tuple[str, str]]]:
    return [[(m.member_id, m.member_label) for m in c.members] for c in profile.controls]


class TestMembers:
    def test_a_member_follows_its_header(self):
        p = _profile([(SAVED, "Front"), (BOARD, "Rear")])
        assert follow_member_ids(p, [PORT_2, BOARD]) == {SAVED: PORT_2}
        assert _members(p) == [[(PORT_2, "Front"), (BOARD, "Rear")]]

    @pytest.mark.parametrize(
        ("controls", "live"),
        [
            ([[(SAVED, "a")]], [PORT_2, PORT_3]),
            ([[(PORT_2, "a")]], [PORT_3]),
            ([[(SAVED, "a")], [(SAVED_2, "b")]], [PORT_2]),
            ([[(SAVED, "a")], [(PORT_2, "b")]], [PORT_2]),
        ],
        ids=["two identical hubs", "another port", "two controls meet", "one names it exactly"],
    )
    def test_nothing_moves_on_a_guess(self, controls, live):
        p = _profile(*controls)
        assert follow_member_ids(p, live) == {}
        assert _members(p) == controls


def test_two_saved_names_for_one_fan_stay_where_they_are():
    assert find_header_id_moves([SAVED], [PORT_2]) == {SAVED: PORT_2}
    assert find_header_id_moves([SAVED, SAVED_2], [PORT_2]) == {}
    assert find_header_id_moves([SAVED, PORT_2], [PORT_2]) == {}


# ── the main window hook ────────────────────────────────────────────────


def _header(hid: str, *, writable: bool = True) -> HwmonHeader:
    return HwmonHeader(id=hid, label="pwm1", chip_name=hid.split(":")[1], is_writable=writable)


class TestMainWindowHook:
    def _seed(self, settings_service, profile_service):
        settings_service.update(
            fan_aliases={SAVED: "Front"},
            hardware_notes={SAVED: {"notes": "A12"}},
            series_colors={f"fan:{SAVED}:rpm": "#123456"},
            hidden_chart_series=[f"fan:{SAVED}:rpm"],
        )
        profile = _profile([(SAVED, "Front")])
        profile_service._profiles[profile.id] = profile
        profile_service.save_profile(profile)
        return profile

    def _window(self, qtbot, settings_service, profile_service, **kw):
        from ventulus.ui.main_window import MainWindow

        w = MainWindow(settings_service=settings_service, profile_service=profile_service, **kw)
        qtbot.addWidget(w)
        return w

    def test_the_headers_arriving_re_keys_every_store(
        self, qtbot, settings_service, profile_service
    ):
        self._seed(settings_service, profile_service)
        notes = dict(settings_service.settings.hardware_notes)
        assert list(notes) == [SAVED], "precondition"
        w = self._window(qtbot, settings_service, profile_service)
        painted: list[str] = []
        w._state.fan_alias_changed.connect(lambda fid, _name: painted.append(fid))
        w._state.set_hwmon_headers([_header(PORT_2), _header(BOARD)])

        s = settings_service.settings
        assert s.fan_aliases == {PORT_2: "Front"}
        assert w._state.fan_display_name(PORT_2) == "Front"
        assert painted == [PORT_2]
        assert s.hardware_notes == {PORT_2: notes[SAVED]}
        assert s.series_colors == {f"fan:{PORT_2}:rpm": "#123456"}
        assert w.dashboard_page._chart.color_for_key(f"fan:{PORT_2}:rpm") == "#123456"
        assert s.hidden_chart_series == [f"fan:{PORT_2}:rpm"]
        saved = profile_service.reload_profile("p")
        assert _members(saved) == [[(PORT_2, "Front")]], "persisted, not just mutated"
        event = [e for e in w._diag.events if "fan header id(s) now follow" in e.message]
        assert len(event) == 1
        assert f"{SAVED} → {PORT_2}" in event[0].message

        w._state.set_hwmon_headers([_header(PORT_2), _header(BOARD)])
        assert len([e for e in w._diag.events if "fan header id(s)" in e.message]) == 1

    def test_two_identical_hubs_leave_everything_alone(
        self, qtbot, settings_service, profile_service
    ):
        profile = self._seed(settings_service, profile_service)
        w = self._window(qtbot, settings_service, profile_service)
        w._state.set_hwmon_headers([_header(PORT_2), _header(PORT_3)])
        assert settings_service.settings.fan_aliases == {SAVED: "Front"}
        assert _members(profile) == [[(SAVED, "Front")]]

    def test_members_move_before_the_read_only_sweep(
        self, qtbot, settings_service, profile_service
    ):
        """DEC-102's sweep runs once, on the first headers. Were it first, a member
        whose header is read-only would be kept as "missing" for good."""
        profile = self._seed(settings_service, profile_service)
        w = self._window(qtbot, settings_service, profile_service)
        w._state.set_hwmon_headers([_header(PORT_2, writable=False), _header(BOARD)])
        assert _members(profile) == [[]]

    def test_an_unpublished_draft_is_re_keyed_but_not_uploaded(
        self, qtbot, settings_service, profile_service, monkeypatch
    ):
        profile = self._seed(settings_service, profile_service)
        w = self._window(qtbot, settings_service, profile_service)
        monkeypatch.setattr(profile_service, "_client", MagicMock())
        assert not profile_service.is_published(profile.id), "precondition"
        saved: list[str] = []
        monkeypatch.setattr(profile_service, "save_profile", lambda p: saved.append(p.id))
        w._state.set_hwmon_headers([_header(PORT_2)])
        assert saved == []
        assert _members(profile) == [[(PORT_2, "Front")]]

    def test_demo_mode_never_re_keys(self, qtbot, settings_service, profile_service):
        self._seed(settings_service, profile_service)
        w = self._window(qtbot, settings_service, profile_service, demo_mode=True)
        w._state.set_hwmon_headers([_header(PORT_2)])
        assert settings_service.settings.series_colors == {f"fan:{SAVED}:rpm": "#123456"}

    @pytest.mark.parametrize(("headers", "moves"), [([PORT_2], True), ([PORT_2, PORT_3], False)])
    def test_a_coolant_curve_follows_the_cooler(
        self, qtbot, settings_service, profile_service, headers, moves
    ):
        """The sensor half, for USB: the DEC-492 hook now follows every saved id, and
        not to the cooler that is left of two the headers name."""
        saved, live = SAVED.replace("pwm1:pwm1", "Coolant"), PORT_2.replace("pwm1:pwm1", "Coolant")
        profile = Profile(id="p", name="P", curves=[CurveConfig(id="c", name="c", sensor_id=saved)])
        profile_service._profiles[profile.id] = profile
        w = self._window(qtbot, settings_service, profile_service)
        w._state.set_hwmon_headers([_header(h) for h in headers])
        w._state.set_sensors(
            [
                SensorReading(
                    id=live,
                    kind="coolant_temp",
                    label="Coolant",
                    value_c=30.0,
                    source="hwmon",
                    chip_name="nzxtsmart2",
                )
            ]
        )
        assert profile.curves[0].sensor_id == (live if moves else saved)
