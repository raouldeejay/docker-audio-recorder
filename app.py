import os
import subprocess
import signal
import datetime
import threading
import time
import math
import json
import fcntl
import hashlib
import queue as queue_module
import shutil
import tempfile
from collections import deque
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from pathlib import Path, PurePosixPath

from flask import Flask, render_template, request, jsonify, Response, send_file
from audio_recorder.recording import (
    AiffRecorder,
    convert_aiff_to_wav,
    FlacRecorder,
    Mp3Recorder,
    WavRecorder,
    clean_recording_filename,
    FILENAME_TEMPLATES,
    get_audio_formats,
    normalize_file_format as _normalize_file_format,
    render_recording_filename_template,
    resolve_recording_path,
    wav_header as _wav_header,
)
from audio_recorder.hardware import (
    find_input_selector,
    parse_capture_cards,
    parse_input_source,
    read_capture_hwcaps,
)
from audio_recorder.auto_markers import AutoMarker
from audio_recorder.discogs import DiscogsClient, DiscogsError
from audio_recorder.clicks import (
    MAX_CLICKS,
    SENSITIVITY,
    detect_all_clicks,
    find_heard_click,
    overlaps,
)
from audio_recorder.gain import find_clipping, write_gain_copy
from audio_recorder.gaps import confirm_start, find_gaps, measure_levels, suggest_tracks
from audio_recorder.live_meter import LiveMeter
from audio_recorder.loudness import measure_loudness
from audio_recorder.markers import format_labels, next_track, normalize_markers, parse_labels
from audio_recorder.monitor_position import StreamPosition
from audio_recorder.repair import repair_copy, write_preview
from audio_recorder.rip import (
    PRESETS_FILENAME,
    capture_details,
    delete_preset,
    normalize_rip,
    read_presets,
    save_preset,
)
from audio_recorder.splitting import (
    export_command,
    plan_sections,
    plan_tracks,
    probe_audio,
)
from audio_recorder.tags import ffmpeg_tag_args, file_tags
from audio_recorder.waveform import PeakAccumulator, decode_peaks, downsample_points

app = Flask(__name__)

# Global capture / recorder state
arecord_process = None
wav_recorder = None  # bit-perfect WavRecorder (not FFmpeg — avoids requantization)
# Disk writes run on a side thread so monitor/network never stalls arecord reads.
record_write_queue = None
recording_error = None
recording_stop_lock = threading.Lock()
record_writer_thread = None
record_writer_stop = threading.Event()
# Serializes capture (re)starts against recording start so a monitor request can
# never restart arecord underneath a recording.
engine_lock = threading.RLock()
playback_cache_lock = threading.Lock()
recording_conversion_lock = threading.Lock()
waveform_generation_lock = threading.Lock()
clicks_lock = threading.Lock()
# Temporary A/B: record with standalone `arecord -t wav` (no monitor pipe/fan-out).
RECORD_ONLY_MODE = False
direct_record_process = None
direct_record_path = None

RECORDINGS_ROOT = os.environ.get("RECORDINGS_ROOT", "/app/recordings/")
PLAYBACK_CACHE_ROOT = Path(
    os.environ.get(
        "PLAYBACK_CACHE_ROOT",
        os.path.join(tempfile.gettempdir(), "docker-audio-recorder-playback"),
    )
)
PLAYBACK_CACHE_MAX_BYTES = int(
    os.environ.get("PLAYBACK_CACHE_MAX_BYTES", 512 * 1024 * 1024)
)
DISCOGS_API_URL = os.environ.get("DISCOGS_API_URL", "https://api.discogs.com")
DISCOGS_ANONYMOUS_MAX_REQUESTS = 20
DISCOGS_ANONYMOUS_WINDOW_S = 60
DISCOGS_CACHE_TTL_S = 300

# Ensure directories are initialized immediately on boot
Path(RECORDINGS_ROOT).mkdir(parents=True, exist_ok=True)

cards = []
selected_card = None
selected_device = None
selected_name = None
card = None
device = None
name = None
bitdepth = None
samplerate = None
input_source = None
selector_numid = None
channels = None

hwcaps = {
    "card": None,
    "device": None,
    "name": None,
    "bitdepths": None,
    "samplerates": None,
    "channels": None,
}

HOST_MACHINE_NAME_PATH = Path("/mnt/host_hostname")


def get_host_machine_name():
    """Return the Docker host name, never the container's generated host name."""
    configured_name = os.environ.get("HOST_MACHINE_NAME", "").strip()
    if configured_name:
        return configured_name
    try:
        host_name = HOST_MACHINE_NAME_PATH.read_text().strip()
    except OSError:
        return None
    return host_name or None


def _discogs_client():
    """Create a request-scoped client so configuration can be rotated in place."""
    return DiscogsClient(os.environ.get("DISCOGS_TOKEN"), DISCOGS_API_URL)


discogs_rate_lock = threading.Lock()
discogs_anonymous_requests = deque()
discogs_cache_lock = threading.Lock()
discogs_cache = {}
discogs_collection_lock = threading.Lock()
DISCOGS_SEARCH_RESULTS = 25
DISCOGS_INVENTORY_TTL_S = 6 * 3600
DISCOGS_INVENTORY_RETRY_S = 600
discogs_inventory_lock = threading.Lock()
discogs_inventory = {"releases": None, "loading": False, "next_load": 0.0}


def _discogs_token_configured():
    return bool(os.environ.get("DISCOGS_TOKEN", "").strip())


def _reserve_discogs_anonymous_request():
    """Reserve one conservative anonymous Discogs request from the rolling budget."""
    now = time.monotonic()
    with discogs_rate_lock:
        while (
            discogs_anonymous_requests
            and now - discogs_anonymous_requests[0] >= DISCOGS_ANONYMOUS_WINDOW_S
        ):
            discogs_anonymous_requests.popleft()
        if len(discogs_anonymous_requests) >= DISCOGS_ANONYMOUS_MAX_REQUESTS:
            return False
        discogs_anonymous_requests.append(now)
        return True


def _discogs_cache_get(key):
    now = time.monotonic()
    with discogs_cache_lock:
        cached = discogs_cache.get(key)
        if cached is None:
            return None
        expires_at, value = cached
        if expires_at <= now:
            del discogs_cache[key]
            return None
        return value


def _discogs_cache_put(key, value):
    with discogs_cache_lock:
        if len(discogs_cache) >= 100:
            expired = [
                cache_key
                for cache_key, (expires_at, _) in discogs_cache.items()
                if expires_at <= time.monotonic()
            ]
            for cache_key in expired:
                del discogs_cache[cache_key]
        if len(discogs_cache) >= 100:
            del discogs_cache[next(iter(discogs_cache))]
        discogs_cache[key] = (time.monotonic() + DISCOGS_CACHE_TTL_S, value)


def _discogs_lookup(cache_key, lookup):
    """Use cached Discogs results before spending the anonymous request budget."""
    cached = _discogs_cache_get(cache_key)
    if cached is not None:
        return cached
    if not _discogs_token_configured() and not _reserve_discogs_anonymous_request():
        raise DiscogsError(
            "Anonymous Discogs lookup limit reached; try again shortly or configure DISCOGS_TOKEN",
            429,
        )
    value = lookup()
    _discogs_cache_put(cache_key, value)
    return value


# Per-client monitor queues. A shared queue made multi-device listening warble
# (each consumer stole alternating PCM chunks).
monitor_listeners_lock = threading.Lock()
monitor_listeners = []  # list[deque]
# Raw bytes from arecord — dedicated reader thread; fan-out must not back-pressure ALSA.
# Unbounded: dropping here would glitch recordings; memory only grows if distributor stalls.
capture_byte_queue = queue_module.Queue()
audio_reader_thread = None
audio_router_thread = None
arecord_stderr_thread = None
is_recording = False
recording_started_at = None
recorder_log = []
# ~25 ms chunks: 80 ≈ 2 s. A longer backlog turns a Wi‑Fi stall into seconds of lag.
MONITOR_QUEUE_MAXLEN = 80
# Straight `arecord -t wav file` never blocks on a slow consumer. Pipe+Python can —
# large pipe/ALSA buffer + a drain-only reader avoid overrun warble.
CAPTURE_PIPE_BYTES = 1024 * 1024
CAPTURE_READ_SIZE = 65536
ALSA_BUFFER_TIME_US = 500000
ALSA_PERIOD_TIME_US = 25000

# Low-latency local monitor → PipeWire sink (source rate/bit depth; 24-bit as s32).
PIPEWIRE_SINK = os.environ.get("PIPEWIRE_SINK", "input.web_monitor")
PIPEWIRE_LATENCY = os.environ.get("PIPEWIRE_LATENCY", "20ms")
SINK_QUEUE_MAXLEN = 8  # ~drop rather than add delay if pw-cat falls behind
sink_monitor_enabled = False
sink_pcm_queue = None
sink_monitor_proc = None
sink_feeder_thread = None
sink_monitor_stop = threading.Event()

waveform_lock = threading.Lock()
MAXIMIZED_PEAK = -1.0  # dBTP; leaves room for lossy encoding and converters
live_waveform = None
recording_waveform = None
captured_frames = 0  # counted by the router since the app started
recording_first_frame = None  # captured_frames at the start of the recording
# Enough for the recording view at any width; keeps polling cheap on long sides.
RECORDING_WAVEFORM_MAX_POINTS = 1200
WAVEFORM_DETAIL_POINTS = 1200
WAVEFORM_DETAIL_MAX_SECONDS = 60


def _log(msg):
    """Log to both console and in-memory buffer for debugging."""
    timestamp = datetime.datetime.now().strftime("%H:%M:%S")
    log_msg = f"[{timestamp}] {msg}"
    print(log_msg)
    recorder_log.append(log_msg)
    if len(recorder_log) > 100:
        recorder_log.pop(0)


def _register_monitor_listener(maxlen=MONITOR_QUEUE_MAXLEN):
    """Create a private queue of (captured frame, PCM) for one listener."""
    bucket = deque(maxlen=maxlen)
    with monitor_listeners_lock:
        monitor_listeners.append(bucket)
        n = len(monitor_listeners)
    _log(f"Monitor listener registered ({n} active)")
    return bucket


def _unregister_monitor_listener(bucket):
    with monitor_listeners_lock:
        try:
            monitor_listeners.remove(bucket)
        except ValueError:
            pass
        n = len(monitor_listeners)
    _log(f"Monitor listener removed ({n} active)")


def _flush_monitor_queues():
    with monitor_listeners_lock:
        for bucket in monitor_listeners:
            bucket.clear()
    if sink_pcm_queue is not None:
        sink_pcm_queue.clear()
    while True:
        try:
            capture_byte_queue.get_nowait()
        except queue_module.Empty:
            break


def _pcm_to_pipewire_raw(chunk, depth):
    """Map capture PCM to pw-cat --raw formats (s16 or s32 only)."""
    if not chunk:
        return chunk
    depth = int(depth or 16)
    if depth == 16:
        return chunk
    if depth == 32:
        return chunk
    if depth == 24:
        # S24_3LE → S32_LE with sign-extended high byte (source resolution preserved).
        n = len(chunk) // 3
        out = bytearray(n * 4)
        j = 0
        for i in range(0, n * 3, 3):
            b0, b1, b2 = chunk[i], chunk[i + 1], chunk[i + 2]
            out[j] = b0
            out[j + 1] = b1
            out[j + 2] = b2
            out[j + 3] = 0xFF if (b2 & 0x80) else 0x00
            j += 4
        return bytes(out)
    if depth == 8:
        out = bytearray(len(chunk) * 2)
        for i, b in enumerate(chunk):
            v = (b - 128) << 8
            out[i * 2] = v & 0xFF
            out[i * 2 + 1] = (v >> 8) & 0xFF
        return bytes(out)
    return chunk


def _sink_feeder_loop(proc, q, stop_event, depth):
    """Feed capture PCM into pw-cat stdin; never block the router."""
    while not stop_event.is_set() and proc.poll() is None:
        chunk = None
        if q:
            try:
                chunk = q.popleft()
            except IndexError:
                chunk = None
        if not chunk:
            time.sleep(0.001)
            continue
        try:
            proc.stdin.write(_pcm_to_pipewire_raw(chunk, depth))
        except (BrokenPipeError, ValueError, OSError):
            break
    try:
        if proc.stdin and not proc.stdin.closed:
            proc.stdin.close()
    except Exception:
        pass


def start_sink_monitor(target=None):
    """Play capture PCM to a PipeWire sink at source rate (low latency)."""
    global sink_monitor_enabled, sink_pcm_queue, sink_monitor_proc
    global sink_feeder_thread, sink_monitor_stop, samplerate, bitdepth

    if sink_monitor_enabled and sink_monitor_proc and sink_monitor_proc.poll() is None:
        return {
            "status": "ok",
            "enabled": True,
            "sink": target or PIPEWIRE_SINK,
            "message": "already running",
        }

    stop_sink_monitor()

    rate = int(samplerate or 48000)
    depth = int(bitdepth or 16)
    if not arecord_process or arecord_process.poll() is not None:
        init_continuous_audio_engine(rate, depth)
    if not arecord_process or arecord_process.poll() is not None:
        return {"status": "error", "message": "Audio engine not running"}

    rate = int(samplerate or rate)
    depth = int(bitdepth or depth)
    ch = _active_channel_count()
    sink = (target or PIPEWIRE_SINK or "").strip() or "input.web_monitor"
    pw_fmt = "s16" if depth <= 16 else "s32"

    cmd = [
        "pw-cat",
        "--playback",
        "--raw",
        "--format", pw_fmt,
        "--rate", str(rate),
        "--channels", str(ch),
        "--latency", PIPEWIRE_LATENCY,
        "--target", sink,
        "-",
    ]
    _log(f"PipeWire sink monitor: {' '.join(cmd)}")
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env={**os.environ, "XDG_RUNTIME_DIR": os.environ.get("XDG_RUNTIME_DIR", "/run/user/1000")},
            bufsize=0,
        )
    except FileNotFoundError:
        return {"status": "error", "message": "pw-cat not found (install pipewire-bin)"}
    except Exception as e:
        return {"status": "error", "message": f"Failed to start pw-cat: {e}"}

    time.sleep(0.05)
    if proc.poll() is not None:
        err = b""
        try:
            err = proc.stderr.read() or b""
        except Exception:
            pass
        return {
            "status": "error",
            "message": f"pw-cat exited: {err.decode('utf-8', errors='replace').strip() or proc.returncode}",
        }

    threading.Thread(target=_arecord_stderr_loop, args=(proc,), daemon=True).start()

    sink_pcm_queue = deque(maxlen=SINK_QUEUE_MAXLEN)
    sink_monitor_stop = threading.Event()
    sink_monitor_proc = proc
    sink_feeder_thread = threading.Thread(
        target=_sink_feeder_loop,
        args=(proc, sink_pcm_queue, sink_monitor_stop, depth),
        daemon=True,
    )
    sink_feeder_thread.start()
    sink_monitor_enabled = True
    _log(f"PipeWire sink monitor started → {sink} ({pw_fmt}, {rate}Hz, {ch}ch, latency={PIPEWIRE_LATENCY})")
    return {
        "status": "ok",
        "enabled": True,
        "sink": sink,
        "format": pw_fmt,
        "samplerate": rate,
        "bitdepth": depth,
        "channels": ch,
        "latency": PIPEWIRE_LATENCY,
    }


def stop_sink_monitor():
    """Stop PipeWire sink playback."""
    global sink_monitor_enabled, sink_pcm_queue, sink_monitor_proc, sink_feeder_thread

    sink_monitor_enabled = False
    sink_monitor_stop.set()
    q = sink_pcm_queue
    sink_pcm_queue = None
    if q is not None:
        q.clear()

    proc = sink_monitor_proc
    sink_monitor_proc = None
    if proc and proc.poll() is None:
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1)
            except Exception:
                pass

    thr = sink_feeder_thread
    sink_feeder_thread = None
    if thr is not None:
        thr.join(timeout=2)
    _log("PipeWire sink monitor stopped")
    return {"status": "ok", "enabled": False}


def _record_writer_loop(recorder, q, stop_event):
    """Drain PCM to disk off the arecord thread so I/O cannot overrun capture."""
    while True:
        if stop_event.is_set() and q.empty():
            break
        try:
            chunk = q.get(timeout=0.1)
        except queue_module.Empty:
            continue
        if chunk is None:
            break
        try:
            recorder.write(chunk)
        except Exception as e:
            _recording_failed(recorder, e)
            break


def _recording_failed(recorder, error):
    """Stop a recording that can no longer be written, and keep what was saved."""
    global recording_error
    recording_error = f"Recording stopped: the file could not be written ({error})"
    _log(recording_error)

    def stop():
        with recording_stop_lock:
            if wav_recorder is recorder:
                _stop_recording_unlocked()

    # Stopping waits for the writer thread, which is the one calling this.
    threading.Thread(target=stop, daemon=True).start()


def _arecord_stderr_loop(proc):
    """Surface ALSA overruns — the usual cause of warble vs straight arecord→wav."""
    try:
        for line in iter(proc.stderr.readline, b""):
            text = line.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            low = text.lower()
            if "overrun" in low or "error" in low or "fail" in low:
                _log(f"arecord: {text}")
    except Exception:
        pass


def _capture_reader_loop():
    """Drain arecord stdout as fast as possible — no fan-out, no sleep, no disk."""
    global arecord_process

    while True:
        proc = arecord_process
        if not proc or proc.poll() is not None or not proc.stdout:
            time.sleep(0.05)
            continue
        try:
            chunk = proc.stdout.read(CAPTURE_READ_SIZE)
        except Exception as e:
            _log(f"Capture read error: {e}")
            time.sleep(0.05)
            continue
        if proc is not arecord_process:
            continue
        if not chunk:
            time.sleep(0.05)
            continue
        capture_byte_queue.put((proc, chunk))


def _audio_router_loop():
    """Align frames; recording prioritized, monitors best-effort."""
    global captured_frames, recording_first_frame
    current = None
    leftover = b""  # bytes of a frame that continues in the next read

    while True:
        proc, chunk = capture_byte_queue.get()
        if proc is not arecord_process:
            continue  # read before a restart, so possibly in another format
        # The frame size comes from the process that captured this chunk: the
        # globals can already describe the next format.
        if proc is not current:
            current = proc
            leftover = b""
        fb = proc.frame_bytes

        if leftover:
            chunk = leftover + chunk
            leftover = b""

        if len(chunk) % fb:
            keep = len(chunk) % fb
            leftover = chunk[-keep:]
            chunk = chunk[:-keep]

        if not chunk:
            continue

        recorded = False
        write_queue = record_write_queue
        if is_recording and write_queue is not None:
            try:
                write_queue.put(chunk)
                recorded = True
            except Exception as e:
                _log(f"Recorder queue error: {e}")

        with waveform_lock:
            position = captured_frames
            captured_frames += len(chunk) // fb
            if live_waveform is not None:
                live_waveform.add(chunk)
            # Only what reaches the file, so waveform and timer match the recording.
            if recorded and recording_waveform is not None:
                recording_waveform.add(chunk)
                if recording_first_frame is None:
                    recording_first_frame = position

        # Monitor work is best-effort: nothing here may ever stop the router (and
        # with it the recorder feed).
        try:
            q = sink_pcm_queue
            if sink_monitor_enabled and q is not None:
                q.append(chunk)

            with monitor_listeners_lock:
                listeners = list(monitor_listeners)
            for bucket in listeners:
                bucket.append((position, chunk))

            live_meter.push(chunk)
        except Exception as e:
            _log(f"Monitor fan-out error (recording unaffected): {e}")


def _meter_source():
    """Return the capture to measure, or None while nobody needs the meters."""
    proc = arecord_process
    if proc is None or proc.poll() is not None:
        return None
    if not (is_recording or live_meter.watched()):
        return None
    return proc.pid, samplerate, bitdepth, channels


live_meter = LiveMeter(_meter_source, _log)


# ------------------------------------------------------------
# ALSA CARD DETECTION
# ------------------------------------------------------------

def list_capture_cards():
    """Returns a list of dicts: [{"card": 1, "device": 0, "name": "U24XL"}, ...]."""
    global cards

    if not cards:
        try:
            output = subprocess.check_output(["arecord", "-l"], text=True)
        except subprocess.CalledProcessError as e:
            _log(f"Failed to list cards: {e}")
            return []

        cards = parse_capture_cards(output)

    return cards


def detect_capture_card():
    global selected_card, selected_device, selected_name
    if selected_card is None:
        discovered_cards = list_capture_cards()
        if not discovered_cards:
            _log("No capture cards detected")
            return None, None, None
        c = discovered_cards[0]
        selected_card = c["card"]
        selected_device = c["device"]
        selected_name = c["name"]
        _log(f"Auto-selected card: {selected_name} (card {selected_card}, device {selected_device})")
        set_card()

    return selected_card, selected_device, selected_name


# ------------------------------------------------------------
# HW PARAMS (CHANNELS / FORMAT / RATE)
# ------------------------------------------------------------
def get_hwcaps_non_exclusive(card_index, device_index):
    global hwcaps, channels

    hwcaps.update(read_capture_hwcaps(card_index))
    channels = hwcaps["channels"]

    return hwcaps


def detect_input_selector(card):
    """Returns numid of an ENUMERATED control with items ['Line', 'IEC958 In'] or None if not present."""
    try:
        output = subprocess.check_output(["amixer", "-c", str(card), "contents"], text=True)
    except subprocess.CalledProcessError:
        return None

    return find_input_selector(output)


def get_input_source(card, numid):
    """Read PCM Capture Source from amixer. Item #0=Line, Item #1=IEC958 In."""
    try:
        output = subprocess.check_output(
            ["amixer", "-c", str(card), "cget", f"numid={numid}"], text=True
        )
    except subprocess.CalledProcessError:
        return "Line"

    return parse_input_source(output)


def set_input_source(card, numid, source):
    global input_source
    value = 0 if source == "Line" else 1
    try:
        subprocess.check_call(
            ["amixer", "-c", str(card), "cset", f"numid={numid}", str(value)]
        )
        input_source = get_input_source(card, numid)
        _log(f"Set input source to {input_source} (requested {source})")
    except subprocess.CalledProcessError as e:
        _log(f"Failed to set input source: {e}")
        raise


def _active_channel_count():
    return int(hwcaps.get("channels") or channels or 2)


def _recording_active():
    if RECORD_ONLY_MODE:
        return bool(
            is_recording
            and direct_record_process is not None
            and direct_record_process.poll() is None
        )
    return bool(is_recording and wav_recorder is not None)


def _recording_elapsed():
    """Seconds of audio captured into the active recording."""
    if not _recording_active():
        return None
    with waveform_lock:
        if recording_waveform is not None:
            return recording_waveform.total_frames / recording_waveform.sample_rate
    # RECORD_ONLY_MODE bypasses the router, so only wall time is available.
    return max(0.0, time.time() - recording_started_at) if recording_started_at else None


RECORDING_MEDIA_TYPES = {
    ".aif": "audio/aiff",
    ".aiff": "audio/aiff",
    ".wav": "audio/wav",
    ".flac": "audio/flac",
    ".mp3": "audio/mpeg",
}
CONVERSION_FORMATS = {
    "flac": ("-c:a", "flac"),
    "mp3": ("-c:a", "libmp3lame", "-b:a", "320k"),
}
RECORDING_METADATA_FIELDS = (
    "title",
    "artist",
    "album",
    "year",
    "release_title",
    "release_type",
    "catalog_number",
    "release_year",
    "disc_number",
    "disc_total",
    "track_position",
    "track_total",
    "track_artist",
    "discogs_release_id",
    "discogs_track_id",
    "discogs_side",
)
RECORDING_METADATA_SHORT_FIELDS = {
    "disc_number",
    "disc_total",
    "track_position",
    "track_total",
    "discogs_side",
}
DISCOGS_CONTEXT_TRACK_FIELDS = (
    "position",
    "title",
    "artist",
    "duration",
    "side",
    "medium",
)


def _recordings_root_path():
    """Return the resolved recordings root, creating it when necessary."""
    root = Path(RECORDINGS_ROOT).resolve()
    root.mkdir(parents=True, exist_ok=True)
    return root


def _recording_library_path(relative_path):
    """Resolve an existing recording path without allowing filesystem escape."""
    if not isinstance(relative_path, str) or not relative_path:
        raise ValueError("Recording path is required")
    if "\\" in relative_path:
        raise ValueError("Recording path must use forward slashes")

    relative = PurePosixPath(relative_path)
    if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
        raise ValueError("Invalid recording path")

    root = _recordings_root_path()
    requested = root.joinpath(*relative.parts)
    if requested.is_symlink():
        raise ValueError("Recording path must not be a symlink")
    candidate = requested.resolve()
    if candidate == root or root not in candidate.parents:
        raise ValueError("Invalid recording path")
    if not candidate.is_file() or candidate.is_symlink():
        raise FileNotFoundError("Recording not found")
    if candidate.suffix.lower() not in RECORDING_MEDIA_TYPES:
        raise ValueError("Unsupported recording format")
    return candidate


def _active_recording_path():
    path = None
    if wav_recorder is not None:
        path = wav_recorder.path
    elif direct_record_path is not None:
        path = direct_record_path
    return Path(path).resolve() if path else None


def _recording_metadata_path(recording):
    return recording.with_name(f"{recording.name}.json")


def _waveform_cache_path(recording):
    return recording.with_name(f"{recording.name}.waveform.json")


def _recording_labels_path(recording):
    return recording.with_name(f"{recording.name}.labels.txt")


def _recording_clicks_path(recording):
    return recording.with_name(f"{recording.name}.clicks.txt")


def _recording_loudness_path(recording):
    return recording.with_name(f"{recording.name}.loudness.json")


SPLIT_TEMPORARY_PREFIX = ".split-"

# Files that must follow a recording when it is renamed, converted, or deleted.
RECORDING_SIDECARS = (
    _recording_metadata_path,
    _waveform_cache_path,
    _recording_labels_path,
    _recording_clicks_path,
    _recording_loudness_path,
)


def _write_text_atomically(path, text):
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    temporary.replace(path)


def _audio_version(recording):
    """Identify file contents, so a converted copy never reuses a measurement."""
    details = recording.stat()
    return [details.st_size, details.st_mtime_ns]


def _save_recording_loudness(recording, measured, version=None):
    version = version or _audio_version(recording)
    _write_text_atomically(
        _recording_loudness_path(recording), json.dumps({**measured, "version": version})
    )


def _read_recording_loudness(recording):
    """Return a saved measurement, or None if there is none for this audio."""
    saved = _recording_loudness_path(recording)
    if not saved.is_file() or saved.is_symlink():
        return None
    try:
        loudness = json.loads(saved.read_text(encoding="utf-8"))
        if loudness.pop("version") != _audio_version(recording):
            return None
    except (ValueError, KeyError, AttributeError):
        return None
    return loudness


def _read_recording_clicks(recording):
    labels = _recording_clicks_path(recording)
    if not labels.is_file() or labels.is_symlink():
        return []
    return parse_labels(labels.read_text(encoding="utf-8"), MAX_CLICKS)


def _save_recording_clicks(recording, clicks):
    """Store clicks as Audacity region labels and return them in time order."""
    clicks = normalize_markers(clicks, MAX_CLICKS)
    if not recording.is_file():
        raise FileNotFoundError("Recording not found")  # renamed during a long scan
    if clicks:
        _write_text_atomically(_recording_clicks_path(recording), format_labels(clicks))
    else:
        _recording_clicks_path(recording).unlink(missing_ok=True)
    return clicks


def _click_label(click, source):
    repeats = f" {click['speed']}rpm" if "speed" in click else ""
    return {
        "start": click["start"],
        "end": click["end"],
        "label": f"{source} {click['score']:.0f}{repeats}",
    }


def _repairable(click):
    """Only repair clicks a person confirmed or that return every turn."""
    return not click["label"].startswith("auto") or click["label"].endswith("rpm")


def _read_recording_markers(recording):
    labels = _recording_labels_path(recording)
    if not labels.is_file() or labels.is_symlink():
        return []
    return parse_labels(labels.read_text(encoding="utf-8"))


def _normalize_recording_metadata(metadata):
    """Validate and normalize optional user-supplied recording metadata."""
    if metadata is None:
        return {}
    if not isinstance(metadata, dict):
        raise ValueError("Metadata must be an object")

    normalized = {}
    for field in RECORDING_METADATA_FIELDS:
        value = metadata.get(field, "")
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise ValueError(f"Metadata {field} must be a string")
        value = value.strip()
        if len(value) > 200:
            raise ValueError(f"Metadata {field} is too long (maximum 200 characters)")
        if field in ("year", "release_year") and value and (len(value) != 4 or not value.isdigit()):
            raise ValueError(f"Metadata {field} must be a four-digit year")
        if field in RECORDING_METADATA_SHORT_FIELDS and len(value) > 32:
            raise ValueError(f"Metadata {field} is too long (maximum 32 characters)")
        if value:
            normalized[field] = value
    return normalized


def _normalize_discogs_context(context):
    """Validate metadata retained for future non-destructive split planning."""
    if context is None:
        return None
    if not isinstance(context, dict):
        raise ValueError("Discogs recording context must be an object")

    mode = context.get("mode")
    if mode not in ("release", "side", "track"):
        raise ValueError("Discogs recording context has an invalid mode")
    release_id = context.get("release_id")
    if not isinstance(release_id, int) or release_id < 1:
        raise ValueError("Discogs recording context has an invalid release ID")
    side = context.get("side", "")
    if not isinstance(side, str) or len(side.strip()) > 32:
        raise ValueError("Discogs recording context has an invalid side")
    tracks = context.get("tracks")
    if not isinstance(tracks, list) or not tracks or len(tracks) > 99:
        raise ValueError("Discogs recording context must include between 1 and 99 tracks")
    if mode == "track" and len(tracks) != 1:
        raise ValueError("A track recording context must include exactly one track")

    normalized_tracks = []
    for track in tracks:
        if not isinstance(track, dict):
            raise ValueError("Discogs recording context has an invalid track")
        normalized_track = {}
        for field in DISCOGS_CONTEXT_TRACK_FIELDS:
            value = track.get(field, "")
            if value is None:
                value = ""
            if not isinstance(value, str) or len(value.strip()) > 200:
                raise ValueError(f"Discogs recording context has an invalid {field}")
            normalized_track[field] = value.strip()
        duration_seconds = track.get("duration_seconds")
        if duration_seconds is not None and (
            not isinstance(duration_seconds, int) or duration_seconds < 0
        ):
            raise ValueError("Discogs recording context has an invalid track duration")
        normalized_track["duration_seconds"] = duration_seconds
        normalized_tracks.append(normalized_track)

    return {
        "release_id": release_id,
        "mode": mode,
        "side": side.strip(),
        "tracks": normalized_tracks,
    }


def _template_metadata(metadata):
    """Provide release/track naming aliases while accepting legacy sidecars."""
    values = dict(metadata)
    values.setdefault("release_title", values.get("album", ""))
    values.setdefault("release_year", values.get("year", ""))
    values.setdefault("track_artist", values.get("artist", ""))
    return values


def _recording_filename_from_request(payload, metadata, file_format):
    """Return a validated recording path for manual or metadata-template naming."""
    requested_filename = payload.get("filename", "")
    if requested_filename is None:
        requested_filename = ""
    if not isinstance(requested_filename, str):
        raise ValueError("Filename must be a string")

    template_id = payload.get("filename_template", "manual")
    if not isinstance(template_id, str):
        raise ValueError("Filename template must be a string")
    if template_id == "manual":
        source = requested_filename
    elif template_id == "timestamp":
        source = ""
    elif template_id == "release":
        source = render_recording_filename_template(
            FILENAME_TEMPLATES["release"], _template_metadata(metadata)
        )
    elif template_id == "release_track":
        source = render_recording_filename_template(
            FILENAME_TEMPLATES["release_track"], _template_metadata(metadata)
        )
    elif template_id == "release_side":
        source = render_recording_filename_template(
            FILENAME_TEMPLATES["release_side"], _template_metadata(metadata)
        )
    elif template_id == "custom":
        custom_template = payload.get("filename_template_value", "")
        source = render_recording_filename_template(
            custom_template, _template_metadata(metadata)
        )
    else:
        raise ValueError("Unsupported filename template")

    filename, file_format = clean_recording_filename(source, file_format)
    return resolve_recording_path(filename, RECORDINGS_ROOT), file_format


def _read_recording_metadata(recording):
    sidecar = _recording_metadata_path(recording)
    if not sidecar.is_file() or sidecar.is_symlink():
        return {}
    try:
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        metadata = _normalize_recording_metadata(payload)
        if "discogs" in payload:
            discogs_context = _normalize_discogs_context(payload["discogs"])
            if discogs_context is not None:
                metadata["discogs"] = discogs_context
        rip = {**normalize_rip(payload.get("rip")), **capture_details(payload.get("rip"))}
        if rip:
            metadata["rip"] = rip
        return metadata
    except (OSError, ValueError, json.JSONDecodeError) as e:
        _log(f"Ignoring invalid metadata sidecar {sidecar}: {e}")
        return {}


def _read_recording_history(recording):
    """Return the processing steps that led to this file, oldest first."""
    sidecar = _recording_metadata_path(recording)
    if not sidecar.is_file() or sidecar.is_symlink():
        return []
    try:
        history = json.loads(sidecar.read_text(encoding="utf-8")).get("history", [])
    except (OSError, ValueError, AttributeError):
        return []
    if not isinstance(history, list):
        return []
    return [step for step in history if isinstance(step, dict)]


def _recording_tags(recording, step=None):
    """Return tags for a new file made from this recording by an optional step."""
    history = _read_recording_history(recording)
    if step:
        history = [*history, {**step, "source": recording.name}]
    return file_tags(_read_recording_metadata(recording), history)


def _write_recording_metadata(recording, metadata, discogs_context=None, history=None):
    sidecar = _recording_metadata_path(recording)
    metadata = dict(metadata)
    if discogs_context is not None:
        metadata["discogs"] = discogs_context
    if history:
        metadata["history"] = history
    if not metadata:
        return
    temporary = sidecar.with_name(f".{sidecar.name}.tmp")
    temporary.write_text(
        json.dumps(metadata, ensure_ascii=False, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    temporary.replace(sidecar)


def _renamed_recording_path(recording, filename):
    """Build a safe same-directory target path while retaining the media type."""
    if not isinstance(filename, str) or not filename.strip():
        raise ValueError("Filename is required")
    if "/" in filename or "\\" in filename:
        raise ValueError("Filename must not contain a path")

    requested = filename.strip()
    requested_suffix = Path(requested).suffix.lower()
    if requested_suffix and requested_suffix != recording.suffix.lower():
        raise ValueError(f"Filename extension must remain {recording.suffix.lower()}")
    if requested_suffix:
        requested = Path(requested).stem

    safe_filename, _ = clean_recording_filename(requested, "wav")
    safe_stem = Path(safe_filename).stem
    target_name = f"{safe_stem}{recording.suffix}"
    if len(target_name) > 255:
        raise ValueError("Filename is too long (maximum 255 characters)")
    target = recording.with_name(target_name)
    if target != recording and target.exists():
        raise FileExistsError("A recording with that filename already exists")
    return target


def list_recordings():
    """List supported recordings below the configured recordings root."""
    root = _recordings_root_path()
    recordings = []
    for candidate in root.rglob("*"):
        if not candidate.is_file() or candidate.is_symlink():
            continue
        resolved = candidate.resolve()
        if root not in resolved.parents or resolved.suffix.lower() not in RECORDING_MEDIA_TYPES:
            continue
        if resolved.parent.name.startswith(SPLIT_TEMPORARY_PREFIX):
            continue  # track export still in progress
        stat = resolved.stat()
        recordings.append(
            {
                "path": resolved.relative_to(root).as_posix(),
                "size_bytes": stat.st_size,
                "modified_at": datetime.datetime.fromtimestamp(
                    stat.st_mtime, tz=datetime.timezone.utc
                ).isoformat(),
                "media_type": RECORDING_MEDIA_TYPES[resolved.suffix.lower()],
                "metadata": _read_recording_metadata(resolved),
            }
        )
    return sorted(recordings, key=lambda recording: recording["modified_at"], reverse=True)


def _playback_cache_path(recording):
    """Return the cache path for an AIFF recording's browser-safe WAV."""
    stat = recording.stat()
    fingerprint = hashlib.sha256(
        f"{recording}:{stat.st_mtime_ns}:{stat.st_size}".encode("utf-8")
    ).hexdigest()
    return PLAYBACK_CACHE_ROOT / f"{fingerprint}.wav"


def _trim_playback_cache(keep):
    """Keep the AIFF playback cache within its configured size limit."""
    cache_files = sorted(
        (
            path
            for path in PLAYBACK_CACHE_ROOT.glob("*.wav")
            if path.is_file() and not path.is_symlink()
        ),
        key=lambda path: path.stat().st_mtime_ns,
    )
    total = sum(path.stat().st_size for path in cache_files)
    for path in cache_files:
        if total <= PLAYBACK_CACHE_MAX_BYTES:
            break
        if path == keep:
            continue
        size = path.stat().st_size
        path.unlink()
        total -= size


def _remove_browser_playback_cache(recording):
    """Discard an AIFF playback cache entry before its source is changed."""
    if recording.suffix.lower() not in (".aif", ".aiff"):
        return
    try:
        cached = _playback_cache_path(recording)
    except OSError:
        return
    with playback_cache_lock:
        cached.unlink(missing_ok=True)


def _browser_playback_file(recording):
    """Return a browser-safe file for Library playback, caching AIFF as WAV."""
    if recording.suffix.lower() not in (".aif", ".aiff"):
        return recording, RECORDING_MEDIA_TYPES[recording.suffix.lower()]

    cached = _playback_cache_path(recording)
    with playback_cache_lock:
        if not cached.exists():
            convert_aiff_to_wav(recording, cached)
        cached.touch()
        _trim_playback_cache(cached)
    return cached, "audio/wav"


def _conversion_target_path(recording, target_format):
    """Return a collision-free sibling path for a converted recording."""
    if recording.suffix.lower() == f".{target_format}":
        raise ValueError(f"Recording is already {target_format.upper()}")
    candidate = recording.with_suffix(f".{target_format}")
    suffix = 0
    while candidate.exists():
        suffix += 1
        candidate = recording.with_name(
            f"{recording.stem}_{suffix}.{target_format}"
        )
    return candidate


def _ffmpeg_conversion_command(recording, temporary, target_format, tags=None):
    """Build a native FFmpeg command or a Docker-backed local fallback."""
    codec_args = (*CONVERSION_FORMATS[target_format], *ffmpeg_tag_args(tags or {}))
    if shutil.which("ffmpeg"):
        return [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(recording),
            *codec_args,
            "-y",
            str(temporary),
        ]

    if not shutil.which("docker"):
        raise RuntimeError(
            "FFmpeg is unavailable; install it locally or make Docker available"
        )
    root = _recordings_root_path()
    source_relative = recording.relative_to(root).as_posix()
    target_relative = temporary.relative_to(root).as_posix()
    image = os.environ.get("FFMPEG_DOCKER_IMAGE", "docker-audio-recorder")
    return [
        "docker",
        "run",
        "--rm",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "-v",
        f"{root}:/recordings",
        image,
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-i",
        f"/recordings/{source_relative}",
        *codec_args,
        "-y",
        f"/recordings/{target_relative}",
    ]


def _convert_recording(recording, target_format):
    """Convert one completed recording atomically and retain its sidecar."""
    target = _conversion_target_path(recording, target_format)
    temporary = target.with_name(f".{target.stem}.tmp{target.suffix}")
    try:
        command = _ffmpeg_conversion_command(
            recording, temporary, target_format, _recording_tags(recording)
        )
        completed = subprocess.run(
            command,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=3600,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        temporary.unlink(missing_ok=True)
        raise RuntimeError(f"Conversion failed: {e}") from e
    if completed.returncode:
        temporary.unlink(missing_ok=True)
        raise RuntimeError(
            f"Conversion failed: {completed.stderr.strip() or completed.returncode}"
        )
    temporary.replace(target)
    for sidecar_path in RECORDING_SIDECARS:
        source = sidecar_path(recording)
        if source.is_file() and not source.is_symlink():
            shutil.copy2(source, sidecar_path(target))
    return target


def _export_tracks(recording):
    """Write one file per marker into a new folder; the recording is only read."""
    codec, rate, duration = probe_audio(recording)
    metadata = _read_recording_metadata(recording)
    history = _read_recording_history(recording)
    tracks = plan_tracks(
        plan_sections(_read_recording_markers(recording), duration), metadata, history
    )
    if shutil.disk_usage(recording.parent).free < recording.stat().st_size * 1.1:
        raise RuntimeError("Not enough free disk space to export tracks")

    # Build in a hidden folder so a failed export never leaves partial tracks.
    temporary = Path(tempfile.mkdtemp(prefix=SPLIT_TEMPORARY_PREFIX, dir=recording.parent))
    try:
        completed = subprocess.run(
            export_command(recording, temporary, tracks, codec, rate),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=3600,
            check=False,
        )
        if completed.returncode:
            raise RuntimeError(
                f"Track export failed: {completed.stderr.strip() or completed.returncode}"
            )
        for track in tracks:
            _write_recording_metadata(
                temporary / f"{track['stem']}{recording.suffix}",
                {
                    **_normalize_recording_metadata(track["metadata"]),
                    **{k: v for k, v in track["metadata"].items() if k == "rip"},
                },
                _normalize_discogs_context(track["metadata"].get("discogs")),
                history,
            )
        temporary.chmod(0o755)
        folder, suffix = recording.with_name(recording.stem), 0
        while folder.exists():
            suffix += 1
            folder = recording.with_name(f"{recording.stem}_{suffix}")
        temporary.rename(folder)
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"Track export failed: {e}") from e
    finally:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
    return folder, len(tracks)


def _repair_recording(recording):
    """Write a repaired copy next to the recording; the recording is only read."""
    clicks = [click for click in _read_recording_clicks(recording) if _repairable(click)]
    if not clicks:
        raise ValueError("No confirmed or repeating clicks to repair")
    target, temporary = _processed_copy_paths(recording, "repaired")
    try:
        repaired = repair_copy(recording, temporary, clicks, lambda count: _recording_tags(
            recording, {"action": "repair", "clicks": count}
        ))
        if not repaired:
            raise ValueError("None of these clicks stand out enough to repair")
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    # The clicks are gone, so their list no longer applies.
    _finish_processed_copy(recording, target, {"action": "repair", "clicks": repaired})
    return target, repaired


def _processed_copy_paths(recording, label):
    """Return a free name next to the recording, and a hidden one to write first."""
    if shutil.disk_usage(recording.parent).free < recording.stat().st_size * 3:
        raise RuntimeError("Not enough free disk space for a copy")
    target, suffix = recording.with_stem(f"{recording.stem} ({label})"), 1
    while target.exists():
        suffix += 1
        target = recording.with_stem(f"{recording.stem} ({label} {suffix})")
    return target, target.with_name(f".{target.stem}.tmp{target.suffix}")


def _finish_processed_copy(recording, target, step):
    """Keep metadata and markers with a copy, and record how it was made."""
    labels = _recording_labels_path(recording)
    if labels.is_file() and not labels.is_symlink():
        shutil.copy2(labels, _recording_labels_path(target))
    metadata = _read_recording_metadata(recording)
    discogs_context = metadata.pop("discogs", None)
    step = {
        **step,
        "source": recording.name,
        "date": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    _write_recording_metadata(
        target, metadata, discogs_context, [*_read_recording_history(recording), step]
    )


class ClippingNotApproved(Exception):
    """The requested gain clips, and the user has not approved exactly that."""

    def __init__(self, details):
        super().__init__("This loudness clips")
        self.details = details


def _loudness_copy(recording, target_lufs, approved_samples):
    """Write a copy at a target loudness, or as loud as possible without clipping.

    Clipping needs approval of the exact number of samples, so an approval can
    never apply to another target or another version of the recording.
    """
    measured = _read_recording_loudness(recording)
    if measured is None:
        raise ValueError("Measure the loudness first")
    if target_lufs is None:
        gain, label = MAXIMIZED_PEAK - measured["true_peak"], "maximized"
    else:
        gain, label = target_lufs - measured["integrated"], f"{target_lufs:g} LUFS"
    gain = round(gain, 2)
    if abs(gain) < 0.05:
        raise ValueError("The recording already has this loudness")

    clipping = None
    if measured["sample_peak"] + gain > -0.1:  # the saved peak is rounded
        clipping = find_clipping(recording, gain)
    if clipping and (approved_samples is True or approved_samples != clipping["samples"]):
        raise ClippingNotApproved({**clipping, "gain": gain})

    target, temporary = _processed_copy_paths(recording, label)
    clipped = clipping["samples"] if clipping else 0
    step = {"action": "loudness", "gain_db": gain, "clipped_samples": clipped}
    try:
        write_gain_copy(recording, temporary, gain, _recording_tags(recording, step))
        result = measure_loudness(temporary)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)
    _finish_processed_copy(recording, target, {
        **step,
        "target_lufs": target_lufs,
        "before": {key: measured[key] for key in ("integrated", "true_peak")},
        "after": {key: result[key] for key in ("integrated", "true_peak")},
    })
    # A gain moves nothing in time, so the click list still applies.
    clicks = _recording_clicks_path(recording)
    if clicks.is_file() and not clicks.is_symlink():
        shutil.copy2(clicks, _recording_clicks_path(target))
    _save_recording_loudness(target, result)
    return target, gain, clipped, result


def _stop_capture_process_only():
    """Stop shared monitor arecord without touching an in-progress file recorder."""
    global arecord_process
    old = arecord_process
    arecord_process = None
    if old and old.poll() is None:
        try:
            old.terminate()
            old.wait(timeout=2)
        except subprocess.TimeoutExpired:
            old.kill()
            old.wait()
        except Exception as e:
            _log(f"Error stopping stream arecord: {e}")
    _flush_monitor_queues()


def start_recording(filename, file_format="aiff", tags=None):
    """Start PCM file recording from shared arecord (WAV or AIFF)."""
    global wav_recorder, samplerate, channels, is_recording, bitdepth, recording_started_at
    global record_write_queue, record_writer_thread, record_writer_stop, recording_waveform
    global recording_error, recording_first_frame

    file_format = _normalize_file_format(file_format)

    # Direct arecord -t wav only supports WAV; AIFF and FLAC use the shared path.
    if RECORD_ONLY_MODE and file_format == "wav":
        return _start_direct_arecord_wav(filename)

    if not arecord_process or arecord_process.poll() is not None:
        init_continuous_audio_engine(samplerate or 48000, bitdepth or 16)

    if not arecord_process or arecord_process.poll() is not None:
        return {"status": "error", "message": "Audio engine failed to start (no arecord)"}

    filepath = os.path.join(RECORDINGS_ROOT, filename)
    channels = _active_channel_count()

    try:
        if file_format == "aiff":
            wav_recorder = AiffRecorder(filepath, samplerate, channels, bitdepth, tags)
        elif file_format == "flac":
            wav_recorder = FlacRecorder(filepath, samplerate, channels, bitdepth, tags)
        elif file_format == "mp3":
            wav_recorder = Mp3Recorder(filepath, samplerate, channels, bitdepth, tags)
        else:
            wav_recorder = WavRecorder(filepath, samplerate, channels, bitdepth, tags)
    except Exception as e:
        wav_recorder = None
        _log(f"Failed to open recording file: {e}")
        return {"status": "error", "message": f"Failed to open file: {e}", "path": filepath}

    record_writer_stop = threading.Event()
    record_write_queue = queue_module.Queue()
    record_writer_thread = threading.Thread(
        target=_record_writer_loop,
        args=(wav_recorder, record_write_queue, record_writer_stop),
        daemon=True,
    )
    record_writer_thread.start()
    with waveform_lock:
        recording_waveform = PeakAccumulator(samplerate, bitdepth, channels)
        recording_first_frame = None

    recording_error = None
    is_recording = True
    _update_auto_marker()
    live_meter.reset()  # the figures then describe this recording
    recording_started_at = time.time()
    alsa_fmt, _ = get_audio_formats(bitdepth)
    label = file_format.upper()
    _log(
        f"{label} recorder started ({alsa_fmt}, {samplerate}Hz, {channels}ch, {bitdepth}-bit) → {filepath}"
    )
    return {
        "status": "success",
        "message": f"Recording started ({label}, {alsa_fmt}, {samplerate}Hz, {channels}ch, {bitdepth}-bit)",
        "path": filepath,
        "format": file_format,
        "alsa_format": alsa_fmt,
        "samplerate": samplerate,
        "bitdepth": bitdepth,
        "channels": channels,
        "record_only": False,
    }


def _start_direct_arecord_wav(filename):
    """Standalone arecord→WAV (same as CLI). Stops monitor engine for exclusive hw:."""
    global direct_record_process, direct_record_path, is_recording, recording_started_at
    global samplerate, bitdepth, channels

    if card is None or device is None:
        return {"status": "error", "message": "No capture card selected"}

    _log("RECORD_ONLY_MODE: stopping monitors, starting standalone arecord -t wav")
    _stop_capture_process_only()

    filepath = os.path.join(RECORDINGS_ROOT, filename)
    channels = _active_channel_count()
    rate = int(samplerate or 48000)
    depth = int(bitdepth or 16)
    alsa_fmt, _ = get_audio_formats(depth)
    device_string = f"hw:{card},{device}"

    arecord_cmd = [
        "arecord",
        "-D", device_string,
        "-f", alsa_fmt,
        "-r", str(rate),
        "-c", str(channels),
        "--buffer-time", str(ALSA_BUFFER_TIME_US),
        "--period-time", str(ALSA_PERIOD_TIME_US),
        "-t", "wav",
        filepath,
    ]
    _log(f"Direct record command: {' '.join(arecord_cmd)}")
    try:
        direct_record_process = subprocess.Popen(
            arecord_cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    except Exception as e:
        direct_record_process = None
        return {"status": "error", "message": f"Failed to start arecord: {e}"}

    threading.Thread(
        target=_arecord_stderr_loop, args=(direct_record_process,), daemon=True
    ).start()

    direct_record_path = filepath
    is_recording = True
    recording_started_at = time.time()
    time.sleep(0.05)
    if direct_record_process.poll() is not None:
        is_recording = False
        recording_started_at = None
        direct_record_process = None
        return {"status": "error", "message": "arecord exited immediately", "path": filepath}

    _log(
        f"Direct arecord WAV started ({alsa_fmt}, {rate}Hz, {channels}ch, {depth}-bit) → {filepath}"
    )
    return {
        "status": "success",
        "message": "Recording started (direct arecord -t wav, monitors off)",
        "path": filepath,
        "alsa_format": alsa_fmt,
        "samplerate": rate,
        "bitdepth": depth,
        "channels": channels,
        "record_only": True,
    }


def stop_recording():
    with recording_stop_lock:
        return _stop_recording_unlocked()


def _stop_recording_unlocked():
    """Stop WAV recording. RECORD_ONLY_MODE: SIGINT arecord so it finalizes the WAV."""
    global wav_recorder, is_recording, recording_started_at
    global record_write_queue, record_writer_thread, record_writer_stop, recording_waveform

    if RECORD_ONLY_MODE:
        return _stop_direct_arecord_wav()

    if not wav_recorder:
        return {"status": "error", "message": "No active recording found"}

    is_recording = False
    recording_started_at = None
    _log("Stopping recording (finalizing WAV)...")

    rec = wav_recorder
    q = record_write_queue
    thr = record_writer_thread
    stop_ev = record_writer_stop

    # Stop accepting new PCM, then drain the writer queue before closing the file.
    record_write_queue = None
    if stop_ev is not None:
        stop_ev.set()
    if q is not None:
        q.put(None)
    if thr is not None:
        thr.join(timeout=60)

    wav_recorder = None
    record_writer_thread = None
    record_writer_stop = threading.Event()

    try:
        nbytes = rec.close()
        _log(f"Recording saved ({nbytes} bytes PCM) → {rec.path}")
        if rec.tag_error:
            _log(f"The audio is complete, but its tags could not be written: {rec.tag_error}")
        with waveform_lock:
            waveform = recording_waveform
            recording_waveform = None
            if waveform is not None:
                waveform.finish()
                _waveform_cache_path(Path(rec.path)).write_text(
                    json.dumps(waveform.payload(), separators=(",", ":")),
                    encoding="utf-8",
                )
    except Exception as e:
        _log(f"Error finalizing recording: {e}")
        return {"status": "error", "message": f"Error saving recording: {e}"}

    _log("Recording stopped; monitor stream still active")
    return {"status": "success", "message": "Recording saved"}


def _stop_direct_arecord_wav():
    global direct_record_process, direct_record_path, is_recording, recording_started_at

    if not direct_record_process and not is_recording:
        return {"status": "error", "message": "No active recording found"}

    is_recording = False
    recording_started_at = None
    proc = direct_record_process
    path = direct_record_path
    direct_record_process = None
    direct_record_path = None
    _log("Stopping direct arecord (finalizing WAV)...")

    if proc and proc.poll() is None:
        try:
            proc.send_signal(signal.SIGINT)
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        except Exception as e:
            _log(f"Error stopping direct arecord: {e}")
            try:
                proc.kill()
            except Exception:
                pass

    nbytes = 0
    if path and os.path.isfile(path):
        nbytes = max(0, os.path.getsize(path) - 44)
    _log(f"Direct recording saved ({nbytes} bytes PCM) → {path}")
    _log("Recording stopped; monitors remain off until you start a stream again")
    return {"status": "success", "message": "Recording saved (direct arecord)", "path": path}


def set_card():
    global selected_card, selected_device, selected_name, hwcaps
    if hwcaps["card"] != selected_card:
        hwcaps = get_hwcaps_non_exclusive(selected_card, selected_device)
        hwcaps["card"] = selected_card
        hwcaps["device"] = selected_device
        hwcaps["name"] = selected_name


def init_continuous_audio_engine(_samplerate=48000, _bitdepth=16):
    """Start arecord for live stream (shared source for monitor + recorder).

    While a file is being recorded the running capture is never restarted or
    reconfigured, whoever asks (monitor, warmup, sink, input change).
    """
    with engine_lock:
        if is_recording and wav_recorder is not None:
            if arecord_process and arecord_process.poll() is None:
                return
            # Capture died mid-recording: restart with the recording's own format.
            _samplerate = samplerate or _samplerate
            _bitdepth = bitdepth or _bitdepth
        _init_engine_unlocked(_samplerate, _bitdepth)


def _init_engine_unlocked(_samplerate=48000, _bitdepth=16):
    global arecord_process, card, device, samplerate, bitdepth, channels, hwcaps, live_waveform
    global audio_router_thread, audio_reader_thread, arecord_stderr_thread

    if card is None or device is None:
        _log("Cannot start audio engine: no card selected")
        return

    # Stop the old capture first and clear arecord_process so the router cannot
    # apply the new bit depth to leftover PCM from the previous format.
    old = arecord_process
    arecord_process = None
    if old and old.poll() is None:
        try:
            old.terminate()
            old.wait(timeout=2)
        except subprocess.TimeoutExpired:
            old.kill()
            old.wait()
        except Exception as e:
            _log(f"Error stopping previous arecord: {e}")

    _flush_monitor_queues()
    with waveform_lock:
        live_waveform = PeakAccumulator(
            _samplerate, _bitdepth, _active_channel_count(), max_points=6000
        )

    samplerate = _samplerate
    bitdepth = _bitdepth
    channel_count = int(hwcaps.get("channels") or channels or 2)
    channels = channel_count
    alsa_fmt, _ = get_audio_formats(bitdepth)
    device_string = f"hw:{card},{device}"

    # Single arecord: raw PCM on stdout for the reader thread to drain.
    # Larger ALSA buffer absorbs brief scheduling stalls (USB adaptive + Python).
    arecord_cmd = [
        "arecord",
        "-D", device_string,
        "-f", alsa_fmt,
        "-r", str(samplerate),
        "-c", str(channel_count),
        "--buffer-time", str(ALSA_BUFFER_TIME_US),
        "--period-time", str(ALSA_PERIOD_TIME_US),
        "-t", "raw",
        "-",
    ]

    _log(f"Stream arecord command: {' '.join(arecord_cmd)}")
    proc = subprocess.Popen(
        arecord_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )
    proc.frame_bytes = channel_count * (bitdepth // 8)
    arecord_process = proc
    try:
        fcntl.fcntl(arecord_process.stdout.fileno(), fcntl.F_SETPIPE_SZ, CAPTURE_PIPE_BYTES)
    except Exception as e:
        _log(f"Could not enlarge capture pipe: {e}")

    _log(f"Stream arecord started (PID {arecord_process.pid})")
    time.sleep(0.05)
    _log_capture_hw_params(expected_fmt=alsa_fmt, expected_rate=samplerate, expected_ch=channel_count)

    arecord_stderr_thread = threading.Thread(
        target=_arecord_stderr_loop, args=(arecord_process,), daemon=True
    )
    arecord_stderr_thread.start()

    if audio_reader_thread is None or not audio_reader_thread.is_alive():
        audio_reader_thread = threading.Thread(target=_capture_reader_loop, daemon=True)
        audio_reader_thread.start()
        _log("Capture reader thread started")

    if audio_router_thread is None or not audio_router_thread.is_alive():
        audio_router_thread = threading.Thread(target=_audio_router_loop, daemon=True)
        audio_router_thread.start()
        _log("Audio router thread started")

    live_meter.start()
    _log("🚀 Audio engine initialized")


def _log_capture_hw_params(expected_fmt, expected_rate, expected_ch):
    """Confirm ALSA negotiated the requested format (S24_3LE = packed 24-bit LE)."""
    # Host /proc/asound is mounted at /mnt/asound in the container.
    path = f"/mnt/asound/card{card}/pcm{device}c/sub0/hw_params"
    try:
        text = Path(path).read_text()
    except Exception as e:
        _log(f"Could not read hw_params ({path}): {e}")
        return
    got = {}
    for line in text.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            got[k.strip()] = v.strip()
    fmt = got.get("format", "?")
    rate = got.get("rate", "?")
    chs = got.get("channels", "?")
    _log(f"ALSA hw_params: format={fmt} rate={rate} channels={chs}")
    rate_num = rate.split()[0] if rate else ""
    if fmt != expected_fmt or rate_num != str(expected_rate) or chs != str(expected_ch):
        _log(
            f"WARNING: capture format mismatch — wanted {expected_fmt}/{expected_rate}Hz/{expected_ch}ch, "
            f"got {fmt}/{rate}/{chs}"
        )


def stop_continuous_audio_engine():
    """Stop the live stream arecord (and any active recorder)."""
    global arecord_process, is_recording

    _log("Stopping audio engine...")

    if sink_monitor_enabled:
        stop_sink_monitor()

    if _recording_active() or wav_recorder or direct_record_process:
        stop_recording()

    _stop_capture_process_only()
    is_recording = False
    _log("Audio engine stopped")


def init_card():
    global cards, card, device, name, input_source, selector_numid
    cards = list_capture_cards()
    card, device, name = detect_capture_card()

    input_source = None
    selector_numid = None

    if card is not None:
        selector_numid = detect_input_selector(card)
        if selector_numid is not None:
            input_source = get_input_source(card, selector_numid)


# ------------------------------------------------------------
# FLASK ROUTES
# ------------------------------------------------------------

@app.route("/")
def index():
    return render_template(
        "index.html",
        cards=list_capture_cards(),
        selected_card=card,
        selected_device=device,
        selected_name=name,
        input_source=input_source,
        selector_present=(selector_numid is not None),
        host_machine_name=get_host_machine_name(),
    )


@app.route("/api/status")
def api_status():
    return jsonify({
        "recording": _recording_active(),
        "recording_started_at": recording_started_at if _recording_active() else None,
        "recording_elapsed": _recording_elapsed(),
        "recording_error": recording_error,
        "record_only": RECORD_ONLY_MODE,
        "sink_monitor": bool(
            sink_monitor_enabled
            and sink_monitor_proc is not None
            and sink_monitor_proc.poll() is None
        ),
        "sink": PIPEWIRE_SINK,
    })


def _ensure_monitor_engine(req_rate=None, req_depth=None):
    """Align capture with requested monitor/recording settings when not recording."""
    if _recording_active() or wav_recorder is not None:
        return

    rate = req_rate or samplerate or 48000
    depth = req_depth or bitdepth or 16
    running = arecord_process and arecord_process.poll() is None
    if not running or samplerate != rate or bitdepth != depth:
        init_continuous_audio_engine(rate, depth)


monitor_positions = {}  # stream id chosen by the page → StreamPosition
AAC_LEAD_FRAMES = 2048  # one frame of encoder delay and the silence that starts the stream


def _track_monitor(stream_id, rate, lead=0):
    """Remember what this stream has sent, so a page can tell what it plays."""
    position = StreamPosition(rate, lead)
    if stream_id:
        monitor_positions[stream_id] = position
    return position


def _untrack_monitor(stream_id, position):
    if monitor_positions.get(stream_id) is position:  # not a reconnected stream
        del monitor_positions[stream_id]


def _aac_stream_generator(bitrate_k, req_rate=None, req_depth=None, stream_id=None):
    """Live AAC-ADTS monitor from capture PCM.

    Each HTTP client gets its own PCM queue so multiple devices can listen at once.
    FFmpeg ingests native capture format (e.g. s24le) — no Python downconvert in
    the hot path (that lagged feeders under multi-client load and caused warble).
    """
    if RECORD_ONLY_MODE and _recording_active():
        return
    _ensure_monitor_engine(req_rate, req_depth)
    depth = bitdepth or 16
    rate = samplerate or 48000
    ch = _active_channel_count()
    _, ffmpeg_fmt = get_audio_formats(depth)
    bytes_per_frame = max(1, ch * (depth // 8))
    bucket = _register_monitor_listener()
    position = _track_monitor(stream_id, rate, AAC_LEAD_FRAMES)

    # Low-latency live encode: skip probe/analyze, flush packets ASAP for mobile start.
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error",
        "-fflags", "nobuffer",
        "-flags", "low_delay",
        "-probesize", "32",
        "-analyzeduration", "0",
        "-f", ffmpeg_fmt,
        "-ar", str(rate),
        "-ac", str(ch),
        "-i", "pipe:0",
        "-c:a", "aac",
        "-b:a", f"{int(bitrate_k)}k",
        "-profile:a", "aac_low",
        "-f", "adts",
        "-muxdelay", "0",
        "-muxpreload", "0",
        "-flush_packets", "1",
        "pipe:1",
    ]

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,  # PIPE can fill and stall FFmpeg
        bufsize=0,
    )
    stop = threading.Event()

    def _feed():
        idle = 0
        primed = False
        # Kick the AAC encoder immediately so the first ADTS frames leave sooner
        # (mobile players often wait on the first packet before starting).
        try:
            silence = b"\x00" * (bytes_per_frame * 1024)
            proc.stdin.write(silence)
            proc.stdin.flush()
            primed = True
        except (BrokenPipeError, ValueError, OSError):
            return
        while not stop.is_set() and proc.poll() is None:
            chunk = None
            if bucket:
                try:
                    captured, chunk = bucket.popleft()
                except IndexError:
                    chunk = None
            if chunk:
                idle = 0
                position.add(captured, len(chunk) // bytes_per_frame)
                try:
                    proc.stdin.write(chunk)
                    # Flush early packets so mobile gets ADTS quickly; then batch.
                    if primed:
                        proc.stdin.flush()
                        primed = False
                except (BrokenPipeError, ValueError, OSError):
                    break
            else:
                idle += 1
                # ~60s without PCM before tearing down (was ~10s — caused reconnect stalls).
                if idle > 6000:
                    break
                time.sleep(0.002 if idle < 50 else 0.01)
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass

    feeder = threading.Thread(target=_feed, daemon=True)
    feeder.start()
    try:
        # First reads smaller so we yield as soon as FFmpeg emits; then larger chunks.
        first = True
        while True:
            data = proc.stdout.read(1024 if first else 8192)
            if not data:
                break
            first = False
            yield data
    finally:
        stop.set()
        _unregister_monitor_listener(bucket)
        _untrack_monitor(stream_id, position)
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass
        feeder.join(timeout=2)


def _truncate_pcm_to_16(chunk, depth):
    """Keep the top 16 bits of each little-endian sample (byte slicing, no per-sample loop)."""
    if depth == 16:
        return chunk
    width = depth // 8
    if depth == 8:
        return chunk
    out = bytearray(len(chunk) // width * 2)
    out[0::2] = chunk[width - 2::width]
    out[1::2] = chunk[width - 1::width]
    return bytes(out)


def _wav_stream_generator(req_rate=None, req_depth=None, out_16bit=False, stream_id=None):
    """Live PCM WAV monitor — same capture bytes as recording (bit-perfect).

    out_16bit sends the top 16 bits instead (~1.5 Mbps stereo @48k): no codec
    latency like AAC, but light enough for Wi-Fi/mobile.
    """
    if RECORD_ONLY_MODE and _recording_active():
        return
    _ensure_monitor_engine(req_rate, req_depth)
    depth = bitdepth or 16
    rate = samplerate or 48000
    ch = _active_channel_count()
    convert = out_16bit and depth in (24, 32)
    bucket = _register_monitor_listener()
    position = _track_monitor(stream_id, rate)
    idle = 0
    try:
        yield _wav_header(rate, ch, 16 if convert else depth, data_bytes=0x7FFFF000)
        while True:
            chunk = None
            if bucket:
                try:
                    captured, chunk = bucket.popleft()
                except IndexError:
                    chunk = None
            if chunk:
                idle = 0
                position.add(captured, len(chunk) // (ch * depth // 8))
                yield _truncate_pcm_to_16(chunk, depth) if convert else chunk
            else:
                idle += 1
                # Keep live WAV open through brief Wi‑Fi / scheduler gaps.
                if idle > 6000:
                    break
                time.sleep(0.002 if idle < 50 else 0.01)
    finally:
        _unregister_monitor_listener(bucket)
        _untrack_monitor(stream_id, position)


@app.route("/stream.wav")
def stream_audio_wav():
    """Studio monitor — raw PCM WAV (capture format)."""
    if RECORD_ONLY_MODE and _recording_active():
        return jsonify({"error": "Monitors disabled while recording (RECORD_ONLY_MODE)"}), 503
    req_rate = request.args.get("samplerate", type=int)
    req_depth = request.args.get("bitdepth", type=int)
    return Response(
        _wav_stream_generator(req_rate, req_depth, stream_id=request.args.get("monitor")),
        mimetype="audio/wav",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/stream16.wav")
def stream_audio_wav16():
    """Low-bandwidth monitor — 16-bit PCM WAV (no codec latency)."""
    if RECORD_ONLY_MODE and _recording_active():
        return jsonify({"error": "Monitors disabled while recording (RECORD_ONLY_MODE)"}), 503
    req_rate = request.args.get("samplerate", type=int)
    req_depth = request.args.get("bitdepth", type=int)
    return Response(
        _wav_stream_generator(req_rate, req_depth, out_16bit=True),
        mimetype="audio/wav",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/stream.aac")
def stream_audio_aac_legacy():
    """Legacy alias — low-bandwidth AAC (256 kbps). Prefer /low_stream.aac."""
    return low_bandwidth_stream()


@app.route("/low_stream.aac")
def low_bandwidth_stream():
    """Low-bandwidth monitor — AAC-ADTS at 256 kbps."""
    if RECORD_ONLY_MODE and _recording_active():
        return jsonify({"error": "Monitors disabled while recording (RECORD_ONLY_MODE)"}), 503
    req_rate = request.args.get("samplerate", type=int)
    req_depth = request.args.get("bitdepth", type=int)
    return Response(
        _aac_stream_generator(256, req_rate, req_depth, request.args.get("monitor")),
        mimetype="audio/aac",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/api/logs")
def api_logs():
    """Return recent debug logs."""
    return jsonify({"logs": recorder_log[-50:]})


def _load_discogs_inventory():
    wait = DISCOGS_INVENTORY_RETRY_S
    releases = None
    try:
        client = _discogs_client()
        releases = client.get_inventory(client.get_username())
        wait = DISCOGS_INVENTORY_TTL_S
        _log(f"Discogs inventory loaded ({len(releases)} releases)")
    except (DiscogsError, LookupError, TypeError, AttributeError) as error:
        _log(f"Discogs inventory could not be loaded: {error!r}")
    finally:
        with discogs_inventory_lock:
            if releases is not None:
                discogs_inventory["releases"] = releases
            discogs_inventory["loading"] = False
            discogs_inventory["next_load"] = time.monotonic() + wait


def _discogs_inventory():
    """Return known inventory at once, and refresh it in the background when due."""
    if not _discogs_token_configured():
        return {}, False
    with discogs_inventory_lock:
        if not discogs_inventory["loading"] and time.monotonic() >= discogs_inventory["next_load"]:
            discogs_inventory["loading"] = True
            threading.Thread(target=_load_discogs_inventory, daemon=True).start()
        releases = discogs_inventory["releases"]
        return releases or {}, releases is None and discogs_inventory["loading"]


@app.route("/api/discogs/status")
def api_discogs_status():
    """Tell the UI whether the optional Discogs import is configured."""
    configured = _discogs_token_configured()
    _discogs_inventory()  # ready by the time someone searches
    return jsonify(
        {
            "configured": configured,
            "available": True,
            "anonymous_limit": None if configured else DISCOGS_ANONYMOUS_MAX_REQUESTS,
        }
    )


@app.route("/api/discogs/search")
def api_discogs_search():
    """Search Discogs releases through the server-side token."""
    query = request.args.get("q", "")
    if not isinstance(query, str) or not query.strip():
        return jsonify({"error": "Discogs search query is required"}), 400
    if len(query) > 200:
        return jsonify({"error": "Discogs search query is too long"}), 400
    query = query.strip()
    try:
        results = _discogs_lookup(
            ("search", query.casefold()),
            lambda: _discogs_client().search_releases(query),
        )
    except DiscogsError as error:
        return jsonify({"error": str(error)}), error.status
    inventory, loading = _discogs_inventory()
    results = [
        {**result, "in_inventory": inventory.get(result.get("id"))} for result in results
    ]
    owned = [r for r in results if r.get("in_collection") or r["in_inventory"]]
    others = [r for r in results if not (r.get("in_collection") or r["in_inventory"])]
    # Records the user has come first; the rest keeps the order Discogs gave.
    results = owned + others[:max(0, DISCOGS_SEARCH_RESULTS - len(owned))]
    return jsonify({"results": results, "inventory_loading": loading})


@app.route("/api/discogs/releases/<int:release_id>")
def api_discogs_release(release_id):
    """Return one Discogs release and its track metadata."""
    try:
        release = _discogs_lookup(
            ("release", release_id),
            lambda: _discogs_client().get_release(release_id),
        )
    except DiscogsError as error:
        return jsonify({"error": str(error)}), error.status
    return jsonify({"release": release})


def _discogs_collection_state(client, username, release_id):
    return {
        "available": True,
        "folders": client.get_folders(username),
        "copies": client.get_copies(username, release_id),
    }


def _discogs_collection_request(action):
    """Run an action on the token owner's collection and map failures to responses."""
    payload = request.args if request.method == "GET" else request.get_json(silent=True)
    if payload is None or not hasattr(payload, "get"):
        return jsonify({"error": "Invalid request"}), 400
    if not _discogs_token_configured():
        if request.method == "GET":
            return jsonify({"available": False})
        return jsonify({"error": "Set DISCOGS_TOKEN to use your Discogs collection"}), 400
    try:
        client = _discogs_client()
        username = _discogs_lookup(("username", client.token), client.get_username)
        # One change at a time, so a double press cannot add a release twice.
        with discogs_collection_lock:
            return action(client, username, payload)
    except DiscogsError as error:
        return jsonify({"error": str(error)}), error.status
    except (LookupError, TypeError, AttributeError) as error:
        _log(f"Unexpected Discogs collection response: {error!r}")
        return jsonify({"error": "Discogs returned an invalid response"}), 502
    except ValueError as error:
        return jsonify({"error": str(error)}), 400


def _positive_id(payload, field):
    value = payload.get(field)
    if type(value) is not int or value < 1:
        raise ValueError(f"A valid {field} is required")
    return value


@app.route("/api/discogs/collection", methods=["GET", "POST"])
def api_discogs_collection():
    """Show a release in the user's collection; POST adds one copy of it."""
    def show(client, username, args):
        release_id = args.get("release_id", "")
        if not (release_id.isascii() and release_id.isdigit()):
            raise ValueError("A valid release_id is required")
        return jsonify(_discogs_collection_state(client, username, int(release_id)))

    def add(client, username, payload):
        release_id = _positive_id(payload, "release_id")
        folder_id = _positive_id(payload, "folder_id")
        # Only add another copy when the user has seen how many there are.
        if len(client.get_copies(username, release_id)) != payload.get("known_copies"):
            return jsonify({"error": "Your Discogs collection changed; check it again first"}), 409
        client.add_release(username, folder_id, release_id)
        with discogs_cache_lock:
            discogs_cache.clear()  # cached searches would still say it is not owned
        _log(f"Added release {release_id} to the Discogs collection")
        return jsonify(_discogs_collection_state(client, username, release_id))

    return _discogs_collection_request(show if request.method == "GET" else add)


@app.route("/api/discogs/lists")
def api_discogs_lists():
    return _discogs_collection_request(lambda client, username, _: jsonify(
        {"available": True, "lists": client.get_lists(username)}
    ))


@app.route("/api/discogs/lists/<int:list_id>")
def api_discogs_list(list_id):
    """Return the releases on one list, and every recorded release to compare."""
    def show(client, _username, _payload):
        recorded = {}
        for recording in list_recordings():
            metadata = recording["metadata"]
            release_id = str(
                metadata.get("discogs_release_id")
                or metadata.get("discogs", {}).get("release_id") or ""
            )
            if release_id.isascii() and release_id.isdigit():
                recorded.setdefault(int(release_id), {
                    "id": int(release_id),
                    "artist": metadata.get("artist", ""),
                    "title": metadata.get("release_title", ""),
                })
        return jsonify({
            "available": True,
            "release_ids": client.get_list_releases(list_id),
            "recorded": list(recorded.values()),
        })

    return _discogs_collection_request(show)


@app.route("/api/discogs/collection/move", methods=["POST"])
def api_discogs_collection_move():
    """Move one copy of a release to another folder."""
    def move(client, username, payload):
        release_id = _positive_id(payload, "release_id")
        instance_id = _positive_id(payload, "instance_id")
        folder_id = _positive_id(payload, "folder_id")
        copies = client.get_copies(username, release_id)
        copy = next((c for c in copies if c["instance_id"] == instance_id), None)
        if copy is None:
            return jsonify({"error": "This copy is no longer in your Discogs collection"}), 404
        if copy["folder_id"] != folder_id:
            client.move_copy(username, copy, release_id, folder_id)
            _log(f"Moved release {release_id} to another Discogs folder")
        return jsonify(_discogs_collection_state(client, username, release_id))

    return _discogs_collection_request(move)


@app.route("/api/discogs/collection/folders", methods=["POST"])
def api_discogs_collection_folder():
    """Create a collection folder, or return the existing one with that name."""
    def create(client, username, payload):
        name = payload.get("name")
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 100:
            raise ValueError("Enter a folder name of at most 100 characters")
        name = name.strip()
        folder = next(
            (f for f in client.get_folders(username) if f["name"].casefold() == name.casefold()),
            None,
        )
        return jsonify({"folder": folder or client.create_folder(username, name)})

    return _discogs_collection_request(create)


@app.route("/api/discogs/releases/<int:release_id>/thumbnail")
def api_discogs_thumbnail(release_id):
    """Proxy a validated Discogs release thumbnail for the local UI."""
    try:
        release = _discogs_lookup(
            ("release", release_id),
            lambda: _discogs_client().get_release(release_id),
        )
    except DiscogsError as error:
        return jsonify({"error": str(error)}), error.status

    thumbnail = release.get("thumbnail")
    parsed = urlparse(thumbnail) if isinstance(thumbnail, str) else None
    if (
        not parsed
        or parsed.scheme != "https"
        or not parsed.hostname
        or not parsed.hostname.endswith(".discogs.com")
    ):
        return jsonify({"error": "Discogs release has no thumbnail"}), 404
    try:
        image_request = Request(
            thumbnail,
            headers={"User-Agent": "docker-audio-recorder/1.0"},
        )
        with urlopen(image_request, timeout=10) as response:
            image = response.read(2 * 1024 * 1024 + 1)
            content_type = response.headers.get_content_type()
    except (HTTPError, URLError, TimeoutError, OSError) as error:
        _log(f"Failed to load Discogs thumbnail for {release_id}: {error}")
        return jsonify({"error": "Failed to load Discogs thumbnail"}), 502
    if len(image) > 2 * 1024 * 1024 or not content_type.startswith("image/"):
        return jsonify({"error": "Discogs thumbnail is invalid"}), 502
    return Response(image, mimetype=content_type)


@app.route("/api/recordings")
def api_list_recordings():
    """List recordings available for playback and management."""
    return jsonify({"recordings": list_recordings()})


@app.route("/api/recordings/file")
def api_recording_file():
    """Serve one validated recording for inline playback or download."""
    try:
        recording = _recording_library_path(request.args.get("path"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404

    download = request.args.get("download") == "1"
    media_type = RECORDING_MEDIA_TYPES[recording.suffix.lower()]
    return send_file(
        recording,
        mimetype=media_type,
        as_attachment=download,
        download_name=recording.name,
        conditional=True,
    )


@app.route("/api/recordings/playback")
def api_recording_playback():
    """Serve a completed recording in a format browsers can seek and play."""
    try:
        recording = _recording_library_path(request.args.get("path"))
        playback_file, media_type = _browser_playback_file(recording)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except OSError as e:
        _log(f"Failed to prepare playback for {request.args.get('path')}: {e}")
        return jsonify({"error": "Failed to prepare recording playback"}), 500

    if playback_file.stat().st_size <= 44:
        return jsonify({"error": "Recording contains no audio data"}), 422
    return send_file(
        playback_file,
        mimetype=media_type,
        as_attachment=False,
        download_name=recording.with_suffix(".wav").name
        if playback_file != recording
        else recording.name,
        conditional=True,
    )


@app.route("/api/recordings/convert", methods=["POST"])
def api_convert_recording():
    """Convert one completed Library recording to FLAC or MP3."""
    payload = request.get_json(silent=True) or {}
    try:
        recording = _recording_library_path(payload.get("path"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404

    target_format = payload.get("format")
    if target_format not in CONVERSION_FORMATS:
        return jsonify({"error": "Unsupported conversion format"}), 400
    if recording == _active_recording_path():
        return jsonify({"error": "Cannot convert the active recording"}), 409

    try:
        with recording_conversion_lock:
            target = _convert_recording(recording, target_format)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except RuntimeError as e:
        _log(f"Failed to convert {recording}: {e}")
        return jsonify({"error": str(e)}), 500

    relative_path = target.relative_to(_recordings_root_path()).as_posix()
    _log(f"Recording converted → {relative_path}")
    return jsonify({"status": "ok", "path": relative_path})


@app.route("/api/recordings", methods=["DELETE"])
def api_delete_recording():
    """Delete a completed, validated recording."""
    payload = request.get_json(silent=True) or {}
    try:
        recording = _recording_library_path(payload.get("path"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404

    if recording == _active_recording_path():
        return jsonify({"error": "Cannot delete the active recording"}), 409

    try:
        _remove_browser_playback_cache(recording)
        recording.unlink()
        for sidecar_path in RECORDING_SIDECARS:
            sidecar_path(recording).unlink(missing_ok=True)
    except OSError as e:
        _log(f"Failed to delete recording {recording}: {e}")
        return jsonify({"error": "Failed to delete recording"}), 500

    _log(f"Recording deleted → {recording}")
    return jsonify({"status": "ok"})


@app.route("/api/recordings", methods=["PATCH"])
def api_rename_recording():
    """Rename a completed recording without moving it outside its folder."""
    payload = request.get_json(silent=True) or {}
    try:
        recording = _recording_library_path(payload.get("path"))
        target = _renamed_recording_path(recording, payload.get("filename"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except FileExistsError as e:
        return jsonify({"error": str(e)}), 409

    if recording == _active_recording_path():
        return jsonify({"error": "Cannot rename the active recording"}), 409

    try:
        _remove_browser_playback_cache(recording)
        recording.rename(target)
        for sidecar_path in RECORDING_SIDECARS:
            if sidecar_path(recording).exists():
                sidecar_path(recording).rename(sidecar_path(target))
    except OSError as e:
        _log(f"Failed to rename recording {recording}: {e}")
        return jsonify({"error": "Failed to rename recording"}), 500

    relative_path = target.relative_to(_recordings_root_path()).as_posix()
    _log(f"Recording renamed → {relative_path}")
    return jsonify({"status": "ok", "path": relative_path})


@app.route("/api/waveform/live")
def api_live_waveform():
    with waveform_lock:
        payload = live_waveform.payload() if live_waveform is not None else None
    return jsonify(payload or {"version": 1, "points": [], "channels": 0})


@app.route("/api/waveform/recording")
def api_active_recording_waveform():
    """Peaks of the active recording only, from its first captured frame."""
    with waveform_lock:
        payload = recording_waveform.payload() if recording_waveform is not None else None
    if payload is None:
        return jsonify({"version": 1, "points": [], "channels": 0})
    payload["points"], step = downsample_points(
        payload["points"], RECORDING_WAVEFORM_MAX_POINTS
    )
    payload["frames_per_peak"] *= step
    return jsonify(payload)


@app.route("/api/recordings/waveform")
def api_recording_waveform():
    try:
        recording = _recording_library_path(request.args.get("path"))
        cache = _waveform_cache_path(recording)
        if cache.is_symlink():
            raise FileNotFoundError("Waveform not available")
        if not cache.is_file():
            # Older recordings have no saved peaks. Decoding a whole side is heavy
            # on a Pi, so never do it next to a live capture.
            if _recording_active():
                return jsonify({"error": "Waveform is generated after recording stops"}), 409
            with waveform_generation_lock:
                if not cache.is_file():
                    payload = decode_peaks(recording).payload()
                    _write_text_atomically(cache, json.dumps(payload, separators=(",", ":")))
        return Response(cache.read_text(encoding="utf-8"), mimetype="application/json")
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except (OSError, RuntimeError) as e:
        _log(f"Failed to read waveform: {e}")
        return jsonify({"error": "Failed to read waveform"}), 500


@app.route("/api/recordings/waveform/detail")
def api_recording_waveform_detail():
    """Return fine-grained peaks for a short section of a recording."""
    try:
        recording = _recording_library_path(request.args.get("path"))
        start = float(request.args.get("start", 0))
        duration = float(request.args.get("duration", WAVEFORM_DETAIL_MAX_SECONDS))
        if not (0 <= start < math.inf and 0 < duration <= WAVEFORM_DETAIL_MAX_SECONDS):
            raise ValueError("Invalid waveform section")
        peaks = decode_peaks(
            recording, max(1, int(WAVEFORM_DETAIL_POINTS / duration)), start, duration
        )
        return jsonify(peaks.payload())
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except RuntimeError as e:
        _log(f"Failed to read waveform section: {e}")
        return jsonify({"error": "Failed to read waveform"}), 500


@app.route("/api/recordings/markers")
def api_recording_markers():
    try:
        recording = _recording_library_path(request.args.get("path"))
        return jsonify({"markers": _read_recording_markers(recording)})
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        _log(f"Failed to read markers: {e}")
        return jsonify({"error": "Failed to read markers"}), 500


@app.route("/api/recordings/markers", methods=["PUT"])
def api_save_recording_markers():
    """Replace markers from a list, or from Audacity label text."""
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid request"}), 400
    try:
        recording = _recording_library_path(payload.get("path"))
        if recording == _active_recording_path():
            return jsonify({"error": "Cannot mark the active recording"}), 409
        if "labels" in payload:
            markers = parse_labels(payload["labels"])
        else:
            markers = normalize_markers(payload.get("markers"))
        labels = _recording_labels_path(recording)
        if markers:
            _write_text_atomically(labels, format_labels(markers))
        else:
            labels.unlink(missing_ok=True)
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        _log(f"Failed to save markers: {e}")
        return jsonify({"error": "Failed to save markers"}), 500
    return jsonify({"markers": markers})


live_markers_lock = threading.Lock()
LIVE_MARKER_REACTION_S = 0.5  # people press after they hear the music start
LIVE_MARKER_MIN_DISTANCE_S = 1.0
MAX_MONITOR_DELAY_S = 60.0
AUTO_MARKER_DISTANCE_S = 10.0  # markers set by hand win
AUTO_MARKER_QUEUE = 2000
SETTINGS_FILENAME = ".recorder-settings.json"
auto_marker = None


def _heard_position(stream_id, seconds, elapsed):
    """Return where in the recording a monitor is, or None if that is unknown."""
    try:
        stream = monitor_positions.get(stream_id)
        captured = stream.captured_at(float(seconds)) if stream is not None else None
    except (TypeError, ValueError):
        return None
    first = recording_first_frame
    if captured is None or first is None:
        return None
    heard = (captured - first) / stream.rate
    return min(heard, elapsed) if elapsed - MAX_MONITOR_DELAY_S < heard < elapsed + 1 else None


def _auto_markers_enabled():
    try:
        settings = json.loads(
            (_recordings_root_path() / SETTINGS_FILENAME).read_text(encoding="utf-8")
        )
        return settings.get("auto_markers") is True
    except FileNotFoundError:
        return False
    except (OSError, ValueError, AttributeError) as e:
        _log(f"Could not read {SETTINGS_FILENAME}: {e}")
        return False


def _update_auto_marker():
    """Start or stop automatic markers for the active recording, as set by the user."""
    global auto_marker
    try:
        with live_markers_lock:
            recording = _active_recording_path()
            current = auto_marker
            running = current is not None and current.is_alive() and current.recording == recording
            wanted = recording is not None and not RECORD_ONLY_MODE and _auto_markers_enabled()
            if current is not None and not (wanted and running):
                current.stop()
                auto_marker = None
            if wanted and not running:
                auto_marker = _start_auto_marker(recording)
    except Exception as e:
        _log(f"Automatic markers could not start (recording unaffected): {e}")


def _start_auto_marker(recording):
    rate = samplerate
    bucket = _register_monitor_listener(AUTO_MARKER_QUEUE)

    def read():
        while bucket:
            first = recording_first_frame
            if first is None:  # nothing was written yet
                return None
            position, pcm = bucket.popleft()
            if position >= first:
                return (position - first) / rate, pcm
        return None

    def active():
        return _active_recording_path() == recording

    marker = AutoMarker(
        rate, bitdepth, channels, read, active,
        lambda start: _add_auto_marker(recording, start),
        lambda: _unregister_monitor_listener(bucket), _log,
    )
    marker.recording = recording
    marker.start()
    return marker


def _add_auto_marker(recording, start):
    """Save a detected track start, unless it was already marked by hand."""
    with live_markers_lock:
        if _active_recording_path() != recording:
            return
        markers = _read_recording_markers(recording)
        tracks = _recording_tracks(recording)
        if any(abs(marker["start"] - start) < AUTO_MARKER_DISTANCE_S for marker in markers):
            return
        following = next_track([m for m in markers if m["start"] < start], tracks)
        if tracks and (following >= len(tracks) or len(markers) >= len(tracks)):
            return  # the run-out, or a pause within the last track
        label = tracks[following]["title"] if tracks else ""
        markers = normalize_markers([*markers, {"start": start, "label": label}])
        _write_text_atomically(_recording_labels_path(recording), format_labels(markers))


def _recording_tracks(recording):
    return _read_recording_metadata(recording).get("discogs", {}).get("tracks", [])


@app.route("/api/recording/auto-markers", methods=["GET", "POST"])
def api_auto_markers():
    """Read or change whether track starts are marked automatically."""
    if request.method == "GET":
        return jsonify({"enabled": _auto_markers_enabled()})
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not isinstance(payload.get("enabled"), bool):
        return jsonify({"error": "Invalid request"}), 400
    try:
        _write_text_atomically(
            _recordings_root_path() / SETTINGS_FILENAME,
            json.dumps({"auto_markers": payload["enabled"]}) + "\n",
        )
    except OSError as e:
        _log(f"Could not save {SETTINGS_FILENAME}: {e}")
        return jsonify({"error": "The setting could not be saved"}), 500
    _update_auto_marker()
    return jsonify({"enabled": payload["enabled"]})


@app.route("/api/recording/markers", methods=["GET", "POST", "DELETE"])
def api_live_markers():
    """List, add, or remove markers in the recording that is being made.

    Positions count the audio that was written, so they fit the file exactly.
    """
    elapsed = _recording_elapsed()  # first, so that waiting does not move the marker
    payload = {} if request.method == "GET" else request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"error": "Invalid request"}), 400
    monitor = request.args if request.method == "GET" else payload
    heard = None
    if elapsed is not None and monitor.get("monitor"):
        heard = _heard_position(monitor["monitor"], monitor.get("heard"), elapsed)
    try:
        with live_markers_lock:
            recording = _active_recording_path()
            if recording is None or elapsed is None:
                return jsonify({"error": "No recording is running"}), 409
            markers, marker = _read_recording_markers(recording), None
            if request.method == "POST":
                now = elapsed if heard is None else heard
                start = max(0.0, now - LIVE_MARKER_REACTION_S)
                [marker] = normalize_markers([{"start": start, "label": payload.get("label", "")}])
                if any(abs(m["start"] - start) < LIVE_MARKER_MIN_DISTANCE_S for m in markers):
                    return jsonify({"error": "There is already a marker here"}), 409
                markers = normalize_markers([*markers, marker])
            elif request.method == "DELETE":
                kept = [m for m in markers if m["start"] != payload.get("start")]
                if len(kept) == len(markers):
                    return jsonify({"error": "This marker no longer exists"}), 404
                markers = kept
            if request.method != "GET":
                labels = _recording_labels_path(recording)
                if markers:
                    _write_text_atomically(labels, format_labels(markers))
                else:
                    labels.unlink(missing_ok=True)
            tracks = _recording_tracks(recording)
            problem = auto_marker.problem if auto_marker is not None else None
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        _log(f"Failed to save a marker while recording: {e}")
        return jsonify({"error": "The marker could not be saved; the recording continues"}), 500
    return jsonify({
        "marker": marker,
        "markers": markers,
        "tracks": [{"position": t.get("position", ""), "title": t["title"]} for t in tracks],
        "next": next_track(markers, tracks),
        "monitor_delay": None if heard is None else round(elapsed - heard, 2),
        "auto_problem": problem,
    })


def _analysis_request(action):
    """Resolve the recording for an analysis request and map failures to responses."""
    payload = request.args if request.method == "GET" else request.get_json(silent=True)
    if payload is None or not hasattr(payload, "get"):
        return jsonify({"error": "Invalid request"}), 400
    try:
        recording = _recording_library_path(payload.get("path"))
        if recording == _active_recording_path():
            return jsonify({"error": "Cannot analyse the active recording"}), 409
        return action(recording, payload)
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except (OSError, RuntimeError) as e:
        _log(f"Analysis request failed: {e}")
        return jsonify({"error": "Failed to analyse recording"}), 500


@app.route("/api/recordings/loudness", methods=["GET", "POST"])
def api_recording_loudness():
    """Return the saved loudness; POST measures it. The audio is only read."""
    def loudness(recording, _):
        if request.method == "GET":
            return jsonify({
                "loudness": _read_recording_loudness(recording),
                "history": _read_recording_history(recording),
            })
        if _recording_active():
            return jsonify({"error": "Stop recording before measuring loudness"}), 409
        with waveform_generation_lock:
            version = _audio_version(recording)
            measured = measure_loudness(recording)
            if not recording.is_file():
                raise FileNotFoundError("Recording not found")  # renamed meanwhile
            _save_recording_loudness(recording, measured, version)
        return jsonify({"loudness": measured})

    return _analysis_request(loudness)


@app.route("/api/recordings/loudness/copy", methods=["POST"])
def api_loudness_copy():
    """Create a louder or quieter copy. Answers 409 with details if it would clip."""
    def copy(recording, payload):
        if _recording_active():
            return jsonify({"error": "Stop recording before changing loudness"}), 409
        target_lufs = payload.get("target")
        if target_lufs is not None and (
            isinstance(target_lufs, bool) or not isinstance(target_lufs, (int, float))
            or not -40 <= target_lufs <= 0
        ):
            raise ValueError("Target must be between -40 and 0 LUFS")
        try:
            with recording_conversion_lock:
                target, gain, clipped, result = _loudness_copy(
                    recording, target_lufs, payload.get("approved_samples")
                )
        except ClippingNotApproved as e:
            return jsonify({"error": str(e), "clipping": e.details}), 409
        relative_path = target.relative_to(_recordings_root_path()).as_posix()
        _log(f"Loudness copy ({gain:+.2f} dB, {clipped} samples clipped) → {relative_path}")
        return jsonify({
            "path": relative_path, "gain": gain, "clipped": clipped, "loudness": result,
        })

    return _analysis_request(copy)


@app.route("/api/recordings/clicks")
def api_recording_clicks():
    return _analysis_request(
        lambda recording, _: jsonify({"clicks": _read_recording_clicks(recording)})
    )


@app.route("/api/recordings/clicks/detect", methods=["POST"])
def api_detect_recording_clicks():
    """Replace automatically found clicks; clicks marked by hand are kept."""
    def detect(recording, payload):
        min_score = SENSITIVITY.get(payload.get("sensitivity", "normal"))
        if min_score is None:
            raise ValueError("Unknown sensitivity")
        if _recording_active():
            return jsonify({"error": "Stop recording before detecting clicks"}), 409
        _, rate, _ = probe_audio(recording)
        with clicks_lock:
            found, speed = detect_all_clicks(recording, rate, min_score)
            if len(found) > MAX_CLICKS:
                raise ValueError("Too many clicks found; use a lower sensitivity")
            manual = [
                click for click in _read_recording_clicks(recording)
                if not click["label"].startswith("auto")
            ]
            automatic = [_click_label(c, "auto") for c in found if not overlaps(c, manual)]
            clicks = _save_recording_clicks(recording, manual + automatic)
        return jsonify({
            "clicks": clicks,
            "detected": len(found),
            "repeating": sum("speed" in click for click in found),
            "speed": speed,
        })

    return _analysis_request(detect)


@app.route("/api/recordings/clicks/mark", methods=["POST"])
def api_mark_recording_click():
    """Mark the click someone just heard while listening."""
    def mark(recording, payload):
        heard_at = payload.get("time")
        if isinstance(heard_at, bool) or not isinstance(heard_at, (int, float)):
            raise ValueError("Time must be a number")
        if not 0 <= heard_at < math.inf:
            raise ValueError("Time must be zero or later")
        _, rate, _ = probe_audio(recording)
        with clicks_lock:
            clicks = _read_recording_clicks(recording)
            click = find_heard_click(recording, rate, heard_at, clicks)
            if click is None:
                return jsonify({"error": "No unmarked click found just before this moment"}), 404
            click = normalize_markers([_click_label(click, "manual")])[0]
            clicks = _save_recording_clicks(recording, [*clicks, click])
        return jsonify({"click": click, "clicks": clicks})

    return _analysis_request(mark)


@app.route("/api/recordings/clicks/confirm", methods=["POST"])
def api_confirm_recording_click():
    """Approve an automatically found click for repair."""
    def confirm(recording, payload):
        with clicks_lock:
            clicks = _read_recording_clicks(recording)
            click = next((c for c in clicks if c["start"] == payload.get("start")), None)
            if click is None:
                return jsonify({"error": "Click not found"}), 404
            click["label"] = click["label"].replace("auto", "confirmed", 1)
            return jsonify({"clicks": _save_recording_clicks(recording, clicks)})

    return _analysis_request(confirm)


@app.route("/api/recordings/clicks/preview")
def api_preview_click_repair():
    """Return a few seconds around one click, as they sound after repair."""
    def preview(recording, args):
        start = float(args.get("start", ""))
        click = next((c for c in _read_recording_clicks(recording) if c["start"] == start), None)
        if click is None:
            return jsonify({"error": "Click not found"}), 404
        _, rate, _ = probe_audio(recording)
        begin = max(0.0, click["start"] - 1)
        with tempfile.TemporaryDirectory() as folder:
            target = Path(folder, "preview.wav")
            write_preview(recording, target, rate, begin, click["end"] + 1 - begin, [click])
            audio = target.read_bytes()
        response = Response(audio, mimetype="audio/wav")
        response.headers["Cache-Control"] = "no-store"
        return response

    return _analysis_request(preview)


@app.route("/api/recordings/clicks/repair", methods=["POST"])
def api_repair_recording():
    """Create a repaired copy; the original recording is never changed."""
    def repair(recording, _):
        if _recording_active():
            return jsonify({"error": "Stop recording before repairing clicks"}), 409
        with recording_conversion_lock:
            target, repaired = _repair_recording(recording)
        relative_path = target.relative_to(_recordings_root_path()).as_posix()
        _log(f"Repaired {repaired} clicks → {relative_path}")
        return jsonify({"path": relative_path, "repaired": repaired})

    return _analysis_request(repair)


@app.route("/api/recordings/clicks", methods=["DELETE"])
def api_remove_recording_click():
    def remove(recording, payload):
        with clicks_lock:
            clicks = _read_recording_clicks(recording)
            kept = [click for click in clicks if click["start"] != payload.get("start")]
            if len(kept) == len(clicks):
                raise FileNotFoundError("Click not found")
            return jsonify({"clicks": _save_recording_clicks(recording, kept)})

    return _analysis_request(remove)


@app.route("/api/recordings/tracks/suggest")
def api_suggest_recording_tracks():
    """Suggest track starts from gaps and any saved Discogs list. Saves nothing."""
    try:
        recording = _recording_library_path(request.args.get("path"))
        origin = request.args.get("origin")
        if origin is not None:
            origin = float(origin)
            if not 0 <= origin < math.inf:
                raise ValueError("Invalid first marker position")
        if _recording_active():
            return jsonify({"error": "Stop recording before finding tracks"}), 409
        tracks = _read_recording_metadata(recording).get("discogs", {}).get("tracks", [])
        with waveform_generation_lock:
            levels = measure_levels(recording)
        _, _, duration = probe_audio(recording)
        music_start, gaps = find_gaps(levels)
        music_start = confirm_start(levels, tracks, music_start, gaps)
        suggested = suggest_tracks(tracks, music_start, gaps, duration, origin)
        return jsonify({"tracks": suggested, "listed": len(tracks)})
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except (OSError, RuntimeError) as e:
        _log(f"Failed to find tracks in {recording}: {e}")
        return jsonify({"error": "Failed to analyse recording"}), 500


@app.route("/api/recordings/tracks", methods=["POST"])
def api_export_recording_tracks():
    """Split a marked recording into separate track files."""
    payload = request.get_json(silent=True) or {}
    try:
        recording = _recording_library_path(payload.get("path"))
        if _recording_active():
            # Heavy disk and CPU work must not compete with a live capture.
            return jsonify({"error": "Stop recording before exporting tracks"}), 409
        with recording_conversion_lock:
            folder, count = _export_tracks(recording)
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except (OSError, RuntimeError) as e:
        _log(f"Failed to export tracks from {recording}: {e}")
        return jsonify({"error": str(e)}), 500

    relative_path = folder.relative_to(_recordings_root_path()).as_posix()
    _log(f"Exported {count} tracks → {relative_path}")
    return jsonify({"status": "ok", "folder": relative_path, "tracks": count})


@app.route("/api/recordings/markers/export")
def api_export_recording_markers():
    """Download markers for Audacity's File > Import > Labels."""
    try:
        recording = _recording_library_path(request.args.get("path"))
        labels = _recording_labels_path(recording)
        if not labels.is_file() or labels.is_symlink():
            raise FileNotFoundError("Recording has no markers")
        return send_file(
            labels,
            mimetype="text/plain",
            as_attachment=True,
            download_name=f"{recording.stem} labels.txt",
        )
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400


def _capture_details_now():
    """Return the date and settings of a capture that starts now."""
    details = {
        "date": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
        "sample_rate": samplerate,
        "bit_depth": bitdepth,
    }
    if selector_numid is not None:
        try:
            source = get_input_source(card, selector_numid)
            details["input"] = "SPDIF" if source == "IEC958 In" else source
        except OSError as e:
            _log(f"Could not read the input source for the rip details: {e}")
    return capture_details(details)


@app.route("/api/rip-presets", methods=["GET", "POST", "DELETE"])
def api_rip_presets():
    """List, save, or delete reusable rip details."""
    root = _recordings_root_path()
    payload = request.get_json(silent=True)
    try:
        if request.method == "GET":
            return jsonify({"presets": read_presets(root)})
        if not isinstance(payload, dict):
            raise ValueError("Invalid request")
        if request.method == "POST":
            return jsonify({"presets": save_preset(root, payload.get("name"), payload.get("rip"))})
        return jsonify({"presets": delete_preset(root, payload.get("name"))})
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except OSError as e:
        _log(f"Could not update {PRESETS_FILENAME}: {e}")
        return jsonify({"error": "Presets could not be saved"}), 500


@app.route("/api/recordings/rip", methods=["POST"])
def api_recording_rip():
    """Change the saved rip details; the audio file and its tags stay as they are."""
    def update(recording, payload):
        rip = normalize_rip(payload.get("rip"))
        metadata = _read_recording_metadata(recording)
        rip.update(capture_details(metadata.pop("rip", None)))
        if rip:
            metadata["rip"] = rip
        discogs_context = metadata.pop("discogs", None)
        history = _read_recording_history(recording)
        if metadata or discogs_context or history:
            _write_recording_metadata(recording, metadata, discogs_context, history)
        else:
            _recording_metadata_path(recording).unlink(missing_ok=True)
        return jsonify({"rip": rip})

    return _analysis_request(update)


@app.route("/api/start", methods=["POST"])
def api_start():
    with engine_lock:
        return _api_start()


def _api_start():
    global card, device, name, samplerate, bitdepth, channels

    if _recording_active():
        return jsonify({"error": "Already recording"}), 400

    payload = request.get_json(silent=True) or {}

    if card is None:
        return jsonify({"error": "No capture card found"}), 400

    file_format = _normalize_file_format(payload.get("format", "aiff"))
    try:
        metadata = _normalize_recording_metadata(payload.get("metadata"))
        discogs_context = _normalize_discogs_context(payload.get("discogs_context"))
        rip = normalize_rip(payload.get("rip"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    try:
        filename, file_format = _recording_filename_from_request(
            payload, metadata, file_format
        )
    except (ValueError, OSError) as e:
        return jsonify({"error": str(e)}), 400

    requested_samplerate = int(payload.get("samplerate", samplerate or 48000))
    requested_bitdepth = int(payload.get("bitdepth", bitdepth or 16))

    if RECORD_ONLY_MODE and file_format == "wav":
        samplerate = requested_samplerate
        bitdepth = requested_bitdepth
        channels = _active_channel_count()
    else:
        engine_running = arecord_process and arecord_process.poll() is None
        settings_changed = (
            samplerate != requested_samplerate or bitdepth != requested_bitdepth
        )
        samplerate = requested_samplerate
        bitdepth = requested_bitdepth
        channels = _active_channel_count()
        if settings_changed or not engine_running:
            stop_continuous_audio_engine()
            init_continuous_audio_engine(samplerate, bitdepth)

    recording_path = _recordings_root_path() / filename
    metadata["rip"] = {**rip, **_capture_details_now()}
    if name:
        metadata["rip"].setdefault("interface", name[:120])
    try:
        _write_recording_metadata(recording_path, metadata, discogs_context)
    except OSError as e:
        _log(f"Failed to save recording metadata: {e}")
        return jsonify({"error": "Failed to save recording metadata"}), 500

    tags = file_tags({**metadata, "discogs": discogs_context})
    result = start_recording(filename, file_format=file_format, tags=tags)
    if result["status"] != "success":
        _recording_metadata_path(recording_path).unlink(missing_ok=True)
    status = "recording" if result["status"] == "success" else "error"
    code = 200 if status == "recording" else 500
    return jsonify({
        "status": status,
        "filename": filename,
        "recording_started_at": recording_started_at if status == "recording" else None,
        "recording_elapsed": _recording_elapsed(),
        **result,
    }), code


@app.route("/api/stop", methods=["POST"])
def api_stop():
    if not _recording_active() and wav_recorder is None and direct_record_process is None:
        return jsonify({"status": "error", "message": "No active recording found"}), 400

    result = stop_recording()
    code = 200 if result["status"] == "success" else 400
    return jsonify(result), code


@app.route("/api/input", methods=["GET"])
def api_get_input():
    global card, selector_numid, input_source
    if card is None:
        return jsonify({"error": "no capture card"}), 400

    if selector_numid is None:
        return jsonify({"source": None, "supported": False})

    # Always read live from the mixer — do not trust the in-memory cache alone.
    input_source = get_input_source(card, selector_numid)
    return jsonify({"source": input_source, "supported": True})


@app.route("/api/input", methods=["POST"])
def api_set_input():
    global card, selector_numid, input_source, samplerate, bitdepth
    if card is None:
        return jsonify({"error": "no capture card"}), 400

    if selector_numid is None:
        return jsonify({"error": "input selector not supported"}), 400

    if wav_recorder is not None:
        return jsonify({"error": "stop recording before changing input"}), 400

    payload = request.get_json(silent=True) or {}
    source = payload.get("source")
    if source not in ["Line", "IEC958 In"]:
        return jsonify({"error": "invalid source"}), 400

    try:
        set_input_source(card, selector_numid, source)
    except subprocess.CalledProcessError:
        return jsonify({"error": "failed to set mixer input source"}), 500

    # Restart arecord so the USB interface applies the new capture source.
    init_continuous_audio_engine(samplerate or 48000, bitdepth or 16)

    return jsonify({"status": "ok", "source": input_source})


@app.route("/api/caps")
def api_caps():
    global hwcaps

    if hwcaps["card"] is None:
        return jsonify({"error": "no card selected"}), 400

    return jsonify({
        "bitdepths": hwcaps["bitdepths"],
        "samplerates": hwcaps["samplerates"],
        "channels": hwcaps["channels"],
        "name": hwcaps["name"],
        "card": hwcaps["card"],
        "device": hwcaps["device"],
    })


@app.route("/api/warmup")
def api_warmup():
    """Pre-start capture at the UI's rate/depth so the first stream is not delayed."""
    if RECORD_ONLY_MODE and _recording_active():
        return jsonify({"ok": False, "reason": "recording"}), 409
    req_rate = request.args.get("samplerate", type=int) or 48000
    req_depth = request.args.get("bitdepth", type=int) or 24
    _ensure_monitor_engine(req_rate, req_depth)
    return jsonify({
        "ok": True,
        "samplerate": samplerate,
        "bitdepth": bitdepth,
        "running": bool(arecord_process and arecord_process.poll() is None),
    })


@app.route("/api/levels")
def api_levels():
    """Stream peak, RMS, and EBU R128 loudness of the capture as JSON events."""
    # Keep capture alive while the meter page is open.
    if not (RECORD_ONLY_MODE and _recording_active()):
        _ensure_monitor_engine(samplerate or 48000, bitdepth or 24)

    return Response(
        (f"data: {snapshot}\n\n" for snapshot in live_meter.watch()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@app.route("/api/levels/history")
def api_levels_history():
    """Return the short-term loudness of this session, so a new page has a full radar."""
    return jsonify(live_meter.history())


@app.route("/api/levels/reset", methods=["POST"])
def api_levels_reset():
    live_meter.reset()
    return jsonify({"status": "ok"})


@app.route("/api/sink_monitor", methods=["GET", "POST"])
def api_sink_monitor():
    """Enable/disable low-latency PipeWire sink playback at capture resolution."""
    if request.method == "GET":
        running = bool(
            sink_monitor_enabled
            and sink_monitor_proc is not None
            and sink_monitor_proc.poll() is None
        )
        return jsonify({
            "enabled": running,
            "sink": PIPEWIRE_SINK,
            "latency": PIPEWIRE_LATENCY,
        })

    payload = request.get_json(silent=True) or {}
    enabled = payload.get("enabled")
    if enabled is None:
        return jsonify({"error": "missing enabled"}), 400
    target = payload.get("sink")
    if enabled:
        req_rate = req_depth = None
        try:
            if "samplerate" in payload:
                req_rate = int(payload["samplerate"])
            if "bitdepth" in payload:
                req_depth = int(payload["bitdepth"])
        except (TypeError, ValueError):
            return jsonify({"error": "invalid samplerate/bitdepth"}), 400
        if req_rate or req_depth:
            _ensure_monitor_engine(req_rate, req_depth)
        result = start_sink_monitor(target=target)
        code = 200 if result.get("status") == "ok" else 500
        return jsonify(result), code

    return jsonify(stop_sink_monitor())


@app.route("/api/cards")
def api_cards():
    global selected_card, selected_device, selected_name

    cards_list = list_capture_cards()

    if len(cards_list) == 1:
        c = cards_list[0]
        selected_card = c["card"]
        selected_device = c["device"]
        selected_name = c["name"]
        set_card()

    return jsonify(cards_list)


@app.route("/api/select_card", methods=["POST"])
def api_select_card():
    global selected_card, selected_device, selected_name

    if _recording_active() or wav_recorder is not None:
        return jsonify({"error": "stop recording before changing the capture card"}), 409

    payload = request.get_json(silent=True) or {}
    if selected_card != payload.get("card"):
        selected_card = payload.get("card")
        selected_device = payload.get("device")

        for c in list_capture_cards():
            if c["card"] == selected_card and c["device"] == selected_device:
                selected_name = c["name"]

        set_card()

    return jsonify({"status": "ok"})


if __name__ == "__main__":
    init_card()
    if card is not None and device is not None:
        # Prefer 24-bit so the first UI stream does not restart arecord (slow on mobile).
        if selected_card is None:
            selected_card, selected_device, selected_name = card, device, name
            set_card()
        boot_depth = 24 if 24 in (hwcaps.get("bitdepths") or []) else 16
        init_continuous_audio_engine(48000, boot_depth)
    # threaded: status polls / API must work while a monitor stream is open
    app.run(host="0.0.0.0", port=5000, threaded=True)
