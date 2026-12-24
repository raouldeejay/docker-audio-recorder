"""A small stand-in for the Discogs account API; tests never use the real one."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl


class FakeDiscogs:
    def __init__(self, port=0):
        self.folders = {0: "All", 1: "Uncategorized", 7: "Ripped"}
        self.copies = []  # dicts with release, instance_id, folder_id
        self.lists = {}  # name -> [(type, id)]
        self.inventory = []  # (release, status)
        self.changes = []  # every request that would change an account
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                path, _, query = self.path.partition("?")
                self._answer(*fake.get(path, dict(parse_qsl(query))))

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.changes.append((self.path, json.loads(body) if body else None))
                self._answer(*fake.post(self.path, json.loads(body) if body else {}))

            def _answer(self, status, payload):
                if self.headers.get("Authorization") != "Discogs token=secret":
                    status, payload = 401, {}
                body = b"" if payload is None else json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    @staticmethod
    def _page(key, items, query, size=2):
        """Return small pages, so that tests always need more than one."""
        start = (int(query.get("page", 1)) - 1) * size
        pages = max(1, -(-len(items) // size))
        return 200, {"pagination": {"pages": pages}, key: items[start:start + size]}

    def get(self, path, query):
        if path == "/users/some%20user/inventory":
            return self._page("listings", [
                {"id": n, "status": status, "release": {"id": release}}
                for n, (release, status) in enumerate(self.inventory)
                if status == query["status"]
            ], query)
        if path == "/users/some%20user/lists":
            return self._page("lists", [
                {"id": n, "name": name} for n, name in enumerate(self.lists, start=1)
            ], query)
        found = re.fullmatch(r"/lists/(\d+)", path)
        if found and int(found[1]) <= len(self.lists):
            items = list(self.lists.values())[int(found[1]) - 1]
            return 200, {"items": [{"type": kind, "id": key} for kind, key in items]}
        if path == "/oauth/identity":
            return 200, {"id": 1, "username": "some user"}
        if path == "/users/some%20user/collection/folders":
            return 200, {"folders": [
                {"id": key, "name": name, "count": 0} for key, name in self.folders.items()
            ]}
        found = re.fullmatch(r"/users/some%20user/collection/releases/(\d+)", path)
        if found:
            return 200, {"releases": [
                {"id": copy["release"], "instance_id": copy["instance_id"],
                 "folder_id": copy["folder_id"], "date_added": "2020-01-01T00:00:00-08:00"}
                for copy in self.copies if copy["release"] == int(found[1])
            ]}
        return 404, {}

    def post(self, path, body):
        base = "/users/some%20user/collection/folders"
        if path == base:
            key = max(self.folders) + 1
            self.folders[key] = body["name"]
            return 201, {"id": key, "name": body["name"], "count": 0}
        add = re.fullmatch(base + r"/(\d+)/releases/(\d+)", path)
        if add:
            copy = {"release": int(add[2]), "instance_id": 100 + len(self.copies),
                    "folder_id": int(add[1])}
            self.copies.append(copy)
            return 201, {"instance_id": copy["instance_id"]}
        move = re.fullmatch(base + r"/(\d+)/releases/(\d+)/instances/(\d+)", path)
        for copy in self.copies:
            if move and copy == {"release": int(move[2]), "instance_id": int(move[3]),
                                 "folder_id": int(move[1])}:
                copy["folder_id"] = body["folder_id"]
                return 204, None
        return 404, {}
