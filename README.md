# Docker Audio Recorder

A containerized audio recording application designed for Raspberry Pi with a web interface for easy recording management.

## Features

- 🎤 **Audio Recording**: Record audio from connected audio interfaces on Raspberry Pi
- 🌐 **Web Interface**: User-friendly web UI to start/stop recordings and manage files
- 🐳 **Docker Container**: Fully containerized for easy deployment
- 📁 **File Management**: List and delete recordings directly from the web interface
- ⚙️ **Configurable**: Easy to customize audio settings and metadata

## Requirements

- Docker & Docker Compose
- Raspberry Pi (or any Linux system with audio interface)
- Audio input device connected to the system

## Quick Start

### 1. Clone the Repository

```bash
git clone https://github.com/raouldeejay/docker-audio-recorder.git
cd docker-audio-recorder
```

### 2. Build and Run

```bash
docker compose up --build
```

The web interface will be available at `http://localhost:5000`

### Interface and themes

The interface uses native browser controls styled with the open-source
[Shoelace](https://shoelace.style/) 2.20.1 light/dark theme tokens, vendored
in `static/vendor/shoelace`. The UI does not require browser internet access.
This is an intentional styling-only choice: the app does not load Shoelace web
components or a component runtime, and uses native controls plus accessible
inline SVGs when an icon-only action is needed.
The page follows the device light/dark preference by default; use the
**Theme** control in the header to persist a System, Light, or Dark preference.

### Interface structure

The responsive app shell has four destinations: **Recording** (recording and
meters), **Monitor** (quality selector and one play/stop control), **Library**
(a folder-based explorer for compact browsing, playback, downloads, renames,
and deletion of completed recordings), and **Settings**
(device, input, and recording format settings). On mobile, these are available through a
bottom navigation bar; desktop uses the same navigation above the content.
The title shows the Docker host machine name (for example, `rpi4` or `rpi5`)
from the read-only `/etc/hostname` mount. Set `HOST_MACHINE_NAME` to override
it when that mount is unavailable.

Optional title, artist, album, and year fields are stored in a validated JSON
sidecar next to each recording (`<recording>.aiff.json` or
`<recording>.wav.json`). Sidecars move with renamed recordings and are removed
when recordings are deleted.

Recording names preserve spaces, Unicode, and punctuation while still rejecting
path traversal. Choose a manual path or a metadata template: the built-in
release/track template groups a release in one folder and names each track from
release artist/title, catalogue number, year, disc, track, and artist metadata.
The metadata model also stores Discogs release and track IDs.

Set `DISCOGS_TOKEN` in the Compose environment for the optional Discogs release
search. The token stays server-side; without one, the app uses a cached,
20-request-per-minute anonymous fallback. Selecting a release and track fills
the recording metadata and release/track filename template.

For a release with multiple tracks on a side, select **Record a release side**:
the recording uses a release/side filename and retains the ordered Discogs
track list and durations in its sidecar. A one-track side automatically uses
full track metadata; **Record one track** does the same for any selected
track. These sidecars are a reversible plan for a future lossless split or
timing adjustment—the current recorder never splits or re-encodes capture
audio. Sides are detected only from lettered positions such as `A1`, `B2`, or a bare `A`;
numeric positions such as `2-03` are retained as multi-disc metadata.

AIFF and WAV are written as PCM directly from the shared capture router. FLAC
(lossless) and 320 kbps MP3 are encoded by FFmpeg from that same PCM stream.
The Library can also convert completed recordings to FLAC or MP3 while
retaining their metadata sidecar.

### Your records in Discogs search

With a personal `DISCOGS_TOKEN`, releases in your Discogs collection or inventory
come first in the search results, with an icon for **In collection**, **For sale**,
**Inventory draft**, or **Sold**, so a record can still be found quickly when you
rip it right after selling it. The inventory loads in the
background when the page opens and is refreshed every six hours.

### Discogs list

Choose the Discogs list where you keep your rips, and the app shows whether the
selected release is on it. The Discogs API can only read lists, so **Add on
Discogs** opens the release page, where you add it yourself. The app checks the
list again when you return. In the Library it also shows all recorded releases
that are not on the list yet.

### Discogs collection

With a personal `DISCOGS_TOKEN`, the app shows whether a release is in your
Discogs collection and in which folder: after you select it on the Recording
page, and under **Discogs** in the Library. From there you can add it, move your
copy to another folder, or create a folder such as "Ripped". Nothing changes on
Discogs until you press a button, a second copy needs confirmation, and the app
never removes anything. Anyone who can open the app can use these buttons.

### Rip details

**Rip details** on the Recording page stores who made the rip, the turntable,
cartridge, preamp, interface, and notes. They stay filled in for the next
recording, and presets can be shared by every browser that uses the app. The
date, sample rate, bit depth, and input are added automatically.

The details go into the metadata sidecar and, together with the title, artist,
release, processing history, and Discogs link, into the tags of the file itself.
**Your name is part of those tags, so anyone you share the file with can read it.**
Leave the field empty to keep it out.

Rip details can be changed later in the Library. That updates the sidecar only:
the recording and its own tags stay as they are, while copies, conversions, and
exported tracks made afterwards get the new details. Presets are stored in
`.rip-presets.json` in the recordings directory.

### Markers

Open **Markers** under the Library player to add split points at the playhead,
name them, and drag them on a zoomed waveform. Editing markers never changes
the audio.

**Find tracks** places a marker at each gap between tracks. It compares the
level with the music around it, so surface noise, rumble, and clicks in the gap
do not matter. For a side or release recorded with a Discogs reference, it also
uses the listed names and lengths: a gap near the expected time wins, and a
listed length is used where there is no clear gap. The first track starts where
sound is held for a few seconds, which skips the needle drop. If that start does
not fit the first listed length but another one does within 2 seconds, the other
start is used. An existing first marker
keeps its position. Check the result by ear, since segued tracks have no gap and
breaks within a track can look like one.

Markers are stored next to the recording as `<recording>.labels.txt`, which is
a standard Audacity label file. **Export Audacity labels** downloads it for
Audacity's *File > Import > Labels*, and labels edited in Audacity can be
imported back. No marker file format is shared with Ableton Live, so
Live has no marker import yet.

#### While recording

Press **Mark track start**, or the **M** key, when a track begins. With a Discogs
side or release, the button names the track it will mark; **Skip this track** goes
to the next one. The marker is placed half a second before you press, to allow for
reaction time, and counts recorded audio, so it fits the file exactly. **Undo last**
removes the latest marker. Every marker is saved at once in the same label file, and
can be moved in the Library afterwards.

If you listen through the browser monitor, you hear the record late. The page measures
that delay for the stream it is playing and moves the marker back by the same amount;
the current delay is shown next to the option to switch this off. Switch it off if you
listen to the turntable directly while the monitor is playing.

**Mark tracks automatically while recording** marks the start of the music and every
clear gap. A marker appears about 10 seconds into the next track, because the app first
checks that the music really continues. Markers you set yourself take priority, and with
a Discogs side or release it never adds more markers than there are tracks. Tracks that
run into each other have no gap to find.

### Click detection

Open **Clicks** under the Library player to find clicks and pops. Detection
only builds a list; it never changes audio.

- **Detect clicks** scans the whole recording at the chosen sensitivity.
  Scanning again replaces automatic results and keeps clicks marked by hand.
- Clicks that return every turn of the record (1.8 s at 33⅓ rpm, 1.333 s at
  45 rpm) are labelled as repeating, which points to a scratch. Weaker clicks in
  such a series are included at every sensitivity. The speed is worked out from
  the recording. Music at 133 or 180 BPM can repeat at the same interval.
- **Mark heard click**, or the **C** key, marks the most likely click in the
  second before you pressed it. Press again to mark the next most likely one.
- Step through the list, listen to each one, and use **Not a click** to remove
  mistakes. Short electronic percussion can look like a click.

Clicks are stored as `<recording>.clicks.txt`, also an Audacity label file.

### Click repair

**Create repaired copy** writes `<recording> (repaired)` next to the original.
The original is never changed, so it is always the backup: to undo a repair,
remove the click from the list and create a new copy, or delete the copy.

- Only repeating clicks, clicks you marked by hand, and clicks you approved with
  **Confirm click** are repaired. Other automatic results are left alone.
- **Listen repaired** plays the selected click after repair; **Listen** plays
  the original.
- Only samples inside those clicks are rebuilt, from the sound on both sides,
  and only on the damaged channel. All other samples stay identical.
- WAV, AIFF, and FLAC (16, 24, or 32-bit) are supported. MP3 is not, because it
  would have to be re-encoded completely.

### Live meters

The **Recording** view measures the input continuously, also without playing the
monitor:

- **dBFS bars**: peak (faded, with a hold line) and RMS over 300 ms (bright). A
  red outline means the input reached full scale since the last reset.
- **VU bars**: the same 300 ms average on a VU scale. 0 VU equals a sine wave at
  -18 dBFS; change the reference under **Meter settings**.
- **Radar**, laid out like the TC Electronic Clarity M:
  - The colours show short-term loudness (3 s) since the last reset, clockwise
    from 12 o'clock. The bright ring is the target: orange is above it, and light
    green, dark green, and blue are one, two, and three steps below. A step is
    6 LU by default.
  - The lights around it show momentary loudness (400 ms), with the target at
    12 o'clock. They turn from blue to green at 9 o'clock and orange above target.
  - **Peak** and **Loud** light up at the levels set under **Meter settings**.
  - Unlike the Clarity M, the radar never overwrites itself. After the first turn
    the circle keeps adapting to the running time, so it always shows the whole
    session, with the newest sound at 12 o'clock. The corners show the length of
    the first turn (then "All") and the running time.
- **Analyzer**: level per one-third-octave band from 20 Hz to 20 kHz, with the average
  since the start as an orange line. Point at a bar for its exact level. The filters
  meet the class 1 limits of IEC 61260-1:2014 for filter shape, effective bandwidth, and
  summation. This is not a certified instrument: the sound card and turntable are not
  part of that. Pink noise shows as a flat line. It runs only while it is visible.
- **Vectorscope**: mono is a vertical line and out of phase a horizontal one, with the
  correlation below it. The size follows the level, so quiet passages stay readable.

  Switch between the radar, analyzer, and vectorscope with the buttons above them. A
  window of at least 1180 pixels wide shows all three.
- **Figures**: short-term, integrated, highest short-term (loudness max), loudness
  range, peak to loudness, highest true peak, correlation, and the louder channel.

Set the input level by the **highest true peak**: keep it a few dB below 0 dBTP.
The figures reset when a recording starts, and with **Reset meters**. They keep
counting after the recording stops, so use **Loudness** in the Library for the
figures of a finished file. dBu is an
analogue level, so it only appears after you enter the dBu level at which your
interface reaches 0 dBFS.

### Library loudness

Open **Loudness** under the Library player and press **Measure loudness** for the
integrated loudness (LUFS), loudness range, and true peak. Enter a target to see
how much gain it needs and whether that would clip. **Go to highest peak** shows
what limits the level; on vinyl this is often a single click, which can be
repaired first. Measuring never changes the audio. The result is saved as
`<recording>.loudness.json`.

- **Create copy at target** writes `<recording> (-14 LUFS)` next to the original,
  which is never changed. WAV, AIFF, and FLAC keep their format; MP3 is not
  supported, because it would have to be re-encoded.
- **Create loudest clean copy** raises or lowers the level until the highest true
  peak is at -1 dBTP.
- If the target would clip, the app first shows how many samples would be cut off,
  in how many moments, and where the worst one is. It only continues after you
  approve that exact result.
- Each copy keeps a **history** in its metadata sidecar and, for loudness, a
  comment tag in the file: source, gain, loudness before and after, and clipped
  samples. Repaired copies get a history too. Clipped peaks cannot be restored
  from the copy, so keep the original.

### Track export

**Export tracks** writes one file per marker to a new folder named after the
recording. Each track runs to the next marker (or to the end of an imported
region label), and audio before the first marker is left out. The recording
itself is never changed, and exporting again creates a new folder.

AIFF, WAV, and FLAC tracks are cut on the exact sample without quality loss.
MP3 tracks are re-encoded at 320 kbps. Names, tags, and metadata sidecars come
from the marker labels and the saved Discogs track list.

### Playback policy

Only one Library recording can play at a time. Its player includes play/pause,
elapsed time, and a seekable progress bar. Starting Library playback suspends
the browser's live monitor stream and restores the same monitor quality when
the recording ends or is paused. This avoids competing audio output and
releases the live stream connection while it is not audible.

Navigation, theming, and monitor UI wiring are native ES modules in
`static/js/`; the streaming PCM implementation remains in the page while it is
incrementally extracted.

### Optional PipeWire sink monitor

The browser monitor works with the base configuration. To enable the optional
local PipeWire sink monitor, copy the host override and set its runtime path:

```bash
cp docker-compose.host.example.yml docker-compose.override.yml
export PIPEWIRE_RUNTIME_DIR="/run/user/$(id -u)"
docker compose up --build
```

`docker-compose.override.yml` is intentionally ignored because PipeWire socket
paths and sink names are host-specific.

### 3. Access the Web Interface

Open your browser and navigate to:
- Local: `http://localhost:5000`
- Remote (Raspberry Pi): `http://<raspberry-pi-ip>:5000`

## Usage

1. **Enter a filename** for your recording (optional - auto-generated if left blank)
2. **Click "Start Recording"** to begin capturing audio
3. **Click "Stop Recording"** to finish
4. **Manage recordings** in the "Recordings" section:
   - View file size and creation time
   - Delete recordings you no longer need

## Configuration

Edit `docker-compose.yml` to customize:

```yaml
environment:
  - AUDIO_DEVICE=default  # Change to specific audio device if needed
  - FLASK_ENV=production  # Set to 'development' for debug mode
```

## Audio Device Selection

To find available audio devices on your Raspberry Pi:

```bash
arecord -l  # List recording devices
```

Update the `AUDIO_DEVICE` in `docker-compose.yml` with your device (e.g., `hw:0,0`)

## Audio Settings

Modify audio recording settings in `app.py`:

```python
CHUNK = 1024          # Buffer size
FORMAT = pyaudio.paFloat32  # Audio format
CHANNELS = 2          # Number of channels (mono: 1, stereo: 2)
RATE = 44100          # Sample rate (Hz)
```

## Recordings Directory

Recordings are saved to `./recordings/` on the host machine. This directory is mounted as a volume in the container.

## Troubleshooting

### No Audio Input
- Verify audio device is connected
- Check device permissions: `ls -la /dev/snd/`
- Test recording with `arecord -D hw:0,0 test.wav`

### Permission Denied
- Ensure Docker has access to audio devices
- Add user to `audio` group: `sudo usermod -aG audio $USER`

### Web Interface Not Accessible
- Check if container is running: `docker-compose ps`
- Verify port binding: `docker-compose logs`

## Feature roadmap

- [x] Browse, play, download, and delete completed recordings in the **Library** view
- [x] Basic metadata support (title, artist, album, year)
- [x] FLAC recording (lossless compressed)
- [x] Discogs integration: look up a release and read metadata (artist, title, label, year, track list) to tag files and suggest folder/file names, similar to Kid3's Discogs import
- [x] Waveform display of the live input and finished recordings
- [x] Live loudness radar (EBU R128) with vertical peak, RMS, and VU meters
- [x] Vectorscope with stereo correlation in the live monitor
- [x] Real-time analyzer in one-third-octave bands, with filters that meet the class 1 limits of IEC 61260-1:2014
- [x] Switch between radar, analyzer and vectorscope, or see all three on a wide screen
- [x] Export tracks from markers, keeping the original recording
- [x] Click and pop detection, automatic and by hand while auditioning, kept as a reviewable list
- [x] Click repair of identified clicks only, into a separate copy; all other samples stay identical
- [x] Library markers with Audacity label import and export
- [ ] Marker export for Ableton Live (locators / warp markers)
- [x] Manual real-time split markers stored non-destructively, preserving every captured sample and allowing split points to be adjusted later
- [x] Waveform-assisted manual split-point selection for completed recordings
- [x] Suggested track splits from Discogs track durations, with manual adjustment before splitting
- [x] Suggested gap-based split points, tolerant of vinyl and tape surface noise rather than requiring digital silence
- [x] Convert completed Library recordings to FLAC or MP3
- [x] Loudness: maximize to a peak ceiling, or reach a target LUFS, always in a copy
  - [x] Measure integrated LUFS and true peak, and show the gain needed
  - [x] If the target would clip, show how much and continue only after approval
  - [x] Keep a history of processing steps and settings in the metadata sidecar and file tags; the untouched original makes every step reversible, including clipping
- [x] Show whether a release is in your Discogs collection, and add it or move it to a folder of your choice
- [x] Check recorded releases against a Discogs list, with a link to add missing ones by hand (the Discogs API can only read lists)
- [x] Show releases from your Discogs collection and inventory first in search results, marked with an icon
- [x] Link to the Discogs release in file tags and the Library
- [x] Rip details in metadata and file tags: who made the rip, the gear used (turntable, cartridge, preamp, interface), and notes, from reusable presets and together with the processing history
- [x] Automatic track markers while recording
- [x] Markers placed on what is heard, adjusted for the delay of the browser monitor
- [ ] Gaps between tracks: give a track its own end, so a long pause is left out of the export (label regions already work, but only from Audacity)
- [ ] Frequency over time in the live monitor: a scrolling spectrogram, with an optional 3D waterfall view of the same data
- [ ] Recording scheduling
- [ ] Audio playback in web interface
- [ ] Cloud storage integration
- [ ] For later consideration: optional restoration, always in a copy (see [AUDIO_RESTORATION.md](AUDIO_RESTORATION.md))
  - [ ] Rumble filter (high-pass, off by default)
  - [ ] Surface noise and hiss reduction with a noise profile from the lead-in
  - [ ] Crackle and long scratches, and better detection of quiet clicks
  - [ ] Hum removal and repair of clipped peaks
  - [ ] Bring back a file cleaned in another program as a linked copy
  - [ ] Off-centre pressings: detect the pitch swing that returns every turn, and correct it
- [ ] For later consideration: photos or video of the record from above, kept with the recording, to help identify damage and other imperfections (see [AUDIO_RESTORATION.md](AUDIO_RESTORATION.md))

## License

MIT License

## Author

raouldeejay
