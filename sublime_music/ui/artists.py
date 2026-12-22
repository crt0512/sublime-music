import logging
import threading
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from random import randint
from time import monotonic
from typing import Any, List, Optional, Sequence, Tuple, cast

import bleach
from gi.repository import Gio, GLib, GObject, Gtk, Pango

from ..adapters import (
    AdapterManager,
    CacheMissError,
    Result,
    SongCacheStatus,
    api_objects as API,
)
from ..config import AppConfiguration
from ..ui import util
from ..ui.common import AlbumWithSongs, IconButton, LoadError, SpinnerImage


class ArtistsPanel(Gtk.Paned):
    """Defines the arist panel."""

    __gsignals__ = {
        "song-clicked": (
            GObject.SignalFlags.RUN_FIRST,
            GObject.TYPE_NONE,
            (int, object, object),
        ),
        "refresh-window": (
            GObject.SignalFlags.RUN_FIRST,
            GObject.TYPE_NONE,
            (object, bool),
        ),
    }

    def __init__(self, *args, **kwargs):
        Gtk.Paned.__init__(self, orientation=Gtk.Orientation.HORIZONTAL)

        self._last_update_context = None
        self._last_data_context = None
        self.artist_list = ArtistList()
        self.artist_list.connect(
            "refresh-window",
            lambda _, *args: self.emit("refresh-window", *args),
        )
        self.pack1(self.artist_list, False, True)
        self.set_position(200)

        self.artist_detail_panel = ArtistDetailPanel()
        self.artist_detail_panel.connect(
            "song-clicked",
            lambda _, *args: self.emit("song-clicked", *args),
        )
        self.artist_detail_panel.connect(
            "refresh-window",
            lambda _, *args: self.emit("refresh-window", *args),
        )
        self.pack2(self.artist_detail_panel, True, False)

    def update(self, app_config: AppConfiguration, force: bool = False):
        state = app_config.state
        context = (
            app_config.current_provider_id,
            id(state),
            state.selected_artist_id,
            state.artist_details_expanded,
            app_config.offline_mode,
        )
        if (
            not force
            and self.artist_list._local_controls_update
            and context == self._last_update_context
            and state.artist_filter_text == self.artist_list.filter_entry.get_text()
            and state.artist_sort == self.artist_list.sort_combo.get_active_id()
        ):
            # The controls already updated the local list. The queued state-persistence
            # round-trip must not fetch artists or reload the unchanged detail panel.
            return
        self._last_update_context = context
        current_song = state.current_song
        data_context = (
            context,
            current_song.id if current_song else None,
            state.artist_filter_text,
            state.artist_sort,
            AdapterManager.cached_data_token(),
        )
        if (
            not force
            and data_context[-1] is not None
            and data_context == self._last_data_context
            and not self.artist_list.error_container.get_children()
            and not self.artist_detail_panel.error_container.get_children()
        ):
            # Nothing shown can have changed (e.g. this is just switching to the tab):
            # reloading every album's songs made that slow. Errors are retried, though.
            return
        self._last_data_context = data_context
        self.artist_list.update(app_config=app_config, force=force)
        self.artist_detail_panel.update(app_config=app_config)


RELOAD_ALL_TOOLTIP = "Reload the artists and their albums"
# How many artists are reloaded between two updates of the progress label.
RELOAD_ALL_PROGRESS_STEP = 5

# The artist list gets this many rows per turn of the main loop, see ArtistList._fill.
ARTIST_LIST_CHUNK = 100


@dataclass
class _LoadedArtist:
    """
    An artist, with what the detail panel shows of them already read from the adapters:
    for a cached artist every one of these is a database query, so they are read where
    the artist was loaded (a worker thread) rather than while building the widgets.
    """

    artist: API.Artist
    albums: List[API.Album] = field(default_factory=list)
    similar_artists: List[API.Artist] = field(default_factory=list)
    image_url: Optional[str] = None


@dataclass
class _LoadedArtistInfo:
    """What is known about an artist (see ``AdapterManager.get_artist_info``)."""

    artist_id: Optional[str]
    biography: Optional[str] = None
    similar_artists: List[API.Artist] = field(default_factory=list)
    image_url: Optional[str] = None


def _load_artist_info(artist: API.Artist) -> _LoadedArtistInfo:
    return _LoadedArtistInfo(
        artist.id,
        artist.biography,
        list(artist.similar_artists or [])[:5],
        artist.artist_image_url,
    )


def _load_artist(artist: API.Artist) -> _LoadedArtist:
    albums = list(artist.albums or [])
    for album in albums:
        # The album widgets show these, and a cached album looks them up when they are
        # first read (after which it remembers them).
        _ = (album.cover_art, album.genre)
    return _LoadedArtist(
        artist,
        albums,
        list(artist.similar_artists or [])[:5],
        artist.artist_image_url,
    )


class _ArtistModel(GObject.GObject):
    artist_id = GObject.Property(type=str)
    name = GObject.Property(type=str)
    album_count = GObject.Property(type=int)

    def __init__(self, artist: API.Artist):
        GObject.GObject.__init__(self)
        self.artist_id = artist.id
        self.name = artist.name
        self.album_count = artist.album_count or 0


class ArtistList(Gtk.Box):
    __gsignals__ = {
        "refresh-window": (
            GObject.SignalFlags.RUN_FIRST,
            GObject.TYPE_NONE,
            (object, bool),
        ),
    }

    def __init__(self):
        Gtk.Box.__init__(self, orientation=Gtk.Orientation.VERTICAL)
        self._artists: Sequence[API.Artist] = []
        self._updating_controls = False
        self._local_controls_update = False
        self._controls_change_token = 0
        # Filling the list in chunks, see _fill.
        self._fill_source: Optional[int] = None
        self._selected_index: Optional[int] = None
        self.connect("destroy", lambda *_: self._stop_fill())

        list_actions = Gtk.ActionBar()

        # Reloads the list and every artist's albums. (There used to be a button for
        # the list alone, from when reloading everything took a request per artist.)
        self.refresh_button = IconButton("view-refresh-symbolic", RELOAD_ALL_TOOLTIP)
        self.refresh_button.connect("clicked", self._on_reload_all_clicked)
        list_actions.pack_end(self.refresh_button)
        self.reload_all_label = Gtk.Label(name="artist-list-reload-progress")
        list_actions.pack_end(self.reload_all_label)
        # Set while every artist is being reloaded; setting it cancels the reload.
        self._reload_all_cancel: Optional[threading.Event] = None
        self.connect("destroy", lambda *_: self._cancel_reload_all())

        self.add(list_actions)

        controls = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5, margin=5)
        self.filter_entry = Gtk.SearchEntry(
            placeholder_text="Filter artists", width_chars=10, max_width_chars=16
        )
        self.filter_entry.set_tooltip_text("Filter the loaded artists by name")
        controls.add(self.filter_entry)
        self.sort_combo = Gtk.ComboBoxText()
        for sort_id, label in (
            ("name_asc", "Name A–Z"),
            ("name_desc", "Name Z–A"),
            ("albums_desc", "Albums: most first"),
            ("albums_asc", "Albums: least first"),
        ):
            self.sort_combo.append(sort_id, label)
        self.sort_combo.set_active_id("name_asc")
        self.sort_combo.set_tooltip_text("Sort artists")
        self.sort_combo.get_cells()[0].set_property("ellipsize", Pango.EllipsizeMode.END)
        controls.add(self.sort_combo)
        self.pack_start(controls, False, False, 0)
        self.filter_entry.connect("changed", self._on_controls_changed)
        self.sort_combo.connect("changed", self._on_controls_changed)

        self.error_container = Gtk.Box()
        self.add(self.error_container)

        self.loading_indicator = Gtk.ListBox()
        spinner_row = Gtk.ListBoxRow(activatable=False, selectable=False)
        spinner = Gtk.Spinner(name="artist-list-spinner", active=True)
        spinner_row.add(spinner)
        self.loading_indicator.add(spinner_row)
        self.pack_start(self.loading_indicator, False, False, 0)

        list_scroll_window = Gtk.ScrolledWindow(min_content_width=140)

        def create_artist_row(model: _ArtistModel) -> Gtk.ListBoxRow:
            label_text = [f"<b>{model.name}</b>"]

            if album_count := model.album_count:
                label_text.append(
                    "{} {}".format(album_count, util.pluralize("album", album_count))
                )

            row = Gtk.ListBoxRow(
                action_name="app.go-to-artist",
                action_target=GLib.Variant("s", model.artist_id),
            )
            row.add(
                Gtk.Label(
                    label=bleach.clean("\n".join(label_text)),
                    tooltip_text=model.name,
                    use_markup=True,
                    margin=12,
                    halign=Gtk.Align.START,
                    ellipsize=Pango.EllipsizeMode.END,
                )
            )
            row.show_all()
            return row

        self.artists_store = Gio.ListStore()
        self.list = Gtk.ListBox(name="artist-list")
        self.list.bind_model(self.artists_store, create_artist_row)
        list_scroll_window.add(self.list)

        self.pack_start(list_scroll_window, True, True, 0)

    # Reload All
    # =========================================================================
    def _on_reload_all_clicked(self, *_):
        if self._reload_all_cancel is not None:
            self._cancel_reload_all()
            return

        self._reload_all_cancel = cancel = threading.Event()
        self.refresh_button.set_icon("process-stop-symbolic")
        self.refresh_button.set_tooltip_text("Stop reloading the artists")
        self.reload_all_label.set_text("Reloading ...")

        def progress(done: int, total: int) -> bool:
            if self._reload_all_cancel is cancel:
                self.reload_all_label.set_text(f"{done} / {total}")
            return False

        def finished() -> bool:
            if self._reload_all_cancel is cancel:
                self._reload_all_finished()
            return False

        def on_progress(done: int, total: int):
            # Only servers which can't list all albums go artist by artist.
            if done % RELOAD_ALL_PROGRESS_STEP == 0:  # noqa: S001
                GLib.idle_add(progress, done, total)

        def done(result: Result):
            try:
                result.result()
            except Exception:
                logging.exception("Could not reload the artists")
            GLib.idle_add(finished)

        AdapterManager.reload_artist_library(on_progress, cancel.is_set).add_done_callback(done)

    def _cancel_reload_all(self):
        if self._reload_all_cancel is not None:
            self._reload_all_cancel.set()

    def _reload_all_finished(self):
        self._reload_all_cancel = None
        self.refresh_button.set_icon("view-refresh-symbolic")
        self.refresh_button.set_tooltip_text(RELOAD_ALL_TOOLTIP)
        self.reload_all_label.set_text("")
        offline = self._app_config.offline_mode if self._app_config else False
        self.refresh_button.set_sensitive(not offline)
        # Show what was loaded: the list, and the artist that is open.
        self.emit("refresh-window", {}, False)

    _app_config = None
    _shown_artists: List[Tuple[Optional[str], str, int]] = []

    @util.async_callback(
        AdapterManager.get_artists,
        before_download=lambda self: self.loading_indicator.show_all(),
        on_failure=lambda self, e: self.loading_indicator.hide(),
    )
    def update(
        self,
        artists: Sequence[API.Artist],
        app_config: AppConfiguration | None = None,
        is_partial: bool = False,
        **kwargs,
    ):
        if app_config:
            self._app_config = app_config
            # While it reloads, the button is the one that stops it.
            reloading_all = self._reload_all_cancel is not None
            self.refresh_button.set_sensitive(not app_config.offline_mode or reloading_all)
            self._updating_controls = True
            try:
                self.filter_entry.set_text(app_config.state.artist_filter_text)
                if not self.sort_combo.set_active_id(app_config.state.artist_sort):
                    self.sort_combo.set_active_id("name_asc")
            finally:
                self._updating_controls = False

        for c in self.error_container.get_children():
            self.error_container.remove(c)
        if is_partial:
            load_error = LoadError(
                "Artist list",
                "load artists",
                has_data=len(artists) > 0,
                offline_mode=(self._app_config.offline_mode if self._app_config else False),
            )
            self.error_container.pack_start(load_error, True, True, 0)
            self.error_container.show_all()
        else:
            self.error_container.hide()

        self._artists = list(artists)
        self._apply_controls()
        self.loading_indicator.hide()

    def _apply_controls(self):
        query = self.filter_entry.get_text().casefold()
        artists = [artist for artist in self._artists if query in artist.name.casefold()]
        sort = self.sort_combo.get_active_id()

        def name_key(artist: API.Artist) -> Tuple[str, str, str]:
            return (artist.name.casefold(), artist.name, artist.id or "")

        if sort in ("albums_desc", "albums_asc"):
            direction = -1 if sort == "albums_desc" else 1
            artists.sort(key=lambda a: (direction * (a.album_count or 0), *name_key(a)))
        else:
            artists.sort(key=name_key, reverse=sort == "name_desc")

        # Creating (and comparing) a GObject per artist is slow for big libraries, so only
        # do it when what's shown actually changed.
        shown = [(a.id, a.name, a.album_count or 0) for a in artists]
        if shown != self._shown_artists or (
            self._fill_source is None and len(self.artists_store) != len(shown)
        ):
            self._shown_artists = shown
            self._fill(artists)

        selected_id = self._app_config.state.selected_artist_id if self._app_config else None
        self._selected_index = next(
            (
                i
                for i, artist in enumerate(artists)
                if selected_id is not None and artist.id == selected_id
            ),
            None,
        )
        # Filtering only changes the highlight, never navigation or artist details.
        self.list.unselect_all()
        self._select_row()

    def _select_row(self):
        index = self._selected_index
        # Its row may not be there yet, see _fill, which calls this again.
        if index is not None and index < len(self.artists_store):
            self.list.select_row(self.list.get_row_at_index(index))

    def _fill(self, artists: List[API.Artist]):
        """
        Shows ``artists``. Every row is a widget, and making thousands of them takes long
        enough to notice: the first rows (more than fit on a screen) are there when this
        returns, the rest follow in chunks from the main loop.
        """
        self._stop_fill()
        models = [_ArtistModel(a) for a in artists[:ARTIST_LIST_CHUNK]]
        self.artists_store.splice(0, len(self.artists_store), models)
        if len(artists) <= ARTIST_LIST_CHUNK:
            return

        position = ARTIST_LIST_CHUNK

        def add_chunk() -> bool:
            nonlocal position
            chunk = artists[position : position + ARTIST_LIST_CHUNK]
            self.artists_store.splice(position, 0, [_ArtistModel(a) for a in chunk])
            position += ARTIST_LIST_CHUNK
            if self.list.get_selected_row() is None:
                self._select_row()
            if position < len(artists):
                return True
            self._fill_source = None
            return False

        self._fill_source = GLib.idle_add(add_chunk)

    def _stop_fill(self):
        if self._fill_source is not None:
            GLib.source_remove(self._fill_source)
            self._fill_source = None

    def _on_controls_changed(self, _):
        if self._updating_controls:
            return
        self._apply_controls()
        self._controls_change_token += 1
        token = self._controls_change_token
        self._local_controls_update = True
        try:
            self.emit(
                "refresh-window",
                {
                    "artist_filter_text": self.filter_entry.get_text(),
                    "artist_sort": self.sort_combo.get_active_id(),
                },
                False,
            )
        finally:
            # App.update_window queues its work with idle_add. Clear the marker after
            # that work, and only for the latest change in a burst of typing.
            GLib.idle_add(self._finish_local_controls_update, token)

    def _finish_local_controls_update(self, token: int) -> bool:
        if token == self._controls_change_token:
            self._local_controls_update = False
        return False


class ArtistDetailPanel(Gtk.Box):
    """Defines the artists list."""

    __gsignals__ = {
        "song-clicked": (
            GObject.SignalFlags.RUN_FIRST,
            GObject.TYPE_NONE,
            (int, object, object),
        ),
        "refresh-window": (
            GObject.SignalFlags.RUN_FIRST,
            GObject.TYPE_NONE,
            (object, bool),
        ),
    }

    update_order_token = 0
    # The artist info that is shown, and the (picture, update) the artwork was set for.
    _info: Optional[_LoadedArtistInfo] = None
    _artwork_shown: Tuple[Optional[str], Any] = (None, None)
    artist_details_expanded = False

    def __init__(self, *args, **kwargs):
        super().__init__(
            *args,
            name="artist-detail-panel",
            orientation=Gtk.Orientation.VERTICAL,
            **kwargs,
        )
        self.albums: Sequence[API.Album] = []
        self.artist_id = None

        # Artist info panel
        self.big_info_panel = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, name="artist-info-panel"
        )

        self.artist_artwork = SpinnerImage(
            loading=False,
            image_name="artist-album-artwork",
            spinner_name="artist-artwork-spinner",
            image_size=300,
        )
        self.big_info_panel.add(self.artist_artwork)

        # Action buttons, name, comment, number of songs, etc.
        artist_details_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        artist_details_box.pack_start(Gtk.Box(), True, False, 0)

        self.artist_indicator = self.make_label(name="artist-indicator")
        artist_details_box.add(self.artist_indicator)

        self.artist_name = self.make_label(name="artist-name", ellipsize=Pango.EllipsizeMode.END)
        artist_details_box.add(self.artist_name)

        self.artist_bio = self.make_label(name="artist-bio", justify=Gtk.Justification.LEFT)
        self.artist_bio.set_line_wrap(True)
        self.artist_bio.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.artist_bio.set_max_width_chars(45)
        artist_details_box.add(self.artist_bio)

        self.similar_artists_scrolledwindow = Gtk.ScrolledWindow()
        similar_artists_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)

        self.similar_artists_label = self.make_label(name="similar-artists")
        similar_artists_box.add(self.similar_artists_label)

        self.similar_artists_button_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        similar_artists_box.add(self.similar_artists_button_box)
        self.similar_artists_scrolledwindow.add(similar_artists_box)

        artist_details_box.add(self.similar_artists_scrolledwindow)

        self.artist_stats = self.make_label(name="artist-stats", ellipsize=Pango.EllipsizeMode.END)
        artist_details_box.add(self.artist_stats)

        self.play_shuffle_buttons = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            name="playlist-play-shuffle-buttons",
        )

        self.play_button = IconButton(
            "media-playback-start-symbolic", label="Play All", relief=True
        )
        self.play_button.connect("clicked", self.on_play_all_clicked)
        self.play_shuffle_buttons.pack_start(self.play_button, False, False, 0)

        self.shuffle_button = IconButton(
            "media-playlist-shuffle-symbolic", label="Shuffle All", relief=True
        )
        self.shuffle_button.connect("clicked", self.on_shuffle_all_button)
        self.play_shuffle_buttons.pack_start(self.shuffle_button, False, False, 2)
        artist_details_box.add(self.play_shuffle_buttons)

        self.big_info_panel.pack_start(artist_details_box, True, True, 0)

        # Action buttons
        action_buttons_container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.artist_action_buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)

        self.download_all_button = IconButton(
            "folder-download-symbolic", "Download all songs by this artist"
        )
        self.download_all_button.connect("clicked", self.on_download_all_click)
        self.artist_action_buttons.add(self.download_all_button)

        self.refresh_button = IconButton("view-refresh-symbolic", "Refresh artist info")
        self.refresh_button.connect("clicked", self.on_view_refresh_click)
        self.artist_action_buttons.add(self.refresh_button)

        action_buttons_container.pack_start(self.artist_action_buttons, False, False, 10)

        action_buttons_container.pack_start(Gtk.Box(), True, True, 0)

        expand_button_container = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        self.expand_collapse_button = IconButton("pan-up-symbolic", "Expand playlist details")
        self.expand_collapse_button.connect("clicked", self.on_expand_collapse_click)
        expand_button_container.pack_end(self.expand_collapse_button, False, False, 0)
        action_buttons_container.add(expand_button_container)

        # Keep actions below the metadata rather than requiring a third column.
        artist_details_box.add(action_buttons_container)

        self.pack_start(self.big_info_panel, False, True, 0)

        self.error_container = Gtk.Box()
        self.add(self.error_container)

        self.album_list_scrolledwindow = Gtk.ScrolledWindow()
        self.albums_list = AlbumsListWithSongs()
        self.albums_list.connect(
            "song-clicked",
            lambda _, *args: self.emit("song-clicked", *args),
        )
        self.album_list_scrolledwindow.add(self.albums_list)
        self.pack_start(self.album_list_scrolledwindow, True, True, 0)

    def update(self, app_config: AppConfiguration):
        self.artist_id = app_config.state.selected_artist_id
        self.offline_mode = app_config.offline_mode
        if app_config.state.selected_artist_id is None:
            self.big_info_panel.hide()
            self.album_list_scrolledwindow.hide()
            self.play_shuffle_buttons.hide()
        else:
            self.update_order_token += 1
            self.album_list_scrolledwindow.show()
            self.update_artist_view(
                app_config.state.selected_artist_id,
                app_config=app_config,
                order_token=self.update_order_token,
                in_background=True,
            )
            self.refresh_button.set_sensitive(not self.offline_mode)
            self.download_all_button.set_sensitive(not self.offline_mode)

    @util.async_callback(
        AdapterManager.get_artist,
        before_download=lambda self: self.set_all_loading(True),
        on_failure=lambda self, e: self.set_all_loading(False),
        prepare=_load_artist,
    )
    def update_artist_view(
        self,
        loaded: _LoadedArtist,
        app_config: AppConfiguration,
        force: bool = False,
        order_token: int | None = None,
        is_partial: bool = False,
    ):
        if order_token != self.update_order_token:
            return
        artist = loaded.artist
        if self._info and self._info.artist_id == artist.id:
            # The info which was loaded for this artist. The artist as the server
            # sends them has none, and must not blank it on every update.
            info = self._info
        else:
            # What the artist came with: for a cached artist, the info of last time.
            info = self._info = _LoadedArtistInfo(
                artist.id, artist.biography, loaded.similar_artists, loaded.image_url
            )

        self.big_info_panel.show_all()

        if app_config:
            self.artist_details_expanded = app_config.state.artist_details_expanded

        up_down = "up" if self.artist_details_expanded else "down"
        self.expand_collapse_button.set_icon(f"pan-{up_down}-symbolic")
        self.expand_collapse_button.set_tooltip_text(
            "Collapse" if self.artist_details_expanded else "Expand"
        )

        self.artist_name.set_markup(bleach.clean(f"<b>{artist.name}</b>"))
        self.artist_name.set_tooltip_text(artist.name)

        if self.artist_details_expanded:
            self.artist_artwork.get_style_context().remove_class("collapsed")
            self.artist_name.get_style_context().remove_class("collapsed")
            self.artist_indicator.set_text("ARTIST")
            self.artist_stats.set_markup(self.format_stats(artist, loaded.albums))

            self._show_artist_info(info)
        else:
            self.artist_artwork.get_style_context().add_class("collapsed")
            self.artist_name.get_style_context().add_class("collapsed")
            self.artist_indicator.hide()
            self.artist_stats.hide()
            self.artist_bio.hide()
            self.similar_artists_scrolledwindow.hide()

        self.play_shuffle_buttons.show_all()

        self._show_artist_artwork(info.image_url or loaded.image_url, force, order_token)

        for c in self.error_container.get_children():
            self.error_container.remove(c)
        if is_partial:
            has_data = len(loaded.albums) > 0
            load_error = LoadError(
                "Artist data",
                "load artist details",
                has_data=has_data,
                offline_mode=self.offline_mode,
            )
            self.error_container.pack_start(load_error, True, True, 0)
            self.error_container.show_all()
            if not has_data:
                self.album_list_scrolledwindow.hide()
        else:
            self.error_container.hide()
            self.album_list_scrolledwindow.show()

        self.albums = loaded.albums

        # (Dis|En)able the "Play All" and "Shuffle All" buttons. If in offline mode, it
        # depends on whether or not there are any cached songs.
        if self.offline_mode:
            has_cached_song = self._any_song_downloaded()
            self.play_button.set_sensitive(has_cached_song)
            self.shuffle_button.set_sensitive(has_cached_song)
        else:
            self.play_button.set_sensitive(not self.offline_mode)
            self.shuffle_button.set_sensitive(not self.offline_mode)

        self.albums_list.update(loaded.albums, app_config, force=force)

        # Only now, and on its own: the server takes up to seconds for the info (it
        # asks Last.fm), which the albums used to have to wait for.
        if artist.id and AdapterManager.can_get_artist_info():
            self.update_artist_info(
                artist.id, force=force, order_token=order_token, in_background=True
            )

    def _show_artist_info(self, info: _LoadedArtistInfo):
        if info.biography:
            self.artist_bio.set_markup(bleach.clean(info.biography))
            self.artist_bio.show()
        else:
            self.artist_bio.hide()

        if len(info.similar_artists) > 0:
            self.similar_artists_label.set_markup("<b>Similar Artists:</b> ")
            for c in self.similar_artists_button_box.get_children():
                self.similar_artists_button_box.remove(c)

            for similar_artist in info.similar_artists:
                self.similar_artists_button_box.add(
                    Gtk.LinkButton(
                        label=similar_artist.name,
                        name="similar-artist-button",
                        action_name="app.go-to-artist",
                        action_target=GLib.Variant("s", similar_artist.id),
                    )
                )
            self.similar_artists_scrolledwindow.show_all()
        else:
            self.similar_artists_scrolledwindow.hide()

    def _show_artist_artwork(self, image_url: Optional[str], force: bool, order_token: Any):
        if (image_url, order_token) == self._artwork_shown and not force:
            return
        self._artwork_shown = (image_url, order_token)
        self.update_artist_artwork(image_url, force=force, order_token=order_token)

    @util.async_callback(AdapterManager.get_artist_info, prepare=_load_artist_info)
    def update_artist_info(
        self,
        info: _LoadedArtistInfo,
        app_config: AppConfiguration,
        force: bool = False,
        order_token: int | None = None,
        is_partial: bool = False,
    ):
        if order_token != self.update_order_token or info.artist_id != self.artist_id:
            return
        shown = self._info
        self._info = info
        if self.artist_details_expanded:
            self._show_artist_info(info)
        if info.image_url and (shown is None or info.image_url != shown.image_url):
            self._show_artist_artwork(info.image_url, False, order_token)

    def _any_song_downloaded(self) -> bool:
        album_ids = [album.id for album in self.albums if album.id]
        if (downloaded := AdapterManager.any_album_song_downloaded(album_ids)) is not None:
            return downloaded

        playable_statuses = (SongCacheStatus.CACHED, SongCacheStatus.PERMANENTLY_CACHED)
        for album_id in album_ids:
            try:
                songs = AdapterManager.get_album(album_id).result().songs or []
            except CacheMissError as e:
                songs = cast(API.Album, e.partial_data).songs or [] if e.partial_data else []
            statuses = AdapterManager.get_cached_statuses([s.id for s in songs])
            if any(s in playable_statuses for s in statuses):
                return True
        return False

    @util.async_callback(
        partial(AdapterManager.get_cover_art_uri, scheme="file"),
        before_download=lambda self: self.artist_artwork.set_loading(True),
        on_failure=lambda self, e: self.artist_artwork.set_loading(False),
    )
    def update_artist_artwork(
        self,
        cover_art_filename: str,
        app_config: AppConfiguration,
        force: bool = False,
        order_token: int | None = None,
        is_partial: bool = False,
    ):
        if order_token != self.update_order_token:
            return
        self.artist_artwork.set_from_file(cover_art_filename)
        self.artist_artwork.set_loading(False)

        if self.artist_details_expanded:
            self.artist_artwork.set_image_size(300)
        else:
            self.artist_artwork.set_image_size(70)

    # Event Handlers
    # =========================================================================
    def on_view_refresh_click(self, *args):
        self.update_artist_view(
            self.artist_id,
            force=True,
            order_token=self.update_order_token,
            in_background=True,
        )

    def on_download_all_click(self, _):
        AdapterManager.batch_download_songs(
            self.get_artist_song_ids(),
            before_download=lambda _: GLib.idle_add(
                lambda: self.update_artist_view(
                    self.artist_id,
                    order_token=self.update_order_token,
                    in_background=True,
                )
            ),
            on_song_download_complete=lambda _: GLib.idle_add(
                lambda: self.update_artist_view(
                    self.artist_id,
                    order_token=self.update_order_token,
                    in_background=True,
                )
            ),
        )

    def on_play_all_clicked(self, _):
        songs = self.get_artist_song_ids()
        self.emit(
            "song-clicked",
            0,
            songs,
            {"force_shuffle_state": False},
        )

    def on_shuffle_all_button(self, _):
        songs = self.get_artist_song_ids()
        self.emit(
            "song-clicked",
            randint(0, len(songs) - 1),
            songs,
            {"force_shuffle_state": True},
        )

    def on_expand_collapse_click(self, _):
        self.emit(
            "refresh-window",
            {"artist_details_expanded": not self.artist_details_expanded},
            False,
        )

    # Helper Methods
    # =========================================================================
    def set_all_loading(self, loading_state: bool):
        if loading_state:
            self.albums_list.spinner.start()
            self.albums_list.spinner.show()
            self.artist_artwork.set_loading(True)
        else:
            self.albums_list.spinner.hide()
            self.artist_artwork.set_loading(False)

    def make_label(self, text: str | None = None, name: str | None = None, **params) -> Gtk.Label:
        return Gtk.Label(label=text, name=name, halign=Gtk.Align.START, xalign=0, **params)

    def format_stats(self, artist: API.Artist, albums: Sequence[API.Album]) -> str:
        album_count = artist.album_count or len(albums)
        song_count, duration = 0, timedelta(0)
        for album in albums:
            song_count += album.song_count or 0
            duration += album.duration or timedelta(0)

        return util.dot_join(
            "{} {}".format(album_count, util.pluralize("album", album_count)),
            "{} {}".format(song_count, util.pluralize("song", song_count)),
            util.format_sequence_duration(duration),
        )

    def get_artist_song_ids(self) -> List[str]:
        assert self.artist_id
        try:
            artist = AdapterManager.get_artist(self.artist_id).result()
        except CacheMissError as c:
            artist = cast(API.Artist, c.partial_data)

        if not artist:
            return []

        songs = []
        for album in artist.albums or []:
            assert album.id
            try:
                album_with_songs = AdapterManager.get_album(album.id).result()
            except CacheMissError as c:
                album_with_songs = cast(API.Album, c.partial_data)
            if not album_with_songs:
                continue
            for song in album_with_songs.songs or []:
                songs.append(song.id)

        return songs


class AlbumsListWithSongs(Gtk.Overlay):
    __gsignals__ = {
        "song-clicked": (
            GObject.SignalFlags.RUN_FIRST,
            GObject.TYPE_NONE,
            (int, object, object),
        ),
    }

    def __init__(self):
        Gtk.Overlay.__init__(self)
        self.box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.add(self.box)

        self.spinner = Gtk.Spinner(
            name="albumslist-with-songs-spinner",
            active=False,
            halign=Gtk.Align.CENTER,
            valign=Gtk.Align.CENTER,
        )
        self.add_overlay(self.spinner)

        self.albums = []
        self._app_config: Optional[AppConfiguration] = None
        # The idle source which builds the album widgets, see update.
        self._build_source: Optional[int] = None
        self.connect("destroy", lambda *_: self._stop_build())

    def update(
        self,
        albums: Optional[Sequence[API.Album]],
        app_config: AppConfiguration,
        force: bool = False,
    ):
        if albums is None:
            self._stop_build()
            self._remove_all()
            self.albums = []
            self.spinner.hide()
            return

        new_albums = sorted(albums, key=lambda a: (a.year or float("inf"), a.name))

        if self.albums == new_albums:
            # Just go through all of the children and update them. Each one reads its
            # songs on a worker thread and updates when they arrive, so this returns
            # at once however many albums there are. (Albums which are still to be
            # built get the newest state when they are.)
            self._app_config = app_config or self._app_config
            for c in self.box.get_children():
                c.update(app_config=app_config, force=force)

            self.spinner.hide()
            return

        self.albums = new_albums
        # Refreshes come without the app config: keep the last one, or the albums
        # built now would assume offline mode and grey out their songs.
        self._app_config = app_config or self._app_config
        self._stop_build()
        self._remove_all()
        self.spinner.hide()

        # An album is a cover, a row of buttons and a song list: building a few
        # hundred of them at once froze the window for seconds. Build them in slices
        # instead, between which the main loop draws and reacts to input.
        pending = list(new_albums)

        def build_some() -> bool:
            deadline = monotonic() + util.MAIN_LOOP_SLICE_SECONDS
            while pending:
                self._add_album(pending.pop(0))
                if monotonic() >= deadline:
                    break
            if pending:
                return True
            self._build_source = None
            return False

        # The first slice now, so that the albums at the top are there at once.
        if build_some():
            self._build_source = GLib.idle_add(build_some)

    def _add_album(self, album: API.Album):
        app_config = self._app_config
        current_song = app_config.state.current_song if app_config else None
        album_with_songs = AlbumWithSongs(
            album,
            show_artist_name=False,
            # Given here, so that the songs are loaded once, not again by an update.
            offline_mode=app_config.offline_mode if app_config else None,
            current_song_id=current_song.id if current_song else None,
            load_in_background=True,
        )
        album_with_songs.connect(
            "song-clicked",
            lambda _, *args: self.emit("song-clicked", *args),
        )
        album_with_songs.connect("song-selected", self.on_song_selected)
        album_with_songs.show_all()
        self.box.add(album_with_songs)

    def _remove_all(self):
        for c in self.box.get_children():
            # Destroyed, not just removed: song lists which are still being loaded
            # for these albums are then dropped when they arrive.
            c.destroy()

    def _stop_build(self):
        if self._build_source is not None:
            GLib.source_remove(self._build_source)
            self._build_source = None

    def on_song_selected(self, album_component: AlbumWithSongs):
        for child in self.box.get_children():
            if album_component != child:
                child.deselect_all()
