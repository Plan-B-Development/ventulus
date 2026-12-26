"""The computer's name from its firmware's maker and model (DEC-514). Qt-free."""

from __future__ import annotations

#: What firmware writes for a model nobody filled in, lower-cased.
_DMI_PLACEHOLDERS = frozenset(
    {
        "system product name",
        "to be filled by o.e.m.",
        "default string",
        "not specified",
        "not applicable",
        "o.e.m.",
        "oem",
        "none",
        "unknown",
    }
)


def system_identity(vendor: str | None, model: str | None, board_name: str | None) -> str | None:
    """``"Dell Inc. Precision 5820 Tower"``, or ``None`` where the firmware names
    no model, or only repeats the board's name."""
    model = (model or "").strip()
    if not model or model.lower() in _DMI_PLACEHOLDERS or model == board_name:
        return None
    vendor = (vendor or "").strip()
    if not vendor or model.lower().startswith(vendor.lower()):
        return model
    return f"{vendor} {model}"
