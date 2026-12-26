# Audio restoration: reference for optional features

**Status: for later consideration.** Nothing here is scheduled. This file collects what is
worth knowing before building more declicking and denoising, and how it relates to what the
recorder already does. The starting points were two Gemini outlines: a NumPy/SciPy pipeline,
and a C++ or Rust engine for a 2 GB Raspberry Pi 4.

## Order of processing

1. **Rumble** (high-pass)
2. **Clicks and pops**, then dense **crackle**
3. **Hum** (50 Hz and harmonics)
4. **Surface noise and hiss** (broadband)
5. **Loudness**, always last

Clicks go before hiss: spectral denoising smears a click into a longer artefact that is
harder to repair.

## What already exists

| Step | Status |
|---|---|
| Click detection | Built (`audio_recorder/clicks.py`), including clicks that return every turn at 33⅓ and 45 rpm |
| Click repair | Built (`audio_recorder/repair.py`): autoregressive interpolation (Janssen, 1986) of listed clicks only |
| Loudness | Built (`audio_recorder/gain.py`) |
| Rumble, hum, crackle, surface noise | Not built |

## Rules for anything new

- Write a processed copy with `_processed_copy_paths()` and `_finish_processed_copy()`; never change the original.
- Record every step and its settings in `history`.
- Offer a short before/after preview first. Clicks stay limited to identified ones.
- Rumble, hum and noise reduction change every sample. Keep them separate from click repair,
  which guarantees that all other samples stay identical.
- Never run during a recording. Measure speed on a Pi 4 with a full 96 kHz side.

## Options

### Rumble: high-pass around 20–30 Hz

FFmpeg `highpass` works on a stream, but shifts phase around the cutoff. The outline
suggests a zero-phase Butterworth filter (`filtfilt`, 28 Hz, order 4), which filters
forwards and backwards. That doubles the attenuation, so the cutoff itself ends up at
−6 dB, and it needs the whole side in memory as floating point: about 2.3 GB for
25 minutes of 96 kHz stereo, before temporary copies. On a Pi, process it in overlapping
blocks. Bass-heavy 12-inch records can have real content near 30 Hz, so make the cutoff
adjustable and off by default.

### Better click detection

- **Prediction error:** fit an autoregressive model to a short window and flag samples whose
  error exceeds `k` × the median absolute deviation (`k` = 6–10), plus a few samples on both sides.
- **Mid and side:** damage is often stronger in the side signal (L − R), while drums and
  vocals are mostly in the middle. The current detector already uses the difference between channels.
- **Long scratches (over about 5 ms):** autoregressive interpolation fades to nothing over long
  gaps. Interpolating in the spectrum from neighbouring frames is the usual alternative.

**Do not copy the outline's detector as it is.** It computes the prediction error with
`np.convolve(..., mode="same")`, which shifts the result by half the model order: 8 samples
at order 16, more than its margin of 3. In a test with 200 planted single-sample clicks it
left out the damaged sample 107 times; `np.convolve(...)[:len(frame)]` included it all 200
times. The first `order` errors of each frame must then be ignored.

### Surface noise and hiss

| FFmpeg filter | Method | Notes |
|---|---|---|
| `afftdn` | Spectral, with a noise profile | Has a `vinyl` noise type; `nr` 12 dB by default. First choice to try. |
| `anlmdn` | Non-local means | Default strength is close to zero; expected to be slower |
| `afwtdn` | Wavelets | Can learn a noise profile (`profile`, `adaptive`) |
| `arnndn` | Neural network | Made for speech; not suitable for music |

These are all in the current image, so they need no new dependency. Test values around
3–6 dB before stronger ones.

The outline proposes its own Wiener filter with decision-directed smoothing
(Ephraim–Malah), which avoids the metallic chirping of plain spectral subtraction. Take the
noise profile from the lead-in, which `gaps.py` can already locate, or from the quietest
moments in each frequency band. It would have to run in blocks: a full side as one
spectrogram does not fit in the Pi's memory.

### Hum

Narrow `bandreject` filters at 50 Hz and a few harmonics. Only useful with an actual ground
loop, and fixing the wiring is better.

### Clipping

FFmpeg `adeclip` rebuilds clipped peaks from the surrounding audio. This is a guess at what
was lost; recording at a lower level is better.

### Off-centre pressings

When the hole is not in the middle of the groove spiral, the pitch rises and falls once per
turn: 0.556 Hz at 33⅓ rpm, 0.75 Hz at 45 rpm. The deviation is roughly the offset divided by
the groove radius, so it grows towards the label:

| Offset | Outer groove (146 mm) | Inner groove (60 mm) |
|---|---|---|
| 0.2 mm | ±0.14% (2 cents) | ±0.33% (6 cents) |
| 0.5 mm | ±0.34% (6 cents) | ±0.83% (14 cents) |
| 1.0 mm | ±0.68% (12 cents) | ±1.67% (29 cents) |

- **Detection:** follow the pitch of steady tones over time and look for a swing at exactly the
  rotation rate, with a stable phase and a depth that grows as expected. Vibrato and turntable
  wow have other rates or no fixed phase. Percussive music without steady tones may give no
  usable result, so report how certain it is.
- **Correction:** resample with a smoothly varying speed that cancels the fitted swing. Fit
  one offset and phase for the whole side instead of following the measured pitch, which would
  also flatten the music. This changes every sample and shifts marker and click positions
  slightly, so it belongs in a copy, after click repair, with those positions mapped along.
- **At the source:** re-centring the record on the platter before recording is better.
- A warped record also changes pitch, sometimes twice per turn or irregularly. Treat it separately.

### External tools

- [Gtk Wave Cleaner](https://github.com/audioquality/gwc): declick and denoise for vinyl, desktop program, GPL.
- iZotope RX and similar: export, clean elsewhere, and bring the result back as a linked copy.

## Photos or video from above

For later consideration: pictures of the record, kept as sidecars of the recording.

- **Documentation** is the simple first step: add photos to a recording and view them in the Library.
- **Linking damage to sound:** the time of a click modulo 1.8 s (33⅓ rpm) or 1.333 s (45 rpm)
  gives its angle on the record. Its radius follows roughly from the track positions, which are
  visible as bands. A scratch in the photo could then point to a range of clicks to look for,
  and the reverse. This needs one reference: a click that can be recognised in the picture, or
  video that shows the turntable at a known moment in the recording.
- **Off-centre pressings:** video from a fixed camera shows the grooves or the tonearm swinging
  once per turn, which could confirm the offset measured in the audio.
- **Limits:** light at a low angle shows scratches best, and reflections and dust look similar.
  Visible marks are often inaudible, so a picture may suggest where to look but must never
  add clicks to the repair list by itself.
- Image analysis would need a new dependency. Never process images during a recording.

## A compiled engine for the Pi 4

The second outline proposes one C++17 or Rust library with two thin wrappers: a real-time
one and an offline one. The offline wrapper is the part that fits this recorder. It could be
called like FFmpeg is now, as a separate low-priority process.

| Stage | Proposal | Assessment |
|---|---|---|
| Rumble | Fourth-order cascaded biquads at 28 Hz; forwards and backwards offline | Good and cheap |
| Clicks | Adaptive prediction (NLMS or RLS, order 12–16): freeze the filter at a click, extrapolate 5–30 samples, crossfade over 8 | Useful for real-time and for detection. For repair, the current method is preferable: it uses the sound on both sides of a click instead of only what came before. |
| Hiss | FFT of 1024 (48 kHz) or 2048 (96 kHz) with 50% Hann overlap, noise floor from Martin's minimum statistics over about 1.5 s | Good: needs no separate noise sample. Try `afftdn` first, since it is already there. |

Worth keeping:

- Read, process and write in blocks (`libsndfile`); the outline aims for under 30 MB of memory.
- Allocate buffers and FFT plans once. FFTW (`fftw3f`) or PFFFT both support NEON. FFTW is GPL,
  PFFFT has a BSD-style licence, which fits this project's MIT licence better.
- Process mid and side, with a slightly lower click threshold on the side.

Points to correct for this recorder:

- **Compiler flags:** this Pi runs a 64-bit system, where `-mfpu=neon-fp-armv8` does not exist
  and NEON is always on. Use `-O3 -mcpu=cortex-a72`. Leave out `-ffast-math` where exact,
  repeatable results or NaN checks matter.
- **Real-time input:** the ALSA device is exclusive. A real-time engine must take its audio from
  the router, never open the device itself, and never sit in the recording path.
- **`isolcpus`** takes a core away from everything else on this Pi, including the other
  containers. Low priority has been enough so far.
- **Using all four cores** offline would compete with those containers too. Limit it to one or two.

## Dependencies

NumPy and SciPy are not in the image. They would allow per-sample detection, which pure
Python is too slow for on a Pi. Check the image size and build time before adding them.

## Further reading

- S. Godsill and P. Rayner, *Digital Audio Restoration*: the standard work on
  autoregressive click detection and interpolation. [About the book](https://sigproc.eng.cam.ac.uk/Main/SJGSpringer)
- A. Janssen, R. Veldhuis and L. Vries (1986), on adaptive interpolation of lost samples: the current repair method.
- [FFmpeg filter documentation](https://ffmpeg.org/ffmpeg-filters.html)
