"""Rebuild the samples inside known clicks from the sound around them.

The source is never written to. A repaired copy starts as a byte-for-byte copy,
after which only samples inside the given clicks are replaced.

Every click is treated as missing audio. A linear prediction model of the sound
on both sides then gives the samples that fit it best (Janssen, 1986).
"""

import json
import shutil
import subprocess
from operator import mul

from audio_recorder.recording import WavRecorder
from audio_recorder.tags import ffmpeg_tag_args, write_tags

ORDER = 32  # samples the model looks back
CONTEXT = 1000  # samples on each side used to learn the model
DAMAGE = 6.0  # times the normal prediction error; below this a channel is fine
MAX_REGION = 0.02  # seconds; longer holes cannot be rebuilt believably


def repair_copy(source, target, clicks, make_tags=None):
    """Write a copy of source with only the given clicks repaired.

    make_tags gets the number of changed clicks and returns the copy's tags.
    Returns how many clicks were changed.
    """
    suffix = source.suffix.lower()
    if suffix != ".flac":
        with open(source, "rb") as handle:
            _find_pcm(handle)  # reject unsupported files before copying
        shutil.copyfile(source, target)
        repaired = _repair_pcm_file(target, clicks)
        if make_tags:
            write_tags(target, make_tags(repaired))
        return repaired

    pcm = target.with_name(f"{target.name}.wav")
    try:
        _ffmpeg("-i", source, "-map", "0:a:0", "-c:a", f"pcm_s{_flac_depth(source)}le", pcm)
        repaired = _repair_pcm_file(pcm, clicks)
        _ffmpeg(
            "-i", pcm, "-i", source, "-map", "0:a:0", "-map_metadata", "1",
            *ffmpeg_tag_args(make_tags(repaired) if make_tags else {}), "-c:a", "flac", "-f", "flac", target,
        )
        return repaired
    finally:
        pcm.unlink(missing_ok=True)


def write_preview(source, target, rate, start, duration, clicks=()):
    """Write a short 16-bit WAV of a recording, optionally with clicks repaired."""
    first = max(0, round(start * rate))
    try:
        raw = subprocess.run(
            [
                "ffmpeg", "-nostdin", "-v", "error", "-ss", f"{first / rate:.6f}",
                "-t", f"{duration:.6f}", "-i", str(source), "-map", "0:a:0",
                "-ac", "2", "-f", "s32le", "pipe:1",
            ],
            capture_output=True, timeout=60, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError(f"Could not read audio: {e}") from e
    samples = _unpack(raw, 4, "little")
    channels = [samples[0::2], samples[1::2]]
    for click in clicks:
        begin = max(0, round(click["start"] * rate) - first)
        end = min(len(channels[0]), round(click["end"] * rate) - first)
        if 0 < end - begin <= MAX_REGION * rate:
            _repair_channels(channels, begin, end, 2 ** 31)
    mixed = [0] * len(samples)
    mixed[0::2], mixed[1::2] = channels
    recorder = WavRecorder(str(target), rate, 2, 16)
    recorder.write(b"".join((v >> 16).to_bytes(2, "little", signed=True) for v in mixed))
    recorder.close()


def _repair_pcm_file(path, clicks):
    repaired = 0
    with open(path, "r+b") as handle:
        offset, frames, rate, count, width, order = _find_pcm(handle)
        size = count * width
        for start, end in _merge(clicks, rate, frames):
            if end - start > MAX_REGION * rate:
                continue
            first = max(0, start - CONTEXT)
            handle.seek(offset + first * size)
            samples = _unpack(handle.read((min(frames, end + CONTEXT) - first) * size), width, order)
            channels = [samples[c::count] for c in range(count)]
            if not _repair_channels(channels, start - first, end - first, 2 ** (8 * width - 1)):
                continue
            handle.seek(offset + start * size)
            handle.write(b"".join(
                channel[i].to_bytes(width, order, signed=True)
                for i in range(start - first, end - first) for channel in channels
            ))
            repaired += 1
    return repaired


def _merge(clicks, rate, frames):
    """Return sorted, separate (start, end) frames within the recording."""
    merged = []
    for click in sorted(clicks, key=lambda c: c["start"]):
        start = max(0, round(click["start"] * rate))
        end = min(frames, round(click["end"] * rate))
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def _repair_channels(channels, start, end, full_scale):
    """Repair start:end in place where a channel is damaged; tell if any was."""
    changed = False
    for channel in channels:
        first, last = max(0, start - CONTEXT), min(len(channel), end + CONTEXT)
        rebuilt = _rebuild(channel[first:start], channel[start:end], channel[end:last])
        if rebuilt is not None:
            channel[start:end] = [
                max(-full_scale, min(full_scale - 1, round(value))) for value in rebuilt
            ]
            changed = True
    return changed


def _rebuild(before, damaged, after):
    """Return new samples for a damaged stretch, or None if it fits its surroundings."""
    model = _model(before, after)
    if model is None:
        return None
    # Prediction error exposes a click even underneath much louder music.
    normal = _errors(model, before) + _errors(model, after)
    if not normal:
        return None
    usual = (sum(e * e for e in normal) / len(normal)) ** 0.5
    if max(map(abs, _errors(model, before[-ORDER:] + damaged))) <= DAMAGE * max(usual, 1):
        return None

    size = len(damaged)
    ripple = [sum(map(mul, model, model[lag:])) for lag in range(ORDER + 1)]
    left = [0] * max(0, ORDER - len(before)) + before[-ORDER:]
    right = after[:ORDER] + [0] * max(0, ORDER - len(after))
    known = left + [0] * size + right
    mirror = ripple[:0:-1] + ripple
    wanted = [-sum(map(mul, mirror, known[i:i + 2 * ORDER + 1])) for i in range(size)]
    return _solve(ripple, wanted)


def _model(before, after):
    """Fit prediction coefficients to the sound on both sides (Levinson-Durbin)."""
    power = [
        sum(sum(map(mul, part, part[lag:])) for part in (before, after))
        for lag in range(ORDER + 1)
    ]
    if power[0] <= 0:
        return [1.0] + [0.0] * ORDER if before or after else None
    error = power[0] * (1 + 1e-9)
    model = [1.0]
    for size in range(1, ORDER + 1):
        reflection = -sum(map(mul, model, power[size:0:-1])) / error
        padded = model + [0.0]
        model = [a + reflection * b for a, b in zip(padded, reversed(padded))]
        error *= 1 - reflection * reflection
        if error <= 0:
            break
    return model + [0.0] * (ORDER + 1 - len(model))


def _errors(model, samples):
    backwards = model[::-1]
    return [
        sum(map(mul, backwards, samples[i:i + ORDER + 1])) for i in range(len(samples) - ORDER)
    ]


def _solve(ripple, wanted):
    """Solve the banded symmetric system with a Cholesky factorisation."""
    size = len(wanted)
    rows = []  # rows[i][k] is the factor at column i - ORDER + k
    values = []
    for i in range(size):
        row = [0.0] * (ORDER + 1)
        for k in range(max(0, ORDER - i), ORDER + 1):
            j = i - ORDER + k
            shift = i - j
            total = ripple[shift] - sum(map(mul, row[:k], rows[j][shift:] if j < i else row))
            row[k] = total / rows[j][ORDER] if j < i else max(total, 1e-12) ** 0.5
        rows.append(row)
        known = sum(row[k] * values[i - ORDER + k] for k in range(max(0, ORDER - i), ORDER))
        values.append((wanted[i] - known) / row[ORDER])
    for i in reversed(range(size)):
        values[i] /= rows[i][ORDER]
        for k in range(max(0, ORDER - i), ORDER):
            values[i - ORDER + k] -= rows[i][k] * values[i]
    return values


def _unpack(data, width, order):
    data = memoryview(data)
    return [
        int.from_bytes(data[i:i + width], order, signed=True)
        for i in range(0, len(data) - width + 1, width)
    ]


def _find_pcm(handle):
    """Return (offset, frames, rate, channels, bytes per sample, byte order)."""
    handle.seek(0, 2)
    file_size = handle.tell()
    handle.seek(0)
    header = handle.read(12)
    kind = (header[:4], header[8:12])
    if kind == (b"RIFF", b"WAVE"):
        order = "little"
    elif kind in ((b"FORM", b"AIFF"), (b"FORM", b"AIFC")):
        order = "big"
    else:
        raise ValueError("Only WAV, AIFF, and FLAC recordings can be repaired")
    sample_order = order
    layout = None
    position = 12
    while position + 8 <= file_size:
        handle.seek(position)
        name = handle.read(4)
        size = int.from_bytes(handle.read(4), order)
        if name == b"fmt ":
            data = handle.read(min(size, 40))
            tag = int.from_bytes(data[:2], order)
            if tag == 0xFFFE:
                tag = int.from_bytes(data[24:26], order)
            if tag == 1:
                layout = (
                    int.from_bytes(data[4:8], order), int.from_bytes(data[2:4], order),
                    int.from_bytes(data[14:16], order),
                )
        elif name == b"COMM":
            data = handle.read(min(size, 22))
            compression = data[18:22] if kind[1] == b"AIFC" else b"NONE"
            if compression in (b"NONE", b"sowt"):
                exponent = int.from_bytes(data[8:10], "big") - 16383
                rate = int.from_bytes(data[10:18], "big") >> (63 - exponent)
                layout = rate, int.from_bytes(data[:2], "big"), int.from_bytes(data[6:8], "big")
                sample_order = "little" if compression == b"sowt" else "big"
        elif name in (b"data", b"SSND"):
            if layout is None or layout[2] not in (16, 24, 32) or not layout[1]:
                raise ValueError("Only 16, 24, and 32-bit recordings can be repaired")
            rate, channels, depth = layout
            start = position + 8
            if name == b"SSND":
                start += 8 + int.from_bytes(handle.read(4), "big")
                size -= start - position - 8
            size = min(size, file_size - start)
            return start, size // (channels * depth // 8), rate, channels, depth // 8, sample_order
        position += 8 + size + size % 2
    raise ValueError("Recording contains no audio")


def _flac_depth(path):
    try:
        data = json.loads(subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=bits_per_raw_sample", "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout)
        depth = int(data["streams"][0]["bits_per_raw_sample"])
    except (OSError, subprocess.SubprocessError, ValueError, LookupError) as e:
        raise RuntimeError(f"Could not read audio: {e}") from e
    if depth not in (16, 24, 32):
        raise ValueError("Only 16, 24, and 32-bit recordings can be repaired")
    return depth


def _ffmpeg(*arguments):
    result = subprocess.run(
        ["ffmpeg", "-nostdin", "-y", "-v", "error", *map(str, arguments)],
        capture_output=True, text=True,
    )
    if result.returncode:
        raise RuntimeError(f"Could not write repaired copy: {result.stderr.strip()[-300:]}")
