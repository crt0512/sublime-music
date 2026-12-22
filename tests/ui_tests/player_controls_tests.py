import os
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import gi
import pytest

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")

from gi.repository import Gdk, GdkPixbuf, Gtk  # noqa: E402

from sublime_music.ui import player_controls  # noqa: E402


@pytest.fixture
def controls(monkeypatch):
    monkeypatch.setattr(player_controls.AdapterManager, "can_get_song_rating", lambda: False)
    widget = player_controls.PlayerControls()
    widget.editing_play_queue_song_list = True
    # Duplicate IDs must still remove only the currently playing occurrence.
    for song_id in ("duplicate", "other", "duplicate"):
        widget.play_queue_store.append([True, "", song_id, False, song_id])
    widget.current_play_queue = ("duplicate", "other", "duplicate")
    widget.current_playing_index = 2
    widget.info_song = SimpleNamespace(id="duplicate")
    yield widget
    widget.destroy()


@pytest.fixture
def popover(monkeypatch):
    show = Mock()
    monkeypatch.setattr(player_controls.util, "show_song_popover", show)
    return show


def _event(button=3):
    event = Gdk.Event.new(Gdk.EventType.BUTTON_PRESS)
    event.button.button = button
    event.button.x, event.button.y = 5, 7
    return event


@pytest.mark.parametrize("offline", [False, True])
def test_title_right_click_opens_queue_menu(controls, popover, offline):
    controls.offline_mode = offline
    removed = []
    controls.connect("songs-removed", lambda _, indices: removed.append(indices))
    title_event_box = controls.song_title.get_parent()

    assert isinstance(title_event_box, Gtk.EventBox)
    assert title_event_box.emit("button-press-event", _event())

    args, kwargs = popover.call_args
    assert args == (["duplicate"], 5, 7, title_event_box, offline)
    button, callback = kwargs["extra_menu_items"][0]
    assert button.get_property("text") == "Remove song from queue"
    callback(button)
    assert removed == [[2]]


@pytest.mark.parametrize(
    "button,index,has_song",
    [
        (1, 2, True),
        (2, 2, True),
        (3, None, True),
        (3, -1, True),
        (3, 3, True),
        (3, 2, False),
    ],
)
def test_title_ignores_non_right_click_or_missing_song(controls, popover, button, index, has_song):
    controls.current_playing_index = index
    if not has_song:
        controls.info_song = None

    assert not controls.song_title.get_parent().emit("button-press-event", _event(button))
    popover.assert_not_called()


@pytest.mark.parametrize("selected", [True, False])
def test_queue_menu_preserves_selection_behavior(controls, popover, selected):
    paths = [Gtk.TreePath.new_from_indices([index]) for index in (0, 1)]
    tree = Mock()
    tree.get_path_at_pos.return_value = (paths[0], None, 0, 0)
    tree.get_selection.return_value.get_selected_rows.return_value = (
        controls.play_queue_store,
        paths if selected else [],
    )
    removed = []
    controls.connect("songs-removed", lambda _, indices: removed.append(indices))

    assert controls.on_play_queue_button_press(tree, _event().button) is selected
    args, kwargs = popover.call_args
    assert args[0] == (["duplicate", "other"] if selected else ["duplicate"])
    button, callback = kwargs["extra_menu_items"][0]
    callback(button)
    assert removed == ([[0, 1]] if selected else [[0]])


def test_queue_right_click_on_empty_space_does_not_open_menu(controls, popover):
    tree = Mock()
    tree.get_path_at_pos.return_value = None

    assert not controls.on_play_queue_button_press(tree, _event().button)
    popover.assert_not_called()


def _scroll_event(direction=None, delta_y=None):
    event = Gdk.Event.new(Gdk.EventType.SCROLL)
    if delta_y is None:
        event.scroll.direction = direction
    else:
        event.scroll.direction = Gdk.ScrollDirection.SMOOTH
        event.scroll.delta_x, event.scroll.delta_y = 0, delta_y
    return event


@pytest.mark.parametrize(
    "event_kwargs, expected_seconds",
    [
        ({"direction": Gdk.ScrollDirection.UP}, 105),
        ({"direction": Gdk.ScrollDirection.DOWN}, 95),
        ({"delta_y": -1}, 105),
        ({"delta_y": 1}, 95),
    ],
)
def test_scrolling_over_scrubber_seeks_a_few_seconds(controls, event_kwargs, expected_seconds):
    duration = timedelta(seconds=200)
    controls.update_scrubber(timedelta(seconds=100), duration, None)
    scrubs = []
    controls.connect("song-scrub", lambda _, value: scrubs.append(value))

    assert controls.song_scrubber.emit("scroll-event", _scroll_event(**event_kwargs))

    assert len(scrubs) == 1
    assert scrubs[0] / 100 * duration.total_seconds() == pytest.approx(expected_seconds)


def test_scrolling_over_scrubber_stops_at_the_ends(controls):
    controls.update_scrubber(timedelta(seconds=2), timedelta(seconds=200), None)
    scrubs = []
    controls.connect("song-scrub", lambda _, value: scrubs.append(value))

    controls.song_scrubber.emit("scroll-event", _scroll_event(Gdk.ScrollDirection.DOWN))

    assert scrubs == [0]


@pytest.fixture
def long_queue(monkeypatch: pytest.MonkeyPatch):
    manager = player_controls.AdapterManager
    monkeypatch.setattr(manager, "can_get_song_rating", lambda: False)
    monkeypatch.setattr(manager, "can_set_song_starred", lambda: False)
    monkeypatch.setattr(manager, "get_cached_statuses", lambda ids: [None] * len(ids))
    details = Mock(
        side_effect=lambda song_id: player_controls.Result(
            SimpleNamespace(id=song_id, title=song_id, album=None, artist=None, cover_art=None)
        )
    )
    monkeypatch.setattr(manager, "get_song_details", details)
    monkeypatch.setattr(manager, "get_cover_art_uri", lambda *a, **k: player_controls.Result(""))
    widget = player_controls.PlayerControls()
    monkeypatch.setattr(widget, "update_device_list", Mock())
    monkeypatch.setattr(widget, "update_scrubber", Mock())
    state = SimpleNamespace(
        play_queue=tuple(f"s{i}" for i in range(20000)),
        current_song_index=0,
        current_song=None,
        current_device="this device",
        connecting_to_device=False,
        song_progress=timedelta(0),
        song_stream_cache_progress=None,
        playing=False,
        repeat_type=player_controls.RepeatType.NO_REPEAT,
        shuffle_on=False,
        loading_play_queue=False,
        is_muted=False,
        volume=100,
    )
    config = SimpleNamespace(
        state=state, offline_mode=False, chromecast_enabled=False, upnp_enabled=False
    )
    yield SimpleNamespace(widget=widget, config=config, state=state, details=details)
    widget.destroy()


def _queue_rows(widget: player_controls.PlayerControls) -> list:
    return [row[-1] for row in widget.play_queue_store]


def _playing_rows(widget: player_controls.PlayerControls) -> list:
    return [row[-1] for row in widget.play_queue_store if row[3]]


def test_long_play_queue_lists_only_a_window_around_the_current_song(long_queue):
    widget, state = long_queue.widget, long_queue.state
    widget.update(long_queue.config)
    assert _queue_rows(widget) == [f"s{i}" for i in range(250)]
    assert "20,000 songs" in widget.popover_label.get_text()
    assert "Showing 1–250" in widget.popover_label.get_text()
    assert long_queue.details.call_count == 250

    # The next song: the same window, only the playing mark moves.
    state.current_song_index = 1
    widget.update(long_queue.config)
    assert _playing_rows(widget) == ["s1"]
    assert long_queue.details.call_count == 250

    state.current_song_index = 12345
    widget.update(long_queue.config)
    assert widget.play_queue_window_start == 12250
    assert _queue_rows(widget) == [f"s{i}" for i in range(12250, 12500)]
    assert _playing_rows(widget) == ["s12345"]


def test_rows_of_a_long_play_queue_act_on_their_place_in_the_queue(long_queue, popover):
    widget, state = long_queue.widget, long_queue.state
    state.current_song_index = 12345
    widget.update(long_queue.config)

    clicked = Mock()
    widget.connect("song-clicked", clicked)
    widget.on_song_activated(None, Gtk.TreePath.new_from_indices([10]), None)
    _, index, queue, metadata = clicked.call_args.args
    assert index == 12260 and queue is state.play_queue
    assert metadata == {"no_reshuffle": True}

    removed = []
    widget.connect("songs-removed", lambda _, indices: removed.append(indices))
    path = Gtk.TreePath.new_from_indices([3])
    tree = Mock()
    tree.get_path_at_pos.return_value = (path, None, 0, 0)
    tree.get_selection.return_value.get_selected_rows.return_value = (None, [])
    widget.on_play_queue_button_press(tree, _event().button)
    args, kwargs = popover.call_args
    assert args[0] == ["s12253"]
    button, callback = kwargs["extra_menu_items"][0]
    callback(button)
    assert removed == [[12253]]


def test_reordering_the_listed_part_keeps_the_rest_of_a_long_queue(long_queue):
    widget, state = long_queue.widget, long_queue.state
    state.current_song_index = 12345
    widget.update(long_queue.config)
    changes = []
    widget.connect("refresh-window", lambda _, updates, force: changes.append(updates))

    # Drag the first listed song to after the second one: a row is inserted, then the
    # old one deleted.
    store = widget.play_queue_store
    store.insert(2, store[0][:])
    del store[0]

    queue = changes[-1]["play_queue"]
    assert len(queue) == 20000
    assert queue[12249:12253] == ("s12249", "s12251", "s12250", "s12252")
    assert queue[:12250] == state.play_queue[:12250]
    assert queue[12500:] == state.play_queue[12500:]
    assert changes[-1]["current_song_index"] == 12345


def test_queue_list_scrolls_to_the_playing_song(long_queue, monkeypatch: pytest.MonkeyPatch):
    widget, state = long_queue.widget, long_queue.state
    scroll = Mock()
    monkeypatch.setattr(widget.play_queue_list, "scroll_to_cell", scroll)

    widget.update(long_queue.config)
    assert widget.scroll_to_playing_button.get_sensitive()
    state.current_song_index = 12345
    widget.update(long_queue.config)
    widget.scroll_to_playing_button.clicked()
    path = scroll.call_args.args[0]
    assert path.get_indices() == [12345 - widget.play_queue_window_start]

    state.play_queue, state.current_song_index = (), -1
    widget.update(long_queue.config)
    assert not widget.scroll_to_playing_button.get_sensitive()
    scroll.reset_mock()
    widget.scroll_to_playing_song()
    scroll.assert_not_called()


def test_queue_covers_are_decoded_once_and_again_when_the_file_changes(
    tmp_path, monkeypatch: pytest.MonkeyPatch
):
    cover = tmp_path / "cover.png"
    GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 200, 100).savev(
        str(cover), "png", [], []
    )
    decoded = []
    decode = GdkPixbuf.Pixbuf.new_from_file_at_scale

    def counting(*args):
        decoded.append(args[0])
        return decode(*args)

    monkeypatch.setattr(GdkPixbuf.Pixbuf, "new_from_file_at_scale", counting)
    player_controls._play_queue_cover.cache_clear()

    first = player_controls.play_queue_cover(str(cover))
    assert (first.get_width(), first.get_height()) == (50, 25)
    # Drawing the row again (as scrolling does, over and over) reads nothing.
    assert all(player_controls.play_queue_cover(str(cover)) is first for _ in range(50))
    assert len(decoded) == 1

    os.utime(cover, (1, 1))  # replaced
    assert player_controls.play_queue_cover(str(cover)) is not first
    assert len(decoded) == 2

    assert player_controls.play_queue_cover(None) is None
    assert player_controls.play_queue_cover("") is None
    assert player_controls.play_queue_cover(str(tmp_path / "gone.png")) is None
    (tmp_path / "broken.png").write_text("not a picture")
    assert player_controls.play_queue_cover(str(tmp_path / "broken.png")) is None


def test_the_playing_song_is_highlighted_in_the_queue_list(long_queue):
    long_queue.widget.update(long_queue.config)
    view = long_queue.widget.create_play_queue_view()
    window = Gtk.OffscreenWindow()
    window.add(view)
    window.show_all()
    try:
        store = long_queue.widget.play_queue_store
        playing = [index for index, row in enumerate(store) if row[3]]
        assert len(playing) == 1
        for column in view.get_columns():
            (cell,) = column.get_cells()
            column.cell_set_cell_data(store, store.get_iter(playing[0]), False, False)
            highlight = cell.get_property("cell-background-rgba")
            # The way a selected row looks.
            _, selected = view.get_style_context().lookup_color("theme_selected_bg_color")
            assert cell.get_property("cell-background-set") and highlight.equal(selected)
            other = playing[0] - 1 if playing[0] else playing[0] + 1
            column.cell_set_cell_data(store, store.get_iter(other), False, False)
            assert not cell.get_property("cell-background-set")
    finally:
        window.destroy()


def test_clicking_the_only_selected_song_of_the_queue_unselects_it(long_queue):
    long_queue.widget.update(long_queue.config)
    view = long_queue.widget.create_play_queue_view()
    window = Gtk.OffscreenWindow()
    window.set_default_size(400, 600)
    window.add(view)
    window.show_all()
    while Gtk.events_pending():
        Gtk.main_iteration()
    selection = view.get_selection()
    try:

        def click(row, kind=Gdk.EventType.BUTTON_PRESS, state=0, release=True):
            area = view.get_cell_area(Gtk.TreePath.new_from_indices([row]), view.get_column(1))
            for event_type in (kind, Gdk.EventType.BUTTON_RELEASE)[: 2 if release else 1]:
                event = Gdk.Event.new(event_type)
                event.window = view.get_bin_window()
                event.button, event.x, event.y = 1, area.x + 5, area.y + 5
                event.state = state
                name = "release" if event_type == Gdk.EventType.BUTTON_RELEASE else "press"
                view.emit(f"button-{name}-event", event)

        def selected():
            return [path.get_indices()[0] for path in selection.get_selected_rows()[1]]

        selection.select_path(Gtk.TreePath.new_from_indices([3]))
        click(3)
        assert selected() == []

        # Not when it is double clicked (played) or one of several.
        selection.select_path(Gtk.TreePath.new_from_indices([3]))
        click(3, release=False)
        click(3, Gdk.EventType._2BUTTON_PRESS)
        assert selected() == [3]
        selection.select_path(Gtk.TreePath.new_from_indices([4]))
        click(3)
        assert 3 in selected()
    finally:
        window.destroy()
