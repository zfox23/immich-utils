#!/usr/bin/env python3
"""
Organize a folder of game screenshots, tag them by game, and upload the new ones to Immich.

The folder has one subfolder per game, plus an inbox subfolder (default "Steam") where Steam
saves screenshots named <appid>_<YYYYMMDDhhmmss>_<n>.<ext>. Each run:
  1. moves every Steam screenshot into the folder of its game (names come from the Steam store),
  2. writes the tag "Game Screenshots/<game>" into each image with exiftool (plus a capture date
     taken from the Steam filename when the image has none),
  3. uploads files that aren't on Immich yet and tags the assets through the API.

Running it again is safe: files already in place, tagged or uploaded are left alone.

Requires Python 3.9+, the repo's shared/ folder and exiftool. Run with --help for options.
See README.md for setup.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # repo root, for the shared package
from shared.config import ConfigError, load_config  # noqa: E402
from shared.immich_client import STOP, Cancelled, ImmichClient, ImmichHTTPError, http_error_hint  # noqa: E402

__version__ = "1.0.0"

SCRIPT_DIR = Path(__file__).resolve().parent
CACHE_FILE = SCRIPT_DIR / "steam_names.json"
FILE_CACHE = SCRIPT_DIR / "file_cache.json"

IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif", ".jxl", ".bmp", ".gif", ".avif"}
VIDEO_EXT = {".mp4", ".webm", ".mov", ".mkv", ".m4v"}
# Image formats exiftool can write XMP into. Others (bmp) and videos are tagged through the API only.
EXIF_WRITABLE = {".png", ".jpg", ".jpeg", ".webp", ".heic", ".heif", ".jxl", ".gif", ".avif"}

STEAM_RE = re.compile(r"^(\d+)_(\d{14})_(\d+)\.([A-Za-z0-9]+)$")
SHORTCUT_MIN_ID = 2 ** 31  # IDs this large are "non-Steam game" shortcuts; the store doesn't know them
STEAM_API = "https://store.steampowered.com/api/appdetails?appids={}&filters=basic&l=english"
STEAM_DELAY = 1.5  # seconds between store lookups (the store allows about 200 per 5 minutes)
STEAM_MISS_RETRY_DAYS = 7
NAME_MATCH_HOURS = 24

DEFAULTS = {
    "tag_root": "Game Screenshots",
    "steam_folder": "Steam",
    "ignore_folders": ["thumbnails"],
    "game_names": {},
}
VISIBILITIES = ["timeline", "archive"]
CHECK_CHUNK = 1000
NAME_CHUNK = 200
SEARCH_PAGE_SIZE = 1000
TAG_CHUNK = 1000
EXIF_CHUNK = 200
WRITE_CHUNK = 50  # files per exiftool write; also how often progress updates and Ctrl-C can stop
CACHE_SAVE_EVERY = 30.0  # seconds; the file cache is saved this often during long steps
HASH_WORKERS = 4
SEARCH_WORKERS = 8
UPLOAD_WORKERS = 4
LIST_LIMIT = 20  # how many paths to show per problem list

log = logging.getLogger("game-screenshot-organizer")


# --------------------------------------------------------------------------------------
# Pure helpers (unit tested)
# --------------------------------------------------------------------------------------
@dataclass
class MediaFile:
    path: Path  # current location
    rel: Tuple[str, ...]  # path parts relative to the parent folder, at scan time
    kind: str  # "game" (in a game folder) | "inbox" (in the Steam folder) | "loose" (directly in the parent)
    is_video: bool
    appid: Optional[str] = None
    shot_time: Optional[dt.datetime] = None  # naive local time from a Steam filename
    game: Optional[str] = None  # game folder name = tag leaf; None means the file is skipped
    target: Optional[Path] = None  # where to move it, if it moves
    problem: Optional[str] = None  # "unknown-id" | "collision" | "outside"
    tags: List[str] = field(default_factory=list)  # TagsList read from the file
    exif_date: Optional[dt.datetime] = None
    write_tag: bool = False
    write_date: bool = False
    sha1: Optional[str] = None
    asset_id: Optional[str] = None
    found_by: Optional[str] = None  # "checksum" | "filename" | "trash" | "upload"


def parse_steam_name(name: str) -> Optional[Tuple[str, dt.datetime, int]]:
    """'2807960_20260912231322_1.png' -> ('2807960', datetime(2026, 9, 12, 23, 13, 22), 1)."""
    m = STEAM_RE.match(name)
    if not m:
        return None
    try:
        when = dt.datetime.strptime(m.group(2), "%Y%m%d%H%M%S")
    except ValueError:
        return None
    return m.group(1), when, int(m.group(3))


_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def clean_game_name(raw: Optional[str]) -> Optional[str]:
    """Make a game title usable as a Windows folder name and an Immich tag leaf."""
    if not raw:
        return None
    s = re.sub(r"[™®©℠]", "", str(raw))
    s = _FORBIDDEN.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip().rstrip(". ")
    if not s:
        return None
    if s.casefold() in _RESERVED:
        s += "_"
    return s


def normalize_key(name: str) -> str:
    """Compare folder names ignoring case, spaces and punctuation."""
    return "".join(ch for ch in name.casefold() if ch.isalnum())


def media_kind(name: str) -> Optional[str]:
    ext = os.path.splitext(name)[1].lower()
    if ext in IMAGE_EXT:
        return "image"
    if ext in VIDEO_EXT:
        return "video"
    return None


def classify(rel: Sequence[str], steam_folder: str) -> str:
    if len(rel) == 1:
        return "loose"
    if rel[0].casefold() == steam_folder.casefold():
        return "inbox"
    return "game"


class FolderIndex:
    """Game folders in the parent folder, found by normalized name."""

    def __init__(self, names: Iterable[str]):
        self.by_key: Dict[str, str] = {}
        for n in sorted(names):
            self.by_key.setdefault(normalize_key(n), n)
        self.new: Set[str] = set()

    def folder_for(self, game: str) -> str:
        key = normalize_key(game)
        if key not in self.by_key:
            self.by_key[key] = game
            self.new.add(game)
        return self.by_key[key]


def tag_value(root: str, game: str) -> str:
    return f"{root}/{game}"


def plan_file(f: MediaFile, parent: Path, names: Dict[str, Optional[str]], folders: FolderIndex,
              taken: Set[str]) -> None:
    """Decide f.game / f.target / f.problem. `taken` holds normcased target paths already claimed."""
    top = f.rel[0] if f.kind == "game" else None
    name = names.get(f.appid) if f.appid else None
    if f.appid and name:
        folder = folders.folder_for(name)
        if top is not None and normalize_key(top) == normalize_key(folder):
            f.game = top  # already in the right game folder (perhaps in a subfolder of it)
            return
        target = parent / folder / f.path.name
        key = os.path.normcase(str(target))
        if target.exists() or key in taken:
            f.problem = "collision"
            f.target = target
            return
        taken.add(key)
        f.game, f.target = folder, target
        return
    if f.kind == "game":
        f.game = top  # non-Steam file, or a Steam ID we can't name: the folder decides
        return
    f.problem = "unknown-id" if f.appid else "outside"


def stale_tags(tags: Iterable[str], root: str, keep: str) -> List[str]:
    """Other tags under the root, e.g. an old game name, which should be removed from the file."""
    prefix = root + "/"
    return [t for t in tags if t.startswith(prefix) and t != keep]


def parse_exif_date(value: Any) -> Optional[dt.datetime]:
    if not value:
        return None
    try:
        return dt.datetime.strptime(str(value)[:19], "%Y:%m:%d %H:%M:%S")
    except ValueError:
        return None


def capture_time(f: MediaFile) -> dt.datetime:
    """Best guess of when the shot was taken, as naive local time."""
    if f.exif_date:
        return f.exif_date
    if f.shot_time:
        return f.shot_time
    return dt.datetime.fromtimestamp(f.path.stat().st_mtime)


def name_match(asset: Dict[str, Any], when: dt.datetime) -> bool:
    """Is this server asset (same file name) the same shot as a local file taken at `when`?"""
    local = (asset.get("localDateTime") or asset.get("fileCreatedAt") or "")[:19]
    try:
        theirs = dt.datetime.fromisoformat(local)
    except ValueError:
        return True
    return abs(theirs - when) <= dt.timedelta(hours=NAME_MATCH_HOURS)


def utc_offset(when: dt.datetime) -> str:
    """'+02:00' for the local time zone's offset at a naive local time."""
    z = when.astimezone().strftime("%z")
    return f"{z[:3]}:{z[3:]}"


def iso_local(when: dt.datetime) -> str:
    return when.astimezone().isoformat(timespec="milliseconds")


def fmt_duration(seconds: float) -> str:
    s = int(seconds + 0.5)
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m {s % 60:02d}s"
    return f"{s // 3600}h {s % 3600 // 60:02d}m"


def plural(n: int, word: str) -> str:
    return f"{n:,} {word}" + ("" if n == 1 else "s")


def chunks(items: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for i in range(0, len(items), size):
        yield items[i:i + size]


def sha1_file(path: Path) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


# --------------------------------------------------------------------------------------
# Steam game names
# --------------------------------------------------------------------------------------
def fetch_json(url: str) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": f"immich-utils/{__version__}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


class SteamNames:
    """App ID -> cleaned game name, from config overrides, a local cache and the Steam store."""

    def __init__(self, overrides: Dict[str, str], cache_file: Path, fetch: Callable[[str], Any] = fetch_json,
                 delay: float = STEAM_DELAY, today: Optional[dt.date] = None):
        self.overrides = {str(k): clean_game_name(v) for k, v in (overrides or {}).items()}
        self.cache_file = cache_file
        self.fetch = fetch
        self.delay = delay
        self.today = today or dt.date.today()
        self.cache: Dict[str, Dict[str, Any]] = {}
        if cache_file.exists():
            try:
                self.cache = json.loads(cache_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                log.warning("Ignoring unreadable cache %s", cache_file)
        self.errors = 0
        self._last = 0.0

    def save(self) -> None:
        try:
            self.cache_file.write_text(json.dumps(self.cache, indent=1, sort_keys=True, ensure_ascii=False), encoding="utf-8")
        except OSError as e:
            log.warning("Could not save %s: %s", self.cache_file, e)

    def _cached(self, appid: str) -> Tuple[bool, Optional[str]]:
        entry = self.cache.get(appid)
        if not entry:
            return False, None
        if entry.get("name"):
            return True, entry["name"]
        try:
            checked = dt.date.fromisoformat(entry.get("checked", ""))
        except ValueError:
            return False, None
        return (self.today - checked).days < STEAM_MISS_RETRY_DAYS, None

    def needs_lookup(self, appid: str) -> bool:
        if appid in self.overrides or int(appid) >= SHORTCUT_MIN_ID:
            return False
        return not self._cached(appid)[0]

    def get(self, appid: str) -> Optional[str]:
        if appid in self.overrides:
            return self.overrides[appid]
        if int(appid) >= SHORTCUT_MIN_ID:
            return None
        hit, name = self._cached(appid)
        if hit:
            return clean_game_name(name)
        name, ok = self._lookup(appid)
        if ok:
            self.cache[appid] = {"name": name, "checked": self.today.isoformat()}
        return clean_game_name(name)

    def _lookup(self, appid: str) -> Tuple[Optional[str], bool]:
        """(name, ok). ok=False means the lookup failed and shouldn't be cached."""
        for attempt in range(4):
            wait = self._last + self.delay - time.monotonic()
            if wait > 0 and STOP.wait(wait):
                raise Cancelled()
            self._last = time.monotonic()
            try:
                data = self.fetch(STEAM_API.format(appid)) or {}
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < 3:
                    log.info("Steam store rate limit hit, waiting a minute...")
                    if STOP.wait(60):
                        raise Cancelled()
                    continue
                log.warning("Steam store lookup for %s failed: HTTP %s", appid, e.code)
                self.errors += 1
                return None, False
            except (OSError, ValueError) as e:
                log.warning("Steam store lookup for %s failed: %s", appid, e)
                self.errors += 1
                return None, False
            entry = data.get(appid) or {}
            if entry.get("success") and (entry.get("data") or {}).get("name"):
                return entry["data"]["name"], True
            return None, True
        self.errors += 1
        return None, False


# --------------------------------------------------------------------------------------
# File cache: tags, capture date and checksum per file, so unchanged files aren't read again
# --------------------------------------------------------------------------------------
class FileCache:
    """normcased path -> {"size", "mtime_ns", "tags", "date", "sha1"}. An entry is used only while
    the file's size and modified time match. exiftool -P keeps the modified time, but writing
    a tag changes the size, so the tool updates the entry itself after writing."""

    def __init__(self, path: Optional[Path]):
        self.path = path
        self.entries: Dict[str, Dict[str, Any]] = {}
        self.seen: Set[str] = set()
        self._saved = time.monotonic()
        self._lock = threading.RLock()
        if path and path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("files"), dict):
                    self.entries = data["files"]
            except (OSError, ValueError):
                log.warning("Ignoring unreadable cache %s", path)

    @staticmethod
    def _stamp(path: Path) -> Tuple[int, int]:
        st = path.stat()
        return st.st_size, st.st_mtime_ns

    def get(self, path: Path) -> Dict[str, Any]:
        """The cached fields for this file, or {} if there are none or the file changed."""
        key = _key(path)
        with self._lock:
            self.seen.add(key)
            e = self.entries.get(key)
        if not e:
            return {}
        try:
            if (e.get("size"), e.get("mtime_ns")) != self._stamp(path):
                return {}
        except OSError:
            return {}
        return e

    def put(self, path: Path, **fields: Any) -> None:
        """Merge fields into the entry. If the file changed since the entry was made, start afresh."""
        key = _key(path)
        with self._lock:
            self.seen.add(key)
        try:
            size, mtime = self._stamp(path)
        except OSError:
            return
        with self._lock:
            e = self.entries.get(key)
            if not e or (e.get("size"), e.get("mtime_ns")) != (size, mtime):
                # The file changed (usually: a tag was written). Its old checksum and the asset it
                # matched still identify it on Immich, so keep those.
                old = e or {}
                e = {"size": size, "mtime_ns": mtime}
                prev = old.get("sha1") or old.get("prev_sha1")
                if prev:
                    e["prev_sha1"] = prev
                if old.get("asset_id"):
                    e["asset_id"] = old["asset_id"]
            e.update({k: v for k, v in fields.items() if v is not None})
            self.entries[key] = e

    def moved(self, old: Path, new: Path) -> None:
        with self._lock:
            e = self.entries.pop(_key(old), None)
            self.seen.discard(_key(old))
            if e:
                self.entries[_key(new)] = e
                self.seen.add(_key(new))

    def save(self, prune_under: Optional[Path] = None, force: bool = True) -> None:
        """Write the cache. With prune_under, drop entries for files under that folder that this
        run didn't see (deleted or renamed)."""
        if not self.path or (not force and time.monotonic() - self._saved < CACHE_SAVE_EVERY):
            return
        with self._lock:
            self._saved = time.monotonic()
            entries = {k: dict(v) for k, v in self.entries.items()}
            if prune_under is not None:
                prefix = _key(prune_under).rstrip(os.sep) + os.sep
                entries = {k: v for k, v in entries.items() if k in self.seen or not k.startswith(prefix)}
            tmp = self.path.with_name(self.path.name + ".tmp")
            try:
                tmp.write_text(json.dumps({"version": 1, "files": entries}, separators=(",", ":")), encoding="utf-8")
                os.replace(tmp, self.path)
            except OSError as e:
                log.warning("Could not save %s: %s", self.path, e)


def date_to_json(d: Optional[dt.datetime]) -> Optional[str]:
    return d.isoformat() if d else None


def date_from_json(s: Optional[str]) -> Optional[dt.datetime]:
    try:
        return dt.datetime.fromisoformat(s) if s else None
    except ValueError:
        return None


# --------------------------------------------------------------------------------------
# exiftool
# --------------------------------------------------------------------------------------
def find_exiftool(configured: Optional[str]) -> Optional[str]:
    if configured:
        return configured
    found = shutil.which("exiftool")
    if found:
        return found
    candidates = []
    for env in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env)
        if base:
            candidates.append(Path(base) / ("Programs" if env == "LOCALAPPDATA" else "") / "ExifTool" / "ExifTool.exe")
    for c in candidates:
        if c.exists():
            return str(c)
    return None


@dataclass
class WriteJob:
    path: Path
    tag: str  # "Game Screenshots/Game"
    remove: List[str]  # stale tags under the root
    date: Optional[dt.datetime] = None


def _key(path: Any) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value]
    return [str(value)]


class ExifTool:
    def __init__(self, exe: str):
        self.exe = exe

    def _run(self, args: List[str], common: Sequence[str] = ()) -> subprocess.CompletedProcess:
        fd, argfile = tempfile.mkstemp(prefix="gso-", suffix=".args")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write("\n".join(args) + "\n")
            cmd = [self.exe, "-charset", "filename=utf8", "-@", argfile]
            if common:
                cmd += ["-common_args", "-charset", "filename=utf8", *common]
            # Own process group, so Ctrl-C reaches only this script and exiftool is never stopped
            # in the middle of rewriting a file.
            kw: Dict[str, Any] = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt"
                                  else {"start_new_session": True})
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kw)
            try:
                out, err = proc.communicate()
            except KeyboardInterrupt:
                STOP.set()
                sys.stderr.write("\nStopping after the current batch of files (Ctrl-C again to stop now)...\n")
                sys.stderr.flush()
                try:
                    out, err = proc.communicate()
                except KeyboardInterrupt:
                    proc.kill()
                    proc.communicate()
                    raise
            return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
        finally:
            os.unlink(argfile)

    def version(self) -> str:
        return subprocess.run([self.exe, "-ver"], capture_output=True, text=True, check=True).stdout.strip()

    def read(self, paths: Sequence[Path], progress: Optional[Callable[[int], None]] = None) -> Dict[str, Dict[str, Any]]:
        """normcased path -> {"tags": [...], "date": datetime|None}. progress(n) gets the count done so far."""
        out: Dict[str, Dict[str, Any]] = {}
        done = 0
        for chunk in chunks(list(paths), EXIF_CHUNK):
            res = self._run(["-json", "-TagsList", "-DateTimeOriginal", *[str(p) for p in chunk]])
            text = res.stdout.decode("utf-8", "replace").strip()
            if text:
                for item in json.loads(text):
                    out[_key(item.get("SourceFile"))] = {
                        "tags": _as_list(item.get("TagsList")),
                        "date": parse_exif_date(item.get("DateTimeOriginal")),
                    }
            elif res.returncode:
                log.warning("exiftool failed: %s", res.stderr.decode("utf-8", "replace").strip())
            done += len(chunk)
            if progress:
                progress(done)
        return out

    def write(self, jobs: Sequence[WriteJob]) -> None:
        for chunk in chunks(list(jobs), EXIF_CHUNK):
            args: List[str] = []
            for j in chunk:
                for old in j.remove:
                    args += [f"-TagsList-={old}", f"-HierarchicalSubject-={old.replace('/', '|')}"]
                hier = j.tag.replace("/", "|")
                args += [f"-TagsList-={j.tag}", f"-TagsList+={j.tag}",
                         f"-HierarchicalSubject-={hier}", f"-HierarchicalSubject+={hier}"]
                if j.date:
                    args += [f"-DateTimeOriginal={j.date.strftime('%Y:%m:%d %H:%M:%S')}",
                             f"-OffsetTimeOriginal={utc_offset(j.date)}"]
                args += [str(j.path), "-execute"]
            res = self._run(args, common=["-overwrite_original", "-P"])
            err = res.stderr.decode("utf-8", "replace").strip()
            if err:
                log.debug("exiftool: %s", err)


# --------------------------------------------------------------------------------------
# Immich queries
# --------------------------------------------------------------------------------------
def search_all(client: ImmichClient, search_filter: Dict[str, Any]) -> List[Dict[str, Any]]:
    assets: List[Dict[str, Any]] = []
    cursor: Optional[str] = None
    while True:
        body: Dict[str, Any] = {"filter": search_filter, "size": SEARCH_PAGE_SIZE}
        if cursor:
            body["cursor"] = cursor
        page = (client.post_json("/search/metadata", body) or {}).get("assets") or {}
        assets.extend(page.get("items") or [])
        cursor = page.get("nextCursor")
        if not cursor:
            return assets


def parallel_map(fn: Callable[[Any], Any], items: Sequence[Any], workers: int, label: str,
                 out: Callable[[str], None]) -> List[Any]:
    results: List[Any] = [None] * len(items)
    if not items:
        return results
    pool = ThreadPoolExecutor(max_workers=workers)
    try:
        futures = {pool.submit(fn, item): i for i, item in enumerate(items)}
        done = 0
        for fut in futures:
            results[futures[fut]] = fut.result()
            done += 1
            if done % 25 == 0 or done == len(items):
                out(f"\r  {label}: {done:,}/{len(items):,}")
        out("\n")
    except BaseException:
        STOP.set()
        pool.shutdown(wait=True, cancel_futures=True)
        raise
    pool.shutdown()
    return results


# --------------------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------------------
class Run:
    def __init__(self, cfg: Dict[str, Any], args: argparse.Namespace, client: Optional[ImmichClient],
                 exiftool: Optional[ExifTool], steam: SteamNames, out: Callable[[str], None] = None,
                 ask: Callable[[str], str] = None, cache: Optional[FileCache] = None):
        self.cfg = cfg
        self.cache = cache or FileCache(None)
        self.args = args
        self.client = client
        self.exif = exiftool
        self.steam = steam
        self.out = out or (lambda s: (sys.stdout.write(s), sys.stdout.flush()))
        self.ask = ask or input
        self.parent = Path(cfg["screenshots_folder"])
        self.root = cfg["tag_root"]
        self.steam_folder = cfg["steam_folder"]
        self.ignore = {s.casefold() for s in cfg["ignore_folders"]}
        self.failures = 0
        self.files: List[MediaFile] = []
        self.folders = FolderIndex([])
        self.tag_ids: Dict[str, str] = {}  # tag value -> id, for tags that exist on the server
        self.tagged: Dict[str, Set[str]] = {}  # tag value -> ids of assets that have it
        self.me_id: Optional[str] = None
        self.scanned = False

    def say(self, line: str = "") -> None:
        self.out(line + "\n")

    @property
    def upload(self) -> bool:
        return not self.args.no_upload

    def active(self) -> List[MediaFile]:
        return [f for f in self.files if f.game and not f.problem]

    # --- main ----------------------------------------------------------------------------
    def execute(self) -> int:
        if not self.parent.is_dir():
            self.say(f"Folder not found: {self.parent}")
            return 2
        try:
            return self._execute()
        finally:
            # Keep what was read even if the run stops early. Prune deleted files only after a full scan.
            self.cache.save(prune_under=self.parent if self.scanned else None)

    def _execute(self) -> int:
        if self.upload:
            me = self.client.get_json("/users/me")
            self.me_id = me["id"]
            self.say(f"Connected to Immich as {me.get('name')} <{me.get('email')}>.")
        self.scan()
        self.resolve_names()
        if not self.read_local_metadata():
            return 2
        if self.upload:
            self.check_server()
        self.print_summary()
        if self.args.dry_run:
            self.print_details()
            self.say("DRY RUN: nothing was moved, written, uploaded or tagged.")
            return 0
        if not self.has_work():
            self.say("Nothing to do.")
            return 1 if self.failures else 0
        if not self.args.yes and self.ask("Proceed? [y/N] ").strip().lower() not in ("y", "yes"):
            self.say("Cancelled. Nothing was changed.")
            return 0
        self.move_files()
        self.write_tags()
        if self.upload:
            self.upload_new()
            self.tag_on_server()
        self.say()
        self.say("Done." if not self.failures else f"Finished with {plural(self.failures, 'problem')} (see above).")
        return 1 if self.failures else 0

    # --- scan + plan ---------------------------------------------------------------------
    def scan(self) -> None:
        self.say(f"Scanning {self.parent}...")
        game_dirs: List[str] = []
        for dirpath, dirnames, filenames in os.walk(self.parent):
            here = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if d.casefold() not in self.ignore and not d.startswith((".", "$")))
            if here == self.parent:
                game_dirs = [d for d in dirnames if d.casefold() != self.steam_folder.casefold()]
            for name in sorted(filenames):
                kind = media_kind(name)
                if not kind:
                    continue
                path = here / name
                rel = path.relative_to(self.parent).parts
                f = MediaFile(path, rel, classify(rel, self.steam_folder), kind == "video")
                parsed = parse_steam_name(name)
                if parsed:
                    f.appid, f.shot_time, _ = parsed
                self.files.append(f)
        self.folders = FolderIndex(game_dirs)
        self.scanned = True

    def resolve_names(self) -> None:
        appids = sorted({f.appid for f in self.files if f.appid}, key=int)
        todo = [a for a in appids if self.steam.needs_lookup(a)]
        if todo:
            self.say(f"Looking up {plural(len(todo), 'Steam game name')} (about {len(todo) * STEAM_DELAY:.0f}s)...")
        names: Dict[str, Optional[str]] = {}
        try:
            for i, a in enumerate(appids):
                names[a] = self.steam.get(a)
                if a in todo:
                    self.out(f"\r  {todo.index(a) + 1}/{len(todo)}  {a}: {names[a] or '(unknown)'}" + " " * 20)
            if todo:
                self.out("\n")
        finally:
            self.steam.save()
        if self.steam.errors:
            self.say(f"{plural(self.steam.errors, 'Steam lookup')} failed (network?). Those files wait for the next run.")
        taken: Set[str] = set()
        for f in self.files:
            plan_file(f, self.parent, names, self.folders, taken)

    def final_path(self, f: MediaFile) -> Path:
        return f.target or f.path

    def read_local_metadata(self) -> bool:
        images = [f for f in self.active() if not f.is_video and f.path.suffix.lower() in EXIF_WRITABLE]
        if not images:
            return True
        if not self.exif:
            if self.args.dry_run:
                self.say("WARNING: exiftool not found, so this dry run can't tell which files already have the tag.")
                for f in images:
                    f.write_tag = True
                return True
            self.say("exiftool is needed to write tags into the files. Install it (e.g. 'winget install "
                     "OliverBetz.ExifTool'), or point --exiftool / \"exiftool\" in config.json at it.")
            return False
        todo = []
        for f in images:
            e = self.cache.get(f.path)
            if "tags" in e:
                f.tags, f.exif_date = list(e["tags"]), date_from_json(e.get("date"))
            else:
                todo.append(f)
        if todo:
            cached = len(images) - len(todo)
            self.say(f"Reading tags from {plural(len(todo), 'image')}"
                     + (f" ({cached:,} more remembered from earlier runs)" if cached else "") + "...")
            by_key = {_key(f.path): f for f in todo}

            def progress(n: int) -> None:
                self.out(f"\r  Reading tags: {n:,}/{len(todo):,}")
                self.cache.save(force=False)

            done = 0
            for chunk in chunks(todo, EXIF_CHUNK):
                meta = self.exif.read([f.path for f in chunk])
                for k, m in meta.items():
                    f = by_key.get(k)
                    if f:
                        f.tags, f.exif_date = m["tags"], m["date"]
                        self.cache.put(f.path, tags=f.tags, date=date_to_json(f.exif_date))
                done += len(chunk)
                progress(done)
                if STOP.is_set():
                    raise Cancelled()
            self.out("\n")
        for f in images:
            want = tag_value(self.root, f.game)
            f.write_date = bool(f.shot_time and not f.exif_date)
            f.write_tag = want not in f.tags or bool(stale_tags(f.tags, self.root, want)) or f.write_date
        return True

    # --- server checks -------------------------------------------------------------------
    def check_server(self) -> None:
        files = self.active()
        if not files:
            return
        todo = []
        for f in files:
            f.sha1 = self.cache.get(f.path).get("sha1")
            if not f.sha1:
                todo.append(f)

        def hash_one(f: MediaFile) -> None:
            if STOP.is_set():
                raise Cancelled()
            f.sha1 = sha1_file(f.path)
            self.cache.put(f.path, sha1=f.sha1)
            self.cache.save(force=False)

        if todo and len(todo) < len(files):
            self.say(f"{len(files) - len(todo):,} checksums remembered from earlier runs.")
        parallel_map(hash_one, todo, HASH_WORKERS, "Computing checksums", self.out)
        self.say("Checking which files Immich already has...")
        self.bulk_check([(f, f.sha1) for f in files])
        # Files changed since an earlier run (a tag written, then the run stopped before uploading)
        # may be on Immich under their checksum from before the change.
        prev = [(f, self.cache.get(f.path).get("prev_sha1")) for f in files if not f.asset_id]
        self.bulk_check([(f, h) for f, h in prev if h and h != f.sha1])
        self.load_server_tags()
        rest = [f for f in files if not f.asset_id]
        names = sorted({f.path.name for f in rest})
        found = parallel_map(
            lambda names_chunk: search_all(self.client, {"originalFileName": {"in": list(names_chunk)},
                                                         "visibility": {"in": VISIBILITIES}}),
            list(chunks(names, NAME_CHUNK)), SEARCH_WORKERS, "Searching by file name", self.out)
        by_name: Dict[str, List[Dict[str, Any]]] = {}
        for page in found:
            for a in page or []:
                if a.get("ownerId") == self.me_id:
                    by_name.setdefault(a.get("originalFileName"), []).append(a)
        for f in rest:
            when = capture_time(f)
            tagged = self.tagged.get(tag_value(self.root, f.game), set())
            known = self.cache.get(f.path).get("asset_id")
            # Same name and one of: the asset this file matched before its tag was written (an
            # interrupted run), already tagged with this game (uploaded, then tagged locally), or
            # taken around the same time.
            for a in sorted(by_name.get(f.path.name, []), key=lambda a: (a["id"] != known, a["id"] not in tagged)):
                if a["id"] == known or a["id"] in tagged or name_match(a, when):
                    f.asset_id, f.found_by = a["id"], "filename"
                    break

    def bulk_check(self, pairs: List[Tuple[MediaFile, str]]) -> None:
        for chunk in chunks(pairs, CHECK_CHUNK):
            body = {"assets": [{"id": str(i), "checksum": h} for i, (_, h) in enumerate(chunk)]}
            res = self.client.post_json("/assets/bulk-upload-check", body) or {}
            for r in res.get("results") or []:
                f = chunk[int(r["id"])][0]
                if r.get("action") == "reject" and r.get("assetId"):
                    f.asset_id = r["assetId"]
                    f.found_by = "trash" if r.get("isTrashed") else "checksum"
                    if f.found_by == "checksum":
                        self.cache.put(f.path, asset_id=f.asset_id)

    def load_server_tags(self) -> None:
        wanted = {tag_value(self.root, f.game) for f in self.active()}
        for t in self.client.get_json("/tags") or []:
            if t.get("value") in wanted:
                self.tag_ids[t["value"]] = t["id"]
        values = sorted(self.tag_ids)
        results = parallel_map(
            lambda v: search_all(self.client, {"tagIds": {"any": [self.tag_ids[v]]}, "visibility": {"in": VISIBILITIES}}),
            values, SEARCH_WORKERS, "Reading tagged assets", self.out)
        for v, assets in zip(values, results):
            self.tagged[v] = {a["id"] for a in assets or []}

    def needs_api_tag(self, f: MediaFile) -> bool:
        if not f.asset_id or f.found_by == "trash":
            return False
        return f.asset_id not in self.tagged.get(tag_value(self.root, f.game), set())

    def to_upload(self) -> List[MediaFile]:
        return [f for f in self.active() if not f.asset_id] if self.upload else []

    def has_work(self) -> bool:
        a = self.active()
        return any(f.target for f in a) or any(f.write_tag for f in a) or bool(self.to_upload()) \
            or any(self.needs_api_tag(f) for f in a)

    # --- reporting -----------------------------------------------------------------------
    def rel(self, p: Path) -> str:
        try:
            return str(p.relative_to(self.parent))
        except ValueError:
            return str(p)

    def print_summary(self) -> None:
        active = self.active()
        images = sum(1 for f in active if not f.is_video)
        games = {f.game for f in active}
        self.say()
        self.say(f"Found {plural(images, 'image')} and {plural(len(active) - images, 'video')} "
                 f"for {plural(len(games), 'game')}.")
        moves = [f for f in active if f.target]
        if moves:
            self.say(f"Steam screenshots to move: {len(moves):,}")
            per: Dict[str, int] = {}
            for f in moves:
                per[f.game] = per.get(f.game, 0) + 1
            for g in sorted(per, key=str.casefold):
                self.say(f"  {g}{' (new folder)' if g in self.folders.new else ''}: {per[g]:,}")
        writes = [f for f in active if f.write_tag]
        if writes:
            dated = sum(1 for f in writes if f.write_date)
            self.say(f"Images to tag with exiftool: {len(writes):,}"
                     + (f" ({dated:,} also get a capture date from the file name)" if dated else ""))
        if self.upload:
            by = {k: sum(1 for f in active if f.found_by == k) for k in ("checksum", "filename", "trash")}
            self.say(f"Already on Immich: {by['checksum'] + by['filename']:,} "
                     f"({by['checksum']:,} by checksum, {by['filename']:,} by file name and date)")
            self.say(f"To upload: {len(self.to_upload()):,}")
            n = sum(1 for f in active if self.needs_api_tag(f))
            self.say(f"Immich assets that still need the tag: {n:,} (plus every upload)")
        self.print_problems()
        self.say()

    def print_list(self, files: List[MediaFile], fmt: Callable[[MediaFile], str]) -> None:
        for f in files[:LIST_LIMIT]:
            self.say("    " + fmt(f))
        if len(files) > LIST_LIMIT:
            self.say(f"    ... and {len(files) - LIST_LIMIT:,} more")

    def print_problems(self) -> None:
        unknown = [f for f in self.files if f.problem == "unknown-id"]
        if unknown:
            ids: Dict[str, List[MediaFile]] = {}
            for f in unknown:
                ids.setdefault(f.appid, []).append(f)
            self.say(f"Unknown Steam game IDs ({plural(len(unknown), 'file')} left in place):")
            for appid, fs in sorted(ids.items(), key=lambda kv: int(kv[0])):
                kind = "non-Steam game shortcut" if int(appid) >= SHORTCUT_MIN_ID else "not found in the Steam store"
                self.say(f"    {appid} ({kind}): {plural(len(fs), 'file')}, e.g. {self.rel(fs[0].path)}")
            example = next(iter(ids))
            self.say(f"  Name them in config.json, e.g. \"game_names\": {{\"{example}\": \"My Game\"}}")
        coll = [f for f in self.files if f.problem == "collision"]
        if coll:
            self.say(f"Not moved because a file with the same name is already there ({len(coll):,}):")
            self.print_list(coll, lambda f: f"{self.rel(f.path)} -> {self.rel(f.target)}")
        outside = [f for f in self.files if f.problem == "outside"]
        if outside:
            self.say(f"Not in a game folder, left alone ({len(outside):,}):")
            self.print_list(outside, lambda f: self.rel(f.path))
        trash = [f for f in self.active() if f.found_by == "trash"]
        if trash:
            self.say(f"In Immich's trash, so not uploaded or tagged there ({len(trash):,}):")
            self.print_list(trash, lambda f: self.rel(f.path))

    def print_details(self) -> None:
        active = self.active()
        if not any(f.target or f.write_tag or (self.upload and (not f.asset_id or self.needs_api_tag(f))) for f in active):
            return
        self.say("Details:")
        for game in sorted({f.game for f in active}, key=str.casefold):
            lines = []
            for f in (f for f in active if f.game == game):
                acts = []
                if f.target:
                    acts.append(f"move from {self.rel(f.path.parent)}")
                if f.write_tag:
                    acts.append("write tag" + (" + date" if f.write_date else ""))
                if self.upload and not f.asset_id:
                    acts.append("upload")
                elif self.upload and self.needs_api_tag(f):
                    acts.append(f"tag on Immich (found by {f.found_by})")
                if acts:
                    lines.append(f"    {f.path.name}: {', '.join(acts)}")
            if lines:
                self.say(f"  {game}")
                for line in lines:
                    self.say(line)
        self.say()

    # --- changes -------------------------------------------------------------------------
    def move_files(self) -> None:
        moves = [f for f in self.active() if f.target]
        if not moves:
            return
        self.say(f"Moving {plural(len(moves), 'file')}...")
        for f in moves:
            try:
                f.target.parent.mkdir(parents=True, exist_ok=True)
                if f.target.exists():
                    raise FileExistsError(f"{f.target} already exists")
                shutil.move(str(f.path), str(f.target))
                self.cache.moved(f.path, f.target)
                f.path, f.target = f.target, None
            except OSError as e:
                self.say(f"  Could not move {self.rel(f.path)}: {e}")
                f.problem = "move-failed"
                self.failures += 1

    def write_tags(self) -> None:
        work: List[Tuple[MediaFile, WriteJob]] = []
        for f in self.active():
            if f.write_tag:
                want = tag_value(self.root, f.game)
                work.append((f, WriteJob(f.path, want, stale_tags(f.tags, self.root, want),
                                         f.shot_time if f.write_date else None)))
        if not work:
            return
        self.say(f"Writing tags into {plural(len(work), 'image')} (Ctrl-C stops safely after the current batch)...")
        bad: List[WriteJob] = []
        done = 0
        start = time.monotonic()
        for batch in chunks(work, WRITE_CHUNK):
            jobs = [j for _, j in batch]
            self.exif.write(jobs)
            meta = self.exif.read([j.path for j in jobs])
            for f, j in batch:
                m = meta.get(_key(j.path))
                if m:  # the file changed, so this replaces the old entry (and its checksum)
                    known = f.asset_id if f.found_by in ("checksum", "filename") else None
                    self.cache.put(j.path, tags=m["tags"], date=date_to_json(m["date"]), asset_id=known)
                if not m or j.tag not in m["tags"]:
                    bad.append(j)
            done += len(batch)
            elapsed = time.monotonic() - start
            left = elapsed / done * (len(work) - done)
            self.out(f"\r  Writing tags: {done:,}/{len(work):,}"
                     + (f", about {fmt_duration(left)} left" if done < len(work) else f" in {fmt_duration(elapsed)}")
                     + " " * 10)
            self.cache.save(force=False)
            if STOP.is_set():
                self.out("\n")
                raise Cancelled()
        self.out("\n")
        if bad:
            self.failures += len(bad)
            self.say(f"  exiftool could not tag {plural(len(bad), 'file')} (run with --verbose for details):")
            for j in bad[:LIST_LIMIT]:
                self.say(f"    {self.rel(j.path)}")

    def upload_one(self, f: MediaFile) -> Optional[str]:
        st = f.path.stat()
        created = f.shot_time or f.exif_date or dt.datetime.fromtimestamp(st.st_mtime)
        fields = {
            "fileCreatedAt": iso_local(created),
            "fileModifiedAt": iso_local(dt.datetime.fromtimestamp(st.st_mtime)),
            "filename": f.path.name,
        }
        try:
            res = self.client.upload_file("/assets", "assetData", f.path, fields) or {}
        except ImmichHTTPError as e:
            if e.status in (401, 403):
                raise
            self.out(f"\n  Upload failed for {self.rel(f.path)}: {e}\n")
            return None
        except OSError as e:
            self.out(f"\n  Upload failed for {self.rel(f.path)}: {e}\n")
            return None
        if res.get("id"):
            f.asset_id = res["id"]
            f.found_by = "upload" if res.get("status") != "duplicate" else "checksum"
        return res.get("id")

    def upload_new(self) -> None:
        todo = self.to_upload()
        if not todo:
            return
        self.say(f"Uploading {plural(len(todo), 'file')}...")
        try:
            parallel_map(self.upload_one, todo, UPLOAD_WORKERS, "Uploaded", self.out)
        except (KeyboardInterrupt, Cancelled):
            self.say("\nInterrupted. Tagging what was uploaded; run again to finish.")
            STOP.clear()
        self.failures += sum(1 for f in todo if not f.asset_id)

    def tag_on_server(self) -> None:
        by_tag: Dict[str, List[str]] = {}
        for f in self.active():
            if f.asset_id and (f.found_by in ("upload",) or self.needs_api_tag(f)):
                by_tag.setdefault(tag_value(self.root, f.game), []).append(f.asset_id)
        if not by_tag:
            return
        missing = sorted(v for v in by_tag if v not in self.tag_ids)
        if missing:
            for t in self.client.put_json("/tags", {"tags": missing}) or []:
                if t.get("value") in by_tag:
                    self.tag_ids[t["value"]] = t["id"]
        total = sum(len(set(v)) for v in by_tag.values())
        self.say(f"Tagging {plural(total, 'asset')} on Immich...")
        for value, ids in sorted(by_tag.items()):
            tag_id = self.tag_ids.get(value)
            if not tag_id:
                self.say(f"  Could not create the tag {value}.")
                self.failures += 1
                continue
            for chunk in chunks(sorted(set(ids)), TAG_CHUNK):
                try:
                    self.client.put_json("/tags/assets", {"tagIds": [tag_id], "assetIds": list(chunk)})
                except ImmichHTTPError as e:
                    if e.status in (401, 403):
                        raise
                    self.say(f"  Could not tag {plural(len(chunk), 'asset')} with {value}: {e}")
                    self.failures += 1


# --------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------
def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Move Steam screenshots into per-game folders, tag every screenshot with "
                    "'Game Screenshots/<game>', and upload new ones to Immich.",
    )
    p.add_argument("folder", nargs="?", help="The screenshots folder (default: screenshots_folder in config.json)")
    p.add_argument("--dry-run", action="store_true", help="Show what would happen, then exit without changing anything")
    p.add_argument("--yes", "-y", action="store_true", help="Don't ask for confirmation")
    p.add_argument("--no-upload", action="store_true", help="Only organize and tag local files; don't contact Immich")
    p.add_argument("--no-cache", action="store_true",
                   help="Read every file's tags and checksum again instead of using file_cache.json")
    p.add_argument("--exiftool", help="Path to exiftool (default: found on PATH or in the usual install folders)")
    p.add_argument("--config", help="Path to this script's config JSON (default: config.json next to this script)")
    p.add_argument("--server-url", dest="server_url", help="Immich URL (env IMMICH_URL)")
    p.add_argument("--api-key", dest="api_key", help="Immich API key (env IMMICH_API_KEY)")
    p.add_argument("--insecure", action="store_true", help="Don't verify the server's TLS certificate")
    p.add_argument("--verbose", action="store_true", help="More detailed logging")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None, out: Callable[[str], None] = None, ask: Callable[[str], str] = None,
         fetch: Callable[[str], Any] = fetch_json, cache_file: Path = CACHE_FILE, exiftool: Any = "auto",
         steam_delay: float = STEAM_DELAY, file_cache: Optional[Path] = FILE_CACHE) -> int:
    STOP.clear()
    args = parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING, format="%(message)s")
    required = () if args.no_upload else ("server_url", "api_key")
    try:
        cfg = load_config(SCRIPT_DIR, args.config, {"server_url": args.server_url, "api_key": args.api_key,
                                                    "screenshots_folder": args.folder, "exiftool": args.exiftool},
                          required=required)
    except ConfigError as e:
        print(f"Configuration error: {e}", file=sys.stderr)
        return 2
    for k, v in DEFAULTS.items():
        cfg.setdefault(k, v)
    if not cfg.get("screenshots_folder"):
        print("Configuration error: give the screenshots folder as an argument or set screenshots_folder "
              "in config.json.", file=sys.stderr)
        return 2
    if not isinstance(cfg["game_names"], dict) or not isinstance(cfg["ignore_folders"], list):
        print("Configuration error: game_names must be an object and ignore_folders a list.", file=sys.stderr)
        return 2
    cfg["tag_root"] = str(cfg["tag_root"]).strip("/ ")

    if exiftool == "auto":
        exe = find_exiftool(cfg.get("exiftool"))
        exiftool = ExifTool(exe) if exe else None
        if exiftool:
            try:
                log.debug("exiftool %s at %s", exiftool.version(), exe)
            except (OSError, subprocess.CalledProcessError) as e:
                print(f"Could not run exiftool at {exe}: {e}", file=sys.stderr)
                return 2
    client = None
    if not args.no_upload:
        client = ImmichClient(cfg["server_url"], cfg["api_key"], insecure=args.insecure,
                              user_agent=f"immich-game-screenshot-organizer/{__version__}", logger=log)
    steam = SteamNames(cfg["game_names"], cache_file, fetch, delay=steam_delay)
    try:
        cache = FileCache(None if args.no_cache else file_cache)
        return Run(cfg, args, client, exiftool, steam, out, ask, cache).execute()
    except (KeyboardInterrupt, Cancelled, EOFError):
        STOP.set()
        print("\nCancelled. Run again to pick up where this stopped.", file=sys.stderr)
        return 130
    except ImmichHTTPError as e:
        print(f"Server error: {e}{http_error_hint(e)}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"Error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
