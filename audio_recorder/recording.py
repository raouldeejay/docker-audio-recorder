"""Recording filenames, PCM containers, and format helpers."""

import datetime
import math
import os
import re
import struct
import subprocess
import threading
from pathlib import Path

from audio_recorder.tags import ffmpeg_tag_args, write_tags

MAX_RECORDING_PATH_DEPTH = 8
MAX_RECORDING_SEGMENT_BYTES = 255

FILENAME_TEMPLATES = {
    "release": "[{artist} - ]{release_title}[ ({catalog_number}, {release_year})]",
    "release_track": (
        "[{artist} - ][{release_title}][ ({catalog_number}, {release_year})]"
        "/[{disc_number}-]{track_position}. [{track_artist} - ]{title}"
    ),
    "release_side": (
        "[{artist} - ][{release_title}][ ({catalog_number}, {release_year})]"
        "/{release_title} - Side {discogs_side}"
    ),
}


def generate_filename(ext="aiff"):
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    ext = (ext or "aiff").lstrip(".").lower()
    if ext == "aif":
        ext = "aiff"
    return f"recording_{ts}.{ext}"


def clean_recording_filename(filename, file_format):
    """Return a safe, canonical recording filename and its format."""
    if not isinstance(filename, str):
        raise ValueError("Filename must be a string")
    filename = filename.strip()
    if not filename:
        ext = "aiff" if file_format == "aiff" else file_format
        return generate_filename(ext), file_format

    lower = filename.lower()
    if lower.endswith(".aif"):
        filename = filename[:-4]
        file_format = "aiff"
    elif lower.endswith(".aiff"):
        filename = filename[:-5]
        file_format = "aiff"
    elif lower.endswith(".wav"):
        filename = filename[:-4]
        file_format = "wav"
    elif lower.endswith(".flac"):
        filename = filename[:-5]
        file_format = "flac"
    elif lower.endswith(".mp3"):
        filename = filename[:-4]
        file_format = "mp3"

    ext = "aiff" if file_format == "aiff" else file_format
    parts = [_clean_recording_path_segment(part) for part in re.split(r"[\\/]+", filename)]
    parts = [part for part in parts if part]
    if not parts:
        raise ValueError("Filename must contain at least one letter or number")
    if len(parts) > MAX_RECORDING_PATH_DEPTH:
        raise ValueError("Too many folder levels (maximum 7)")
    if any(
        len(part.encode("utf-8")) > MAX_RECORDING_SEGMENT_BYTES - len(ext.encode("utf-8")) - 1
        for part in parts
    ):
        raise ValueError("Filename is too long (maximum 255 characters per part)")

    return "/".join(parts[:-1] + [f"{parts[-1]}.{ext}"]), file_format


def _clean_recording_path_segment(segment):
    """Validate one portable recording path segment without changing its name."""
    segment = segment.strip()
    if not segment:
        return ""
    if segment in (".", ".."):
        raise ValueError("Filename must not contain path traversal")
    if any(ord(char) < 32 or ord(char) == 127 for char in segment):
        raise ValueError("Filename must not contain control characters")
    if "\x00" in segment:
        raise ValueError("Filename must not contain null characters")
    return segment


def render_recording_filename_template(template, metadata):
    """Render a safe relative path from a constrained metadata template.

    Placeholders use ``{field}``. A bracketed section, such as
    ``[ ({catalog_number}, {release_year})]``, is emitted only when every
    placeholder in that section has a non-empty value.
    """
    if not isinstance(template, str) or not template.strip():
        raise ValueError("Filename template is required")
    if not isinstance(metadata, dict):
        raise ValueError("Metadata must be an object")

    values = {}
    for key, value in metadata.items():
        if value is None:
            continue
        value = str(value).strip()
        if "/" in value or "\\" in value:
            raise ValueError(f"Metadata {key} must not contain path separators")
        if any(ord(char) < 32 or ord(char) == 127 for char in value):
            raise ValueError(f"Metadata {key} must not contain control characters")
        values[key] = value
    field_pattern = re.compile(r"\{([a-z_]+)\}")

    def replace_optional(match):
        section = match.group(1)
        fields = field_pattern.findall(section)
        if not fields:
            raise ValueError("Optional template sections must contain a placeholder")
        if any(not values.get(field) for field in fields):
            return ""
        return field_pattern.sub(lambda field: values[field.group(1)], section)

    rendered = re.sub(r"\[([^\[\]]*)\]", replace_optional, template)
    if "[" in rendered or "]" in rendered:
        raise ValueError("Filename template contains invalid optional sections")
    missing = [field for field in field_pattern.findall(rendered) if not values.get(field)]
    if missing:
        raise ValueError(f"Filename template requires metadata: {', '.join(sorted(set(missing)))}")
    rendered = field_pattern.sub(lambda field: values[field.group(1)], rendered)
    if "{" in rendered or "}" in rendered:
        raise ValueError("Filename template contains invalid placeholders")
    return rendered


def resolve_recording_path(relname, recordings_root):
    """Create parent folders under recordings_root and return a collision-free name."""
    root = os.path.realpath(recordings_root)
    parts = relname.split("/")
    current = root
    resolved = []
    for part in parts[:-1]:
        candidate, suffix = part, 0
        while os.path.exists(os.path.join(current, candidate)) and not os.path.isdir(
            os.path.join(current, candidate)
        ):
            suffix += 1
            candidate = f"{part}_{suffix}"
        current = os.path.join(current, candidate)
        resolved.append(candidate)
    if os.path.commonpath([root, os.path.realpath(current)]) != root:
        raise ValueError("Invalid recording path")
    os.makedirs(current, exist_ok=True)

    stem, ext = os.path.splitext(parts[-1])
    candidate, suffix = parts[-1], 0
    while os.path.exists(os.path.join(current, candidate)):
        suffix += 1
        candidate = f"{stem}_{suffix}{ext}"
    resolved.append(candidate)
    return "/".join(resolved)


def get_audio_formats(bitdepth):
    formats = {
        8: ("U8", "u8"),
        16: ("S16_LE", "s16le"),
        24: ("S24_3LE", "s24le"),
        32: ("S32_LE", "s32le"),
    }
    try:
        return formats[bitdepth]
    except KeyError as exc:
        raise ValueError(f"Unsupported bit depth: {bitdepth}") from exc


def normalize_file_format(fmt):
    fmt = (fmt or "aiff").strip().lower().lstrip(".")
    return fmt if fmt in {"aiff", "wav", "flac", "mp3"} else "aiff"


def wav_header(rate, channels, depth, data_bytes=0x7FFFF000):
    """Classic PCM WAV header (fmt=1)."""
    block_align = channels * (depth // 8)
    byte_rate = rate * block_align
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        36 + data_bytes,
        b"WAVE",
        b"fmt ",
        16,
        1,
        channels,
        rate,
        byte_rate,
        block_align,
        depth,
        b"data",
        data_bytes,
    )


def _pcm_le_to_be(pcm, depth):
    """Byte-swap little-endian capture PCM to big-endian AIFF PCM."""
    width = max(1, int(depth) // 8)
    if width == 1 or not pcm:
        return pcm
    out = bytearray(len(pcm))
    aligned = (len(pcm) // width) * width
    for lane in range(width):
        out[lane:aligned:width] = pcm[width - 1 - lane:aligned:width]
    if aligned < len(pcm):
        out[aligned:] = pcm[aligned:]
    return bytes(out)


def _aiff_rate_extended(sample_rate):
    """80-bit SANE/AIFF extended float for sample rate (big-endian)."""
    rate = float(sample_rate)
    if rate <= 0:
        return b"\x00" * 10
    exponent = int(math.floor(math.log(rate, 2)))
    mantissa = int(rate * (2.0 ** (63 - exponent)))
    exponent += 16383
    return struct.pack(">HQ", exponent & 0xFFFF, mantissa & 0xFFFFFFFFFFFFFFFF)


def _aiff_header(rate, channels, depth, data_bytes=0):
    """Classic AIFF FORM/COMM/SSND header for big-endian PCM."""
    channels = int(channels)
    depth = int(depth)
    block_align = channels * (depth // 8)
    frames = data_bytes // block_align if block_align else 0
    comm = struct.pack(">LHLH", 18, channels, frames, depth) + _aiff_rate_extended(rate)
    ssnd_data_size = 8 + data_bytes
    form_size = 4 + (4 + len(comm)) + (8 + ssnd_data_size)
    return (
        b"FORM"
        + struct.pack(">I", form_size)
        + b"AIFF"
        + b"COMM"
        + comm
        + b"SSND"
        + struct.pack(">III", ssnd_data_size, 0, 0)
    )


def _aiff_extended_to_rate(value):
    """Convert an 80-bit AIFF extended float sample rate to an integer."""
    exponent, mantissa = struct.unpack(">HQ", value)
    if not exponent or not mantissa:
        return 0
    sign = -1 if exponent & 0x8000 else 1
    exponent = (exponent & 0x7FFF) - 16383
    return round(sign * mantissa * (2 ** (exponent - 63)))


def convert_aiff_to_wav(source_path, target_path):
    """Convert uncompressed AIFF PCM to a seekable WAV file without FFmpeg."""
    source_path = Path(source_path)
    target_path = Path(target_path)

    with source_path.open("rb") as source:
        if source.read(4) != b"FORM":
            raise ValueError("Recording is not an AIFF file")
        source.read(4)
        if source.read(4) != b"AIFF":
            raise ValueError("Only uncompressed AIFF recordings are supported")

        comm = None
        sound_data_offset = None
        sound_data_bytes = None
        while True:
            chunk_id = source.read(4)
            if not chunk_id:
                break
            chunk_size_bytes = source.read(4)
            if len(chunk_size_bytes) != 4:
                raise ValueError("AIFF chunk is truncated")
            chunk_size = struct.unpack(">I", chunk_size_bytes)[0]
            chunk_start = source.tell()
            if chunk_id == b"COMM":
                comm = source.read(chunk_size)
            elif chunk_id == b"SSND":
                if chunk_size < 8:
                    raise ValueError("AIFF sound data is invalid")
                offset, _ = struct.unpack(">II", source.read(8))
                if offset > chunk_size - 8:
                    raise ValueError("AIFF sound data offset is invalid")
                sound_data_offset = source.tell() + offset
                sound_data_bytes = chunk_size - 8 - offset
            source.seek(chunk_start + chunk_size + (chunk_size % 2))
            if comm is not None and sound_data_offset is not None:
                break

        if comm is None or len(comm) < 18 or sound_data_offset is None:
            raise ValueError("AIFF recording is missing PCM data")
        channels, _, depth = struct.unpack(">H I H", comm[:8])
        rate = _aiff_extended_to_rate(comm[8:18])
        width = depth // 8
        if channels < 1 or width not in (1, 2, 3, 4) or rate < 1:
            raise ValueError("AIFF recording has unsupported PCM settings")
        if sound_data_bytes % (channels * width):
            raise ValueError("AIFF PCM data is not frame-aligned")

        target_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = target_path.with_name(f".{target_path.name}.tmp")
        with temporary.open("wb") as target:
            target.write(wav_header(rate, channels, depth, data_bytes=sound_data_bytes))
            source.seek(sound_data_offset)
            remaining = sound_data_bytes
            # Byte-swapping works on whole samples; 1 MiB would split 24-bit ones.
            frame_bytes = channels * width
            chunk_size = max(1, 1024 * 1024 // frame_bytes) * frame_bytes
            while remaining:
                chunk = source.read(min(chunk_size, remaining))
                if not chunk:
                    temporary.unlink(missing_ok=True)
                    raise ValueError("AIFF PCM data is truncated")
                target.write(_pcm_le_to_be(chunk, depth))
                remaining -= len(chunk)
        temporary.replace(target_path)
    return target_path


def _tag_finished_file(path, tags):
    """Write tags after the audio is safe on disk; return the error if that fails."""
    if not tags:
        return None
    try:
        write_tags(path, tags)
    except (OSError, ValueError) as e:
        return e
    return None


class WavRecorder:
    """Write capture PCM into a classic PCM WAV (fmt=1)."""

    format_name = "wav"
    tag_error = None

    def __init__(self, path, rate, channels, depth, tags=None):
        self.tags = tags
        self.path = path
        self.rate = int(rate)
        self.channels = int(channels)
        self.depth = int(depth)
        self.data_bytes = 0
        self._lock = threading.Lock()
        self._fh = open(path, "wb", buffering=1024 * 1024)
        self._fh.write(wav_header(self.rate, self.channels, self.depth, data_bytes=0))

    def write(self, pcm):
        if not pcm:
            return
        with self._lock:
            self._fh.write(pcm)
            self.data_bytes += len(pcm)

    def close(self):
        with self._lock:
            if self._fh.closed:
                return self.data_bytes
            self._fh.seek(0)
            self._fh.write(
                wav_header(self.rate, self.channels, self.depth, data_bytes=self.data_bytes)
            )
            self._fh.flush()
            self._fh.close()
            self.tag_error = _tag_finished_file(self.path, self.tags)
            return self.data_bytes


class AiffRecorder:
    """Write capture PCM as classic AIFF (big-endian PCM)."""

    format_name = "aiff"
    tag_error = None

    def __init__(self, path, rate, channels, depth, tags=None):
        self.tags = tags
        self.path = path
        self.rate = int(rate)
        self.channels = int(channels)
        self.depth = int(depth)
        self.data_bytes = 0
        self._lock = threading.Lock()
        self._fh = open(path, "wb", buffering=1024 * 1024)
        self._fh.write(_aiff_header(self.rate, self.channels, self.depth, data_bytes=0))

    def write(self, pcm):
        if not pcm:
            return
        converted = _pcm_le_to_be(pcm, self.depth)
        with self._lock:
            self._fh.write(converted)
            self.data_bytes += len(converted)

    def close(self):
        with self._lock:
            if self._fh.closed:
                return self.data_bytes
            self._fh.seek(0)
            self._fh.write(
                _aiff_header(self.rate, self.channels, self.depth, data_bytes=self.data_bytes)
            )
            self._fh.flush()
            self._fh.close()
            self.tag_error = _tag_finished_file(self.path, self.tags)
            return self.data_bytes


class FfmpegPcmRecorder:
    """Encode native capture PCM through FFmpeg."""

    format_name = "audio"
    codec_args = ()
    tag_error = None

    def __init__(self, path, rate, channels, depth, tags=None):
        self.path = path
        self.rate = int(rate)
        self.channels = int(channels)
        self.depth = int(depth)
        self.data_bytes = 0
        self._lock = threading.Lock()
        pcm_format = {8: "u8", 16: "s16le", 24: "s24le", 32: "s32le"}.get(self.depth)
        if pcm_format is None:
            raise ValueError(f"Unsupported bit depth: {self.depth}")
        self._proc = subprocess.Popen(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                pcm_format,
                "-ar",
                str(self.rate),
                "-ac",
                str(self.channels),
                "-i",
                "pipe:0",
                *self.codec_args,
                *ffmpeg_tag_args(tags or {}),
                "-y",
                path,
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            bufsize=0,
        )

    def write(self, pcm):
        if not pcm:
            return
        with self._lock:
            if self._proc.poll() is not None:
                raise RuntimeError("FLAC encoder stopped unexpectedly")
            self._proc.stdin.write(pcm)
            self.data_bytes += len(pcm)

    def close(self):
        with self._lock:
            if self._proc.stdin and not self._proc.stdin.closed:
                self._proc.stdin.close()
            return_code = self._proc.wait(timeout=30)
            error = ""
            if self._proc.stderr:
                if return_code:
                    error = self._proc.stderr.read().decode("utf-8", errors="replace").strip()
                self._proc.stderr.close()
            if return_code:
                raise RuntimeError(
                    f"{self.format_name.upper()} encoder failed: {error or return_code}"
                )
            return self.data_bytes


class FlacRecorder(FfmpegPcmRecorder):
    """Encode native capture PCM to lossless FLAC through FFmpeg."""

    format_name = "flac"
    codec_args = ("-c:a", "flac")


class Mp3Recorder(FfmpegPcmRecorder):
    """Encode native capture PCM to high-quality CBR MP3 through FFmpeg."""

    format_name = "mp3"
    codec_args = ("-c:a", "libmp3lame", "-b:a", "320k")
