"""Mark track starts while recording, on a copy of the capture."""

import io
import os
import select
import subprocess
import threading
import time

from audio_recorder.gaps import SILENCE, LiveGaps, level_command
from audio_recorder.recording import get_audio_formats

STALL_SECONDS = 5


class AutoMarker(threading.Thread):
    """Measure a recording while it is made and report track starts to mark().

    close() is called when it ends. read() returns (seconds in the recording, PCM), or None when nothing is
    waiting. active() tells whether the recording still runs. A failure only
    ends the automatic markers, never the recording.
    """

    def __init__(self, rate, depth, channels, read, active, mark, close, log=print):
        super().__init__(daemon=True)
        self._format = rate, depth, channels
        self._read, self._active, self._mark = read, active, mark
        self._close, self._log = close, log
        self._stop_requested = threading.Event()
        self.problem = None

    def stop(self):
        self._stop_requested.set()

    def run(self):
        try:
            self._follow()
        except Exception as e:
            self.problem = "Automatic markers stopped; the recording continues"
            self._log(f"{self.problem}: {e}")
        finally:
            self._close()

    def _running(self):
        return self._active() and not self._stop_requested.is_set()

    def _next_chunk(self):
        while self._running():
            chunk = self._read()
            if chunk is not None:
                return chunk
            time.sleep(0.05)
        return None

    def _follow(self):
        first = self._next_chunk()
        if first is None:
            return
        rate, depth, channels = self._format
        _, pcm_format = get_audio_formats(depth)
        offset, pcm = first
        frame_bytes = channels * depth // 8
        expected = offset
        # Low priority: this must never compete with capture.
        proc = subprocess.Popen(
            ["nice", "-n", "10", *level_command(
                ["-probesize", "32", "-analyzeduration", "0", "-fflags", "nobuffer",
                 "-f", pcm_format, "-ar", str(rate), "-ac", str(channels), "-i", "pipe:0"],
                live=True,
            )],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
        output = io.BufferedReader(proc.stdout)
        reader = threading.Thread(target=self._levels, args=(output, offset), daemon=True)
        reader.start()
        os.set_blocking(proc.stdin.fileno(), False)
        try:
            while pcm:
                view = memoryview(pcm)
                accepted = time.monotonic()
                while view and self._running():
                    written = proc.stdin.write(view)
                    if written:
                        view = view[written:]
                        accepted = time.monotonic()
                    elif time.monotonic() - accepted > STALL_SECONDS:
                        raise RuntimeError("FFmpeg stopped taking audio")
                    else:
                        select.select([], [proc.stdin], [], 0.1)
                expected += len(pcm) / frame_bytes / rate
                following = self._next_chunk()
                if following is None:
                    break
                position, pcm = following
                if abs(position - expected) > 0.01:
                    raise RuntimeError("audio was missed, so positions are unknown")
        finally:
            proc.kill()
            proc.wait()
            reader.join()
            proc.stdin.close()
            output.close()

    def _levels(self, lines, offset):
        gaps = LiveGaps(from_start=offset < 1)
        try:
            for line in lines:
                name, separator, value = line.decode("ascii", "replace").strip().partition("=")
                if not separator or not name.startswith("lavfi."):
                    continue
                level = float(value)
                # NaN and minus infinity both fail this comparison.
                for start in gaps.add(level if level > SILENCE else SILENCE):
                    self._mark(offset + start)
        except Exception as e:
            self.problem = "Automatic markers stopped; the recording continues"
            self._log(f"{self.problem}: {e}")
            self.stop()
