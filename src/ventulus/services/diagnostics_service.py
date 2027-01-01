"""Diagnostics service — event log, detail retrieval, support bundle export."""

from __future__ import annotations

import json
import logging
import os
import platform
import re
import subprocess
import sys
import time
from collections import deque
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Signal, Slot

from ventulus.constants import APP_VERSION, EXPECTED_API_VERSION
from ventulus.services import fan_tool_check
from ventulus.services.alerts import transition_to_fields, transition_to_log
from ventulus.services.app_state import AppState

if TYPE_CHECKING:
    from ventulus.api.models import HardwareDiagnosticsResult
    from ventulus.services.app_settings_service import AppSettingsService
    from ventulus.services.profile_service import ProfileService

log = logging.getLogger(__name__)

# Pure-UI/rendering settings with no diagnostic value, stripped from the support
# bundle. This is a SUBSET of AppSettings.MACHINE_SPECIFIC_KEYS (which portable
# export uses): the bundle deliberately KEEPS the diagnostically load-bearing
# machine-specific keys (sensor_class_overrides, diagnostics_hidden_sensor_ids,
# acknowledged_kernel_warnings, and the profiles/themes dir overrides) — those
# are exactly what reveals a misconfiguration in a troubleshooting bundle. Only
# genuine window/layout state is dropped.
_BUNDLE_EXCLUDED_SETTING_KEYS = frozenset(
    {
        "window_geometry",
        "last_page_index",
        "controls_card_sizes",
        "series_colors",
        "export_default_dir",
        "daemon_import_prompted",
        # DEC-245 view state. `splitter_sizes` is exactly the "genuine window/layout
        # state" this set exists to drop, and `logs_search_text` is free text the
        # user typed — neither belongs in a bundle they may hand to someone else.
        "splitter_sizes",
        "logs_search_text",
        "logs_source_filter",
        # DEC-431 (`DC-u`): the PWM Test Report's "Your setup" facts carry free
        # text the user typed — per-header notes and the cooler model — and are
        # documented as never leaving this machine (docs/11).
        "hardware_notes",
        "cooler_notes",
    }
)

# DEC-111: in-process session breadcrumbs are intentionally bounded — the
# system journal is the authoritative cross-restart store. 200 rows covers
# ~20 minutes of typical activity (transitions only, not per-poll noise) and
# keeps memory + filter overhead negligible.
MAX_EVENTS = 200
JOURNAL_LINE_LIMIT = 100
JOURNAL_TIMEOUT_S = 5

# DEC-098: extra system/kernel context captured in the support bundle so
# triagers can identify amdgpu-regression kernels (e.g. the drm/amd #4765 hang,
# DEC-422) and
# verify boot parameters (`amdgpu.ppfeaturemask`) without asking the user
# to run extra commands.
KERNEL_LOG_LINES = 200
KERNEL_LOG_TIMEOUT_S = 5
LSMOD_TIMEOUT_S = 3
# Modules we care about for fan / GPU diagnosis. Filtering keeps the bundle
# small and focused; full lsmod output is rarely needed.
KERNEL_MODULE_FILTER = ("it87", "nct6", "amdgpu", "k10temp", "asus_ec_sensors")
DKMS_TIMEOUT_S = 5
# The out-of-tree fan and sensor drivers a `dkms status` line is kept for, by
# module name with `-` read as `_`. Every other DKMS module (a GPU or network
# driver, a game-pad one) says what else is installed and never helps a fan
# triage, so the bundle counts those lines instead of listing them.
DKMS_MODULE_FILTER = (
    "it87",
    "nct6",
    "asus_ec_sensors",
    "asus_wmi_sensors",
    "zenpower",
    "liquidtux",
)
# The os-release keys that name the distribution and its release; the file's
# URLs and the rest add nothing.
_OS_RELEASE_KEYS = ("NAME", "ID", "ID_LIKE", "VERSION", "VERSION_ID", "BUILD_ID")

# GSA-g: the boot parameters the bundle keeps — those of the drivers above, and
# the few that decide whether a fan driver loads. The rest of the command line
# names disks and encrypted volumes (`root=UUID=…`, `rd.luks.*`, `resume=`), and
# sometimes a key option, and never helps a fan triage.
_CMDLINE_KEPT_PARAMS = frozenset(
    {"acpi_enforce_resources", "modprobe.blacklist", "module_blacklist"}
)
# A parameter is one run of non-space characters; a double-quoted part may hold
# spaces (`foo="a b"`), as the kernel's own parser allows. A kept parameter never
# has one: a quoted span can swallow the parameters after it.
_CMDLINE_PARAM = re.compile(r'(?:[^\s"]+|"[^"]*")+')
# The kernel logs its whole command line at boot (`Kernel command line: …`, and
# on x86 an earlier `Command line: …`); with an `amdgpu.*` parameter on it, that
# line matches the bundle's amdgpu kernel-log grep.
_KERNEL_LOG_CMDLINE = re.compile(r"(?im)^(.*?command line):?(.*)$")

# GSA-g: daemon journal lines that name an OpenFAN board's USB serial whatever the
# GUI has seen of it. A `/dev/serial/by-id/` link's name carries the serial
# (`usb-<vendor>_<product>_<serial>-if00`); a board back after an update is named
# by it. A trailing colon, comma or full stop is the sentence's, not the name's.
# ASCII whitespace only: udev keeps non-ASCII UTF-8 in a by-id name.
_BY_ID_NAME = re.compile(
    r"(?<=/dev/serial/by-id/)[^\x00-\x20\x7f'\"]+?(?=[:,.;)]?(?:[\x00-\x20\x7f'\"]|$))"
)
_BOARD_BACK_SERIAL = re.compile(r"(?<=OpenFan board )\S+(?= is back on USB port)")


def bundle_cmdline(cmdline: str) -> tuple[str, int]:
    """The fan- and GPU-driver parameters of a kernel command line, and how many
    others were left out (GSA-g). Parameter names match with ``-`` and ``_``
    interchangeable, as the kernel matches them."""
    kept: list[str] = []
    omitted = 0
    for param in _CMDLINE_PARAM.findall(cmdline):
        name = param.split("=", 1)[0].replace("-", "_")
        module = name.split(".", 1)[0] if "." in name else ""
        relevant = name in _CMDLINE_KEPT_PARAMS or (
            module and module.startswith(KERNEL_MODULE_FILTER)
        )
        if relevant and not any(c.isspace() for c in param):
            kept.append(param)
        else:
            omitted += 1
    return " ".join(kept), omitted


def scrub_kernel_log(text: str) -> str:
    """Kernel log text with each logged command line cut to its fan- and
    GPU-driver parameters (GSA-g), as the bundle's ``kernel.cmdline`` is."""

    def cut(match: re.Match[str]) -> str:
        kept, omitted = bundle_cmdline(match.group(2))
        return f"{match.group(1)}: {kept} ({omitted} other parameters omitted)"

    return _KERNEL_LOG_CMDLINE.sub(cut, text)


def scrub_journal(text: str, serials: set[str]) -> str:
    """Journal text with every OpenFAN USB serial removed (GSA-g): the ones the
    GUI knows, and the ones the daemon's own log lines carry."""
    from ventulus.services.openfan_firmware_view import REDACTED, scrub_serials

    text = _BY_ID_NAME.sub(REDACTED, text)
    text = _BOARD_BACK_SERIAL.sub(REDACTED, text)
    return scrub_serials(text, serials)


def format_uptime(seconds: int) -> str:
    """Format an uptime duration as a human-readable string."""
    mins, secs = divmod(seconds, 60)
    hrs, mins = divmod(mins, 60)
    if hrs:
        return f"{hrs}h {mins}m {secs}s"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


@dataclass
class DiagEvent:
    """A timestamped diagnostic event.

    ``seq`` is the event's **stable identity** (DEC-314) and is assigned by
    :meth:`DiagnosticsService.log_event` from a monotonic per-session counter. The
    Logs page keys selection off it. Before it existed, selection was restored by
    frozen-view-model *equality*, which two identical messages logged in the same
    second satisfy — so the inspector could silently re-anchor onto the wrong
    event. A default of ``0`` keeps hand-built events (tests, fixtures) valid;
    only the service mints real ones.

    ``fields`` is optional structured metadata, carried **only where an emitter
    genuinely has it** and would otherwise flatten it into the message string. It
    is never synthesised from the message, and an empty mapping renders nothing —
    the Logs inspector shows no placeholder rows for absent data.
    """

    timestamp: float
    level: str  # "info", "warning", "error"
    source: str  # emitter tag, e.g. "polling", "api"
    message: str
    seq: int = 0
    fields: dict[str, str] = field(default_factory=dict)

    @property
    def time_str(self) -> str:
        return time.strftime("%H:%M:%S", time.localtime(self.timestamp))


#: The worst case a whole support-bundle export spends in subprocesses (lsmod,
#: `dkms status`, the fan-control software check, the daemon journal, the kernel
#: log), run one after another.
BUNDLE_SUBPROCESS_BUDGET_S = (
    LSMOD_TIMEOUT_S
    + DKMS_TIMEOUT_S
    + fan_tool_check.SYSTEMCTL_TIMEOUT_S
    + JOURNAL_TIMEOUT_S
    + KERNEL_LOG_TIMEOUT_S
)


@dataclass(frozen=True)
class SupportBundleDraft:
    """The GUI-state half of a support bundle (``snapshot_support_bundle``)."""

    bundle: dict
    missing: list[str]
    serials: frozenset[str]


class DiagnosticsService(QObject):
    """Collects diagnostic events, retrieves status detail, and exports support bundles.

    DEC-111: a ``QObject`` so the event-log view can subscribe to fresh events
    via Qt signals instead of polling the deque. Listeners on the main thread
    receive ``event_appended`` synchronously; cross-thread emitters get queued
    delivery automatically.
    """

    # Emitted whenever ``log_event`` appends a new entry.
    event_appended = Signal(object)  # DiagEvent
    # Emitted when ``clear_events`` is called so the view can flush its rows.
    events_cleared = Signal()
    # Emitted by ``set_hw_diagnostics`` after the cache and its arrival time
    # change (`VOLT-a`), so a panel that renders the cache redraws when any of
    # its writers — the poll worker, System State, the Hardware page — lands a
    # new result, instead of only on its own next show.
    hw_diagnostics_changed = Signal()

    def __init__(
        self,
        state: AppState | None = None,
        settings_service: AppSettingsService | None = None,
        profile_service: ProfileService | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._state = state
        self._settings_service = settings_service
        self._profile_service = profile_service
        self._events: deque[DiagEvent] = deque(maxlen=MAX_EVENTS)
        # Monotonic event identity (DEC-314). Never reset by ``clear_events``: an id
        # that is reused after a clear can collide with one the Logs page is still
        # holding as its selection, which is the exact ambiguity ``seq`` exists to
        # remove.
        self._seq = 0
        self.last_hw_diagnostics: HardwareDiagnosticsResult | None = None
        #: Wall-clock epoch at which ``last_hw_diagnostics`` arrived (`VOLT-a`).
        #: The cache has three writers at different times, so without this no
        #: consumer can say how old a snapshot is. ``None`` until the first
        #: ``set_hw_diagnostics``; a direct assignment to the cache leaves it
        #: unset, and a consumer must then say nothing about the reading's age.
        self.last_hw_diagnostics_at: float | None = None
        #: DEC-481: the last OpenFAN firmware update run this GUI saw, as the
        #: daemon sent it; ``None`` until one is seen. The bundle redacts it.
        self.last_openfan_update: dict | None = None

    @property
    def events(self) -> list[DiagEvent]:
        return list(self._events)

    def attach_alert_source(self, state: AppState) -> None:
        """Log alert onsets and recoveries into the event feed (DEC-282).

        This is the observer half of the alert lifecycle: ``AppState`` computes
        transitions and knows nothing about logging, and the dependency can only run
        this way round — this module already imports ``AppState`` at runtime, so the
        reverse import would be a cycle.

        Only genuine transitions arrive here, so a condition that persists across
        hundreds of polls still logs exactly one onset line and one recovery line.
        That matters more than it looks: the feed is capped at ``MAX_EVENTS`` entries,
        so logging per poll would flush every other diagnostic out of it within a
        couple of minutes.

        Generalises the hand-rolled dual-write at ``main.py``'s profile-load failure,
        whose DEC-111 comment already stated the principle — record the transition in
        the event log so the bundle carries it even after the user acknowledges.
        """
        state.alert_transitions.connect(self._on_alert_transitions)

    @Slot(list)
    def _on_alert_transitions(self, transitions: list) -> None:
        for tr in transitions:
            level, source, message = transition_to_log(tr)
            self.log_event(level, source, message, fields=transition_to_fields(tr))

    def set_openfan_update_record(self, raw: dict) -> None:
        """Keep the last firmware update run for the support bundle (DEC-481)."""
        self.last_openfan_update = dict(raw)

    def set_hw_diagnostics(self, result: HardwareDiagnosticsResult) -> None:
        """Record a ``GET /diagnostics/hardware`` result — the **only** writer.

        Two consumers, one entry point (DEC-229): the shared cache that pages
        render from, and ``AppState.board_info``, which the DMI-keyed hwmon
        label fallback table matches on. Splitting them is what broke gap #16 —
        the retired ``DiagnosticsPage`` pushed the board into ``AppState``, its
        v2.22.0 replacement kept only the cache, and `board_info` silently had
        no writer for seven minor releases (nothing failed loudly because the
        placeholder-label short-circuit masked it). Keeping both sides here
        means a future page can drop the *call* but not half of it.

        The two halves update on different rules. The **cache** always takes the
        newest result — a rescan legitimately refreshes header counts and revert
        tallies. **Board identity never downgrades**: this is not a startup-only
        latch (``SystemStatePage._on_rescan_ok`` re-fetches on every "Rescan
        Hardware" click), and DMI is a boot-time constant, so a re-read that
        comes back blank is a failed read, not a board that stopped existing.
        Overwriting on one would silently revert every hwmon fan to ``pwmN``
        mid-session and hand ``_role_preserving_label`` a role-less name again —
        re-opening the very floor bug this change closes, from a button click.

        The DEC-500 board layout goes to ``AppState.set_board_layout`` from here
        too, always taking the newest result.

        It also stamps ``last_hw_diagnostics_at`` and emits
        ``hw_diagnostics_changed`` (`VOLT-a`), for the same reason: a writer
        that bypassed this method would leave both stale.
        """
        self.last_hw_diagnostics = result
        self.last_hw_diagnostics_at = time.time()
        if self._state is not None:
            incoming, known = result.board, self._state.board_info
            if (incoming.vendor or incoming.name) or not (known.vendor or known.name):
                self._state.board_info = incoming
            # DEC-500: the layout follows the latest read, unlike the board
            # identity above — a driver reload can publish or withdraw the SIV.
            self._state.set_board_layout(result.board_layout)
            if result.kernel_release:
                self._state.kernel_release = result.kernel_release
            if result.hwmon.chips_detected:
                self._state.bound_drivers = {
                    c.device_id: c.bound_driver
                    for c in result.hwmon.chips_detected
                    if c.device_id and c.bound_driver
                }
        # Last, so a listener reads the cache, its time and the board together.
        self.hw_diagnostics_changed.emit()

    def log_event(
        self,
        level: str,
        source: str,
        message: str,
        *,
        fields: Mapping[str, str] | None = None,
    ) -> None:
        """Append one event to the session feed.

        ``fields`` is structured metadata the emitter already holds. Pass it only
        when it is real: the Logs inspector renders exactly the keys given and
        nothing when there are none (DEC-314). Values are coerced to ``str`` here so
        a caller may hand over ints, floats or enums without formatting them first.
        """
        self._seq += 1
        event = DiagEvent(
            timestamp=time.time(),
            level=level,
            source=source,
            message=message,
            seq=self._seq,
            fields={str(k): str(v) for k, v in (fields or {}).items()},
        )
        self._events.append(event)
        log.log(
            {"info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}.get(
                level, logging.INFO
            ),
            "[%s] %s",
            source,
            message,
        )
        # Notify subscribers AFTER the deque is updated so listeners that
        # re-read ``events`` (e.g. for export-current-view) see the row.
        self.event_appended.emit(event)

    def clear_events(self) -> None:
        self._events.clear()
        self.events_cleared.emit()

    # ─── Detail retrieval ────────────────────────────────────────────

    def format_daemon_status(self) -> str:
        """Format the current daemon status from AppState as readable text."""
        if not self._state:
            return "No application state available."

        lines = []
        lines.append(f"Connection: {self._state.connection.value}")
        lines.append(f"Mode: {self._state.mode.value}")

        if self._state.capabilities:
            caps = self._state.capabilities
            lines.append(f"Daemon version: {caps.daemon_version}")
            api_line = f"API version: {caps.api_version}"
            if caps.api_version != EXPECTED_API_VERSION:
                api_line += f"  [!] MISMATCH — GUI expects v{EXPECTED_API_VERSION}"
            lines.append(api_line)

        status = self._state.daemon_status
        if status:
            lines.append(f"Overall status: {status.overall_status}")
            if status.uptime_seconds is not None:
                lines.append(f"Uptime: {format_uptime(status.uptime_seconds)}")
            for s in status.subsystems:
                age = f" (age {s.age_ms}ms)" if s.age_ms is not None else ""
                reason = f" — {s.reason}" if s.reason else ""
                lines.append(f"  {s.name}: {s.status}{age}{reason}")
            # DEC-169: daemon-held live overrides + fan-identify holds, so a
            # support bundle records what the daemon was actively pinning.
            for o in status.overrides:
                lines.append(
                    f"Override: {o.control_id} {o.pwm_percent}% (expires {o.expires_in_secs}s)"
                )
            for i in status.fan_identify:
                # WIRE-p: the daemon reports whether it stopped the fan or
                # perturbed a pump, and at what duty. A support bundle that
                # records every identify as a stop misdescribes exactly the case
                # DEC-311 exists for.
                lines.append(
                    f"Identify: {i.fan_id} {i.describe_hold()} (expires {i.expires_in_secs}s)"
                )
        else:
            lines.append("Daemon status: not available (no response received)")

        lines.append(f"Sensors: {len(self._state.sensors)}")
        lines.append(f"Fans: {len(self._state.fans)}")
        lines.append(f"Warnings: {self._state.warning_count}")
        if self._state.active_profile_name:
            lines.append(f"Active profile: {self._state.active_profile_name}")

        lines.append("")
        lines.append("Source: GUI application state (snapshot at retrieval time)")
        return "\n".join(lines)

    def format_controller_status(self) -> str:
        """Format OpenFan controller detection and status from AppState."""
        if not self._state:
            return "No application state available."

        lines = []
        caps = self._state.capabilities
        if not caps:
            lines.append("Controller capabilities: not yet received from daemon")
            lines.append("")
            lines.append("The daemon has not responded to a capabilities request.")
            lines.append("Check that the daemon is running and reachable.")
            return "\n".join(lines)

        of = caps.openfan
        lines.append("OpenFan Controller:")
        lines.append(f"  Present: {'Yes' if of.present else 'No'}")
        if of.present:
            lines.append(f"  Channels: {of.channels}")
            lines.append(f"  Write support: {'Yes' if of.write_support else 'No'}")
            lines.append(f"  RPM support: {'Yes' if of.rpm_support else 'No'}")
        else:
            # `OFN-d`: state the fact, do not prescribe a remedy. The old text
            # ("Check USB connection and serial device permissions") is advice
            # predicated on the device existing, and the OpenFan Controller is
            # optional — on a machine that never had one it read as a fault.
            # The Logs page hides this probe entirely when absent; this branch
            # remains reachable through the support bundle and any direct caller,
            # so it must not lie there either.
            lines.append("  No OpenFan controller detected by the daemon.")
            lines.append("  This is expected if you do not have one — motherboard and GPU")
            lines.append("  fan control are unaffected.")

        hw = caps.hwmon
        lines.append("")
        lines.append("hwmon (motherboard):")
        lines.append(f"  Present: {'Yes' if hw.present else 'No'}")
        if hw.present:
            lines.append(f"  PWM headers: {hw.pwm_header_count}")
            lines.append(f"  Write support: {'Yes' if hw.write_support else 'No'}")

        # Subsystem freshness from status
        status = self._state.daemon_status
        if status:
            lines.append("")
            lines.append("Subsystem freshness:")
            for s in status.subsystems:
                age = f"age {s.age_ms}ms" if s.age_ms is not None else "no data"
                lines.append(f"  {s.name}: {s.status} ({age}) — {s.reason}")

        lines.append("")
        lines.append("Source: daemon /capabilities + /status endpoints (cached in GUI)")
        return "\n".join(lines)

    def format_gpu_status(self) -> str:
        """Format AMD GPU detection and fan state from AppState."""
        if not self._state:
            return "No application state available."

        lines = []
        caps = self._state.capabilities
        if not caps:
            lines.append("GPU capabilities: not yet received from daemon")
            return "\n".join(lines)

        gpu = caps.amd_gpu
        lines.append("AMD GPU:")
        lines.append(f"  Detected: {'Yes' if gpu.present else 'No'}")
        if gpu.present:
            lines.append(f"  Model: {gpu.model_name or 'Unknown'}")
            lines.append(f"  Display label: {gpu.display_label}")
            if gpu.pci_id:
                lines.append(f"  PCI ID: {gpu.pci_id}")
            lines.append(f"  Fan control method: {gpu.fan_control_method}")
            lines.append(f"  PMFW supported: {'Yes' if gpu.pmfw_supported else 'No'}")
            lines.append(f"  Fan RPM available: {'Yes' if gpu.fan_rpm_available else 'No'}")
            lines.append(f"  Fan write supported: {'Yes' if gpu.fan_write_supported else 'No'}")
            # DEC-446: what the GUI concludes, since daemons before it reported a
            # legacy (hwmon_pwm) card writable although no engine drives it.
            lines.append(f"  Profile can drive the fan: {'Yes' if gpu.profile_writable else 'No'}")
            lines.append(f"  Discrete GPU: {'Yes' if gpu.is_discrete else 'No'}")
            lines.append(f"  Overdrive enabled: {'Yes' if gpu.overdrive_enabled else 'No'}")
            if not gpu.overdrive_enabled and not gpu.pmfw_supported:
                lines.append("")
                lines.append("  Note: PMFW fan control requires overdrive to be enabled.")
                lines.append("  Add 'amdgpu.ppfeaturemask=0xfff7ffff' to your kernel parameters")
                lines.append("  and reboot to enable GPU fan curve control (any mask with")
                lines.append("  bit 0x4000 set works; from Linux 6.13 the kernel then logs")
                lines.append("  'Overdrive is enabled' and is marked tainted, as expected).")
        else:
            lines.append("  No AMD discrete GPU detected by daemon.")

        # Intel discrete GPU (DEC-121) — read-only monitoring.
        igpu = caps.intel_gpu
        lines.append("")
        lines.append("Intel GPU:")
        lines.append(f"  Detected: {'Yes' if igpu.present else 'No'}")
        if igpu.present:
            lines.append(f"  Model: {igpu.model_name or 'Unknown'}")
            lines.append(f"  Display label: {igpu.display_label}")
            if igpu.pci_id:
                lines.append(f"  PCI ID: {igpu.pci_id}")
            if igpu.driver:
                lines.append(f"  Driver: {igpu.driver}")
            lines.append(f"  Fan control method: {igpu.fan_control_method}")
            lines.append(f"  Fan RPM available: {'Yes' if igpu.fan_rpm_available else 'No'}")
            lines.append("  Fan write supported: No (firmware-managed, no kernel write path)")
        else:
            lines.append("  No Intel discrete GPU detected by daemon.")

        # NVIDIA discrete GPU (DEC-204) — read-only monitoring (nouveau + NVML).
        ngpu = caps.nvidia_gpu
        lines.append("")
        lines.append("NVIDIA GPU:")
        lines.append(f"  Detected: {'Yes' if ngpu.present else 'No'}")
        if ngpu.present:
            lines.append(f"  Model: {ngpu.model_name or 'Unknown'}")
            lines.append(f"  Display label: {ngpu.display_label}")
            if ngpu.pci_id:
                lines.append(f"  PCI ID: {ngpu.pci_id}")
            if ngpu.driver:
                lines.append(f"  Driver: {ngpu.driver}")
            if ngpu.driver_version:
                lines.append(f"  Driver version: {ngpu.driver_version}")
            lines.append(f"  Fan control method: {ngpu.fan_control_method}")
            lines.append(f"  Fan RPM available: {'Yes' if ngpu.fan_rpm_available else 'No'}")
            lines.append("  Fan write supported: No (read-only telemetry, no write path)")
        else:
            lines.append("  No NVIDIA discrete GPU detected by daemon.")

        # GPU fan state from fans list (AMD + Intel + NVIDIA discrete fans)
        gpu_fans = [
            f for f in self._state.fans if f.source in ("amd_gpu", "intel_gpu", "nvidia_gpu")
        ]
        if gpu_fans:
            lines.append("")
            lines.append("GPU Fan State:")
            for f in gpu_fans:
                rpm = f"{f.rpm} RPM" if f.rpm is not None else "N/A"
                pwm = f"{f.last_commanded_pwm}%" if f.last_commanded_pwm is not None else "auto"
                lines.append(f"  {f.id}: {rpm}, commanded: {pwm}, age: {f.age_ms}ms")

        lines.append("")
        lines.append("Source: daemon /capabilities + /fans endpoints (cached in GUI)")
        return "\n".join(lines)

    @staticmethod
    def collect_kernel_info() -> dict[str, str | int | None]:
        """Capture kernel release, fan-relevant boot parameters, and amdgpu's
        ppfeaturemask.

        Best-effort: every field is independently optional. Missing files
        return ``None`` so the support bundle can record absence rather
        than failing to write.

        DEC-098: the daemon's `amd_gpu.kernel_warnings` capability surfaces
        known regressions, but the support bundle still needs the raw
        kernel string and command line so a triager who sees a *new*
        regression has the data without asking the user to run `uname`.

        GSA-g: ``cmdline`` keeps only the fan- and GPU-driver parameters
        (:func:`bundle_cmdline`); ``cmdline_omitted`` counts the rest, so an
        empty ``cmdline`` is not read as an empty command line.
        """
        info: dict[str, str | int | None] = {
            "release": None,
            "version": None,
            "machine": None,
            "cmdline": None,
            "cmdline_omitted": None,
            "amdgpu_ppfeaturemask": None,
        }
        try:
            uname = os.uname()
            info["release"] = uname.release
            info["version"] = uname.version
            info["machine"] = uname.machine
        except OSError as e:
            log.debug("os.uname() failed: %s", e)

        try:
            cmdline = Path("/proc/cmdline").read_text(errors="replace")
            info["cmdline"], info["cmdline_omitted"] = bundle_cmdline(cmdline)
        except OSError as e:
            log.debug("read /proc/cmdline failed: %s", e)

        try:
            info["amdgpu_ppfeaturemask"] = (
                Path("/sys/module/amdgpu/parameters/ppfeaturemask")
                .read_text(errors="replace")
                .strip()
            )
        except OSError as e:
            log.debug("read amdgpu ppfeaturemask failed: %s", e)

        return info

    @staticmethod
    def collect_kernel_modules() -> str:
        """Return a filtered `lsmod` snapshot for fan / GPU drivers.

        Filters by `KERNEL_MODULE_FILTER` so the bundle stays focused.
        Returns a placeholder string on error rather than raising — the
        bundle export must remain resilient.
        """
        try:
            result = subprocess.run(
                ["lsmod"],
                capture_output=True,
                text=True,
                timeout=LSMOD_TIMEOUT_S,
            )
        except FileNotFoundError:
            return "lsmod not found (no /proc/modules access)"
        except subprocess.TimeoutExpired:
            return f"lsmod timed out after {LSMOD_TIMEOUT_S}s"
        except OSError as e:
            return f"lsmod failed: {e}"

        if result.returncode != 0:
            return f"lsmod exited {result.returncode}: {result.stderr.strip()[:200]}"

        lines = result.stdout.splitlines()
        if not lines:
            return "lsmod returned no output"
        # Keep the header line + any matching modules.
        header = lines[0]
        matches = [
            line for line in lines[1:] if any(line.startswith(mod) for mod in KERNEL_MODULE_FILTER)
        ]
        if not matches:
            return f"{header}\n(no matching modules: {', '.join(KERNEL_MODULE_FILTER)})"
        return "\n".join([header, *matches])

    @staticmethod
    def collect_distribution() -> dict[str, str] | None:
        """The distribution and its release, from os-release (``_OS_RELEASE_KEYS``),
        keyed in lower case; ``None`` when there is no readable os-release."""
        try:
            release = platform.freedesktop_os_release()
        except OSError as e:
            log.debug("os-release unreadable: %s", e)
            return None
        return {key.lower(): release[key] for key in _OS_RELEASE_KEYS if key in release}

    @staticmethod
    def collect_dkms_status() -> dict[str, object]:
        """The fan-driver lines of ``dkms status`` (``DKMS_MODULE_FILTER``).

        ``{"modules": [...], "other_modules_omitted": n}``, so an empty list is
        not read as "no DKMS modules", with ``exit_status`` added when dkms
        failed but still listed modules (one broken tree need not hide the
        rest); ``{"error": ...}`` when it did not run or printed nothing.
        """
        try:
            result = subprocess.run(
                ["dkms", "status"],
                capture_output=True,
                text=True,
                timeout=DKMS_TIMEOUT_S,
            )
        except FileNotFoundError:
            return {"error": "dkms is not installed"}
        except subprocess.TimeoutExpired:
            return {"error": f"dkms status timed out after {DKMS_TIMEOUT_S}s"}
        except OSError as e:
            return {"error": f"dkms status failed: {e}"}
        if result.returncode != 0 and not result.stdout.strip():
            return {"error": f"dkms status exited {result.returncode}"}

        kept: list[str] = []
        omitted = 0
        for line in result.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            # dkms 3 prints `name/version, kernel, arch: state`; older releases
            # `name, version, kernel, arch: state`.
            name = re.split(r"[/,]", line, maxsplit=1)[0].strip().replace("-", "_")
            if name.startswith(DKMS_MODULE_FILTER):
                kept.append(line)
            else:
                omitted += 1
        out: dict[str, object] = {"modules": kept, "other_modules_omitted": omitted}
        if result.returncode != 0:
            out["exit_status"] = result.returncode
        return out

    @staticmethod
    def fetch_kernel_log_amdgpu() -> str:
        """Return recent `amdgpu` / `smu` kernel log lines from journalctl.

        Bounded to `KERNEL_LOG_LINES` lines. Returns a placeholder string
        on permission error so the bundle still records the attempt.
        """
        try:
            result = subprocess.run(
                [
                    "journalctl",
                    "-k",
                    "-b",
                    "0",
                    "--no-pager",
                    f"--lines={KERNEL_LOG_LINES}",
                    "--grep=amdgpu|smu",
                ],
                capture_output=True,
                text=True,
                timeout=KERNEL_LOG_TIMEOUT_S,
            )
        except FileNotFoundError:
            return "journalctl not found"
        except subprocess.TimeoutExpired:
            return f"journalctl -k timed out after {KERNEL_LOG_TIMEOUT_S}s"
        except OSError as e:
            return f"journalctl -k failed: {e}"

        output = result.stdout.strip()
        stderr = result.stderr.strip()
        if not output:
            if stderr and "permission" in stderr.lower():
                return (
                    "journalctl -k denied (insufficient permissions). "
                    "Add your user to systemd-journal."
                )
            return "(no amdgpu/smu kernel log entries in current boot)"
        return output

    def fetch_journal_entries(self) -> str:
        """Fetch recent ventulusd journal entries via journalctl subprocess.

        Bounded to JOURNAL_LINE_LIMIT lines with a JOURNAL_TIMEOUT_S timeout.
        Returns formatted text or an error/permission message.
        """
        try:
            result = subprocess.run(
                [
                    "journalctl",
                    "-u",
                    "ventulusd",
                    "--no-pager",
                    f"--lines={JOURNAL_LINE_LIMIT}",
                    "--output=short-iso",
                ],
                capture_output=True,
                text=True,
                timeout=JOURNAL_TIMEOUT_S,
            )
        except FileNotFoundError:
            return (
                "journalctl not found.\n"
                "System journal access requires systemd and the journalctl command."
            )
        except subprocess.TimeoutExpired:
            return (
                f"journalctl timed out after {JOURNAL_TIMEOUT_S}s.\n"
                "The journal query took too long. Try again later."
            )
        except OSError as e:
            return f"Failed to run journalctl: {e}"

        output = result.stdout.strip()
        stderr = result.stderr.strip()

        if not output:
            msg = "No journal entries found for ventulusd."
            if stderr and "permission" in stderr.lower():
                msg += (
                    "\n\nInsufficient permissions to read system journal.\n"
                    "Add your user to the systemd-journal group:\n"
                    "  sudo usermod -aG systemd-journal $USER\n"
                    "Then log out and back in."
                )
            elif stderr:
                msg += f"\n\njournalctl stderr: {stderr[:200]}"
            else:
                msg += (
                    "\n\nThis may mean the service has not run recently, "
                    "or your user lacks journal read permissions."
                )
            return msg

        lines = [f"Last {JOURNAL_LINE_LIMIT} entries for ventulusd:"]
        lines.append("")
        lines.append(output)
        lines.append("")
        lines.append(f"Source: journalctl -u ventulusd (limit {JOURNAL_LINE_LIMIT} lines)")
        return "\n".join(lines)

    # ─── Support bundle ──────────────────────────────────────────────

    def _known_openfan_serials(self) -> set[str]:
        """Every OpenFAN USB serial this GUI has been told: the last update run's,
        and a silent board's (DEC-484)."""
        from ventulus.services.openfan_firmware_view import record_serials

        serials: set[str] = set()
        if self.last_openfan_update is not None:
            serials |= record_serials(self.last_openfan_update)
        ds = self._state.daemon_status if self._state else None
        if ds and ds.openfan_silent_board:
            serials.add(ds.openfan_silent_board.usb_serial)
        return serials

    def export_support_bundle(self, path: Path) -> None:
        """Export a JSON support bundle for troubleshooting, on the calling thread.

        The two halves are separate so the Logs page can run the slow one off the
        GUI thread: :meth:`snapshot_support_bundle` reads GUI-owned state and must
        run on the GUI thread; :meth:`complete_support_bundle` only spawns
        subprocesses and returns the text, which the page previews before saving.
        """
        self.finish_support_bundle(self.snapshot_support_bundle(), path)

    def snapshot_support_bundle(self) -> SupportBundleDraft:
        """Everything the bundle takes from AppState, settings and profiles.

        GUI thread only. The kernel, module, journal and kernel-log sections are
        left for :meth:`finish_support_bundle`, which runs their subprocesses.
        """
        missing: list[str] = []
        # GSA-g: an event can quote a daemon answer naming a by-id port.
        serials = self._known_openfan_serials()
        bundle: dict = {
            "timestamp": time.time(),
            "system": {
                # DEC-404 D-d: the bundle named the daemon's version and never the
                # GUI's own, so a triager could not tell which client produced it.
                "gui_version": APP_VERSION,
                "platform": platform.platform(),
                "python": sys.version,
                "arch": platform.machine(),
                # DEC-098: kernel release + boot parameters so triagers
                # can identify amdgpu regressions and verify ppfeaturemask
                # without asking the user for extra commands. Filled in by
                # finish_support_bundle; the keys are placed here to keep the order.
                "kernel": None,
                "kernel_modules": None,
                # The distribution, and the fan drivers DKMS built and for which
                # kernels: what a triager otherwise asks for first.
                "distribution": None,
                "dkms": None,
                # The known fan-control services and fancontrol's PID file
                # (`fan_tool_check`): unit names and systemd states only.
                "fan_control_software": None,
            },
            "events": [
                {
                    "time": e.time_str,
                    "level": e.level,
                    "source": e.source,
                    "message": scrub_journal(e.message, serials),
                }
                for e in self._events
            ],
        }

        if self._state:
            bundle["state"] = {
                "connection": self._state.connection.value,
                "mode": self._state.mode.value,
                "sensor_count": len(self._state.sensors),
                "fan_count": len(self._state.fans),
                "warning_count": self._state.warning_count,
                "active_profile": self._state.active_profile_name,
            }
            if self._state.capabilities:
                caps = self._state.capabilities
                bundle["capabilities"] = {
                    "daemon_version": caps.daemon_version,
                    "api_version": caps.api_version,
                    "expected_api_version": EXPECTED_API_VERSION,
                    "api_version_skew": caps.api_version != EXPECTED_API_VERSION,
                    "openfan_present": caps.openfan.present,
                    "openfan_channels": caps.openfan.channels,
                    "hwmon_present": caps.hwmon.present,
                    "hwmon_headers": caps.hwmon.pwm_header_count,
                }
            else:
                missing.append("capabilities: daemon not connected or not yet polled")
            if self._state.daemon_status:
                ds = self._state.daemon_status
                bundle["daemon_status"] = {
                    "overall": ds.overall_status,
                    "subsystems": [
                        {"name": s.name, "status": s.status, "age_ms": s.age_ms}
                        for s in ds.subsystems
                    ],
                    # DEC-481: the OpenFAN link, and any update running or
                    # needing recovery.
                    "openfan_link": ds.openfan_link,
                    "openfan_maintenance": (
                        asdict(ds.openfan_maintenance) if ds.openfan_maintenance else None
                    ),
                    # What the daemon is doing about safety and what it cannot
                    # drive, from the same poll. Ids and tokens only: a skipped
                    # control's name is the user's own text, so it stays out.
                    "uptime_seconds": ds.uptime_seconds,
                    "thermal_state": ds.thermal_state,
                    "emergency_causes": list(ds.emergency_causes),
                    "pump_stalls": [asdict(p) for p in ds.pump_stalls],
                    "advisories": [asdict(a) for a in ds.advisories],
                    "readiness": asdict(ds.readiness) if ds.readiness else None,
                    "unavailable_sensors": [
                        {"id": u.id, "reason": u.reason, "unavailable_for_ms": u.unavailable_for_ms}
                        for u in ds.unavailable_sensors
                    ],
                    "skipped_controls": [
                        {
                            "control_id": c.control_id,
                            "reason": c.reason,
                            "skipped_for_ms": c.skipped_for_ms,
                            "missing_sensors": list(c.missing_sensors),
                        }
                        for c in ds.skipped_controls
                    ],
                    "gpu_inventory_revision": ds.gpu_inventory_revision,
                    "undetected_gpus": [asdict(g) for g in ds.undetected_gpus],
                }
            else:
                missing.append("daemon_status: daemon not connected or not yet polled")
            # Each motherboard header and what the daemon can do with it: the
            # readable and writable channels. `label` is the driver's (or the
            # daemon's placeholder), never a name the user gave the fan.
            bundle["hwmon_headers"] = [
                {
                    "id": h.id,
                    "chip_name": h.chip_name,
                    "label": h.label,
                    "is_writable": h.is_writable,
                    "supports_enable": h.supports_enable,
                    "pwm_mode": h.pwm_mode,
                    "role": h.role,
                    "role_source": h.role_source,
                }
                for h in self._state.hwmon_headers
            ]
            # Fan state snapshot: speed, last commanded duty, and for a header its
            # live control mode, whether the daemon found it in manual mode, and
            # whether its writes are failing (None where the daemon did not say).
            bundle["fan_state"] = [
                {
                    "id": f.id,
                    "source": f.source,
                    "rpm": f.rpm,
                    "last_commanded_pwm": f.last_commanded_pwm,
                    "age_ms": f.age_ms,
                    "pwm_enable_mode": f.pwm_enable_mode,
                    "found_in_manual_mode": f.found_in_manual_mode,
                    "write_failing": f.write_failing,
                }
                for f in self._state.fans
            ]
            # DEC-514: fans with a speed and no control.
            bundle["monitor_fans"] = [
                {
                    "id": f.id,
                    "chip_name": f.chip_name,
                    "label": f.label,
                    "rpm": f.rpm,
                    "age_ms": f.age_ms,
                }
                for f in self._state.monitor_fans
            ]
        else:
            missing.append("state: AppState not available")

        # App settings — full settings minus pure window/layout state. The bundle
        # is exported and shared, but a troubleshooting bundle MUST keep the
        # diagnostically load-bearing settings (sensor-class overrides, card
        # sensor bindings, hidden-sensor ids, acknowledged kernel warnings, and
        # the profiles/themes dir overrides that are often the actual root cause)
        # — so it drops only _BUNDLE_EXCLUDED_SETTING_KEYS, NOT the whole
        # MACHINE_SPECIFIC_KEYS set that portable_dict() strips for export.
        if self._settings_service and hasattr(self._settings_service, "settings"):
            settings = self._settings_service.settings
            bundle["app_settings"] = {
                k: v
                for k, v in settings.to_dict().items()
                if k not in _BUNDLE_EXCLUDED_SETTING_KEYS
            }

        # Profile inventory (names + IDs, not full curve data)
        if self._profile_service and hasattr(self._profile_service, "profiles"):
            bundle["profiles"] = [
                {"id": p.id, "name": p.name, "controls": len(p.controls), "curves": len(p.curves)}
                for p in self._profile_service.profiles
            ]

        # Theme info
        if self._settings_service and hasattr(self._settings_service, "settings"):
            from ventulus.paths import themes_dir

            theme_dir = themes_dir()
            custom_themes = []
            if theme_dir.exists():
                custom_themes = [f.stem for f in theme_dir.glob("*.json")]
            bundle["themes"] = {
                "active_theme": settings.theme_name,
                "custom_themes": custom_themes,
                "series_color_count": len(settings.series_colors),
                "fan_alias_count": len(settings.fan_aliases),
            }

        # GPU capabilities for diagnosis
        if self._state and self._state.capabilities:
            gpu = self._state.capabilities.amd_gpu
            if gpu.present:
                bundle["gpu"] = {
                    "model": gpu.model_name,
                    "display_label": gpu.display_label,
                    "pci_id": gpu.pci_id,
                    "fan_control_method": gpu.fan_control_method,
                    "pmfw_supported": gpu.pmfw_supported,
                    "overdrive_enabled": gpu.overdrive_enabled,
                }

        # DEC-481: the last firmware update this GUI saw, without the board's serial.
        if self.last_openfan_update is not None:
            from ventulus.services.openfan_firmware_view import bundle_record

            bundle["openfan_firmware_update"] = bundle_record(self.last_openfan_update)

        # Hardware diagnostics (if previously fetched)
        if self.last_hw_diagnostics:
            hd = self.last_hw_diagnostics
            bundle["hardware_diagnostics"] = {
                "board": {
                    "vendor": hd.board.vendor,
                    "name": hd.board.name,
                    "bios_version": hd.board.bios_version,
                    "system_vendor": hd.board.system_vendor,
                    "system_model": hd.board.system_model,
                },
                "hwmon": {
                    # `BRD-x`: each chip with the name sysfs published, so a
                    # bundle from an it87 v2.0 board shows its suffixed naming
                    # (DEC-442) is in effect. "" from a pre-DEC-442 daemon.
                    "chips": [
                        {"chip_name": c.chip_name, "sysfs_chip_name": c.sysfs_chip_name}
                        for c in hd.hwmon.chips_detected
                    ],
                    "total_headers": hd.hwmon.total_headers,
                    "writable_headers": hd.hwmon.writable_headers,
                    "enable_revert_counts": hd.hwmon.enable_revert_counts,
                    "enable_revert_counts_unavailable": hd.hwmon.enable_revert_counts_unavailable,
                },
                # DEC-500: Secure Boot, lockdown, module.sig_enforce, and the
                # daemon's verdict on whether unsigned drivers load.
                "kernel_security": asdict(hd.kernel_security) if hd.kernel_security else None,
                # DEC-513: evidence of a management controller, which can run
                # the fans behind headers that accept writes.
                "bmc": asdict(hd.bmc) if hd.bmc else None,
            }

        return SupportBundleDraft(bundle, missing, frozenset(serials))

    def finish_support_bundle(self, draft: SupportBundleDraft, path: Path) -> None:
        """Run the bundle's subprocesses and write it to ``path``.

        Touches no GUI-owned state, so it may run on a worker thread. Raises on a
        failed write; the caller reports it.
        """
        from ventulus.paths import atomic_write

        atomic_write(path, self.complete_support_bundle(draft))

    def complete_support_bundle(self, draft: SupportBundleDraft) -> str:
        """Run the bundle's subprocesses and return the file's text: exactly what
        :meth:`finish_support_bundle` writes, and what the preview shows.

        Touches no GUI-owned state, so it may run on a worker thread.
        """
        bundle = draft.bundle
        missing = list(draft.missing)
        serials = set(draft.serials)
        bundle["system"]["kernel"] = self.collect_kernel_info()
        bundle["system"]["kernel_modules"] = self.collect_kernel_modules()
        bundle["system"]["distribution"] = self.collect_distribution()
        bundle["system"]["dkms"] = self.collect_dkms_status()
        bundle["system"]["fan_control_software"] = fan_tool_check.probe_fan_tools().to_bundle()

        # System journal (daemon logs), without the board's serial (GSA-g). The
        # Logs page shows the same lines unscrubbed: they stay on this machine.
        journal_text = self.fetch_journal_entries()
        if journal_text:
            bundle["journal"] = scrub_journal(journal_text, serials)
        else:
            missing.append("journal: journalctl returned no output")

        # DEC-098: kernel ring-buffer entries scoped to amdgpu/smu so a
        # silent fan_curve write failure leaves forensic evidence in the bundle.
        # (Not the SMU interface-version message: that one is benign on every
        # Navi 48 card and 7.0 dropped it — DEC-421/422.)
        kernel_log = self.fetch_kernel_log_amdgpu()
        if kernel_log:
            bundle["kernel_log_amdgpu"] = scrub_kernel_log(kernel_log)

        if missing:
            bundle["missing_sections"] = missing

        return json.dumps(bundle, indent=2) + "\n"
