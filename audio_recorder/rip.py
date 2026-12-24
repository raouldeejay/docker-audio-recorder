"""Who made a rip and with which gear, plus reusable presets for it."""

import json
import threading
from pathlib import Path

RIP_FIELDS = {
    "by": 80,
    "turntable": 120,
    "cartridge": 120,
    "preamp": 120,
    "interface": 120,
    "notes": 500,
}
# Set by the recorder, never by the person filling in the form.
CAPTURE_FIELDS = {"date": str, "input": str, "sample_rate": int, "bit_depth": int}
PRESETS_FILENAME = ".rip-presets.json"
MAX_PRESETS = 50
presets_lock = threading.Lock()


def normalize_rip(rip):
    """Validate the fields a person can fill in."""
    if rip is None:
        return {}
    if not isinstance(rip, dict):
        raise ValueError("Rip details must be an object")
    normalized = {}
    for field, limit in RIP_FIELDS.items():
        value = rip.get(field) or ""
        if not isinstance(value, str):
            raise ValueError(f"Rip details {field} must be a string")
        value = value.strip()
        if len(value) > limit:
            raise ValueError(f"Rip details {field} is too long (maximum {limit} characters)")
        if value:
            normalized[field] = value
    return normalized


def capture_details(rip):
    """Return what the recorder saved about the capture."""
    if not isinstance(rip, dict):
        return {}
    return {
        field: rip[field] for field, kind in CAPTURE_FIELDS.items()
        if rip.get(field) and type(rip[field]) is kind
    }


def read_presets(root):
    """Return saved presets sorted by name."""
    try:
        saved = json.loads(Path(root, PRESETS_FILENAME).read_text(encoding="utf-8"))
        presets = [{"name": _preset_name(p["name"]), "rip": normalize_rip(p["rip"])} for p in saved]
    except FileNotFoundError:
        return []
    except (ValueError, LookupError, TypeError) as e:
        raise ValueError(f"{PRESETS_FILENAME} cannot be read: {e}") from e
    return sorted(presets, key=lambda preset: preset["name"].casefold())


def save_preset(root, name, rip):
    """Add a preset, or replace the one with the same name."""
    name, rip = _preset_name(name), normalize_rip(rip)
    if not rip:
        raise ValueError("Fill in at least one field before saving a preset")
    with presets_lock:
        presets = [p for p in read_presets(root) if p["name"].casefold() != name.casefold()]
        if len(presets) >= MAX_PRESETS:
            raise ValueError(f"No more than {MAX_PRESETS} presets can be saved")
        _write_presets(root, [*presets, {"name": name, "rip": rip}])
        return read_presets(root)


def delete_preset(root, name):
    with presets_lock:
        presets = read_presets(root)
        remaining = [preset for preset in presets if preset["name"] != name]
        if len(remaining) == len(presets):
            raise FileNotFoundError("Preset not found")
        _write_presets(root, remaining)
        return remaining


def _write_presets(root, presets):
    path = Path(root, PRESETS_FILENAME)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(presets, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _preset_name(name):
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Enter a name for the preset")
    name = name.strip()
    if len(name) > 60 or not name.isprintable():
        raise ValueError("Use a preset name of at most 60 plain characters")
    return name
