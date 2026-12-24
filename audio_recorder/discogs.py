"""Small, dependency-free Discogs API client for metadata import and the collection."""

import json
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen


class DiscogsError(Exception):
    """An expected Discogs configuration or upstream API error."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


class DiscogsClient:
    """Use the Discogs API without exposing the API token to browsers."""

    def __init__(self, token, base_url="https://api.discogs.com"):
        self.token = (token or "").strip()
        self.base_url = base_url.rstrip("/")

    def _get_json(self, path, params=None):
        return self._request_json(path, params)

    def _request_json(self, path, params=None, body=None):
        """Send a GET, or a POST when there is a body to send."""
        url = f"{self.base_url}/{path.lstrip('/')}"
        if params:
            url = f"{url}?{urlencode(params)}"
        headers = {
            "User-Agent": "docker-audio-recorder/1.0",
            "Accept": "application/vnd.discogs.v2.discogs+json",
        }
        if self.token:
            headers["Authorization"] = f"Discogs token={self.token}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=headers)
        try:
            with urlopen(request, timeout=10) as response:
                content = response.read()
                if body is not None and not content:
                    return {}  # some changes are confirmed without content
                payload = json.loads(content)
        except HTTPError as error:
            if error.code == 401:
                raise DiscogsError("Discogs rejected the configured API token", 502) from error
            if error.code == 403:
                raise DiscogsError("Discogs does not allow this with the configured token", 502) from error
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
            {"q": query, "type": "release", "per_page": 100},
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
            account = item.get("user_data")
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
                    "in_collection": isinstance(account, dict) and account.get("in_collection") is True,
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

    def get_username(self):
        """Return the account that the token belongs to."""
        username = self._get_json("oauth/identity").get("username")
        if not isinstance(username, str) or not username:
            raise DiscogsError("Discogs did not say which account this token belongs to")
        return username

    @staticmethod
    def _collection_path(username, path):
        return f"users/{quote(username, safe='')}/collection/{path}"

    def get_folders(self, username):
        """Return the folders a release can be put in."""
        payload = self._get_json(self._collection_path(username, "folders"))
        return [
            {"id": folder["id"], "name": str(folder.get("name", ""))}
            for folder in payload.get("folders", [])
            if folder.get("id")  # folder 0 is "All", which only shows the other folders
        ]

    def get_copies(self, username, release_id):
        """Return every copy of a release in the collection."""
        payload = self._get_json(
            self._collection_path(username, f"releases/{release_id}"), {"per_page": 100}
        )
        return [
            {"instance_id": copy["instance_id"], "folder_id": copy["folder_id"]}
            for copy in payload.get("releases", [])
        ]

    def create_folder(self, username, name):
        folder = self._request_json(
            self._collection_path(username, "folders"), body={"name": name}
        )
        return {"id": folder["id"], "name": str(folder.get("name", name))}

    def add_release(self, username, folder_id, release_id):
        self._request_json(
            self._collection_path(username, f"folders/{folder_id}/releases/{release_id}"), body={}
        )

    def move_copy(self, username, copy, release_id, folder_id):
        self._request_json(
            self._collection_path(
                username,
                f"folders/{copy['folder_id']}/releases/{release_id}/instances/{copy['instance_id']}",
            ),
            body={"folder_id": folder_id},
        )

    def _pages(self, path, key, params=None, pause=0.0):
        """Yield every item of a paginated result."""
        page = pages = 1
        while page <= min(pages, 200):
            if page > 1:
                time.sleep(pause)
            payload = self._get_json(path, {**(params or {}), "per_page": 100, "page": page})
            yield from payload[key]
            pages = payload["pagination"]["pages"]
            page += 1

    def get_inventory(self, username, pause=1.0):
        """Return {release id: status} of everything for sale, in draft, or sold.

        A large inventory takes many requests, so they are spread out to leave
        room for searches within the limit per minute.
        """
        path = f"users/{quote(username, safe='')}/inventory"
        releases = {}
        for status in ("Sold", "Draft", "For Sale"):  # the last one wins for a release
            for listing in self._pages(path, "listings", {"status": status}, pause):
                if listing["status"] == status:
                    releases[listing["release"]["id"]] = status
        return releases

    def get_lists(self, username):
        lists = self._pages(f"users/{quote(username, safe='')}/lists", "lists")
        return sorted(
            ({"id": item["id"], "name": str(item["name"])} for item in lists),
            key=lambda item: item["name"].casefold(),
        )

    def get_list_releases(self, list_id):
        """Return the ids of the releases on a list. The API cannot change lists."""
        payload = self._get_json(f"lists/{list_id}")
        return [item["id"] for item in payload["items"] if item["type"] == "release"]
