"""GTK 4 / libadwaita user interface."""

import subprocess
import sys
import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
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
# Covers downloaded, and games checked for updates, at once.
WORKERS = 4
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


def spinner(size: int, **props) -> Gtk.Widget:
    """A loading indicator: libadwaita's (1.6+, Ubuntu 26.04) or GTK's (Ubuntu 24.04 ships libadwaita 1.5)."""
    if hasattr(Adw, "Spinner"):
        return Adw.Spinner(width_request=size, height_request=size, **props)
    return Gtk.Spinner(spinning=True, width_request=size, height_request=size, **props)


def human_size(size: float) -> str:
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    index = 0
    while size >= 1024 and index < len(units) - 1:
        size /= 1024
        index += 1
    return f"{size:.0f} {units[index]}" if index == 0 else f"{size:.1f} {units[index]}"


class GameRow(Adw.ActionRow):
    """One game of the library or of a collection: cover, title, platforms and the actions available for it.

    A game can have a row in several lists; its state is read from the main window and the library, so they all agree.
    """

    def __init__(self, main_window, game: dict):
        super().__init__(title=GLib.markup_escape_text(game["title"]), activatable=False)
        self.main_window = main_window
        self.game = game
        self.sort_key = game["title"].casefold()  # also what the search matches
        # The cover: a spinner until it is downloaded, a game icon when there is none. It is an overlay on a box of
        # fixed size, since a picture alone grows to the size of its image.
        self.cover = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.cover.add_named(spinner(20, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER), "loading")
        self.picture = Gtk.Picture(content_fit=Gtk.ContentFit.COVER)
        self.cover.add_named(self.picture, "image")
        self.cover.add_named(Gtk.Image(icon_name="applications-games-symbolic", pixel_size=24, css_classes=["dim-label"]), "none")
        self.cover.set_visible_child_name("loading" if game.get("cover_url") else "none")
        frame = Gtk.Overlay(child=Gtk.Box(width_request=63, height_request=50), valign=Gtk.Align.CENTER,
                            overflow=Gtk.Overflow.HIDDEN, css_classes=["card"])
        frame.add_overlay(self.cover)
        self.add_prefix(frame)
        self.platforms = Gtk.Label(css_classes=["dim-label", "caption"], valign=Gtk.Align.CENTER)
        self.add_suffix(self.platforms)
        # Shown in place of the buttons while the game is being installed or removed.
        self.busy_spinner = spinner(16, valign=Gtk.Align.CENTER, tooltip_text="Working…")
        self.add_suffix(self.busy_spinner)
        self.store_button = self._add_button("web-browser-symbolic", "Open on itch.io",
                                             lambda row: main_window.open_url(row.game["url"]))
        self.install_button = self._add_button("folder-download-symbolic", "Install", main_window.on_install)
        self.play_button = self._add_button("media-playback-start-symbolic", "Play", main_window.on_play, "suggested-action")
        self.stop_button = self._add_button("media-playback-stop-symbolic", "Stop the game", main_window.on_stop, "destructive-action")
        self.folder_button = self._add_button("folder-open-symbolic", "Open folder", main_window.on_open_folder)
        self.exe_button = self._add_button("application-x-executable-symbolic", "Change executable", main_window.on_change_exe)
        self.remove_button = self._add_button("user-trash-symbolic", "Remove", main_window.on_remove)

    def _add_button(self, icon, tooltip, handler, css_class="flat"):
        button = Gtk.Button(icon_name=icon, tooltip_text=tooltip, valign=Gtk.Align.CENTER, css_classes=[css_class])
        button.connect("clicked", lambda _button: handler(self))
        self.add_suffix(button)
        return button

    @property
    def key_id(self) -> int | None:
        """Download key, when the game was bought."""
        return self.main_window.key_ids.get(self.game["id"])

    @property
    def entry(self) -> dict | None:
        """Installed by this app."""
        return self.main_window.library.games.get(str(self.game["id"]))

    @property
    def itch_entry(self) -> dict | None:
        """Installed by the itch app."""
        return self.main_window.itch_entries.get(self.game["id"])

    @property
    def installed(self) -> dict | None:
        return self.entry or self.itch_entry

    def refresh(self):
        installed = self.installed
        running = self.game["id"] in self.main_window.running
        working = self.game["id"] in self.main_window.working
        update = self.game["id"] in self.main_window.updates
        browser_game = self.game.get("type") == "html"
        not_bought = self.key_id is None and self.game.get("min_price", 0) > 0
        if installed:
            platform = PLATFORM_LABELS.get(installed["platform"], installed["platform"] or "unknown platform")
            via = " via Proton" if installed["platform"] == "windows" else ""
            state = "Running" if running else "Installed" + ("" if self.entry else " by the itch app")
            subtitle = f"{state} · {platform}{via}"
            if update:
                subtitle += " · update available"
            if not installed.get("exe"):
                subtitle += " · no executable found"
        elif browser_game:
            subtitle = "Browser game: play it on itch.io"
        elif not_bought:
            subtitle = "Not installed · paid and not bought: only its demos, if any, can be installed"
        elif api.platforms(self.game) == ["windows"]:
            subtitle = "Not installed · Windows only, runs through Proton"
        else:
            subtitle = "Not installed"
        self.set_subtitle(GLib.markup_escape_text(subtitle))
        self.platforms.set_text(" / ".join(PLATFORM_LABELS[p] for p in api.platforms(self.game)))
        # While it runs, its files must stay: no reinstall or removal, and Stop in place of Play.
        idle = not working and not running
        self.busy_spinner.set_visible(working)
        self.store_button.set_visible(idle and not installed and (browser_game or not_bought))
        self.install_button.set_visible(idle and not browser_game)
        self.play_button.set_visible(idle and bool(installed and installed.get("exe")))
        self.stop_button.set_visible(running)
        self.folder_button.set_visible(not working and bool(installed))
        self.exe_button.set_visible(idle and bool(installed))
        self.remove_button.set_visible(idle and bool(self.entry))
        self.install_button.set_icon_name("software-update-available-symbolic" if update else "folder-download-symbolic")
        self.install_button.set_tooltip_text("Update to the new version" if update else "Reinstall" if self.entry else "Install")

    @on_main_thread
    def set_cover(self, path: Path | None):
        """Show the downloaded cover, or the placeholder when there is none."""
        if path:
            self.picture.set_filename(str(path))
        self.cover.set_visible_child_name("image" if path else "none")


class GameList:
    """A list of games kept sorted by title, one row per game: the Installed and Library tabs."""

    def __init__(self, main_window, empty_text: str):
        self.main_window = main_window
        self.empty_text = empty_text
        self.query = ""
        self.rows: dict[int, GameRow] = {}
        self.listbox = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, css_classes=["boxed-list"], valign=Gtk.Align.START,
                                   margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        # GTK keeps the rows in order and filtered as they are added, also in libraries of thousands of games.
        self.listbox.set_sort_func(lambda a, b: (a.sort_key > b.sort_key) - (a.sort_key < b.sort_key))
        self.listbox.set_filter_func(lambda row: self.query in row.sort_key)
        # Shown when no row is visible: the list is empty, or the search matches none.
        self.placeholder = Gtk.Label(label=empty_text, wrap=True, css_classes=["dim-label"],
                                     margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        self.listbox.set_placeholder(self.placeholder)

    def filter(self, query: str):
        """Show only the games whose title contains query (casefolded); all of them when it is empty."""
        self.query = query
        self.listbox.invalidate_filter()
        self.placeholder.set_label("No game matches the search." if query else self.empty_text)

    def fill(self, games: list[dict]):
        """Replace the rows with these games; for a game listed twice the first entry wins."""
        # Row by row: remove_all() would also drop the placeholder.
        for row in self.rows.values():
            self.listbox.remove(row)
        self.rows = {}
        for game in games:
            self.add(game)

    def add(self, game: dict) -> GameRow:
        """The row of a game, added when missing."""
        row = self.rows.get(game["id"])
        if row is None:
            row = self.rows[game["id"]] = GameRow(self.main_window, game)
            row.refresh()
            self.listbox.append(row)
        return row

    def remove(self, game_id: int):
        row = self.rows.pop(game_id, None)
        if row:
            self.listbox.remove(row)


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app):
        super().__init__(application=app, title=APP_TITLE, default_width=960, default_height=680, icon_name=config.APP_ID)
        self.cfg = config.load()
        self.library = Library()
        self.client = None
        self.key_ids: dict[int, int] = {}        # download key of each bought game
        self.itch_entries: dict[int, dict] = {}  # games installed by the itch app
        self.collection_rows: list[GameRow] = []
        self.collection_groups: list[tuple[Adw.PreferencesGroup, list[GameRow]]] = []
        self.working: set[int] = set()            # games being installed, removed or stopped
        self.updates: set[int] = set()            # installed games with a new version on itch.io
        self.running: dict[int, subprocess.Popen] = {}
        self.busy = False
        self.cancel = threading.Event()

        self.toasts = Adw.ToastOverlay()
        self.set_content(self.toasts)
        view = Adw.ToolbarView()
        self.toasts.set_child(view)
        self.header = header = Adw.HeaderBar()
        view.add_top_bar(header)
        # Installed, Library and Collections tabs; they take the place of the window title once signed in.
        self.view_switcher = Adw.ViewSwitcher(policy=Adw.ViewSwitcherPolicy.WIDE)
        self.refresh_button = Gtk.Button(icon_name="view-refresh-symbolic", tooltip_text="Refresh library")
        self.refresh_button.connect("clicked", lambda _button: self.load_library())
        header.pack_start(self.refresh_button)
        menu = Gio.Menu()
        menu.append("Preferences", "win.preferences")
        menu.append("Change API key", "win.logout")
        menu.append("Website", "win.website")
        menu.append("About", "win.about")
        header.pack_end(Gtk.MenuButton(icon_name="open-menu-symbolic", menu_model=menu))
        # Search, always shown below the header once signed in: filters every tab by title. Typing anywhere in the
        # window goes into it, Ctrl+F focuses it, Escape empties it.
        self.search_entry = Gtk.SearchEntry(placeholder_text="Search games (Ctrl+F)", hexpand=True)
        self.search_entry.connect("search-changed", lambda _entry: self.apply_search())
        self.search_entry.connect("stop-search", lambda entry: entry.set_text(""))
        self.search_box = Adw.Clamp(maximum_size=600, child=self.search_entry, visible=False,
                                    margin_top=6, margin_bottom=6, margin_start=12, margin_end=12)
        view.add_top_bar(self.search_box)
        app.set_accels_for_action("win.search", ["<Control>f"])
        for name, callback in (("preferences", self.on_preferences), ("logout", self.on_logout),
                               ("website", lambda: self.open_url(WEBSITE_URL)), ("about", self.on_about),
                               ("search", lambda: self.client and self.search_entry.grab_focus())):
            action = Gio.SimpleAction.new(name, None)
            action.connect("activate", lambda _action, _param, callback=callback: callback())
            self.add_action(action)

        self.stack = Gtk.Stack()
        view.set_content(self.stack)
        self.stack.add_named(self._build_login(), "login")
        self.stack.add_named(self._build_library(), "library")
        if self.cfg["api_key"]:
            # Signed in before: straight to the library, loading, instead of a flash of the login page.
            self.show_loading("Connecting to itch.io…")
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
        status = Gtk.Box(spacing=8, halign=Gtk.Align.CENTER)
        self.login_spinner = spinner(16, visible=False)
        status.append(self.login_spinner)
        self.login_status = Gtk.Label(css_classes=["dim-label"], wrap=True)
        status.append(self.login_status)
        box.append(status)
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

    def login_message(self, text: str, waiting: bool = False):
        self.login_status.set_text(text)
        self.login_spinner.set_visible(waiting)

    def on_oauth_login(self, _button):
        client_id = self.cfg.get("oauth_client_id", "").strip()
        self.login_message("Waiting for the authorization in your browser…", waiting=True)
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
            self.login_message("No logged-in profile found in the itch app.")

    def connect_with_key(self, key: str):
        if not key:
            self.login_message("Enter an API key.")
            return
        self.login_message("Connecting…", waiting=True)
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
        self.login_message(message)
        self.oauth_button.set_sensitive(True)
        self.stack.set_visible_child_name("login")

    @on_main_thread
    def login_done(self, client: ItchClient, user: dict):
        self.client = client
        if self.cfg["api_key"] != client.api_key:
            self.cfg["api_key"] = client.api_key
            config.save(self.cfg)
        self.login_message("")
        self.oauth_button.set_sensitive(True)
        self.set_title(f"{APP_TITLE} · {user.get('username', '')}")
        self.header.set_title_widget(self.view_switcher)
        self.search_box.set_visible(True)
        self.search_entry.set_key_capture_widget(self)
        self.stack.set_visible_child_name("library")
        self.load_library()

    def on_logout(self):
        self.cfg["api_key"] = ""
        config.save(self.cfg)
        self.client = None
        self.key_entry.set_text("")
        self.set_title(APP_TITLE)
        self.header.set_title_widget(None)
        self.search_entry.set_text("")
        self.search_box.set_visible(False)
        self.search_entry.set_key_capture_widget(None)
        self.stack.set_visible_child_name("login")

    # Library ---------------------------------------------------------------------------------------------------

    def _build_library(self):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        views = Adw.ViewStack()

        def add_tab(child, name, title, icon):
            views.add_titled_with_icon(Gtk.ScrolledWindow(child=Adw.Clamp(maximum_size=1100, child=child)), name, title, icon)

        # The first tab, shown at start: what is on this computer, to play it or remove it.
        self.installed_list = GameList(self, "No games installed yet: install one from the Library or the Collections tab.")
        add_tab(self.installed_list.listbox, "installed", "Installed", "drive-harddisk-symbolic")
        self.library_list = GameList(self, "No games yet: buy one on itch.io, or install one with the itch app, then refresh.")
        add_tab(self.library_list.listbox, "library", "Library", "applications-games-symbolic")
        # One group per collection of the user, filled by show_collections().
        self.collections_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24,
                                       margin_top=18, margin_bottom=18, margin_start=18, margin_end=18)
        add_tab(self.collections_box, "collections", "Collections", "starred-symbolic")
        self.view_switcher.set_stack(views)
        # Covers the tabs while there is nothing to show yet (see show_loading).
        loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, halign=Gtk.Align.CENTER, valign=Gtk.Align.CENTER)
        loading.append(spinner(32, halign=Gtk.Align.CENTER))
        self.loading_label = Gtk.Label(css_classes=["dim-label"])
        loading.append(self.loading_label)
        self.library_stack = Gtk.Stack(vexpand=True, transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.library_stack.add_named(views, "views")
        self.library_stack.add_named(loading, "loading")
        box.append(self.library_stack)

        status = Gtk.Box(spacing=8, margin_top=6, margin_bottom=6, margin_start=12, margin_end=12)
        self.status_spinner = spinner(16, visible=False, valign=Gtk.Align.CENTER)
        status.append(self.status_spinner)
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

    def show_loading(self, text: str):
        """Show the library page with a spinner in place of the tabs, while there is nothing to list yet."""
        self.loading_label.set_text(text)
        self.library_stack.set_visible_child_name("loading")
        self.stack.set_visible_child_name("library")

    def load_library(self):
        self.refresh_button.set_sensitive(False)
        if not self.library_list.rows and not self.collection_rows:
            self.show_loading("Loading your library and collections…")
        self.set_status("Loading library and collections…", busy=True)

        def work():
            try:
                keys = self.client.owned_keys()
            except ItchError as exc:
                self.toast(f"Could not load your purchases: {exc}")
                keys = []
            try:
                collections = [(collection, self.client.collection_games(collection["id"]))
                               for collection in self.client.collections()]
            except ItchError as exc:
                self.toast(f"Could not load your collections: {exc}")
                collections = []
            repaired = self.library.repair()
            if repaired:
                self.toast(f"Found the executable of {', '.join(repaired)}")
            itch_games = itchapp.installed_games()
            for itch_entry in itch_games:
                itch_entry["exe"] = self._itch_exe(itch_entry)
            self.populate(keys, itch_games, collections)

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
    def populate(self, keys: list[dict], itch_games: list[dict], collections: list[tuple[dict, list[dict]]]):
        """Fill the tabs: installed games (by this app or the itch app), the library (those plus the purchases) and the
        collections."""
        self.key_ids = {key["game"]["id"]: key["id"] for key in keys}
        self.itch_entries = {itch_entry["game"]["id"]: itch_entry for itch_entry in itch_games}
        installed = [itch_entry["game"] for itch_entry in itch_games] + [entry["game"] for entry in self.library.games.values()]
        self.installed_list.fill(installed)
        self.library_list.fill([key["game"] for key in keys] + installed)
        self.show_collections(collections)
        self.apply_search()
        self.library_stack.set_visible_child_name("views")
        self.set_status(self._count_text())
        self.refresh_button.set_sensitive(True)
        threading.Thread(target=self._fetch_covers, args=(self._all_rows(),), daemon=True).start()
        threading.Thread(target=self._check_updates, args=(list(self.library.games),), daemon=True).start()

    def show_collections(self, collections: list[tuple[dict, list[dict]]]):
        while child := self.collections_box.get_first_child():
            self.collections_box.remove(child)
        self.collection_rows, self.collection_groups = [], []
        for collection, games in collections:
            group = Adw.PreferencesGroup(title=GLib.markup_escape_text(collection["title"]))
            rows = [GameRow(self, game) for game in games]
            for row in rows:
                row.refresh()
                group.add(row)
            self.collection_rows += rows
            self.collection_groups.append((group, rows))
            self.collections_box.append(group)
        if not collections:
            self.collections_box.append(Adw.StatusPage(
                icon_name="starred-symbolic", title="No collections",
                description="Add games to a collection on itch.io, such as your wishlist, then refresh: they show up here "
                            "and the free ones can be installed."))

    def apply_search(self):
        """Show, in every tab, only the games whose title contains the search text."""
        query = self.search_entry.get_text().strip().casefold()
        self.installed_list.filter(query)
        self.library_list.filter(query)
        for group, rows in self.collection_groups:
            shown = 0
            for row in rows:
                row.set_visible(query in row.sort_key)
                shown += row.get_visible()
            group.set_description(f"{shown} of {len(rows)} games match" if query else f"{len(rows)} games")

    def _all_rows(self) -> list[GameRow]:
        return [*self.installed_list.rows.values(), *self.library_list.rows.values(), *self.collection_rows]

    def _rows_of(self, game_id: int) -> list[GameRow]:
        """Every row of a game: in each tab and each collection that holds it."""
        return [row for row in self._all_rows() if row.game["id"] == game_id]

    def _count_text(self) -> str:
        if not self.library_list.rows and not self.collection_rows:
            return "No games yet: buy one or add one to a collection on itch.io, or install one with the itch app, then refresh."
        text = f"{len(self.installed_list.rows)} installed · {len(self.library_list.rows)} in your library"
        if self.collection_rows:
            text += f" · {len(self.collection_rows)} in your collections"
        return text

    def _fetch_covers(self, rows: list[GameRow]):
        """Show the covers, downloading the missing ones a few at a time; each game's is fetched once for all its rows."""
        COVER_DIR.mkdir(parents=True, exist_ok=True)
        rows_by_game: dict[int, list[GameRow]] = {}
        for row in rows:
            rows_by_game.setdefault(row.game["id"], []).append(row)

        def fetch(game_rows: list[GameRow]):
            game = game_rows[0].game
            path = None
            if url := game.get("cover_url"):
                path = COVER_DIR / f"{game['id']}{Path(urllib.parse.urlparse(url).path).suffix or '.png'}"
                if not path.exists():
                    try:
                        api.download(url, path)
                    except ItchError:
                        path = None
            for row in game_rows:
                row.set_cover(path)

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            pool.map(fetch, rows_by_game.values())

    def _installable_uploads(self, game_id: int, key_id: int | None) -> list[dict]:
        """The builds of a game this app can install, Linux first. Builds that state no platform are kept, last:
        install() reads the platform from their files."""
        uploads = [u for u in self.client.uploads(game_id, key_id)
                   if u.get("type", "default") == "default" and api.platforms(u) != ["osx"]]
        uploads.sort(key=lambda u: min((PLATFORM_ORDER.get(p, 9) for p in api.platforms(u)), default=len(PLATFORM_ORDER)))
        return uploads

    def _check_updates(self, game_ids: list[str]):
        """Ask itch.io, a few games at a time, for the builds the games installed by this app offer now. Games installed
        by the itch app are updated by the itch app."""
        def fetch(game_id: str):
            try:
                return game_id, self._installable_uploads(int(game_id), self.key_ids.get(int(game_id)))
            except ItchError:
                return game_id, None

        with ThreadPoolExecutor(max_workers=WORKERS) as pool:
            found = {game_id: uploads for game_id, uploads in pool.map(fetch, game_ids) if uploads is not None}
        self.show_updates(found)

    @on_main_thread
    def show_updates(self, uploads_by_game: dict[str, list[dict]]):
        outdated = self.library.outdated(uploads_by_game)
        updates = {int(game_id) for game_id in outdated}
        changed, self.updates = updates ^ self.updates, updates
        for game_id in changed:
            for row in self._rows_of(game_id):
                row.refresh()
        if outdated:
            self.toast("Update available: " + ", ".join(self.library.games[game_id]["game"]["title"] for game_id in outdated))

    # Status and log --------------------------------------------------------------------------------------------

    @on_main_thread
    def set_status(self, text: str, busy: bool = False):
        """Text of the status bar; busy shows a spinner next to it, for work without a measurable progress."""
        self.status_label.set_text(text)
        self.status_spinner.set_visible(busy)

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
        # Without a total (e.g. 7z and rar archives are unpacked in one go) the bar cannot move: the spinner does.
        self.status_spinner.set_visible(not total)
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
        self.set_status(f"Preparing {row.game['title']}…", busy=True)
        self.set_working(row.game["id"], True)

        def work():
            try:
                uploads = self._installable_uploads(row.game["id"], row.key_id)
                if not uploads:
                    raise ItchError("this game has no downloadable Linux or Windows build")
                installed_upload = row.entry["upload_id"] if row.entry else None
                upload = self.ask_upload(row.game["title"], uploads, installed_upload) if len(uploads) > 1 else uploads[0]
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
                self.install_finished(row.game["id"])

        threading.Thread(target=work, daemon=True).start()

    def ask_upload(self, title: str, uploads: list[dict], selected_id: int | None = None) -> dict | None:
        """Ask which build to install, the one with id selected_id proposed (the installed one, for an update or a
        reinstall); blocks the calling worker thread until the user answers."""
        answered = threading.Event()
        choice = []

        def show():
            labels = []
            for u in uploads:
                platforms = " / ".join(PLATFORM_LABELS.get(p, p) for p in api.platforms(u)) or "platform not stated"
                demo = " · demo" if "demo" in u.get("traits", []) else ""
                labels.append(f"{u['filename']} · {platforms}{demo} · {human_size(u.get('size', 0))}")
            dropdown = Gtk.DropDown.new_from_strings(labels)
            dropdown.set_selected(next((i for i, u in enumerate(uploads) if u["id"] == selected_id), 0))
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
        game_id = row.game["id"]
        self.updates.discard(game_id)
        # Now in the Installed tab, and in the library too when it was installed from a collection.
        added = [game_list.add(row.game) for game_list in (self.installed_list, self.library_list)
                 if game_id not in game_list.rows]
        threading.Thread(target=self._fetch_covers, args=(added,), daemon=True).start()
        for other in self._rows_of(game_id):
            other.refresh()
        self.toast(f"{row.game['title']} installed" + ("" if entry["exe"] else ", but no executable was found"))

    @on_main_thread
    def install_finished(self, game_id: int):
        self.busy = False
        self.show_progress(False)
        self.set_status(self._count_text())
        self.set_working(game_id, False)

    def set_working(self, game_id: int, working: bool):
        """Mark a game as being installed, removed or stopped: its rows show a spinner in place of the buttons meanwhile."""
        if working:
            self.working.add(game_id)
        else:
            self.working.discard(game_id)
        for row in self._rows_of(game_id):
            row.refresh()

    def on_play(self, row: GameRow):
        entry = row.installed
        exe = Path(entry["path"]) / entry["exe"]
        if not exe.is_file():
            self.toast("Executable not found, pick another one with “Change executable”")
            return
        title = row.game["title"]
        self.log_toggle.set_active(True)
        self._log(f"▶ {title}: {exe}")
        if not self.busy:
            self.set_status(f"Starting {title}…", busy=True)

        game_id = row.game["id"]

        def work():
            try:
                process = launcher.launch(exe, entry["platform"], game_id, self.cfg, self.append_log,
                                          lambda code: self.game_exited(game_id, title, code),
                                          lambda done, total: self.on_progress("proton", done, total))
                self.game_started(game_id, process)
            except (ItchError, OSError) as exc:
                self.toast(f"Could not start {title}: {exc}")
            self.launch_started()

        threading.Thread(target=work, daemon=True).start()

    @on_main_thread
    def launch_started(self):
        if not self.busy:
            self.show_progress(False)
            self.set_status(self._count_text())

    @on_main_thread
    def game_started(self, game_id: int, process: subprocess.Popen):
        # A game that is already over (its exit was handled first) is not marked as running.
        if process.poll() is None:
            self.running[game_id] = process
            for row in self._rows_of(game_id):
                row.refresh()

    @on_main_thread
    def game_exited(self, game_id: int, title: str, code: int):
        self.running.pop(game_id, None)
        self.set_working(game_id, False)
        if not self.busy:
            self.set_status(self._count_text())
        self.toast(f"{title} exited with code {code}")

    def on_stop(self, row: GameRow):
        title = row.game["title"]
        dialog = Adw.AlertDialog(heading=f"Stop {title}?",
                                 body="The game and every process it started are closed at once, even if it does not "
                                      "respond. Progress the game has not saved is lost.")
        dialog.add_response("cancel", "Cancel")
        dialog.add_response("stop", "Stop")
        dialog.set_response_appearance("stop", Adw.ResponseAppearance.DESTRUCTIVE)

        def on_response(_dialog, response):
            process = self.running.get(row.game["id"])
            if response != "stop" or process is None:
                return
            self._log(f"■ Stopping {title}")
            if not self.busy:
                self.set_status(f"Stopping {title}…", busy=True)
            self.set_working(row.game["id"], True)
            threading.Thread(target=launcher.stop, args=(process, row.game["id"]), daemon=True).start()

        dialog.connect("response", on_response)
        dialog.present(self)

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
                for other in self._rows_of(row.game["id"]):
                    other.refresh()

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
                if not self.busy:
                    self.set_status(f"Removing {row.game['title']}…", busy=True)
                self.set_working(row.game["id"], True)
                threading.Thread(target=self._remove, args=(row,), daemon=True).start()

        dialog.connect("response", on_response)
        dialog.present(self)

    def _remove(self, row: GameRow):
        self.library.remove(row.game["id"])
        self.removed(row)

    @on_main_thread
    def removed(self, row: GameRow):
        game_id = row.game["id"]
        self.updates.discard(game_id)
        if row.itch_entry is None:
            self.installed_list.remove(game_id)
            if row.key_id is None:
                # Not bought: it was in the library only while installed.
                self.library_list.remove(game_id)
        if not self.busy:
            self.set_status(self._count_text())
        self.set_working(game_id, False)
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
