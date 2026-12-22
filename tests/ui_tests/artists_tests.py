import pickle
import threading
from concurrent.futures import Future
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock

import gi
import pytest

gi.require_version("Gtk", "3.0")

from gi.repository import GLib, GObject, Gtk  # noqa: E402

from sublime_music.adapters import Result  # noqa: E402
from sublime_music.ui import artists  # noqa: E402
from sublime_music.ui.state import UIState  # noqa: E402


def _artist(id_, name, album_count):
    return SimpleNamespace(id=id_, name=name, album_count=album_count)


def _drain_events():
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)


@pytest.fixture
def library(monkeypatch):
    data = [
        _artist("z", "Zulu", 2),
        _artist("a2", "Alpha", 5),
        _artist("b", "beta", None),
        _artist("a1", "Alpha", 5),
        _artist("lower", "alpha", 5),
        _artist("s", "Straße", 0),
        _artist("g", "Gamma", 2),
    ]
    fetch = Mock(side_effect=lambda *a, **kw: Result(list(data)))
    monkeypatch.setattr(artists.AdapterManager, "_get_from_cache_or_ground_truth", fetch)
    monkeypatch.setattr(artists.AdapterManager, "_get_ignored_articles", lambda _: set())
    # No cached data version, so every update reloads (unless a test says otherwise).
    monkeypatch.setattr(artists.AdapterManager, "cached_data_token", lambda: None)

    def submit(fn, *args):
        future = Future()
        future.set_result(fn(*args))
        return future

    # Complete immediately, while still exercising get_artists and async_callback.
    monkeypatch.setattr(artists.AdapterManager, "executor", SimpleNamespace(submit=submit))
    config = SimpleNamespace(
        state=UIState(selected_artist_id="a2"),
        offline_mode=False,
        current_provider_id="source",
    )
    return SimpleNamespace(data=data, fetch=fetch, config=config)


@pytest.fixture
def artist_list(library):
    widget = artists.ArtistList()
    widget.update(app_config=library.config)
    yield widget
    _drain_events()
    widget.destroy()


def _ids(widget):
    return [model.artist_id for model in widget.artists_store]


def _selected_id(widget):
    row = widget.list.get_selected_row()
    return row.get_action_target_value().get_string() if row else None


def _persist(config, updates):
    for key, value in updates.items():
        setattr(config.state, key, value)


@pytest.mark.parametrize(
    "query,expected",
    [
        ("LPH", ["a1", "a2", "lower"]),
        ("STRASSE", ["s"]),
        ("not present", []),
        ("", ["a1", "a2", "lower", "b", "g", "s", "z"]),
    ],
)
def test_search_is_case_insensitive_local_substring(artist_list, library, query, expected):
    assert isinstance(artist_list.filter_entry, Gtk.SearchEntry)
    artist_list.filter_entry.set_text(query)

    assert _ids(artist_list) == expected
    assert library.fetch.call_count == 1
    assert library.config.state.selected_artist_id == "a2"


@pytest.mark.parametrize(
    "sort,expected",
    [
        ("name_asc", ["a1", "a2", "lower", "b", "g", "s", "z"]),
        ("name_desc", ["z", "s", "g", "b", "lower", "a2", "a1"]),
        ("albums_desc", ["a1", "a2", "lower", "g", "z", "b", "s"]),
        ("albums_asc", ["b", "s", "g", "z", "a1", "a2", "lower"]),
    ],
)
def test_sorting_is_deterministic_and_local(artist_list, library, sort, expected):
    assert isinstance(artist_list.sort_combo, Gtk.ComboBoxText)
    artist_list.sort_combo.set_active_id(sort)
    assert _ids(artist_list) == expected
    assert _selected_id(artist_list) == "a2"
    assert library.fetch.call_count == 1

    # Tie-breaking must not depend on the order returned by the adapter.
    library.data.reverse()
    library.config.state.artist_sort = sort
    artist_list.update(app_config=library.config)
    assert _ids(artist_list) == expected


def test_filtering_preserves_navigation_and_restores_highlight(artist_list, library):
    activations = Mock()
    artist_list.list.connect("row-activated", activations)
    assert _selected_id(artist_list) == "a2"

    artist_list.filter_entry.set_text("alpha")
    artist_list.sort_combo.set_active_id("name_desc")
    assert _selected_id(artist_list) == "a2"

    artist_list.filter_entry.set_text("Zulu")
    assert _ids(artist_list) == ["z"]
    assert artist_list.list.get_selected_row() is None
    assert library.config.state.selected_artist_id == "a2"

    artist_list.filter_entry.set_text("")
    assert _selected_id(artist_list) == "a2"
    activations.assert_not_called()
    assert library.fetch.call_count == 1


def test_no_selected_artist_does_not_select_an_arbitrary_row(artist_list, library):
    library.config.state.selected_artist_id = None
    artist_list.update(app_config=library.config)
    artist_list.sort_combo.set_active_id("albums_desc")
    assert artist_list.list.get_selected_row() is None


def test_data_refresh_reapplies_controls_and_updates_album_counts(
    artist_list, library, monkeypatch
):
    def reload(*args):
        library.data[:] = [_artist("new", "Delta", 10), _artist("a2", "Alpha", None)]
        return Result(True)

    # The button reloads the library; the window then updates the list from the cache.
    monkeypatch.setattr(artists.AdapterManager, "reload_artist_library", reload)
    updates = Mock(side_effect=lambda _, values, force: _persist(library.config, values))
    artist_list.connect("refresh-window", updates)
    artist_list.filter_entry.set_text("a")
    artist_list.sort_combo.set_active_id("albums_desc")
    _drain_events()
    updates.reset_mock()

    artist_list.refresh_button.clicked()
    _drain_events()
    updates.assert_called_once_with(artist_list, {}, False)
    artist_list.update(app_config=library.config)

    assert _ids(artist_list) == ["new", "a2"]
    assert _selected_id(artist_list) == "a2"
    assert artist_list.filter_entry.get_text() == "a"
    assert artist_list.sort_combo.get_active_id() == "albums_desc"
    assert [model.album_count for model in artist_list.artists_store] == [10, 0]
    assert library.fetch.call_count == 2


def test_state_restoration_does_not_emit_control_changes(library):
    library.config.state.artist_filter_text = "a"
    library.config.state.artist_sort = "albums_asc"
    library.config.state = pickle.loads(pickle.dumps(library.config.state))
    library.config.state.migrate()
    widget = artists.ArtistList()
    updates = Mock()
    widget.connect("refresh-window", updates)
    try:
        widget.update(app_config=library.config)
        _drain_events()
        assert widget.filter_entry.get_text() == "a"
        assert widget.sort_combo.get_active_id() == "albums_asc"
        assert _ids(widget) == ["b", "s", "g", "a1", "a2", "lower"]
        assert _selected_id(widget) == "a2"
        updates.assert_not_called()
    finally:
        widget.destroy()


def test_old_state_migrates_artist_control_defaults():
    old = UIState().__getstate__()
    del old["artist_filter_text"]
    del old["artist_sort"]
    state = UIState.__new__(UIState)
    state.__setstate__(old)
    state.migrate()
    state.migrate()
    assert state.__dict__["artist_filter_text"] == ""
    assert state.__dict__["artist_sort"] == "name_asc"


def test_invalid_restored_sort_falls_back_to_name(library):
    library.config.state.artist_sort = "unknown"
    widget = artists.ArtistList()
    try:
        widget.update(app_config=library.config)
        assert widget.sort_combo.get_active_id() == "name_asc"
        assert _ids(widget) == ["a1", "a2", "lower", "b", "g", "s", "z"]
    finally:
        widget.destroy()


@pytest.mark.parametrize("queued", [False, True])
def test_panel_forwards_changes_without_refetch_or_detail_reload(library, monkeypatch, queued):
    details = Mock()
    monkeypatch.setattr(artists.ArtistDetailPanel, "update", details)
    panel = artists.ArtistsPanel()
    received = []

    def on_refresh(_, values, force):
        received.append((values, force))
        _persist(library.config, values)
        if queued:
            GLib.idle_add(panel.update, library.config, force)
        else:
            panel.update(library.config, force=force)

    panel.connect("refresh-window", on_refresh)
    try:
        panel.update(library.config)
        widget = panel.artist_list
        for query in ("a", "al", "alpha"):
            widget.filter_entry.set_text(query)
        widget.sort_combo.set_active_id("albums_desc")
        _drain_events()

        assert len(received) == 4
        assert received[-1] == (
            {"artist_filter_text": "alpha", "artist_sort": "albums_desc"},
            False,
        )
        assert _ids(widget) == ["a1", "a2", "lower"]
        assert _selected_id(widget) == "a2"
        assert library.config.state.artist_filter_text == "alpha"
        assert library.config.state.artist_sort == "albums_desc"
        assert library.fetch.call_count == 1
        assert details.call_count == 1

        # A real refresh, even within the local-change idle cycle, still fetches.
        widget.filter_entry.set_text("Zulu")
        panel.update(library.config, force=True)
        assert library.fetch.call_count == 2
        assert details.call_count == 2
        _drain_events()

        # Ordinary later updates retain their existing behavior.
        panel.update(library.config)
        assert library.fetch.call_count == 3
        assert details.call_count == 3
    finally:
        _drain_events()
        panel.destroy()


@pytest.mark.parametrize(
    "field,value",
    [
        ("selected_artist_id", "z"),
        ("artist_details_expanded", False),
        ("offline_mode", True),
        ("current_provider_id", "other"),
    ],
)
def test_local_change_does_not_suppress_navigation_or_settings(library, monkeypatch, field, value):
    details = Mock()
    monkeypatch.setattr(artists.ArtistDetailPanel, "update", details)
    panel = artists.ArtistsPanel()
    panel.connect("refresh-window", lambda _, values, force: _persist(library.config, values))
    try:
        panel.update(library.config)
        panel.artist_list.filter_entry.set_text("a")
        target = library.config if hasattr(library.config, field) else library.config.state
        setattr(target, field, value)
        panel.update(library.config)
        assert library.fetch.call_count == 2
        assert details.call_count == 2
    finally:
        _drain_events()
        panel.destroy()


def test_controls_changed_while_fetch_pending_are_applied_on_arrival(library, monkeypatch):
    pending = Future()
    monkeypatch.setattr(
        artists.AdapterManager, "executor", SimpleNamespace(submit=lambda *a: pending)
    )
    widget = artists.ArtistList()
    widget.connect("refresh-window", lambda _, values, force: _persist(library.config, values))
    try:
        widget.update(app_config=library.config)
        widget.filter_entry.set_text("alpha")
        widget.sort_combo.set_active_id("name_desc")
        pending.set_result(library.data)
        _drain_events()
        assert _ids(widget) == ["lower", "a2", "a1"]
        assert _selected_id(widget) == "a2"
        assert not widget.loading_indicator.get_visible()
    finally:
        _drain_events()
        widget.destroy()


def test_panel_skips_reload_when_nothing_changed(
    library: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    details = Mock()
    monkeypatch.setattr(artists.ArtistDetailPanel, "update", details)
    token: list = [(1, frozenset())]
    monkeypatch.setattr(artists.AdapterManager, "cached_data_token", lambda: token[0])
    panel = artists.ArtistsPanel()
    try:
        panel.update(library.config)
        assert (library.fetch.call_count, details.call_count) == (1, 1)

        # E.g. switching back to the tab.
        panel.update(library.config)
        assert (library.fetch.call_count, details.call_count) == (1, 1)

        token[0] = (2, frozenset())
        panel.update(library.config)
        assert (library.fetch.call_count, details.call_count) == (2, 2)

        monkeypatch.setattr(UIState, "current_song", SimpleNamespace(id="song"))
        panel.update(library.config)
        assert details.call_count == 3

        panel.update(library.config, force=True)
        assert details.call_count == 4

        panel.artist_detail_panel.error_container.add(Gtk.Label())
        panel.update(library.config)
        assert details.call_count == 5

        # Without a token there is no way of knowing, so it always reloads.
        token[0] = None
        panel.artist_detail_panel.error_container.foreach(lambda c: c.destroy())
        panel.update(library.config)
        panel.update(library.config)
        assert details.call_count == 7
    finally:
        _drain_events()
        panel.destroy()


def test_album_list_is_built_in_slices_and_loads_songs_once(monkeypatch: pytest.MonkeyPatch):
    built = []

    class Album(Gtk.Box):
        __gsignals__ = {
            "song-clicked": (GObject.SignalFlags.RUN_FIRST, None, (int, object, object)),
            "song-selected": (GObject.SignalFlags.RUN_FIRST, None, ()),
        }

        def __init__(self, album, **kwargs):
            Gtk.Box.__init__(self)
            self.album, self.kwargs, self.update = album, kwargs, Mock()
            built.append(self)

    monkeypatch.setattr(artists, "AlbumWithSongs", Album)
    # Every album uses up a slice, so one is built per turn of the main loop.
    monkeypatch.setattr(artists.util, "MAIN_LOOP_SLICE_SECONDS", 0)
    albums = [SimpleNamespace(id=str(i), name=f"Album {i}", year=2000 + i) for i in range(5)]
    config = SimpleNamespace(
        offline_mode=True, state=SimpleNamespace(current_song=SimpleNamespace(id="playing"))
    )
    widget = artists.AlbumsListWithSongs()
    try:
        widget.update(list(reversed(albums)), config)
        assert [a.album for a in built] == albums[:1]  # the first one at once
        _drain_events()
        assert [c.album for c in widget.box.get_children()] == albums  # by year
        assert built[0].kwargs == {
            "show_artist_name": False,
            "offline_mode": True,
            "current_song_id": "playing",
            "load_in_background": True,
        }
        # Told the state when built, so not updated (which loads the songs) again.
        assert not any(a.update.called for a in built)

        # The same albums again: updated in place.
        widget.update(albums, config)
        assert len(built) == 5 and all(a.update.call_count == 1 for a in built)

        # Another artist while the list is still being built: the rest is dropped.
        other = [SimpleNamespace(id=f"o{i}", name=f"Other {i}", year=None) for i in range(3)]
        widget.update(albums[:2], config)
        widget.update(other, config)
        _drain_events()
        assert [c.album for c in widget.box.get_children()] == other
    finally:
        _drain_events()
        widget.destroy()


def test_artist_list_fills_in_chunks_and_selects_the_artist_when_its_row_arrives(
    library: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(artists, "ARTIST_LIST_CHUNK", 3)
    library.config.state.selected_artist_id = "z"  # sorts last
    widget = artists.ArtistList()
    try:
        widget.update(app_config=library.config)
        assert _ids(widget) == ["a1", "a2", "lower"]
        assert widget.list.get_selected_row() is None
        _drain_events()
        assert _ids(widget) == ["a1", "a2", "lower", "b", "g", "s", "z"]
        assert _selected_id(widget) == "z"

        # Typing while it fills starts over with the new list.
        widget.filter_entry.set_text("")
        widget._shown_artists = []
        widget._apply_controls()
        widget.filter_entry.set_text("a")
        _drain_events()
        assert _ids(widget) == ["a1", "a2", "lower", "b", "g", "s"]
    finally:
        _drain_events()
        widget.destroy()


def _wait_for(condition, timeout=5.0):
    deadline = monotonic() + timeout
    while not condition() and monotonic() < deadline:
        _drain_events()
        sleep(0.005)
    _drain_events()
    assert condition()


def _pending_result(future):
    """A Result which is done when ``future`` is."""
    result = Result(None)
    result._future = future
    return result


def test_reload_all_reloads_the_library_and_then_refreshes(artist_list, monkeypatch):
    reload = Mock(return_value=Result(True))
    monkeypatch.setattr(artists.AdapterManager, "reload_artist_library", reload)
    refreshes = Mock()
    artist_list.connect("refresh-window", refreshes)

    artist_list.refresh_button.clicked()
    _wait_for(lambda: refreshes.called)

    reload.assert_called_once()
    assert artist_list.refresh_button.get_sensitive()
    assert artist_list.reload_all_label.get_text() == ""
    assert artist_list._reload_all_cancel is None
    refreshes.assert_called_once()


def test_reload_all_shows_progress_and_stops_when_clicked_again(artist_list, monkeypatch):
    pending = Future()
    reload = Mock(return_value=_pending_result(pending))
    monkeypatch.setattr(artists.AdapterManager, "reload_artist_library", reload)
    refreshes = Mock()
    artist_list.connect("refresh-window", refreshes)

    artist_list.refresh_button.clicked()
    on_progress, is_cancelled = reload.call_args.args
    assert artist_list.refresh_button.get_sensitive()  # it stops the reload now
    assert artist_list.refresh_button.image.get_icon_name()[0] == "process-stop-symbolic"
    assert not is_cancelled()

    # Progress is reported from the worker thread.
    worker = threading.Thread(target=on_progress, args=(10, 40))
    worker.start()
    worker.join()
    _drain_events()
    assert artist_list.reload_all_label.get_text() == "10 / 40"

    artist_list.refresh_button.clicked()
    assert is_cancelled()
    refreshes.assert_not_called()

    pending.set_result(None)
    _wait_for(lambda: refreshes.called)
    assert artist_list._reload_all_cancel is None
    assert artist_list.refresh_button.get_sensitive()
    assert artist_list.refresh_button.image.get_icon_name()[0] == "view-refresh-symbolic"


def test_album_cover_download_shows_its_spinner_from_the_main_loop(monkeypatch):
    """The download hook runs on a download thread, where GTK calls crash the app."""
    hooks = []

    def get_cover_art_uri(cover_art, scheme, before_download=None, **kwargs):
        hooks.append(before_download)
        return _pending_result(Future())  # never finishes

    monkeypatch.setattr(artists.AdapterManager, "get_cover_art_uri", get_cover_art_uri)
    monkeypatch.setattr(artists.AlbumWithSongs, "_load_songs", lambda *a, **kw: None)
    album = SimpleNamespace(
        id="al",
        name="Album",
        cover_art="c",
        year=None,
        starred=None,
        artist=None,
        genre=None,
        duration=None,
        song_count=None,
    )
    widget = artists.AlbumWithSongs(album)
    threads = []
    monkeypatch.setattr(
        widget.artwork, "set_loading", lambda _: threads.append(threading.current_thread())
    )
    try:
        worker = threading.Thread(target=hooks[0])
        worker.start()
        worker.join()
        assert threads == []
        _drain_events()
        assert threads == [threading.main_thread()]
    finally:
        widget.destroy()


def test_artist_shows_before_their_info_which_arrives_on_its_own(library, monkeypatch):
    """The server takes seconds for the info (it asks Last.fm); the albums don't wait."""
    artist = SimpleNamespace(
        id="a2",
        name="Alpha",
        albums=[],
        album_count=0,
        biography=None,
        similar_artists=[],
        artist_image_url="c",
    )
    info_requests = {}

    def fetch(function_name, artist_id, **kwargs):
        if function_name == "get_artist":
            return Result(artist)
        assert function_name == "get_artist_info"
        info_requests[artist_id] = Future()
        return _pending_result(info_requests[artist_id])

    manager = artists.AdapterManager
    # The panel's loaders are bound to the manager's functions, which all go through this.
    library.fetch.side_effect = fetch
    monkeypatch.setattr(manager, "can_get_artist_info", lambda: True)
    monkeypatch.setattr(artists.ArtistDetailPanel, "update_artist_artwork", Mock())
    album_updates = Mock()
    monkeypatch.setattr(artists.AlbumsListWithSongs, "update", album_updates)
    library.config.state.artist_details_expanded = True
    # Queued interface updates of earlier tests, whose main loop is gone.
    artists.util._sliced_work.clear()
    monkeypatch.setattr(artists.util, "_sliced_work_scheduled", False)

    panel = artists.ArtistDetailPanel()
    try:
        panel.update(library.config)
        _drain_events()

        # The artist and the albums are there, the info is still on its way.
        album_updates.assert_called_once()
        assert panel.artist_name.get_text() == "Alpha"
        assert not panel.artist_bio.get_visible()
        assert list(info_requests) == ["a2"]

        similar = [_artist("b", "beta", 1)]
        info_requests["a2"].set_result(
            SimpleNamespace(
                id="a2", biography="Bio", similar_artists=similar, artist_image_url=None
            )
        )
        _drain_events()
        assert panel.artist_bio.get_visible() and panel.artist_bio.get_text() == "Bio"
        assert [b.get_label() for b in panel.similar_artists_button_box.get_children()] == ["beta"]
        album_updates.assert_called_once()

        # Updating again (the artist comes without info) doesn't blank it meanwhile.
        panel.update(library.config)
        _drain_events()
        assert panel.artist_bio.get_visible() and panel.artist_bio.get_text() == "Bio"

        # Info which arrives after another artist was opened is dropped.
        late = info_requests["a2"]
        library.config.state.selected_artist_id = "z"
        artist.id, artist.name = "z", "Zulu"
        panel.update(library.config)
        _drain_events()
        assert not panel.artist_bio.get_visible()
        late.set_result(
            SimpleNamespace(id="a2", biography="Old", similar_artists=[], artist_image_url=None)
        )
        _drain_events()
        assert not panel.artist_bio.get_visible()
    finally:
        panel.destroy()
