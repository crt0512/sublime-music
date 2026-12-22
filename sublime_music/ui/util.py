import functools
import logging
import threading
from collections import deque
from datetime import datetime, timedelta
from time import monotonic
from typing import Any, Callable, Deque, Iterable, List, Optional, Tuple, Union

from gi.repository import Gdk, GLib, GObject, Gtk

from ..adapters import AdapterManager, CacheMissError, Result, SongCacheStatus
from ..adapters.api_objects import Playlist, Song
from ..config import AppConfiguration


def format_song_duration(duration_secs: Union[int, timedelta, None]) -> str:
    """
    Formats the song duration as mins:seconds with the seconds being
    zero-padded if necessary.

    >>> format_song_duration(80)
    '1:20'
    >>> format_song_duration(62)
    '1:02'
    >>> format_song_duration(timedelta(seconds=68.2))
    '1:08'
    >>> format_song_duration(None)
    '-:--'
    """
    if isinstance(duration_secs, timedelta):
        duration_secs = round(duration_secs.total_seconds())
    if duration_secs is None:
        return "-:--"

    duration_secs = max(duration_secs, 0)

    return f"{duration_secs // 60}:{duration_secs % 60:02}"


def move_row(store: Gtk.ListStore, source: int, dest: int):
    """
    Moves row ``source`` of ``store`` to before row ``dest`` (``len(store)`` for the end),
    by inserting a copy and then deleting the original: the same row-inserted and
    row-deleted signals as GTK's own drag-and-drop reordering sends.

    >>> store = Gtk.ListStore(str)
    >>> for s in "abcd":
    ...     _ = store.append([s])
    >>> move_row(store, 0, 3)
    >>> "".join(r[0] for r in store)
    'bcad'
    >>> move_row(store, 3, 0)
    >>> "".join(r[0] for r in store)
    'dbca'
    >>> move_row(store, 1, 2)  # already there
    >>> "".join(r[0] for r in store)
    'dbca'
    """
    if dest in (source, source + 1):
        return
    store.insert(dest, list(store[source]))
    store.remove(store.get_iter(source + 1 if dest < source else source))


# Not GTK's own "GTK_TREE_MODEL_ROW": on macOS 11+, GDK passes drag targets through
# UTType's MIME type lookup, and a target that isn't a MIME type comes back as a NULL
# atom, so GTK never sees its own target on the drop and refuses it. See
# make_reorderable.
_ROW_TARGET = "application/x-sublime-music-row"


def make_reorderable(tree_view: Gtk.TreeView):
    """
    Lets the rows of ``tree_view`` (with a Gtk.ListStore) be reordered by dragging them,
    like ``reorderable=True`` does, but in a way that works on macOS too. Call it before
    connecting any ``button-press-event`` handler that can stop the event, so that the
    drag knows which row was pressed.
    """
    # The row being dragged. The drop doesn't get it through the drag's data: on macOS,
    # GTK hands the drop empty data for a target of its own like this one.
    dragged: List[Optional[int]] = [None]
    pressed: List[Optional[int]] = [None]

    def on_button_press(tv: Gtk.TreeView, event: Gdk.EventButton) -> bool:
        pressed[0] = None
        if event.button == 1 and event.window == tv.get_bin_window():
            if path_info := tv.get_path_at_pos(int(event.x), int(event.y)):
                pressed[0] = path_info[0].get_indices()[0]
        return False

    def on_drag_begin(tv: Gtk.TreeView, context: Gdk.DragContext):
        dragged[0] = pressed[0]
        if dragged[0] is not None:
            icon = tv.create_row_drag_icon(Gtk.TreePath.new_from_indices([dragged[0]]))
            Gtk.drag_set_icon_surface(context, icon)

    def on_drag_end(tv: Gtk.TreeView, context: Gdk.DragContext):
        dragged[0] = None
        tv.set_drag_dest_row(None, Gtk.TreeViewDropPosition.BEFORE)

    def dest_row(tv: Gtk.TreeView, x: int, y: int) -> Tuple[Optional[Gtk.TreePath], Any]:
        if dest := tv.get_dest_row_at_pos(x, y):
            path, pos = dest
            # Between rows only: dropping onto a row means before or after it.
            after = pos in (Gtk.TreeViewDropPosition.AFTER, Gtk.TreeViewDropPosition.INTO_OR_AFTER)
            return path, (
                Gtk.TreeViewDropPosition.AFTER if after else Gtk.TreeViewDropPosition.BEFORE
            )
        # Below the last row: to the end.
        if n := len(tv.get_model()):
            return Gtk.TreePath.new_from_indices([n - 1]), Gtk.TreeViewDropPosition.AFTER
        return None, None

    def on_drag_motion(tv: Gtk.TreeView, context: Any, x: int, y: int, time: int) -> bool:
        path, pos = dest_row(tv, x, y)
        tv.set_drag_dest_row(path, pos)
        # The tree view's own handler would unset the row just set (it isn't a model
        # drag destination).
        tv.stop_emission_by_name("drag-motion")
        return True

    def on_drag_drop(tv: Gtk.TreeView, context: Gdk.DragContext, x: int, y: int, time: int):
        tv.set_drag_dest_row(None, Gtk.TreeViewDropPosition.BEFORE)
        path, pos = dest_row(tv, x, y)
        source = dragged[0]
        if source is not None and path is not None:
            dest = path.get_indices()[0] + (pos == Gtk.TreeViewDropPosition.AFTER)
            move_row(tv.get_model(), source, dest)
        Gtk.drag_finish(context, source is not None, False, time)
        tv.stop_emission_by_name("drag-drop")
        return True

    targets = [Gtk.TargetEntry.new(_ROW_TARGET, Gtk.TargetFlags.SAME_WIDGET, 0)]
    tree_view.drag_source_set(Gdk.ModifierType.BUTTON1_MASK, targets, Gdk.DragAction.MOVE)
    tree_view.drag_dest_set(Gtk.DestDefaults.MOTION, targets, Gdk.DragAction.MOVE)
    tree_view.connect("button-press-event", on_button_press)
    tree_view.connect("drag-begin", on_drag_begin)
    tree_view.connect("drag-end", on_drag_end)
    tree_view.connect("drag-motion", on_drag_motion)
    tree_view.connect("drag-drop", on_drag_drop)


def pluralize(string: str, number: int, pluralized_form: str | None = None) -> str:
    """
    Pluralize the given string given the count as a number.

    >>> pluralize('foo', 1)
    'foo'
    >>> pluralize('foo', 2)
    'foos'
    >>> pluralize('foo', 0)
    'foos'
    """
    if number != 1:
        return pluralized_form or f"{string}s"
    return string


def format_sequence_duration(duration: Optional[timedelta]) -> str:
    """
    Formats duration in English.

    >>> format_sequence_duration(timedelta(seconds=90))
    '1 minute, 30 seconds'
    >>> format_sequence_duration(timedelta(seconds=(60 * 60 + 120)))
    '1 hour, 2 minutes'
    >>> format_sequence_duration(None)
    '0 seconds'
    """
    duration_secs = round(duration.total_seconds()) if duration else 0
    duration_mins = (duration_secs // 60) % 60
    duration_hrs = duration_secs // 60 // 60
    duration_secs = duration_secs % 60

    format_components = []
    if duration_hrs > 0:
        hrs = "{} {}".format(duration_hrs, pluralize("hour", duration_hrs))
        format_components.append(hrs)

    if duration_mins > 0:
        mins = "{} {}".format(duration_mins, pluralize("minute", duration_mins))
        format_components.append(mins)

    # Show seconds if there are no hours.
    if duration_hrs == 0:
        secs = "{} {}".format(duration_secs, pluralize("second", duration_secs))
        format_components.append(secs)

    return ", ".join(format_components)


def format_datetime(value: Optional[datetime]) -> str:
    if value is None:
        return ""
    if value.tzinfo is not None:
        value = value.astimezone()
    return value.strftime("%Y-%m-%d %H:%M")


def format_size(size: Optional[int]) -> str:
    if not size:
        return ""
    if size < 1024 * 1024:
        return "{} KiB".format(round(size / 1024))
    return "{:.1f} MiB".format(size / 1024 / 1024)


def format_rating(rating: Optional[int]) -> str:
    if not rating:
        return ""
    return "★" * rating + "☆" * (5 - rating)


def dot_join(*items: Any) -> str:
    """
    Joins the given strings with a dot character. Filters out ``None`` values.

    >>> dot_join(None, "foo", "bar", None, "baz")
    'foo  •  bar  •  baz'
    """
    return "  •  ".join(map(str, filter(lambda x: x is not None, items)))


def get_cached_status_icons(song_ids: List[str]) -> List[str]:
    cache_icon = {
        SongCacheStatus.CACHED: "folder-download-symbolic",
        SongCacheStatus.PERMANENTLY_CACHED: "view-pin-symbolic",
        SongCacheStatus.DOWNLOADING: "emblem-synchronizing-symbolic",
    }
    return [
        cache_icon.get(cache_status, "")
        for cache_status in AdapterManager.get_cached_statuses(song_ids)
    ]


def _model_values(model: Any) -> Any:
    """
    Returns a value which can be used to compare ``model`` against another model.

    GObjects are compared by the values of their GObject properties. Do not compare them
    by introspecting their attributes (which is what ``deepdiff`` does): the type
    metadata of a GObject (``g_type_instance``, ``props``, ...) forms a cyclic graph, and
    PyGObject creates a new wrapper object on every access to it, which defeats cycle
    detection and ends in a ``RecursionError``.
    """
    if isinstance(model, GObject.Object):
        return tuple(model.get_property(pspec.name) for pspec in model.list_properties())
    return model


def diff_song_store(store_to_edit: Any, new_store: Iterable[Any]):
    """
    Diffing song stores is nice, because we can easily make edits by modifying
    the underlying store.

    Rows are compared by position: cells which changed are updated in place, rows
    beyond the end of ``new_store`` are removed, and rows beyond the end of
    ``store_to_edit`` are appended.
    """
    old_rows = [row[:] for row in store_to_edit]
    new_rows = [list(row) for row in new_store]

    for i, (old_row, new_row) in enumerate(zip(old_rows, new_rows)):
        for column, (old_value, new_value) in enumerate(zip(old_row, new_row)):
            if old_value != new_value:
                store_to_edit[i][column] = new_value

    for i in reversed(range(len(new_rows), len(old_rows))):
        del store_to_edit[i]

    for row in new_rows[len(old_rows) :]:
        store_to_edit.append(row)


def diff_model_store(store_to_edit: Any, new_store: Iterable[Any]):
    """
    The diff here is that if there are any differences, then we refresh the
    entire list. This is because it is too hard to do editing.
    """
    new_models = list(new_store)
    old_values = [_model_values(model) for model in store_to_edit]
    new_values = [_model_values(model) for model in new_models]
    if old_values == new_values:
        return

    store_to_edit.splice(0, len(store_to_edit), new_models)


def _popover_list_max_height(relative_to: Any, x: int, y: int) -> int:
    """
    How tall a scrollable list inside a popover pointing at (``x``, ``y``) of
    ``relative_to`` may get: the larger of the spaces above and below that point in
    the window (the popover opens on whichever side fits), minus room for the
    popover's other widgets, arrow and frame.
    """
    window = relative_to.get_toplevel()
    point = relative_to.translate_coordinates(window, x, y) if window else None
    if not point:
        return 400
    window_height = window.get_allocated_height()
    available = max(point[1], window_height - point[1]) - 150
    return max(120, min(400, available))


def show_song_popover(
    song_ids: List[str],
    x: int,
    y: int,
    relative_to: Any,
    offline_mode: bool,
    position: Gtk.PositionType = Gtk.PositionType.BOTTOM,
    on_download_state_change: Callable[[str], None] = lambda _: None,
    on_remove_downloads_click: Callable[[], Any] = lambda: None,
    on_playlist_state_change: Callable[[], None] = lambda: None,
    show_remove_from_playlist_button: bool = False,
    extra_menu_items: List[Tuple[Gtk.ModelButton, Any]] | None = None,
):
    def on_download_songs_click(_: Any):
        AdapterManager.batch_download_songs(
            song_ids,
            before_download=on_download_state_change,
            on_song_download_complete=on_download_state_change,
        )

    def do_on_remove_downloads_click(_: Any):
        AdapterManager.cancel_download_songs(song_ids)
        AdapterManager.batch_delete_cached_songs(
            song_ids,
            on_song_delete=on_download_state_change,
        )
        on_remove_downloads_click()

    def on_add_to_playlist_click(_: Any, playlist: Playlist):
        update_playlist_result = AdapterManager.update_playlist(
            playlist_id=playlist.id, append_song_ids=song_ids
        )
        update_playlist_result.add_done_callback(lambda _: GLib.idle_add(on_playlist_state_change))

    popover = Gtk.PopoverMenu()
    vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

    # Add all of the menu items to the popover.
    song_count = len(song_ids)

    play_next_button = Gtk.ModelButton(text="Play next", sensitive=False)
    add_to_queue_button = Gtk.ModelButton(text="Add to queue", sensitive=False)
    if not offline_mode:
        play_next_button.set_action_name("app.play-next")
        play_next_button.set_action_target_value(GLib.Variant("as", song_ids))
        add_to_queue_button.set_action_name("app.add-to-queue")
        add_to_queue_button.set_action_target_value(GLib.Variant("as", song_ids))

    go_to_album_button = Gtk.ModelButton(text="Go to album", sensitive=False)
    go_to_artist_button = Gtk.ModelButton(text="Go to artist", sensitive=False)
    browse_to_song = Gtk.ModelButton(
        text=f"Browse to {pluralize('song', song_count)}", sensitive=False
    )
    download_song_button = Gtk.ModelButton(
        text=f"Download {pluralize('song', song_count)}", sensitive=False
    )
    remove_download_button = Gtk.ModelButton(
        text=f"Remove {pluralize('download', song_count)}", sensitive=False
    )
    # Saves the files into a folder of the user's choice. Offline, only cached songs
    # can be (see below).
    download_to_button = Gtk.ModelButton(
        text=f"Download {pluralize('song', song_count)} to...", sensitive=False
    )
    if not offline_mode:
        download_to_button.set_action_target_value(GLib.Variant("as", song_ids))
        download_to_button.set_action_name("app.download-to")

    # Retrieve songs and set the buttons as sensitive later.
    def on_get_song_details_done(songs: List[Song]):
        song_cache_statuses = AdapterManager.get_cached_statuses([s.id for s in songs])
        if not offline_mode and any(
            status == SongCacheStatus.NOT_CACHED for status in song_cache_statuses
        ):
            download_song_button.set_sensitive(True)
        if any(
            status
            in (
                SongCacheStatus.CACHED,
                SongCacheStatus.PERMANENTLY_CACHED,
                SongCacheStatus.DOWNLOADING,
            )
            for status in song_cache_statuses
        ):
            remove_download_button.set_sensitive(True)
            play_next_button.set_action_target_value(GLib.Variant("as", song_ids))
            play_next_button.set_action_name("app.play-next")
            add_to_queue_button.set_action_target_value(GLib.Variant("as", song_ids))
            add_to_queue_button.set_action_name("app.add-to-queue")
        if offline_mode and all(
            status in (SongCacheStatus.CACHED, SongCacheStatus.PERMANENTLY_CACHED)
            for status in song_cache_statuses
        ):
            download_to_button.set_action_target_value(GLib.Variant("as", song_ids))
            download_to_button.set_action_name("app.download-to")

        albums, artists, parents = set(), set(), set()
        for song in songs:
            parents.add(parent_id if (parent_id := song.parent_id) else None)

            if (al := song.album) and (id_ := al.id) and not id_.startswith("invalid:"):
                albums.add(id_)

            if (a := song.artist) and (id_ := a.id) and not id_.startswith("invalid:"):
                artists.add(id_)

        if len(albums) == 1 and list(albums)[0] is not None:
            go_to_album_button.set_action_target_value(GLib.Variant("s", list(albums)[0]))
            go_to_album_button.set_action_name("app.go-to-album")
        if len(artists) == 1 and list(artists)[0] is not None:
            go_to_artist_button.set_action_target_value(GLib.Variant("s", list(artists)[0]))
            go_to_artist_button.set_action_name("app.go-to-artist")
        if len(parents) == 1 and list(parents)[0] is not None:
            browse_to_song.set_action_target_value(GLib.Variant("s", list(parents)[0]))
            browse_to_song.set_action_name("app.browse-to")

    def batch_get_song_details() -> List[Song]:
        return [AdapterManager.get_song_details(song_id).result() for song_id in song_ids]

    get_song_details_result: Result[List[Song]] = Result(batch_get_song_details)
    get_song_details_result.add_done_callback(
        lambda f: GLib.idle_add(on_get_song_details_done, f.result())
    )

    menu_items = [
        play_next_button,
        add_to_queue_button,
        Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL),
        go_to_album_button,
        go_to_artist_button,
        browse_to_song,
        Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL),
        (download_song_button, on_download_songs_click),
        (remove_download_button, do_on_remove_downloads_click),
        download_to_button,
        Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL),
        Gtk.ModelButton(
            text=f"Add {pluralize('song', song_count)} to playlist",
            menu_name="add-to-playlist",
            name="menu-item-add-to-playlist",
            sensitive=not offline_mode,
        ),
        *(extra_menu_items or []),
    ]

    for item in menu_items:
        if type(item) is tuple:
            el, fn = item
            el.connect("clicked", fn)
            el.get_style_context().add_class("menu-button")
            vbox.pack_start(item[0], False, True, 0)
        else:
            item.get_style_context().add_class("menu-button")
            vbox.pack_start(item, False, True, 0)

    popover.add(vbox)

    # Create the "Add song(s) to playlist" sub-menu.
    playlists_vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

    if not offline_mode:
        # Back button
        playlists_vbox.add(Gtk.ModelButton(inverted=True, centered=True, menu_name="main"))

        filter_entry = Gtk.SearchEntry(placeholder_text="Filter playlists", margin=5)
        playlists_vbox.add(filter_entry)

        # Loading indicator
        loading_indicator = Gtk.Spinner(name="menu-item-spinner")
        loading_indicator.start()
        playlists_vbox.add(loading_indicator)

        # The playlists themselves: as tall as they need, but scrollable when there are
        # more than fit in the window.
        playlist_buttons_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        playlists_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True,
            propagate_natural_width=True,
            max_content_height=_popover_list_max_height(relative_to, x, y),
        )
        playlists_scroll.add(playlist_buttons_box)
        playlists_vbox.pack_start(playlists_scroll, True, True, 0)

        no_match_label = Gtk.Label(label="No matching playlists", margin=10, no_show_all=True)
        no_match_label.get_style_context().add_class("dim-label")
        playlists_vbox.add(no_match_label)

        playlist_buttons: List[Tuple[Gtk.ModelButton, str]] = []

        def visible_playlist_buttons() -> List[Gtk.ModelButton]:
            query = filter_entry.get_text().strip().casefold()
            return [b for b, name in playlist_buttons if query in name]

        def on_filter_changed(_: Any):
            visible = visible_playlist_buttons()
            for button, _ in playlist_buttons:
                button.set_visible(button in visible)
            no_match_label.set_visible(not visible and bool(playlist_buttons))

        def on_filter_activate(_: Any):
            # Enter picks the first playlist that matches the filter.
            if visible := visible_playlist_buttons():
                visible[0].clicked()

        filter_entry.connect("search-changed", on_filter_changed)
        filter_entry.connect("activate", on_filter_activate)
        filter_entry.connect("stop-search", lambda *a: popover.popdown())

        # Create a future to make the actual playlist buttons
        def on_get_playlists_done(f: Result[List[Playlist]]):
            playlists_vbox.remove(loading_indicator)

            for playlist in f.result():
                button = Gtk.ModelButton(text=playlist.name)
                button.get_style_context().add_class("menu-button")
                button.connect("clicked", on_add_to_playlist_click, playlist)
                button.show()
                playlist_buttons_box.pack_start(button, False, True, 0)
                playlist_buttons.append((button, playlist.name.casefold()))

            on_filter_changed(filter_entry)

        playlists_result = AdapterManager.get_playlists()
        playlists_result.add_done_callback(lambda f: GLib.idle_add(on_get_playlists_done, f))

        # Start typing as soon as the sub-menu opens.
        def on_submenu_changed(*a):
            if popover.get_property("visible-submenu") == "add-to-playlist":
                GLib.idle_add(filter_entry.grab_focus)

        popover.connect("notify::visible-submenu", on_submenu_changed)

    popover.add(playlists_vbox)
    popover.child_set_property(playlists_vbox, "submenu", "add-to-playlist")

    # Positioning of the popover.
    rect = Gdk.Rectangle()
    rect.x, rect.y, rect.width, rect.height = x, y, 1, 1
    popover.set_pointing_to(rect)
    popover.set_position(position)
    popover.set_relative_to(relative_to)

    popover.popup()
    popover.show_all()


def confirm_queue_replacement(
    parent: Optional[Gtk.Window],
    queue_length: int,
    on_replace: Callable[[], None],
    on_add: Callable[[], None],
) -> Gtk.MessageDialog:
    """
    Asks whether to replace the play queue with what was clicked, add it to the queue, or
    do nothing. Whether this is asked at all is a setting.
    """
    dialog = Gtk.MessageDialog(
        transient_for=parent,
        modal=True,
        message_type=Gtk.MessageType.QUESTION,
        buttons=Gtk.ButtonsType.NONE,
        text="Replace the play queue?",
        secondary_text=(f"The play queue has {queue_length} songs. "),
    )
    dialog.add_button("Cancel", Gtk.ResponseType.CANCEL)
    dialog.add_button("Add to Queue", Gtk.ResponseType.APPLY)
    dialog.add_button("Replace Queue", Gtk.ResponseType.OK)
    dialog.set_default_response(Gtk.ResponseType.OK)

    def on_response(_: Gtk.Dialog, response: int):
        dialog.destroy()
        if response == Gtk.ResponseType.OK:
            on_replace()
        elif response == Gtk.ResponseType.APPLY:
            on_add()

    dialog.connect("response", on_response)
    dialog.show_all()
    return dialog


# How long queued work may run per turn of the main loop, see run_in_slices.
MAIN_LOOP_SLICE_SECONDS = 0.008
_sliced_work: Deque[Callable[[], Any]] = deque()
_sliced_work_lock = threading.Lock()
_sliced_work_scheduled = False


def run_in_slices(fn: Callable[[], Any]):
    """
    Calls ``fn`` from the main loop, soon. May be called from any thread.

    Unlike functions given to ``GLib.idle_add``, of which the main loop runs all that
    are waiting before it draws or handles input again, these share a time budget per
    turn of the main loop. So a few hundred results arriving from worker threads at
    once (an artist's albums) update the window bit by bit rather than freezing it.
    """
    global _sliced_work_scheduled
    with _sliced_work_lock:
        _sliced_work.append(fn)
        if _sliced_work_scheduled:
            return
        _sliced_work_scheduled = True
    GLib.idle_add(_run_slice)


def _run_slice() -> bool:
    global _sliced_work_scheduled
    deadline = monotonic() + MAIN_LOOP_SLICE_SECONDS
    while True:
        with _sliced_work_lock:
            if not _sliced_work:
                _sliced_work_scheduled = False
                return False
            fn = _sliced_work.popleft()
        try:
            fn()
        except Exception:
            logging.exception("Queued interface update failed")
        if monotonic() >= deadline:
            return True


def async_callback(
    future_fn: Callable[..., Result],
    before_download: Callable[[Any], None] | None = None,
    on_failure: Callable[[Any, Exception], None] | None = None,
    prepare: Callable[[Any], Any] | None = None,
) -> Callable[[Callable], Callable]:
    """
    Defines the ``async_callback`` decorator.

    When a function is annotated with this decorator, the function becomes the done
    callback for the given result-generating lambda function. The annotated function
    will be called with the result of the Result generated by said lambda function.

    Callers of the annotated function may pass ``in_background=True``. ``future_fn``
    is then called on a worker thread instead of on the calling (GTK) thread, and the
    annotated function always runs later, from the main loop. Use it where many of
    these are started at once: answering from the cache is a database query, which is
    quick, but hundreds of them in a row freeze the interface.

    :param future_fn: a function which generates an :class:`AdapterManager.Result`.
    :param prepare: turns the result into what the annotated function gets. It runs on
        the thread which produced the result (with ``in_background``, never the GTK
        thread), so this is the place to read whatever the result loads lazily (e.g.
        an album's songs, which are a database query of their own).
    """

    def decorator(callback_fn: Callable) -> Callable:
        @functools.wraps(callback_fn)
        def wrapper(
            self: Any,
            *args,
            app_config: AppConfiguration | None = None,
            force: bool = False,
            order_token: int | None = None,
            in_background: bool = False,
            **kwargs,
        ):
            def on_before_download():
                if before_download:
                    GLib.idle_add(before_download, self)

            def fail(e: Exception):
                if on_failure:
                    GLib.idle_add(on_failure, self, e)

            def future_callback(is_immediate: bool, f: Result):
                try:
                    result = f.result()
                    is_partial = False
                except CacheMissError as e:
                    result = e.partial_data
                    if result is None:
                        fail(e)
                        return

                    is_partial = True
                except Exception as e:
                    fail(e)
                    return

                if prepare:
                    try:
                        result = prepare(result)
                    except Exception as e:
                        logging.exception(f"Could not prepare the data for {callback_fn}")
                        fail(e)
                        return

                fn = functools.partial(
                    callback_fn,
                    self,
                    result,
                    app_config=app_config,
                    force=force,
                    order_token=order_token,
                    is_partial=is_partial,
                )

                if is_immediate:
                    # The data is available now, no need to wait for the future to
                    # finish, and no need to incur the overhead of adding to the GLib
                    # event queue.
                    fn()
                elif in_background:
                    run_in_slices(fn)
                else:
                    # We don't have the data yet, meaning that it is a future, and we
                    # have to idle add so that we don't seg fault GTK.
                    GLib.idle_add(fn)

            def start():
                result: Result = future_fn(
                    *args,
                    before_download=on_before_download,
                    force=force,
                    **kwargs,
                )
                is_immediate = result.data_is_available and not in_background
                result.add_done_callback(functools.partial(future_callback, is_immediate))

            if not in_background:
                start()
                return

            def start_in_background():
                try:
                    start()
                except Exception as e:
                    logging.exception(f"Could not load the data for {callback_fn}")
                    fail(e)

            try:
                AdapterManager.executor.submit(start_in_background)
            except RuntimeError:
                pass  # the app is shutting down

        return wrapper

    return decorator
