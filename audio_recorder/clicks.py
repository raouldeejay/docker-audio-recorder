"""Locate clicks and pops without changing any audio.

A click is a burst of high frequencies that is far above the sound both before
and after it and gone within a few milliseconds. Percussion also starts
abruptly, but it decays, so the sound after it stays loud.

Groove damage mostly hits one groove wall, so clicks differ between left and
right while drums are usually centred. The left-right difference is therefore
searched too: centred music cancels out there and clicks remain.

A scratch crosses neighbouring grooves, so it returns once per turn of the
record. That exact interval is strong evidence, which lets the weaker clicks of
a scratch be accepted too.
"""

import subprocess
from array import array
from bisect import bisect_left, bisect_right
from math import log10
from statistics import median

SENSITIVITY = {"low": 26.0, "normal": 20.0, "high": 15.0}  # dB above surroundings
MAX_CLICKS = 20000
TURNS = {"33": 60 / (100 / 3), "45": 60 / 45}  # seconds per turn
REPEAT_SCORE = 10.0  # enough for a click that returns every turn
SPEED_ERROR = 0.003  # turntable speed tolerance
TURN_JITTER = 0.004  # seconds a click may be off from one turn to the next
CHANCE = 0.1  # expected accidental scratches per recording
BEATS = (1 / 4, 1 / 3, 1 / 2, 2 / 3, 3 / 4)
MANUAL_SCORE = 8.0  # someone heard it, so accept much weaker evidence
REACTION = 1.0  # seconds between hearing a click and marking it
MIN_PEAK = 60  # of 32768, after filtering
CONTEXT = 24  # blocks of about 1 ms needed on both sides
NEAR = 3
MAX_WIDTH = 4  # blocks
CHUNK_SECONDS = 10
CHANNELS = 3  # left, right, and half their difference
FILTERS = (
    "aformat=channel_layouts=stereo,highpass=f=4000,highpass=f=4000,"
    "pan=3c|c0=c0|c1=c1|c2=0.5*c0-0.5*c1"
)
CENTRED = 0.15  # share of energy that differs between left and right
DRUM_WIDTH = 0.001  # seconds; centred hits longer than this count as percussion


def detect_clicks(path, rate, min_score, start=0.0, duration=None):
    """Return clicks as dicts with start, end (seconds), and score in dB."""
    block = max(1, rate // 1000) * CHANNELS
    first_frame = round(start * rate)
    section = ["-ss", f"{first_frame / rate:.6f}"] if first_frame else []
    if duration is not None:
        section += ["-t", f"{duration:.6f}"]
    command = [
        "ffmpeg", "-nostdin", "-v", "error", *section, "-i", str(path), "-map", "0:a:0",
        "-af", FILTERS,
        "-f", "s16le", "-c:a", "pcm_s16le", "pipe:1",
    ]
    clicks = []
    # Zero padding lets clicks at the very edges be judged like any other.
    samples = array("h", bytes(2 * block * CONTEXT))
    position = first_frame - CONTEXT * block // CHANNELS
    size = block * (CHUNK_SECONDS * 1000) * 2
    frame_bytes = 2 * CHANNELS
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as decoder:
        while True:
            data = decoder.stdout.read(size)
            final = len(data) < size
            samples.frombytes(data[:len(data) // frame_bytes * frame_bytes])
            if final:
                samples.frombytes(bytes(2 * (block * (CONTEXT + 1) - len(samples) % block)))
            usable = len(samples) // block
            for found_start, found_end, score in _scan(samples, usable, block, rate, min_score):
                clicks.append({
                    "start": max(0, position + found_start) / rate,
                    "end": (position + found_end) / rate,
                    "score": score,
                })
            if final:
                break
            done = usable - 2 * CONTEXT
            samples = samples[done * block:]
            position += done * block // CHANNELS
    if decoder.returncode:
        raise RuntimeError("Could not analyse audio")
    return clicks


def detect_all_clicks(path, rate, min_score):
    """Return (clicks, speed), including weaker clicks that belong to a scratch.

    Clicks that return every turn get a "speed" key; speed is None without any.
    """
    clicks = detect_clicks(path, rate, min(min_score, REPEAT_SCORE))
    speed, repeating = find_scratches(clicks)
    for index in repeating:
        clicks[index]["speed"] = speed
    return [c for c in clicks if c["score"] >= min_score or "speed" in c], speed


def find_heard_click(path, rate, heard_at, known=()):
    """Return the most likely new click just before the moment someone reacted."""
    start = max(0.0, heard_at - REACTION)
    clicks = detect_clicks(path, rate, MANUAL_SCORE, start, heard_at + 0.05 - start)
    clicks = [click for click in clicks if not overlaps(click, known)]
    return max(clicks, key=lambda click: click["score"], default=None)


def find_scratches(clicks):
    """Return (speed, indexes) of clicks that return every turn of the record.

    A record plays at one speed, so only the better matching speed counts.
    """
    times = [click["start"] for click in clicks]
    found = {speed: _repeating(times, turn) for speed, turn in TURNS.items()}
    speed = max(found, key=lambda name: len(found[name]))
    return (speed, found[speed]) if found[speed] else (None, set())


def _repeating(times, turn):
    """Return the indexes of times that belong to a series one turn apart."""

    def closest(time, tolerance):
        at = bisect_left(times, time)
        near = [i for i in (at - 1, at) if 0 <= i < len(times)]
        best = min(near, key=lambda i: abs(times[i] - time))
        return best if abs(times[best] - time) <= tolerance else None

    def follow(first, second):
        series, turns = [first, second], 1
        while True:
            step = (times[series[-1]] - times[first]) / turns
            for skipped in (1, 2):  # music may hide one turn
                following = closest(times[series[-1]] + skipped * step, TURN_JITTER * skipped)
                if following is not None and following > series[-1]:
                    break
            else:
                return series, step
            series.append(following)
            turns += skipped

    used = set()
    for first in range(len(times)):
        if first in used:
            continue
        seconds = range(
            bisect_left(times, times[first] + turn * (1 - SPEED_ERROR)),
            bisect_right(times, times[first] + turn * (1 + SPEED_ERROR)),
        )
        series, step = max(
            (follow(first, second) for second in seconds), key=lambda s: len(s[0]), default=([], 0)
        )
        if len(series) < 3:
            continue
        # Busy passages line up by accident, so they need a longer series.
        start, end = times[first] - turn, times[series[-1]] + turn
        others = bisect_right(times, end) - bisect_left(times, start) - len(series)
        density = others / (end - start)
        accident = len(times) * min(1, density * 2 * SPEED_ERROR * turn)
        accident *= min(1, 3 * density * 2 * TURN_JITTER) ** (len(series) - 2)
        if accident > CHANCE:
            continue
        # Four beats at 133 or 180 BPM last exactly one turn, but music also
        # has hits on the beats in between.
        if any(
            2 * sum(closest(times[i] + beat * step, 0.02) is not None for i in series) >= len(series)
            for beat in BEATS
        ):
            continue
        used.update(series)
    return used


def overlaps(click, others):
    """Tell whether a click touches any of the others."""
    return any(click["start"] <= o["end"] and click["end"] >= o["start"] for o in others)


def _scan(samples, blocks, block, rate, min_score):
    """Yield (start frame, end frame, score) for clicks with full context."""
    found = []
    width = block // CHANNELS
    for channel in range(CHANNELS):
        signal = samples[channel:blocks * block:CHANNELS]
        found.extend(_scan_signal(signal, width, min_score))
    found.sort()
    merged = []
    for start, end, score in found:
        if merged and start <= merged[-1][1]:
            last = merged[-1]
            merged[-1] = (last[0], max(last[1], end), max(last[2], score))
        else:
            merged.append((start, end, score))
    for start, end, score in merged:
        if (end - start) / rate > DRUM_WIDTH:
            left = samples[max(0, start) * CHANNELS:end * CHANNELS:CHANNELS]
            right = samples[max(0, start) * CHANNELS + 1:end * CHANNELS:CHANNELS]
            same = sum((a + b) ** 2 for a, b in zip(left, right))
            different = sum((a - b) ** 2 for a, b in zip(left, right))
            if different < CENTRED * (same + different):
                continue
        yield start, end, score


def _scan_signal(signal, block, min_score):
    blocks = len(signal) // block
    peaks = [
        max(max(part), -min(part))
        for part in (signal[i:i + block] for i in range(0, blocks * block, block))
    ]
    # Cheap test first: far fewer than 1% of the blocks get past it.
    candidates = [
        index for index, (before, peak, after)
        in enumerate(
            zip(peaks[CONTEXT - 6:], peaks[CONTEXT:blocks - CONTEXT], peaks[CONTEXT + 6:]), CONTEXT
        )
        if peak >= MIN_PEAK and peak > 2 * before and peak > 2 * after
    ]
    for index in candidates:
        peak = peaks[index]
        nearby = peaks[index - NEAR:index + NEAR + 1]
        if peak != max(nearby) or nearby.index(peak) != NEAR:
            continue
        around = max(
            median(peaks[index - CONTEXT:index - NEAR]),
            median(peaks[index + NEAR + 1:index + CONTEXT]),
            1,
        )
        score = 20 * log10(peak / around)
        if score < min_score:
            continue
        halfway = (peak * around) ** 0.5
        if sum(level > halfway for level in peaks[index - 8:index + 9]) > MAX_WIDTH:
            continue
        limit = max(3 * around, peak * 0.05)
        first = (index - NEAR) * block
        loud = [
            offset for offset, value in enumerate(signal[first:(index + NEAR + 1) * block])
            if value > limit or -value > limit
        ] or [NEAR * block, (NEAR + 1) * block - 1]
        yield first + loud[0] - 2, first + loud[-1] + 3, round(score, 1)
