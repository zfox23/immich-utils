"""Tests for game_screenshot_organizer.py: pure helpers, Steam names, exiftool, and full runs
against a fake Immich."""

import datetime as dt
import json
import os
import re
import shutil
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import game_screenshot_organizer as g  # noqa: E402
from fake_immich import API_KEY, FakeImmich  # noqa: E402
from shared import config as shared_config  # noqa: E402

ROOT = "Game Screenshots"


def png_bytes(seed: int = 0) -> bytes:
    """A valid 1x1 PNG; `seed` changes the pixel so files get different checksums."""
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    raw = b"\x00" + bytes([seed % 256, (seed // 256) % 256, 7])
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


# --------------------------------------------------------------------------------------
# Pure helpers
# --------------------------------------------------------------------------------------
class Helpers(unittest.TestCase):
    def test_parse_steam_name(self):
        self.assertEqual(g.parse_steam_name("2807960_20260912231322_1.png"),
                         ("2807960", dt.datetime(2026, 9, 12, 23, 13, 22), 1))
        self.assertEqual(g.parse_steam_name("2807960_20260912231322_12.JPG")[2], 12)
        for bad in ("2807960_2026091223132_1.png", "abc_20260912231322_1.png", "2807960_20261312231322_1.png",
                    "2807960_20260912231322.png", "x2807960_20260912231322_1.png"):
            self.assertIsNone(g.parse_steam_name(bad), bad)

    def test_clean_game_name(self):
        self.assertEqual(g.clean_game_name("Hollow Knight: Silksong"), "Hollow Knight Silksong")
        self.assertEqual(g.clean_game_name("DOOM™"), "DOOM")
        self.assertEqual(g.clean_game_name("  AC/DC  Live®... "), "AC DC Live")
        self.assertEqual(g.clean_game_name('What? "Really" <yes>|*'), "What Really yes")
        self.assertEqual(g.clean_game_name("con"), "con_")
        self.assertEqual(g.clean_game_name("Pokémon Legends: Z-A"), "Pokémon Legends Z-A")
        self.assertIsNone(g.clean_game_name("™ ?"))
        self.assertIsNone(g.clean_game_name(None))

    def test_normalize_key(self):
        self.assertEqual(g.normalize_key("Hollow Knight: Silksong"), g.normalize_key("hollow knight silksong"))
        self.assertNotEqual(g.normalize_key("Portal"), g.normalize_key("Portal 2"))

    def test_classify(self):
        self.assertEqual(g.classify(("a.png",), "Steam"), "loose")
        self.assertEqual(g.classify(("steam", "a.png"), "Steam"), "inbox")
        self.assertEqual(g.classify(("Steam", "sub", "a.png"), "Steam"), "inbox")
        self.assertEqual(g.classify(("Zelda", "a.png"), "Steam"), "game")

    def test_media_kind(self):
        self.assertEqual(g.media_kind("a.PNG"), "image")
        self.assertEqual(g.media_kind("a.mp4"), "video")
        self.assertIsNone(g.media_kind("desktop.ini"))

    def test_folder_index_reuses_existing_spelling(self):
        idx = g.FolderIndex(["Hollow Knight Silksong", "Zelda"])
        self.assertEqual(idx.folder_for("Hollow Knight: Silksong"), "Hollow Knight Silksong")
        self.assertEqual(idx.folder_for("New Game"), "New Game")
        self.assertEqual(idx.folder_for("new game"), "New Game")
        self.assertEqual(idx.new, {"New Game"})

    def test_stale_tags(self):
        tags = [f"{ROOT}/Old", f"{ROOT}/New", "Other/Thing", "Game Screenshots Extra/X"]
        self.assertEqual(g.stale_tags(tags, ROOT, f"{ROOT}/New"), [f"{ROOT}/Old"])

    def test_name_match(self):
        when = dt.datetime(2026, 9, 12, 23, 13, 22)
        self.assertTrue(g.name_match({"localDateTime": "2026-09-13T10:00:00.000Z"}, when))
        self.assertFalse(g.name_match({"localDateTime": "2026-09-15T10:00:00.000Z"}, when))
        self.assertTrue(g.name_match({}, when))

    def test_utc_offset_format(self):
        self.assertRegex(g.utc_offset(dt.datetime(2026, 1, 1, 12)), r"^[+-]\d\d:\d\d$")


class PlanFile(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gso-plan-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        (self.tmp / "Hollow Knight Silksong").mkdir()
        self.folders = g.FolderIndex(["Hollow Knight Silksong", "Other Game"])
        self.names = {"1": "Hollow Knight Silksong", "2": None}

    def make(self, *rel):
        path = self.tmp.joinpath(*rel)
        f = g.MediaFile(path, rel, g.classify(rel, "Steam"), False)
        parsed = g.parse_steam_name(rel[-1])
        if parsed:
            f.appid, f.shot_time, _ = parsed
        return f

    def plan(self, f, taken=None):
        g.plan_file(f, self.tmp, self.names, self.folders, taken if taken is not None else set())
        return f

    def test_inbox_steam_file_moves_to_existing_folder(self):
        f = self.plan(self.make("Steam", "1_20260101120000_1.png"))
        self.assertEqual((f.game, f.target, f.problem),
                         ("Hollow Knight Silksong", self.tmp / "Hollow Knight Silksong" / "1_20260101120000_1.png", None))

    def test_steam_file_in_right_folder_stays_even_nested(self):
        f = self.plan(self.make("hollow knight silksong", "bosses", "1_20260101120000_1.png"))
        self.assertEqual((f.game, f.target), ("hollow knight silksong", None))

    def test_steam_file_in_wrong_folder_moves(self):
        f = self.plan(self.make("Other Game", "1_20260101120000_1.png"))
        self.assertEqual(f.target.parent.name, "Hollow Knight Silksong")

    def test_unknown_id_in_inbox_is_reported(self):
        f = self.plan(self.make("Steam", "2_20260101120000_1.png"))
        self.assertEqual((f.game, f.problem), (None, "unknown-id"))

    def test_unknown_id_in_game_folder_uses_folder(self):
        f = self.plan(self.make("Other Game", "2_20260101120000_1.png"))
        self.assertEqual((f.game, f.problem, f.target), ("Other Game", None, None))

    def test_non_steam_outside_game_folders(self):
        self.assertEqual(self.plan(self.make("loose.png")).problem, "outside")
        self.assertEqual(self.plan(self.make("Steam", "notes.png")).problem, "outside")
        self.assertEqual(self.plan(self.make("Other Game", "x.png")).game, "Other Game")

    def test_collision_with_existing_file_and_with_other_move(self):
        (self.tmp / "Hollow Knight Silksong" / "1_20260101120000_1.png").write_bytes(b"x")
        f = self.plan(self.make("Steam", "1_20260101120000_1.png"))
        self.assertEqual(f.problem, "collision")
        taken = set()
        a = self.plan(self.make("Steam", "1_20260101120000_2.png"), taken)
        b = self.plan(self.make("Steam", "sub", "1_20260101120000_2.png"), taken)
        self.assertEqual((a.problem, b.problem), (None, "collision"))


# --------------------------------------------------------------------------------------
# Steam names
# --------------------------------------------------------------------------------------
class FakeSteam:
    def __init__(self, names):
        self.names = names
        self.calls = []

    def __call__(self, url):
        appid = re.search(r"appids=(\d+)", url).group(1)
        self.calls.append(appid)
        name = self.names.get(appid)
        if name is None:
            return {appid: {"success": False}}
        return {appid: {"success": True, "data": {"type": "game", "name": name, "steam_appid": int(appid)}}}


class SteamNamesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gso-steam-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cache = self.tmp / "cache.json"

    def test_override_cache_and_lookup(self):
        fetch = FakeSteam({"10": "Counter-Strike™", "20": "Hollow Knight: Silksong"})
        s = g.SteamNames({"20": "My: Name"}, self.cache, fetch, delay=0)
        self.assertEqual(s.get("10"), "Counter-Strike")
        self.assertEqual(s.get("20"), "My Name")
        self.assertEqual(s.get("3000000000"), None)  # shortcut: no lookup
        self.assertEqual(fetch.calls, ["10"])
        s.save()
        s2 = g.SteamNames({}, self.cache, FakeSteam({}), delay=0)
        self.assertEqual(s2.get("10"), "Counter-Strike")
        self.assertFalse(s2.needs_lookup("10"))

    def test_misses_are_retried_after_a_week(self):
        fetch = FakeSteam({})
        s = g.SteamNames({}, self.cache, fetch, delay=0, today=dt.date(2026, 1, 1))
        self.assertIsNone(s.get("99"))
        s.save()
        s2 = g.SteamNames({}, self.cache, fetch, delay=0, today=dt.date(2026, 1, 5))
        self.assertFalse(s2.needs_lookup("99"))
        s3 = g.SteamNames({}, self.cache, fetch, delay=0, today=dt.date(2026, 1, 9))
        self.assertTrue(s3.needs_lookup("99"))

    def test_network_errors_are_not_cached(self):
        def broken(url):
            raise OSError("offline")
        s = g.SteamNames({}, self.cache, broken, delay=0)
        self.assertIsNone(s.get("10"))
        self.assertEqual(s.errors, 1)
        self.assertNotIn("10", s.cache)


class ExifToolCtrlC(unittest.TestCase):
    """Ctrl-C while exiftool runs: wait for this batch to finish, then signal the stop."""

    class Proc:
        def __init__(self, interrupts):
            self.interrupts = interrupts
            self.killed = False
            self.returncode = 0

        def communicate(self):
            if self.interrupts:
                self.interrupts -= 1
                raise KeyboardInterrupt()
            return b"[]", b""

        def kill(self):
            self.killed = True

    def setUp(self):
        g.STOP.clear()
        self.addCleanup(g.STOP.clear)

    def test_first_ctrl_c_finishes_the_batch(self):
        proc = self.Proc(1)
        with mock.patch.object(g.subprocess, "Popen", return_value=proc) as popen, mock.patch("sys.stderr"):
            res = g.ExifTool("exiftool")._run(["-ver"])
        self.assertEqual(res.stdout, b"[]")
        self.assertFalse(proc.killed)
        self.assertTrue(g.STOP.is_set())
        kw = popen.call_args.kwargs
        self.assertTrue(kw.get("creationflags") or kw.get("start_new_session"))

    def test_second_ctrl_c_kills_exiftool(self):
        proc = self.Proc(2)
        with mock.patch.object(g.subprocess, "Popen", return_value=proc), mock.patch("sys.stderr"):
            with self.assertRaises(KeyboardInterrupt):
                g.ExifTool("exiftool")._run(["-ver"])
        self.assertTrue(proc.killed)


class FileCacheTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gso-cache-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.file = self.tmp / "shots" / "a.png"
        self.file.parent.mkdir()
        self.file.write_bytes(b"one")
        self.cache_path = self.tmp / "cache.json"

    def test_hit_after_reload_and_miss_after_change(self):
        c = g.FileCache(self.cache_path)
        self.assertEqual(c.get(self.file), {})
        c.put(self.file, sha1="abc", tags=["T"], date=None)
        c.save()
        c2 = g.FileCache(self.cache_path)
        self.assertEqual(c2.get(self.file)["sha1"], "abc")
        st = self.file.stat()
        self.file.write_bytes(b"longer")  # size changes, modified time kept, like exiftool -P
        os.utime(self.file, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(c2.get(self.file), {})
        c2.put(self.file, tags=["U"])
        self.assertNotIn("sha1", c2.get(self.file))  # stale fields are not carried over

    def test_moved_and_pruned(self):
        c = g.FileCache(self.cache_path)
        c.put(self.file, sha1="abc")
        new = self.tmp / "shots" / "b.png"
        self.file.rename(new)
        c.moved(self.file, new)
        self.assertEqual(c.get(new)["sha1"], "abc")
        other = self.tmp / "elsewhere.png"
        other.write_bytes(b"x")
        c.put(other, sha1="o")
        c.save()
        fresh = g.FileCache(self.cache_path)  # a run that sees nothing under shots/
        fresh.save(prune_under=self.tmp / "shots")
        self.assertEqual(sorted(g.FileCache(self.cache_path).entries), [g._key(other)])

    def test_unreadable_cache_is_ignored(self):
        self.cache_path.write_text("not json")
        self.assertEqual(g.FileCache(self.cache_path).entries, {})


# --------------------------------------------------------------------------------------
# A fake exiftool for end-to-end runs (the real one is tested separately below)
# --------------------------------------------------------------------------------------
class FakeExif:
    """Keeps tags in memory and appends bytes to the file on write, so checksums change like
    they do with the real exiftool."""

    def __init__(self):
        self.meta = {}
        self.writes = []
        self.reads = []  # paths read, over all calls

    def read(self, paths, progress=None):
        out = {}
        self.reads.extend(paths)
        if progress:
            progress(len(paths))
        for p in paths:
            m = self.meta.get(g._key(p), {"tags": [], "date": None})
            out[g._key(p)] = {"tags": list(m["tags"]), "date": m["date"]}
        return out

    def write(self, jobs):
        for j in jobs:
            self.writes.append(j)
            m = self.meta.setdefault(g._key(j.path), {"tags": [], "date": None})
            m["tags"] = [t for t in m["tags"] if t not in j.remove and t != j.tag] + [j.tag]
            if j.date:
                m["date"] = j.date
            st = os.stat(j.path)
            with open(j.path, "ab") as fh:
                fh.write(f"|{j.tag}|{j.date}".encode())
            os.utime(j.path, (st.st_atime, st.st_mtime))  # like exiftool -P


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gso-e2e-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.parent = self.tmp / "Game Screenshots"
        self.cache = self.tmp / "steam_names.json"
        self.file_cache = self.tmp / "file_cache.json"
        self.root_cfg = self.tmp / "root-config.json"
        self.root_cfg.write_text("{}")
        patcher = mock.patch.object(shared_config, "ROOT_CONFIG", self.root_cfg)
        patcher.start()
        self.addCleanup(patcher.stop)
        for k in ("IMMICH_URL", "IMMICH_API_KEY"):
            os.environ.pop(k, None)

        self.fake = FakeImmich().start()
        self.addCleanup(self.fake.stop)
        self.steam = FakeSteam({"2807960": "Hollow Knight: Silksong", "1245620": "ELDEN RING™"})
        self.exif = FakeExif()

        p = self.parent
        self.write(p / "Steam" / "2807960_20260912231322_1.png", png_bytes(1))
        self.write(p / "Steam" / "1245620_20250101120000_1.png", png_bytes(2))
        self.write(p / "Steam" / "3000000000_20250101120000_1.png", png_bytes(3))  # non-Steam shortcut
        self.write(p / "Steam" / "notes.png", png_bytes(4))
        self.write(p / "loose.png", png_bytes(5))
        self.write(p / "Hollow Knight Silksong" / "thumbnails" / "t.png", png_bytes(6))
        acnh = p / "Animal Crossing New Horizons"
        self.write(acnh / "2023010112345600-ABC.jpg", b"acnh-on-server")
        self.write(acnh / "clip.mp4", b"video-bytes")
        self.write(acnh / "old.png", b"old-local-bytes-tagged-later")
        os.utime(acnh / "old.png", (dt.datetime(2024, 5, 1, 12).timestamp(),) * 2)
        self.write(p / "Steam" / "readme.txt", b"not media")

        self.acnh_tag = self.fake.upsert_tag(f"{ROOT}/Animal Crossing New Horizons")
        other = self.fake.add_asset("someone-else.jpg", b"x")
        self.fake.assets[other]["tags"].add(self.acnh_tag["id"])
        self.on_server = self.fake.add_asset("2023010112345600-ABC.jpg", b"acnh-on-server")
        self.by_name = self.fake.add_asset("old.png", b"old-original-bytes", taken="2024-05-01T15:00:00.000Z")
        self.fake.add_asset("old.png", b"unrelated", taken="2019-01-01T00:00:00.000Z")

    def write(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def run_tool(self, *extra, answer="y"):
        lines = []
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"server_url": self.fake.url, "api_key": API_KEY}))
        code = g.main([str(self.parent), "--config", str(cfg), *extra], out=lines.append, ask=lambda _: answer,
                      fetch=self.steam, cache_file=self.cache, exiftool=self.exif, steam_delay=0,
                      file_cache=self.file_cache)
        return code, "".join(lines)

    def tree(self):
        return sorted(str(p.relative_to(self.parent)).replace("\\", "/") for p in self.parent.rglob("*") if p.is_file())

    def writes_to_server(self):
        return [r for r in self.fake.requests if r[0] in ("PUT", "DELETE")
                or (r[0] == "POST" and r[1] == "/api/assets")]

    def test_dry_run_changes_nothing(self):
        before = self.tree()
        code, out = self.run_tool("--dry-run")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.writes_to_server(), [])
        self.assertEqual(self.exif.writes, [])
        self.assertIn("Steam screenshots to move: 2", out)
        self.assertIn("ELDEN RING (new folder): 1", out)
        self.assertIn("Hollow Knight Silksong: 1", out)
        self.assertIn("To upload: 3", out)
        self.assertIn("1 by checksum, 1 by file name", out)
        self.assertIn("3000000000 (non-Steam game shortcut)", out)
        self.assertIn("Steam/notes.png".replace("/", os.sep), out)
        self.assertIn("loose.png", out)
        self.assertIn("DRY RUN", out)

    def test_cancel_at_prompt(self):
        before = self.tree()
        code, out = self.run_tool(answer="n")
        self.assertEqual(code, 0)
        self.assertIn("Cancelled", out)
        self.assertEqual(self.tree(), before)
        self.assertEqual(self.writes_to_server(), [])

    def test_full_run_then_nothing_to_do(self):
        code, out = self.run_tool("--yes")
        self.assertEqual(code, 0, out)
        tree = self.tree()
        self.assertIn("Hollow Knight Silksong/2807960_20260912231322_1.png", tree)
        self.assertIn("ELDEN RING/1245620_20250101120000_1.png", tree)
        self.assertIn("Steam/3000000000_20250101120000_1.png", tree)
        self.assertIn("Steam/notes.png", tree)
        self.assertNotIn("Steam/2807960_20260912231322_1.png", tree)

        # Local tags (including the date from the Steam filename) on images, not on the video.
        written = {j.path.name: j for j in self.exif.writes}
        self.assertEqual(set(written), {"2807960_20260912231322_1.png", "1245620_20250101120000_1.png",
                                        "old.png", "2023010112345600-ABC.jpg"})
        self.assertEqual(written["2807960_20260912231322_1.png"].tag, f"{ROOT}/Hollow Knight Silksong")
        self.assertEqual(written["2807960_20260912231322_1.png"].date, dt.datetime(2026, 9, 12, 23, 13, 22))
        self.assertIsNone(written["old.png"].date)

        # Uploads: the two Steam shots and the video. Not the files Immich already had.
        uploaded = sorted(u["filename"] for u in self.fake.uploads)
        self.assertEqual(uploaded, ["1245620_20250101120000_1.png", "2807960_20260912231322_1.png", "clip.mp4"])
        silk = next(u for u in self.fake.uploads if u["filename"].startswith("2807960"))
        self.assertTrue(silk["fileCreatedAt"].startswith("2026-09-12T23:13:22"))
        self.assertIn(b"|Game Screenshots/Hollow Knight Silksong|", silk["assetData"][1])  # uploaded after tagging

        # Server tags.
        def tags_of(name):
            return [self.fake.tag_values(a["id"]) for a in self.fake.by_name(name)]
        self.assertEqual(tags_of("2807960_20260912231322_1.png"), [[f"{ROOT}/Hollow Knight Silksong"]])
        self.assertEqual(tags_of("1245620_20250101120000_1.png"), [[f"{ROOT}/ELDEN RING"]])
        self.assertEqual(tags_of("clip.mp4"), [[f"{ROOT}/Animal Crossing New Horizons"]])
        self.assertEqual(self.fake.tag_values(self.on_server), [f"{ROOT}/Animal Crossing New Horizons"])
        self.assertEqual(self.fake.tag_values(self.by_name), [f"{ROOT}/Animal Crossing New Horizons"])
        self.assertEqual(sum(1 for a in self.fake.assets.values() if a["originalFileName"] == "old.png"), 2)

        # Second run: nothing left to do, nothing sent. Tags come from the cache (the entries were
        # refreshed after writing); only files whose content changed get hashed again.
        self.fake.requests.clear()
        self.exif.writes.clear()
        self.exif.reads.clear()
        hashed = []
        real_sha1 = g.sha1_file
        with mock.patch.object(g, "sha1_file", side_effect=lambda p: hashed.append(p.name) or real_sha1(p)):
            code, out = self.run_tool("--yes")
            self.assertEqual(code, 0, out)
            self.assertIn("Nothing to do.", out)
            self.assertEqual(self.writes_to_server(), [])
            self.assertEqual(self.exif.writes, [])
            self.assertEqual(self.exif.reads, [])
            self.assertEqual(sorted(hashed), ["1245620_20250101120000_1.png", "2023010112345600-ABC.jpg",
                                              "2807960_20260912231322_1.png", "old.png"])

            # Third run: nothing is read at all.
            hashed.clear()
            code, out = self.run_tool("--yes")
            self.assertEqual(code, 0, out)
            self.assertEqual((hashed, self.exif.reads), ([], []))

        # --no-cache reads everything again.
        code, out = self.run_tool("--yes", "--no-cache")
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.exif.reads), 4)

    def test_stop_while_writing_tags_then_resume(self):
        # Ctrl-C during "Writing tags" lets the current batch finish (the real ExifTool sets STOP),
        # then the run stops before uploading. The file tagged so far was already on Immich by
        # checksum; its checksum has changed now and its date doesn't match the server's, so the
        # next run must recognize it from the cache instead of uploading it again.
        written = []

        def write_then_stop(jobs):
            FakeExif.write(self.exif, jobs)
            written.extend(j.path.name for j in jobs)
            g.STOP.set()

        with mock.patch.object(g, "WRITE_CHUNK", 1), mock.patch.object(self.exif, "write", side_effect=write_then_stop):
            code, out = self.run_tool("--yes")
        self.assertEqual(code, 130, out)
        self.assertEqual(written, ["2023010112345600-ABC.jpg"])
        self.assertIn("Writing tags: 1/4", out)
        self.assertEqual(self.fake.uploads, [])

        code, out = self.run_tool("--yes")
        self.assertEqual(code, 0, out)
        self.assertIn("Writing tags: 3/3 in", out)
        self.assertEqual(sorted(u["filename"] for u in self.fake.uploads),
                         ["1245620_20250101120000_1.png", "2807960_20260912231322_1.png", "clip.mp4"])
        self.assertEqual(self.fake.tag_values(self.on_server), [f"{ROOT}/Animal Crossing New Horizons"])

    def test_previous_checksum_finds_asset_without_asset_id(self):
        # A cache written by an older version knows the checksum from before the tag was written,
        # but not the asset id. The previous checksum alone must be enough.
        jpg = self.parent / "Animal Crossing New Horizons" / "2023010112345600-ABC.jpg"
        c = g.FileCache(self.file_cache)
        c.put(jpg, sha1=g.sha1_file(jpg))
        c.save()
        self.exif.write([g.WriteJob(jpg, f"{ROOT}/Animal Crossing New Horizons", [], None)])  # changes the file
        code, out = self.run_tool("--yes")
        self.assertEqual(code, 0, out)
        self.assertNotIn("2023010112345600-ABC.jpg", [u["filename"] for u in self.fake.uploads])
        self.assertEqual(self.fake.tag_values(self.on_server), [f"{ROOT}/Animal Crossing New Horizons"])

    def test_no_upload_only_organizes(self):
        code, out = self.run_tool("--yes", "--no-upload")
        self.assertEqual(code, 0, out)
        self.assertIn("ELDEN RING/1245620_20250101120000_1.png", self.tree())
        self.assertEqual(self.fake.requests, [])
        self.assertEqual(len(self.exif.writes), 4)

    def test_missing_exiftool_blocks_real_run(self):
        lines = []
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"server_url": self.fake.url, "api_key": API_KEY}))
        before = self.tree()
        code = g.main([str(self.parent), "--config", str(cfg), "--yes"], out=lines.append, ask=lambda _: "y",
                      fetch=self.steam, cache_file=self.cache, exiftool=None, steam_delay=0,
                      file_cache=self.file_cache)
        self.assertEqual(code, 2)
        self.assertIn("exiftool is needed", "".join(lines))
        self.assertEqual(self.tree(), before)

    def test_bad_api_key(self):
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"server_url": self.fake.url, "api_key": "wrong"}))
        with mock.patch("sys.stderr"):
            code = g.main([str(self.parent), "--config", str(cfg), "--yes"], out=lambda s: None,
                          fetch=self.steam, cache_file=self.cache, exiftool=self.exif, steam_delay=0,
                          file_cache=self.file_cache)
        self.assertEqual(code, 2)


# --------------------------------------------------------------------------------------
# The real exiftool
# --------------------------------------------------------------------------------------
EXIFTOOL = g.find_exiftool(None)


@unittest.skipUnless(EXIFTOOL, "exiftool not installed")
class RealExifTool(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="gso-exif-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.et = g.ExifTool(EXIFTOOL)

    def test_write_and_read_png_with_unicode_path(self):
        folder = self.tmp / "Pokémon Legends Z-A"
        folder.mkdir()
        png = folder / "2807960_20260912231322_1.png"
        png.write_bytes(png_bytes(9))
        mtime = dt.datetime(2026, 9, 12, 23, 13, 22).timestamp()
        os.utime(png, (mtime, mtime))
        self.assertEqual(self.et.read([png])[g._key(png)], {"tags": [], "date": None})

        when = dt.datetime(2026, 9, 12, 23, 13, 22)
        tag = f"{ROOT}/Pokémon Legends Z-A"
        self.et.write([g.WriteJob(png, tag, [f"{ROOT}/Old Name"], when)])
        meta = self.et.read([png])[g._key(png)]
        self.assertEqual(meta, {"tags": [tag], "date": when})
        self.assertEqual(png.stat().st_mtime, mtime)  # -P keeps the modified time

        # Writing again doesn't duplicate; a stale game tag gets removed.
        self.et.write([g.WriteJob(png, f"{ROOT}/New", [tag], None), g.WriteJob(png, f"{ROOT}/New", [], None)])
        self.assertEqual(self.et.read([png])[g._key(png)]["tags"], [f"{ROOT}/New"])

    def test_full_run_with_real_exiftool(self):
        parent = self.tmp / "shots"
        (parent / "Steam").mkdir(parents=True)
        (parent / "Steam" / "2807960_20260912231322_1.png").write_bytes(png_bytes(1))
        (parent / "Zelda").mkdir()
        (parent / "Zelda" / "z.png").write_bytes(png_bytes(2))
        fake = FakeImmich().start()
        self.addCleanup(fake.stop)
        fake.add_asset("z.png", png_bytes(2))  # already uploaded, untagged
        root_cfg = self.tmp / "root.json"
        root_cfg.write_text("{}")
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps({"server_url": fake.url, "api_key": API_KEY}))
        with mock.patch.object(shared_config, "ROOT_CONFIG", root_cfg):
            def run():
                lines = []
                code = g.main([str(parent), "--config", str(cfg), "--yes", "--exiftool", EXIFTOOL], out=lines.append,
                              fetch=FakeSteam({"2807960": "Hollow Knight: Silksong"}),
                              cache_file=self.tmp / "c.json", steam_delay=0, file_cache=self.tmp / "fc.json")
                return code, "".join(lines)
            code, out = run()
            self.assertEqual(code, 0, out)
            self.assertEqual([u["filename"] for u in fake.uploads], ["2807960_20260912231322_1.png"])
            data = fake.uploads[0]["assetData"][1]
            self.assertIn(b"Game Screenshots/Hollow Knight Silksong", data)
            self.assertIn(b"2026:09:12 23:13:22", data)
            self.assertEqual(self.et.read([parent / "Zelda" / "z.png"])[g._key(parent / "Zelda" / "z.png")]["tags"],
                             [f"{ROOT}/Zelda"])
            code, out = run()
            self.assertEqual(code, 0, out)
            self.assertIn("Nothing to do.", out)
            self.assertEqual(len(fake.uploads), 1)

    def test_hierarchical_subject_written(self):
        png = self.tmp / "a.png"
        png.write_bytes(png_bytes(1))
        self.et.write([g.WriteJob(png, f"{ROOT}/Zelda", [], None)])
        import subprocess
        res = subprocess.run([EXIFTOOL, "-j", "-HierarchicalSubject", str(png)], capture_output=True)
        self.assertEqual(json.loads(res.stdout)[0]["HierarchicalSubject"], f"{ROOT}|Zelda")


if __name__ == "__main__":
    unittest.main()
