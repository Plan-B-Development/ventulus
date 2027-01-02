"""Fields on a scrolling page do not take the mouse wheel.

A Qt spin box or combo box changes its value when the wheel turns over it, and
its default ``WheelFocus`` policy gives it focus as well, so a later focus-out
commits the value. On a page that scrolls, scrolling past a field therefore
edits it: on Settings that raised the daemon's coolant limit and picked another
CPU sensor (audit 2027-01-02, F4).

The field ignores the wheel **even while it has focus**. A field keeps focus
after an edit, so "only when focused" would leave the same accident open to
anyone who changes a value and then scrolls on. Arrow keys, typing, the step
buttons and a combo's open list all still work.

Two calls are needed, measured on Qt 6.11.1 and 6.12.1: ``StrongFocus`` alone
still changes the value, and the filter alone still moves focus to the field.
An ignored wheel event goes on to the parent widget, so the page scrolls.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt
from PySide6.QtWidgets import QAbstractSpinBox, QComboBox, QWidget


class _WheelToParent(QObject):
    """Event filter: leave every wheel event to the watched field's parent."""

    def eventFilter(self, _watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.Wheel:
            event.ignore()
            return True
        return False


def let_wheel_scroll_page(root: QWidget) -> None:
    """Make every spin box and combo box under *root* leave the wheel to the page.

    Call it once the page is built. It takes the whole page rather than a list of
    fields, so a field added later is covered without anyone remembering to.
    """
    wheel_filter = _WheelToParent(root)
    for field in (*root.findChildren(QAbstractSpinBox), *root.findChildren(QComboBox)):
        field.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        field.installEventFilter(wheel_filter)
