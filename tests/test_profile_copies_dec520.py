"""DEC-520 (`PFS-a/b/c`): no saved change to a profile is replaced without the user saying so.

A profile has two copies, the daemon's and this GUI's. Before this, a change saved while the
daemon was down was overwritten at the next start, Apply uploaded a copy read at start-up over
another client's newer one, and the read-only-header clean-up published whatever was in memory.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QMessageBox

from tests.test_dec461_missing_header_members import CPU_FAN, LATCHED_BOOT, LOCKED, _pump_profile
from tests.test_device_id_dec519 import PORT_2 as NEW_ID
from tests.test_device_id_dec519 import PORT_3 as OTHER_PORT_ID
from tests.test_device_id_dec519 import SAVED as OLD_ID
from tests.test_profile_service_daemon import FakeDaemonClient
from ventulus.api.errors import DaemonError, DaemonUnavailable
from ventulus.api.models import Capabilities, ControlCapability
from ventulus.paths import profiles_dir
from ventulus.services.profile_service import (
    ControlMember,
    CurvePoint,
    CurveType,
    LogicalControl,
    Profile,
    ProfileService,
    profile_drafts_dir,
    profile_file_path,
)
from ventulus.services.shared_fan_switch import SharedSwitchRuleError
from ventulus.ui.pages.controls_page import ControlsPage
from ventulus.ui.pages.dashboard_page import DashboardPage


@pytest.fixture(autouse=True)
def cfg(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    return tmp_path


class Daemon(FakeDaemonClient):
    """The profile store, plus the two things the real daemon does with the GUI's
    profiles folder, a registered search dir: it serves a file there when its store has
    none of that id, and it activates by path."""

    socket_path = "/nonexistent/ventulus-test.sock"  # the pages build workers from it

    def __init__(self, *profiles: Profile) -> None:
        super().__init__()
        self.running: dict | None = None
        for p in profiles:
            self.store[p.id] = p.to_dict()

    def _served(self) -> dict[str, dict]:
        files = (json.loads(f.read_text()) for f in sorted(profiles_dir().glob("*.json")))
        return {d["id"]: d for d in files} | self.store

    def list_profiles(self) -> list[dict]:
        super().list_profiles()
        return [{"id": pid, "name": d["name"]} for pid, d in self._served().items()]

    def get_profile(self, profile_id: str) -> dict:
        try:
            return super().get_profile(profile_id)
        except DaemonError as e:
            if e.status == 404 and profile_id in self._served():
                return self._served()[profile_id]
            raise

    def activate_profile(self, path: str) -> SimpleNamespace:
        self._maybe("activate_profile")
        with open(path) as f:
            self.running = json.load(f)
        return SimpleNamespace(activated=True)

    def go_down(self) -> None:
        for name in ("list_profiles", "get_profile", "create_profile", "update_profile"):
            self.raise_on[name] = DaemonUnavailable()
        self.raise_on["activate_profile"] = DaemonUnavailable()

    def come_back(self) -> None:
        self.raise_on.clear()

    def another_client_saves(self, pid: str, description: str) -> None:
        self.store[pid] = {**self.store[pid], "description": description}

    def uploads(self) -> list[str]:
        return [name for name, _ in self.calls if name in ("create", "update")]


def _session(daemon: Daemon) -> ProfileService:
    svc = ProfileService(client=daemon)
    assert svc.load() == []
    return svc


def _profile(pid: str = "p1", description: str = "original") -> Profile:
    return Profile(id=pid, name=pid.upper(), description=description)


def _member_profile(member_id: str) -> Profile:
    member = ControlMember(source="hwmon", member_id=member_id, member_label="Front")
    return Profile(id="p1", name="P1", controls=[LogicalControl(id="c", members=[member])])


def _mirror(pid: str = "p1") -> dict:
    return json.loads(profile_file_path(pid).read_text())


# ── PFS-a: a change saved while the daemon is down survives a restart ────────


class TestDraftsSurviveARestart:
    def test_an_edited_and_a_new_draft_are_both_kept_and_published_on_apply(self):
        daemon = Daemon(_profile())
        first = _session(daemon)
        daemon.go_down()
        first.get_profile("p1").description = "offline edit"
        first.save_profile(first.get_profile("p1"))
        new = first.create_profile("New offline")

        daemon.come_back()
        second = _session(daemon)

        assert second.get_profile("p1").description == "offline edit"
        assert second.get_profile(new.id).name == "New offline"
        assert _mirror()["description"] == "offline edit"
        for pid in ("p1", new.id):
            assert second.has_unpublished_changes(pid)
            assert not second.is_published(pid)
        assert daemon.store["p1"]["description"] == "original", "nothing is synced by itself"

        # Only this side changed, so Apply asks nothing.
        for pid in ("p1", new.id):
            assert second.activate(pid, client=daemon).activated
            assert second.is_published(pid)
        assert daemon.store["p1"]["description"] == "offline edit"
        assert new.id in daemon.store
        assert list(profile_drafts_dir().iterdir()) == []

    def test_a_refused_save_is_kept_too(self):
        daemon = Daemon(_profile())
        first = _session(daemon)
        daemon.raise_on["update_profile"] = DaemonError(
            code="validation_error", message="refused", status=400
        )
        first.get_profile("p1").description = "refused edit"
        first.save_profile(first.get_profile("p1"))
        daemon.come_back()

        assert _session(daemon).get_profile("p1").description == "refused edit"

    def test_a_draft_of_a_profile_deleted_in_the_daemon_is_kept(self):
        daemon = Daemon(_profile(), _profile("p2"))
        first = _session(daemon)
        daemon.go_down()
        first.get_profile("p1").description = "offline edit"
        first.save_profile(first.get_profile("p1"))
        daemon.come_back()
        del daemon.store["p1"]

        second = _session(daemon)
        assert second.get_profile("p1").description == "offline edit"
        assert second.has_unpublished_changes("p1"), "the daemon serves our mirror, not a copy"

    def test_a_draft_does_not_depend_on_the_profiles_folder(self):
        """The folder moved without its files, or its disk is not mounted."""
        daemon = Daemon(_profile())
        first = _session(daemon)
        daemon.go_down()
        first.get_profile("p1").description = "offline edit"
        first.save_profile(first.get_profile("p1"))
        new = first.create_profile("New offline")
        daemon.come_back()
        for f in profiles_dir().glob("*.json"):
            f.unlink()

        second = _session(daemon)
        assert second.get_profile("p1").description == "offline edit"
        assert second.has_unpublished_changes(new.id)
        assert second.activate("p1", client=daemon).activated
        assert daemon.running["description"] == "offline edit"

    def test_an_unedited_mirror_still_follows_the_daemon(self):
        """The opposite branch: without a draft the daemon's copy is the one shown."""
        daemon = Daemon(_profile())
        first = _session(daemon)
        daemon.go_down()
        first.save_profile(first.get_profile("p1"))  # nothing edited: not a draft
        daemon.come_back()
        daemon.another_client_saves("p1", "newer")

        second = _session(daemon)
        assert second.get_profile("p1").description == "newer"
        assert second.is_published("p1")

    def test_an_app_that_stops_before_the_daemon_answers_finds_its_draft(self, monkeypatch):
        daemon = Daemon(_profile())
        first = _session(daemon)

        def killed(*_a):
            raise KeyboardInterrupt

        first.get_profile("p1").description = "offline edit"
        # A context, never `undo()`: that would take this test's XDG redirect with it.
        with monkeypatch.context() as m, pytest.raises(KeyboardInterrupt):
            m.setattr(daemon, "update_profile", killed)
            first.save_profile(first.get_profile("p1"))

        assert _session(daemon).get_profile("p1").description == "offline edit"

    def test_a_draft_survives_a_start_without_the_daemon(self):
        daemon = Daemon(_profile())
        first = _session(daemon)
        daemon.go_down()
        first.get_profile("p1").description = "offline edit"
        first.save_profile(first.get_profile("p1"))

        offline = _session(daemon)
        assert offline.has_unpublished_changes("p1")
        daemon.come_back()
        daemon.another_client_saves("p1", "newer")
        outcome = offline.activate("p1", client=daemon)
        assert outcome.conflict is not None, "the base outlives the session"

    def test_a_damaged_record_is_reported_and_the_daemons_copy_loaded(self):
        daemon = Daemon(_profile())
        first = _session(daemon)
        daemon.go_down()
        first.get_profile("p1").description = "offline edit"
        first.save_profile(first.get_profile("p1"))
        daemon.come_back()

        record = profile_drafts_dir() / "p1.json"
        record.write_text("{")
        svc = ProfileService(client=daemon)
        errors = svc.load()
        assert [path for path, _ in errors] == [str(record)], "the user is told"
        assert svc.get_profile("p1").description == "original"
        assert record.exists()

    def test_sync_local_profiles_publishes_a_draft(self, qtbot, settings_service, cfg):
        from ventulus.ui.main_window import MainWindow

        daemon = Daemon(_profile())
        svc = _session(daemon)
        daemon.go_down()
        new = svc.create_profile("New offline")
        daemon.come_back()
        w = MainWindow(settings_service=settings_service, profile_service=svc, client=daemon)
        qtbot.addWidget(w)
        w._state.set_capabilities(Capabilities(control=ControlCapability(profile_storage=True)))
        assert svc.has_unpublished_changes(new.id), "precondition"

        w.settings_page.run_profile_import(auto=False)

        assert new.id in daemon.store, "precondition: uploaded"
        assert svc.is_published(new.id)
        assert not _session(daemon).has_unpublished_changes(new.id)

    def test_deleting_a_draft_forgets_it(self):
        daemon = Daemon(_profile(), _profile("p2"))
        svc = _session(daemon)
        daemon.raise_on["update_profile"] = DaemonUnavailable()
        svc.get_profile("p1").description = "offline edit"
        svc.save_profile(svc.get_profile("p1"))
        daemon.come_back()
        assert svc.delete_profile("p1")
        assert {p.id for p in _session(daemon).profiles} == {"p2"}

    def test_demo_and_local_sessions_record_nothing(self):
        svc = ProfileService()
        svc.load()
        svc.create_profile("Local")
        assert not profile_drafts_dir().exists()


# ── PFS-b: Apply and Save never replace a newer daemon copy unasked ──────────


class TestTheDaemonsNewerCopy:
    def test_apply_without_edits_runs_and_keeps_it(self):
        daemon = Daemon(_profile())
        svc = _session(daemon)
        daemon.another_client_saves("p1", "newer")

        outcome = svc.activate("p1", client=daemon)

        assert outcome.activated
        assert daemon.store["p1"]["description"] == "newer"
        assert daemon.running["description"] == "newer"
        assert svc.get_profile("p1").description == "newer"
        assert daemon.uploads() == []

    def test_a_session_started_offline_does_the_same(self):
        daemon = Daemon(_profile())
        _session(daemon)
        daemon.go_down()
        svc = _session(daemon)
        daemon.come_back()
        daemon.another_client_saves("p1", "newer")

        assert svc.activate("p1", client=daemon).activated
        assert daemon.store["p1"]["description"] == "newer"

    def test_edits_on_an_unchanged_daemon_copy_are_published_unasked(self):
        daemon = Daemon(_profile())
        svc = _session(daemon)
        svc.get_profile("p1").description = "mine"
        assert svc.activate("p1", client=daemon).activated
        assert daemon.store["p1"]["description"] == "mine"
        # And again: the base follows each upload.
        svc.get_profile("p1").description = "mine too"
        assert svc.save_profile(svc.get_profile("p1")).conflict is None
        assert daemon.store["p1"]["description"] == "mine too"

    def test_both_changed_uploads_and_runs_nothing_until_answered(self):
        daemon = Daemon(_profile())
        svc = _session(daemon)
        daemon.another_client_saves("p1", "theirs")
        svc.get_profile("p1").description = "mine"

        outcome = svc.activate("p1", client=daemon)

        assert not outcome.activated
        assert outcome.conflict.remote.description == "theirs"
        assert daemon.running is None and daemon.uploads() == []
        assert _mirror()["description"] == "mine"

        svc.resolve_conflict(outcome.conflict, keep_local=True)
        # A third version arrives while the user was deciding: ask again.
        daemon.another_client_saves("p1", "theirs again")
        again = svc.activate("p1", client=daemon)
        assert again.conflict is not None and again.conflict.remote.description == "theirs again"

        svc.resolve_conflict(again.conflict, keep_local=True)
        assert svc.activate("p1", client=daemon).activated
        assert daemon.store["p1"]["description"] == daemon.running["description"] == "mine"

    def test_the_same_change_on_both_sides_is_no_conflict(self):
        daemon = Daemon(_profile())
        svc = _session(daemon)
        daemon.another_client_saves("p1", "same")
        svc.get_profile("p1").description = "same"
        assert svc.activate("p1", client=daemon).activated

    def test_a_daemon_copy_that_cannot_be_read_is_not_replaced(self):
        daemon = Daemon(_profile())
        svc = _session(daemon)
        daemon.fail_get["p1"] = DaemonError(code="internal_error", message="busy", status=500)
        svc.get_profile("p1").description = "mine"

        outcome = svc.activate("p1", client=daemon)

        assert not outcome.activated and "busy" in outcome.error
        assert daemon.uploads() == [] and daemon.running is None
        assert _mirror()["description"] == "mine"
        assert "busy" in svc.rejection("p1")[0]

    def test_an_id_the_daemon_respelled_is_not_another_clients_change(self):
        """DEC-519: a GET follows a device to its port-based id; nobody saved."""
        daemon = Daemon(_member_profile(OLD_ID))
        svc = _session(daemon)
        daemon.store["p1"] = _member_profile(NEW_ID).to_dict()
        svc.get_profile("p1").description = "mine"
        outcome = svc.activate("p1", client=daemon)
        assert outcome.conflict is None and outcome.activated

        # The opposite branch: the same kind of device on another port is a change.
        daemon.store["p1"] = _member_profile(OTHER_PORT_ID).to_dict()
        svc.get_profile("p1").controls[0].members[0].member_id = NEW_ID
        svc.get_profile("p1").description = "mine again"
        assert svc.activate("p1", client=daemon).conflict is not None

    def test_a_daemon_copy_naming_another_profile_is_not_taken(self):
        daemon = Daemon(_profile(), _profile("p2"))
        svc = _session(daemon)
        daemon.store["p1"] = {**daemon.store["p2"], "description": "misfiled"}

        outcome = svc.activate("p1", client=daemon)

        assert not outcome.activated and "p2" in outcome.error
        assert svc.get_profile("p2").description == "original"
        assert daemon.uploads() == [] and daemon.running is None

    def test_a_profile_deleted_in_the_daemon_is_put_back_by_apply(self):
        daemon = Daemon(_profile(), _profile("p2"))
        svc = _session(daemon)
        del daemon.store["p1"]
        assert svc.activate("p1", client=daemon).activated
        assert "p1" in daemon.store

    def test_revert_moves_the_base(self):
        daemon = Daemon(_profile())
        svc = _session(daemon)
        daemon.another_client_saves("p1", "newer")
        svc.reload_profile("p1").description = "mine, on the newer copy"
        assert svc.activate("p1", client=daemon).activated
        assert daemon.store["p1"]["description"] == "mine, on the newer copy"


# ── The question, through the pages ──────────────────────────────────────────


@pytest.fixture
def answer(monkeypatch):
    """Press a button of the conflict dialog by its text; records what was asked."""
    asked: list[str] = []
    state = {"button": None}

    def _exec(box):
        asked.append(box.text())
        state["clicked"] = next(
            b for b in box.buttons() if b.text().replace("&", "") == state["button"]
        )
        return 0

    monkeypatch.setattr(QMessageBox, "exec", _exec)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda _box: state["clicked"])

    def _set(button: str) -> list[str]:
        state["button"] = button
        return asked

    return _set


def _conflicted(daemon: Daemon) -> ProfileService:
    svc = _session(daemon)
    daemon.another_client_saves("p1", "theirs")
    svc.get_profile("p1").description = "mine"
    return svc


class TestTheQuestion:
    def _page(self, qtbot, app_state, svc, daemon) -> ControlsPage:
        page = ControlsPage(state=app_state, profile_service=svc, client=daemon)
        qtbot.addWidget(page)
        page.select_profile("p1")
        page._set_unsaved(True)
        return page

    @pytest.mark.parametrize(
        ("button", "stored", "shown", "chip"),
        [
            ("Keep My Copy", "mine", "mine", "Settings saved"),
            ("Use the Daemon's Copy", "theirs", "theirs", "Using the daemon's copy"),
            ("Cancel", "theirs", "mine", "not published"),
        ],
    )
    def test_save(self, qtbot, app_state, answer, button, stored, shown, chip):
        daemon = Daemon(_profile())
        svc = _conflicted(daemon)
        page = self._page(qtbot, app_state, svc, daemon)
        asked = answer(button)

        page._save_btn.click()

        assert len(asked) == 1 and "P1" in asked[0]
        assert daemon.store["p1"]["description"] == stored
        assert svc.get_profile("p1").description == shown
        assert page._get_current_profile().description == shown
        assert chip in page._unsaved_label.text()
        assert not page.has_unsaved_changes()
        assert svc.is_published("p1") is (button != "Cancel")

    @pytest.mark.parametrize("edited", [True, False])
    @pytest.mark.parametrize(
        ("error", "why"),
        [
            (DaemonError(code="internal_error", message="busy", status=500), "could not be read"),
            (DaemonUnavailable(), "daemon offline"),
        ],
    )
    def test_save_reapplies_nothing_when_the_copies_cannot_be_compared(
        self, qtbot, app_state, edited, error, why
    ):
        daemon = Daemon(_profile())
        svc = _session(daemon)
        svc.set_active("p1")
        page = self._page(qtbot, app_state, svc, daemon)
        if edited:
            svc.get_profile("p1").description = "mine"
        daemon.another_client_saves("p1", "theirs")
        daemon.fail_get["p1"] = error

        page._save_btn.click()

        assert daemon.running is None and daemon.uploads() == []
        assert why in page._unsaved_label.text()
        assert ("busy" in page._unsaved_label.toolTip()) is ("read" in why)

    def test_save_of_the_active_profile_runs_the_copy_chosen(self, qtbot, app_state, answer):
        daemon = Daemon(_profile())
        svc = _conflicted(daemon)
        svc.set_active("p1")
        page = self._page(qtbot, app_state, svc, daemon)
        answer("Use the Daemon's Copy")
        page._save_btn.click()
        assert daemon.running["description"] == "theirs"

    @pytest.mark.parametrize(
        ("button", "runs"),
        [("Keep My Copy", "mine"), ("Use the Daemon's Copy", "theirs"), ("Cancel", None)],
    )
    def test_dashboard_apply(self, qtbot, app_state, answer, button, runs):
        daemon = Daemon(_profile())
        svc = _conflicted(daemon)
        page = DashboardPage(state=app_state, profile_service=svc, client=daemon)
        qtbot.addWidget(page)
        page.populate_profiles()
        page._profile_combo.setCurrentIndex(page._profile_combo.findData("p1"))
        failures: list[str] = []
        page.activation_failed.connect(failures.append)
        asked = answer(button)

        page._apply_btn.click()

        assert len(asked) == 1
        assert (daemon.running or {}).get("description") == runs
        assert svc.active_id == ("p1" if runs else "")
        assert failures == [], "a cancelled question is not a failure"
        assert page._apply_btn.text() == ("Applied!" if runs else "Apply")

    @pytest.mark.parametrize(("button", "runs"), [("Keep My Copy", "mine"), ("Cancel", None)])
    def test_sidebar_apply(self, qtbot, settings_service, answer, button, runs):
        from ventulus.ui.main_window import MainWindow

        daemon = Daemon(_profile())
        svc = _conflicted(daemon)
        w = MainWindow(settings_service=settings_service, profile_service=svc, client=daemon)
        qtbot.addWidget(w)
        asked = answer(button)

        w.sidebar.apply_profile_btn.click()

        assert len(asked) == 1
        assert (daemon.running or {}).get("description") == runs
        assert w._activation_failure_text is None
        combo = w.sidebar.profile_combo
        assert combo.itemText(combo.findData("p1")) == (
            "P1 (active)" if runs else "P1 (not published)"
        )


# ── PFS-c: an automatic correction publishes itself and nothing else ─────────


class TestTheReadOnlySweepOnARealWindow:
    def _window(self, qtbot, settings_service, svc, daemon):
        from ventulus.ui.main_window import MainWindow

        w = MainWindow(settings_service=settings_service, profile_service=svc, client=daemon)
        qtbot.addWidget(w)
        return w

    @staticmethod
    def _members(document: dict) -> list[str]:
        return [m["member_id"] for m in document["controls"][1]["members"]]

    def test_a_published_profile_is_corrected_in_the_daemon(self, qtbot, settings_service):
        daemon = Daemon(_pump_profile())
        svc = _session(daemon)
        w = self._window(qtbot, settings_service, svc, daemon)
        w._state.set_hwmon_headers(LATCHED_BOOT)
        assert w._headers_sanitization_done
        assert self._members(daemon.store["p1"]) == [CPU_FAN]

    def test_a_draft_and_an_unsaved_edit_stay_unpublished(self, qtbot, settings_service):
        unsaved = _pump_profile()
        unsaved.id = "p2"
        daemon = Daemon(_pump_profile(), unsaved)
        svc = _session(daemon)
        daemon.raise_on["update_profile"] = DaemonUnavailable()
        svc.get_profile("p1").description = "draft"
        svc.save_profile(svc.get_profile("p1"))
        daemon.come_back()
        daemon.calls.clear()
        w = self._window(qtbot, settings_service, svc, daemon)
        svc.get_profile("p2").description = "not saved"

        w._state.set_hwmon_headers(LATCHED_BOOT)

        assert daemon.uploads() == []
        for pid in ("p1", "p2"):
            assert daemon.store[pid]["description"] == ""
            assert self._members(daemon.store[pid]) == [CPU_FAN, LOCKED]
            assert self._members(svc.get_profile(pid).to_dict()) == [CPU_FAN]
        assert _mirror("p2")["description"] == "", "nor is the unsaved edit written here"

    def test_a_stale_copy_is_refreshed_then_corrected(self, qtbot, settings_service):
        daemon = Daemon(_pump_profile())
        svc = _session(daemon)
        daemon.another_client_saves("p1", "newer")
        w = self._window(qtbot, settings_service, svc, daemon)

        w._state.set_hwmon_headers(LATCHED_BOOT)

        assert daemon.store["p1"]["description"] == "newer"
        assert self._members(daemon.store["p1"]) == [CPU_FAN]
        assert svc.get_profile("p1").description == "newer"

    def test_an_adopted_copy_the_save_rule_refuses_still_reaches_the_page(
        self, qtbot, settings_service, monkeypatch
    ):
        """Otherwise an open editor goes on editing a curve no longer in the profile."""
        profile = _pump_profile()
        profile.curves[0].type = CurveType.GRAPH  # a flat curve has no point editor
        profile.curves[0].points = [CurvePoint(30, 30), CurvePoint(80, 100)]
        daemon = Daemon(profile)
        svc = _session(daemon)
        w = self._window(qtbot, settings_service, svc, daemon)
        page = w.controls_page
        page.select_profile("p1")
        page._on_edit_curve("k1")
        assert page._editing_curve_id == "k1", "precondition"
        daemon.another_client_saves("p1", "newer")
        monkeypatch.setattr(
            svc, "shared_switch_error", lambda _p: SharedSwitchRuleError([], "add the others")
        )

        w._state.set_hwmon_headers(LATCHED_BOOT)

        assert svc.get_profile("p1").description == "newer", "precondition: adopted"
        assert page._editing_curve_id is None

    def test_a_correction_kept_in_memory_is_not_an_edit_of_the_users(self, qtbot, settings_service):
        daemon = Daemon(_pump_profile())
        svc = _session(daemon)
        w = self._window(qtbot, settings_service, svc, daemon)
        daemon.go_down()
        w._state.set_hwmon_headers(LATCHED_BOOT)
        daemon.come_back()
        assert self._members(svc.get_profile("p1").to_dict()) == [CPU_FAN], "precondition"
        daemon.another_client_saves("p1", "newer")

        outcome = svc.activate("p1", client=daemon)
        assert outcome.activated and outcome.conflict is None
        assert daemon.store["p1"]["description"] == "newer"
