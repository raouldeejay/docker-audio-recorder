"""Plan and write separate track files from a marked recording."""

import json
import re
import subprocess

from audio_recorder.discogs import DiscogsClient

MAX_TITLE_BYTES = 180
# Lossless sources are written with their own codec, so samples stay identical.
LOSSY_ENCODERS = {"mp3": ("libmp3lame", "-b:a", "320k")}
TAGS = {
    "title": "title",
    "track_artist": "artist",
    "artist": "album_artist",
    "release_title": "album",
    "release_year": "date",
    "track_position": "track",
    "disc_number": "disc",
}


def plan_sections(markers, duration):
    """Return (start, end, label) per marker; end is None for the end of the file.

    A point marker runs to the next marker, a region marker to its own end.
    """
    usable = [marker for marker in markers if marker["start"] < duration]
    if not usable:
        raise ValueError("Add at least one marker before exporting tracks")
    sections = []
    for index, marker in enumerate(usable):
        end = usable[index + 1]["start"] if index + 1 < len(usable) else None
        if marker["end"] > marker["start"]:
            end = marker["end"] if marker["end"] < duration else None
        if end is not None and end - marker["start"] < 0.001:
            raise ValueError(f"Markers {index + 1} and {index + 2} are at the same position")
        sections.append((marker["start"], end, marker["label"]))
    return sections


def plan_tracks(sections, metadata):
    """Add a filename stem and sidecar metadata to every section."""
    discogs = metadata.get("discogs") or {}
    listed = list(discogs.get("tracks", []))
    # With one marker per listed track, order is enough even if labels were edited.
    by_order = len(listed) == len(sections)
    release = {
        key: value for key, value in metadata.items()
        if key not in ("title", "track_artist", "track_position", "discogs", "discogs_track_id")
    }
    planned = []
    for number, (start, end, label) in enumerate(sections, start=1):
        if by_order:
            source = listed[number - 1]
        else:
            source = next(
                (track for track in listed if label and track["title"].casefold() == label.casefold()),
                None,
            )
            if source:
                listed.remove(source)
        title = label or (source or {}).get("title") or f"Track {number:02d}"
        track = {**release, "title": title, "track_position": str(number)}
        prefix = f"{number:02d}"
        if source:
            position = source.get("position", "")
            _, medium, sequence = DiscogsClient._track_position(position)
            # Same fields as recording this track on its own.
            track["track_position"] = str(sequence or position or number)
            track["discogs_side"] = source.get("side", "")
            track["disc_number"] = medium
            track["track_artist"] = source.get("artist", "")
            track["discogs_track_id"] = f"{discogs['release_id']}:{position}"
            track["discogs"] = {
                **discogs, "mode": "track", "side": source.get("side", ""), "tracks": [source],
            }
            prefix = position or prefix
        artist = track.get("track_artist", "")
        name = title
        if artist and artist != metadata.get("artist"):
            name = f"{artist} - {title}"
        planned.append({
            "start": start,
            "end": end,
            "stem": f"{_filename_text(prefix)}. {_filename_text(name)}",
            "metadata": {key: value for key, value in track.items() if value},
        })
    # Release order can repeat positions; filenames must not collide.
    stems = [track["stem"].casefold() for track in planned]
    if len(set(stems)) < len(stems):
        for number, track in enumerate(planned, start=1):
            track["stem"] = f"{number:02d} - {track['stem']}"
    return planned


def probe_audio(path):
    """Return codec, sample rate, and duration of a recording."""
    try:
        result = subprocess.run(
            [
                "ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                "stream=codec_name,sample_rate:format=duration", "-of", "json", str(path),
            ],
            capture_output=True, text=True, timeout=30, check=True,
        )
        data = json.loads(result.stdout)
        stream = data["streams"][0]
        return stream["codec_name"], int(stream["sample_rate"]), float(data["format"]["duration"])
    except (OSError, subprocess.SubprocessError, ValueError, LookupError) as e:
        raise RuntimeError(f"Could not read audio: {e}") from e


def export_command(recording, folder, tracks, codec, rate):
    """Build one FFmpeg run that reads the source once and writes every track."""
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", str(recording)]
    for track in tracks:
        section = f"atrim=start_sample={round(track['start'] * rate)}"
        if track["end"] is not None:
            section += f":end_sample={round(track['end'] * rate)}"
        command += ["-map", "0:a:0", "-map_metadata", "-1", "-af", f"{section},asetpts=PTS-STARTPTS"]
        command += ["-c:a", *LOSSY_ENCODERS.get(codec, (codec,))]
        for field, tag in TAGS.items():
            if track["metadata"].get(field):
                command += ["-metadata", f"{tag}={track['metadata'][field]}"]
        if recording.suffix.lower() in (".aif", ".aiff"):
            command += ["-write_id3v2", "1"]
        command.append(str(folder / f"{track['stem']}{recording.suffix}"))
    return command


def _filename_text(text):
    """Make free text safe as part of one path segment."""
    text = re.sub(r"[\\/]+", "-", text)
    text = "".join(char if char.isprintable() else " " for char in text).strip()
    return text.encode("utf-8")[:MAX_TITLE_BYTES].decode("utf-8", errors="ignore").strip() or "Track"
