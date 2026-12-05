# game-screenshot-organizer

Keeps a folder of game screenshots organized by game, tags every screenshot `Game Screenshots/<Game>`, and uploads the new ones to Immich.

The folder looks like this:

```
F:\Game Screenshots\
  Steam\                              Steam saves full-size screenshots here (an inbox)
    2807960_20260912231322_1.png
  Animal Crossing New Horizons\       one folder per game, from any platform
  Hollow Knight Silksong\
```

Each run does three things:

1. **Moves Steam screenshots.** A file named `<appid>_<YYYYMMDDhhmmss>_<n>.png` (or `.jpg`) is moved into `<folder>\<Game Name>\`. The game name comes from the Steam store. A Steam screenshot that is already in its game's folder (or a subfolder of it) stays where it is. One that is in the wrong game's folder is moved.
2. **Tags the files.** Every image in a game folder gets the tag `Game Screenshots/<folder name>` written into it with exiftool (XMP `TagsList` and `HierarchicalSubject`, which Immich reads on upload). Steam images without a capture date also get `DateTimeOriginal` from the timestamp in the file name, so Immich puts them on the right day. If an image carries a `Game Screenshots/...` tag for a different game, that tag is removed. Videos and BMPs aren't changed; they get the tag on Immich only.
3. **Uploads and tags on Immich.** Files that aren't on Immich yet are uploaded. Every asset, new or already there, gets the tag through the API, too.

Before changing anything, it prints a summary and asks `Proceed? [y/N]`.

### Game names

- Titles are cleaned up for use as folder names: `™ ® ©` and the characters Windows doesn't allow (`: ? * " < > | / \`) are dropped, so *Hollow Knight: Silksong* becomes `Hollow Knight Silksong`.
- If a folder whose name matches (ignoring case, spaces and punctuation) already exists, the tool uses that folder, with your spelling.
- Names are cached in `steam_names.json` next to the script. The cache isn't tracked by git. Games the store doesn't know are looked up again after a week.
- Some IDs can't be looked up: delisted games, and *non-Steam game* shortcuts (IDs of 2147483648 and up). Their screenshots stay in `Steam\` and are listed at the end of the run. To name one, add it to `game_names` in `config.json`. You can also use `game_names` to override any Steam title:

  ```json
  "game_names": { "3000000000": "Minecraft", "1245620": "Elden Ring" }
  ```

### Files that are left alone

- Files directly in the screenshots folder.
- Files in `Steam\` that don't have a Steam file name.
- Steam screenshots whose target file already exists.
- Anything in a `thumbnails` folder (see `ignore_folders`).

All of these are listed in the summary.

### How "already on Immich" is decided

A file isn't uploaded again if either of these is true:

- **Checksum:** Immich already has a file with the same SHA-1. This check runs before the tag is written, because writing the tag changes the checksum.
- **File name:** you own an asset with the same original file name, and either its capture time is within 24 hours of the local file's, or it already has this game's tag. This catches screenshots uploaded before they were tagged, and files tagged after they were uploaded.

A trashed copy on Immich counts as "already there", and the file is listed in the summary.

### The file cache

The first run reads every image's tags and every file's checksum, which takes a while on a big folder: around 25 ms per file for the tags, and the whole file for the checksum.

The tool saves what it reads in `file_cache.json` next to the script. The cache isn't tracked by git. On later runs, only new or changed files are read again. A file counts as changed when its size or modified time is different. After the tool writes a tag, it updates that file's entry itself; exiftool keeps the modified time but the size changes.

- Interrupting a run keeps what was read so far, and the next run continues from there.
- Entries for files that no longer exist are dropped.
- If you suspect the cache is wrong, use `--no-cache` to read everything again, or delete the file.

### Stopping a run

You can press Ctrl-C at any point.

- **While tags are being written,** the files in the current batch (50 at a time) are finished first, so no file is left half-written. Press Ctrl-C again to stop immediately. exiftool writes to a temporary file and replaces the original only when it's done, so even then the original is safe.
- **Writing the tags is the slow step** on a hard drive, because exiftool rewrites every file in full. A progress line shows how far it has got and roughly how much time is left.
- **On the next run, files that were already tagged aren't written again.** Files that were already on Immich aren't uploaded again either: the cache remembers which asset each file matched, and its checksum from before the tag was written.

## Setup

1. Install exiftool: `winget install OliverBetz.ExifTool`. The tool finds it on `PATH` or in the usual install folders. Otherwise, set `"exiftool": "C:\\path\\to\\exiftool.exe"` in `config.json` or pass `--exiftool`.
2. Put the server URL and API key in the repo's shared `config.json` (see the [main README](../README.md)).
3. Optional: copy `config.example.json` to `config.json` in this folder and edit it. With `screenshots_folder` set there, you don't have to type the folder on every run.

No Python packages are needed beyond the standard library (Python 3.9+).

### API key permissions

| Permission     | Why                                                   |
|----------------|-------------------------------------------------------|
| `user.read`    | find out who you are                                  |
| `asset.read`   | search your assets by file name and by tag            |
| `asset.upload` | check checksums, and upload                           |
| `tag.read`     | list existing tags                                    |
| `tag.create`   | create `Game Screenshots/<Game>` tags that are missing |
| `tag.asset`    | tag assets                                            |

## Usage

```sh
python game-screenshot-organizer/game_screenshot_organizer.py "F:\Game Screenshots" --dry-run
python game-screenshot-organizer/game_screenshot_organizer.py "F:\Game Screenshots"
```

| Option        | What it does                                                         |
|---------------|----------------------------------------------------------------------|
| `--dry-run`   | Prints the summary and a per-file list of what would happen, then exits. It only reads from Immich and doesn't touch files (apart from the two cache files). |
| `--yes`, `-y` | Doesn't ask for confirmation, e.g. for a scheduled task.             |
| `--no-upload` | Only moves and tags local files. Immich isn't contacted.             |
| `--no-cache`  | Reads every file again instead of using `file_cache.json`.          |
| `--exiftool`  | Path to exiftool.                                                    |
| `--verbose`   | Prints more detail, including exiftool's messages.                   |

The usual `--config`, `--server-url`, `--api-key` and `--insecure` options work as in the other tools.

It's safe to run again at any time, including after an interrupted run. Files that are already moved, tagged or uploaded are skipped.

## Tests

```sh
python -m unittest discover -s game-screenshot-organizer/tests -v
```

The tests run against a fake Immich server and a fake Steam store. The exiftool tests run only when exiftool is installed.
