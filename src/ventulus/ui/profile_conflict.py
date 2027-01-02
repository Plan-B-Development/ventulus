"""Ask which copy of a profile to keep when both changed (DEC-520).

``ProfileService`` notices that a profile changed here and in the daemon and stops;
what to keep is the user's to say. These two functions are the one way the pages save
and activate, so Save, Rename, the sidebar's Apply and the Dashboard's ask the same
question.
"""

from __future__ import annotations

from enum import Enum, auto

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QMessageBox, QWidget

from ventulus.api.client import DaemonClient
from ventulus.services.profile_service import (
    Profile,
    ProfileActivateOutcome,
    ProfileConflict,
    ProfileService,
)
from ventulus.ui.components.transient import exec_dialog


class CopyChoice(Enum):
    LOCAL = auto()
    DAEMON = auto()
    CANCEL = auto()


class SaveResult(Enum):
    SAVED = auto()  # ours was saved; the service says whether it was published
    DAEMON_COPY = auto()  # the user took the daemon's copy instead
    NOT_SENT = auto()  # the daemon's copy could not be read, or the daemon is away
    UNDECIDED = auto()  # cancelled: ours is a local draft, the daemon's is untouched


def ask_which_copy(parent: QWidget | None, conflict: ProfileConflict) -> CopyChoice:
    """Put *conflict* to the user. Closing the dialog is Cancel, which is the default."""
    box = QMessageBox(parent)
    box.setObjectName("Profile_Dialog_conflict")
    box.setIcon(QMessageBox.Icon.Question)
    box.setWindowTitle("Profile changed in two places")
    # The name is the user's, and Qt would otherwise guess at markup in it.
    box.setTextFormat(Qt.TextFormat.PlainText)
    box.setText(
        f"“{conflict.name}” was changed here and, separately, in the daemon. "
        "Which copy do you want to keep?"
    )
    box.setInformativeText(
        "The other copy is replaced and cannot be brought back. Cancel keeps both for now: "
        "your changes stay on this computer and are not published."
    )
    local = box.addButton("Keep My Copy", QMessageBox.ButtonRole.AcceptRole)
    daemon = box.addButton("Use the Daemon's Copy", QMessageBox.ButtonRole.DestructiveRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    exec_dialog(box)
    clicked = box.clickedButton()
    if clicked is local:
        return CopyChoice.LOCAL
    if clicked is daemon:
        return CopyChoice.DAEMON
    return CopyChoice.CANCEL


def save_profile(parent: QWidget | None, service: ProfileService, profile: Profile) -> SaveResult:
    """Save *profile*, asking when the daemon's copy changed too.

    Raises ``SharedSwitchRuleError`` as :meth:`ProfileService.save_profile` does.
    """
    while (conflict := (outcome := service.save_profile(profile)).conflict) is not None:
        choice = ask_which_copy(parent, conflict)
        if choice is CopyChoice.CANCEL:
            return SaveResult.UNDECIDED
        service.resolve_conflict(conflict, keep_local=choice is CopyChoice.LOCAL)
        if choice is CopyChoice.DAEMON:
            return SaveResult.DAEMON_COPY
        if service.get_profile(profile.id) is not profile:
            # Deleted or re-read while the question was open: there is no copy of
            # ours left to send.
            return SaveResult.UNDECIDED
    return SaveResult.SAVED if outcome.not_sent is None else SaveResult.NOT_SENT


def activate_profile(
    parent: QWidget | None,
    service: ProfileService,
    profile_id: str,
    *,
    client: DaemonClient | None,
) -> ProfileActivateOutcome:
    """Activate *profile_id*, asking when the daemon's copy changed too.

    An outcome that still carries a ``conflict`` means the user cancelled: nothing was
    activated, and there is no failure to report.
    """
    while (res := service.activate(profile_id, client=client)).conflict is not None:
        choice = ask_which_copy(parent, res.conflict)
        if choice is CopyChoice.CANCEL:
            break
        service.resolve_conflict(res.conflict, keep_local=choice is CopyChoice.LOCAL)
    return res
