"""Carry saved sensor and header ids onto the ones their devices have now (DEC-492, DEC-519).

Qt-free; the view-model half of the house pattern, beside ``id_migration``
(DEC-247), whose shape it follows: match against the **live** set, accept a single
candidate only, and let the caller announce the moves.

The daemon names a memory module, another SMBus chip and a USB cooler by where
they sit instead of by a number the kernel hands out, so every id saved against an
old form stops matching. The old id does not contain the new one, so the rule
(:func:`~ventulus.knowledge.device_id.resolve_saved_id`) is applied on a poll:
cross-form only (legacy ↔ stable, both directions), and any second device that
could be meant refuses the move. The daemon applies the same rule to its own
stores, to the profiles it serves and to the curves it evaluates.

Profiles are re-saved only where that cannot publish something the user did not:
the profile the Controls page holds with unsaved edits, and an unpublished local
draft (``ProfileService`` promises no background sync), are re-keyed in memory
only. A daemon from before the change does not hot-reload the active profile on a
save, so after a daemon downgrade it needs re-activating (docs/20).

**No safety input is decided here.** A member keeps its label and its source, which
carry its floor; whether a header is a pump is the daemon's to say
(``stop_permitted``), and it protects every header a saved pump could mean.

Sensor stores: chart colours and hidden chart series (``sensor:<id>`` keys), sensor
class overrides, Overview-hidden sensors, and profile ``curves[].sensor_id``. Header
stores: fan names, hardware notes, the ``fan:<id>:rpm`` chart keys, and
profile members. The daemon's own (preferred sensors, roles, cooling devices) are
followed there.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from ventulus.knowledge.device_id import resolve_saved_id

SENSOR_SERIES_PREFIX = "sensor:"
FAN_SERIES_PREFIX = "fan:"


def find_sensor_id_moves(
    saved: Iterable[str], live: Iterable[str], unavailable: Iterable[str]
) -> dict[str, str]:
    """``{saved id: live id}`` for every saved sensor id that is not live and
    resolves by the shared rule. ``unavailable`` (the daemon's quarantined ids and
    its headers) is required: a second device must block a move, so no caller may
    leave it out."""
    live = list(live)
    unavailable = list(unavailable)
    moves: dict[str, str] = {}
    for sid in set(saved):
        target = resolve_saved_id(sid, live, unavailable)
        if target is not None and target != sid:
            moves[sid] = target
    return moves


def find_header_id_moves(saved: Iterable[str], live: Iterable[str]) -> dict[str, str]:
    """``{saved id: live id}`` for one store keyed by header.

    Two saved ids that would meet on one live id, or one that would land on a live
    id the store already holds, stay where they are: a name belongs to one fan.
    """
    live = list(live)
    claims: dict[str, list[str]] = {}
    for hid in dict.fromkeys(saved):
        target = resolve_saved_id(hid, live, ())
        if target is not None:
            claims.setdefault(target, []).append(hid)
    return {from_[0]: to for to, from_ in claims.items() if len(from_) == 1 and from_[0] != to}


def series_sensor_ids(keys: Iterable[str]) -> list[str]:
    """The sensor ids inside ``sensor:<id>`` chart-series keys."""
    return [k[len(SENSOR_SERIES_PREFIX) :] for k in keys if k.startswith(SENSOR_SERIES_PREFIX)]


def series_fan_ids(keys: Iterable[str]) -> list[str]:
    """The fan ids inside ``fan:<id>:<metric>`` chart-series keys."""
    return [
        k[len(FAN_SERIES_PREFIX) :].rpartition(":")[0]
        for k in keys
        if k.startswith(FAN_SERIES_PREFIX)
    ]


def rekey_series_key(key: str, moves: Mapping[str, str]) -> str:
    if key.startswith(SENSOR_SERIES_PREFIX):
        sid = key[len(SENSOR_SERIES_PREFIX) :]
        if sid in moves:
            return SENSOR_SERIES_PREFIX + moves[sid]
    elif key.startswith(FAN_SERIES_PREFIX):
        fan_id, _, metric = key[len(FAN_SERIES_PREFIX) :].rpartition(":")
        if fan_id in moves:
            return f"{FAN_SERIES_PREFIX}{moves[fan_id]}:{metric}"
    return key


def rekey_list(items: Iterable[str], moves: Mapping[str, str], *, series: bool) -> list[str]:
    """Re-key a list of ids (or chart-series keys), order kept, deduped."""
    out: list[str] = []
    for item in items:
        new = rekey_series_key(item, moves) if series else moves.get(item, item)
        if new not in out:
            out.append(new)
    return out


def rekey_mapping(mapping: Mapping[str, object], moves: Mapping[str, str], *, series: bool) -> dict:
    """Re-key a dict's keys. An entry already at the live key wins over a moved
    one: it can only have been written against the live id."""
    out = {
        k: v
        for k, v in mapping.items()
        if (rekey_series_key(k, moves) if series else moves.get(k, k)) == k
    }
    for k, v in mapping.items():
        new = rekey_series_key(k, moves) if series else moves.get(k, k)
        if new != k:
            out.setdefault(new, v)
    return out


def rekey_profile_curves(profile, moves: Mapping[str, str]) -> int:
    """Point every curve of ``profile`` whose ``sensor_id`` moved at its live id.
    Returns how many curves changed."""
    changed = 0
    for curve in profile.curves:
        new = moves.get(curve.sensor_id)
        if new is not None:
            curve.sensor_id = new
            changed += 1
    return changed
