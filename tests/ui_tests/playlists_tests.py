from datetime import datetime, timezone
from inspect import unwrap
from types import SimpleNamespace
from typing import Any, List
from unittest.mock import Mock, patch

import gi
import pytest

gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

from sublime_music.adapters.api_objects import sort_playlists
from sublime_music.adapters.subsonic.api_objects import Playlist
from sublime_music.config import AppConfiguration
from sublime_music.ui import playlists


@pytest.mark.parametrize(
    "order,reverse,expected",
    [
        ("name", False, ["2", "1", "3"]),
        ("name", True, ["3", "1", "2"]),
        ("created", False, ["1", "2", "3"]),
        ("created", True, ["2", "1", "3"]),
        ("changed", False, ["2", "1", "3"]),
        ("changed", True, ["1", "2", "3"]),
    ],
)
def test_playlist_sort(order: str, reverse: bool, expected: List[str]):
    data = [
        Playlist(id="1", name="beta", created=datetime(2020, 1, 1), changed=datetime(2022, 1, 1)),
        Playlist(
            id="2",
            name="Alpha",
            created=datetime(2021, 1, 1, tzinfo=timezone.utc),
            changed=datetime(2021, 1, 1),
        ),
        Playlist(id="3", name="gamma", created=None, changed=None),
    ]
    assert [p.id for p in sort_playlists(data, order, reverse)] == expected


@pytest.fixture
def panel():
    if not Gtk.init_check([])[0]:
        pytest.skip("GTK needs a display")
    widget = playlists.PlaylistsPanel()
    yield widget
    widget.destroy()


def test_list_refresh_requests_full_panel_refresh(panel: playlists.PlaylistsPanel):
    refresh = Mock()
    panel.connect("refresh-window", refresh)
    panel.playlist_list.list_refresh_button.clicked()
    assert refresh.call_args.args[1:] == ({}, True)


def test_full_panel_refresh_forces_list_and_selected_contents(panel: playlists.PlaylistsPanel):
    config = Mock(spec=AppConfiguration, state=SimpleNamespace(selected_playlist_id="2"))
    with (
        patch.object(panel.playlist_list, "update") as refresh_list,
        patch.object(panel.playlist_detail_panel, "update") as refresh_details,
    ):
        panel.update(config, force=True)
    refresh_list.assert_called_once_with(app_config=config, force=True)
    refresh_details.assert_called_once_with(config, force=True)


def test_sort_preserves_selection_and_does_not_emit_during_update(
    panel: playlists.PlaylistsPanel,
):
    widget = panel.playlist_list
    refresh = Mock()
    widget.connect("refresh-window", refresh)
    config = Mock(
        spec=AppConfiguration,
        state=SimpleNamespace(selected_playlist_id="2", playlist_sort="name_asc"),
        offline_mode=False,
    )
    data = [
        SimpleNamespace(id="1", name="Zeta", created=None, changed=None),
        SimpleNamespace(id="2", name="Alpha", created=None, changed=None),
    ]
    unwrap(widget.update_list)(widget, data, app_config=config)
    assert widget.playlists_store[0].playlist_id == "2"
    assert widget.list.get_selected_row().get_index() == 0
    widget.sort_combo.set_active_id("created_desc")
    assert refresh.call_args.args[1:] == ({"playlist_sort": "created_desc"}, False)
    config.state.playlist_sort = "created_desc"
    config.offline_mode = False
    with patch.object(widget, "update_list"):
        widget.update(config)
    assert refresh.call_count == 1


def test_playlist_songs_show_and_toggle_stars_and_show_ratings(monkeypatch: pytest.MonkeyPatch):
    from sublime_music.adapters import Result
    from sublime_music.ui.playlists import RATING_COLUMN, STAR_ICON_COLUMN, PlaylistDetailPanel

    manager = playlists.AdapterManager
    starred_calls = Mock(side_effect=lambda *a: Result(True))
    monkeypatch.setattr(manager, "set_song_starred", starred_calls)
    monkeypatch.setattr(manager, "can_set_song_starred", lambda: True)
    monkeypatch.setattr(manager, "can_get_song_rating", lambda: True)
    monkeypatch.setattr(playlists.util, "get_cached_status_icons", lambda ids: [""] * len(ids))
    monkeypatch.setattr(PlaylistDetailPanel, "_update_artwork", Mock())

    def song(id_: str, starred: object, rating: object) -> SimpleNamespace:
        return SimpleNamespace(
            id=id_, title=id_, album=None, artist=None, duration=None,
            starred=starred, user_rating=rating,
        )  # fmt: skip

    playlist = SimpleNamespace(
        id="p", name="P", comment=None, cover_art=None, songs=[song("a", object(), 4), song("b", None, None)],
    )  # fmt: skip
    panel = PlaylistDetailPanel()
    try:
        update = PlaylistDetailPanel.update_playlist_view.__wrapped__  # type: ignore
        update(panel, playlist, order_token=0)
        rows = [row[:] for row in panel.playlist_song_store]
        assert [r[STAR_ICON_COLUMN] for r in rows] == ["starred-symbolic", "non-starred-symbolic"]
        assert [r[RATING_COLUMN] for r in rows] == [playlists.util.format_rating(4), ""]
        assert [r[-1] for r in rows] == ["a", "b"]
        assert panel.star_column.get_visible() and panel.rating_column.get_visible()

        panel.toggle_song_starred(1)
        starred_calls.assert_called_once_with("b", True)
        assert panel.playlist_song_store[1][STAR_ICON_COLUMN] == "starred-symbolic"

        # Rated and unstarred elsewhere: shown on the next update of the same songs.
        playlist.songs[0].starred, playlist.songs[1].user_rating = None, 2
        update(panel, playlist, order_token=0)
        rows = [row[:] for row in panel.playlist_song_store]
        assert rows[0][STAR_ICON_COLUMN] == "non-starred-symbolic"
        assert rows[1][RATING_COLUMN] == playlists.util.format_rating(2)
    finally:
        panel.destroy()


def _cover_file(directory: Any, name: str, color: int, width: int = 60, height: int = 40) -> str:
    from gi.repository import GdkPixbuf

    pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, width, height)
    pixbuf.fill(color)
    filename = str(directory / f"{name}.png")
    pixbuf.savev(filename, "png", [], [])
    return filename


def _pixel(pixbuf: Any, x: int, y: int) -> tuple:
    offset = y * pixbuf.get_rowstride() + x * pixbuf.get_n_channels()
    return tuple(pixbuf.get_pixels()[offset : offset + 3])


def test_mosaic_tiles_the_covers(tmp_path: Any):
    from gi.repository import GdkPixbuf

    from sublime_music.ui.common import mosaic

    red = _cover_file(tmp_path, "red", 0xFF0000FF)
    green = _cover_file(tmp_path, "green", 0x00FF00FF, width=30, height=90)
    blue = _cover_file(tmp_path, "blue", 0x0000FFFF)
    not_an_image = tmp_path / "broken.png"
    not_an_image.write_text("nope")

    filename = mosaic.make_mosaic([red, str(not_an_image), green, blue])
    assert filename and mosaic.make_mosaic([red, str(not_an_image), green, blue]) == filename
    image = GdkPixbuf.Pixbuf.new_from_file(filename)
    assert (image.get_width(), image.get_height()) == (mosaic.MOSAIC_SIZE,) * 2
    quarter, far = mosaic.MOSAIC_SIZE // 4, mosaic.MOSAIC_SIZE * 3 // 4
    # Three covers: the first one is repeated diagonally.
    assert _pixel(image, quarter, quarter) == (255, 0, 0)
    assert _pixel(image, far, quarter) == (0, 255, 0)
    assert _pixel(image, quarter, far) == (0, 0, 255)
    assert _pixel(image, far, far) == (255, 0, 0)

    assert mosaic.make_mosaic([red, str(not_an_image)]) is None


def test_playlist_without_a_picture_gets_a_mosaic_of_its_covers(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
):
    from gi.repository import GLib

    from sublime_music.adapters import Result
    from sublime_music.ui.playlists import PlaylistDetailPanel

    files = {
        None: _cover_file(tmp_path, "placeholder", 0x808080FF),
        "c1": _cover_file(tmp_path, "c1", 0xFF0000FF),
        "c2": _cover_file(tmp_path, "c2", 0x00FF00FF),
    }
    covers = Mock(side_effect=lambda cover_id, *a, **k: Result(files.get(cover_id, files[None])))
    manager = playlists.AdapterManager
    monkeypatch.setattr(manager, "get_cover_art_uri", covers)
    monkeypatch.setattr(manager, "executor", SimpleNamespace(submit=lambda fn, *args: fn(*args)))
    # The real one asks the (unpatchable, bound at import) adapter function.
    monkeypatch.setattr(
        PlaylistDetailPanel,
        "update_playlist_artwork",
        lambda self, cover_id, **kwargs: self._show_artwork(files.get(cover_id, files[None])),
    )
    panel = PlaylistDetailPanel()
    shown: List[str] = []
    set_from_file = panel.playlist_artwork.set_from_file
    monkeypatch.setattr(
        panel.playlist_artwork, "set_from_file", lambda f: (shown.append(f), set_from_file(f))
    )
    # Showing sets the image and then its size, which sets the image again.
    monkeypatch.setattr(panel.playlist_artwork, "set_image_size", Mock())

    def songs(*cover_ids: object) -> list:
        return [SimpleNamespace(id=f"s{i}", cover_art=c) for i, c in enumerate(cover_ids)]

    def update(playlist: SimpleNamespace):
        panel._update_artwork(playlist, playlist.songs, panel.update_playlist_view_order_token)
        context = GLib.MainContext.default()
        while context.pending():
            context.iteration(False)

    try:
        mixed = SimpleNamespace(id="p", cover_art=None, songs=songs("c1", "c1", "c2", "gone"))
        update(mixed)
        assert len(shown) == 1 and "mosaic" in shown[0]
        calls = covers.call_count
        update(mixed)  # nothing is read or made again
        assert shown == [shown[0]] * 2 and covers.call_count == calls

        # One cover for all songs: that cover. None at all: the placeholder.
        update(SimpleNamespace(id="q", cover_art=None, songs=songs("c1", "c1")))
        assert shown[-1] == files["c1"]
        update(SimpleNamespace(id="r", cover_art=None, songs=[]))
        assert shown[-1] == files[None]
        # The server's own picture wins.
        update(SimpleNamespace(id="s", cover_art="c2", songs=songs("c1", "c2")))
        assert shown[-1] == files["c2"]
    finally:
        panel.destroy()
