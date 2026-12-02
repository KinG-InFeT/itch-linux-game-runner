"""Minimal client for the itch.io API (https://api.itch.io), authenticated with a personal API key."""

import http.client
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import __version__
from .config import APP_NAME

API_URL = "https://api.itch.io"
USER_AGENT = f"{APP_NAME}/{__version__}"
CHUNK_SIZE = 1 << 20
TIMEOUT = 60
# A download whose connection drops is resumed where it stopped; attempts in all, a few seconds apart.
DOWNLOAD_ATTEMPTS = 5
PLATFORM_TRAITS = {"p_windows": "windows", "p_linux": "linux", "p_osx": "osx"}


class ItchError(Exception):
    """An API call or a download failed."""


class Cancelled(Exception):
    """The operation was cancelled by the user."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def platforms(obj: dict) -> list[str]:
    """Platforms declared by a game or an upload through its traits, e.g. ['windows', 'linux']."""
    return [PLATFORM_TRAITS[t] for t in obj.get("traits", []) if t in PLATFORM_TRAITS]


class ItchClient:
    def __init__(self, api_key: str):
        self.api_key = api_key

    def _open(self, path: str, params: dict | None = None, follow: bool = True):
        url = API_URL + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {"Authorization": "Bearer " + self.api_key, "User-Agent": USER_AGENT}
        request = urllib.request.Request(url, headers=headers)
        opener = urllib.request.build_opener() if follow else urllib.request.build_opener(_NoRedirect)
        return opener.open(request, timeout=TIMEOUT)

    def _json(self, path: str, params: dict | None = None) -> dict:
        try:
            with self._open(path, params) as response:
                data = json.load(response)
        except urllib.error.HTTPError as exc:
            raise ItchError(_error_message(exc)) from exc
        except (urllib.error.URLError, OSError, ValueError) as exc:
            raise ItchError(str(exc)) from exc
        if data.get("errors"):
            raise ItchError("; ".join(data["errors"]))
        return data

    def profile(self) -> dict:
        return self._json("/profile")["user"]

    def _all_pages(self, path: str, field: str) -> list[dict]:
        """Every item of a paged list, read page by page until an empty one."""
        items, page = [], 1
        while batch := self._json(path, {"page": page}).get(field, []):
            items.extend(batch)
            page += 1
        return items

    def owned_keys(self) -> list[dict]:
        """Every download key the user owns, with the game embedded."""
        return self._all_pages("/profile/owned-keys", "owned_keys")

    def collections(self) -> list[dict]:
        """The user's collections, such as the wishlist."""
        return self._json("/profile/collections").get("collections", [])

    def collection_games(self, collection_id: int) -> list[dict]:
        """Games of a collection, in the collection's order."""
        return [item["game"] for item in self._all_pages(f"/collections/{collection_id}/collection-games", "collection_games")]

    def uploads(self, game_id: int, download_key_id: int | None = None) -> list[dict]:
        params = {"download_key_id": download_key_id} if download_key_id else None
        return self._json(f"/games/{game_id}/uploads", params).get("uploads", [])

    def download_url(self, upload_id: int, download_key_id: int | None = None) -> str:
        """Signed, short-lived URL of the upload's archive; fetching it needs no authentication."""
        params = {"download_key_id": download_key_id} if download_key_id else None
        try:
            with self._open(f"/uploads/{upload_id}/download", params, follow=False) as response:
                body = response.read(200)
        except urllib.error.HTTPError as exc:
            if exc.code in (301, 302, 303, 307, 308) and exc.headers.get("Location"):
                return exc.headers["Location"]
            raise ItchError(_error_message(exc)) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise ItchError(str(exc)) from exc
        raise ItchError(f"unexpected answer from the download endpoint: {body!r}")


def _error_message(exc: urllib.error.HTTPError) -> str:
    try:
        errors = json.load(exc).get("errors")
    except ValueError:
        errors = None
    return "; ".join(errors) if errors else f"HTTP {exc.code}"


class _Interrupted(Exception):
    """The connection dropped before the end of a download, which can resume where it stopped."""


def download(url: str, dest: Path, progress=None, cancel: threading.Event | None = None) -> None:
    """Download url to dest in 1 MiB chunks, resuming a previous partial download when the server allows it.

    A connection that drops is resumed where it stopped, up to DOWNLOAD_ATTEMPTS times in all.
    progress(done_bytes, total_bytes) is called after every chunk; total_bytes is 0 when unknown.
    """
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            _download(url, dest, progress, cancel)
            return
        except _Interrupted as exc:
            if attempt == DOWNLOAD_ATTEMPTS:
                raise ItchError(f"download failed after {attempt} attempts: {exc}") from exc
            time.sleep(attempt)


def _download(url: str, dest: Path, progress, cancel: threading.Event | None) -> None:
    part = dest.with_name(dest.name + ".part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    done = part.stat().st_size if part.exists() else 0
    headers = {"User-Agent": USER_AGENT}
    if done:
        headers["Range"] = f"bytes={done}-"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=TIMEOUT) as response:
            if response.status != 206:
                done = 0
            total = done + int(response.headers.get("Content-Length") or 0)
            with open(part, "ab" if done else "wb") as out:
                while chunk := response.read(CHUNK_SIZE):
                    if cancel is not None and cancel.is_set():
                        raise Cancelled()
                    out.write(chunk)
                    done += len(chunk)
                    if progress:
                        progress(done, total)
    except urllib.error.HTTPError as exc:
        if exc.code == 416 and done:
            # The partial file already holds the whole content.
            part.replace(dest)
            return
        if exc.code >= 500:
            raise _Interrupted(f"HTTP {exc.code}") from exc
        raise ItchError(f"download failed: HTTP {exc.code}") from exc
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        raise _Interrupted(str(exc)) from exc
    if total and done != total:
        raise _Interrupted(f"the connection closed at {done} of {total} bytes")
    part.replace(dest)
