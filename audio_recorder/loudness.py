"""Measure loudness (EBU R128) and peaks without changing any audio."""

import re
import subprocess
import tempfile

# Position of each figure in FFmpeg's summary, which is more precise than the
# per-frame values for quiet recordings.
SUMMARY = {
    "integrated": r"\bI:\s+(\S+) LUFS",
    "range": r"\bLRA:\s+(\S+) LU\b",
    "sample_peak": r"Sample peak:\s+Peak:\s+(\S+) dBFS",
    "true_peak": r"True peak:\s+Peak:\s+(\S+) dBFS",
}
SILENT = -70.0  # LUFS; the standard ignores anything below this


def measure_loudness(path):
    """Return integrated LUFS, range in LU, peaks in dB, and the peak position.

    The position tells whether music or a single click sets the highest peak.
    """
    # Frame data goes to a file: reading two pipes one after the other can block.
    with tempfile.NamedTemporaryFile("r", suffix=".txt") as frames:
        try:
            result = subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-v", "info", "-i", str(path),
                    "-map", "0:a:0", "-af",
                    "ebur128=peak=true+sample:metadata=1:framelog=quiet,"
                    f"ametadata=mode=print:key=lavfi.r128.true_peak:file={frames.name}",
                    "-f", "null", "/dev/null",
                ],
                capture_output=True, text=True, errors="replace", timeout=1800, check=True,
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise RuntimeError(f"Could not measure loudness: {e}") from e
        peak_at = _last_increase(frames)

    summary = result.stderr.rpartition("Summary:")[2]
    measured = {}
    for name, pattern in SUMMARY.items():
        match = re.search(pattern, summary)
        if match is None:
            raise RuntimeError("Could not read the loudness measurement")
        measured[name] = float(match.group(1))
    if measured["integrated"] <= SILENT:
        raise ValueError("The recording is too quiet to measure")
    return {**measured, "peak_at": peak_at}


def _last_increase(lines):
    """Return when the running maximum last rose, which is where the peak is."""
    time = position = highest = 0.0
    for line in lines:
        if line.startswith("frame:"):
            time = float(line.rpartition("pts_time:")[2])
        elif "=" in line:
            peak = float(line.rpartition("=")[2])
            if peak > highest:
                highest, position = peak, time
    return round(position, 1)
