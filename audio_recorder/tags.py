"""Build file tags from the metadata sidecar, and write them into WAV and AIFF."""

import os

DISCOGS_RELEASE_URL = "https://www.discogs.com/release/"
TAGS = {
    "title": "title",
    "track_artist": "artist",
    "artist": "album_artist",
    "release_title": "album",
    "release_year": "date",
    "track_position": "track",
    "disc_number": "disc",
}
ID3_FRAMES = {
    "title": b"TIT2",
    "artist": b"TPE1",
    "album_artist": b"TPE2",
    "album": b"TALB",
    "date": b"TDRC",
    "track": b"TRCK",
    "disc": b"TPOS",
    "encoded_by": b"TENC",
    "comment": b"COMM",
}
INFO_CHUNKS = {
    "title": b"INAM",
    "artist": b"IART",
    "album": b"IPRD",
    "date": b"ICRD",
    "track": b"IPRT",
    "encoded_by": b"ITCH",
    "comment": b"ICMT",
}


def discogs_url(metadata):
    """Return the public Discogs page of the release, or an empty string."""
    release_id = metadata.get("discogs_release_id") or (metadata.get("discogs") or {}).get("release_id")
    release_id = str(release_id or "")
    if release_id.isascii() and release_id.isdigit():
        return DISCOGS_RELEASE_URL + release_id
    return ""


def describe_step(step):
    """Describe one processing step for people reading the file's tags."""
    if step.get("action") == "loudness":
        text = f"Loudness {step['gain_db']:+.2f} dB from {step['source']}"
        if step.get("clipped_samples"):
            text += f", {step['clipped_samples']} samples clipped"
        return text
    if step.get("action") == "repair":
        return f"{step['clicks']} clicks repaired from {step['source']}"
    return f"{step.get('action', 'Processed')} from {step.get('source', 'unknown')}"


def file_tags(metadata, history=()):
    """Return tags for a file, using only names that every format can hold."""
    tags = {tag: metadata.get(field) for field, tag in TAGS.items()}
    tags["artist"] = tags["artist"] or tags["album_artist"]
    tags["album"] = tags["album"] or metadata.get("album")
    tags["date"] = tags["date"] or metadata.get("year")

    rip = metadata.get("rip") or {}
    tags["encoded_by"] = rip.get("by")
    comment = []
    ripped = [f"by {rip['by']}"] if rip.get("by") else []
    if rip.get("date"):
        ripped.append(f"on {rip['date'][:10]}")
    if ripped:
        comment.append("Ripped " + " ".join(ripped))
    for field in ("turntable", "cartridge", "preamp", "interface"):
        if rip.get(field):
            comment.append(f"{field.capitalize()}: {rip[field]}")
    if rip.get("sample_rate") and rip.get("bit_depth"):
        source = f"Captured at {rip['sample_rate'] / 1000:g} kHz, {rip['bit_depth']}-bit"
        comment.append(source + (f", {rip['input']} input" if rip.get("input") else ""))
    if rip.get("notes"):
        comment.append(rip["notes"])
    comment += [describe_step(step) for step in history]
    comment.append(discogs_url(metadata))
    tags["comment"] = "; ".join(part for part in comment if part)
    tags = {tag: _plain(value) for tag, value in tags.items() if value}
    return {tag: value for tag, value in tags.items() if value}


def ffmpeg_tag_args(tags):
    return [arg for tag, value in tags.items() for arg in ("-metadata", f"{tag}={value}")]


def write_tags(path, tags):
    """Replace the tags of a finished WAV or AIFF file.

    Tags go after the audio, and the audio itself is never rewritten.
    """
    with open(path, "r+b") as handle:
        header = handle.read(12)
        if header[:4] == b"RIFF" and header[8:] == b"WAVE":
            order, new = "little", _info_chunk(tags)
        elif header[:4] == b"FORM" and header[8:] in (b"AIFF", b"AIFC"):
            order, new = "big", _id3_chunk(tags)
        else:
            raise ValueError("Tags can only be written to WAV and AIFF files")
        file_size = os.fstat(handle.fileno()).st_size
        audio_end, outdated, kept = None, [], []
        position = 12
        while position + 8 <= file_size:
            handle.seek(position)
            name = handle.read(4)
            size = int.from_bytes(handle.read(4), order)
            end = position + 8 + size
            if end > file_size:
                raise ValueError("The file is incomplete")
            is_tag = name.lower() == b"id3 " or (name == b"LIST" and handle.read(4) == b"INFO")
            if name in (b"data", b"SSND"):
                audio_end = end
            elif is_tag and audio_end is None:
                outdated.append(position)
            elif audio_end is not None and not is_tag:
                handle.seek(position)
                kept.append(_padded(handle.read(8 + size)))
            position = end + size % 2
        if audio_end is None:
            raise ValueError("The file has no audio")

        trailer = b"\0" * (audio_end % 2) + b"".join(kept) + new
        if audio_end + len(trailer) - 8 > 0xFFFFFFFF:
            raise ValueError("The file is too large for tags")
        try:
            handle.seek(audio_end)
            handle.write(trailer)
            handle.flush()
        except OSError:
            # A full disk must not leave a damaged file behind.
            handle.truncate(audio_end)
            _write_size(handle, audio_end, order)
            raise
        handle.truncate(audio_end + len(trailer))
        for position in outdated:  # tags before the audio cannot be removed in place
            handle.seek(position)
            handle.write(b"JUNK")
        _write_size(handle, audio_end + len(trailer), order)


def _write_size(handle, file_size, order):
    handle.seek(4)
    handle.write((file_size - 8).to_bytes(4, order))
    handle.flush()


def _info_chunk(tags):
    """Return a WAV LIST INFO chunk."""
    body = b""
    for tag, name in INFO_CHUNKS.items():
        if tags.get(tag):
            text = tags[tag].encode("utf-8") + b"\0"
            body += _padded(name + len(text).to_bytes(4, "little") + text)
    if not body:
        return b""
    return b"LIST" + (4 + len(body)).to_bytes(4, "little") + b"INFO" + body


def _id3_chunk(tags):
    """Return an AIFF chunk with an ID3v2.4 tag."""
    frames = b""
    for tag, name in ID3_FRAMES.items():
        if tags.get(tag):
            text = b"\x03" + (b"eng\0" if tag == "comment" else b"") + tags[tag].encode("utf-8")
            frames += name + _syncsafe(len(text)) + b"\0\0" + text
    if not frames:
        return b""
    tag = b"ID3\x04\0\0" + _syncsafe(len(frames)) + frames
    return _padded(b"ID3 " + len(tag).to_bytes(4, "big") + tag)


def _syncsafe(number):
    return bytes((number >> shift) & 0x7F for shift in (21, 14, 7, 0))


def _padded(chunk):
    return chunk + b"\0" * (len(chunk) % 2)


def _plain(value):
    """Return text on one line, without characters that tags cannot hold."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(value)).split())
