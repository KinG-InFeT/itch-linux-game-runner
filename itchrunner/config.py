"""Configuration file and well-known directories."""

import json
import os
from pathlib import Path

APP_NAME = "itch-linux-game-runner"
APP_ID = "io.github.itch_linux_game_runner"

CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / APP_NAME
DATA_DIR = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / APP_NAME
CONFIG_FILE = CONFIG_DIR / "config.json"

DEFAULTS = {
    "api_key": "",
    # The project's own itch.io OAuth application (a public client, PKCE flow); override it with your own if you fork.
    "oauth_client_id": "5937caaa5a9e994edd61ca4eead91d2c",
    "install_dir": str(DATA_DIR / "games"),
    # "" = UMU-Proton (managed by umu-launcher), "GE-Proton" = latest GE-Proton, or the path of a Proton build.
    "proton": "",
    # Steam Linux Runtime container: "auto" (off when the kernel blocks unprivileged user namespaces), "on" or "off".
    "runtime": "auto",
    # "umu" = Proton through umu-launcher, "wine" = the wine installed on the system.
    "compat": "umu",
}


def load() -> dict:
    cfg = dict(DEFAULTS)
    try:
        saved = json.loads(CONFIG_FILE.read_text())
    except (OSError, ValueError):
        saved = {}
    # An empty value means "use the default", so clearing a field in the preferences restores it.
    cfg.update({key: value for key, value in saved.items() if value != ""})
    return cfg


def save(cfg: dict) -> None:
    """Write the configuration readable by the user only: it holds the API key."""
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.touch(mode=0o600, exist_ok=True)
    CONFIG_FILE.chmod(0o600)
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2))
