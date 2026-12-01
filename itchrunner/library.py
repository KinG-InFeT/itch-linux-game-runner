"""Local library: installs uploads (download and unpack) and remembers what is installed and how to launch it."""

import difflib
import json
import os
import re
import shutil
import subprocess
import tarfile
import urllib.parse
import zipfile
from pathlib import Path

from . import api
from .config import DATA_DIR

LIBRARY_FILE = DATA_DIR / "library.json"
DOWNLOAD_DIR = DATA_DIR / "downloads"
# Unreal Engine "Saved" folders of removed or updating games, by game id (see keep_saved).
SAVED_DIR = DATA_DIR / "saved"
MAX_DEPTH = 5
MAX_CANDIDATES = 20
SKIP_DIRS = {".itch", "__MACOSX"}
# Executables that are never the game itself: installers, redistributables, crash handlers and other helpers.
HELPER_PATTERN = re.compile(r"unins|setup|prereq|redist|crash|report|helper|updater|dxweb|dotnet", re.IGNORECASE)
LINUX_SUFFIXES = {".x86_64", ".x86", ".sh", ".appimage", ".run"}
PLATFORM_PREFERENCE = ("linux", "windows", "osx")


def find_executables(root: Path, platform: str, title: str = "") -> list[Path]:
    """Launch candidates under root, best first: shallow, named like the game and not a helper."""
    scored = []
    for dirpath, dirnames, filenames in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and depth < MAX_DEPTH]
        for name in filenames:
            path = Path(dirpath) / name
            if not _is_candidate(path, platform):
                continue
            score = -10 * depth
            if HELPER_PATTERN.search(name):
                score -= 100
            if title:
                score += 20 * difflib.SequenceMatcher(None, _normalize(path.stem), _normalize(title)).ratio()
            scored.append((score, path))
    scored.sort(key=lambda item: (-item[0], str(item[1])))
    return [path for _, path in scored]


def relative_candidates(root: Path, platform: str, title: str) -> list[str]:
    return [str(path.relative_to(root)) for path in find_executables(root, platform, title)[:MAX_CANDIDATES]]


def _is_candidate(path: Path, platform: str) -> bool:
    suffix = path.suffix.lower()
    if platform == "windows":
        return suffix == ".exe"
    if suffix in LINUX_SUFFIXES:
        return True
    if suffix:
        return False
    try:
        with open(path, "rb") as handle:
            head = handle.read(4)
    except OSError:
        return False
    return head == b"\x7fELF" or head[:2] == b"#!"


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _dirs_named(root: Path, name: str) -> list[Path]:
    """Folders called name under root, not nested in one another, shallowest first."""
    found = []
    for dirpath, dirnames, _ in os.walk(root):
        depth = len(Path(dirpath).relative_to(root).parts)
        if name in dirnames:
            found.append(Path(dirpath) / name)
        dirnames[:] = [d for d in dirnames if d != name and d not in SKIP_DIRS and depth < MAX_DEPTH]
    return sorted(found, key=lambda path: len(path.parts))


def keep_saved(game_dir: Path, game_id) -> None:
    """Move the Unreal Engine "Saved" folders out of a game folder that is about to be deleted.

    Development builds keep their settings and saves there, next to the game. Folders kept earlier, by a removal
    or an interrupted update, are the user's and win over whatever the game folder holds now.
    """
    stash = SAVED_DIR / str(game_id)
    if stash.exists() or not game_dir.is_dir():
        return
    for saved in _dirs_named(game_dir, "Saved"):
        dest = stash / saved.relative_to(game_dir)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(saved, dest)


def restore_saved(game_dir: Path, game_id) -> None:
    """Put the kept "Saved" folders back, over the ones the new version may ship.

    Each goes into the folder of the same name (the Unreal project), wherever the new version has it, since the
    top folder often carries the version number; without one it goes back where it was.
    """
    stash = SAVED_DIR / str(game_id)
    if not stash.is_dir():
        return
    for saved in _dirs_named(stash, "Saved"):
        project = next(iter(_dirs_named(game_dir, saved.parent.name)), None)
        dest = project / "Saved" if project else game_dir / saved.relative_to(stash)
        shutil.copytree(saved, dest, dirs_exist_ok=True)
    shutil.rmtree(stash)


def _folder_name(game: dict) -> str:
    slug = urllib.parse.urlparse(game.get("url") or "").path.strip("/").split("/")[-1]
    return slug or _normalize(game["title"]) or str(game["id"])


def extract(archive: Path, target: Path, progress=None) -> None:
    """Unpack archive into target; a bare executable is copied as it is."""
    if zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zipped:
            members = zipped.infolist()
            for index, member in enumerate(members, 1):
                zipped.extract(member, target)
                if progress and (index % 50 == 0 or index == len(members)):
                    progress(index, len(members))
    elif tarfile.is_tarfile(archive):
        with tarfile.open(archive) as tarred:
            tarred.extractall(target, filter="tar")
    elif archive.suffix.lower() in (".exe", ".msi") or not shutil.which("7z"):
        shutil.copy2(archive, target / archive.name)
    else:
        subprocess.run(["7z", "x", "-y", f"-o{target}", str(archive)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)


class Library:
    def __init__(self):
        self.games: dict[str, dict] = {}
        # Executable chosen by the user for games installed by the itch app, keyed by game id.
        self.exe_overrides: dict[str, str] = {}
        try:
            data = json.loads(LIBRARY_FILE.read_text())
            self.games = data.get("games", {})
            self.exe_overrides = data.get("exe_overrides", {})
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        LIBRARY_FILE.write_text(json.dumps({"games": self.games, "exe_overrides": self.exe_overrides}, indent=2))

    def install(self, client, game: dict, upload: dict, download_key_id, install_dir: str, progress, cancel=None) -> dict:
        """Download and unpack an upload; returns the new library entry.

        progress(stage, done, total) is called while downloading (bytes) and unpacking (files).
        """
        platform = next((p for p in PLATFORM_PREFERENCE if p in api.platforms(upload)), "windows")
        archive = DOWNLOAD_DIR / f"{upload['id']}-{Path(upload['filename']).name}"
        if not archive.exists():
            url = client.download_url(upload["id"], download_key_id)
            api.download(url, archive, lambda done, total: progress("download", done, total), cancel)
        target = Path(install_dir).expanduser() / _folder_name(game)
        if target.exists():
            keep_saved(target, game["id"])
            shutil.rmtree(target)
        target.mkdir(parents=True)
        progress("extract", 0, 0)
        extract(archive, target, lambda done, total: progress("extract", done, total))
        restore_saved(target, game["id"])
        archive.unlink()
        candidates = relative_candidates(target, platform, game["title"])
        entry = {
            "game": {key: game.get(key) for key in ("id", "title", "url", "cover_url", "traits")},
            "upload_id": upload["id"],
            "build_id": upload.get("build_id"),
            "platform": platform,
            "path": str(target),
            "exe": candidates[0] if candidates else "",
            "candidates": candidates,
        }
        self.games[str(game["id"])] = entry
        self.save()
        return entry

    def remove(self, game_id: int) -> None:
        entry = self.games.pop(str(game_id), None)
        if entry:
            keep_saved(Path(entry["path"]), game_id)
            shutil.rmtree(entry["path"], ignore_errors=True)
            self.save()

    def set_exe(self, game_id: int, exe: str, own: bool) -> None:
        if own:
            self.games[str(game_id)]["exe"] = exe
        else:
            self.exe_overrides[str(game_id)] = exe
        self.save()
