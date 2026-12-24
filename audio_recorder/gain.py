"""Write a louder or quieter copy of a recording, and predict where it clips."""

import json
import subprocess
from array import array

from audio_recorder.tags import ffmpeg_tag_args

FULL_SCALE = 2 ** 31
BLOCK_SAMPLES = 8192
MOMENT_GAP = 0.05  # seconds; clipped samples closer together count as one moment
CODECS = {
    ".wav": {16: "pcm_s16le", 24: "pcm_s24le", 32: "pcm_s32le"},
    ".aif": {16: "pcm_s16be", 24: "pcm_s24be", 32: "pcm_s32be"},
    ".aiff": {16: "pcm_s16be", 24: "pcm_s24be", 32: "pcm_s32be"},
    ".flac": {16: "flac", 24: "flac"},
}


def find_clipping(path, gain):
    """Count the samples that would pass full scale with this gain in dB.

    Returns None when nothing clips. Decodes to 32-bit so every source bit counts.
    """
    rate, channels, _ = _probe(path)
    factor = 10 ** (gain / 20)
    highest = (FULL_SCALE - 1) / factor
    lowest = -FULL_SCALE / factor
    gap = MOMENT_GAP * rate * channels
    samples = moments = position = 0
    previous = -gap - 1
    worst, worst_at = 0, 0
    command = [
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-map", "0:a:0",
        "-f", "s32le", "-c:a", "pcm_s32le", "pipe:1",
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        while data := proc.stdout.read(BLOCK_SAMPLES * 4):
            block = array("i", data[:len(data) - len(data) % 4])
            # Only blocks that clip are visited sample by sample.
            if max(block) > highest or min(block) < lowest:
                for index, value in enumerate(block):
                    if lowest <= value <= highest:
                        continue
                    at = position + index
                    samples += 1
                    moments += at - previous > gap
                    previous = at
                    if abs(value) > worst:
                        worst, worst_at = abs(value), at
            position += len(block)
    if proc.returncode:
        raise RuntimeError("Could not read audio")
    if not samples:
        return None
    return {
        "samples": samples,
        "moments": moments,
        "share": samples / position,
        "worst_at": round(worst_at / channels / rate, 1),
    }


def write_gain_copy(source, target, gain, tags):
    """Write source with a gain in dB in its own format. Peaks past full scale are cut."""
    _, _, depth = _probe(source)
    codec = CODECS.get(source.suffix.lower(), {}).get(depth)
    if codec is None:
        raise ValueError("Only 16, 24, and 32-bit WAV and AIFF, or 16 and 24-bit FLAC, are supported")
    # Double precision, then one conversion that limits to full scale. The gain
    # leaves 16-bit steps uneven, which dither turns into faint noise.
    convert = "s16:dither_method=triangular" if depth == 16 else "s32"
    command = [
        "ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(source), "-map", "0:a:0",
        "-af", f"aformat=sample_fmts=dbl,volume={gain:.4f}dB:precision=double,aresample=osf={convert}",
        "-c:a", codec, "-map_metadata", "0", *ffmpeg_tag_args(tags),
    ]
    if codec == "flac" and depth == 24:
        command += ["-bits_per_raw_sample", "24"]
    if source.suffix.lower() in (".aif", ".aiff"):
        command += ["-write_id3v2", "1"]
    result = subprocess.run([*command, str(target)], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"Could not write the copy: {result.stderr.strip()[-300:]}")


def _probe(path):
    """Return sample rate, channels, and bit depth."""
    try:
        stream = json.loads(subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                "stream=sample_rate,channels,bits_per_sample,bits_per_raw_sample",
                "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=30, check=True,
        ).stdout)["streams"][0]
        depth = int(stream.get("bits_per_raw_sample") or stream.get("bits_per_sample") or 0)
        return int(stream["sample_rate"]), int(stream["channels"]), depth
    except (OSError, subprocess.SubprocessError, ValueError, LookupError) as e:
        raise RuntimeError(f"Could not read audio: {e}") from e
