"""Local library: installs uploads (download and unpack) and remembers what is installed and how to launch it."""

import difflib
import json
import os
import re
import shutil
import stat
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


def resolve_platform(root: Path, declared: list[str]) -> str:
    """Platform to run an unpacked build as: the first declared one it holds executables for, else what its files say.

    Some developers declare no platform, or one too many (a Windows-only build also marked as Linux). Judged by its
    files, a build is Linux when it holds a Linux executable, Windows otherwise.
    """
    for platform in declared:
        if find_executables(root, platform):
            return platform
    return "linux" if find_executables(root, "linux") else "windows"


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
                _extract_zip_member(zipped, member, target)
                if progress and (index % 50 == 0 or index == len(members)):
                    progress(index, len(members))
    elif tarfile.is_tarfile(archive):
        with tarfile.open(archive) as tarred:
            tarred.extractall(target, filter="tar")
    elif archive.suffix.lower() in (".exe", ".msi") or not shutil.which("7z"):
        shutil.copy2(archive, target / archive.name)
    else:
        subprocess.run(["7z", "x", "-y", f"-o{target}", str(archive)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)


def _extract_zip_member(zipped: zipfile.ZipFile, member: zipfile.ZipInfo, target: Path) -> None:
    """Unpack one zip entry, keeping what zipfile drops: the executable bits and the symbolic links of Linux builds.

    A link is made only when it stays inside target; any other is unpacked as zipfile does, a small text file.
    """
    mode = member.external_attr >> 16
    if stat.S_ISLNK(mode):
        link = target / member.filename
        link_target = os.fsdecode(zipped.read(member))
        root = target.resolve()
        if link.parent.resolve().is_relative_to(root) and (link.parent / link_target).resolve().is_relative_to(root):
            link.parent.mkdir(parents=True, exist_ok=True)
            link.unlink(missing_ok=True)
            link.symlink_to(link_target)
            return
    path = Path(zipped.extract(member, target))
    if stat.S_ISREG(mode) and mode & 0o111:
        path.chmod(path.stat().st_mode | (mode & 0o111))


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
        archive =DOWNLOAD_DIR / f"{upload['id']}-{Path(upload['filename']).name}"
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
        platform = resolve_platform(target, [p for p in PLATFORM_PREFERENCE if p in api.platforms(upload)])
        candidates = relative_candidates(target, platform, game["title"])
        entry = {
            "game": {key: game.get(key) for key in ("id", "title", "url", "cover_url", "traits")},
            "upload_id": upload["id"],
            "build_id": upload.get("build_id"),
            "md5_hash": upload.get("md5_hash"),
            "platform": platform,
            "path": str(target),
            "exe": candidates[0] if candidates else "",
            "candidates": candidates,
        }
        self.games[str(game["id"])] = entry
        self.save()
        return entry

    def repair(self) -> list[str]:
        """Look again for the executable of games installed without one, judging the platform by their files.

        Earlier versions trusted the declared platform, so a Windows build also marked as Linux got none. Returns the
        titles of the games repaired.
        """
        repaired = []
        for entry in self.games.values():
            root = Path(entry["path"])
            if entry.get("exe") or not root.is_dir():
                continue
            platform = resolve_platform(root, [])
            candidates = relative_candidates(root, platform, entry["game"]["title"])
            if candidates:
                entry.update(platform=platform, exe=candidates[0], candidates=candidates)
                repaired.append(entry["game"]["title"])
        if repaired:
            self.save()
        return repaired

    def outdated(self, uploads_by_game: dict[str, list[dict]]) -> list[str]:
        """Ids of the installed games whose files changed on itch.io, given the uploads each one offers now.

        A file pushed with butler changes build at every push; any other changes checksum. An installed upload that is
        gone, replaced by others, counts as a change too. Games installed by versions that kept no checksum take the
        current one as theirs.
        """
        outdated, adopted = [], False
        for game_id, uploads in uploads_by_game.items():
            entry = self.games.get(game_id)
            if entry is None:
                continue
            upload = next((u for u in uploads if u["id"] == entry["upload_id"]), None)
            if upload is None:
                changed = bool(uploads)
            elif upload.get("build_id"):
                changed = upload["build_id"] != entry.get("build_id")
            else:
                if "md5_hash" not in entry:
                    entry["md5_hash"] = upload.get("md5_hash")
                    adopted = True
                changed = upload.get("md5_hash") != entry["md5_hash"]
            if changed:
                outdated.append(game_id)
        if adopted:
            self.save()
        return outdated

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
