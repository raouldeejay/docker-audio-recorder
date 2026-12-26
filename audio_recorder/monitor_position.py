"""Which captured audio someone hears through a delayed browser monitor."""

from bisect import bisect_right
from collections import deque

MAX_SEGMENTS = 1000


class StreamPosition:
    """Map the audio sent to one monitor back to its place in the capture.

    lead is audio at the start of the stream that was never captured, such as
    encoder delay. Dropped chunks make the mapping jump, so it is kept in parts.
    """

    def __init__(self, rate, lead=0):
        self.rate = rate
        self._sent = lead
        self._segments = deque(maxlen=MAX_SEGMENTS)  # (frames sent, frames captured)

    def add(self, captured, frames):
        """Note that the next frames of the stream start at a captured frame."""
        expected = None
        if self._segments:
            sent_start, captured_start = self._segments[-1]
            expected = captured_start + self._sent - sent_start
        if captured != expected:
            self._segments.append((self._sent, captured))
        self._sent += frames

    def captured_at(self, seconds):
        """Return the captured frame at a time in the stream, or None if not sent."""
        frame = seconds * self.rate
        segments = list(self._segments)
        index = bisect_right(segments, frame, key=lambda segment: segment[0]) - 1
        # A little beyond the last chunk is normal: it is noted before it is sent.
        if index < 0 or frame > self._sent + self.rate:
            return None
        sent_start, captured_start = segments[index]
        return captured_start + frame - sent_start
