from dataclasses import dataclass
from random import randint
from typing import Any, Dict, List, Optional, cast

from gi.repository import Gdk, GLib, GObject, Gtk, Pango

from sublime_music.adapters import AdapterManager, Result, api_objects as API
from sublime_music.config import AppConfiguration
from sublime_music.ui import util

from .icon_button import IconButton
from .load_error import LoadError
from .song_list_column import SongListColumn
from .spinner_image import SpinnerImage

STARRED_ICON = {True: "starred-symbolic", False: "non-starred-symbolic"}


@dataclass
class _LoadedAlbum:
    """What the song list shows of an album, read from the adapters in one go."""

    starred: bool
    songs: List[API.Song]
    status_icons: List[str]


def _load_album(album: API.Album) -> _LoadedAlbum:
    # A cached album's songs, and their download statuses, are database queries: this
    # runs where the album was loaded, which may be a worker thread (see
    # AlbumWithSongs.load_in_background).
    songs = list(album.songs or [])
    return _LoadedAlbum(
        starred=album.starred is not None,
        songs=songs,
        status_icons=util.get_cached_status_icons([song.id for song in songs]),
    )


class AlbumWithSongs(Gtk.Box):
    __gsignals__ = {
        "song-selected": (GObject.SignalFlags.RUN_FIRST, GObject.TYPE_NONE, ()),
        # The album was starred (True) or unstarred (False).
        "album-starred": (GObject.SignalFlags.RUN_FIRST, GObject.TYPE_NONE, (bool,)),
        "song-clicked": (
            GObject.SignalFlags.RUN_FIRST,
            GObject.TYPE_NONE,
            (int, object, object),
        ),
    }

    offline_mode = True

    def __init__(
        self,
        album: API.Album,
        cover_art_size: int = 200,
        show_artist_name: bool = True,
        offline_mode: Optional[bool] = None,
        current_song_id: Optional[str] = None,
        load_in_background: bool = False,
    ):
        """
        :param load_in_background: read the songs on a worker thread, and decode the
            cover art on one. The song list then fills in a moment after the widget is
            created. For views that show many albums at once, where doing all of that
            on the GTK thread would freeze the interface.
        :param offline_mode: whether the app is in offline mode. Without it the first
            song list is rendered as if offline (uncached songs unplayable) until
            ``update`` is called with the app config.
        :param current_song_id: the song in the player, whose title is shown in bold;
            ``update`` keeps it current afterwards.
        """
        Gtk.Box.__init__(self, orientation=Gtk.Orientation.HORIZONTAL)
        self.album = album
        if offline_mode is not None:
            self.offline_mode = offline_mode
        self.current_song_id = current_song_id
        self.load_in_background = load_in_background
        # Only the most recent load of the songs may fill the list: loads in the
        # background can finish out of order, or after the widget is gone.
        self._songs_load_token = 0
        self._destroyed = False
        self.connect("destroy", self._on_destroy)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.artwork = SpinnerImage(
            loading=False,
            image_name="artist-album-list-artwork",
            spinner_name="artist-artwork-spinner",
            image_size=cover_art_size,
        )
        # Account for 10px margin on all sides with "+ 20".
        self.artwork.set_size_request(cover_art_size + 20, cover_art_size + 20)
        box.pack_start(self.artwork, False, False, 0)
        box.pack_start(Gtk.Box(), True, True, 0)
        self.pack_start(box, False, False, 0)

        def cover_art_future_done(f: Result):
            if self._destroyed:
                return
            if self.load_in_background:
                self.artwork.set_from_file_async(f.result())
            else:
                self.artwork.set_from_file(f.result())
            self.artwork.set_loading(False)

        cover_art_filename_future = AdapterManager.get_cover_art_uri(
            album.cover_art,
            "file",
            # Called on the download thread, where GTK must not be touched.
            before_download=lambda: GLib.idle_add(self._show_artwork_loading),
        )
        cover_art_filename_future.add_done_callback(
            lambda f: GLib.idle_add(cover_art_future_done, f)
        )

        album_details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        album_title_and_buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)

        # TODO (#43): deal with super long-ass titles
        album_title_and_buttons.add(
            Gtk.Label(
                label=album.name,
                name="artist-album-list-album-name",
                halign=Gtk.Align.START,
                ellipsize=Pango.EllipsizeMode.END,
            )
        )

        self.play_btn = IconButton(
            "media-playback-start-symbolic",
            "Play all songs in this album",
            sensitive=False,
        )
        self.play_btn.connect("clicked", self.play_btn_clicked)
        album_title_and_buttons.pack_start(self.play_btn, False, False, 5)

        self.shuffle_btn = IconButton(
            "media-playlist-shuffle-symbolic",
            "Shuffle all songs in this album",
            sensitive=False,
        )
        self.shuffle_btn.connect("clicked", self.shuffle_btn_clicked)
        album_title_and_buttons.pack_start(self.shuffle_btn, False, False, 5)

        self.play_next_btn = IconButton(
            "queue-front-symbolic",
            "Play all of the songs in this album next",
            sensitive=False,
        )
        album_title_and_buttons.pack_start(self.play_next_btn, False, False, 5)

        self.add_to_queue_btn = IconButton(
            "queue-back-symbolic",
            "Add all the songs in this album to the end of the play queue",
            sensitive=False,
        )
        album_title_and_buttons.pack_start(self.add_to_queue_btn, False, False, 5)

        self.album_starred = album.starred is not None
        # Hidden until we know the server supports it; no_show_all keeps show_all() off.
        self.star_album_btn = IconButton(None, no_show_all=True)
        self.star_album_btn.get_child().show_all()
        self.star_album_btn.connect("clicked", self.on_star_album_clicked)
        self._show_album_starred()
        album_title_and_buttons.pack_start(self.star_album_btn, False, False, 5)

        self.download_all_btn = IconButton(
            "folder-download-symbolic",
            "Download all songs in this album",
            sensitive=False,
        )
        self.download_all_btn.connect("clicked", self.on_download_all_click)
        album_title_and_buttons.pack_end(self.download_all_btn, False, False, 5)

        album_details.add(album_title_and_buttons)

        stats: List[Any] = [
            album.artist.name if show_artist_name and album.artist else None,
            album.year,
            album.genre.name if album.genre else None,
            util.format_sequence_duration(album.duration) if album.duration else None,
        ]

        album_details.add(
            Gtk.Label(
                label=util.dot_join(*stats),
                halign=Gtk.Align.START,
                margin_left=10,
            )
        )

        self.loading_indicator_container = Gtk.Box()
        album_details.add(self.loading_indicator_container)

        self.error_container = Gtk.Box()
        album_details.add(self.error_container)

        # Star changes that the server hasn't confirmed yet, so that a refresh of the
        # song list in the meantime doesn't flip the stars back.
        self._pending_song_stars: Dict[str, bool] = {}
        self._pending_album_star: Optional[bool] = None

        # clickable, cache status, title, duration, star icon, title weight, rating,
        # song ID
        self.album_song_store = Gtk.ListStore(bool, str, str, str, str, int, str, str)

        self.album_songs = Gtk.TreeView(
            model=self.album_song_store,
            name="album-songs-list",
            headers_visible=False,
            margin_top=15,
            margin_left=10,
            margin_right=10,
            margin_bottom=10,
        )
        selection = self.album_songs.get_selection()
        selection.set_mode(Gtk.SelectionMode.MULTIPLE)
        selection.set_select_function(lambda _, model, path, current: model[path[0]][0])

        star_renderer = Gtk.CellRendererPixbuf()
        star_renderer.set_fixed_size(30, 35)
        self.star_column = Gtk.TreeViewColumn("", star_renderer, icon_name=4)
        self.star_column.set_visible(False)
        self.album_songs.append_column(self.star_column)

        self.album_songs.append_column(SongListColumn("TITLE", 2, weight_idx=5))
        self.rating_column = SongListColumn("RATING", 6, align=0.5, width=90)
        self.rating_column.set_visible(False)
        self.album_songs.append_column(self.rating_column)
        self.album_songs.append_column(SongListColumn("DURATION", 3, align=1, width=40))

        # Song status column.
        renderer = Gtk.CellRendererPixbuf()
        renderer.set_fixed_size(30, 35)
        column = Gtk.TreeViewColumn("", renderer, icon_name=1)
        column.set_resizable(True)
        self.album_songs.append_column(column)

        self.album_songs.connect("row-activated", self.on_song_activated)
        self.album_songs.connect("button-press-event", self.on_song_button_press)
        self.album_songs.get_selection().connect("changed", self.on_song_selection_change)
        album_details.add(self.album_songs)

        self.pack_end(album_details, True, True, 0)

        self._load_songs()

    def _on_destroy(self, *_: Any):
        self._destroyed = True

    def _show_artwork_loading(self) -> bool:
        if not self._destroyed and self.artwork.filename is None:
            self.artwork.set_loading(True)
        return False

    def _load_songs(self, app_config: AppConfiguration | None = None, force: bool = False):
        """(Re)loads the album's songs and shows them, see ``update_album_songs``."""
        self._songs_load_token += 1
        self.update_album_songs(
            self.album.id,
            app_config=app_config,
            force=force,
            order_token=self._songs_load_token,
            in_background=self.load_in_background,
        )

    # Event Handlers
    # =========================================================================
    def on_song_selection_change(self, event: Any):
        if not self.album_songs.has_focus():
            self.emit("song-selected")

    def on_song_activated(self, treeview: Any, idx: Gtk.TreePath, column: Any):
        if not self.album_song_store[idx[0]][0]:
            return
        # The song ID is in the last column of the model.
        self.emit(
            "song-clicked",
            idx.get_indices()[0],
            [m[-1] for m in self.album_song_store],
            {},
        )

    def on_song_button_press(self, tree: Any, event: Gdk.EventButton) -> bool:
        viewport = tree.get_ancestor(Gtk.Viewport)
        if viewport and not tree.is_focus():
            # GTK 3's viewport scrolls to whatever takes focus, so the first click into
            # the list would jump the page to the top of the list. Take focus here and
            # keep the scroll position; the default handler then won't move focus again.
            vadjustment = viewport.props.vadjustment
            scroll_position = vadjustment.get_value()
            tree.grab_focus()
            vadjustment.set_value(scroll_position)

        if event.button == 1 and self.star_column.get_visible():
            clicked = tree.get_path_at_pos(event.x, event.y)
            if clicked and clicked[1] is self.star_column:
                # Don't select or play the row (a double click is two presses too).
                if event.type == Gdk.EventType.BUTTON_PRESS:
                    self.toggle_song_starred(clicked[0].get_indices()[0])
                return True

        if event.button == 3:  # Right click
            clicked_path = tree.get_path_at_pos(event.x, event.y)
            if not clicked_path:
                return False

            store, paths = tree.get_selection().get_selected_rows()
            allow_deselect = False

            def on_download_state_change(song_id: str):
                GLib.idle_add(lambda: self._load_songs())

            # Use the new selection instead of the old one for calculating what
            # to do the right click on.
            if clicked_path[0] not in paths:
                paths = [clicked_path[0]]
                allow_deselect = True

            song_ids = [self.album_song_store[p][-1] for p in paths]

            # Used to adjust for the header row.
            bin_coords = tree.convert_tree_to_bin_window_coords(event.x, event.y)
            widget_coords = tree.convert_tree_to_widget_coords(event.x, event.y)

            util.show_song_popover(
                song_ids,
                event.x,
                event.y + abs(bin_coords.by - widget_coords.wy),
                tree,
                self.offline_mode,
                on_download_state_change=on_download_state_change,
            )

            # If the click was on a selected row, don't deselect anything.
            if not allow_deselect:
                return True

        return False

    def toggle_song_starred(self, index: int):
        if self.offline_mode:
            return
        song_id = self.album_song_store[index][-1]
        starred = self.album_song_store[index][4] != STARRED_ICON[True]
        self._pending_song_stars[song_id] = starred
        self._set_song_star_icon(song_id, starred)

        def on_done(result: Result):
            failed = result.exception() is not None
            GLib.idle_add(self._song_star_done, song_id, starred, failed)

        AdapterManager.set_song_starred(song_id, starred).add_done_callback(on_done)

    def _song_star_done(self, song_id: str, starred: bool, failed: bool):
        # Only if no newer click on this song is still waiting for the server.
        if self._pending_song_stars.get(song_id) == starred:
            del self._pending_song_stars[song_id]
            if failed:
                self._set_song_star_icon(song_id, not starred)

    def _set_song_star_icon(self, song_id: str, starred: bool):
        for row in self.album_song_store:
            if row[-1] == song_id:
                row[4] = STARRED_ICON[starred]

    def on_star_album_clicked(self, btn: Any):
        starred = not self.album_starred
        self._pending_album_star = starred
        self._set_album_starred(starred)

        def on_done(result: Result):
            failed = result.exception() is not None
            GLib.idle_add(self._album_star_done, starred, failed)

        AdapterManager.set_album_starred(self.album.id, starred).add_done_callback(on_done)

    def _album_star_done(self, starred: bool, failed: bool):
        if self._pending_album_star == starred:
            self._pending_album_star = None
            if failed:
                self._set_album_starred(not starred)

    def _set_album_starred(self, starred: bool):
        changed = starred != self.album_starred
        self.album_starred = starred
        self._show_album_starred()
        if changed:
            self.emit("album-starred", starred)

    def _show_album_starred(self):
        self.star_album_btn.set_icon(STARRED_ICON[self.album_starred])
        self.star_album_btn.set_tooltip_text(
            "Unstar this album" if self.album_starred else "Star this album"
        )

    def on_download_all_click(self, btn: Any):
        AdapterManager.batch_download_songs(
            [x[-1] for x in self.album_song_store],
            before_download=lambda _: GLib.idle_add(self.update),
            on_song_download_complete=lambda _: GLib.idle_add(self.update),
        )

    def play_btn_clicked(self, btn: Any):
        song_ids = [x[-1] for x in self.album_song_store]
        self.emit(
            "song-clicked",
            0,
            song_ids,
            {"force_shuffle_state": False},
        )

    def shuffle_btn_clicked(self, btn: Any):
        song_ids = [x[-1] for x in self.album_song_store]
        self.emit(
            "song-clicked",
            randint(0, len(self.album_song_store) - 1),
            song_ids,
            {"force_shuffle_state": True},
        )

    # Helper Methods
    # =========================================================================
    def deselect_all(self):
        self.album_songs.get_selection().unselect_all()

    def update(self, app_config: AppConfiguration | None = None, force: bool = False):
        if app_config:
            # Deselect everything and reset the error container if switching between
            # online and offline.
            if self.offline_mode != app_config.offline_mode:
                self.album_songs.get_selection().unselect_all()
                for c in self.error_container.get_children():
                    self.error_container.remove(c)

            self.offline_mode = app_config.offline_mode
            current_song = app_config.state.current_song
            self.current_song_id = current_song.id if current_song else None

        self._load_songs(app_config=app_config, force=force)

    def set_loading(self, loading: bool):
        if loading:
            if len(self.loading_indicator_container.get_children()) == 0:
                self.loading_indicator_container.pack_start(Gtk.Box(), True, True, 0)
                spinner = Gtk.Spinner(name="album-list-song-list-spinner")
                spinner.start()
                self.loading_indicator_container.add(spinner)
                self.loading_indicator_container.pack_start(Gtk.Box(), True, True, 0)

            self.loading_indicator_container.show_all()
        else:
            self.loading_indicator_container.hide()

    @util.async_callback(
        AdapterManager.get_album,
        before_download=lambda self: self.set_loading(True),
        on_failure=lambda self, e: self.set_loading(False),
        prepare=_load_album,
    )
    def update_album_songs(
        self,
        album: _LoadedAlbum,
        app_config: AppConfiguration,
        force: bool = False,
        order_token: int | None = None,
        is_partial: bool = False,
    ):
        if self._destroyed or order_token != self._songs_load_token:
            return

        songs = album.songs
        if is_partial:
            if len(self.error_container.get_children()) == 0:
                load_error = LoadError(
                    "Song list",
                    "retrieve songs",
                    has_data=len(songs) > 0,
                    offline_mode=self.offline_mode,
                )
                self.error_container.pack_start(load_error, True, True, 0)
            self.error_container.show_all()
        else:
            self.error_container.hide()

        song_ids = [s.id for s in songs]
        new_store = []
        any_song_playable = False

        if len(songs) == 0:
            self.album_songs.hide()
        else:
            self.album_songs.show()
            for status, song in zip(album.status_icons, songs):
                playable = not self.offline_mode or status in (
                    "folder-download-symbolic",
                    "view-pin-symbolic",
                )
                starred = self._pending_song_stars.get(song.id, song.starred is not None)
                new_store.append(
                    [
                        playable,
                        status,
                        song.title or "",
                        util.format_song_duration(song.duration),
                        STARRED_ICON[starred],
                        int(
                            Pango.Weight.BOLD
                            if song.id == self.current_song_id
                            else Pango.Weight.NORMAL
                        ),
                        util.format_rating(song.user_rating),
                        song.id,
                    ]
                )
                any_song_playable |= playable

            song_ids = [cast(str, song[-1]) for song in new_store]
            util.diff_song_store(self.album_song_store, new_store)

        self.star_column.set_visible(AdapterManager.can_set_song_starred())
        self.rating_column.set_visible(AdapterManager.can_get_song_rating())
        if self._pending_album_star is None:
            self._set_album_starred(album.starred)
        self.star_album_btn.set_visible(AdapterManager.can_set_album_starred())
        self.star_album_btn.set_sensitive(not self.offline_mode)

        self.play_btn.set_sensitive(any_song_playable)
        self.shuffle_btn.set_sensitive(any_song_playable)
        self.download_all_btn.set_sensitive(
            not self.offline_mode and AdapterManager.can_batch_download_songs()
        )

        if any_song_playable:
            self.play_next_btn.set_action_target_value(GLib.Variant("as", song_ids))
            self.add_to_queue_btn.set_action_target_value(GLib.Variant("as", song_ids))
            self.play_next_btn.set_action_name("app.play-next")
            self.add_to_queue_btn.set_action_name("app.add-to-queue")
        else:
            self.play_next_btn.set_action_name("")
            self.add_to_queue_btn.set_action_name("")

        # Have to idle_add here so that his happens after the component is rendered.
        self.set_loading(False)
