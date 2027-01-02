"""DEC-493: a Control-OFC 4.x user's files come across to Ventulus once."""

from __future__ import annotations

import json
import os

import pytest

from ventulus import paths
from ventulus.services import legacy_import
from ventulus.services.legacy_import import LegacyImport, import_dir


@pytest.fixture
def xdg(tmp_path, monkeypatch):
    config, data = tmp_path / "config", tmp_path / "data"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
    monkeypatch.setenv("XDG_DATA_HOME", str(data))
    return config, data


def _one_start() -> LegacyImport:
    """What one start does, in a process that then exits."""
    outcome = legacy_import.import_legacy_user_dirs()
    outcome.close()
    return outcome


def _old_install(config, data):
    """What Control-OFC 4.x left: settings naming its own dirs, a profile, a report."""
    old_cfg, old_data = config / "control-ofc", data / "control-ofc"
    (old_cfg / "profiles").mkdir(parents=True)
    (old_cfg / "app_settings.json").write_text(
        json.dumps(
            {
                "profiles_dir_override": f"{old_cfg}/profiles",
                "socket_path": "/run/control-ofc/control-ofc.sock",
                "export_default_dir": "/home/u/control-ofc-exports",
            }
        )
    )
    (old_cfg / "profiles" / "quiet.json").write_text('{"name": "Quiet"}')
    (old_data / "reports").mkdir(parents=True)
    (old_data / "reports" / "r1.json").write_text('{"kind": "control-ofc.pwm-test-report"}')
    return old_cfg, old_data


def test_settings_profiles_and_reports_come_across_with_paths_rewritten(xdg):
    config, data = xdg
    old_cfg, old_data = _old_install(config, data)

    assert _one_start().imported == [paths.config_dir(), paths.data_dir()]

    settings = json.loads(paths.app_settings_path().read_text())
    assert settings["profiles_dir_override"] == f"{paths.config_dir()}/profiles"
    assert settings["socket_path"] == "/run/ventulus/ventulus.sock"
    # Only the moved directories are rewritten; a user's own folder name is not.
    assert settings["export_default_dir"] == "/home/u/control-ofc-exports"
    assert (paths.profiles_dir() / "quiet.json").read_text() == '{"name": "Quiet"}'
    # The report's own kind is a format marker the reader accepts, not a path.
    assert (paths.reports_dir() / "r1.json").read_text() == (
        '{"kind": "control-ofc.pwm-test-report"}'
    )
    assert os.stat(paths.config_dir()).st_mode & 0o777 == 0o700
    # The old directories are left exactly as they were.
    assert f"{old_cfg}/profiles" in (old_cfg / "app_settings.json").read_text()
    assert (old_data / "reports" / "r1.json").exists()
    # No staging directory is left behind.
    assert sorted(p.name for p in config.iterdir()) == ["control-ofc", "ventulus"]


def test_runs_once_and_never_into_a_directory_in_use(xdg):
    config, data = xdg
    _old_install(config, data)
    assert _one_start().imported

    # A profile the user deletes after the upgrade must not come back.
    (paths.profiles_dir() / "quiet.json").unlink()
    assert _one_start() == LegacyImport()
    assert not (paths.profiles_dir() / "quiet.json").exists()


def test_the_empty_directories_ensure_dirs_makes_do_not_block_the_import(xdg):
    config, data = xdg
    _old_install(config, data)
    paths.ensure_dirs()  # profiles/, themes/ - empty

    assert paths.config_dir() in _one_start().imported
    assert (paths.profiles_dir() / "quiet.json").exists()


def test_a_failed_copy_leaves_no_new_directory_and_no_staging(xdg, caplog):
    config, data = xdg
    old_cfg, _ = _old_install(config, data)
    unreadable = old_cfg / "profiles" / "quiet.json"
    unreadable.chmod(0)
    if os.access(unreadable, os.R_OK):
        pytest.skip("running as root: an unreadable file cannot be modelled")
    try:
        outcome = _one_start()
    finally:
        unreadable.chmod(0o644)

    assert paths.config_dir() not in outcome.imported
    assert not paths.config_dir().exists()
    # Only the marker that makes the next start try again.
    assert sorted(p.name for p in config.iterdir()) == [
        ".ventulus.import-pending",
        "control-ofc",
    ]
    assert "Could not import Control-OFC files" in caplog.text
    # The next start tries again, and succeeds.
    assert paths.config_dir() in _one_start().imported


def test_no_old_directory_is_a_no_op(tmp_path):
    assert import_dir(tmp_path / "control-ofc", tmp_path / "ventulus") is False
    assert not (tmp_path / "ventulus").exists()


def test_legacy_name_is_the_sibling_of_each_new_directory(xdg):
    for new in (paths.config_dir(), paths.data_dir()):
        assert new.name == "ventulus"
        assert new.with_name(legacy_import.LEGACY_APP).name == "control-ofc"


# ── A failed import is retried (IMP-a) ─────────────────────────────────────


@pytest.fixture
def failed(xdg):
    """An old install whose first import failed on one unreadable file."""
    config, data = xdg
    old_cfg, _old_data = _old_install(config, data)
    (old_cfg / "app_settings.json").write_text(
        json.dumps(
            {
                "version": 4,
                "fan_aliases": {"h:pwm2": "AIO Pump", "h:pwm3": "Case"},
                "fan_aliases_seeded": True,
                "chart_series_seeded": True,
                "hidden_chart_series": ["fan:x"],
                "theme_name": "Mine",
                "wizard_spindown_seconds": 11,
            }
        )
    )
    locked = old_cfg / "profiles" / "quiet.json"
    locked.chmod(0)
    if os.access(locked, os.R_OK):
        pytest.skip("running as root: an unreadable file cannot be modelled")
    outcome = _one_start()
    (problem,) = outcome.problems
    assert problem.old == old_cfg and problem.will_retry
    assert str(locked) in problem.message() and "Permission denied" in problem.message()
    yield old_cfg, locked
    locked.chmod(0o644)


def _write_here(rel: str, text: str):
    path = paths.config_dir() / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def test_every_start_reports_it_until_it_works(failed):
    _old, locked = failed
    _write_here("themes/classic_blue.json", "{}")  # what the failed start went on to do
    assert len(_one_start().problems) == 1
    locked.chmod(0o644)
    assert _one_start().imported == [paths.config_dir()]
    assert _one_start() == LegacyImport()
    assert not legacy_import.pending_marker(paths.config_dir()).exists()


def test_a_retry_keeps_what_was_saved_here_since(failed):
    old_cfg, locked = failed
    (old_cfg / "profiles" / "both.json").write_text('"old"')
    here = {
        "version": 4,
        "fan_aliases": {"h:pwm3": "Rear", "h:pwm4": "Top"},
        # Written by the app at any first start, so no choice of the user's.
        "fan_aliases_seeded": True,
        "chart_series_seeded": True,
        "hidden_chart_series": ["fan:seeded"],
        "window_geometry": [5, 6, 700, 800],
    }
    _write_here("app_settings.json", json.dumps(here))
    both = _write_here("profiles/both.json", '"new"')
    locked.chmod(0o644)

    outcome = _one_start()

    assert outcome.imported == [paths.config_dir()] and outcome.kept == [
        str(both),
        "the name “Rear” for h:pwm3 (Control-OFC: “Case”)",
    ]
    assert both.read_text() == '"new"'
    assert (paths.profiles_dir() / "quiet.json").read_text() == '{"name": "Quiet"}'
    settings = json.loads(paths.app_settings_path().read_text())
    assert settings["fan_aliases"] == {"h:pwm2": "AIO Pump", "h:pwm3": "Rear", "h:pwm4": "Top"}
    assert settings["theme_name"] == "Mine" and settings["wizard_spindown_seconds"] == 11
    assert settings["window_geometry"] == [5, 6, 700, 800]
    assert settings["hidden_chart_series"] == ["fan:x"]
    assert sorted(p.name for p in paths.config_dir().parent.iterdir()) == [
        "control-ofc",
        "ventulus",
    ]


def test_an_edited_old_preset_replaces_the_one_a_failed_start_installed(failed):
    from ventulus.ui.theme import ensure_bundled_themes_installed

    old_cfg, locked = failed
    themes = paths.config_dir() / "themes"
    themes.mkdir(parents=True)
    assert ensure_bundled_themes_installed(themes)
    (old_cfg / "themes").mkdir()
    for name in ("classic_blue.json", "solar_light.json"):
        (old_cfg / "themes" / name).write_text('{"name": "edited"}')
    (themes / "solar_light.json").write_text('{"name": "edited here"}')
    locked.chmod(0o644)

    outcome = _one_start()

    assert (themes / "classic_blue.json").read_text() == '{"name": "edited"}'
    assert (themes / "solar_light.json").read_text() == '{"name": "edited here"}'
    assert outcome.kept == [str(themes / "solar_light.json")]


def test_removing_the_old_directory_ends_the_wait(failed):
    import shutil

    old_cfg, locked = failed
    shutil.rmtree(old_cfg)
    old_cfg.parent.joinpath("unrelated").mkdir()
    assert _one_start() == LegacyImport()
    assert not legacy_import.pending_marker(paths.config_dir()).exists()
    (old_cfg / "profiles").mkdir(parents=True)  # for the fixture's own teardown
    locked.write_text("{}")


def test_nothing_is_imported_behind_a_window_that_is_open(failed):
    """That window holds its settings in memory and writes them back whole, so an
    import behind it would be undone, with nothing left to say it is missing."""
    _old, locked = failed
    window = legacy_import.import_legacy_user_dirs()  # its first start failed too
    assert window.problems and window.settings_pending, "precondition"
    _write_here("app_settings.json", json.dumps({"version": 4}))
    locked.chmod(0o644)

    for _ in range(2):  # a demo window beside a live one, say, opened twice
        other = _one_start()
        assert other.imported == []
        assert [p.reason for p in other.problems] == ["another Ventulus window is open"]
    assert "AIO Pump" not in paths.app_settings_path().read_text()

    window.close()
    assert _one_start().imported == [paths.config_dir()]
    assert "AIO Pump" in paths.app_settings_path().read_text()


def test_two_first_starts_at_once_import_once_and_report_nothing(xdg, monkeypatch):
    """A double click on the tray: the second waits for the first's result."""
    import threading

    _old_install(*xdg)
    real = legacy_import.import_dir
    outcomes, calls = [], []

    def slow(old, new):
        calls.append(new)
        # Only the first import: either start may get to the second directory.
        if len(calls) == 1:
            second.start()
            second.join(0.3)  # it must still be waiting for the lock
        return real(old, new)

    second = threading.Thread(target=lambda: outcomes.append(_one_start()))
    monkeypatch.setattr(legacy_import, "import_dir", slow)
    first = _one_start()
    second.join(5)

    assert len(outcomes) == 1
    assert first.problems == outcomes[0].problems == []
    assert sorted(calls) == sorted({paths.config_dir(), paths.data_dir()})
    assert not legacy_import.pending_marker(paths.config_dir()).exists()


def test_damaged_old_settings_neither_stop_the_start_nor_the_rest(failed):
    """`AppSettings.from_dict` raises TypeError for this, whatever it promises."""
    old_cfg, locked = failed
    (old_cfg / "app_settings.json").write_text('{"sensor_class_overrides": {"x": []}}')
    here = _write_here("app_settings.json", '{"version": 4, "theme_name": "Here"}')
    locked.chmod(0o644)
    outcome = _one_start()
    assert outcome.problems == [] and (paths.profiles_dir() / "quiet.json").exists()
    assert "damaged" in outcome.kept[0]
    assert json.loads(here.read_text())["theme_name"] == "Here"


def test_damaged_settings_here_keep_the_import_waiting(failed):
    """Loading moves the damaged file aside, and then the old settings fit."""
    from ventulus.services.app_settings_service import AppSettingsService

    _old, locked = failed
    _write_here("app_settings.json", "{broken")
    locked.chmod(0o644)
    assert _one_start().problems
    AppSettingsService().load()
    assert _one_start().imported == [paths.config_dir()]
    assert "AIO Pump" in paths.app_settings_path().read_text()


def test_an_unexpected_error_is_reported_and_never_raised(xdg, monkeypatch):
    _old_install(*xdg)

    def broken(*_):
        raise RuntimeError("surprise")

    monkeypatch.setattr(legacy_import, "import_dir", broken)
    assert [p.will_retry for p in _one_start().problems] == [True, True]


def test_a_copy_cut_short_leaves_nothing_to_mistake_for_the_users(failed, monkeypatch):
    """A full disk on the retry, as on a folder kept on another filesystem."""
    import errno

    _old, locked = failed
    _write_here("themes/classic_blue.json", "{}")
    locked.chmod(0o644)
    real = legacy_import.shutil.copy2

    def full(src, dst, **kw):
        if str(dst).endswith(".import-part"):
            with open(dst, "w") as f:
                f.write("{")
            raise OSError(errno.ENOSPC, "No space left on device")
        return real(src, dst, **kw)

    with monkeypatch.context() as m:
        m.setattr(legacy_import.shutil, "copy2", full)
        assert "No space left" in _one_start().problems[0].reason
    assert list(paths.profiles_dir().iterdir()) == []
    assert _one_start().imported == [paths.config_dir()]
    assert (paths.profiles_dir() / "quiet.json").read_text() == '{"name": "Quiet"}'


def test_a_read_only_old_file_still_gets_its_paths_rewritten(xdg):
    old_cfg, _old_data = _old_install(*xdg)
    (old_cfg / "app_settings.json").chmod(0o444)
    assert _one_start().problems == []
    assert "control-ofc/profiles" not in paths.app_settings_path().read_text()


def test_a_start_killed_half_way_is_retried(xdg):
    """Killed for real, so the kernel drops its lock and nothing cleans up."""
    import subprocess
    import sys

    _old_install(*xdg)
    killed = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, signal\n"
            "from ventulus.services import legacy_import as li\n"
            "li.import_dir = lambda *_: os.kill(os.getpid(), signal.SIGKILL)\n"
            "li.import_legacy_user_dirs()",
        ],
        timeout=30,
    )
    assert killed.returncode == -9, "precondition"
    _write_here("themes/classic_blue.json", "{}")
    assert paths.config_dir() in _one_start().imported
    assert (paths.profiles_dir() / "quiet.json").exists()
