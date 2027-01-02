"""One-time import of a Control-OFC 4.x user's files (the Ventulus rename, DEC-493).

Control-OFC kept settings, profiles and themes in ``$XDG_CONFIG_HOME/control-ofc``
and saved PWM Test Reports in ``$XDG_DATA_HOME/control-ofc``; Ventulus uses
``ventulus`` for both. At the first start after the upgrade each old directory is
copied to its new home, with the old directory names inside its JSON files
pointed at the new ones (directory overrides, a saved socket path).

The copy is all-or-nothing: it is built in a hidden staging directory beside the
target and renamed into place, so the new directory either holds the whole
import or does not exist. A new directory that already holds any file is the
user's own and is never imported into; the old directories are never changed.

**A failed import is tried again at every start until it works.** The start that
failed goes on to write into the new directory (bundled themes, window size), so
that directory cannot say "not imported yet". A marker beside it does: it is
made before the copy and removed after it. A retry into a directory that is now
in use only *adds* (`_fill_in`): what was saved here since then is kept.

**Nothing is imported under a running app.** An open window holds its settings in
memory and writes them back whole, so an import behind it would be undone with the
marker already gone. The marker is therefore also a lock: importing needs it
exclusively, and an app that started while an import was pending keeps a shared
hold on it until it exits (`LegacyImport.close`). The single-instance check is not
enough, because a live and a demo window share these files.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from ventulus.paths import MAX_IMPORT_BYTES, atomic_write, config_dir, data_dir, load_json_capped

log = logging.getLogger(__name__)

LEGACY_APP = "control-ofc"

# Fixed system paths the rename moved; the per-user directories are added per
# import because XDG variables decide where they are.
_SYSTEM_REWRITES = (
    ("/run/control-ofc/control-ofc.sock", "/run/ventulus/ventulus.sock"),
    ("/etc/control-ofc/", "/etc/ventulus/"),
)

_SETTINGS_FILE = "app_settings.json"

#: Settings the app sets by itself at a first start. In a retry they say nothing
#: about what the user wants, so Control-OFC's values win over them.
_SET_BY_A_FIRST_START = frozenset(
    {
        "fan_aliases_seeded",
        "chart_series_seeded",
        "hidden_chart_series",
        "daemon_import_prompted",
    }
)


class ImportProblem(NamedTuple):
    """One old directory that could not be brought across."""

    old: Path
    reason: str
    #: False when even the marker could not be written, so nothing will retry.
    will_retry: bool

    def message(self) -> str:
        then = (
            "Put that right, close Ventulus and open it again: it retries at each start."
            if self.will_retry
            else "Ventulus will not try again by itself."
        )
        text = (
            f"Your Control-OFC files in {self.old} were not brought across: {self.reason}. "
            f"{then} Do not delete that folder: it is the only copy."
        )
        # A file name need not be valid UTF-8, and Qt cannot show one that is not.
        return text.encode("utf-8", "replace").decode("utf-8")


@dataclass
class LegacyImport:
    """What one start did about the old directories."""

    imported: list[Path] = field(default_factory=list)
    problems: list[ImportProblem] = field(default_factory=list)
    #: What a retry left alone because something newer is in use, in words.
    kept: list[str] = field(default_factory=list)
    _holds: list[int] = field(default_factory=list)

    @property
    def settings_pending(self) -> bool:
        """Whether the old settings, and the fan names in them, are still to come."""
        return any(p.old == config_dir().with_name(LEGACY_APP) for p in self.problems)

    def close(self) -> None:
        """Let another start import. Call once nothing here writes files any more."""
        while self._holds:
            os.close(self._holds.pop())


def pending_marker(new: Path) -> Path:
    """The file that says *new* still waits for its import; beside it, not in it."""
    return new.with_name(f".{new.name}.import-pending")


def import_legacy_user_dirs() -> LegacyImport:
    """Import both old directories, or finish an import an earlier start could not.

    Must run before anything writes into the new directories (``ensure_dirs``
    creates only empty directories, which do not count), and only in a process
    that is going to run: see the module docs. Never raises for a failed import.
    """
    outcome = LegacyImport()
    for new in (config_dir(), data_dir()):
        old = new.with_name(LEGACY_APP)
        try:
            _import_one(old, new, outcome)
        except Exception as e:
            # Not only OSError: a damaged file must not stop the app starting.
            log.warning("Could not import Control-OFC files from %s", old, exc_info=True)
            pending = os.path.lexists(pending_marker(new))
            outcome.problems.append(ImportProblem(old, _reason(e), pending))
    return outcome


def _import_one(old: Path, new: Path, outcome: LegacyImport) -> None:
    marker = pending_marker(new)
    pending = os.path.lexists(marker)
    if not old.is_dir():
        if pending and not os.path.lexists(old):
            # The user removed the old directory: nothing is left to wait for.
            with contextlib.suppress(OSError):
                marker.unlink()
        return
    if not pending and _holds_files(new):
        return
    hold, made_here = _open_marker(marker)
    if hold is None:
        # No marker, so no lock and no retry. A first import is still safe: its
        # rename fails if another start has filled the directory.
        if not pending:
            import_dir(old, new)
            _done(old, new, outcome)
            return
        raise OSError(f"{marker} cannot be opened")
    if not _lock(hold, fcntl.LOCK_EX | fcntl.LOCK_NB):
        # Another start is importing (wait for it) or runs with the import pending.
        _lock(hold, fcntl.LOCK_SH)
        if os.fstat(hold).st_nlink == 0:
            os.close(hold)  # it finished: the marker is gone and the files are here
            return
        outcome._holds.append(hold)
        raise OSError("another Ventulus window is open")
    try:
        if os.fstat(hold).st_nlink == 0 or (made_here and _holds_files(new)):
            # Another start finished between our look and our lock. A marker made
            # here is then left over; one already gone is not ours to remove.
            if made_here:
                marker.unlink(missing_ok=True)
            os.close(hold)
            return
        if _holds_files(new):
            outcome.kept.extend(_fill_in(old, new))
        else:
            import_dir(old, new)
    except BaseException:
        _lock(hold, fcntl.LOCK_SH)
        outcome._holds.append(hold)
        raise
    _done(old, new, outcome)
    try:
        marker.unlink()
    except OSError as e:
        log.warning("Could not remove %s, so the next start imports again: %s", marker, e)
    os.close(hold)


def _done(old: Path, new: Path, outcome: LegacyImport) -> None:
    outcome.imported.append(new)
    log.info("Imported Control-OFC files from %s into %s", old, new)


def _open_marker(marker: Path) -> tuple[int | None, bool]:
    """An open marker and whether this call made it; None if it cannot be had."""
    flags = os.O_RDWR | os.O_CREAT | os.O_CLOEXEC
    try:
        marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            return os.open(marker, flags | os.O_EXCL, 0o600), True
        except FileExistsError:
            return os.open(marker, flags, 0o600), False
    except OSError as e:
        log.warning("Could not write %s: %s", marker, e)
        return None, False


def _lock(hold: int, how: int) -> bool:
    """``flock``; False if another process holds it. True where there are no locks."""
    try:
        fcntl.flock(hold, how)
    except BlockingIOError:
        return False
    except OSError as e:
        log.warning("The Control-OFC import runs without a lock: %s", e)
    return True


def _reason(error: Exception) -> str:
    """One readable line; ``copytree`` collects its failures in a list."""
    if isinstance(error, shutil.Error) and error.args and isinstance(error.args[0], list):
        failures = error.args[0]
        if failures and len(failures[0]) == 3:
            src, _dst, why = failures[0]
            more = f" (and {len(failures) - 1} more)" if len(failures) > 1 else ""
            # ``why`` is ``str(OSError)``, which usually names the file already.
            return f"{why}{more}" if str(src) in str(why) else f"{src}: {why}{more}"
    return str(error) if isinstance(error, OSError | ValueError) else repr(error)


def import_dir(old: Path, new: Path) -> bool:
    """Copy *old* to *new* once; True if this call did it. See the module docs."""
    if not old.is_dir() or _holds_files(new):
        return False
    with _staged_copy(old, new) as staging:
        os.chmod(staging, 0o700)
        _remove_empty_tree(new)
        os.replace(staging, new)
    return True


@contextlib.contextmanager
def _staged_copy(old: Path, new: Path):
    """A complete copy of *old* beside *new*, with its paths rewritten.

    Removed on exit unless the caller renamed it away. Every old file is read
    here, so a file that cannot be read fails the import before *new* changes.
    """
    rewrites = ((str(old) + "/", str(new) + "/"), *_SYSTEM_REWRITES)
    new.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{new.name}.import-", dir=new.parent))
    try:
        shutil.copytree(old, staging, symlinks=True, dirs_exist_ok=True)
        for json_file in staging.rglob("*.json"):
            _rewrite(json_file, rewrites)
        yield staging
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _fill_in(old: Path, new: Path) -> list[str]:
    """Add *old*'s files to a *new* that is already in use; returns what was kept.

    Never replaces a file the user may have made since the failed import. Two
    files that start wrote by itself are the exceptions: an unchanged bundled
    theme gives way, and the settings are merged. Settings go last, and running
    this twice changes nothing more, so an interrupted run is simply repeated.
    """
    kept: list[str] = []
    with _staged_copy(old, new) as staging:
        files = [p for p in staging.rglob("*") if p.is_symlink() or not p.is_dir()]
        for src in sorted(files, key=lambda p: p == staging / _SETTINGS_FILE):
            dest = new / src.relative_to(staging)
            if src == staging / _SETTINGS_FILE and dest.exists():
                kept.extend(_merge_settings(src, dest))
            elif os.path.lexists(dest) and not _is_unchanged_preset(dest):
                if not _same_bytes(src, dest):
                    kept.append(str(dest))
            else:
                _place(src, dest)
    for what in kept:
        log.info("Kept %s: saved here after the import first failed", what)
    return kept


def _place(src: Path, dest: Path) -> None:
    """Put a copy of *src* at *dest* in one step, whatever filesystem that is on.

    A plain move copies straight onto the destination when that is another
    filesystem; cut short, it leaves part of a file that the next retry would
    take for the user's own.
    """
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    part = dest.with_name(f".{dest.name}.import-part")
    part.unlink(missing_ok=True)
    try:
        shutil.copy2(src, part, follow_symlinks=False)
        if not part.is_symlink():
            with part.open("rb") as f:
                os.fsync(f.fileno())
        os.replace(part, dest)
    except BaseException:
        with contextlib.suppress(OSError):
            part.unlink(missing_ok=True)
        raise


def _merge_settings(old_file: Path, new_file: Path) -> list[str]:
    """Control-OFC's settings, with whatever has been changed here since on top.

    "Changed here" is a value that differs from the default, as built or as read
    from an empty file (the theme name has one of each): the failed start began
    from the defaults. Maps (fan names, colours, sizes) are merged entry by entry.
    Returns what was kept instead of Control-OFC's, in words. Raises when the file
    here cannot be read, so the import stays pending: loading the settings moves a
    damaged file aside, and the next start finds the way clear.
    """
    from ventulus.services.app_settings_service import AppSettings

    here_raw = load_json_capped(new_file)
    if not isinstance(here_raw, dict):
        raise ValueError(f"{new_file} does not hold settings")
    here = AppSettings.from_dict(here_raw).to_dict()
    try:
        old_raw = load_json_capped(old_file)
        if not isinstance(old_raw, dict):
            raise ValueError("it does not hold settings")
        merged = AppSettings.from_dict(old_raw).to_dict()
    except (ValueError, TypeError, KeyError) as e:
        log.warning("Control-OFC's settings are damaged and were not used: %s", e)
        return [f"{new_file} (Control-OFC's settings file is damaged)"]
    defaults = (AppSettings().to_dict(), AppSettings.from_dict({}).to_dict())
    old_names = merged["fan_aliases"]
    kept = [
        f"the name \u201c{name}\u201d for {fan} (Control-OFC: \u201c{old_names[fan]}\u201d)"
        for fan, name in here["fan_aliases"].items()
        if old_names.get(fan, name) != name
    ]
    for key, value in here.items():
        if key in _SET_BY_A_FIRST_START or any(value == d[key] for d in defaults):
            continue
        if isinstance(value, dict):
            merged[key] = {**merged[key], **value}
        else:
            merged[key] = value
    atomic_write(new_file, json.dumps(merged, indent=2) + "\n")
    return kept


def _is_unchanged_preset(path: Path) -> bool:
    """Whether *path* is a bundled theme exactly as the app installed it."""
    import ventulus

    preset = Path(ventulus.__file__).parent / "ui" / "presets" / path.name
    return path.parent.name == "themes" and preset.is_file() and _same_bytes(path, preset)


def _same_bytes(a: Path, b: Path) -> bool:
    try:
        return a.read_bytes() == b.read_bytes()
    except OSError:
        return False


def _holds_files(directory: Path) -> bool:
    if not directory.exists():
        return False
    return any(not p.is_dir() for p in directory.rglob("*"))


def _remove_empty_tree(directory: Path) -> None:
    """Remove a tree of empty directories; ``rmdir`` refuses anything else."""
    if not directory.exists():
        return
    for sub in sorted(directory.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        sub.rmdir()
    directory.rmdir()


def _rewrite(path: Path, rewrites: tuple[tuple[str, str], ...]) -> None:
    if path.is_symlink() or path.stat().st_size > MAX_IMPORT_BYTES:
        return
    try:
        text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return
    new_text = text
    for old, new in rewrites:
        new_text = new_text.replace(old, new)
    if new_text != text:
        # The copy keeps the old file's mode, and a read-only one is still ours.
        path.chmod(path.stat().st_mode | 0o200)
        path.write_text(new_text, encoding="utf-8")
