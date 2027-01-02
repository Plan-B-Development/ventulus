"""Helpers for the Settings page's worker-thread reads (`SET-c`).

The page reads the daemon on a worker thread with a client of its own, so a test
that hands the page a stand-in client serves the worker from the same one.
"""

from __future__ import annotations

from ventulus.ui.pages.diagnostics_workers import _SettingsReadWorker


def serve_reads(monkeypatch, client) -> None:
    """Answer the page's background reads from *client*."""
    monkeypatch.setattr(_SettingsReadWorker, "_ensure_client", lambda self: client)


def settle(qtbot, page) -> None:
    """Wait until every read the page has asked for is answered and shown."""
    qtbot.waitUntil(lambda: not page._read_in_flight, timeout=5000)


def own(qtbot, page) -> None:
    """``qtbot.addWidget`` plus the cleanup the main window does on close."""
    qtbot.addWidget(page, before_close_func=lambda p: p.cleanup())
