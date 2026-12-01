<img src="data/icons/hicolor/scalable/apps/io.github.itch_linux_game_runner.svg" alt="" width="96" align="right">

# itch Linux Game Runner

Website: <https://itch-runner.luongovincenzo.it>

A small GTK 4 desktop app for Ubuntu 24.04 and later (tested on 24.04 and 26.04) that connects to your itch.io
account, downloads the games you own and runs the **Windows-only** ones through Proton. Steam is not required: the app downloads
GE-Proton itself and starts it directly, the way Steam would, with one Wine prefix per game.

Linux builds are run natively, and the games already installed by the official itch app are listed and
launchable too.

## Screenshots

The library: purchases from itch.io plus the games installed by the itch app, each with its platforms. Windows-only
games are marked as running through Proton.

![Library](docs/screenshots/library.png)

Napuland 2026, a Windows-only Unreal Engine 5 game, running through GE-Proton on Ubuntu 24.04 without Steam.

![Napuland 2026 gameplay](docs/screenshots/napuland-2026.jpg)

Its intro video, decoded through Media Foundation once the libva fix described below is in place.

![Napuland 2026 intro](docs/screenshots/napuland-2026-intro.jpg)

## Requirements

Ubuntu 24.04+ with a desktop session, Wayland or X11 (on 26.04 GNOME runs on Wayland only). Everything else is
already part of a standard Ubuntu desktop:

```sh
sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1 7zip
```

`7zip` is optional (only for `.7z` uploads); `.rar` uploads also need `7zip-rar` from multiverse. No Python
packages are installed: the app uses the system `python3` and PyGObject.

32-bit Windows games need the host's 32-bit graphics libraries (Proton runs outside the runtime container).
With the Mesa drivers (Intel, AMD):

```sh
sudo dpkg --add-architecture i386 && sudo apt update
sudo apt install libvulkan1:i386 mesa-vulkan-drivers:i386 libgl1-mesa-dri:i386
```

## Run

```sh
./itch-runner          # start the app
./install.sh           # optional: add it to the application menu, with its icon
```

The menu entry is named after the application ID (`io.github.itch_linux_game_runner.desktop`): GNOME on Wayland
uses it to give the running window its icon and to keep it on the dash. Running `./install.sh` again replaces the
entry written by older versions.

## Signing in

![Login](docs/screenshots/login.png)

Three ways, all ending with a token stored in `~/.config/itch-linux-game-runner/config.json` (readable by your
user only):

- **Log in with itch.io** (OAuth 2.0, authorization code with PKCE). The browser opens the itch.io authorization
  page, you approve, and the app receives the token on a loopback address; nothing to copy. The token covers the
  `profile:me`, `profile:owned` and `game:view:uploads` scopes and never expires. The app ships with the Client ID
  of its own itch.io OAuth application (a public client, PKCE flow, no secret). If you fork the project, register
  your own: itch.io → Settings → **OAuth applications** → new application with redirect URI
  `http://127.0.0.1:34567/callback` (the port may differ at runtime), then set its Client ID in Preferences → Account
  or in `DEFAULTS` of `itchrunner/config.py`.
- **API key**: the page lists the steps and opens itch.io → Settings → API keys for you; generate a key, paste
  it and press Connect.
- **Import from the itch app**: reuses the login of the official itch app installed on this computer.

## How it works

- **Library.** The purchases come from the itch.io API (`/profile/owned-keys`); the games installed by the
  itch app are read from its database (`~/.config/itch/db/butler.db`, read-only).
- **Install.** The app fetches the uploads of a game, lets you pick a build when there are several (Linux
  builds are proposed first), downloads the archive with resume support and unpacks it into
  `~/.local/share/itch-linux-game-runner/games/<game>/`. The best executable is picked automatically
  (shallowest, named like the game, never an installer or crash handler) and can be changed from the row menu.
- **Saves of Unreal Engine games.** Development builds keep their settings and saves in `Saved/` folders next
  to the game, not in the prefix. When a game is reinstalled, updated or removed, the app moves them to
  `~/.local/share/itch-linux-game-runner/saved/<game id>/` and puts them back after the next install, into the
  project folder of the same name even when the new version's top folder is named differently. They replace the
  files of the same name the new version ships (some archives include the developer's own settings and saves).
- **Launch.** Linux builds run natively. Windows builds run with Proton:
  - the latest **GE-Proton** is downloaded from GitHub on the first launch (about 560 MB, SHA-512 verified)
    into `~/.local/share/itch-linux-game-runner/proton/`;
  - each game gets its own prefix in `~/.local/share/itch-linux-game-runner/prefixes/<game id>/`, which is
    kept when the game is removed (most games keep their saves and settings there);
  - Proton is started directly on the host (`proton waitforexitandrun`), not inside the Steam Linux Runtime
    container: on Ubuntu 24.04+ AppArmor denies the unprivileged user namespaces the container needs to
    anything that is not Steam itself, so umu-launcher and similar wrappers fail with
    `bwrap: setting up uid map: Permission denied`.
  - Running on the host means Proton uses the host's libraries. GE-Proton's bundled FFmpeg (the Media
    Foundation video decoder) needs libva 2.21+, while Ubuntu 24.04 ships 2.20: there the app downloads libva
    2.22 from the Ubuntu archive once, into `tools/lib`, and exposes it through `LD_LIBRARY_PATH`. Without it,
    Unreal Engine games that play videos through Media Foundation (ElectraPlayer) crash on the first video.
    Ubuntu 26.04 ships libva 2.23, so nothing is downloaded there.
- **Wayland.** The app is a native Wayland client. Games run through XWayland, with Proton's default X11 driver.
  Web pages and game folders are opened through GTK, which hands the browser or the file manager an activation
  token, so on Wayland they come to the front instead of opening behind the app.
- **Log.** The output of the running game is shown in the app (Log button) and written to
  `~/.local/share/itch-linux-game-runner/logs/<game id>.log`.

## Preferences

- **OAuth client ID**: the itch.io application used by the browser login; empty = the project's own.
- **Install folder**: where games are unpacked.
- **Compatibility layer**: Proton (default) or the system Wine (`wine` in `PATH`, usually worse).
- **Proton folder**: leave empty to use the GE-Proton managed by the app, or point it at any Proton build.

## Tips for Unreal Engine games

- The "Known issues with graphics driver" warning appears because Proton reports a dummy driver version.
  Disable it per game with a `Saved/Config/Windows/Engine.ini` next to the game's `Binaries` folder
  (or in `%LOCALAPPDATA%/<Game>/Saved/Config/Windows/` inside the prefix for Shipping builds):

  ```ini
  [SystemSettings]
  r.WarnOfBadDrivers=0
  ```

- Development builds of Unreal Engine 5.0 can hit, now and then, an audio assertion a few seconds after start,
  `Assertion failed: !Cache.Contains(NewDeviceEntry->DeviceId)` (`WindowsMMDeviceInfoCache.cpp`): an audio device
  is reported as added while the engine already knows it. The game keeps going for a minute, then closes with
  exit code 3. Turn that device cache off in the same `Engine.ini`:

  ```ini
  [ConsoleVariables]
  au.UseCachedDeviceInfoCache=0
  ```

## Website

`site/` holds the public page served at <https://itch-runner.luongovincenzo.it>.

## Limitations

- Uploads that are bare installers (`Setup.exe`) are copied as they are and running them installs into the
  prefix; the installed executable then has to be chosen by hand.
- HTML and macOS builds are not supported.
- 32-bit Windows games need the host's 32-bit graphics libraries (see Requirements).
- One installation at a time.
