"""Small, dependency-free Discogs API client for recording metadata import."""

import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


class DiscogsError(Exception):
    """An expected Discogs configuration or upstream API error."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


class DiscogsClient:
    """Fetch release metadata without exposing the API token to browsers."""

    def __init__(self, token, base_url="https://api.discogs.com"):
        self.token = (token or "").strip()
        self.base_url = base_url.rstrip("/")

    def _get_json(self, path, params=None):
        url = f"{self.base_url}/{path.lstrip('/')}"
        if params:
            url = f"{url}?{urlencode(params)}"
        headers = {
            "User-Agent": "docker-audio-recorder/1.0",
            "Accept": "application/vnd.discogs.v2.discogs+json",
        }
        if self.token:
            headers["Authorization"] = f"Discogs token={self.token}"
        request = Request(
            url,
            headers=headers,
        )
        try:
            with urlopen(request, timeout=10) as response:
                payload = json.load(response)
        except HTTPError as error:
            if error.code == 401:
                raise DiscogsError("Discogs rejected the configured API token", 502) from error
            if error.code == 429:
                raise DiscogsError("Discogs rate limit reached; try again shortly", 429) from error
            raise DiscogsError("Discogs request failed", 502) from error
        except (URLError, TimeoutError, json.JSONDecodeError) as error:
            raise DiscogsError("Discogs is unavailable; try again shortly", 502) from error

        if not isinstance(payload, dict):
            raise DiscogsError("Discogs returned an invalid response", 502)
        return payload

    @staticmethod
    def _artists(artists):
        if not isinstance(artists, list):
            return ""
        names = [
            artist.get("name", "").strip()
            for artist in artists
            if isinstance(artist, dict) and isinstance(artist.get("name"), str)
        ]
        return ", ".join(name for name in names if name)

    def search_releases(self, query):
        """Return compact release cards for the browser selector."""
        payload = self._get_json(
            "database/search",
            {"q": query, "type": "release", "per_page": 25},
        )
        results = []
        for item in payload.get("results", []):
            if not isinstance(item, dict) or not isinstance(item.get("id"), int):
                continue
            title = item.get("title", "")
            if not isinstance(title, str):
                title = ""
            artist, separator, release_title = title.partition(" - ")
            if not separator:
                artist, release_title = "", title
            labels = item.get("label", [])
            formats = item.get("format", [])
            thumbnail = item.get("thumb", "")
            results.append(
                {
                    "id": item["id"],
                    "artist": artist,
                    "title": release_title,
                    "year": item.get("year", ""),
                    "country": item.get("country", ""),
                    "label": labels[0] if isinstance(labels, list) and labels else "",
                    "catalog_number": item.get("catno", ""),
                    "format": ", ".join(formats) if isinstance(formats, list) else "",
                    "thumbnail": thumbnail if isinstance(thumbnail, str) else "",
                }
            )
        return results

    @staticmethod
    def _track_position(position):
        """Return the Discogs side, medium, and sequence from a track position."""
        side_match = re.fullmatch(r"([A-Za-z]+)(\d+)", position.strip())
        if side_match:
            return side_match.group(1).upper(), "", int(side_match.group(2))
        # A side holding a single track is usually listed as just "A" (or "AA").
        single_track_side = re.fullmatch(r"([A-Za-z])\1?", position.strip())
        if single_track_side:
            return single_track_side.group(0).upper(), "", None
        disc_match = re.fullmatch(r"(\d+)-(\d+)", position.strip())
        if disc_match:
            return "", disc_match.group(1), int(disc_match.group(2))
        return "", "", None

    @staticmethod
    def _duration_seconds(duration):
        """Convert Discogs' H:MM:SS or M:SS duration into seconds when valid."""
        if not isinstance(duration, str) or not re.fullmatch(r"\d+(?::\d{1,2}){1,2}", duration):
            return None
        parts = [int(part) for part in duration.split(":")]
        if any(part >= 60 for part in parts[1:]):
            return None
        if len(parts) == 2:
            return parts[0] * 60 + parts[1]
        return parts[0] * 3600 + parts[1] * 60 + parts[2]

    def get_release(self, release_id):
        """Return release metadata and its selectable track list."""
        payload = self._get_json(f"releases/{release_id}")
        labels = payload.get("labels", [])
        primary_label = labels[0] if isinstance(labels, list) and labels else {}
        if not isinstance(primary_label, dict):
            primary_label = {}
        formats = payload.get("formats", [])
        primary_format = formats[0] if isinstance(formats, list) and formats else {}
        if not isinstance(primary_format, dict):
            primary_format = {}
        format_descriptions = primary_format.get("descriptions", [])
        if not isinstance(format_descriptions, list):
            format_descriptions = []
        images = payload.get("images", [])
        primary_image = next(
            (
                image
                for image in images
                if isinstance(image, dict) and image.get("type") == "primary"
            ),
            {},
        )
        if not primary_image and isinstance(images, list) and images:
            primary_image = images[0] if isinstance(images[0], dict) else {}

        tracks = []
        for track in payload.get("tracklist", []):
            if not isinstance(track, dict) or track.get("type_") not in (None, "track"):
                continue
            title = track.get("title", "")
            position = track.get("position", "")
            if not isinstance(title, str) or not isinstance(position, str):
                continue
            side, medium, sequence = self._track_position(position)
            duration = track.get("duration", "")
            tracks.append(
                {
                    "position": position,
                    "title": title,
                    "artist": self._artists(track.get("artists")) or self._artists(payload.get("artists")),
                    "duration": duration,
                    "duration_seconds": self._duration_seconds(duration),
                    "side": side,
                    "medium": medium,
                    "sequence": sequence,
                }
            )

        return {
            "id": payload.get("id", release_id),
            "title": payload.get("title", ""),
            "artist": self._artists(payload.get("artists")),
            "year": str(payload.get("year", "") or ""),
            "label": primary_label.get("name", ""),
            "catalog_number": primary_label.get("catno", ""),
            "release_type": primary_format.get("name", ""),
            "format": ", ".join(
                [primary_format.get("name", ""), *format_descriptions]
            ).strip(", "),
            "thumbnail": primary_image.get("uri150", primary_image.get("uri", "")),
            "tracks": tracks,
        }
