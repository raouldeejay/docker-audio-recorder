# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Flask app that records from ALSA capture devices on a Raspberry Pi, with a live browser monitor and a recording library.

`AGENTS.md` and parts of `README.md` predate the current code. Where they disagree with this file (compose profiles, GitHub build context, "no tests", WAV-only recording, `AUDIO_DEVICE`, the PyAudio settings), trust the code. The `AUDIO_*.md` files are design blueprints (the loudness radar in `AUDIO_LOUDNESS_RADAR.md` was built differently), not descriptions of what is implemented.

## Commands

```bash
docker compose up --build      # build from the local tree and serve on :5000
docker compose logs -f         # app log (also at GET /api/logs)
arecord -l                     # list host capture devices
```

Source is copied into the image, not mounted, so every change (including templates and static files) needs a rebuild. Restarting the container interrupts any recording in progress.

Tests use `unittest` and need Flask and FFmpeg but no audio hardware. The app image has both, and mounting the tree tests local edits without a rebuild:

```bash
# All tests
docker run --rm -v "$PWD":/src:ro -w /src docker-audio-recorder python -m unittest tests.test_recording

# One test
docker run --rm -v "$PWD":/src:ro -w /src docker-audio-recorder \
  python -m unittest tests.test_recording.PcmRecorderTests.test_flac_recorder_encodes_capture_pcm
```

Outside Docker, set `RECORDINGS_ROOT` to a writable directory: importing `app` creates it, and the default `/app/recordings/` fails. Without a local `ffmpeg`, the FLAC and MP3 encoder tests error.

There is no linter, JS build step, or CI.

## Architecture

`app.py` holds the Flask routes, the capture engine, and all runtime state as module globals. `audio_recorder/` holds the parts that do not depend on that state: file recorders and filename rules (`recording.py`), ALSA output parsing (`hardware.py`), the Discogs client, and waveform peaks.

### Capture pipeline

ALSA `hw:` devices are exclusive, so one `arecord` process feeds everything. Never start a second one.

```
arecord → _capture_reader_loop → capture_byte_queue → _audio_router_loop
                                                        ├─ record_write_queue → _record_writer_loop → recorder → disk
                                                        ├─ PeakAccumulator (live + recording waveforms)
                                                        ├─ sink_pcm_queue → PipeWire sink (optional)
                                                        ├─ one deque per HTTP monitor client
                                                        └─ LiveMeter → FFmpeg → levels, LUFS, true peak
```

- The recording path uses unbounded queues and must never drop data. Monitor paths use bounded deques that drop old chunks.
- The reader thread only drains the pipe. Slow work there causes ALSA overruns, which are audible in recordings.
- The router thread also feeds the recorder, so keep work in it far below real time (no per-sample Python loops): a backlog there is lost when recording stops. Monitor fan-out errors are caught there so they cannot stop recording.
- The router realigns chunks to whole frames, which matters for packed 24-bit PCM (`S24_3LE`). It counts every captured frame, and monitor queues hold `(captured frame, PCM)`, so a position in any stream can be traced back to the recording. Each chunk travels with the `arecord` process that captured it, because the format globals can already describe the next process.
- A write error stops the recording and is reported as `recording_error` in `/api/status`.

`LiveMeter` (`audio_recorder/live_meter.py`) runs FFmpeg at low priority on its own bounded queue, only while a page is watching or a recording runs, and restarts at the start of a recording so the figures describe that recording. `/api/levels` streams every meter value in one SSE connection; `static/js/meters.js` draws them. The radar history keeps the whole session by merging neighbouring points; `LiveMeter._add_point` and `addPoint` in `meters.js` must stay identical. Keep level calculations out of the router.

The analyzer runs in the browser on `/stream16.wav` (`static/js/spectrum.js`), only while it is visible. Its filters (`static/js/bands.js`) must keep meeting IEC 61260-1:2014 class 1; after any change run `node tests/third_octave.mjs`.

### Engine lifecycle

Changing sample rate, bit depth, or input restarts `arecord`. `engine_lock` serializes restarts against recording start, and `init_continuous_audio_engine()` will not restart a running capture during a recording. Go through it or `_ensure_monitor_engine()`, not `_init_engine_unlocked()`.

`RECORD_ONLY_MODE` is a hard-coded debug switch (off) that records WAV with a standalone `arecord` and disables monitoring. Recording functions branch on it.

### Recording formats

WAV and AIFF are written directly in Python (AIFF is byte-swapped to big-endian). FLAC and MP3 pipe the same PCM through FFmpeg. AIFF is the default.

A new format needs changes in `normalize_file_format`, `clean_recording_filename`, a recorder class, `start_recording`, and `RECORDING_MEDIA_TYPES`, plus `CONVERSION_FORMATS` if the Library should convert to it.

### Library and sidecars

The filesystem is the only store; there is no database. Each recording can have sibling files. `RECORDING_SIDECARS` in `app.py` lists them so rename, convert, and delete keep them together:

- `<recording>.json`: user metadata plus optional Discogs release/side context. Written before recording starts and removed if the start fails. Its `rip` object (`audio_recorder/rip.py`) mixes fields a person fills in with capture settings that only the recorder may set.
- `<recording>.waveform.json`: peaks saved when recording stops. Generated on first view for older files, but never during a recording.
- `<recording>.labels.txt`: markers, stored directly as an Audacity label file (`audio_recorder/markers.py`). Neither Audacity nor Ableton Live is known to read markers embedded in WAV or AIFF.
- `<recording>.loudness.json`: EBU R128 measurement, ignored when the file size or modification time no longer matches.
- `<recording>.clicks.txt`: detected clicks in the same label format, labelled `auto <dB>`, `confirmed <dB>`, or `manual <dB>`, plus ` 33rpm` or ` 45rpm` when the click returns every turn of the record. A new scan replaces only the `auto` ones.

`/api/recording/markers` writes the label file of the active recording; `/api/recordings/markers` refuses it. Live positions come from the frames in `recording_waveform`, never from wall time. When the page plays a monitor, it sends how much of that stream was heard and `StreamPosition` (`audio_recorder/monitor_position.py`) maps it back, so network and buffer delay need no estimate.

`AutoMarker` (`audio_recorder/auto_markers.py`) marks tracks during a recording with `LiveGaps` on its own queue and FFmpeg process. It stops when audio was missed, because later positions would be wrong. Its on/off setting is in `.recorder-settings.json` in the recordings root.

Click detection (`audio_recorder/clicks.py`) only locates clicks; repair (`audio_recorder/repair.py`) must never touch samples outside the listed regions, and never writes to the source recording. Unconfirmed `auto` clicks are repaired only when they repeat every turn (`_repairable`). It works on 1 ms block peaks because pure Python cannot visit every sample of a side on a Pi. When changing `find_scratches`, compare 1.8 s and 1.333 s with unrelated intervals on real recordings: four beats at 133 or 180 BPM last exactly one turn.

Loudness copies (`audio_recorder/gain.py`) apply one gain and cut at full scale. The server refuses to clip unless the request repeats the exact number of clipped samples it reported. Processed copies append a step to `history` in the metadata sidecar; use `_processed_copy_paths()` and `_finish_processed_copy()` for new kinds of processing.

File tags are always built from the sidecar with `file_tags()` (`audio_recorder/tags.py`); use `_recording_tags()` for any new kind of output file. `write_tags()` adds them to WAV and AIFF behind the audio without rewriting it, so a tagging failure can never damage a recording. Never retag an existing recording: editing its details changes only the sidecar.

Track suggestions (`audio_recorder/gaps.py`) judge gaps against nearby music and their own noise floor, because vinyl gaps are never silent. Listed Discogs lengths can be off by 50 seconds, so `confirm_start` lets one move the first track only on a near-exact match. Check changes against real recordings, not only synthetic tests.

Track export (`audio_recorder/splitting.py`) reads the source once in a single FFmpeg run and cuts by sample number, so lossless tracks stay bit-identical. It builds in a hidden `.split-*` folder and renames it when finished.

Resolve client-supplied paths to existing recordings with `_recording_library_path()`, which blocks traversal and symlinks. New names go through `clean_recording_filename()` and `resolve_recording_path()`.

AIFF is converted to WAV for browser playback and kept in a size-limited cache outside the recordings directory.

### Discogs

All requests go through the server so `DISCOGS_TOKEN` never reaches the browser. Without a token, lookups are cached and limited to 20 per minute.

Collection routes change the token owner's real account. Test them only against `tests/fake_discogs.py` (set `DISCOGS_API_URL`), never with a real token. A collection copy is in exactly one folder, and adding always creates another copy, so the server compares `known_copies` first. The API answers `Allow: GET` for lists, so they cannot be changed. The inventory is loaded slowly in a background thread to stay within 60 requests per minute.

### Frontend

The UI is split between a large inline script in `templates/index.html` (PCM streaming, recording controls, Discogs) and ES modules in `static/js/` (navigation, theme, library, monitor controls, waveform drawing). They communicate through `window.*` functions such as `isMonitorActive`, `switchQuality`, and `suspendMonitorForLibraryPlayback`, so check both sides when renaming.

- The "Studio" monitor plays `/stream.wav` through a Web Audio jitter buffer. It uses AudioWorklet, with a ScriptProcessor fallback because AudioWorklet is unavailable over plain HTTP. The worklet code is built with `toString()`, so it must stay self-contained.
- The "Low bandwidth" monitor plays `/low_stream.aac` in a plain `<audio>` element, which iOS needs for background audio. The UI does not use `/stream16.wav`.
- The recording timer and waveform come from the frames written to the file (`recording_elapsed`, `/api/waveform/recording`). `/api/waveform/live` is the rolling monitor view and includes audio from before the recording.
- Module URLs carry a `?v=` cache-busting string. When changing a module, update it everywhere it appears in `index.html` and `static/js/`.
- Library playback suspends the live monitor and resumes it afterwards.
- Shoelace is vendored for its CSS theme tokens only. Use native controls, and do not add its components or any CDN dependency: the UI must work without internet access.

## Host-specific configuration

The PipeWire sink monitor needs `docker-compose.override.yml`, copied from `docker-compose.host.example.yml`. The override is gitignored because socket paths and sink names differ per host.
