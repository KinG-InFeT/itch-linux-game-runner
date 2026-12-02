"""Launch installed games: Windows builds through Proton, Linux builds natively.

Proton is started the way Steam starts it, with STEAM_COMPAT_DATA_PATH pointing at a prefix of our own, but
without Steam and without the Steam Linux Runtime container: Ubuntu's AppArmor policy denies the unprivileged
user namespaces the container needs to anything that is not Steam itself. Outside the container Proton links
against the host's libraries, so the few it needs newer than Ubuntu 24.04 ships are downloaded into tools/lib
and exposed through LD_LIBRARY_PATH.
"""

import ctypes
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from . import api
from .api import ItchError
from .config import DATA_DIR

PROTON_DIR = DATA_DIR / "proton"
PREFIX_DIR = DATA_DIR / "prefixes"
LOG_DIR = DATA_DIR / "logs"
TOOLS_DIR = DATA_DIR / "tools"
HOST_LIB_DIR = TOOLS_DIR / "lib"
# Proton insists on a Steam install path; an empty folder is enough.
STEAM_STUB = DATA_DIR / "steam"
GE_PROTON_LATEST = "https://api.github.com/repos/GloriousEggroll/proton-ge-custom/releases/latest"
# GE-Proton's bundled FFmpeg needs libva 2.21+ (vaMapBuffer2) for its video decoder; Ubuntu 24.04 ships 2.20,
# so the packages of Ubuntu 25.04 are used instead (26.04 ships 2.23 and needs none). Without them every Media
# Foundation video fails to decode.
LIBVA_PACKAGES = ("libva2", "libva-drm2")
LIBVA_DEB_URL = "http://archive.ubuntu.com/ubuntu/pool/main/libv/libva/{name}_2.22.0-3ubuntu2_amd64.deb"
# Seconds a stopped game gets to close before it is killed.
STOP_GRACE = 5
# glibc has to match the system's dynamic loader. Some Linux builds bundle the one of the machine they were built on:
# older than the system libraries it gets mixed with, it stops the game from starting. The system's is backward
# compatible, so these copies are set aside (renamed to *.bundled) before a Linux game starts.
GLIBC_LIBS = {"libc.so.6", "libm.so.6", "libpthread.so.0", "libdl.so.2", "librt.so.1", "libresolv.so.2", "libutil.so.1",
              "libmvec.so.1"}
GLIBC_SEARCH_DEPTH = 3


def installed_protons() -> list[Path]:
    """Proton builds downloaded by this app, newest first."""
    if not PROTON_DIR.is_dir():
        return []
    builds = [path for path in PROTON_DIR.iterdir() if (path / "proton").is_file()]
    return sorted(builds, key=lambda path: path.stat().st_mtime, reverse=True)


def ensure_proton(cfg: dict, progress=None) -> Path:
    """The configured Proton build, else the newest one downloaded, else the latest GE-Proton (downloaded now)."""
    if cfg.get("proton"):
        path = Path(cfg["proton"]).expanduser()
        if (path / "proton").is_file():
            return path
        raise ItchError(f"no Proton build found in {path}")
    builds = installed_protons()
    return builds[0] if builds else download_ge_proton(progress)


def download_ge_proton(progress=None) -> Path:
    """Download and unpack the latest GE-Proton release from GitHub, verifying its SHA-512."""
    try:
        with urllib.request.urlopen(_github_request(GE_PROTON_LATEST), timeout=api.TIMEOUT) as response:
            release = json.load(response)
    except (OSError, ValueError) as exc:
        raise ItchError(f"could not query the GE-Proton releases: {exc}") from exc
    assets = {asset["name"]: asset["browser_download_url"] for asset in release.get("assets", [])}
    tarball = next((name for name in assets if name.endswith("-x86_64.tar.gz")), None)
    if not tarball:
        raise ItchError("no x86_64 archive in the latest GE-Proton release")
    PROTON_DIR.mkdir(parents=True, exist_ok=True)
    archive = PROTON_DIR / tarball
    api.download(assets[tarball], archive, progress)
    checksum_url = assets.get(tarball.replace(".tar.gz", ".sha512sum"))
    if checksum_url:
        _verify_sha512(archive, checksum_url)
    with tarfile.open(archive) as tarred:
        tarred.extractall(PROTON_DIR, filter="tar")
    archive.unlink()
    builds = installed_protons()
    if not builds:
        raise ItchError("the GE-Proton archive did not contain a Proton build")
    return builds[0]


def _github_request(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={"User-Agent": api.USER_AGENT})


def _verify_sha512(archive: Path, checksum_url: str) -> None:
    with urllib.request.urlopen(_github_request(checksum_url), timeout=api.TIMEOUT) as response:
        expected = response.read().decode().split()[0]
    with open(archive, "rb") as handle:
        digest = hashlib.file_digest(handle, "sha512").hexdigest()
    if digest != expected:
        archive.unlink()
        raise ItchError("the GE-Proton download is corrupted (checksum mismatch)")


def host_libva_is_recent() -> bool:
    try:
        return hasattr(ctypes.CDLL("libva.so.2"), "vaMapBuffer2")
    except OSError:
        return False


def ensure_host_libs(progress=None) -> Path | None:
    """Folder of the newer host libraries Proton needs, downloaded once; None when the host already has them."""
    if host_libva_is_recent():
        return None
    if any(HOST_LIB_DIR.glob("libva.so.2*")):
        return HOST_LIB_DIR
    HOST_LIB_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=TOOLS_DIR) as tmp:
        for name in LIBVA_PACKAGES:
            deb = Path(tmp) / f"{name}.deb"
            api.download(LIBVA_DEB_URL.format(name=name), deb, progress)
            if subprocess.run(["dpkg-deb", "-x", str(deb), tmp], stderr=subprocess.DEVNULL).returncode != 0:
                raise ItchError(f"could not unpack {deb.name}")
        for lib in Path(tmp, "usr/lib/x86_64-linux-gnu").glob("libva*.so.2*"):
            shutil.move(str(lib), HOST_LIB_DIR / lib.name)
    return HOST_LIB_DIR


def command(exe: Path, platform: str, game_id: int, cfg: dict, progress=None) -> tuple[list[str], dict]:
    """Command line and environment that run exe; progress reports the downloads Proton needs the first time."""
    env = dict(os.environ)
    if platform != "windows":
        exe.chmod(exe.stat().st_mode | 0o111)
        return [str(exe)], env
    prefix = PREFIX_DIR / str(game_id)
    prefix.mkdir(parents=True, exist_ok=True)
    if cfg.get("compat") == "wine":
        env["WINEPREFIX"] = str(prefix / "pfx")
        return ["wine", str(exe)], env
    proton = ensure_proton(cfg, progress)
    host_libs = ensure_host_libs(progress)
    if host_libs:
        env["LD_LIBRARY_PATH"] = ":".join(filter(None, (str(host_libs), env.get("LD_LIBRARY_PATH"))))
    STEAM_STUB.mkdir(parents=True, exist_ok=True)
    env.update({
        "STEAM_COMPAT_DATA_PATH": str(prefix),
        "STEAM_COMPAT_CLIENT_INSTALL_PATH": str(STEAM_STUB),
        "STEAM_COMPAT_INSTALL_PATH": str(exe.parent),
    })
    return [sys.executable, str(proton / "proton"), "waitforexitandrun", str(exe)], env


def set_aside_bundled_glibc(root: Path) -> list[Path]:
    """Rename the glibc libraries a Linux build bundles (see GLIBC_LIBS); returns them.

    A folder that also bundles the dynamic loader holds a complete runtime the game starts through, and is left alone.
    """
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        if len(Path(dirpath).relative_to(root).parts) >= GLIBC_SEARCH_DEPTH:
            dirnames.clear()
        bundled = GLIBC_LIBS.intersection(filenames)
        if bundled and not any(name.startswith("ld-linux") for name in filenames):
            for name in sorted(bundled):
                path = Path(dirpath) / name
                path.rename(path.with_name(name + ".bundled"))
                found.append(path)
    return found


def launch(exe: Path, platform: str, game_id: int, cfg: dict, on_line, on_exit, progress=None) -> subprocess.Popen:
    """Start the game; its output goes to on_line(str) and to logs/<game_id>.log, on_exit(code) runs when it ends."""
    cmd, env = command(exe, platform, game_id, cfg, progress)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if platform != "windows":
        for path in set_aside_bundled_glibc(exe.parent):
            on_line(f"Using the system's {path.name} instead of the copy bundled with the game ({path}.bundled)")
    on_line("$ " + " ".join(cmd))
    # A session of its own, so that stop() reaches every process the game starts.
    process = subprocess.Popen(cmd, cwd=exe.parent, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                               errors="replace", start_new_session=True)

    def pump():
        # Line buffered: the log can be read while the game runs, or after it hangs.
        with open(LOG_DIR / f"{game_id}.log", "w", buffering=1) as log_file:
            for line in process.stdout:
                log_file.write(line)
                on_line(line.rstrip("\n"))
        on_exit(process.wait())

    threading.Thread(target=pump, daemon=True).start()
    return process


def stop(process: subprocess.Popen, game_id: int) -> None:
    """Force a running game to close, even when it hangs: every process of its Wine prefix, then its process group.

    Blocks for up to STOP_GRACE seconds; the game's on_exit callback reports the end as usual.
    """
    args = process.args
    if args[0] == "wine":
        wineserver = "wineserver"
    elif len(args) > 1 and Path(args[1]).name == "proton":
        wineserver = str(Path(args[1]).parent / "files" / "bin" / "wineserver")
    else:
        wineserver = None  # a Linux build
    if wineserver:
        # Each game has a prefix of its own, so this ends that game only.
        env = dict(os.environ, WINEPREFIX=str(PREFIX_DIR / str(game_id) / "pfx"))
        try:
            subprocess.run([wineserver, "-k"], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=STOP_GRACE)
        except (OSError, subprocess.TimeoutExpired):
            pass
    # The group outlives the first process when a launcher script has started the game: wait for all of it.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        deadline = time.monotonic() + STOP_GRACE
        try:
            os.killpg(process.pid, sig)
            while time.monotonic() < deadline:
                time.sleep(0.2)
                os.killpg(process.pid, 0)
        except ProcessLookupError:
            return
