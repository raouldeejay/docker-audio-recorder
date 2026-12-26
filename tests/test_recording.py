import tempfile
import unittest
from array import array
import json
import io
import math
import os
import random
import signal
import subprocess
import time
from unittest.mock import MagicMock, patch
from pathlib import Path
from types import SimpleNamespace

import app as recorder_app
from tests.fake_discogs import FakeDiscogs
from audio_recorder.hardware import (
    find_input_selector,
    parse_capture_cards,
    parse_input_source,
    read_capture_hwcaps,
)
from audio_recorder.recording import (
    AiffRecorder,
    convert_aiff_to_wav,
    FlacRecorder,
    FILENAME_TEMPLATES,
    Mp3Recorder,
    WavRecorder,
    clean_recording_filename,
    normalize_file_format,
    render_recording_filename_template,
    resolve_recording_path,
)
from audio_recorder.discogs import DiscogsClient
from audio_recorder.auto_markers import AutoMarker
from audio_recorder.live_meter import FLOOR, LiveMeter, scope_points
from audio_recorder.monitor_position import StreamPosition
from audio_recorder.loudness import measure_loudness
from audio_recorder.repair import repair_copy
from audio_recorder.clicks import detect_all_clicks, detect_clicks, find_heard_click, find_scratches
from audio_recorder.gain import find_clipping, write_gain_copy
from audio_recorder.tags import file_tags, write_tags
from audio_recorder.gaps import HOP, LiveGaps, confirm_start, find_gaps, suggest_tracks
from audio_recorder.markers import format_labels, normalize_markers, parse_labels
from audio_recorder.splitting import plan_sections, plan_tracks
from audio_recorder.waveform import PeakAccumulator, downsample_points


class RecordingFilenameTests(unittest.TestCase):
    def test_filename_preserves_spaces_and_punctuation(self):
        filename, file_format = clean_recording_filename(
            "Artist Name/01 - Track (Live).wav", "aiff"
        )

        self.assertEqual(filename, "Artist Name/01 - Track (Live).wav")
        self.assertEqual(file_format, "wav")

    def test_filename_rejects_path_traversal(self):
        with self.assertRaisesRegex(ValueError, "path traversal"):
            clean_recording_filename("../Artist/Track", "aiff")

    def test_filename_template_handles_optional_release_metadata(self):
        template = (
            "[{artist} - ][{release_title}][ ({catalog_number}, {release_year})]"
            "/[{disc_number}-]{track_position}. [{track_artist} - ]{title}"
        )
        filename = render_recording_filename_template(
            template,
            {
                "artist": "Artist & Guest",
                "release_title": "Release: Deluxe",
                "catalog_number": "CAT 001",
                "release_year": "2026",
                "disc_number": "2",
                "track_position": "03",
                "track_artist": "Guest",
                "title": "A Title!",
            },
        )

        self.assertEqual(
            filename,
            "Artist & Guest - Release: Deluxe (CAT 001, 2026)/2-03. Guest - A Title!",
        )

    def test_filename_template_omits_empty_optional_sections(self):
        template = "[{artist} - ]{release_title}/[{disc_number}-]{track_position}. {title}"

        filename = render_recording_filename_template(
            template,
            {"release_title": "An EP", "track_position": "01", "title": "First Track"},
        )

        self.assertEqual(filename, "An EP/01. First Track")

    def test_filename_template_rejects_metadata_path_separators(self):
        with self.assertRaisesRegex(ValueError, "path separators"):
            render_recording_filename_template(
                "{artist}/{track_position}. {title}",
                {"artist": "Artist/Injected", "track_position": "01", "title": "Track"},
            )

    def test_release_side_template_uses_side_metadata(self):
        filename = render_recording_filename_template(
            FILENAME_TEMPLATES["release_side"],
            {
                "artist": "Artist",
                "release_title": "An Album",
                "catalog_number": "CAT 1",
                "release_year": "2026",
                "discogs_side": "A",
            },
        )

        self.assertEqual(
            filename,
            "Artist - An Album (CAT 1, 2026)/An Album - Side A",
        )

    def test_release_template_uses_release_metadata(self):
        filename = render_recording_filename_template(
            FILENAME_TEMPLATES["release"],
            {
                "artist": "Artist",
                "release_title": "An Album",
                "catalog_number": "CAT 1",
                "release_year": "2026",
            },
        )

        self.assertEqual(filename, "Artist - An Album (CAT 1, 2026)")

    def test_path_resolution_avoids_overwriting_existing_recordings(self):
        with tempfile.TemporaryDirectory() as root:
            Path(root, "album").mkdir()
            Path(root, "album", "track.wav").touch()

            filename = resolve_recording_path("album/track.wav", root)

            self.assertEqual(filename, "album/track_1.wav")


class DiscogsClientTests(unittest.TestCase):
    def test_search_releases_normalizes_discogs_results(self):
        response = {
            "results": [
                {
                    "id": 123,
                    "title": "Artist - Release",
                    "year": 2024,
                    "country": "UK",
                    "label": ["Example Label"],
                    "catno": "EX 001",
                    "format": ["Vinyl", "LP"],
                    "thumb": "https://images.example/release.jpg",
                }
            ]
        }
        with patch(
            "audio_recorder.discogs.urlopen",
            return_value=io.BytesIO(json.dumps(response).encode()),
        ) as urlopen:
            results = DiscogsClient("secret").search_releases("release")

        self.assertEqual(results[0]["id"], 123)
        self.assertEqual(results[0]["label"], "Example Label")
        self.assertEqual(results[0]["format"], "Vinyl, LP")
        self.assertEqual(results[0]["artist"], "Artist")
        self.assertEqual(results[0]["title"], "Release")
        self.assertEqual(results[0]["thumbnail"], "https://images.example/release.jpg")
        self.assertIs(results[0]["in_collection"], False)
        request = urlopen.call_args.args[0]
        self.assertIn("type=release", request.full_url)
        self.assertEqual(request.headers["Authorization"], "Discogs token=secret")

    def test_get_release_normalizes_release_and_tracks(self):
        response = {
            "id": 123,
            "title": "Release",
            "year": 2024,
            "artists": [{"name": "Artist"}],
            "labels": [{"name": "Example Label", "catno": "EX 001"}],
            "formats": [{"name": "Vinyl", "descriptions": ["LP", "45 RPM"]}],
            "images": [{"type": "primary", "uri150": "https://images.example/cover.jpg"}],
            "tracklist": [
                {"position": "A1", "title": "First Track"},
                {
                    "position": "B1",
                    "title": "Second Track",
                    "artists": [{"name": "Guest"}],
                    "duration": "4:00",
                },
                {"type_": "heading", "title": "Bonus Disc"},
            ],
        }
        with patch(
            "audio_recorder.discogs.urlopen",
            return_value=io.BytesIO(json.dumps(response).encode()),
        ):
            release = DiscogsClient("secret").get_release(123)

        self.assertEqual(release["artist"], "Artist")
        self.assertEqual(release["catalog_number"], "EX 001")
        self.assertEqual(release["format"], "Vinyl, LP, 45 RPM")
        self.assertEqual(release["thumbnail"], "https://images.example/cover.jpg")
        self.assertEqual(
            release["tracks"],
            [
                {
                    "position": "A1",
                    "title": "First Track",
                    "artist": "Artist",
                    "duration": "",
                    "duration_seconds": None,
                    "side": "A",
                    "medium": "",
                    "sequence": 1,
                },
                {
                    "position": "B1",
                    "title": "Second Track",
                    "artist": "Guest",
                    "duration": "4:00",
                    "duration_seconds": 240,
                    "side": "B",
                    "medium": "",
                    "sequence": 1,
                },
            ],
        )

    def test_get_release_identifies_numbered_disc_tracks(self):
        response = {
            "id": 123,
            "tracklist": [{"position": "2-03", "title": "Third Track", "duration": "1:02:03"}],
        }
        with patch(
            "audio_recorder.discogs.urlopen",
            return_value=io.BytesIO(json.dumps(response).encode()),
        ):
            release = DiscogsClient("secret").get_release(123)

        self.assertEqual(
            release["tracks"][0],
            {
                "position": "2-03",
                "title": "Third Track",
                "artist": "",
                "duration": "1:02:03",
                "duration_seconds": 3723,
                "side": "",
                "medium": "2",
                "sequence": 3,
            },
        )

    def test_track_position_detects_sides(self):
        for position, expected in {
            "A1": ("A", "", 1),
            "A": ("A", "", None),
            "b": ("B", "", None),
            "AA": ("AA", "", None),
            "2-03": ("", "2", 3),
            "3": ("", "", None),
            "Video": ("", "", None),
            "": ("", "", None),
        }.items():
            with self.subTest(position=position):
                self.assertEqual(DiscogsClient._track_position(position), expected)

    def test_anonymous_client_omits_authorization_header(self):
        with patch(
            "audio_recorder.discogs.urlopen",
            return_value=io.BytesIO(b'{"results": []}'),
        ) as urlopen:
            DiscogsClient("").search_releases("release")

        self.assertIsNone(urlopen.call_args.args[0].get_header("Authorization"))


class DiscogsCollectionTests(unittest.TestCase):
    URL = "/api/discogs/collection"

    def setUp(self):
        self.fake = FakeDiscogs()
        self.addCleanup(self.fake.close)
        for patcher in (
            patch.object(recorder_app, "DISCOGS_API_URL", self.fake.url),
            patch.dict(os.environ, {"DISCOGS_TOKEN": "secret"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        recorder_app.discogs_cache.clear()
        self.addCleanup(recorder_app.discogs_cache.clear)
        self.client = recorder_app.app.test_client()

    def _add(self, **changes):
        body = {"release_id": 42, "folder_id": 7, "known_copies": 0, **changes}
        return self.client.post(self.URL, json=body)

    def test_shows_and_adds_a_release_without_accidental_duplicates(self):
        state = self.client.get(f"{self.URL}?release_id=42").json
        self.assertEqual(state["copies"], [])
        self.assertEqual([f["name"] for f in state["folders"]], ["Uncategorized", "Ripped"])
        self.assertEqual(self.fake.changes, [])

        self.assertEqual(self._add().json["copies"], [{"instance_id": 100, "folder_id": 7}])
        self.assertEqual(self._add().status_code, 409)
        self.assertEqual(len(self.fake.changes), 1)
        self.assertEqual(len(self._add(known_copies=1).json["copies"]), 2)

    def test_search_puts_owned_records_first(self):
        self.fake.inventory = [(3, "Draft"), (4, "Sold"), (5, "Draft"), (5, "For Sale"),
                               (6, "For Sale"), (7, "For Sale")]
        inventory = recorder_app._discogs_client().get_inventory("some user", pause=0)
        self.assertEqual(
            inventory, {3: "Draft", 4: "Sold", 5: "For Sale", 6: "For Sale", 7: "For Sale"}
        )
        found = [{"id": n, "in_collection": n == 40} for n in range(1, 101)]
        state = {"releases": inventory, "loading": False, "next_load": math.inf}
        with patch.object(DiscogsClient, "search_releases", return_value=found), \
                patch.object(recorder_app, "discogs_inventory", state):
            answer = self.client.get("/api/discogs/search?q=x").json
        self.assertEqual([r["id"] for r in answer["results"]][:7], [3, 4, 5, 6, 7, 40, 1])
        self.assertEqual(len(answer["results"]), 25)
        self.assertEqual(answer["results"][0]["in_inventory"], "Draft")
        self.assertFalse(answer["inventory_loading"])

    def test_inventory_loads_in_the_background_and_survives_a_failure(self):
        state = {"releases": None, "loading": False, "next_load": 0.0}
        with patch.object(recorder_app, "discogs_inventory", state):
            with patch("app.threading.Thread") as thread:
                self.assertEqual(recorder_app._discogs_inventory(), ({}, True))
                self.assertEqual(recorder_app._discogs_inventory(), ({}, True))
            thread.assert_called_once()
            self.fake.inventory = [(3, "For Sale")]
            recorder_app._load_discogs_inventory()
            self.assertEqual(recorder_app._discogs_inventory(), ({3: "For Sale"}, False))
            with patch.dict(os.environ, {"DISCOGS_TOKEN": "wrong"}):
                recorder_app._load_discogs_inventory()
            self.assertEqual(recorder_app._discogs_inventory(), ({3: "For Sale"}, False))

    def test_compares_recorded_releases_with_a_list(self):
        self.fake.lists = {"b": [], "Rips": [("release", 42), ("master", 43)], "a": []}
        lists = self.client.get("/api/discogs/lists").json["lists"]
        self.assertEqual([item["name"] for item in lists], ["a", "b", "Rips"])
        with tempfile.TemporaryDirectory() as root, \
                patch.object(recorder_app, "RECORDINGS_ROOT", root):
            for name, release in (("one", 42), ("two", 43), ("three", 43)):
                Path(root, f"{name}.wav").write_bytes(b"RIFF")
                Path(root, f"{name}.wav.json").write_text(json.dumps(
                    {"artist": "Band", "release_title": "LP", "discogs_release_id": str(release)}
                ))
            Path(root, "none.wav").write_bytes(b"RIFF")
            answer = self.client.get("/api/discogs/lists/2").json
        self.assertEqual(answer["release_ids"], [42])
        self.assertEqual(sorted(item["id"] for item in answer["recorded"]), [42, 43])
        self.assertEqual(self.client.get("/api/discogs/lists/9").status_code, 502)
        self.assertEqual(self.fake.changes, [])

    def test_moves_only_the_chosen_copy(self):
        self.fake.copies = [
            {"release": 42, "instance_id": 5, "folder_id": 1},
            {"release": 42, "instance_id": 6, "folder_id": 1},
        ]
        body = {"release_id": 42, "instance_id": 6, "folder_id": 7}
        for _ in range(2):
            moved = self.client.post(f"{self.URL}/move", json=body)
            self.assertEqual([c["folder_id"] for c in moved.json["copies"]], [1, 7])
        self.assertEqual(len(self.fake.changes), 1)
        missing = self.client.post(f"{self.URL}/move", json={**body, "instance_id": 9})
        self.assertEqual(missing.status_code, 404)

    def test_creates_a_folder_once(self):
        for name in ("New", "new"):
            created = self.client.post(f"{self.URL}/folders", json={"name": name})
            self.assertEqual(created.json, {"folder": {"id": 8, "name": "New"}})
        self.assertEqual(len(self.fake.changes), 1)

    def test_refuses_bad_input_and_a_missing_or_wrong_token(self):
        for changes in ({"release_id": "42"}, {"folder_id": 0}, {"folder_id": True}):
            self.assertEqual(self._add(**changes).status_code, 400, changes)
        self.assertEqual(self.client.get(f"{self.URL}?release_id=../x").status_code, 400)
        self.assertEqual(
            self.client.post(f"{self.URL}/folders", json={"name": " "}).status_code, 400
        )
        with patch.dict(os.environ, {"DISCOGS_TOKEN": ""}):
            self.assertEqual(
                self.client.get(f"{self.URL}?release_id=42").json, {"available": False}
            )
            self.assertEqual(self._add().status_code, 400)
        with patch.dict(os.environ, {"DISCOGS_TOKEN": "wrong"}):
            refused = self._add()
        self.assertEqual(refused.status_code, 502)
        self.assertIn("rejected", refused.json["error"])
        self.assertEqual(self.fake.changes, [])


class DiscogsApiTests(unittest.TestCase):
    def setUp(self):
        self.client = recorder_app.app.test_client()
        self.original_anonymous_limit = recorder_app.DISCOGS_ANONYMOUS_MAX_REQUESTS
        recorder_app.discogs_anonymous_requests.clear()
        recorder_app.discogs_cache.clear()

    def tearDown(self):
        recorder_app.DISCOGS_ANONYMOUS_MAX_REQUESTS = self.original_anonymous_limit
        recorder_app.discogs_anonymous_requests.clear()
        recorder_app.discogs_cache.clear()

    def test_reports_configuration_without_exposing_token(self):
        with patch.dict(os.environ, {"DISCOGS_TOKEN": "secret"}, clear=False):
            response = self.client.get("/api/discogs/status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json,
            {"configured": True, "available": True, "anonymous_limit": None},
        )
        self.assertNotIn("secret", response.get_data(as_text=True))

    def test_falls_back_to_anonymous_search_when_unconfigured(self):
        discogs = MagicMock()
        discogs.search_releases.return_value = [{"id": 123, "title": "Release"}]
        with patch.dict(os.environ, {"DISCOGS_TOKEN": ""}, clear=False):
            with patch("app._discogs_client", return_value=discogs):
                response = self.client.get("/api/discogs/search?q=Release")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["results"][0]["id"], 123)

    def test_limits_uncached_anonymous_requests(self):
        recorder_app.DISCOGS_ANONYMOUS_MAX_REQUESTS = 1
        discogs = MagicMock()
        discogs.search_releases.return_value = []
        with patch.dict(os.environ, {"DISCOGS_TOKEN": ""}, clear=False):
            with patch("app._discogs_client", return_value=discogs):
                first = self.client.get("/api/discogs/search?q=First")
                second = self.client.get("/api/discogs/search?q=Second")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)
        self.assertIn("Anonymous Discogs lookup limit", second.json["error"])

    def test_searches_and_reads_release_via_server_client(self):
        discogs = MagicMock()
        discogs.search_releases.return_value = [{"id": 123, "title": "Release"}]
        discogs.get_release.return_value = {"id": 123, "title": "Release", "tracks": []}
        with patch("app._discogs_client", return_value=discogs):
            search = self.client.get("/api/discogs/search?q=Release")
            release = self.client.get("/api/discogs/releases/123")

        self.assertEqual(search.status_code, 200)
        self.assertEqual(search.json["results"][0]["id"], 123)
        self.assertEqual(release.status_code, 200)
        self.assertEqual(release.json["release"]["title"], "Release")
        discogs.search_releases.assert_called_once_with("Release")
        discogs.get_release.assert_called_once_with(123)

    def test_thumbnail_returns_not_found_without_discogs_artwork(self):
        discogs = MagicMock()
        discogs.get_release.return_value = {"id": 123, "thumbnail": ""}
        with patch("app._discogs_client", return_value=discogs):
            thumbnail = self.client.get("/api/discogs/releases/123/thumbnail")

        self.assertEqual(thumbnail.status_code, 404)
        self.assertEqual(thumbnail.json["error"], "Discogs release has no thumbnail")


class HostMachineNameTests(unittest.TestCase):
    def test_uses_configured_name_before_host_name_mount(self):
        with tempfile.TemporaryDirectory() as root:
            hostname_file = Path(root, "hostname")
            hostname_file.write_text("rpi5\n")
            with patch.object(recorder_app, "HOST_MACHINE_NAME_PATH", hostname_file):
                with patch.dict("os.environ", {"HOST_MACHINE_NAME": "rpi4"}, clear=False):
                    self.assertEqual(recorder_app.get_host_machine_name(), "rpi4")
                with patch.dict("os.environ", {"HOST_MACHINE_NAME": ""}, clear=False):
                    self.assertEqual(recorder_app.get_host_machine_name(), "rpi5")

    def test_omits_machine_name_when_host_name_is_unavailable(self):
        with patch.object(recorder_app, "HOST_MACHINE_NAME_PATH", Path("/not/a/hostname")):
            with patch.dict("os.environ", {"HOST_MACHINE_NAME": ""}, clear=False):
                self.assertIsNone(recorder_app.get_host_machine_name())


class PcmRecorderTests(unittest.TestCase):
    def test_wav_recorder_finalizes_header_and_pcm(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "recording.wav")
            recorder = WavRecorder(path, 48000, 2, 16)
            recorder.write(b"\x01\x00\x02\x00")

            self.assertEqual(recorder.close(), 4)
            self.assertEqual(path.read_bytes()[44:], b"\x01\x00\x02\x00")
            self.assertEqual(int.from_bytes(path.read_bytes()[40:44], "little"), 4)

    def test_aiff_recorder_converts_pcm_to_big_endian(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "recording.aiff")
            recorder = AiffRecorder(path, 48000, 1, 16)
            recorder.write(b"\x34\x12")

            self.assertEqual(recorder.close(), 2)
            self.assertEqual(path.read_bytes()[-2:], b"\x12\x34")

    def test_converts_aiff_to_seekable_wav(self):
        with tempfile.TemporaryDirectory() as root:
            source = Path(root, "recording.aiff")
            target = Path(root, "playback.wav")
            recorder = AiffRecorder(source, 48000, 1, 16)
            recorder.write(b"\x34\x12")
            recorder.close()

            convert_aiff_to_wav(source, target)

            self.assertEqual(target.read_bytes()[:4], b"RIFF")
            self.assertEqual(target.read_bytes()[44:], b"\x34\x12")

    def test_converts_multi_chunk_aiff_without_misaligning_samples(self):
        for depth in (16, 24, 32):
            with self.subTest(depth=depth), tempfile.TemporaryDirectory() as directory:
                frame = bytes(range(1, 2 * (depth // 8) + 1))
                pcm = frame * (3 * 1024 * 1024 // len(frame))
                source = Path(directory) / "track.aiff"
                target = Path(directory) / "track.wav"
                recorder = AiffRecorder(str(source), 48000, 2, depth)
                recorder.write(pcm)
                recorder.close()

                convert_aiff_to_wav(source, target)

                self.assertTrue(target.read_bytes()[44:] == pcm, "PCM was altered")

    def test_flac_recorder_encodes_capture_pcm(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "recording.flac")
            recorder = FlacRecorder(path, 48000, 1, 16)
            recorder.write(b"\x00\x00" * 480)

            self.assertEqual(recorder.close(), 960)
            self.assertEqual(path.read_bytes()[:4], b"fLaC")

    def test_flac_filename_and_format_are_normalized(self):
        filename, file_format = clean_recording_filename("album/track.flac", "aiff")

        self.assertEqual(filename, "album/track.flac")
        self.assertEqual(file_format, "flac")
        self.assertEqual(normalize_file_format("FLAC"), "flac")

    def test_mp3_filename_and_format_are_normalized(self):
        filename, file_format = clean_recording_filename("album/track.mp3", "aiff")

        self.assertEqual(filename, "album/track.mp3")
        self.assertEqual(file_format, "mp3")
        self.assertEqual(normalize_file_format("MP3"), "mp3")

    def test_mp3_recorder_uses_high_quality_lame_encoding(self):
        with patch("audio_recorder.recording.subprocess.Popen") as popen:
            Mp3Recorder("/tmp/recording.mp3", 48000, 2, 24)

        command = popen.call_args.args[0]
        self.assertIn("libmp3lame", command)
        self.assertIn("320k", command)

    def test_mp3_recorder_encodes_capture_pcm(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root, "recording.mp3")
            recorder = Mp3Recorder(path, 48000, 1, 16)
            recorder.write(b"\x00\x00" * 4800)

            self.assertEqual(recorder.close(), 9600)
            self.assertGreater(path.stat().st_size, 0)
            self.assertTrue(path.read_bytes().startswith((b"ID3", b"\xff")))


class WaveformTests(unittest.TestCase):
    def test_peaks_match_samples_at_every_bit_depth(self):
        for depth in (8, 16, 24, 32):
            with self.subTest(depth=depth):
                half = 1 << (depth - 2)
                values = [half, 0, -half, half // 2] * 5  # left: +-0.5, right: 0..0.25
                width = depth // 8
                pcm = b"".join(
                    bytes([value + 128]) if depth == 8
                    else value.to_bytes(width, "little", signed=True)
                    for value in values
                )
                peaks = PeakAccumulator(80, depth, 2)  # 4 frames per peak
                peaks.add(pcm[:6 * width])
                peaks.add(pcm[6 * width:])
                peaks.finish()

                self.assertEqual(peaks.total_frames, 10)
                self.assertEqual(peaks.points, [[-0.5, 0.5, 0.0, 0.25]] * 3)

    def test_downsampling_keeps_extremes(self):
        points, step = downsample_points([[-0.1, 0.2], [-0.9, 0.1], [0.0, 0.8]], 2)

        self.assertEqual(step, 2)
        self.assertEqual(points, [[-0.9, 0.2], [0.0, 0.8]])


class MarkerTests(unittest.TestCase):
    def test_reads_and_writes_audacity_labels(self):
        text = (
            "\ufeff3.400000\t6.100000\tRegion é\r\n\\\t100.0\t200.0\r\n"
            "2.150000\t2.150000\tPoint\r\n0.5\t0.5\r\n"
        )

        markers = parse_labels(text)

        self.assertEqual([marker["label"] for marker in markers], ["", "Point", "Region é"])
        self.assertEqual(
            format_labels(markers),
            "0.500000\t0.500000\t\n2.150000\t2.150000\tPoint\n"
            "3.400000\t6.100000\tRegion é\n",
        )

    def test_label_times_resolve_single_samples(self):
        for frame in (1, 96_001, 96_000 * 3600 + 7):
            markers = normalize_markers([{"start": frame / 96_000}])
            restored = parse_labels(format_labels(markers))[0]["start"]
            self.assertEqual(round(restored * 96_000), frame)

    def test_rejects_invalid_markers(self):
        for markers in (
            None,
            [1],
            [{"start": -1}],
            [{"start": float("nan")}],
            [{"start": "1"}],
            [{"start": 2, "end": 1}],
            [{"start": 1, "label": "x" * 201}],
        ):
            with self.subTest(markers=markers), self.assertRaises(ValueError):
                normalize_markers(markers)
        with self.assertRaisesRegex(ValueError, "Line 2"):
            parse_labels("1\t1\tok\n1 2 spaces\n")

    def test_labels_cannot_break_the_line_format(self):
        markers = normalize_markers([{"start": 1, "label": "a\tb\nc"}])

        self.assertEqual(format_labels(markers), "1.000000\t1.000000\ta b c\n")


def write_clicky_wav(path, clicks, drums=(), rate=48000, seconds=12):
    """Write quiet stereo noise with one-channel clicks and centred drum hits."""
    noise = random.Random(5)
    second = [noise.randint(-60, 60) for _ in range(rate * 2)]
    samples = array("h", second * seconds)
    for at in clicks:
        for offset in range(12):
            samples[(round(at * rate) + offset) * 2] = 12000 if offset % 2 else -12000
    for at in drums:
        for offset in range(rate // 10):
            level = int(12000 * 0.5 ** (offset / (rate * 0.015)))
            value = noise.randint(-level, level)
            for channel in (0, 1):
                samples[(round(at * rate) + offset) * 2 + channel] = value
    recorder = WavRecorder(str(path), rate, 2, 16)
    recorder.write(samples.tobytes())
    recorder.close()


class ClickTests(unittest.TestCase):
    def test_finds_clicks_but_not_drums_across_chunks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "a.wav")
            expected = [0.0, 3.0, 9.9999, 10.03, 11.999]
            write_clicky_wav(path, expected, drums=(1.0, 5.0, 7.5))

            found = detect_clicks(path, 48000, 20)

            self.assertEqual(len(found), len(expected), found)
            for click, at in zip(found, expected):
                self.assertLessEqual(click["start"], at + 1e-6)
                self.assertGreaterEqual(click["end"], at + 11 / 48000)
                self.assertLess(click["end"] - click["start"], 0.002)

    def test_finds_scratches_at_both_speeds_but_not_beats(self):
        noise = random.Random(3)

        def hits(times):
            return [{"start": t} for t in sorted(times)]

        stray = [noise.uniform(0, 300) for _ in range(150)]
        for speed, turn in (("33", 1.8), ("45", 60 / 45)):
            # A slightly fast turntable, and one turn hidden by music.
            scratch = [40 + n * turn * 1.001 for n in range(12) if n != 5]
            clicks = hits(stray + scratch)
            found, repeating = find_scratches(clicks)
            self.assertEqual(found, speed)
            self.assertLessEqual(set(scratch), {clicks[i]["start"] for i in repeating})
            self.assertLessEqual(len(repeating), len(scratch) + 2)
            beats = hits(n * turn / 4 for n in range(400))
            self.assertEqual(find_scratches(beats), (None, set()))
        self.assertEqual(find_scratches(hits(stray)), (None, set()))
        self.assertEqual(find_scratches([]), (None, set()))

    def test_scratch_includes_its_weaker_clicks(self):
        weak = [{"start": 1 + n * 1.8, "end": 1.001 + n * 1.8, "score": 12.0} for n in range(6)]
        lone = {"start": 3.5, "end": 3.501, "score": 12.0}
        clicks = sorted([*weak, lone], key=lambda click: click["start"])
        with patch("audio_recorder.clicks.detect_clicks", return_value=clicks):
            found, speed = detect_all_clicks("a.wav", 48000, 20)
        self.assertEqual((found, speed), (weak, "33"))

    def test_repair_supports_every_lossless_format(self):
        noise = random.Random(2)
        rate, at = 48000, 5000
        clean = [
            round(0.2 * 2 ** 31 * math.sin(i / 20) + noise.randint(-2 ** 20, 2 ** 20))
            for i in range(10000)
        ]
        click = {"start": at / rate, "end": (at + 30) / rate}
        for depth in (16, 24):
            for suffix, recorder_class in ((".wav", WavRecorder), (".aiff", AiffRecorder), (".flac", None)):
                with self.subTest(depth=depth, suffix=suffix), tempfile.TemporaryDirectory() as folder:
                    frames = []
                    for i, value in enumerate(clean):
                        bad = value + (2 ** 30 if at <= i < at + 30 else 0)
                        frames += [v >> (32 - depth) for v in (bad, value)]
                    pcm = b"".join(v.to_bytes(depth // 8, "little", signed=True) for v in frames)
                    source = Path(folder, f"a{suffix}")
                    raw = source if recorder_class else Path(folder, "raw.wav")
                    recorder = (recorder_class or WavRecorder)(str(raw), rate, 2, depth)
                    recorder.write(pcm)
                    recorder.close()
                    if recorder_class is None:
                        subprocess.run(["ffmpeg", "-v", "error", "-i", raw, source], check=True)
                    target = Path(folder, f"b{suffix}")

                    self.assertEqual(repair_copy(source, target, [click]), 1)

                    decoded = subprocess.run(
                        ["ffmpeg", "-v", "error", "-i", target, "-f", f"s{depth}le", "-"],
                        capture_output=True, check=True,
                    ).stdout
                    size = 2 * depth // 8
                    self.assertEqual(len(decoded), len(pcm))
                    self.assertEqual(decoded[:at * size], pcm[:at * size])
                    self.assertEqual(decoded[(at + 30) * size:], pcm[(at + 30) * size:])
                    for i in range(at, at + 30):
                        left = decoded[i * size:i * size + depth // 8]
                        right = decoded[i * size + depth // 8:(i + 1) * size]
                        value = int.from_bytes(left, "little", signed=True) << (32 - depth)
                        self.assertLess(abs(value - clean[i]), 2 ** 24)
                        self.assertEqual(right, pcm[i * size + depth // 8:(i + 1) * size])

    def test_repair_rejects_mp3(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder, "a.mp3")
            source.write_bytes(b"ID3" + bytes(100))
            target = Path(folder, "b.mp3")
            with self.assertRaises(ValueError):
                repair_copy(source, target, [{"start": 0, "end": 0.001}])
            self.assertFalse(target.exists())

    def test_marks_the_click_heard_just_before(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory, "a.wav")
            write_clicky_wav(path, [3.0, 5.0, 5.2])

            first = find_heard_click(path, 48000, 5.6)
            second = find_heard_click(path, 48000, 5.6, [first])

            self.assertEqual(sorted(round(c["start"], 2) for c in (first, second)), [5.0, 5.2])
            self.assertIsNone(find_heard_click(path, 48000, 5.6, [first, second]))
            self.assertIsNone(find_heard_click(path, 48000, 2.5))


def write_tone(path, level, seconds=6, spike=None):
    """Write a 1 kHz stereo tone, optionally with one full-scale sample."""
    amplitude = 32768 * 10 ** (level / 20)
    cycle = [round(amplitude * math.sin(2 * math.pi * i / 48)) for i in range(48)]
    samples = array("h", [v for v in cycle for _ in (0, 1)] * (1000 * seconds))
    if spike is not None:
        samples[round(spike * 48000) * 2] = 32767
    recorder = WavRecorder(str(path), 48000, 2, 16)
    recorder.write(samples.tobytes())
    recorder.close()


class LiveMeterTests(unittest.TestCase):
    RATE = 48000

    def _tone(self, depth, seconds, left=0.1, right=0.05):
        """Interleaved 1 kHz PCM; the peaks are exact at 48 samples per cycle."""
        full_scale = 1 << (depth - 1)
        cycle = bytearray()
        for n in range(48):
            for level in (left, right):
                value = round(level * (full_scale - 1) * math.sin(2 * math.pi * n / 48))
                if depth == 8:
                    cycle.append(value + 128)
                else:
                    cycle += value.to_bytes(depth // 8, "little", signed=True)
        return bytes(cycle) * round(seconds * 1000)

    def _measure(self, pcm, depth, until, channels=2):
        """Run a meter on pcm and return the first snapshot accepted by until()."""
        source = [(1, self.RATE, depth, channels)]
        errors = []
        meter = LiveMeter(lambda: source[0], errors.append)
        # Hold one viewer open so the test sees every state change.
        snapshots = meter.watch()
        next(snapshots)
        meter.start()
        deadline = time.monotonic() + 20
        while not meter._running:
            time.sleep(0.01)
        step = len(pcm) // 100
        step -= step % (channels * depth // 8)
        for start in range(0, len(pcm), step):
            meter.push(pcm[start:start + step])
        try:
            while time.monotonic() < deadline:
                state = json.loads(next(snapshots))
                if until(state):
                    return state, meter
            self.fail(f"No matching snapshot: {state} {errors}")
        finally:
            source[0] = None
            snapshots.close()

    def test_every_bit_depth_reads_the_same_levels(self):
        for depth in (8, 16, 24, 32):
            with self.subTest(depth=depth):
                state, _ = self._measure(
                    self._tone(depth, 1), depth, lambda s: s["rms"][1] > -29.5
                )
                tolerance = 0.8 if depth == 8 else 0.1  # 8-bit steps are coarse
                self.assertAlmostEqual(state["peak"][0], -20, delta=tolerance)
                self.assertAlmostEqual(state["peak"][1], -26, delta=tolerance)
                self.assertAlmostEqual(state["rms"][0], -23, delta=tolerance)

    def test_loudness_matches_the_standard_reference_tone(self):
        # EBU Tech 3341: a stereo 1 kHz sine peaking at -23 dBFS reads -23 LUFS.
        level = 10 ** (-23 / 20)
        state, meter = self._measure(
            self._tone(24, 5, level, level), 24, lambda s: s["points"] >= 9
        )
        for name in ("momentary", "short_term", "integrated"):
            self.assertAlmostEqual(state[name], -23, delta=0.1)
        self.assertAlmostEqual(state["true_peak"], -23, delta=0.1)
        self.assertEqual(meter.history()["session"], state["session"])

    def test_correlation_and_scope_show_the_phase(self):
        for left, right, expected in ((0.1, 0.05, 1), (0.1, -0.1, -1), (0.1, 0, None)):
            with self.subTest(right=right):
                state, _ = self._measure(
                    self._tone(24, 1, left, right), 24,
                    lambda s: s["rms"][0] > -23.2 and s["peak"][0] > -20.1 and s["scope"],
                )
                self.assertEqual(state["correlation"], expected)
                points = list(zip(state["scope"][::2], state["scope"][1::2]))
                self.assertGreater(max(abs(l) for l, _ in points), 100)
                self.assertTrue(all(abs(r - l * right / left) <= 2 for l, r in points))
        for depth in (8, 16, 24, 32):
            [point] = scope_points(self._tone(depth, 1, 0.5, -0.5)[12 * 2 * depth // 8:][:2 * depth // 8], 48000, depth, 2)
            self.assertAlmostEqual(point[0], 2000, delta=20)
            self.assertAlmostEqual(point[1], -2000, delta=20)

    def test_silence_and_mono_input(self):
        state, _ = self._measure(bytes(48000 * 3), 24, lambda s: s["points"] >= 1, channels=1)
        self.assertEqual(state["peak"], [FLOOR, FLOOR])
        self.assertIsNone(state["integrated"])

    def test_a_stalled_ffmpeg_is_replaced_and_reported(self):
        source = [(1, self.RATE, 24, 2)]
        errors, processes, start = [], [], subprocess.Popen

        def popen(*args, **kwargs):
            processes.append(start(*args, **kwargs))
            return processes[-1]

        with patch("audio_recorder.live_meter.STALL_SECONDS", 0.3), \
                patch("audio_recorder.live_meter.subprocess.Popen", popen):
            meter = LiveMeter(lambda: source[0], errors.append)
            meter.start()
            tone = self._tone(24, 0.1)
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and len(processes) < 2:
                meter.push(tone)
                if meter.history()["values"] and len(processes) == 1:
                    processes[0].send_signal(signal.SIGSTOP)
                time.sleep(0.01)
            snapshots = meter.watch()
            state = json.loads(next(snapshots))
            while time.monotonic() < deadline and not state["incomplete"]:
                state = json.loads(next(snapshots))
            snapshots.close()
            source[0] = None
        self.assertEqual(len(errors), 1, errors)
        self.assertTrue(state["incomplete"])

    def test_a_short_clip_stays_visible(self):
        pcm = self._tone(24, 0.1, 1, 0.1) + self._tone(24, 0.9)
        state, _ = self._measure(pcm, 24, lambda s: s["rms"][0] > FLOOR and s["peak"][0] < -19)
        self.assertEqual(state["clipped"], [True, False])

    def test_long_sessions_keep_their_full_history(self):
        meter = LiveMeter(lambda: None)
        with patch("audio_recorder.live_meter.HISTORY_VALUES", 8):
            for value in [None, -20, -30, -10, *[-25] * 14, -5]:
                meter._add_point(value)
        history = meter.history()
        self.assertEqual((history["points"], history["points_per_value"]), (19, 4))
        self.assertEqual(history["values"], [-10, -25, -25, -25, -5])
        self.assertEqual(meter._state["loudness_max"], -5)

    def test_nothing_is_kept_while_the_meter_is_idle(self):
        meter = LiveMeter(lambda: None)
        meter.push(b"\0" * 6)
        self.assertEqual(len(meter._queue), 0)

    def test_capture_is_measured_only_when_watched_or_recording(self):
        running = SimpleNamespace(pid=7, poll=lambda: None)
        with patch.object(recorder_app, "arecord_process", running), \
                patch.object(recorder_app.live_meter, "_viewers", 0), \
                patch.object(recorder_app.live_meter, "_last_viewed", -math.inf):
            self.assertIsNone(recorder_app._meter_source())
            with patch.object(recorder_app, "is_recording", True):
                self.assertEqual(recorder_app._meter_source()[0], 7)


class LoudnessTests(unittest.TestCase):
    def test_measures_reference_tone_and_locates_the_peak(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "tone.wav")
            # EBU Tech 3341: a stereo 1 kHz sine at -23 dBFS measures -23 LUFS.
            write_tone(path, -23)
            tone = measure_loudness(path)
            self.assertAlmostEqual(tone["integrated"], -23, delta=0.1)
            self.assertAlmostEqual(tone["sample_peak"], -23, delta=0.1)
            self.assertAlmostEqual(tone["true_peak"], -23, delta=0.2)

            write_tone(path, -23, spike=4.25)
            spiked = measure_loudness(path)
            self.assertAlmostEqual(spiked["sample_peak"], 0, delta=0.1)
            self.assertAlmostEqual(spiked["peak_at"], 4.25, delta=0.11)

            write_tone(path, -90)
            with self.assertRaises(ValueError):
                measure_loudness(path)


class CaptureSafetyTests(unittest.TestCase):
    def _route(self, chunks, current):
        """Run the real router over (process, chunk) pairs and return what it records."""
        class Done(BaseException):
            pass

        recorded = MagicMock()
        source = MagicMock()
        source.get.side_effect = [*chunks, Done]
        with patch.object(recorder_app, "capture_byte_queue", source), \
                patch.object(recorder_app, "arecord_process", current), \
                patch.object(recorder_app, "record_write_queue", recorded), \
                patch.object(recorder_app, "is_recording", True), \
                patch.object(recorder_app, "bitdepth", 16):  # the previous format
            with self.assertRaises(Done):
                recorder_app._audio_router_loop()
        return [call.args[0] for call in recorded.put.call_args_list]

    def test_depth_change_never_splits_frames(self):
        old, new = SimpleNamespace(frame_bytes=4), SimpleNamespace(frame_bytes=6)
        pcm = bytes(range(240)) * 6
        chunks = [(old, b"\xff" * 7), (new, pcm[:100]), (new, pcm[100:1001]), (new, pcm[1001:])]
        recorded = self._route(chunks, new)
        self.assertTrue(all(len(chunk) % 6 == 0 for chunk in recorded))
        self.assertEqual(b"".join(recorded), pcm)

    def test_write_error_stops_the_recording_and_is_reported(self):
        with tempfile.TemporaryDirectory() as folder, \
                patch.object(recorder_app, "RECORDINGS_ROOT", folder), \
                patch.object(recorder_app, "arecord_process", SimpleNamespace(poll=lambda: None, pid=1)), \
                patch.object(recorder_app, "samplerate", 48000), \
                patch.object(recorder_app, "bitdepth", 24):
            self.assertEqual(recorder_app.start_recording("side.wav", "wav")["status"], "success")
            queue, recorder = recorder_app.record_write_queue, recorder_app.wav_recorder
            queue.put(bytes(600))
            deadline = time.monotonic() + 5
            while queue.qsize() and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.05)
            with patch.object(recorder, "write", side_effect=OSError("No space left on device")):
                queue.put(bytes(600))
                while recorder_app.wav_recorder is not None and time.monotonic() < deadline:
                    time.sleep(0.01)
            time.sleep(0.1)
            status = recorder_app.app.test_client().get("/api/status").get_json()
            self.assertFalse(status["recording"])
            self.assertIn("No space left", status["recording_error"])
            self.assertIsNone(recorder_app.record_write_queue)
            self.assertGreaterEqual((Path(folder) / "side.wav").stat().st_size, 600)
            # The next recording starts clean.
            recorder_app.start_recording("next.wav", "wav")
            self.assertIsNone(recorder_app.recording_error)
            recorder_app.stop_recording()


class LoudnessCopyTests(unittest.TestCase):
    RATE = 48000

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        patcher = patch.object(recorder_app, "RECORDINGS_ROOT", str(self.root))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = recorder_app.app.test_client()

    def _write(self, name="side.wav", level=0.25, depth=24, spikes=()):
        """A 4 s tone; spikes are (frame, value) on the left channel."""
        recorder_type = AiffRecorder if name.endswith("aiff") else WavRecorder
        full_scale = (1 << (depth - 1)) - 1
        values = [
            round(level * full_scale * math.sin(2 * math.pi * 997 * n / self.RATE))
            for n in range(4 * self.RATE)
        ]
        left = list(values)
        for frame, value in spikes:
            left[frame] = round(value * full_scale)
        recorder = recorder_type(str(self.root / name), self.RATE, 2, depth)
        recorder.write(b"".join(
            v.to_bytes(depth // 8, "little", signed=True) for pair in zip(left, values) for v in pair
        ))
        recorder.close()
        return self.root / name, left

    def _samples(self, path):
        raw = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-f", "s32le", "-c:a", "pcm_s32le", "-"],
            capture_output=True, check=True,
        ).stdout
        return array("i", raw)

    def _post(self, **payload):
        return self.client.post("/api/recordings/loudness/copy", json=payload)

    def test_gain_is_exact_in_every_lossless_format(self):
        for name, depth in (("a.wav", 24), ("a.aiff", 24), ("b.wav", 32), ("c.aiff", 16)):
            with self.subTest(name=name, depth=depth):
                source, left = self._write(name, depth=depth)
                target = source.with_stem("copy")
                write_gain_copy(source, target, 6, {"comment": "note"})
                copied = self._samples(target)[::2]
                self.assertEqual(len(copied), len(left))
                step = 1 << (32 - depth)
                worst = max(
                    abs(got / step - value * 10 ** 0.3) for got, value in zip(copied, left)
                )
                self.assertLessEqual(worst, 2 if depth == 16 else 1.01)  # dither at 16 bits

    def test_clipping_is_counted_exactly_and_cut_at_full_scale(self):
        spikes = [(1000, 0.9), (1001, -0.95), (1002, 0.4), (90000, 0.6)]
        source, _ = self._write(spikes=spikes)
        self.assertIsNone(find_clipping(source, 0))
        clipping = find_clipping(source, 6)
        self.assertEqual((clipping["samples"], clipping["moments"]), (3, 2))
        self.assertAlmostEqual(clipping["worst_at"], 0.0, delta=0.1)

        target = self.root / "loud.wav"
        write_gain_copy(source, target, 6, {"comment": "note"})
        copied = self._samples(target)[::2]
        self.assertEqual(copied[1000] >> 8, 2 ** 23 - 1)
        self.assertEqual(copied[1001] >> 8, -2 ** 23)
        self.assertLess(copied[1002], 2 ** 31 * 0.85)  # untouched by the clipping

    def test_clipping_copy_needs_approval_of_the_exact_count(self):
        source, _ = self._write(spikes=[(1000, 0.9)])
        original = source.read_bytes()
        self.assertEqual(self._post(path="side.wav", target=-6).status_code, 400)  # not measured
        self.client.post("/api/recordings/loudness", json={"path": "side.wav"})

        refused = self._post(path="side.wav", target=-6)
        self.assertEqual(refused.status_code, 409)
        clipping = refused.get_json()["clipping"]
        self.assertEqual(clipping["samples"], 1)
        for wrong in (2, "1", True, None):
            self.assertEqual(
                self._post(path="side.wav", target=-6, approved_samples=wrong).status_code, 409
            )
        self.assertEqual([p.name for p in self.root.glob("*.wav")], ["side.wav"])

        made = self._post(path="side.wav", target=-6, approved_samples=1)
        self.assertEqual(made.status_code, 200, made.get_json())
        self.assertEqual(made.get_json()["path"], "side (-6 LUFS).wav")
        self.assertAlmostEqual(made.get_json()["loudness"]["integrated"], -6, delta=0.15)
        self.assertEqual(source.read_bytes(), original)

    def test_history_follows_copies_of_copies(self):
        source, _ = self._write("side.aiff")
        recorder_app._write_recording_metadata(source, {"title": "One"})
        for name in ("side.aiff", "side (maximized).aiff"):
            self.client.post("/api/recordings/loudness", json={"path": name})
            made = self._post(path=name, target=None if name == "side.aiff" else -20)
            self.assertEqual(made.status_code, 200, made.get_json())
        first = self.root / "side (maximized).aiff"
        last = self.root / "side (maximized) (-20 LUFS).aiff"
        self.assertAlmostEqual(
            recorder_app._read_recording_loudness(first)["true_peak"], -1, delta=0.11
        )
        history = recorder_app._read_recording_history(last)
        self.assertEqual(
            [step["source"] for step in history], ["side.aiff", "side (maximized).aiff"]
        )
        self.assertGreater(history[0]["gain_db"], 0)
        self.assertLess(history[1]["gain_db"], 0)
        self.assertEqual(recorder_app._read_recording_metadata(last), {"title": "One"})
        tags = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format_tags=comment", str(last)],
            capture_output=True, text=True, check=True,
        ).stdout
        self.assertIn("dB from side (maximized).aiff", tags)

    def test_invalid_targets_are_refused(self):
        self._write()
        for target in ("-14", True, 3, -90):
            with self.subTest(target=target):
                self.assertEqual(self._post(path="side.wav", target=target).status_code, 400)


class GapTests(unittest.TestCase):
    @staticmethod
    def _levels(*sections):
        """Build levels from (seconds, dB) sections with a little variation."""
        jitter = random.Random(2)
        return [
            level + jitter.uniform(-1.5, 1.5)
            for seconds, level in sections
            for _ in range(round(seconds / HOP))
        ]

    def test_finds_gaps_in_surface_noise_despite_clicks(self):
        levels = self._levels((4, -55), (100, -20), (3, -52), (120, -22), (5, -55))
        levels[round(105.5 / HOP)] = -15  # a click inside the gap

        music_start, gaps = find_gaps(levels)

        self.assertAlmostEqual(music_start, 4, delta=0.2)
        self.assertEqual(len(gaps), 1)
        self.assertAlmostEqual(gaps[0]["start"], 104, delta=0.2)
        self.assertAlmostEqual(gaps[0]["end"], 107, delta=0.2)

    def test_quiet_music_is_not_part_of_the_gap(self):
        levels = self._levels((60, -20), (3, -56), (10, -42), (60, -20))

        _, gaps = find_gaps(levels)

        self.assertAlmostEqual(gaps[0]["end"], 63, delta=0.2)

    def test_steps_over_the_needle_drop(self):
        levels = self._levels((5, -80), (0.6, -25), (4, -55), (60, -20))

        self.assertAlmostEqual(find_gaps(levels)[0], 9.6, delta=0.3)

    def test_sparse_intro_is_music_not_lead_in(self):
        beats = [(0.4, -25), (0.6, -45)] * 20
        levels = self._levels((6, -76), *beats, (60, -20), (3, -76), (60, -20), (5, -76))

        music_start, gaps = find_gaps(levels)

        self.assertAlmostEqual(music_start, 6, delta=0.3)
        starts = [track["start"] for track in suggest_tracks([], music_start, gaps, 154)]
        self.assertEqual([round(start) for start in starts], [6, 89])

    def test_live_gaps_match_the_finished_recording(self):
        levels = self._levels((6, -70), (90, -20), (3, -62), (200, -22), (3, -60), (60, -20), (30, -70))
        music_start, gaps = find_gaps(levels)
        expected = [t["start"] for t in suggest_tracks([], music_start, gaps, len(levels) * HOP)]

        live, found, reported = LiveGaps(), [], []
        for index, level in enumerate(levels):
            for start in live.add(level):
                found.append(start)
                reported.append((index + 1) * HOP)

        self.assertEqual(len(found), 3)
        for start, other in zip(found, expected):
            self.assertAlmostEqual(start, other, delta=0.3)
        self.assertTrue(all(at - start <= 21 for start, at in zip(found, reported)))
        # Switched on halfway: only gaps from then on, not a start.
        late = LiveGaps(from_start=False)
        found = [start for level in levels[round(50 / HOP):] for start in late.add(level)]
        self.assertEqual([round(start + 50) for start in found], [round(s) for s in expected[1:]])

    def test_auto_marker_measures_pcm_and_stops_when_audio_is_missing(self):
        def tone(seconds, level):
            peak = 32767 * 10 ** (level / 20)
            cycle = array("h", (round(peak * math.sin(math.pi * n / 4)) for n in range(8)))
            return cycle.tobytes() * round(seconds * 1000)

        pcm = tone(4, -66) + tone(40, -12) + tone(3, -66) + tone(40, -12)
        for missing in (False, True):
            chunks = [(at / 16000 + 100 * (missing and at > 0), pcm[at:at + 16000])
                      for at in range(0, len(pcm), 16000)]
            found, closed, log = [], [], []
            running = [True]
            marker = AutoMarker(
                8000, 16, 1, lambda: chunks.pop(0) if chunks else None, lambda: running[0],
                found.append, lambda: closed.append(True), log.append,
            )
            marker.start()
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and marker.is_alive() and len(found) < 2:
                time.sleep(0.05)
            running[0] = False
            marker.join(10)
            self.assertEqual(closed, [True])
            if missing:
                self.assertIn("recording continues", marker.problem)
                self.assertEqual(found, [])
            else:
                self.assertIsNone(marker.problem, log)
                self.assertAlmostEqual(found[0], 4, delta=0.4)
                self.assertAlmostEqual(found[1], 47, delta=0.4)

    def test_recording_may_start_in_the_music(self):
        self.assertEqual(find_gaps(self._levels((60, -20), (5, -70)))[0], 0)

    def test_exact_listed_length_corrects_the_start(self):
        # Handling noise from 2 to 12 seconds, then the music.
        levels = self._levels((2, -76), (10, -28), (4, -76), (100, -20), (3, -76), (80, -20), (9, -76))
        music_start, gaps = find_gaps(levels)
        self.assertAlmostEqual(music_start, 2, delta=0.3)

        def start(*lengths):
            return confirm_start(levels, [{"duration_seconds": n} for n in lengths], music_start, gaps)

        self.assertAlmostEqual(start(100, 80), 16, delta=0.3)
        self.assertEqual(start(90, 80), music_start)  # fits nowhere, so not trusted
        self.assertEqual(start(None, 80), music_start)
        self.assertAlmostEqual(start(183), 16, delta=0.3)  # one track up to the run-out
        self.assertEqual(confirm_start(levels, [], music_start, gaps), music_start)

    def test_listed_lengths_do_not_accumulate_errors(self):
        def gap(end, depth=35):
            return {"start": end - 2, "end": end, "depth": depth}

        tracks = [{"title": name, "duration_seconds": 100} for name in "ABCD"]
        result = suggest_tracks(tracks, 5.2, [gap(60, 18), gap(111), gap(217)], 400)

        self.assertEqual([t["basis"] for t in result], ["start", "gap", "gap", "length"])
        self.assertEqual([round(t["start"], 1) for t in result], [5.0, 110.8, 216.8, 316.8])

    def test_obvious_gap_beats_a_wrong_listed_length(self):
        gap = {"start": 234.0, "end": 236.8, "depth": 41.0}
        tracks = [{"title": "A", "duration_seconds": 199}, {"title": "B"}]
        self.assertEqual(suggest_tracks(tracks, 4.4, [gap], 520)[1]["basis"], "gap")
        weak = {**gap, "depth": 21.0}
        self.assertEqual(suggest_tracks(tracks, 4.4, [weak], 520)[1]["basis"], "length")

    def test_track_count_allows_a_weaker_gap_when_lengths_are_unknown(self):
        gaps = [
            {"start": 280.0, "end": 281.0, "depth": 15.5},
            {"start": 500.0, "end": 501.0, "depth": 15.2},
            {"start": 708.0, "end": 710.0, "depth": 36.0},
        ]
        tracks = [{"title": name} for name in "ABC"]
        result = suggest_tracks(tracks, 0, gaps, 1000)
        self.assertEqual([round(t["start"], 1) for t in result], [0, 280.8, 709.8])

    def test_without_a_track_list_only_clear_gaps_count(self):
        gaps = [
            {"start": 60.0, "end": 61.5, "depth": 15.2},
            {"start": 100.0, "end": 100.5, "depth": 40.0},
            {"start": 200.0, "end": 202.0, "depth": 30.0},
        ]
        result = suggest_tracks([], 0, gaps, 400)
        self.assertEqual([round(t["start"], 1) for t in result], [0, 201.8])


class TrackPlanTests(unittest.TestCase):
    @staticmethod
    def _marker(start, label="", end=None):
        return {"start": start, "end": start if end is None else end, "label": label}

    def test_sections_run_to_the_next_marker_or_region_end(self):
        marker = self._marker
        self.assertEqual(
            plan_sections([marker(1, "a"), marker(5, "b", 7), marker(9), marker(99)], 20),
            [(1, 5, "a"), (5, 7, "b"), (9, None, "")],
        )
        with self.assertRaisesRegex(ValueError, "at least one marker"):
            plan_sections([], 20)
        with self.assertRaisesRegex(ValueError, "same position"):
            plan_sections([marker(1), marker(1)], 20)

    def test_tracks_match_discogs_by_order_or_title(self):
        def listed(position, title, artist="Band"):
            return {"position": position, "title": title, "artist": artist, "side": position[0]}

        metadata = {
            "title": "LP - Side A",
            "artist": "Band",
            "release_title": "LP",
            "discogs": {
                "release_id": 5, "mode": "side", "side": "A",
                "tracks": [listed("A1", "One"), listed("A2", "Two", "Guest")],
            },
        }
        tracks = plan_tracks([(0, 5, "One (edit)"), (5, None, "")], metadata)
        self.assertEqual([track["stem"] for track in tracks], ["A1. One (edit)", "A2. Guest - Two"])
        self.assertEqual(tracks[1]["metadata"]["track_position"], "2")
        self.assertEqual(tracks[1]["metadata"]["discogs_track_id"], "5:A2")
        self.assertEqual(tracks[1]["metadata"]["discogs"]["mode"], "track")

        tracks = plan_tracks([(0, None, "two")], metadata)
        self.assertEqual(tracks[0]["stem"], "A2. Guest - two")

    def test_filenames_are_safe_and_unique(self):
        tracks = plan_tracks([(0, 1, "../a\\b"), (1, 2, ""), (2, None, "é" * 200)], {})
        self.assertEqual(tracks[0]["stem"], "01. ..-a-b")
        self.assertEqual(tracks[1]["stem"], "02. Track 02")
        self.assertLessEqual(len(tracks[2]["stem"].encode()), 190)
        duplicate = {"position": "A", "title": "Same", "artist": "", "side": "A"}
        tracks = plan_tracks(
            [(0, 1, ""), (1, None, "")],
            {"discogs": {"release_id": 1, "tracks": [duplicate, duplicate]}},
        )
        self.assertEqual([t["stem"] for t in tracks], ["01 - A. Same", "02 - A. Same"])


class HardwareParsingTests(unittest.TestCase):
    def test_parses_capture_cards_and_input_selector(self):
        cards = parse_capture_cards(
            "card 2: USB [USB Audio], device 1: USB Audio [USB Audio]\n"
        )

        self.assertEqual(cards, [{"card": 2, "device": 1, "name": "USB Audio"}])
        self.assertEqual(
            find_input_selector(
                "numid=7,iface=MIXER,name='Capture'\n; type=ENUMERATED\n; items=Line IEC958 In"
            ),
            7,
        )

    def test_reads_capture_capabilities_and_input_source(self):
        with tempfile.TemporaryDirectory() as root:
            card = Path(root, "card1")
            card.mkdir()
            (card / "id").write_text("USB\n")
            (card / "stream0").write_text(
                "Playback:\nignored\nCapture:\n"
                "  Channels: 2\n  Bits: 16\n  Bits: 24\n  Rates: 44100, 48000\n"
            )

            caps = read_capture_hwcaps(1, root)

        self.assertEqual(caps["name"], "USB")
        self.assertEqual(caps["bitdepths"], [16, 24])
        self.assertEqual(caps["samplerates"], [44100, 48000])
        self.assertEqual(caps["channels"], 2)
        self.assertEqual(parse_input_source(": values=1"), "IEC958 In")


class RecordingLibraryApiTests(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.TemporaryDirectory()
        self.original_root = recorder_app.RECORDINGS_ROOT
        self.original_recorder = recorder_app.wav_recorder
        self.original_direct_path = recorder_app.direct_record_path
        self.original_is_recording = recorder_app.is_recording
        self.original_recording_started_at = recorder_app.recording_started_at
        self.original_playback_cache_root = recorder_app.PLAYBACK_CACHE_ROOT
        self.original_playback_cache_max_bytes = recorder_app.PLAYBACK_CACHE_MAX_BYTES
        recorder_app.RECORDINGS_ROOT = self.root.name
        recorder_app.PLAYBACK_CACHE_ROOT = Path(self.root.name, "playback-cache")
        recorder_app.wav_recorder = None
        recorder_app.direct_record_path = None
        self.client = recorder_app.app.test_client()

    def tearDown(self):
        recorder_app.RECORDINGS_ROOT = self.original_root
        recorder_app.wav_recorder = self.original_recorder
        recorder_app.direct_record_path = self.original_direct_path
        recorder_app.is_recording = self.original_is_recording
        recorder_app.recording_started_at = self.original_recording_started_at
        recorder_app.PLAYBACK_CACHE_ROOT = self.original_playback_cache_root
        recorder_app.PLAYBACK_CACHE_MAX_BYTES = self.original_playback_cache_max_bytes
        self.root.cleanup()

    def test_lists_and_serves_supported_recordings(self):
        nested = Path(self.root.name, "album")
        nested.mkdir()
        recording = nested / "track.wav"
        recording.write_bytes(b"RIFF")
        Path(self.root.name, "notes.txt").write_text("not audio")

        listing = self.client.get("/api/recordings")

        self.assertEqual(listing.status_code, 200)
        self.assertEqual(listing.json["recordings"][0]["path"], "album/track.wav")
        self.assertEqual(listing.json["recordings"][0]["media_type"], "audio/wav")

        response = self.client.get("/api/recordings/file?path=album%2Ftrack.wav")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, b"RIFF")
        self.assertEqual(response.mimetype, "audio/wav")
        response.close()

    def test_converts_aiff_for_browser_playback(self):
        recording = Path(self.root.name, "track.aiff")
        recorder = AiffRecorder(recording, 48000, 1, 16)
        recorder.write(b"\x34\x12")
        recorder.close()

        response = self.client.get("/api/recordings/playback?path=track.aiff")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "audio/wav")
        self.assertEqual(response.data[:4], b"RIFF")
        self.assertEqual(response.data[44:], b"\x34\x12")
        response.close()

    def test_persists_discogs_side_capture_context(self):
        recording = Path(self.root.name, "side-a.flac")
        context = recorder_app._normalize_discogs_context(
            {
                "release_id": 123,
                "mode": "side",
                "side": "A",
                "tracks": [
                    {
                        "position": "A1",
                        "title": "First Track",
                        "artist": "Artist",
                        "duration": "3:45",
                        "duration_seconds": 225,
                        "side": "A",
                        "medium": "",
                    },
                    {
                        "position": "A2",
                        "title": "Second Track",
                        "artist": "Artist",
                        "duration": "4:00",
                        "duration_seconds": 240,
                        "side": "A",
                        "medium": "",
                    },
                ],
            }
        )

        recorder_app._write_recording_metadata(
            recording,
            {"release_title": "An Album", "discogs_side": "A"},
            context,
        )

        metadata = recorder_app._read_recording_metadata(recording)
        self.assertEqual(metadata["discogs"]["mode"], "side")
        self.assertEqual(metadata["discogs"]["tracks"][1]["duration_seconds"], 240)
        self.assertEqual(metadata["discogs_side"], "A")

    def test_removes_aiff_playback_cache_when_recording_changes(self):
        recording = Path(self.root.name, "track.aiff")
        recorder = AiffRecorder(recording, 48000, 1, 16)
        recorder.write(b"\x34\x12")
        recorder.close()

        self.client.get("/api/recordings/playback?path=track.aiff").close()
        self.assertEqual(len(list(recorder_app.PLAYBACK_CACHE_ROOT.glob("*.wav"))), 1)

        renamed = self.client.patch(
            "/api/recordings",
            json={"path": "track.aiff", "filename": "renamed.aiff"},
        )
        self.assertEqual(renamed.status_code, 200)
        self.assertFalse(list(recorder_app.PLAYBACK_CACHE_ROOT.glob("*.wav")))

        self.client.get("/api/recordings/playback?path=renamed.aiff").close()
        deleted = self.client.delete("/api/recordings", json={"path": "renamed.aiff"})
        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(list(recorder_app.PLAYBACK_CACHE_ROOT.glob("*.wav")))

    def test_bounds_aiff_playback_cache_size(self):
        recorder_app.PLAYBACK_CACHE_MAX_BYTES = 1
        for name in ("first", "second"):
            recording = Path(self.root.name, f"{name}.aiff")
            recorder = AiffRecorder(recording, 48000, 1, 16)
            recorder.write(b"\x34\x12")
            recorder.close()
            self.client.get(f"/api/recordings/playback?path={name}.aiff").close()

        cached = list(recorder_app.PLAYBACK_CACHE_ROOT.glob("*.wav"))
        self.assertEqual(len(cached), 1)
        self.assertGreater(cached[0].stat().st_size, recorder_app.PLAYBACK_CACHE_MAX_BYTES)

    def test_converts_recording_and_copies_metadata(self):
        recording = Path(self.root.name, "track.aiff")
        recorder = AiffRecorder(recording, 48000, 1, 16)
        recorder.write(b"\x00\x00" * 4800)
        recorder.close()
        sidecar = recorder_app._recording_metadata_path(recording)
        sidecar.write_text(json.dumps({"title": "Converted Track"}))

        converted = self.client.post(
            "/api/recordings/convert",
            json={"path": "track.aiff", "format": "mp3"},
        )

        target = Path(self.root.name, "track.mp3")
        self.assertEqual(converted.status_code, 200)
        self.assertEqual(converted.json["path"], "track.mp3")
        self.assertTrue(target.read_bytes().startswith((b"ID3", b"\xff")))
        self.assertEqual(
            json.loads(recorder_app._recording_metadata_path(target).read_text()),
            {"title": "Converted Track"},
        )

    def test_uses_docker_ffmpeg_when_host_ffmpeg_is_unavailable(self):
        recording = Path(self.root.name, "track.aiff")
        recording.write_bytes(b"FORM")
        temporary = Path(self.root.name, ".track.tmp.mp3")

        with patch(
            "app.shutil.which",
            side_effect=lambda command: "/usr/bin/docker" if command == "docker" else None,
        ):
            command = recorder_app._ffmpeg_conversion_command(
                recording, temporary, "mp3"
            )

        self.assertEqual(command[:2], ["docker", "run"])
        self.assertIn("docker-audio-recorder", command)
        self.assertIn("ffmpeg", command)
        self.assertIn("/recordings/track.aiff", command)
        self.assertIn("/recordings/.track.tmp.mp3", command)

    def test_rejects_path_traversal_and_symlinks(self):
        Path(self.root.name, "track.wav").write_bytes(b"RIFF")
        Path(self.root.name, "shortcut.wav").symlink_to(Path(self.root.name, "track.wav"))

        traversal = self.client.get("/api/recordings/file?path=..%2Fetc%2Fpasswd")
        symlink = self.client.get("/api/recordings/file?path=shortcut.wav")

        self.assertEqual(traversal.status_code, 400)
        self.assertEqual(symlink.status_code, 400)

    def test_deletes_completed_but_not_active_recordings(self):
        recording = Path(self.root.name, "track.aiff")
        recording.write_bytes(b"FORM")

        recorder_app.wav_recorder = SimpleNamespace(path=str(recording))
        active = self.client.delete("/api/recordings", json={"path": "track.aiff"})

        self.assertEqual(active.status_code, 409)
        self.assertTrue(recording.exists())

        recorder_app.wav_recorder = None
        deleted = self.client.delete("/api/recordings", json={"path": "track.aiff"})

        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(recording.exists())

    def test_renames_completed_recording_in_its_existing_folder(self):
        album = Path(self.root.name, "album")
        album.mkdir()
        recording = album / "track.wav"
        recording.write_bytes(b"RIFF")

        renamed = self.client.patch(
            "/api/recordings",
            json={"path": "album/track.wav", "filename": "new title.wav"},
        )

        self.assertEqual(renamed.status_code, 200)
        self.assertEqual(renamed.json["path"], "album/new title.wav")
        self.assertFalse(recording.exists())
        self.assertTrue((album / "new title.wav").exists())

    def test_rejects_unsafe_conflicting_or_active_renames(self):
        recording = Path(self.root.name, "track.aiff")
        recording.write_bytes(b"FORM")
        Path(self.root.name, "other.aiff").write_bytes(b"FORM")

        traversal = self.client.patch(
            "/api/recordings",
            json={"path": "track.aiff", "filename": "../escape.aiff"},
        )
        extension = self.client.patch(
            "/api/recordings",
            json={"path": "track.aiff", "filename": "track.wav"},
        )
        conflict = self.client.patch(
            "/api/recordings",
            json={"path": "track.aiff", "filename": "other.aiff"},
        )

        self.assertEqual(traversal.status_code, 400)
        self.assertEqual(extension.status_code, 400)
        self.assertEqual(conflict.status_code, 409)

        recorder_app.wav_recorder = SimpleNamespace(path=str(recording))
        active = self.client.patch(
            "/api/recordings",
            json={"path": "track.aiff", "filename": "renamed.aiff"},
        )

        self.assertEqual(active.status_code, 409)
        self.assertTrue(recording.exists())

    def test_lists_renames_and_deletes_metadata_sidecars(self):
        recording = Path(self.root.name, "track.aiff")
        recording.write_bytes(b"FORM")
        sidecar = recorder_app._recording_metadata_path(recording)
        sidecar.write_text(json.dumps({"title": "A Title", "artist": "An Artist"}))

        listing = self.client.get("/api/recordings")

        self.assertEqual(listing.status_code, 200)
        self.assertEqual(
            listing.json["recordings"][0]["metadata"],
            {"title": "A Title", "artist": "An Artist"},
        )

        renamed = self.client.patch(
            "/api/recordings",
            json={"path": "track.aiff", "filename": "renamed.aiff"},
        )
        renamed_path = Path(self.root.name, "renamed.aiff")

        self.assertEqual(renamed.status_code, 200)
        self.assertFalse(sidecar.exists())
        self.assertTrue(recorder_app._recording_metadata_path(renamed_path).exists())

        deleted = self.client.delete("/api/recordings", json={"path": "renamed.aiff"})

        self.assertEqual(deleted.status_code, 200)
        self.assertFalse(recorder_app._recording_metadata_path(renamed_path).exists())

    def test_rejects_invalid_recording_metadata(self):
        self.assertEqual(
            recorder_app._normalize_recording_metadata(
                {"title": "  Test  ", "year": "2025", "album": ""}
            ),
            {"title": "Test", "year": "2025"},
        )
        with self.assertRaisesRegex(ValueError, "four-digit year"):
            recorder_app._normalize_recording_metadata({"year": "25"})
        with self.assertRaisesRegex(ValueError, "must be an object"):
            recorder_app._normalize_recording_metadata("title")

    def test_builds_release_track_filename_from_metadata(self):
        metadata = recorder_app._normalize_recording_metadata(
            {
                "artist": "Artist",
                "release_title": "An Album",
                "release_type": "album",
                "catalog_number": "CAT 42",
                "release_year": "2026",
                "track_position": "01",
                "track_artist": "Artist",
                "title": "Opening Track",
                "discogs_release_id": "12345",
            }
        )

        filename, file_format = recorder_app._recording_filename_from_request(
            {"filename_template": "release_track"},
            metadata,
            "flac",
        )

        self.assertEqual(file_format, "flac")
        self.assertEqual(
            filename,
            "Artist - An Album (CAT 42, 2026)/01. Artist - Opening Track.flac",
        )
        self.assertTrue(
            Path(
                self.root.name,
                "Artist - An Album (CAT 42, 2026)",
            ).is_dir()
        )

    def _write_wav(self, name, seconds=3, rate=8000):
        path = Path(self.root.name, name)
        recorder = WavRecorder(str(path), rate, 1, 16)
        for second in range(seconds):
            recorder.write(((second + 1) * 8192).to_bytes(2, "little") * rate)
        recorder.close()
        return path

    def test_markers_are_saved_and_follow_the_recording(self):
        recording = self._write_wav("side.wav")
        saved = self.client.put("/api/recordings/markers", json={
            "path": "side.wav",
            "markers": [{"start": 2, "label": "Two"}, {"start": 0.5, "label": "One"}],
        })
        self.assertEqual(saved.status_code, 200)
        labels = Path(f"{recording}.labels.txt")
        self.assertEqual(
            labels.read_text(encoding="utf-8"),
            "0.500000\t0.500000\tOne\n2.000000\t2.000000\tTwo\n",
        )

        with self.client.get("/api/recordings/markers/export?path=side.wav") as export:
            self.assertEqual(export.data, labels.read_bytes())
        self.assertEqual(len(self.client.get("/api/recordings").get_json()["recordings"]), 1)

        self.client.patch("/api/recordings", json={"path": "side.wav", "filename": "new"})
        markers = self.client.get("/api/recordings/markers?path=new.wav").get_json()["markers"]
        self.assertEqual([marker["label"] for marker in markers], ["One", "Two"])
        self.assertFalse(labels.exists())

        self.client.delete("/api/recordings", json={"path": "new.wav"})
        self.assertEqual(list(Path(self.root.name).iterdir()), [])

    def test_suggests_tracks_from_audio_and_discogs(self):
        rate = 8000
        noise = random.Random(4)
        path = Path(self.root.name, "side.wav")
        recorder = WavRecorder(str(path), rate, 1, 16)
        for seconds, level in ((3, 60), (30, 9000), (2, 60), (30, 9000)):
            second = b"".join(
                noise.randint(-level, level).to_bytes(2, "little", signed=True)
                for _ in range(rate)
            )
            recorder.write(second * seconds)
        recorder.close()
        Path(f"{path}.json").write_text(json.dumps({"discogs": {
            "release_id": 5, "mode": "side", "side": "A",
            "tracks": [
                {"title": "One", "duration_seconds": 28},
                {"title": "Two", "duration_seconds": None},
            ],
        }}))
        url = "/api/recordings/tracks/suggest?path=side.wav"

        result = self.client.get(url).get_json()

        self.assertEqual(result["listed"], 2)
        self.assertEqual([t["label"] for t in result["tracks"]], ["One", "Two"])
        self.assertEqual([t["basis"] for t in result["tracks"]], ["start", "gap"])
        self.assertAlmostEqual(result["tracks"][0]["start"], 2.8, delta=0.3)
        self.assertAlmostEqual(result["tracks"][1]["start"], 34.8, delta=0.3)
        self.assertFalse(Path(f"{path}.labels.txt").exists())
        self.assertEqual(self.client.get(f"{url}&origin=nan").status_code, 400)
        recorder_app.wav_recorder = SimpleNamespace(path="other.wav")
        recorder_app.is_recording = True
        self.assertEqual(self.client.get(url).status_code, 409)

    def test_click_api_keeps_manual_clicks_and_never_changes_audio(self):
        path = Path(self.root.name, "side.wav")
        write_clicky_wav(path, [2.0, 6.0])
        original = path.read_bytes()
        base = "/api/recordings/clicks"
        marked = self.client.post(f"{base}/mark", json={"path": "side.wav", "time": 2.4})
        self.assertEqual(marked.status_code, 200)
        self.assertAlmostEqual(marked.get_json()["click"]["start"], 2.0, delta=0.001)

        detected = self.client.post(f"{base}/detect", json={"path": "side.wav"}).get_json()

        self.assertEqual(detected["detected"], 2)
        self.assertEqual([c["label"].split()[0] for c in detected["clicks"]], ["manual", "auto"])
        self.assertEqual(self.client.get(f"{base}?path=side.wav").get_json()["clicks"], detected["clicks"])

        removed = self.client.delete(
            base, json={"path": "side.wav", "start": detected["clicks"][1]["start"]}
        )
        self.assertEqual(len(removed.get_json()["clicks"]), 1)
        self.assertEqual(path.read_bytes(), original)
        for body, status in (
            ({"path": "side.wav", "time": 4}, 404),
            ({"path": "side.wav", "time": "4"}, 400),
            ({"path": "../side.wav", "time": 4}, 400),
        ):
            self.assertEqual(self.client.post(f"{base}/mark", json=body).status_code, status)
        self.client.patch("/api/recordings", json={"path": "side.wav", "filename": "new"})
        self.assertTrue(Path(self.root.name, "new.wav.clicks.txt").exists())
        recorder_app.wav_recorder = SimpleNamespace(path="other.wav")
        recorder_app.is_recording = True
        busy = self.client.post(f"{base}/detect", json={"path": "new.wav"})
        self.assertEqual(busy.status_code, 409)

    def test_imports_labels_and_clears_markers(self):
        recording = self._write_wav("side.wav")
        request = {"path": "side.wav", "labels": "1.5\t1.5\tImported\n"}
        imported = self.client.put("/api/recordings/markers", json=request)
        self.assertEqual(
            imported.get_json()["markers"], [{"start": 1.5, "end": 1.5, "label": "Imported"}]
        )

        broken = self.client.put(
            "/api/recordings/markers", json={"path": "side.wav", "labels": "nonsense"}
        )
        self.assertEqual(broken.status_code, 400)
        self.assertTrue(Path(f"{recording}.labels.txt").exists())

        self.client.put("/api/recordings/markers", json={"path": "side.wav", "markers": []})
        self.assertFalse(Path(f"{recording}.labels.txt").exists())

    def test_marker_api_rejects_unsafe_and_active_recordings(self):
        recording = self._write_wav("side.wav")
        for path, status in (("../side.wav", 400), ("missing.wav", 404)):
            response = self.client.put(
                "/api/recordings/markers", json={"path": path, "markers": []}
            )
            self.assertEqual(response.status_code, status)
        recorder_app.wav_recorder = SimpleNamespace(path=str(recording))
        active = self.client.put(
            "/api/recordings/markers", json={"path": "side.wav", "markers": []}
        )
        self.assertEqual(active.status_code, 409)

    def _tags(self, path):
        found = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format_tags", "-of", "json", str(path)],
            capture_output=True, text=True, check=True,
        ).stdout)["format"].get("tags", {})
        return {key.lower(): value for key, value in found.items()}

    def _pcm(self, path):
        return subprocess.run(
            ["ffmpeg", "-v", "error", "-i", str(path), "-f", "s24le", "-c:a", "pcm_s24le", "-"],
            capture_output=True, check=True,
        ).stdout

    def test_recorders_write_tags_without_changing_audio(self):
        tags = file_tags({
            "title": "Één",
            "artist": "Band",
            "discogs_release_id": "42",
            "rip": {"by": "Someone", "turntable": "SL-1200", "notes": "wet\nclean",
                    "date": "2026-12-24T20:00:00+01:00", "sample_rate": 96000, "bit_depth": 24},
        })
        for channels in (1, 2):
            pcm = random.Random(2).randbytes(3 * channels * 9601)
            for extension, recorder_class in (
                ("wav", WavRecorder), ("aiff", AiffRecorder), ("flac", FlacRecorder)
            ):
                with self.subTest(extension=extension, channels=channels):
                    path = Path(self.root.name, f"tagged{channels}.{extension}")
                    recorder = recorder_class(str(path), 96000, channels, 24, tags)
                    recorder.write(pcm)
                    recorder.close()
                    self.assertIsNone(recorder.tag_error)
                    self.assertTrue(self._pcm(path) == pcm, "audio differs")
                    found = self._tags(path)
                    self.assertEqual(found["title"], "Één")
                    self.assertEqual(found["artist"], "Band")
                    self.assertEqual(found["encoded_by"], "Someone")
                    self.assertEqual(
                        found["comment"],
                        "Ripped by Someone on 2026-12-24; Turntable: SL-1200; "
                        "Captured at 96 kHz, 24-bit; wet clean; "
                        "https://www.discogs.com/release/42",
                    )
                    if extension == "flac":
                        continue
                    size = path.stat().st_size
                    order = "little" if extension == "wav" else "big"
                    self.assertEqual(int.from_bytes(path.read_bytes()[4:8], order), size - 8)
                    write_tags(path, tags)
                    self.assertEqual(path.stat().st_size, size, "tags must be replaced")
                    write_tags(path, {"title": "New"})
                    self.assertEqual(self._tags(path), {"title": "New"})
                    self.assertTrue(self._pcm(path) == pcm, "audio differs after retagging")

    def test_replaces_tags_that_ffmpeg_put_before_the_audio(self):
        source, path = Path(self.root.name, "a.wav"), Path(self.root.name, "b.wav")
        recorder = WavRecorder(str(source), 48000, 2, 24)
        recorder.write(b"\x01\x02\x03" * 9600)
        recorder.close()
        write_gain_copy(source, path, 0, {"comment": "old", "title": "Old"})
        audio = self._pcm(path)
        write_tags(path, {"comment": "new"})
        self.assertEqual(self._tags(path).get("comment"), "new")
        self.assertNotIn("title", self._tags(path))
        self.assertEqual(self._pcm(path), audio)

    def test_a_full_disk_while_tagging_keeps_the_recording_valid(self):
        path = Path(self.root.name, "full.aiff")
        recorder = AiffRecorder(str(path), 48000, 2, 24, {"title": "A"})
        recorder.write(b"\x01\x02\x03" * 9600)
        with patch("audio_recorder.recording.write_tags", side_effect=OSError("disk full")):
            self.assertEqual(recorder.close(), 28800)
        self.assertIsInstance(recorder.tag_error, OSError)
        self.assertEqual(self._pcm(path), b"\x01\x02\x03" * 9600)

    def test_rip_presets_are_saved_replaced_and_deleted(self):
        def post(**body):
            return self.client.post("/api/rip-presets", json=body)

        self.assertEqual(self.client.get("/api/rip-presets").json, {"presets": []})
        post(name="Home", rip={"by": "A"})
        saved = post(name="home", rip={"by": "B", "unknown": "x"})
        self.assertEqual(saved.json, {"presets": [{"name": "home", "rip": {"by": "B"}}]})
        for body in ({"name": "", "rip": {"by": "A"}}, {"name": "x", "rip": {}},
                     {"name": "x", "rip": {"by": 3}}, {"name": "x", "rip": {"by": "a" * 81}}):
            self.assertEqual(post(**body).status_code, 400, body)
        self.assertEqual(self.client.get("/api/recordings").json["recordings"], [])
        delete = lambda: self.client.delete("/api/rip-presets", json={"name": "home"})
        self.assertEqual(delete().json, {"presets": []})
        self.assertEqual(delete().status_code, 404)

    def test_a_damaged_preset_file_is_not_overwritten(self):
        path = Path(self.root.name, ".rip-presets.json")
        path.write_text("{broken")
        response = self.client.post("/api/rip-presets", json={"name": "x", "rip": {"by": "A"}})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(path.read_text(), "{broken")

    def test_edited_rip_details_reach_every_new_copy(self):
        path = Path(self.root.name, "side.aiff")
        recorder = AiffRecorder(str(path), 48000, 2, 24)
        recorder.write(b"\x01\x02\x03" * 96000)
        recorder.close()
        original = path.read_bytes()
        sidecar = Path(f"{path}.json")
        capture = {"date": "2026-12-24T20:00:00+01:00", "sample_rate": 48000, "bit_depth": 24}
        history = [{"action": "repair", "clicks": 3, "source": "raw.aiff"}]
        sidecar.write_text(json.dumps({"title": "Side", "rip": capture, "history": history}))

        response = self.client.post("/api/recordings/rip", json={
            "path": "side.aiff",
            "rip": {"by": "Someone", "cartridge": "Ortofon", "date": "1999", "sample_rate": 1},
        })
        self.assertEqual(
            response.json["rip"], {**capture, "by": "Someone", "cartridge": "Ortofon"}
        )
        self.assertEqual(json.loads(sidecar.read_text())["history"], history)
        self.assertEqual(path.read_bytes(), original)

        Path(f"{path}.labels.txt").write_text("0\t0\tSong\n")
        self.client.post("/api/recordings/convert", json={"path": "side.aiff", "format": "mp3"})
        self.client.post("/api/recordings/tracks", json={"path": "side.aiff"})
        for name in ("side.mp3", "side/01. Song.aiff"):
            with self.subTest(name=name):
                target = Path(self.root.name, name)
                self.assertEqual(
                    json.loads(Path(f"{target}.json").read_text())["rip"], response.json["rip"]
                )
                comment = self._tags(target)["comment"]
                self.assertIn("Ripped by Someone on 2026-12-24; Cartridge: Ortofon", comment)
                self.assertIn("3 clicks repaired from raw.aiff", comment)

    def test_exported_tracks_are_sample_exact(self):
        rate = 96000
        frames = rate * 2
        for extension, recorder_class in (
            ("wav", WavRecorder), ("aiff", AiffRecorder), ("flac", FlacRecorder)
        ):
            with self.subTest(extension=extension):
                pcm = bytes(random.Random(1).randbytes(frames * 6))
                path = Path(self.root.name, f"side.{extension}")
                before = set(Path(self.root.name).iterdir()) | {path}
                recorder = recorder_class(str(path), rate, 2, 24)
                recorder.write(pcm)
                recorder.close()
                original = path.read_bytes()
                cut = 70_001
                Path(f"{path}.labels.txt").write_text(
                    f"{100 / rate:.6f}\t{100 / rate:.6f}\tOne\n{cut / rate:.6f}\t{cut / rate:.6f}\tTwo\n"
                )

                response = self.client.post("/api/recordings/tracks", json={"path": path.name})

                self.assertEqual(response.status_code, 200, response.get_json())
                self.assertEqual(response.get_json()["tracks"], 2)
                folder = Path(self.root.name, response.get_json()["folder"])
                decoded = [
                    subprocess.run(
                        ["ffmpeg", "-v", "error", "-i", str(folder / f"{name}.{extension}"),
                         "-f", "s24le", "-c:a", "pcm_s24le", "-"],
                        capture_output=True, check=True,
                    ).stdout
                    for name in ("01. One", "02. Two")
                ]
                self.assertTrue(decoded[0] == pcm[100 * 6:cut * 6], "first track differs")
                self.assertTrue(decoded[1] == pcm[cut * 6:], "second track differs")
                self.assertEqual(path.read_bytes(), original)
                self.assertEqual(
                    set(Path(self.root.name).iterdir()) - before,
                    {folder, Path(f"{path}.labels.txt")},
                )

    def test_track_export_keeps_earlier_exports_and_playable_aiff(self):
        path = Path(self.root.name, "side.aiff")
        recorder = AiffRecorder(str(path), 48000, 2, 24)
        recorder.write(b"\x01\x02\x03" * 96000)
        recorder.close()
        Path(f"{path}.labels.txt").write_text("0\t0\tSong\n")
        Path(f"{path}.json").write_text(json.dumps({"artist": "Band", "release_title": "LP"}))
        folders = [
            self.client.post("/api/recordings/tracks", json={"path": "side.aiff"}).get_json()["folder"]
            for _ in range(2)
        ]
        self.assertEqual(folders, ["side", "side_1"])

        with self.client.get(
            "/api/recordings/playback", query_string={"path": "side/01. Song.aiff"}
        ) as playback:
            self.assertEqual(playback.data[44:], b"\x01\x02\x03" * 96000)
        listed = {
            item["path"]: item["metadata"]
            for item in self.client.get("/api/recordings").get_json()["recordings"]
        }
        self.assertEqual(listed["side/01. Song.aiff"]["title"], "Song")
        self.assertEqual(listed["side/01. Song.aiff"]["release_title"], "LP")

    def test_track_export_refuses_without_markers_or_while_recording(self):
        self._write_wav("side.wav")
        request = {"path": "side.wav"}
        self.assertEqual(self.client.post("/api/recordings/tracks", json=request).status_code, 400)
        recorder_app.wav_recorder = SimpleNamespace(path="other.wav")
        recorder_app.is_recording = True
        self.assertEqual(self.client.post("/api/recordings/tracks", json=request).status_code, 409)
        self.assertEqual([p.name for p in Path(self.root.name).iterdir()], ["side.wav"])

    def test_generates_missing_waveform_but_not_while_recording(self):
        recording = self._write_wav("side.wav")
        url = "/api/recordings/waveform?path=side.wav"
        recorder_app.wav_recorder = SimpleNamespace(path="other.wav")
        recorder_app.is_recording = True
        self.assertEqual(self.client.get(url).status_code, 409)
        recorder_app.wav_recorder = None
        recorder_app.is_recording = False

        waveform = self.client.get(url).get_json()

        self.assertEqual(waveform["total_frames"], 24000)
        self.assertEqual(waveform["points"][0], [0.25, 0.25])
        self.assertEqual(waveform["points"][-1], [0.75, 0.75])
        self.assertTrue(Path(f"{recording}.waveform.json").exists())

    def test_loudness_is_saved_until_the_audio_changes(self):
        path = Path(self.root.name, "side.wav")
        write_tone(path, -20)
        original = path.read_bytes()
        url, body = "/api/recordings/loudness", {"path": "side.wav"}
        self.assertIsNone(self.client.get(url, query_string=body).get_json()["loudness"])

        measured = self.client.post(url, json=body).get_json()["loudness"]

        self.assertAlmostEqual(measured["integrated"], -20, delta=0.1)
        self.assertEqual(self.client.get(url, query_string=body).get_json()["loudness"], measured)
        self.assertEqual(path.read_bytes(), original)
        self.client.patch("/api/recordings", json={"path": "side.wav", "filename": "new"})
        renamed = {"path": "new.wav"}
        self.assertEqual(self.client.get(url, query_string=renamed).get_json()["loudness"], measured)
        write_tone(Path(self.root.name, "new.wav"), -30, seconds=5)
        self.assertIsNone(self.client.get(url, query_string=renamed).get_json()["loudness"])

        recorder_app.wav_recorder = SimpleNamespace(path="other.wav")
        recorder_app.is_recording = True
        self.assertEqual(self.client.post(url, json=renamed).status_code, 409)

    def test_repaired_copy_changes_only_approved_clicks(self):
        path = Path(self.root.name, "side.wav")
        write_clicky_wav(path, [2.0, 6.0, 9.0])
        original = path.read_bytes()
        base = "/api/recordings/clicks"
        body = {"path": "side.wav"}
        self.assertEqual(self.client.post(f"{base}/repair", json=body).status_code, 400)
        Path(self.root.name, "side.wav.json").write_text('{"title": "One"}')
        clicks = self.client.post(f"{base}/detect", json=body).get_json()["clicks"]
        self.assertEqual(len(clicks), 3)
        self.assertEqual(self.client.post(f"{base}/repair", json=body).status_code, 400)

        chosen = {**body, "start": clicks[1]["start"]}
        confirmed = self.client.post(f"{base}/confirm", json=chosen).get_json()["clicks"]
        self.assertEqual(
            [c["label"].split()[0] for c in confirmed], ["auto", "confirmed", "auto"]
        )
        again = self.client.post(f"{base}/detect", json=body).get_json()["clicks"]
        self.assertEqual([c["label"].split()[0] for c in again], ["auto", "confirmed", "auto"])
        preview = self.client.get(f"{base}/preview", query_string=chosen)
        self.assertEqual(preview.data[:4], b"RIFF")
        self.assertLess(self._peak(preview.data[44:]), 1000)

        result = self.client.post(f"{base}/repair", json=body).get_json()
        second = self.client.post(f"{base}/repair", json=body).get_json()

        self.assertEqual(result, {"path": "side (repaired).wav", "repaired": 1})
        self.assertEqual(second["path"], "side (repaired 2).wav")
        self.assertEqual(path.read_bytes(), original)
        copy = Path(self.root.name, result["path"]).read_bytes()
        # Only tags may follow the audio, and only the header holds the new file size.
        self.assertIn(b"clicks repaired from", copy[len(original):])
        copy = original[:8] + copy[8:len(original)]
        changed = [i for i in range(44, len(copy)) if copy[i] != original[i]]
        self.assertGreaterEqual((changed[0] - 44) // 4, round(clicks[1]["start"] * 48000))
        self.assertLess((changed[-1] - 44) // 4, round(clicks[1]["end"] * 48000))
        self.assertLess(self._peak(copy[44 + 4 * 287990:44 + 4 * 288030]), 1000)
        self.assertGreater(self._peak(copy[44:44 + 4 * 100000]), 10000)
        self.assertTrue(Path(self.root.name, f"{result['path']}.json").exists())
        self.assertEqual([p.name for p in Path(self.root.name).glob(".*")], [])

        recorder_app.wav_recorder = SimpleNamespace(path="other.wav")
        recorder_app.is_recording = True
        self.assertEqual(self.client.post(f"{base}/repair", json=body).status_code, 409)

    @staticmethod
    def _peak(pcm):
        return max(abs(value) for value in array("h", pcm))

    def test_waveform_detail_covers_only_the_requested_section(self):
        self._write_wav("side.wav")
        detail = self.client.get(
            "/api/recordings/waveform/detail?path=side.wav&start=0.9&duration=0.2"
        ).get_json()

        self.assertEqual(detail["total_frames"], 1600)
        self.assertEqual(detail["points"][0], [0.25, 0.25])
        self.assertEqual(detail["points"][-1], [0.5, 0.5])
        for section in ("start=-1&duration=1", "start=0&duration=61", "start=nan&duration=1"):
            response = self.client.get(
                f"/api/recordings/waveform/detail?path=side.wav&{section}"
            )
            self.assertEqual(response.status_code, 400)

    def test_recording_waveform_and_timer_use_recorded_audio_only(self):
        recorder_app.wav_recorder = SimpleNamespace(path="recording.aiff")
        recorder_app.is_recording = True
        live = PeakAccumulator(48000, 16, 2)
        live.add(b"\xff\x7f" * 2 * 48000)
        recorded = PeakAccumulator(48000, 16, 2)
        recorded.add(b"\x00\x20" * 2 * 24000)
        with patch.object(recorder_app, "live_waveform", live), patch.object(
            recorder_app, "recording_waveform", recorded
        ):
            status = self.client.get("/api/status").get_json()
            waveform = self.client.get("/api/waveform/recording").get_json()

        self.assertEqual(status["recording_elapsed"], 0.5)
        self.assertEqual(waveform["points"], [[0.25, 0.25, 0.25, 0.25]] * 10)

    def test_marks_tracks_while_recording(self):
        url = "/api/recording/markers"
        self.assertEqual(self.client.post(url, json={}).status_code, 409)
        path = Path(self.root.name, "side.aiff")
        labels = Path(f"{path}.labels.txt")
        tracks = [{"position": p, "title": t} for p, t in
                  (("A1", "Untitled"), ("A2", "Untitled"), ("A3", "Two"), ("A4", "End"))]
        Path(f"{path}.json").write_text(json.dumps(
            {"discogs": {"release_id": 5, "mode": "side", "side": "A", "tracks": tracks}}
        ))
        recorder_app.wav_recorder = SimpleNamespace(path=str(path))
        recorder_app.is_recording = True
        recorded = PeakAccumulator(48000, 16, 2)

        def mark(frames, label):
            recorded.total_frames = frames
            return self.client.post(url, json={"label": label})

        with patch.object(recorder_app, "recording_waveform", recorded):
            first = mark(4800, "Untitled").json
            self.assertEqual((first["marker"]["start"], first["next"]), (0.0, 1))
            self.assertEqual(first["tracks"][0], {"position": "A1", "title": "Untitled"})
            self.assertEqual(mark(48000, "Untitled").status_code, 409)  # pressed twice
            self.assertEqual(mark(96001, "Untitled").json["next"], 2)
            self.assertEqual(mark(480000, "End").json["next"], 4)  # one track skipped
            self.assertEqual(
                labels.read_text(),
                "0.000000\t0.000000\tUntitled\n1.500021\t1.500021\tUntitled\n"
                "9.500000\t9.500000\tEnd\n",
            )
            self.assertEqual(self.client.delete(url, json={"start": 4}).status_code, 404)
            left = self.client.delete(url, json={"start": 9.5}).json
            self.assertEqual((len(left["markers"]), left["next"]), (2, 2))
            self.assertEqual(self.client.get(url).json["markers"], left["markers"])
            with patch("app._write_text_atomically", side_effect=OSError("disk full")):
                self.assertEqual(mark(960000, "Two").status_code, 500)
            self.assertTrue(recorder_app._recording_active())

    def test_marker_follows_what_the_monitor_plays(self):
        url = "/api/recording/markers"
        path = Path(self.root.name, "side.aiff")
        recorder_app.wav_recorder = SimpleNamespace(path=str(path))
        recorder_app.is_recording = True
        recorded = PeakAccumulator(48000, 16, 2)
        recorded.total_frames = 480000  # 10 s
        stream = StreamPosition(48000, lead=2048)
        stream.add(960000, 48000)
        stream.add(1008000, 48000)
        stream.add(1152000, 480000)  # 2 s were dropped before this
        with patch.object(recorder_app, "recording_waveform", recorded), \
                patch.object(recorder_app, "recording_first_frame", 912000), \
                patch.dict(recorder_app.monitor_positions, {"a": stream}):
            heard = 2048 / 48000 + 3.5  # 1.5 s after the drop
            answer = self.client.get(f"{url}?monitor=a&heard={heard}").json
            self.assertEqual(answer["monitor_delay"], 3.5)
            body = {"label": "", "monitor": "a", "heard": heard}
            self.assertAlmostEqual(self.client.post(url, json=body).json["marker"]["start"], 6, delta=0.001)
            # Unknown streams and impossible positions count as listening directly.
            for monitor, at in (("b", 1), ("a", 900), ("a", "x"), ("a", None), (["a"], 1)):
                answer = self.client.post(url, json={"monitor": monitor, "heard": at}).json
                self.assertEqual(answer.get("marker", {"start": 9.5})["start"], 9.5)

    def test_automatic_markers_yield_to_hand_set_ones(self):
        path = Path(self.root.name, "side.aiff")
        labels = Path(f"{path}.labels.txt")
        Path(f"{path}.json").write_text(json.dumps({"discogs": {
            "release_id": 5, "mode": "side", "side": "A",
            "tracks": [{"position": "A1", "title": "One"}, {"position": "A2", "title": "Two"}],
        }}))
        recorder_app.wav_recorder = SimpleNamespace(path=str(path))
        active = recorder_app._active_recording_path()
        labels.write_text("5.000000\t5.000000\tOne\n")
        for start in (12, 200, 500):  # near a marker, a gap, and after the last track
            recorder_app._add_auto_marker(active, start)
        recorder_app._add_auto_marker(Path("other.aiff"), 100)
        self.assertEqual(labels.read_text(), "5.000000\t5.000000\tOne\n200.000000\t200.000000\tTwo\n")

        url = "/api/recording/auto-markers"
        self.assertFalse(self.client.get(url).json["enabled"])
        self.assertEqual(self.client.post(url, json={"enabled": "yes"}).status_code, 400)
        with patch("app._start_auto_marker") as start, patch.object(recorder_app, "auto_marker", None):
            start.return_value.recording = active
            self.assertTrue(self.client.post(url, json={"enabled": True}).json["enabled"])
            start.assert_called_once_with(active)
            self.client.post(url, json={"enabled": False})
            start.return_value.stop.assert_called_once()
        self.assertFalse(self.client.get(url).json["enabled"])

    def test_status_reports_recording_start_timestamp(self):
        recorder_app.wav_recorder = SimpleNamespace(path="recording.aiff")
        recorder_app.is_recording = True
        recorder_app.recording_started_at = 1_700_000_000.0

        status = self.client.get("/api/status")

        self.assertEqual(status.status_code, 200)
        self.assertTrue(status.json["recording"])
        self.assertEqual(status.json["recording_started_at"], 1_700_000_000.0)


if __name__ == "__main__":
    unittest.main()
