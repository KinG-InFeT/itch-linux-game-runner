"""GTK 4 / libadwaita user interface."""

import subprocess
import sys
import threading
import urllib.parse
from pathlib import Path

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

from . import __version__, api, config, itchapp, launcher, oauth  # noqa: E402
from .api import ItchClient, ItchError  # noqa: E402
from .library import Library, relative_candidates  # noqa: E402

APP_TITLE = "itch Linux Game Runner"
# Icons shipped with the checkout, so the app icon shows without installing anything.
ICON_DIR = Path(__file__).resolve().parent.parent / "data" / "icons"
COVER_DIR = config.DATA_DIR / "covers"
PLATFORM_LABELS = {"windows": "Windows", "linux": "Linux", "osx": "macOS"}
PLATFORM_ORDER = {"linux": 0, "windows": 1, "osx": 2}
COMPAT_OPTIONS = ("proton", "wine")
API_KEYS_URL = "https://itch.io/user/settings/api-keys"
OAUTH_APPS_URL = "https://itch.io/user/settings/oauth-apps"
WEBSITE_URL = "https://itch-runner.luongovincenzo.it"
SOURCE_URL = "https://github.com/KinG-InFeT/itch-linux-game-runner"
AUTHOR_URL = "https://luongovincenzo.it"


def on_main_thread(function):
    """Run the decorated method on the GTK main loop, whatever thread calls it."""

    def wrapper(*args, **kwargs):
        GLib.idle_add(lambda: (function(*args, **kwargs), False)[1])

    return wrapper


def human_size(size: float) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    return f"{size:.0f} {units[index]}" if index == 0 else f"{size:.1f} {units[index]}"


class GameRow(Adw.ActionRow):
    """One game of the library: cover, title, platforms and the actions available for it."""

    def __init__(self, main_window, game: dict):
        super().__init__(title=GLib.markup_escape_text(game["title"]), activatable=False)
        self.main_window = main_window
        self.game = game
        self.key_id = None       # download key, when the game was bought
        self.entry = None        # installed by this app
        self.itch_entry = None   # installed by the itch app
        self.cover = Gtk.Picture(content_fit=Gtk.ContentFit.COVER, width_request=63, height_request=50)
        self.cover.add_css_class("card")
        self.add_prefix(self.cover)
        self.platforms = Gtk.Label(css_classes=["dim-label", "caption"], valign=Gtk.Align.CENTER)
        self.add_suffix(self.platforms)
        self.install_button = self._add_button("folder-download-symbolic", "Install", main_window.on_install)
        self.play_button = self._add_button("media-playback-start-symbolic", "Play", main_window.on_play, "suggested-action")
        self.folder_button = self._add_button("folder-open-symbolic", "Open folder", main_window.on_open_folder)
        self.exe_button = self._add_button("application-x-executable-symbolic", "Change executable", main_window.on_change_exe)
        self.remove_button = self._add_button("user-trash-symbolic", "Remove", main_window.on_remove)

    def _add_button(self, icon, tooltip, handler, css_class="flat"):
        button = Gtk.Button(icon_name=icon, tooltip_text=tooltip, valign=Gtk.Align.CENTER, css_classes=[css_class])
        button.connect("clicked", lambda _button: handler(self))
        self.add_suffix(button)
        return button

    @property
    def installed(self) -> dict | None:
        return self.entry or self.itch_entry

    def refresh(self):
        installed = self.installed
        if installed:
            platform = PLATFORM_LABELS.get(installed["platform"], installed["platform"] or "unknown platform")
            via = " via Proton" if installed["platform"] == "windows" else ""
            source = "" if self.entry else " by the itch app"
            subtitle = f"Installed{source} · {platform}{via}"
            if not installed.get("exe"):
                subtitle += " · no executable found"
        elif api.platforms(self.game) == ["windows"]:
            subtitle = "Not installed · Windows only, runs through Proton"
        else:
            subtitle = "Not installed"
        self.set_subtitle(GLib.markup_escape_text(subtitle))
        self.platforms.set_text(" / ".join(PLATFORM_LABELS[p] for p in api.platforms(self.game)))
        self.play_button.set_visible(bool(installed and installed.get("exe")))
        self.folder_button.set_visible(bool(installed))
        self.exe_button.set_visible(bool(installed))
        self.remove_button.set_visible(bool(self.entry))
        self.install_button.set_tooltip_text("Reinstall" if self.entry else "Install")

    @on_main_thread
    def set_cover(self, path: Path):
        self.cover.set_filename(str(path))


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=APP_TITLE, default_width=960, default_height=680, icon_name=config.APP_ID)
        self.cfg = config.load()
        self.library = Library()
        self.client = None
        self.rows: dict[int, GameRow] = {}
        self.busy = False
        self.cancel = threading.Event()

        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)
        view = Adw.ToolbarView()
        self.toasts.set_child(view)
        header = Adw.HeaderBar()
        view.add_top_bar(header)
        self.refresh_button = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh library")
        self.refresh_button.connect("clicked", lambda _button: self.load_library())
        header.pack_start(self.refresh_button)
        menu = Gio.Menu()
        menu.append("Preferences", "win.preferences")
        menu.append("Change API key", "win.logout")
        menu.append("Website", "win.website")
        menu.append("About", "win.about")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu))
        for name, callback in (("preferences", self.on_preferences), ("logout", self.on_logout),
                               ("website", lambda: self.open_url(WEBSITE_URL)), ("about", self.on_about)):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _action, _param, callback=callback: callback())
            self.add_action(action)

        self.stack = Gtk.Stack()
        view.set_content(self.stack)
        self.stack.add_named(self._build_login(), "login")
        self.stack.add_named(self._build_library(), "library")
        if self.cfg["api_key"]:
            self.connect_with_key(self.cfg["api_key"])

    # Login -----------------------------------------------------------------------------------------------------

    def _build_login(self):
        page = Adw.StatusPage(icon_name=config.APP_ID, title="Connect your itch.io account")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER, width_request=460)

        self.oauth_button = Gtk.Button(label="Log in with itch.io", css_classes=["suggested-action", "pill"], halign=Gtk.Align.CENTER)
        self.oauth_button.connect("clicked", self.on_oauth_login)
        box.append(self.oauth_button)
        self.oauth_hint = Gtk.Label(css_classes=["dim-label", "caption"], wrap=True, justify=Gtk.Justification.CENTER)
        box.append(self.oauth_hint)

        box.append(Gtk.Label(label="Or use an API key", css_classes=["heading"], margin_top=12))
        steps = Gtk.Label(wrap=True, xalign=0, css_classes=["dim-label"])
        steps.set_markup("1. Open <b>itch.io → Settings → API keys</b> with the button below.\n"
                         "2. Press <b>Generate new API key</b>.\n"
                         "3. Copy the key and paste it here, then press <b>Connect</b>.")
        box.append(steps)
        open_button = Gtk.Button(label="Open the API keys page", halign=Gtk.Align.START, css_classes=["flat"])
        open_button.connect("clicked", lambda _button: self.open_url(API_KEYS_URL))
        box.append(open_button)
        group = Adw.PreferencesGroup()
        self.key_entry = Adw.PasswordEntryRow(title="API key")
        self.key_entry.connect("entry-activated", lambda _row: self.connect_with_key(self.key_entry.get_text().strip()))
        group.add(self.key_entry)
        box.append(group)
        buttons = Gtk.Box(spacing=12, halign=Gtk.Align.CENTER)
        connect_button = Gtk.Button(label="Connect", css_classes=["pill"])
        connect_button.connect("clicked", lambda _button: self.connect_with_key(self.key_entry.get_text().strip()))
        buttons.append(connect_button)
        if itchapp.available():
            import_button = Gtk.Button(label="Import from the itch app", css_classes=["pill"])
            import_button.connect("clicked", self.on_import_key)
            buttons.append(import_button)
        box.append(buttons)
        self.login_status = Gtk.Label(css_classes=["dim-label"], wrap=True)
        box.append(self.login_status)
        page.set_child(box)
        self.refresh_login_page()
        return page

    def refresh_login_page(self):
        """Show the browser login only when an OAuth client ID is configured."""
        has_client = bool(self.cfg.get("oauth_client_id", "").strip())
        self.oauth_button.set_visible(has_client)
        self.oauth_hint.set_text("Approve the access in your browser; nothing to copy." if has_client
                                 else "Browser login needs an itch.io OAuth client ID: set it in Preferences → Account.")

    def open_url(self, url: str):
        # The GTK launchers hand an activation token to the opened app, so on Wayland it comes to the front.
        Gtk.UriLauncher(uri=url).launch(self, None, None)

    def on_oauth_login(self, _button):
        client_id = self.cfg.get("oauth_client_id", "").strip()
        self.login_status.set_text("Waiting for the authorization in your browser…")
        self.oauth_button.set_sensitive(False)

        def work():
            try:
                token = oauth.login(client_id, lambda url: GLib.idle_add(self.open_url, url))
            except ItchError as exc:
                self.login_failed(f"Login failed: {exc}")
                return
            GLib.idle_add(self.connect_with_key, token)

        threading.Thread(target=work, daemon=True).start()

    def on_import_key(self, _button):
        key = itchapp.api_key()
        if key:
            self.connect_with_key(key)
        else:
            self.login_status.set_text("No logged-in profile found in the itch app.")

    def connect_with_key(self, key: str):
        if not key:
            self.login_status.set_text("Enter an API key.")
            return
        self.login_status.set_text("Connecting…")
        client = ItchClient(key)

        def work():
            try:
                user = client.profile()
            except ItchError as exc:
                self.login_failed(f"Login failed: {exc}")
                return
            self.login_done(client, user)

        threading.Thread(target=work, daemon=True).start()

    @on_main_thread
    def login_failed(self, message: str):
        self.login_status.set_text(message)
        self.oauth_button.set_sensitive(True)
        self.stack.set_visible_child_name("login")

    @on_main_thread
    def login_done(self, client: ItchClient, user: dict):
        self.client = client
        if self.cfg["api_key"] != client.api_key:
            self.cfg["api_key"] = client.api_key
            config.save(self.cfg)
        self.login_status.set_text("")
        self.oauth_button.set_sensitive(True)
        self.set_title(f"{APP_TITLE} · {user.get('username', '')}")
        self.stack.set_visible_child_name("library")
        self.load_library()

    def on_logout(self):
        self.cfg["api_key"] = ""
        config.save(self.cfg)
        self.client = None
        self.key_entry.set_text("")
        self.set_title(APP_TITLE)
        self.stack.set_visible_child_name("login")

    # Library ---------------------------------------------------------------------------------------------------

    def _build_library(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"], valign=Gtk.Align.START,
                                   margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        box.append(Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=1100, child=self.listbox), vexpand=True))

        status = Gtk.Box(spacing=12, margin_top=6, margin_bottom=6, margin_start=12, margin_end=12)
        self.status_label = Gtk.Label(xalign=0, hexpand=True)
        self.status_label.set_ellipsize(Pango.EllipsizeMode.END)
        status.append(self.status_label)
        self.progress = Gtk.ProgressBar(valign=Gtk.Align.CENTER, width_request=220, visible=False)
        status.append(self.progress)
        self.cancel_button = Gtk.Button(label="Cancel", visible=False)
        self.cancel_button.connect("clicked", lambda _button: self.cancel.set())
        status.append(self.cancel_button)
        self.log_toggle = Gtk.ToggleButton(label="Log")
        status.append(self.log_toggle)
        box.append(status)

        self.log_buffer = Gtk.TextBuffer()
        self.log_mark = self.log_buffer.create_mark(None, self.log_buffer.get_end_iter(), False)
        self.log_view = Gtk.TextView(buffer=self.log_buffer, editable=False, cursor_visible=False, monospace=True,
                                     left_margin=8, right_margin=8, top_margin=4, bottom_margin=4)
        self.log_revealer = Gtk.Revealer(child=Gtk.ScrolledWindow(child=self.log_view, min_content_height=200))
        self.log_toggle.connect("toggled", lambda button: self.log_revealer.set_reveal_child(button.get_active()))
        box.append(self.log_revealer)
        return box

    def load_library(self):
        self.refresh_button.set_sensitive(False)
        self.set_status("Loading library…")

        def work():
            try:
                keys = self.client.owned_keys()
            except ItchError as exc:
                self.toast(f"Could not load your purchases: {exc}")
                keys = []
            itch_games = itchapp.installed_games()
            for itch_entry in itch_games:
                itch_entry["exe"] = self._itch_exe(itch_entry)
            self.populate(keys, itch_games)

        threading.Thread(target=work, daemon=True).start()

    def _itch_exe(self, itch_entry: dict) -> str:
        """Executable of a game installed by the itch app: the user's choice, else the best candidate found."""
        root = Path(itch_entry["path"])
        override = self.library.exe_overrides.get(str(itch_entry["game"]["id"]))
        if override and (root / override).is_file():
            return override
        candidates = relative_candidates(root, itch_entry["platform"], itch_entry["game"]["title"])
        return candidates[0] if candidates else ""

    @on_main_thread
    def populate(self, keys: list[dict], itch_games: list[dict]):
        self.listbox.remove_all()
        self.rows = {}
        for key in keys:
            self._row(key["game"]).key_id = key["id"]
        for itch_entry in itch_games:
            self._row(itch_entry["game"]).itch_entry = itch_entry
        for entry in self.library.games.values():
            self._row(entry["game"]).entry = entry
        for row in sorted(self.rows.values(), key=lambda row: row.game["title"].lower()):
            row.refresh()
            self.listbox.append(row)
        self.set_status(self._count_text())
        self.refresh_button.set_sensitive(True)
        threading.Thread(target=self._fetch_covers, args=(list(self.rows.values()),), daemon=True).start()

    def _row(self, game: dict) -> GameRow:
        row = self.rows.get(game["id"])
        if row is None:
            row = self.rows[game["id"]] = GameRow(self, game)
        return row

    def _count_text(self) -> str:
        if not self.rows:
            return "No games yet: buy one on itch.io or install one with the itch app, then refresh."
        return f"{len(self.rows)} games"

    def _fetch_covers(self, rows: list[GameRow]):
        COVER_DIR.mkdir(parents=True, exist_ok=True)
        for row in rows:
            url = row.game.get("cover_url")
            if not url:
                continue
            suffix = Path(urllib.parse.urlparse(url).path).suffix or ".png"
            path = COVER_DIR / f"{row.game['id']}{suffix}"
            if not path.exists():
                try:
                    api.download(url, path)
                except ItchError:
                    continue
            row.set_cover(path)

    # Status and log --------------------------------------------------------------------------------------------

    @on_main_thread
    def set_status(self, text: str):
        self.status_label.set_text(text)

    @on_main_thread
    def toast(self, message: str):
        self.toasts.add_toast(Adw.Toast.new(message))
        self._log(message)

    @on_main_thread
    def append_log(self, line: str):
        self._log(line)

    def _log(self, line: str):
        self.log_buffer.insert(self.log_buffer.get_end_iter(), line + "\n")
        self.log_buffer.move_mark(self.log_mark, self.log_buffer.get_end_iter())
        self.log_view.scroll_mark_onscreen(self.log_mark)

    def show_progress(self, visible: bool):
        self.progress.set_visible(visible)
        self.cancel_button.set_visible(visible)
        self.progress.set_fraction(0)

    @on_main_thread
    def on_progress(self, stage: str, done: int, total: int):
        if stage == "download":
            text = f"Downloading… {human_size(done)} of {human_size(total)}" if total else f"Downloading… {human_size(done)}"
        elif stage == "proton":
            text = f"Downloading Proton components… {human_size(done)} of {human_size(total)}" if total else "Downloading Proton components…"
            self.progress.set_visible(True)
        else:
            text = f"Unpacking… {done} of {total} files" if total else "Unpacking…"
            self.cancel_button.set_visible(False)
        self.status_label.set_text(text)
        if total:
            self.progress.set_fraction(done / total)
        else:
            self.progress.pulse()

    # Actions ---------------------------------------------------------------------------------------------------

    def on_install(self, row: GameRow):
        if self.busy:
            self.toast("Wait for the current installation to finish")
            return
        self.busy = True
        self.cancel.clear()
        self.show_progress(True)
        self.set_status(f"Preparing {row.game['title']}…")

        def work():
            try:
                uploads = [u for u in self.client.uploads(row.game["id"], row.key_id)
                           if u.get("type", "default") == "default" and api.platforms(u)]
                uploads.sort(key=lambda u: min(PLATFORM_ORDER.get(p, 9) for p in api.platforms(u)))
                if not uploads:
                    raise ItchError("this game has no downloadable Linux or Windows build")
                upload = self.ask_upload(row.game["title"], uploads) if len(uploads) > 1 else uploads[0]
                if upload is None:
                    raise api.Cancelled()
                entry = self.library.install(self.client, row.game, upload, row.key_id, self.cfg["install_dir"],
                                             self.on_progress, self.cancel)
                self.install_done(row, entry)
            except api.Cancelled:
                self.toast("Installation cancelled")
            except (ItchError, OSError, subprocess.CalledProcessError) as exc:
                self.toast(f"Installation failed: {exc}")
            finally:
                self.install_finished()

        threading.Thread(target=work, daemon=True).start()

    def ask_upload(self, title: str, uploads: list[dict]) -> dict | None:
        """Ask which build to install; blocks the calling worker thread until the user answers."""
        answered = threading.Event()
        choice = []

        def show():
            labels = [f"{u['filename']} · {' / '.join(PLATFORM_LABELS.get(p, p) for p in api.platforms(u))}"
                      f" · {human_size(u.get('size', 0))}" for u in uploads]
            dropdown = Gtk.DropDown.new_from_strings(labels)
            dialog = Adw.AlertDialog(heading=f"Install {title}", body="Several builds are available. Pick the one to install.")
            dialog.set_extra_child(dropdown)
            dialog.add_response("cancel", "Cancel")
            dialog.add_response("install", "Install")
            dialog.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("install")

            def on_response(_dialog, response):
                if response == "install":
                    choice.append(uploads[dropdown.get_selected()])
                answered.set()

            dialog.connect("response", on_response)
            dialog.present(self)
            return False

        GLib.idle_add(show)
        answered.wait()
        return choice[0] if choice else None

    @on_main_thread
    def install_done(self, row: GameRow, entry: dict):
        row.entry = entry
        row.refresh()
        self.toast(f"{row.game['title']} installed" + ("" if entry["exe"] else ", but no executable was found"))

    @on_main_thread
    def install_finished(self):
        self.busy = False
        self.show_progress(False)
        self.set_status(self._count_text())

    def on_play(self, row: GameRow):
        entry = row.installed
        exe = Path(entry["path"]) / entry["exe"]
        if not exe.is_file():
            self.toast("Executable not found, pick another one with “Change executable”")
            return
        title = row.game["title"]
        self.log_toggle.set_active(True)
        self._log(f"▶ {title}: {exe}")

        def work():
            try:
                launcher.launch(exe, entry["platform"], row.game["id"], self.cfg, self.append_log,
                                lambda code: self.toast(f"{title} exited with code {code}"),
                                lambda done, total: self.on_progress("proton", done, total))
            except (ItchError, OSError) as exc:
                self.toast(f"Could not start {title}: {exc}")
            self.launch_started()

        threading.Thread(target=work, daemon=True).start()

    @on_main_thread
    def launch_started(self):
        if not self.busy:
            self.show_progress(False)
            self.set_status(self._count_text())

    def on_open_folder(self, row: GameRow):
        Gtk.FileLauncher(file=Gio.File.new_for_path(row.installed["path"])).launch(self, None, None)

    def on_change_exe(self, row: GameRow):
        entry = row.installed
        root = Path(entry["path"])
        candidates = entry.get("candidates") or relative_candidates(root, entry["platform"], row.game["title"])
        if not candidates:
            self.toast("No executable found in the game folder")
            return
        dropdown = Gtk.DropDown.new_from_strings(candidates)
        if entry.get("exe") in candidates:
            dropdown.set_selected(candidates.index(entry["exe"]))
        dialog = Adw.AlertDialog(heading="Change executable", body=f"File to run for {row.game['title']}.")
        dialog.set_extra_child(dropdown)
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("save", "Save")
        dialog.set_response_appearance("save", Adw.ResponseAppearance.SUGGESTED)

        def on_response(_dialog, response):
            if response == "save":
                entry["exe"] = candidates[dropdown.get_selected()]
                self.library.set_exe(row.game["id"], entry["exe"], own=row.entry is not None)
                row.refresh()

        dialog.connect("response", on_response)
        dialog.present(self)

    def on_remove(self, row: GameRow):
        dialog = Adw.AlertDialog(heading=f"Remove {row.game['title']}?",
                                 body="The game files are deleted. Saves and settings are kept (the Proton prefix and the "
                                      "Unreal Engine “Saved” folders) and come back when the game is installed again.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("remove", "Remove")
        dialog.set_response_appearance("remove", Adw.ResponseAppearance.DESTRUCTIVE)

        def on_response(_dialog, response):
            if response == "remove":
                threading.Thread(target=self._remove, args=(row,), daemon=True).start()

        dialog.connect("response", on_response)
        dialog.present(self)

    def _remove(self, row: GameRow):
        self.library.remove(row.game["id"])
        self.removed(row)

    @on_main_thread
    def removed(self, row: GameRow):
        row.entry = None
        row.refresh()
        self.toast(f"{row.game['title']} removed")

    # Dialogs ---------------------------------------------------------------------------------------------------

    def on_preferences(self):
        dialog = Adw.PreferencesDialog(title="Preferences")
        page = Adw.PreferencesPage()
        dialog.add(page)
        account_group = Adw.PreferencesGroup(
            title="Account",
            description="The browser login uses the project's own itch.io OAuth application. To use yours instead, register one "
                        "on itch.io (Settings → OAuth applications) with the redirect URI http://127.0.0.1:34567/callback and paste its Client ID.",
        )
        page.add(account_group)
        client_id = Adw.EntryRow(title="itch.io OAuth client ID")
        client_id.set_text(self.cfg.get("oauth_client_id", ""))
        account_group.add(client_id)
        oauth_apps_button = Gtk.Button(label="Open the OAuth applications page", halign=Gtk.Align.START, css_classes=["flat"], margin_top=6)
        oauth_apps_button.connect("clicked", lambda _button: self.open_url(OAUTH_APPS_URL))
        account_group.add(oauth_apps_button)
        install_group = Adw.PreferencesGroup(title="Installation")
        page.add(install_group)
        install_dir = Adw.EntryRow(title="Install folder")
        install_dir.set_text(self.cfg["install_dir"])
        install_group.add(install_dir)
        compat_group = Adw.PreferencesGroup(
            title="Windows games",
            description="Proton runs directly, without Steam. The latest GE-Proton is downloaded the first time a Windows game starts.",
        )
        page.add(compat_group)
        layer = Adw.ComboRow(title="Compatibility layer", model=Gtk.StringList.new(["Proton", "System Wine"]))
        layer.set_selected(COMPAT_OPTIONS.index(self.cfg["compat"]) if self.cfg["compat"] in COMPAT_OPTIONS else 0)
        compat_group.add(layer)
        proton = Adw.EntryRow(title="Proton folder (empty = GE-Proton managed by the app)")
        proton.set_text(self.cfg["proton"])
        compat_group.add(proton)

        def on_closed(_dialog):
            self.cfg.update(
                oauth_client_id=client_id.get_text().strip(),
                install_dir=install_dir.get_text().strip() or config.DEFAULTS["install_dir"],
                compat=COMPAT_OPTIONS[layer.get_selected()],
                proton=proton.get_text().strip(),
            )
            config.save(self.cfg)
            self.refresh_login_page()

        dialog.connect("closed", on_closed)
        dialog.present(self)

    def on_about(self):
        dialog = Adw.AboutDialog(
            application_name=APP_TITLE,
            application_icon=config.APP_ID,
            version=__version__,
            developer_name="Vincenzo Luongo",
            developers=[f"Vincenzo Luongo {AUTHOR_URL}"],
            copyright="© 2026 Vincenzo Luongo",
            website=WEBSITE_URL,
            issue_url=f"{SOURCE_URL}/issues",
            comments="Installs the games of your itch.io library on Linux and runs the Windows-only ones through Proton, "
                     "no Steam required.\n\nitch.io is a trademark of its owner; this project is independent and not affiliated with it.",
        )
        dialog.add_link("Source code on GitHub", SOURCE_URL)
        dialog.add_link("Author's website", AUTHOR_URL)
        dialog.present(self)


class Application(Adw.Application):
    def __init__(self):
        super().__init__(application_id=config.APP_ID)

    def do_activate(self):
        Gtk.IconTheme.get_for_display(Gdk.Display.get_default()).add_search_path(str(ICON_DIR))
        window = self.props.active_window or MainWindow(self)
        window.present()


def main(argv=None) -> int:
    return Application().run(argv if argv is not None else sys.argv)
