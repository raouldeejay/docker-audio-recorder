"""Recording markers stored as Audacity label tracks.

One label per line: start seconds, end seconds, and text, separated by tabs.
Point labels have equal start and end times. Six decimals resolve single
samples at every supported rate.
"""

import math

MAX_MARKERS = 999
MAX_LABEL_LENGTH = 200


def normalize_markers(markers, max_markers=MAX_MARKERS):
    """Validate markers and return them in time order."""
    if not isinstance(markers, list):
        raise ValueError("Markers must be a list")
    if len(markers) > max_markers:
        raise ValueError(f"Too many markers (maximum {max_markers})")
    normalized = []
    for marker in markers:
        if not isinstance(marker, dict):
            raise ValueError("Each marker must be an object")
        start = _seconds(marker.get("start"))
        end = _seconds(marker.get("end", start))
        if end < start:
            raise ValueError("Marker end must not be before its start")
        label = marker.get("label", "")
        if not isinstance(label, str):
            raise ValueError("Marker label must be text")
        label = "".join(char if char.isprintable() else " " for char in label).strip()
        if len(label) > MAX_LABEL_LENGTH:
            raise ValueError(f"Marker label is too long (maximum {MAX_LABEL_LENGTH})")
        normalized.append({"start": start, "end": end, "label": label})
    return sorted(normalized, key=lambda marker: (marker["start"], marker["end"]))


def parse_labels(text, max_markers=MAX_MARKERS):
    """Read an Audacity label file."""
    if not isinstance(text, str):
        raise ValueError("Labels must be text")
    markers = []
    for number, line in enumerate(text.lstrip("\ufeff").splitlines(), start=1):
        # Lines starting with a backslash hold optional spectral ranges.
        if not line.strip() or line.startswith("\\"):
            continue
        fields = line.split("\t", 2)
        try:
            start, end = float(fields[0]), float(fields[1])
        except (IndexError, ValueError) as exc:
            raise ValueError(f"Line {number} is not an Audacity label") from exc
        label = fields[2] if len(fields) > 2 else ""
        markers.append({"start": start, "end": end, "label": label})
    return normalize_markers(markers, max_markers)


def format_labels(markers):
    """Write markers as an Audacity label file."""
    return "".join(
        f"{marker['start']:.6f}\t{marker['end']:.6f}\t{marker['label']}\n"
        for marker in markers
    )


def next_track(markers, tracks):
    """Return the index of the listed track to mark next.

    Names are followed in order, because titles can repeat on one release.
    """
    index = 0
    for marker in markers:
        for candidate in range(index, len(tracks)):
            if tracks[candidate]["title"].casefold() == marker["label"].casefold():
                index = candidate + 1
                break
    return index


def _seconds(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Marker times must be numbers")
    if not math.isfinite(value) or value < 0:
        raise ValueError("Marker times must be zero or later")
    return round(float(value), 6)
