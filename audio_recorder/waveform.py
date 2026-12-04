"""Regenerable, sample-positioned waveform peak caches."""

import struct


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
        width = self.bitdepth // 8
        frame_size = width * self.channels
        if not pcm or width not in (1, 2, 3, 4):
            return
        for offset in range(0, len(pcm) - frame_size + 1, frame_size):
            for channel in range(self.channels):
                value = _read_sample(pcm, offset + channel * width, self.bitdepth)
                normalized = max(-1.0, min(1.0, value / float(1 << (self.bitdepth - 1))))
                self._mins[channel] = min(self._mins[channel], normalized)
                self._maxs[channel] = max(self._maxs[channel], normalized)
            self._frames += 1
            self.total_frames += 1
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
            "points": self.points,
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


def _read_sample(pcm, offset, bitdepth):
    if bitdepth == 8:
        return (pcm[offset] - 128) << 8
    if bitdepth == 16:
        return struct.unpack_from("<h", pcm, offset)[0]
    if bitdepth == 24:
        value = pcm[offset] | (pcm[offset + 1] << 8) | (pcm[offset + 2] << 16)
        return value - 0x1000000 if value & 0x800000 else value
    return struct.unpack_from("<i", pcm, offset)[0]
