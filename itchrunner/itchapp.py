"""Read-only access to the library of the official itch app (its butler.db database)."""

import contextlib
import sqlite3
from pathlib import Path

ITCH_DIR = Path.home() / ".config" / "itch"
DB_FILE = ITCH_DIR / "db" / "butler.db"


def available() -> bool:
    return DB_FILE.is_file()


def _connect() -> sqlite3.Connection:
    connection = sqlite3.connect(f"file:{DB_FILE}?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    return connection


def api_key() -> str | None:
    """API key of the profile last logged into the itch app."""
    if not available():
        return None
    try:
        with contextlib.closing(_connect()) as connection:
            row = connection.execute("SELECT api_key FROM profiles ORDER BY last_connected DESC LIMIT 1").fetchone()
    except sqlite3.Error:
        return None
    return row["api_key"] if row and row["api_key"] else None


def installed_games() -> list[dict]:
    """Games installed by the itch app, as {game, path, platform}; game carries the same fields as the API."""
    if not available():
        return []
    query = """
        SELECT c.game_id, c.install_folder_name, c.custom_install_folder,
               g.title, g.url, g.cover_url, g.windows, g.linux, g.osx,
               u.windows AS upload_windows, u.linux AS upload_linux, u.osx AS upload_osx,
               l.path AS location
        FROM caves c
        JOIN games g ON g.id = c.game_id
        LEFT JOIN uploads u ON u.id = c.upload_id
        LEFT JOIN install_locations l ON l.id = c.install_location_id
    """
    try:
        with contextlib.closing(_connect()) as connection:
            rows = connection.execute(query).fetchall()
    except sqlite3.Error:
        return []
    games = []
    for row in rows:
        path = row["custom_install_folder"] or str(Path(row["location"] or ITCH_DIR / "apps") / row["install_folder_name"])
        traits = [f"p_{name}" for name in ("windows", "linux", "osx") if row[name]]
        platform = next((name for name in ("linux", "windows", "osx") if row[f"upload_{name}"]), "")
        game = {"id": row["game_id"], "title": row["title"], "url": row["url"], "cover_url": row["cover_url"], "traits": traits}
        games.append({"game": game, "path": path, "platform": platform})
    return games
