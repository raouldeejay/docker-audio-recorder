"""Find the pauses between tracks in recordings that are never truly silent.

Vinyl and tape gaps contain surface noise, rumble, and clicks, so a fixed
silence threshold fails. A gap is instead a stretch far below the music around
it that sits on its own local noise floor.
"""

import subprocess
from statistics import median

RATE = 8000
HOP = 0.05  # seconds per level
SILENCE = -90.0
BELOW_MUSIC = 12.0  # dB under nearby music to be considered at all
MIN_DEPTH = 15.0  # dB between nearby music and the gap itself
FLOOR_MARGIN = 6.0  # dB above the local noise floor that still counts as noise
STEADY_SPREAD = 5.0  # dB; groove noise is steady, quiet music is not
MIN_GAP = 0.4
CLEAR_GAP = 1.0  # needed when no listed length confirms the gap
CLEAR_DEPTH = 20.0
OBVIOUS_DEPTH = 30.0  # trusted over a listed length that is far off
MIN_TRACK = 20.0
NEEDLE_DROP = 3.0  # a louder burst this short still belongs to the lead-in
PRE_ROLL = 0.2  # start tracks slightly before the music
TYPICAL_PAUSE = 2.0  # listed lengths leave out the pause


def measure_levels(path):
    """Return the level in dB for every HOP, ignoring rumble."""
    filters = (
        f"highpass=f=200,highpass=f=200,aresample={RATE},asetnsamples=n={int(RATE * HOP)}:p=0,"
        "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=RMS_level,"
        "ametadata=mode=print:key=lavfi.astats.Overall.RMS_level:file=-"
    )
    try:
        result = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
                "-ac", "1", "-af", filters, "-f", "null", "/dev/null",
            ],
            capture_output=True, text=True, timeout=1800, check=True,
        )
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"Could not analyse audio: {e}") from e
    levels = []
    for line in result.stdout.splitlines():
        if line.startswith("lavfi."):
            value = line.rpartition("=")[2]
            levels.append(SILENCE if "inf" in value or "nan" in value else max(SILENCE, float(value)))
    return levels


def find_gaps(levels):
    """Return (music start in seconds, gaps); gaps hold start, end, and depth in dB."""
    if not levels:
        return 0.0, []
    # A short median hides clicks, which would otherwise break up a gap.
    smooth = [median(levels[max(0, i - 3):i + 4]) for i in range(len(levels))]
    music = _music_reference(smooth)
    regions = []
    start = None
    for index, level in enumerate([*smooth, 0.0]):
        quiet = index < len(smooth) and level < music[index] - BELOW_MUSIC
        if quiet and start is None:
            start = index
        elif not quiet and start is not None:
            regions.append((start, index))
            start = None

    music_start = 0.0
    lead_in_end = 0
    gaps = []
    for start, end in regions:
        in_lead_in = (start - lead_in_end) * HOP < NEEDLE_DROP and not gaps
        if in_lead_in:
            lead_in_end = end
        found = _noise_run(smooth, music, start, end)
        if found is None:
            continue
        if in_lead_in:
            # Step over needle-up noise to the groove.
            while (later := _noise_run(smooth, music, found[1], end, steady=True)) is not None:
                found = later
            music_start = found[1] * HOP
        elif end < len(smooth):
            run_start, run_end, depth = found
            gaps.append({"start": run_start * HOP, "end": run_end * HOP, "depth": depth})
    return music_start, gaps


def suggest_tracks(tracks, music_start, gaps, duration, origin=None):
    """Combine gaps with an optional track list into named track starts.

    Every listed length is measured from the previous start that was found, so
    errors in listed lengths do not add up.
    """
    first = max(0.0, music_start - PRE_ROLL) if origin is None else origin
    suggested = [{"start": first, "label": tracks[0].get("title", "") if tracks else "", "basis": "start"}]
    if len(tracks) < 2:
        if not tracks:
            for gap in _clear_gaps(gaps, first, duration):
                suggested.append({"start": _track_start(gap), "label": "", "basis": "gap"})
        return suggested

    available = [gap for gap in gaps if gap["end"] > first]
    for index, track in enumerate(tracks[1:], start=1):
        current = suggested[-1]["start"]
        length = tracks[index - 1].get("duration_seconds")
        available = [gap for gap in available if _track_start(gap) > current + 1]
        gap = None
        if length:
            expected = current + length
            tolerance = max(8.0, length * 0.06)
            near = [g for g in available if abs(_track_start(g) - expected - TYPICAL_PAUSE) <= tolerance]
            if near:
                gap = min(
                    near,
                    key=lambda g: abs(_track_start(g) - expected - TYPICAL_PAUSE) - _strength(g) / 4,
                )
            else:
                reach = max(30.0, length * 0.35)
                gap = max(
                    (
                        g for g in _clear_gaps(available, current, duration)
                        if g["depth"] >= OBVIOUS_DEPTH and abs(_track_start(g) - expected) <= reach
                    ),
                    key=lambda g: _strength(g) - abs(_track_start(g) - expected) / 10,
                    default=None,
                )
        else:
            remaining = len(tracks) - index
            # The list says how many gaps to expect, so weaker ones may count too.
            clear = _clear_gaps(available, current, duration, MIN_DEPTH)
            strongest = sorted(clear, key=_strength, reverse=True)[:remaining]
            gap = min(strongest, key=lambda g: g["end"], default=None)
        if gap is not None:
            start, basis = _track_start(gap), "gap"
        elif length and expected < duration:
            start, basis = expected, "length"
        else:
            break
        suggested.append({"start": start, "label": track.get("title", ""), "basis": basis})
    return suggested


def _music_reference(smooth):
    """Median level of the 40 seconds around every position."""
    block = round(5 / HOP)
    reach = round(20 / HOP)
    overall = _percentile(smooth, 0.6)
    references = []
    for start in range(0, len(smooth), block):
        middle = start + block // 2
        nearby = _percentile(smooth[max(0, middle - reach):middle + reach], 0.6)
        # Long lead-ins and run-outs contain no music of their own.
        reference = nearby if nearby > overall - 15 else overall
        references.extend([reference] * min(block, len(smooth) - start))
    return references


def _noise_run(smooth, music, start, end, steady=False):
    """Return the longest stretch on the noise floor within a quiet region."""
    region = smooth[start:end]
    if len(region) * HOP < MIN_GAP:
        return None
    limit = _percentile(region, 0.1) + FLOOR_MARGIN
    best = None
    run = None
    for index in range(start, end + 1):
        if index < end and smooth[index] <= limit:
            run = index if run is None else run
        elif run is not None:
            if best is None or index - run > best[1] - best[0]:
                best = (run, index)
            run = None
    if best is None or (best[1] - best[0]) * HOP < (CLEAR_GAP if steady else MIN_GAP):
        return None
    levels = smooth[best[0]:best[1]]
    if steady and _percentile(levels, 0.9) - _percentile(levels, 0.1) > STEADY_SPREAD:
        return None
    depth = music[best[0]] - median(levels)
    return (*best, round(depth, 1)) if depth >= MIN_DEPTH else None


def _clear_gaps(gaps, first, duration, min_depth=CLEAR_DEPTH):
    """Keep gaps that stand on their own, dropping the weaker of close neighbours."""
    kept = []
    for gap in gaps:
        if gap["end"] - gap["start"] < CLEAR_GAP or gap["depth"] < min_depth:
            continue
        if _track_start(gap) < first + MIN_TRACK:
            continue
        if _track_start(gap) > duration - MIN_TRACK:
            continue
        if kept and _track_start(gap) - _track_start(kept[-1]) < MIN_TRACK:
            if _strength(gap) > _strength(kept[-1]):
                kept[-1] = gap
            continue
        kept.append(gap)
    return kept


def _track_start(gap):
    return max((gap["start"] + gap["end"]) / 2, gap["end"] - PRE_ROLL)


def _strength(gap):
    return gap["depth"] + 3 * min(gap["end"] - gap["start"], 4)


def _percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]
