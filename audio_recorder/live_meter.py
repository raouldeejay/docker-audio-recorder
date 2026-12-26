"""Live level and loudness meters, measured by FFmpeg on a copy of the capture."""

import io
import json
import math
import os
import select
import subprocess
import threading
import time
from collections import deque

from audio_recorder.recording import get_audio_formats

BLOCKS_PER_SECOND = 20
RMS_BLOCKS = 6  # 300 ms, the integration time of a VU meter
HISTORY_STEP = 0.5  # seconds between radar points
HISTORY_VALUES = 7200  # after an hour, neighbours merge so the whole session fits
QUEUE_CHUNKS = 200  # about 5 s; after that the meters drop audio
IDLE_SECONDS = 30  # keep measuring this long after the last page closes
FLOOR = -120.0
SCOPE_POINTS_PER_SECOND = 2000
SCOPE_POINTS = 100  # one block
SCOPE_SCALE = 4000  # full scale; whole numbers keep the snapshots small
STALL_SECONDS = 5  # FFmpeg is restarted when it takes no audio for this long
SILENT = -70.0  # LUFS; EBU R128 ignores anything below this


def _number(text):
    value = float(text)
    return max(FLOOR, value) if value == value else FLOOR


def _to_db(value, factor):
    return max(FLOOR, factor * math.log10(value)) if value > 0 else FLOOR


def _loudness(value):
    return round(value, 1) if value > SILENT else None


def _loudest(*values):
    return max((value for value in values if value is not None), default=None)


def _correlation(left, right, middle):
    """Correlation from the power of both channels and of their average."""
    if min(left, right) <= 1e-7:  # -70 dB: noise would decide the outcome
        return None
    value = (4 * middle - left - right) / (2 * math.sqrt(left * right))
    return round(max(-1.0, min(1.0, value)), 2)


def scope_points(chunk, rate, depth, channels):
    """Return a few evenly spaced (left, right) samples from whole frames."""
    width = depth // 8
    frame = width * channels
    # An odd step, or a test tone of 1 kHz would be sampled at two phases only.
    step = ((rate // SCOPE_POINTS_PER_SECOND - 1) | 1) * frame

    def sample(at):
        if depth == 8:
            return round((chunk[at] - 128) / 128 * SCOPE_SCALE)
        value = int.from_bytes(chunk[at + width - 2:at + width], "little", signed=True)
        return round(value / 32768 * SCOPE_SCALE)

    return [(sample(at), sample(at + width)) for at in range(0, len(chunk), step)]


class LiveMeter:
    """Feed whole PCM frames with push(); read JSON snapshots from watch().

    source() returns (id, rate, depth, channels) of the running capture, or None
    when there is nothing to measure. A changed value starts a new session.
    """

    def __init__(self, source, log=print):
        self._source = source
        self._log = log
        self._queue = deque(maxlen=QUEUE_CHUNKS)
        self._running = False
        self._restart = threading.Event()
        self._changed = threading.Condition()
        self._version = 0
        self._viewers = 0
        self._last_viewed = -math.inf
        self._thread = None
        self._scope = deque(maxlen=SCOPE_POINTS)
        self._clear(0)

    def _clear(self, session):
        self._history = []
        self._points_per_value = 1
        self._state = {
            "session": session, "points": 0, "live": False,
            "peak": [FLOOR, FLOOR], "rms": [FLOOR, FLOOR], "clipped": [False, False],
            "incomplete": False,  # some audio since the reset was not measured
            "momentary": None, "short_term": None, "integrated": None,
            "range": 0.0, "loudness_max": None, "true_peak": FLOOR,
            "correlation": None, "scope": [],  # scope: left, right, left, right, ...
        }

    # -- called by the app -------------------------------------------------

    def start(self):
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def push(self, chunk):
        """Take a chunk from the audio router. Never blocks; drops when behind."""
        if self._running:
            if len(self._queue) == QUEUE_CHUNKS:
                self._state["incomplete"] = True
            self._queue.append(chunk)

    def reset(self):
        """Start the integrated figures and the history again."""
        self._queue.clear()
        self._restart.set()

    def watched(self):
        return self._viewers > 0 or time.monotonic() - self._last_viewed < IDLE_SECONDS

    def history(self):
        with self._changed:
            return {
                "session": self._state["session"], "step": HISTORY_STEP,
                "points": self._state["points"], "points_per_value": self._points_per_value,
                "values": list(self._history),
            }

    def _add_point(self, value):
        """Append a radar point; static/js/meters.js keeps its copy the same way."""
        points = self._state["points"]
        if points % self._points_per_value:
            self._history[-1] = _loudest(self._history[-1], value)
        else:
            self._history.append(value)
        if len(self._history) > HISTORY_VALUES:
            self._history = [
                _loudest(*self._history[i:i + 2]) for i in range(0, len(self._history), 2)
            ]
            self._points_per_value *= 2
        self._state["points"] = points + 1
        self._state["loudness_max"] = _loudest(self._state["loudness_max"], value)

    def watch(self):
        """Yield a JSON snapshot for every new block, or once a second without one."""
        seen = -1
        with self._changed:
            self._viewers += 1
        try:
            while True:
                with self._changed:
                    self._changed.wait_for(lambda: self._version != seen, timeout=1)
                    seen = self._version
                    snapshot = json.dumps(self._state, separators=(",", ":"))
                yield snapshot
        finally:
            with self._changed:
                self._viewers -= 1
                self._last_viewed = time.monotonic()

    # -- meter thread ------------------------------------------------------

    def _run(self):
        previous = None
        failed = False
        while True:
            source = self._source()
            if source is None:
                self._running = False
                self._queue.clear()
                previous = None
                time.sleep(0.1)
                continue
            if source != previous:
                self._queue.clear()  # may hold PCM in the previous format
                self._running = True
                previous = source
                failed = False
            if self._restart.is_set():
                self._restart.clear()
                failed = False
            try:
                self._measure(source, incomplete=failed)
            except Exception as e:
                if not failed:  # once, so it cannot flood the log
                    self._log(f"Live meter error (recording unaffected): {e}")
                failed = True
                time.sleep(1)

    def _measure(self, source, incomplete):
        _, rate, depth, channels = source
        # Low priority: the meters must never compete with capture.
        proc = subprocess.Popen(
            ["nice", "-n", "10", *meter_command(rate, depth, channels)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        )
        with self._changed:
            self._clear(int(time.time() * 1000))
            self._state.update(live=True, incomplete=incomplete)
        self._scope.clear()
        output = io.BufferedReader(proc.stdout)
        reader = threading.Thread(
            target=self._read, args=(output, min(channels, 2)), daemon=True
        )
        reader.start()
        # Without blocking, a stalled FFmpeg cannot hold up a reset or a restart.
        os.set_blocking(proc.stdin.fileno(), False)
        view = memoryview(b"")
        accepted = time.monotonic()
        try:
            while not self._restart.is_set() and self._source() == source:
                if proc.poll() is not None:
                    raise RuntimeError(f"FFmpeg stopped with code {proc.returncode}")
                if not view:
                    try:
                        view = memoryview(self._queue.popleft())
                    except IndexError:
                        accepted = time.monotonic()
                        time.sleep(0.01)
                        continue
                    if channels > 1 and self._viewers:
                        self._scope.extend(scope_points(view, rate, depth, channels))
                written = proc.stdin.write(view)
                if written:
                    view = view[written:]
                    accepted = time.monotonic()
                elif time.monotonic() - accepted > STALL_SECONDS:
                    raise RuntimeError("FFmpeg stopped taking audio")
                else:
                    select.select([], [proc.stdin], [], 0.1)
        finally:
            proc.kill()
            proc.wait()
            reader.join()
            proc.stdin.close()
            output.close()
            with self._changed:
                self._state.update(
                    live=False, peak=[FLOOR, FLOOR], rms=[FLOOR, FLOOR], correlation=None, scope=[],
                )
                self._version += 1
                self._changed.notify_all()

    def _read(self, lines, channels):
        blocks = deque(maxlen=RMS_BLOCKS)
        peak, power, loudness = [], [], {}
        frames = 0
        for line in lines:
            name, separator, value = line.decode("ascii", "replace").strip().partition("=")
            if not separator:
                continue
            if name.endswith(".Peak_level"):
                peak.append(round(_number(value), 1))
            elif name.endswith(".RMS_level"):
                power.append(10 ** (_number(value) / 10))
                # Stereo comes with a third channel: the average of both.
                if len(power) < (3 if channels > 1 else 1):
                    continue
                blocks.append(power)
                means = [sum(channel) / len(blocks) for channel in zip(*blocks)]
                rms = [round(_to_db(mean, 10), 1) for mean in means]
                scope = [value for point in list(self._scope) for value in point]
                with self._changed:
                    for channel, level in enumerate((peak * 2)[:2]):
                        if level > -0.05:
                            self._state["clipped"][channel] = True
                    # A mono input drives both meters.
                    self._state.update(
                        peak=(peak * 2)[:2], rms=(rms * 2)[:2], scope=scope,
                        correlation=_correlation(*means) if channels > 1 else None,
                    )
                    self._version += 1
                    self._changed.notify_all()
                peak, power = [], []
            elif name.startswith("lavfi.r128."):
                loudness[name.removeprefix("lavfi.r128.")] = _number(value)
                if name != "lavfi.r128.true_peak":  # the last line of each frame
                    continue
                frames += 1
                with self._changed:
                    self._state.update(
                        momentary=_loudness(loudness["M"]),
                        short_term=_loudness(loudness["S"]),
                        integrated=_loudness(loudness["I"]),
                        range=round(loudness["LRA"], 1),
                        true_peak=round(_to_db(loudness["true_peak"], 20), 1),
                    )
                    if frames % round(HISTORY_STEP * 10) == 0:
                        self._add_point(self._state["short_term"])


def meter_command(rate, depth, channels):
    """Print peak and RMS every 50 ms, and EBU R128 figures every 100 ms."""
    _, pcm_format = get_audio_formats(depth)
    output = "ametadata=mode=print:file='pipe\\:1':direct=1"
    filters = [
        f"asetnsamples=n={rate // BLOCKS_PER_SECOND}:p=0",
        "astats=metadata=1:reset=1:measure_perchannel=Peak_level+RMS_level:measure_overall=none",
        output,
        "ametadata=mode=delete",
        "ebur128=peak=true:metadata=1:framelog=quiet",
        output,
    ]
    if channels > 1:
        filters.insert(1, "pan=3c|c0=c0|c1=c1|c2=0.5*c0+0.5*c1")
        filters.insert(-2, "pan=stereo|c0=c0|c1=c1")
    return [
        "ffmpeg", "-hide_banner", "-nostats", "-v", "error",
        "-probesize", "32", "-analyzeduration", "0", "-fflags", "nobuffer",
        "-f", pcm_format, "-ar", str(rate), "-ac", str(channels), "-i", "pipe:0",
        "-af", ",".join(filters), "-f", "null", "/dev/null",
    ]
