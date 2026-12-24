"""Regenerable, sample-positioned waveform peak caches."""

import json
import subprocess
import sys
from array import array


class PeakAccumulator:
    """Reduce interleaved integer PCM to per-channel min/max peak buckets."""

    def __init__(self, sample_rate, bitdepth, channels, peaks_per_second=20, max_points=None):
        self.sample_rate = int(sample_rate)
        self.bitdepth = int(bitdepth)
        self.channels = max(1, int(channels))
        self.frames_per_peak = max(1, self.sample_rate // int(peaks_per_second))
        self.max_points = max_points
        self.points = []
        self._frames = 0
        self._mins = [1.0] * self.channels
        self._maxs = [-1.0] * self.channels
        self.total_frames = 0

    def add(self, pcm):
        # Runs on the capture router thread, so it must stay far faster than real
        # time: min()/max() over whole slices, never a Python loop per sample.
        width = self.bitdepth // 8
        if not pcm or width not in (1, 2, 3, 4):
            return
        frames = len(pcm) // (width * self.channels)
        samples, offset, full_scale = _signed_samples(
            pcm[:frames * width * self.channels], width
        )
        position = 0
        while position < frames:
            count = min(frames - position, self.frames_per_peak - self._frames)
            start = position * self.channels
            stop = start + count * self.channels
            for channel in range(self.channels):
                values = samples[start + channel:stop:self.channels]
                low = (min(values) - offset) / full_scale
                high = (max(values) - offset) / full_scale
                self._mins[channel] = min(self._mins[channel], low)
                self._maxs[channel] = max(self._maxs[channel], high)
            position += count
            self._frames += count
            self.total_frames += count
            if self._frames == self.frames_per_peak:
                self._append_point()

    def finish(self):
        if self._frames:
            self._append_point()

    def payload(self):
        return {
            "version": 1,
            "sample_rate": self.sample_rate,
            "channels": self.channels,
            "frames_per_peak": self.frames_per_peak,
            "total_frames": self.total_frames,
            "points": list(self.points),
        }

    def _append_point(self):
        point = []
        for low, high in zip(self._mins, self._maxs):
            point.extend((round(low, 4), round(high, 4)))
        self.points.append(point)
        if self.max_points and len(self.points) > self.max_points:
            del self.points[:len(self.points) - self.max_points]
        self._frames = 0
        self._mins = [1.0] * self.channels
        self._maxs = [-1.0] * self.channels


def _signed_samples(pcm, width):
    """Return (samples, zero offset, full scale) for little-endian PCM."""
    if width == 1:
        return pcm, 128, 128.0
    if width == 3:
        # Place each 24-bit sample in the top bytes of a 32-bit one.
        padded = bytearray(len(pcm) // 3 * 4)
        padded[1::4] = pcm[0::3]
        padded[2::4] = pcm[1::3]
        padded[3::4] = pcm[2::3]
        pcm, width = padded, 4
    samples = array("h" if width == 2 else "i")
    samples.frombytes(pcm)
    if sys.byteorder == "big":
        samples.byteswap()
    return samples, 0, float(1 << (width * 8 - 1))


def downsample_points(points, max_points):
    """Merge neighbouring peaks so at most max_points remain."""
    step = -(-len(points) // max_points)
    if step <= 1:
        return points, 1
    merged = []
    for start in range(0, len(points), step):
        columns = zip(*points[start:start + step])
        merged.append([
            (max if index % 2 else min)(column) for index, column in enumerate(columns)
        ])
    return merged, step


def decode_peaks(path, peaks_per_second=20, start=None, duration=None):
    """Decode a finished recording, or one section of it, into peaks."""
    try:
        probe = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0",
                "-show_entries", "stream=sample_rate,channels", "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=30, check=True,
        )
        stream = json.loads(probe.stdout)["streams"][0]
        rate, channels = int(stream["sample_rate"]), int(stream["channels"])
    except (OSError, subprocess.SubprocessError, ValueError, LookupError) as e:
        raise RuntimeError(f"Could not read audio: {e}") from e

    section = []
    if start is not None:
        section += ["-ss", f"{start:.6f}"]
    if duration is not None:
        section += ["-t", f"{duration:.6f}"]
    peaks = PeakAccumulator(rate, 16, channels, peaks_per_second)
    with subprocess.Popen(
        [
            "ffmpeg", "-nostdin", "-v", "quiet", *section, "-i", str(path),
            "-map", "0:a:0", "-f", "s16le", "-c:a", "pcm_s16le", "pipe:1",
        ],
        stdout=subprocess.PIPE,
    ) as decoder:
        while chunk := decoder.stdout.read(65536 * channels * 2):
            peaks.add(chunk)
    if decoder.returncode:
        raise RuntimeError("Could not decode audio")
    peaks.finish()
    return peaks
