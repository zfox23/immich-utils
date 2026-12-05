"""A tiny fake of the Immich 3.4 endpoints used by game_screenshot_organizer.py.

- POST /assets takes multipart uploads; a file whose SHA-1 the owner already has comes back
  as status "duplicate", like the real server.
- POST /assets/bulk-upload-check rejects known checksums with the existing asset id.
- POST /search/metadata understands the 3.2+ `filter` object (originalFileName.in, tagIds.any,
  visibility.in) and pages with `nextCursor`.
- PUT /tags upserts tag paths (creating parents), PUT /tags/assets assigns tags in bulk.
"""

import hashlib
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root, for the shared package
from shared.testing import FakeServer, RawBody  # noqa: E402

API_KEY = "test-key"


def new_id() -> str:
    return str(uuid.uuid4())


class FakeImmich(FakeServer):
    def __init__(self):
        super().__init__()
        self.me = {"id": new_id(), "name": "Gamer", "email": "gamer@example.com"}
        self.assets = {}
        self.tags = {}  # id -> {"id", "name", "value", "parentId"}
        self.uploads = []  # form dicts of POST /assets
        self.page_size_limit = None

    # --- setup helpers ---------------------------------------------------------------
    def add_asset(self, name, data=b"", taken="2026-01-01T00:00:00.000Z", owner=None, trashed=False, checksum=None):
        aid = new_id()
        self.assets[aid] = {"id": aid, "ownerId": owner or self.me["id"], "originalFileName": name,
                            "localDateTime": taken, "fileCreatedAt": taken, "visibility": "timeline",
                            "checksum": checksum or hashlib.sha1(data).hexdigest(), "isTrashed": trashed, "tags": set()}
        return aid

    def upsert_tag(self, value):
        parent = None
        path = []
        for part in value.split("/"):
            path.append(part)
            v = "/".join(path)
            existing = next((t for t in self.tags.values() if t["value"] == v), None)
            if not existing:
                tid = new_id()
                existing = {"id": tid, "name": part, "value": v, "parentId": parent,
                            "createdAt": "2026-01-01T00:00:00.000Z", "updatedAt": "2026-01-01T00:00:00.000Z"}
                self.tags[tid] = existing
            parent = existing["id"]
        return existing

    def tag_values(self, asset_id):
        return sorted(self.tags[t]["value"] for t in self.assets[asset_id]["tags"])

    def by_name(self, name):
        return [a for a in self.assets.values() if a["originalFileName"] == name]

    # --- search ----------------------------------------------------------------------
    def matches(self, a, flt):
        if a["isTrashed"]:
            return False
        if "originalFileName" in flt and a["originalFileName"] not in flt["originalFileName"]["in"]:
            return False
        if "tagIds" in flt and not (a["tags"] & set(flt["tagIds"]["any"])):
            return False
        if "visibility" in flt and a["visibility"] not in flt["visibility"]["in"]:
            return False
        return True

    def dto(self, a):
        return {k: v for k, v in a.items() if k not in ("tags", "data")}

    # --- server ------------------------------------------------------------------------
    def handle(self, method, path, q, body, api_key):
        if api_key != API_KEY:
            return 401, {"message": "Invalid API key"}
        if method == "GET" and path == "/api/users/me":
            return 200, self.me
        if method == "POST" and path == "/api/assets/bulk-upload-check":
            results = []
            for item in body["assets"]:
                hit = next((a for a in self.assets.values()
                            if a["ownerId"] == self.me["id"] and a["checksum"] == item["checksum"]), None)
                if hit:
                    results.append({"id": item["id"], "action": "reject", "reason": "duplicate",
                                    "assetId": hit["id"], "isTrashed": hit["isTrashed"]})
                else:
                    results.append({"id": item["id"], "action": "accept"})
            return 200, {"results": results}
        if method == "POST" and path == "/api/assets":
            if not isinstance(body, RawBody) or not body.content_type.startswith("multipart/form-data"):
                return 400, {"message": "expected multipart"}
            form = body.form()
            missing = {"assetData", "fileCreatedAt", "fileModifiedAt"} - set(form)
            unknown = set(form) - {"assetData", "fileCreatedAt", "fileModifiedAt", "filename", "duration",
                                   "isFavorite", "visibility", "sidecarData", "livePhotoVideoId", "metadata"}
            if missing or unknown:
                return 400, {"message": f"missing {sorted(missing)} unknown {sorted(unknown)}"}
            filename, data = form["assetData"]
            with self.lock:
                self.uploads.append(form)
                checksum = hashlib.sha1(data).hexdigest()
                dup = next((a for a in self.assets.values()
                            if a["ownerId"] == self.me["id"] and a["checksum"] == checksum), None)
                if dup:
                    return 200, {"id": dup["id"], "status": "duplicate"}
                aid = self.add_asset(form.get("filename") or filename, data, taken=form["fileCreatedAt"][:19] + ".000Z")
                self.assets[aid]["data"] = data
            return 201, {"id": aid, "status": "created"}
        if method == "POST" and path == "/api/search/metadata":
            unknown = set(body) - {"filter", "size", "cursor"}
            if unknown:
                return 400, {"message": f"unexpected fields {sorted(unknown)}"}
            size = min(body.get("size", 250), self.page_size_limit or 1000)
            offset = int(body.get("cursor") or 0)
            hits = [a for a in self.assets.values() if self.matches(a, body["filter"])]
            items = hits[offset:offset + size]
            nxt = str(offset + size) if offset + size < len(hits) else None
            return 200, {"assets": {"items": [self.dto(a) for a in items], "count": len(items), "nextCursor": nxt,
                                    "nextPage": None, "total": len(hits), "facets": []},
                         "albums": {"items": []}}
        if method == "GET" and path == "/api/tags":
            return 200, list(self.tags.values())
        if method == "PUT" and path == "/api/tags":
            return 200, [self.upsert_tag(v) for v in body["tags"]]
        if method == "PUT" and path == "/api/tags/assets":
            count = 0
            for aid in body["assetIds"]:
                for tid in body["tagIds"]:
                    if tid not in self.tags or aid not in self.assets:
                        return 400, {"message": "bad id"}
                    if tid not in self.assets[aid]["tags"]:
                        self.assets[aid]["tags"].add(tid)
                        count += 1
            return 200, {"count": count}
        return 404, {"message": f"no route {method} {path}"}
