"""Settings changes nothing the user did not ask for (GUI audit 2027-01-02, B16).

`SET-a`: scrolling the page with the pointer over a field changed the field, and
for the daemon's fields wrote it: the coolant emergency limit among them.
`SET-c`: opening the page froze the window while the daemon did not answer.
`SET-b`: Import Config replaced the whole fan-name map, so an empty or malformed
one cleared every name, and a failure part-way hid what had already changed.
"""

from __future__ import annotations

import json
import socket
import threading
import time

import pytest
from PySide6.QtCore import QPoint, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractSpinBox, QApplication, QComboBox, QMessageBox

from tests.settings_reads import own, serve_reads, settle
from tests.test_daemon_config_dec243 import _ConfigClient, _default_config, _key
from tests.test_preferred_sensors_ui import _inventory
from ventulus.api.client import DaemonClient
from ventulus.api.errors import DaemonTimeout
from ventulus.api.models import Capabilities, ControlCapability, parse_config_write
from ventulus.paths import app_settings_path, profiles_dir, themes_dir
from ventulus.services.app_settings_service import AppSettingsService
from ventulus.ui.pages.diagnostics_workers import SettingsReads, _SettingsReadWorker
from ventulus.ui.pages.settings_page import SettingsPage

COOLANT = "safety.coolant_limit_c"


class _Client(_ConfigClient):
    """The config stand-in plus the preferred sensors, recording every write."""

    def inventory_hwmon(self):
        return _inventory()

    def set_preferred_cpu_sensor(self, sensor_id):
        self.writes.append(("cpu", sensor_id))

    def set_preferred_mb_sensor(self, sensor_id):
        self.writes.append(("mb", sensor_id))

    def set_coolant_limit(self, limit):
        self.writes.append((COOLANT, limit))
        self._config = _with_coolant(limit)
        return parse_config_write({"updated": True, "key": COOLANT, "value": limit})


def _with_coolant(limit: int):
    cfg = _default_config()
    at = next(i for i, k in enumerate(cfg.keys) if k.key == COOLANT)
    cfg.keys[at] = _key(COOLANT, limit, running_value=limit, mutable=True)
    return cfg


def _page(qtbot, monkeypatch, app_state, settings_service, client, *, serve=True) -> SettingsPage:
    app_state.capabilities = Capabilities(
        control=ControlCapability(exit_floor=True, cooling_failure_detection=True)
    )
    if serve:
        serve_reads(monkeypatch, client)
    page = SettingsPage(state=app_state, settings_service=settings_service, client=client)
    own(qtbot, page)
    page.resize(1100, 600)
    return page


def _value(field) -> object:
    return field.currentIndex() if isinstance(field, QComboBox) else field.value()


# ── SET-a ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("focused", [False, True])
def test_the_wheel_over_any_field_scrolls_the_page_and_writes_nothing(
    qtbot, monkeypatch, app_state, settings_service, focused
):
    """Real wheel events, delivered by Qt to whatever is under the pointer. With
    focus too: a field keeps it after an edit, and the user then scrolls on."""
    client = _Client()
    page = _page(qtbot, monkeypatch, app_state, settings_service, client)
    page.show()
    page.activateWindow()
    settle(qtbot, page)
    bar = page._app_scroll.verticalScrollBar()
    # The whole population, so a field added later is covered too.
    fields = [*page.findChildren(QAbstractSpinBox), *page.findChildren(QComboBox)]
    assert {page._coolant_limit_spin, page._exit_floor_spin, page._pref_cpu_combo} <= set(fields)

    for field in fields:
        assert field.isEnabled(), f"precondition: {field.objectName()} can be edited"
        page._app_scroll.ensureWidgetVisible(field)
        (field if focused else page._app_scroll).setFocus()
        QApplication.processEvents()
        before, scrolled = _value(field), bar.value()
        # Away from the end the page already sits at; both directions edit a field.
        notch = -120 if scrolled < bar.maximum() else 120
        QTest.wheelEvent(
            page.windowHandle(), field.mapTo(page, field.rect().center()), QPoint(0, notch)
        )
        QApplication.processEvents()
        assert _value(field) == before, field.objectName()
        assert bar.value() != scrolled, f"the page did not scroll over {field.objectName()}"
        assert field.hasFocus() is focused, field.objectName()

    page._app_scroll.setFocus()  # a focus-out is what sends a spin box's value
    QApplication.processEvents()
    assert client.writes == []


def test_the_keyboard_still_changes_a_field(qtbot, monkeypatch, app_state, settings_service):
    client = _Client()
    page = _page(qtbot, monkeypatch, app_state, settings_service, client)
    page.show()
    settle(qtbot, page)
    spin = page._coolant_limit_spin
    before = spin.value()
    spin.setFocus()
    QTest.keyClick(spin, Qt.Key.Key_Up)
    QTest.keyClick(spin, Qt.Key.Key_Return)
    assert client.writes == [(COOLANT, before + 1)]


# ── SET-c ──────────────────────────────────────────────────────────────────


@pytest.fixture
def silent_daemon(tmp_path):
    """A daemon that accepts connections and never answers; yields its path."""
    path = str(tmp_path / "silent.sock")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(8)
    accepted: list[socket.socket] = []
    stop = threading.Event()

    def accept():
        while not stop.is_set():
            try:
                accepted.append(server.accept()[0])
            except OSError:
                return

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()

    def hang_up():
        """Drop every caller, which ends a read long before its timeout."""
        stop.set()
        server.shutdown(socket.SHUT_RDWR)
        server.close()
        for conn in accepted:
            conn.close()

    yield path, accepted, hang_up
    if not stop.is_set():
        hang_up()
    thread.join(2)


def test_opening_settings_keeps_the_window_running_while_the_daemon_is_silent(
    qtbot, monkeypatch, app_state, settings_service, silent_daemon
):
    path, accepted, hang_up = silent_daemon
    client = DaemonClient(socket_path=path)
    page = _page(qtbot, monkeypatch, app_state, settings_service, client, serve=False)
    ticks: list[float] = []
    timer = QTimer()
    timer.timeout.connect(lambda: ticks.append(time.monotonic()))
    timer.start(10)

    started = time.monotonic()
    page.show()
    opened = time.monotonic() - started
    try:
        qtbot.waitUntil(lambda: bool(accepted) and len(ticks) >= 20, timeout=3000)
        assert opened < 2, f"opening the page took {opened:.1f} s"
        assert page._read_in_flight, "precondition: the daemon has still not answered"
        # Nothing is known yet, so nothing can be sent: the spin box holds Qt's
        # minimum, the lowest limit there is.
        assert not page._coolant_limit_spin.isEnabled()
    finally:
        timer.stop()
        hang_up()
    settle(qtbot, page)
    assert "Daemon unavailable" in page._daemon_cfg_note.text()
    assert "Daemon unavailable" in page._pref_result_label.text()
    client.close()


def test_one_timeout_ends_the_round_of_reads(qapp):
    """Each further read would only wait out another timeout of its own."""
    calls: list[str] = []

    class _Hung:
        def __getattr__(self, name):
            def call():
                calls.append(name)
                raise DaemonTimeout()

            return call

    worker = _SettingsReadWorker("/tmp/x.sock")
    worker._ensure_client = lambda: _Hung()
    replies: list[SettingsReads] = []
    worker.done.connect(replies.append)
    worker.do_read(SettingsReads(0, 0), True, True)
    assert len(calls) == 1
    (reply,) = replies
    assert all(isinstance(p, DaemonTimeout) for p in (reply.config, reply.inventory))


class _GatedClient(_Client):
    """Holds each background config read until released, answering as of its start."""

    def __init__(self):
        super().__init__()
        self.gate = threading.Event()
        self.gate.set()
        self.waiting = threading.Event()

    def get_daemon_config(self):
        answer = self._config
        if threading.current_thread() is not threading.main_thread():
            self.waiting.set()
            assert self.gate.wait(5)
        return answer


def _start_a_slow_reread(qtbot, page, client, app_state) -> None:
    """Open the page, then have a capabilities refresh start a read that is held."""
    page.show()
    page.activateWindow()
    settle(qtbot, page)
    client.gate.clear()
    client.waiting.clear()
    app_state.set_capabilities(app_state.capabilities)
    qtbot.waitUntil(client.waiting.is_set, timeout=2000)


def test_an_answer_from_before_a_write_does_not_undo_it_on_screen(
    qtbot, monkeypatch, app_state, settings_service
):
    client = _GatedClient()
    page = _page(qtbot, monkeypatch, app_state, settings_service, client)
    _start_a_slow_reread(qtbot, page, client, app_state)
    spin = page._coolant_limit_spin
    old = spin.value()

    spin.setValue(old - 5)
    spin.editingFinished.emit()
    assert client.writes == [(COOLANT, old - 5)], "precondition"
    client.gate.set()
    settle(qtbot, page)

    assert spin.value() == old - 5
    spin.editingFinished.emit()  # and leaving the field must not write the old one back
    assert client.writes == [(COOLANT, old - 5)]


@pytest.mark.parametrize("keys", ["5", "55"])
def test_an_answer_does_not_replace_a_value_being_typed(
    qtbot, monkeypatch, app_state, settings_service, keys
):
    client = _GatedClient()
    page = _page(qtbot, monkeypatch, app_state, settings_service, client)
    _start_a_slow_reread(qtbot, page, client, app_state)
    spin = page._coolant_limit_spin
    spin.setFocus()
    qtbot.waitUntil(spin.hasFocus, timeout=1000)
    shown = spin.value()
    spin.selectAll()
    QTest.keyClicks(spin, keys)
    typed = spin.text()
    assert keys in typed, "precondition"
    if keys == "5":
        assert spin.value() == shown, "precondition: half a number has not changed the value"

    client.gate.set()
    settle(qtbot, page)
    assert spin.text() == typed


def test_a_request_made_during_a_read_is_answered_after_it(
    qtbot, monkeypatch, app_state, settings_service
):
    """A daemon restart noticed mid-read must still be shown."""
    client = _GatedClient()
    page = _page(qtbot, monkeypatch, app_state, settings_service, client)
    _start_a_slow_reread(qtbot, page, client, app_state)
    client._config = _with_coolant(48)  # the answer on its way is older than this
    app_state.set_capabilities(app_state.capabilities)

    client.gate.set()
    qtbot.waitUntil(lambda: page._coolant_limit_spin.value() == 48, timeout=2000)


def test_closing_the_window_stops_the_read_thread(qtbot, monkeypatch, app_state, settings_service):
    from ventulus.ui.main_window import MainWindow

    window = MainWindow(state=app_state, settings_service=settings_service, demo_mode=True)
    qtbot.addWidget(window)
    page = window.settings_page
    client = _Client()
    serve_reads(monkeypatch, client)
    page._client = client
    page._read_from_daemon(config=True)
    settle(qtbot, page)
    thread = page._read_thread
    assert thread.isRunning(), "precondition"
    window.close()
    assert thread.isFinished()


def test_closing_the_window_waits_for_a_read_the_daemon_is_not_answering(
    qtbot, monkeypatch, caplog, app_state, settings_service, silent_daemon
):
    """Closing the client does not end that read; only its own timeout does."""
    path, accepted, _hang_up = silent_daemon
    client = DaemonClient(socket_path=path, timeout=0.5)
    page = _page(qtbot, monkeypatch, app_state, settings_service, client)
    page.show()
    qtbot.waitUntil(lambda: bool(accepted), timeout=3000)
    thread = page._read_thread
    page.cleanup()
    assert thread.isFinished()
    assert "terminating" not in caplog.text


def test_an_answer_that_arrives_while_closing_starts_nothing(
    qtbot, monkeypatch, app_state, settings_service
):
    """Qt still delivers a queued call after a disconnect, here with a second
    request waiting: a thread started then has no owner and aborts the app."""
    client = _GatedClient()
    page = _page(qtbot, monkeypatch, app_state, settings_service, client)
    _start_a_slow_reread(qtbot, page, client, app_state)
    page._read_from_daemon(config=True)
    assert page._reads_queued == (False, True), "precondition"
    thread = page._read_thread
    client.gate.set()
    thread.quit()
    assert thread.wait(2000)  # the answer is posted now, and not yet delivered
    assert page._read_in_flight, "precondition"
    page.cleanup()
    QApplication.processEvents()
    assert page._read_thread is None


def test_a_refresh_overtaken_by_a_choice_is_asked_for_again(
    qtbot, monkeypatch, app_state, settings_service
):
    client = _Client()
    page = _page(qtbot, monkeypatch, app_state, settings_service, client)
    page.show()
    settle(qtbot, page)
    reads: list[int] = []
    real = client.inventory_hwmon
    client.inventory_hwmon = lambda: reads.append(1) or real()
    page._refresh_preferred_sensors()
    combo = page._pref_cpu_combo
    combo.setCurrentIndex((combo.currentIndex() + 1) % combo.count())
    assert [w[0] for w in client.writes] == ["cpu"], "precondition"
    qtbot.waitUntil(lambda: len(reads) == 2, timeout=2000)
    settle(qtbot, page)


# ── SET-b ──────────────────────────────────────────────────────────────────

PUMP = "hwmon:nct6775:x:pwm2:fan2"
CASE = "hwmon:nct6775:x:pwm3:fan3"


@pytest.fixture
def named(qtbot, monkeypatch, app_state, settings_service):
    """A page whose user has named two headers, one of them as the pump."""
    names = {PUMP: "AIO Pump", CASE: "Case"}
    settings_service.update(fan_aliases=names)
    app_state.fan_aliases.update(names)
    page = SettingsPage(state=app_state, settings_service=settings_service)
    qtbot.addWidget(page)
    return page, names


def _import(page, monkeypatch, tmp_path, **parts) -> str:
    path = tmp_path / "import.json"
    path.write_text(json.dumps({"export_version": 1, **parts}))
    monkeypatch.setattr(
        "ventulus.ui.pages.settings_page.QFileDialog.getOpenFileName",
        lambda *a, **k: (str(path), ""),
    )
    from PySide6.QtWidgets import QPushButton

    page.findChild(QPushButton, "Settings_Btn_importConfig").click()
    return page._export_result_label.text()


def _on_disk() -> dict:
    return json.loads(app_settings_path().read_text())


@pytest.mark.parametrize(
    "given", [{}, [], "junk", None, 7, {PUMP: ""}, {PUMP: "   "}, {PUMP: 3, CASE: None}]
)
def test_an_empty_or_malformed_name_map_clears_no_name(
    monkeypatch, tmp_path, app_state, named, given
):
    page, names = named
    text = _import(
        page, monkeypatch, tmp_path, settings={"fan_aliases": given, "theme_name": "Given"}
    )
    assert _on_disk()["theme_name"] == "Given", "precondition: the import did apply"
    assert _on_disk()["fan_aliases"] == names
    assert app_state.fan_aliases == names
    assert ("except fan names" in text) is (given is not None and not isinstance(given, dict))


def test_a_partial_name_map_changes_only_the_fans_it_names(monkeypatch, tmp_path, app_state, named):
    page, names = named
    _import(page, monkeypatch, tmp_path, settings={"fan_aliases": {CASE: "Rear", "f9": "Top"}})
    expected = {**names, CASE: "Rear", "f9": "Top"}
    assert _on_disk()["fan_aliases"] == expected
    assert app_state.fan_aliases == expected


_PROFILE = {"id": "a", "name": "A", "version": 3, "controls": [], "curves": []}


def test_a_profile_that_cannot_be_written_leaves_the_settings_alone(monkeypatch, tmp_path, named):
    """The write fails the way a full disk does, on the second of two files."""
    import errno

    import ventulus.ui.pages.settings_page as sp

    page, _names = named
    before = _on_disk()
    real = sp.atomic_write

    def full(path, content):
        if path.name == "b.json":
            raise OSError(errno.ENOSPC, "No space left on device")
        real(path, content)

    monkeypatch.setattr(sp, "atomic_write", full)
    text = _import(
        page,
        monkeypatch,
        tmp_path,
        profiles={"a": _PROFILE, "b": {**_PROFILE, "id": "b"}},
        themes={"t": {"name": "T", "version": 2}},
        settings={"theme_name": "Given"},
    )
    assert (profiles_dir() / "a.json").exists(), "precondition: the first was written"
    assert "1 of 2 profiles imported, then b.json could not be written" in text
    assert "themes not imported; settings not imported" in text
    assert not (themes_dir() / "t.json").exists()
    assert _on_disk() == before


def test_the_result_line_wraps_and_shows_a_file_name_as_text(monkeypatch, tmp_path, named):
    """It names every part, and a name in the file must not become markup."""
    page, _names = named
    hostile = "<h1>" + "x" * 250  # a legal name, and too long to write
    text = _import(
        page, monkeypatch, tmp_path, profiles={hostile: _PROFILE}, settings={"theme_name": "G"}
    )
    label = page._export_result_label
    assert "<h1>" in text and "settings not imported" in text
    assert label.textFormat() == Qt.TextFormat.PlainText and label.wordWrap()


def test_imported_profiles_alone_say_they_need_a_restart(monkeypatch, tmp_path, named):
    page, _names = named
    text = _import(page, monkeypatch, tmp_path, profiles={"a": _PROFILE})
    assert "1 profile imported" in text and "next launch" in text


def test_cancelling_the_overwrite_is_reported_and_the_rest_goes_on(monkeypatch, tmp_path, named):
    page, _names = named
    profiles_dir().mkdir(parents=True, exist_ok=True)
    (profiles_dir() / "a.json").write_text("mine")
    monkeypatch.setattr(
        "ventulus.ui.pages.settings_page.QMessageBox.question",
        lambda *a, **k: QMessageBox.StandardButton.Cancel,
    )
    text = _import(
        page, monkeypatch, tmp_path, profiles={"a": _PROFILE}, settings={"theme_name": "Given"}
    )
    assert (profiles_dir() / "a.json").read_text() == "mine"
    assert "profiles not imported (you cancelled); settings imported" in text
    assert page._export_result_label.property("class") == "WarningChip"
    svc = AppSettingsService()
    svc.load()
    assert svc.settings.theme_name == "Given"
