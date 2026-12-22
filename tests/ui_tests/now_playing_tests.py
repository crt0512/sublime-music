import math
from concurrent.futures import Future
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import cairo
import gi
import pytest

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")

from gi.repository import Gdk, GLib, Gtk  # noqa: E402

from sublime_music.adapters import CacheMissError, Result, api_objects as API  # noqa: E402
from sublime_music.ui import (  # noqa: E402
    main,
    now_playing,
    scenes,
    visualizer as visualizers,
)


def _drain_events():
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)


def _settle(milliseconds=300):
    loop = GLib.MainLoop()
    GLib.timeout_add(milliseconds, loop.quit)
    loop.run()


def _song(id_="s1", title="Title"):
    return SimpleNamespace(
        id=id_,
        title=title,
        artist=SimpleNamespace(name="Artist"),
        album=SimpleNamespace(name="Album"),
        cover_art=None,
        duration=timedelta(seconds=100),
    )


def _config(song, progress=0.0, offline=False):
    state = SimpleNamespace(current_song=song, song_progress=timedelta(seconds=progress))
    return SimpleNamespace(offline_mode=offline, state=state)


def _pending_result(future):
    result = Result(None)
    result._future = future
    return result


def _lyrics(*lines, synced=True):
    return API.Lyrics(
        [
            API.LyricsLine(text, timedelta(seconds=10 * i) if synced else None)
            for i, text in enumerate(lines)
        ],
        synced,
    )


def _lines(panel):
    return [row.text for row in panel.lyrics_list.get_children()]


def _current(panel):
    return [
        row.text
        for row in panel.lyrics_list.get_children()
        if row.get_style_context().has_class("current")
    ]


@pytest.fixture
def lyrics(monkeypatch):
    """What the manager has for each song ID: lyrics, None, an exception or a Future."""
    available = {}
    requested = []

    def get_song_lyrics(song):
        requested.append(song.id)
        answer = available.get(song.id)
        if isinstance(answer, Future):
            return _pending_result(answer)
        if isinstance(answer, Exception):
            failed = Future()
            failed.set_exception(answer)
            return _pending_result(failed)
        done = Future()
        done.set_result(answer)
        return _pending_result(done)

    manager = now_playing.AdapterManager
    monkeypatch.setattr(manager, "can_get_song_lyrics", lambda: True)
    monkeypatch.setattr(manager, "get_song_lyrics", get_song_lyrics)
    monkeypatch.setattr(now_playing.NowPlayingPanel, "update_cover_art", Mock())
    return SimpleNamespace(available=available, requested=requested)


@pytest.fixture
def panel(lyrics):
    if not Gtk.init_check([])[0]:
        pytest.skip("GTK needs a display")
    widget = now_playing.NowPlayingPanel(Gtk.TreeView())
    window = Gtk.Window()
    window.add(widget)
    yield widget
    window.destroy()
    _drain_events()


def _show(panel):
    panel.get_toplevel().show_all()
    _drain_events()


def test_lyrics_are_only_loaded_while_the_view_shows_them(panel, lyrics):
    lyrics.available["s1"] = _lyrics("one", "two", synced=False)
    panel.update(_config(_song()))
    _drain_events()
    assert lyrics.requested == []  # the view isn't open

    _show(panel)
    assert lyrics.requested == ["s1"]
    assert _lines(panel) == ["one", "two"]
    assert not panel.lyrics_message.get_visible()
    assert panel.song_title.get_text() == "Title"

    # Updates for the same song don't ask again.
    panel.update(_config(_song(), progress=5))
    _drain_events()
    assert lyrics.requested == ["s1"]

    # Not while the queue is shown either; then on coming back to the lyrics.
    panel.pages.set_visible_child_name("queue")
    panel.update(_config(_song("s2")))
    _drain_events()
    assert lyrics.requested == ["s1"]
    panel.pages.set_visible_child_name("lyrics")
    _drain_events()
    assert lyrics.requested == ["s1", "s2"]


@pytest.mark.parametrize(
    "answer, message",
    [
        (None, "No lyrics were found for this song."),
        (API.Lyrics([API.LyricsLine("")]), "No lyrics were found for this song."),
        (CacheMissError(), "The lyrics are not available offline."),
        (RuntimeError("server"), "The lyrics could not be loaded."),
    ],
)
def test_missing_lyrics_say_why(panel, lyrics, answer, message):
    lyrics.available["s1"] = answer
    _show(panel)
    panel.update(_config(_song()))
    _drain_events()
    assert panel.lyrics_message.get_text() == message
    assert panel.lyrics_message.get_visible() and _lines(panel) == []


def test_lyrics_which_arrive_for_an_earlier_song_are_dropped(panel, lyrics):
    lyrics.available["s1"] = late = Future()
    lyrics.available["s2"] = _lyrics("second song", synced=False)
    _show(panel)
    panel.update(_config(_song("s1")))
    _drain_events()
    assert panel.lyrics_message.get_text() == "Loading the lyrics…"

    panel.update(_config(_song("s2")))
    _drain_events()
    late.set_result(_lyrics("first song", synced=False))
    _drain_events()
    assert _lines(panel) == ["second song"]


def test_synced_lyrics_mark_the_line_being_sung_and_seek_on_click(panel, lyrics):
    lyrics.available["s1"] = _lyrics("zero", "ten", "twenty")
    _show(panel)
    panel.update(_config(_song(), progress=12))
    _drain_events()
    assert _current(panel) == ["ten"]

    panel.update_progress(timedelta(seconds=19.5))
    assert _current(panel) == ["ten"]
    # A line is marked a moment before it starts, to have grown when it is sung.
    panel.update_progress(timedelta(seconds=19.9))
    assert _current(panel) == ["twenty"]
    panel.update_progress(timedelta(seconds=19.85))  # the player, a little behind
    assert _current(panel) == ["twenty"]
    panel.update_progress(timedelta(seconds=3))  # scrubbed back
    assert _current(panel) == ["zero"]

    seeks = Mock()
    panel.connect("seek", seeks)
    panel.lyrics_list.get_children()[1].activate()
    seeks.assert_called_once_with(panel, 10.0)


def test_synced_lyrics_go_on_between_what_the_player_tells(panel, lyrics):
    lyrics.available["s1"] = _lyrics("zero", "ten", "twenty")
    _show(panel)
    panel.update(_config(_song(), progress=12))
    _drain_events()

    panel.update_progress(timedelta(seconds=19.7))
    assert _current(panel) == ["ten"]
    _settle(250)  # the player says nothing, the song has got to about 19.95 though
    assert _current(panel) == ["twenty"]

    # Not for long, however: the song is paused when the player keeps saying nothing.
    panel.update_progress(timedelta(seconds=9.2))
    assert _current(panel) == ["zero"]
    _settle(900)
    assert _current(panel) == ["zero"]
    panel.update_progress(timedelta(seconds=9.2))  # (told again, as when paused)
    _settle(200)
    assert _current(panel) == ["zero"]

    # They only go on while they are seen.
    assert panel._lyrics_tick is not None
    panel.get_toplevel().hide()
    assert panel._lyrics_tick is None


def test_unsynced_lyrics_mark_no_line_and_do_not_seek(panel, lyrics):
    lyrics.available["s1"] = _lyrics("one", "two", synced=False)
    _show(panel)
    panel.update(_config(_song(), progress=50))
    panel.update_progress(timedelta(seconds=60))
    _drain_events()
    assert _current(panel) == []
    seeks = Mock()
    panel.connect("seek", seeks)
    panel.lyrics_list.get_children()[1].activate()
    seeks.assert_not_called()


def test_no_song_shows_nothing_is_playing(panel, lyrics):
    _show(panel)
    panel.update(_config(None))
    _drain_events()
    assert panel.song_title.get_text() == "Nothing is playing"
    assert lyrics.requested == [] and _lines(panel) == []


def test_the_line_being_sung_takes_no_other_room_than_the_others(panel, lyrics):
    lyrics.available["s1"] = _lyrics("zero", "ten")
    _show(panel)
    panel.update(_config(_song(), progress=0))
    _drain_events()
    sung, other = panel.lyrics_list.get_children()
    assert sung._faces.get_visible_child_name() == "sung"
    assert other._faces.get_visible_child_name() == "plain"
    assert sung._faces.get_homogeneous()  # as big as the sung line, sung or not
    _settle(now_playing.LYRICS_ZOOM_MS + 300)
    assert sung._zoom.value == 1.0

    panel.update_progress(timedelta(seconds=11))
    assert sung._faces.get_visible_child_name() == "plain"
    assert other._faces.get_visible_child_name() == "sung"
    if now_playing.animations_enabled():
        # Each starts as big as it was a moment ago, and zooms to its own size.
        assert sung._zoom.value == pytest.approx(now_playing.LYRICS_SUNG_ZOOM)
        assert other._zoom.value == pytest.approx(1 / now_playing.LYRICS_SUNG_ZOOM)
    _settle(now_playing.LYRICS_ZOOM_MS + 300)
    assert sung._zoom.value == other._zoom.value == 1.0


def test_lyrics_follow_the_song_but_not_right_after_scrolling_by_hand(panel, lyrics):
    lyrics.available["s1"] = _lyrics(*(f"line {i}" for i in range(60)))
    panel.get_toplevel().set_default_size(900, 400)
    _show(panel)
    panel.update(_config(_song(), progress=0))
    _settle()  # the lines are laid out with the next frame
    adjustment = panel.lyrics_scroll.get_vadjustment()
    assert adjustment.get_upper() > adjustment.get_page_size()
    # The first line is where the line being sung is kept, without scrolling (much).
    assert panel.lyrics_scroll_target() < 20

    panel.update_progress(timedelta(seconds=305))
    target = panel.lyrics_scroll_target()
    assert target > 0
    panel._scroll_to_current_line(animate=False)
    assert adjustment.get_value() == target

    panel._on_lyrics_scrolled_by_hand()
    adjustment.set_value(0)
    panel.update_progress(timedelta(seconds=405))
    panel._scroll_to_current_line(animate=False)
    assert adjustment.get_value() == 0  # left where it was scrolled to

    panel._lyrics_scrolled_by_hand_at -= now_playing.LYRICS_HANDS_OFF + 1
    panel._scroll_to_current_line(animate=False)
    assert adjustment.get_value() == panel.lyrics_scroll_target() > target


def test_sizes_follow_the_size_of_the_view(panel):
    panel._apply_layout(1.0, 280, 0, 0)
    assert panel.artwork.image_size == 280
    assert "font-size: 16px" in panel._style_provider.to_string()

    panel._apply_layout(1.5, 420, 0, 600)
    assert panel.artwork.image_size == 420
    assert panel.artwork.get_size_request() == (420, 420)
    assert panel.visualizer.get_size_request()[0] == 420
    assert "font-size: 24px" in panel._style_provider.to_string()
    # 600 wide lyrics: a plain line leaves the room it needs to be drawn as a sung one.
    assert "margin-left: 50px" in panel._style_provider.to_string()


class _Levels:
    def __init__(self):
        self.enabled = []
        self.levels = [1.0, 0.0]

    def set_visualizer_enabled(self, enabled, detailed=False):
        self.enabled.append((enabled, detailed) if detailed else enabled)

    def get_visualizer_levels(self):
        return self.levels


def test_visualizer_is_switched_in_the_view_and_measures_only_while_seen(panel):
    source = _Levels()
    changes = Mock()
    panel.connect("settings-changed", changes)
    panel.set_visualizer_source(source)
    _show(panel)
    visualizer = panel.visualizer
    assert not visualizer.get_visible() and not panel.visualizer_type.get_visible()
    assert source.enabled == []

    panel.visualizer_button.set_active(True)
    _drain_events()
    changes.assert_called_once_with(panel, {"visualizer_enabled": True})
    assert visualizer.get_visible() and panel.visualizer_type.get_visible()
    assert visualizer.running and source.enabled == [True]

    panel.visualizer_type.set_active_id("wave")
    changes.assert_called_with(panel, {"visualizer_type": "wave"})
    assert visualizer.kind == "wave"

    # What the settings say is shown, without reporting it as a change.
    changes.reset_mock()
    config = _config(_song())
    config.visualizer_enabled, config.visualizer_type = True, "blocks"
    panel.update(config)
    assert visualizer.kind == "blocks" and visualizer.enabled
    config.visualizer_type = "no such visualizer"
    panel.update(config)
    assert visualizer.kind == "bars"
    changes.assert_not_called()

    panel.get_toplevel().hide()
    _drain_events()
    assert not visualizer.running and source.enabled == [True, False]


def _settings(song=None, **settings):
    config = _config(song or _song())
    for name, value in settings.items():
        setattr(config, name, value)
    return config


def test_edge_visualizers_need_the_heavy_ones_enabled_and_measure_in_detail(panel):
    source = _Levels()
    panel.set_visualizer_source(source)
    _show(panel)

    def kinds():
        return [row[1] for row in panel.visualizer_type.get_model()]

    panel.update(_settings(visualizer_enabled=True, visualizer_type="edge-wave"))
    assert kinds() == ["bars", "mirror", "blocks", "wave", "aurora"]
    assert panel.visualizer.kind == "bars" and panel.visualizer.running
    assert not panel.edge_visualizer.get_visible()
    assert source.enabled == [True]

    panel.update(
        _settings(
            visualizer_enabled=True, visualizer_type="edge-wave", visualizer_heavy_enabled=True
        )
    )
    assert kinds()[5:8] == ["edge-bars", "edge-wave", "edge-mirror"]
    assert panel.visualizer_type.get_active_id() == "edge-wave"
    # The one along the edge takes the place of the one under the song.
    assert panel.edge_visualizer.kind == "edge-wave" and panel.edge_visualizer.running
    assert not panel.visualizer.get_visible() and not panel.visualizer.running
    assert source.enabled[-1] == (True, True)

    panel.update(_settings(visualizer_enabled=False, visualizer_heavy_enabled=True))
    assert not panel.edge_visualizer.running and source.enabled[-1] is False


def test_scenes_are_drawn_behind_the_view_instead_of_the_other_visualizers(panel):
    source = _Levels()
    panel.set_visualizer_source(source)
    _show(panel)
    heavy = dict(visualizer_enabled=True, visualizer_heavy_enabled=True)

    panel.update(_settings(visualizer_type="bubbles", **heavy))
    assert panel.scene.running and type(panel.scene.scene).__name__ == "Bubbles"
    assert not panel.visualizer.running and not panel.edge_visualizer.running
    assert source.enabled == [True]
    _settle(300)
    assert panel.scene.scene.bubbles  # the music made some

    panel.update(_settings(visualizer_type="ring", **heavy))
    assert type(panel.scene.scene).__name__ == "CoverRing"
    assert source.enabled[-1] == (True, True)  # the ring shows the bands in detail
    x, y, size = panel._cover_in_scene()
    assert size == panel.artwork.get_allocated_width() and x > 0 and y > 0

    panel.update(_settings(visualizer_type="bars", **heavy))
    assert not panel.scene.running and panel.visualizer.running

    # Without the heavy ones there is no scene.
    panel.update(_settings(visualizer_enabled=True, visualizer_type="bubbles"))
    assert not panel.scene.running and panel.visualizer.kind == "bars"


@pytest.mark.parametrize("kind", list(scenes.SCENES))
def test_every_scene_moves_and_draws(kind):
    import cairo
    from gi.repository import Gdk

    scene = scenes.SCENES[kind][1](seed=1)
    cover = (150.0, 150.0, 100.0)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 400, 300)
    context = cairo.Context(surface)
    quiet, loud = [0.1] * 16, [0.9] * 16
    # Some quiet, then a hit, and on for a while.
    for levels in [quiet] * 30 + [loud] * 30:
        scene.advance(levels, 1 / 60, 400, 300, cover)
    scene.draw(context, loud, 400, 300, cover, Gdk.RGBA(0.2, 0.4, 0.9, 1))
    assert any(surface.get_data())  # something was painted

    # With no music it comes to rest, or goes on by itself for ever.
    for _ in range(600):
        scene.advance([], 1 / 30, 400, 300, cover)
    assert scene.idle or kind in ("aurora", "warp")
    scene.draw(context, [], 400, 300, cover, Gdk.RGBA(0.2, 0.4, 0.9, 1))


def test_cover_moves_with_the_music_when_enabled_with_the_heavy_visualizers(panel):
    source = _Levels()
    panel.set_visualizer_source(source)
    _show(panel)
    panel.update(_settings(visualizer_cover_enabled=True))
    assert not panel.cover.running and source.enabled == []  # not without the heavy ones
    assert not panel.cover_motion_button.get_visible()

    panel.update(_settings(visualizer_heavy_enabled=True))
    assert panel.cover_motion_button.get_visible()
    assert not panel.cover_motion_button.get_active() and not panel.cover.running
    assert panel.cover_motion_button.image.get_mapped()

    heavy = dict(visualizer_cover_enabled=True, visualizer_heavy_enabled=True)
    panel.update(_settings(**heavy))
    assert panel.cover.running and source.enabled == [True]  # no visualizer needed
    assert panel.cover_motion_button.get_active()
    assert panel.cover.motion.effect == "pulse"
    _settle(200)
    assert panel.cover._drawn[0] < 1.0

    panel.update(_settings(visualizer_cover_effect="beat", **heavy))
    assert panel.cover.running and panel.cover.motion.effect == "beat"
    panel.update(_settings(visualizer_cover_effect="no such", **heavy))
    assert panel.cover.running and panel.cover.motion.effect == "pulse"

    # How far it bounces and how readily it shakes are settings, taken while it moves.
    motion = panel.cover.motion
    panel.update(_settings(visualizer_cover_bounciness=200, visualizer_cover_shakiness=0, **heavy))
    assert panel.cover.motion is motion
    assert (motion.bounciness, motion.shakiness) == (2.0, 0.0)

    # The button in the view switches it, which is saved.
    changes = Mock()
    panel.connect("settings-changed", changes)
    panel.cover_motion_button.set_active(False)
    changes.assert_called_once_with(panel, {"visualizer_cover_enabled": False})
    assert not panel.cover.running and panel.cover._drawn == (1.0, 0.0, 0.0, 0.0)
    assert source.enabled == [True, False]


def test_cover_bounciness_and_shake_sensitivity():
    def loudest(**tuning):
        motion = visualizers.CoverMotion("pulse", **tuning)
        smallest, furthest = 1.0, 0.0
        for step in range(240):
            motion.advance([min(1.0, step / 120) * 0.6] * 16, 1 / 60)
            smallest = min(smallest, motion.scale)
            furthest = max(furthest, abs(motion.x), abs(motion.y))
        return smallest, furthest

    # Music which is loud, but not so loud that the cover shakes by itself.
    assert loudest() == (pytest.approx(0.89, abs=0.01), 0.0)
    assert loudest(bounciness=2.0)[0] == pytest.approx(0.80, abs=0.01)
    assert loudest(bounciness=0.0)[0] == pytest.approx(0.98)
    assert loudest(bounciness=50.0)[0] == pytest.approx(0.48)  # never tiny
    assert loudest(shakiness=2.0)[1] > 0.5
    assert loudest(shakiness=0.0)[1] == 0.0
    # At its loudest it shakes, unless that is switched off.
    still = visualizers.CoverMotion("pulse", shakiness=0.0)
    for _ in range(60):
        still.advance([1.0] * 16, 1 / 60)
    assert still.intensity == 1.0 and (still.x, still.y, still.angle) == (0.0, 0.0, 0.0)


def test_sensitivity_is_for_the_visualizers_and_not_for_the_cover(panel):
    source = _Levels()
    source.levels = [0.2, 0.6]
    panel.set_visualizer_source(source)
    _show(panel)
    panel.update(_settings(visualizer_enabled=True, visualizer_sensitivity=200))
    assert panel.levels.levels() == [0.4, 1.0]
    assert panel.levels.raw_levels() == [0.2, 0.6]
    panel.update(_settings(visualizer_enabled=True, visualizer_sensitivity=50))
    assert panel.levels.levels() == [0.1, 0.3]
    panel.update(_settings(visualizer_enabled=True))
    assert panel.levels.levels() == [0.2, 0.6]


def test_the_cover_ring_turns_unless_told_not_to_and_colours_can_be_left_out(panel):
    from sublime_music.ui import scenes

    cover = (200.0, 150.0, 100.0)
    try:
        _show(panel)
        panel.update(_settings(visualizer_ring_rotates=False, visualizer_colorful=False))
        assert not scenes.options.ring_rotates and not scenes.options.colorful
        ring = scenes.CoverRing(seed=1)
        ring.advance([0.5] * 40, 1.0, 400, 300, cover)
        assert ring.turned == 0.0
        accent = Gdk.RGBA(1, 0, 0, 1)
        assert scenes.shifted(accent, 1 / 3) == scenes.shifted(accent, 0)

        panel.update(_settings())
        ring.advance([0.5] * 40, 1.0, 400, 300, cover)
        assert ring.turned == pytest.approx(0.15) and ring.idle

        # Told not to turn while turned: it turns back to where it started.
        panel.update(_settings(visualizer_ring_rotates=False))
        ring.advance([0.5] * 40, 0.05, 400, 300, cover)
        assert 0 < ring.turned < 0.15 and not ring.idle
        for _ in range(100):
            ring.advance([0.5] * 40, 0.05, 400, 300, cover)
        assert ring.turned == 0.0 and ring.idle

        # Split, nothing of it is drawn under the cover (where the title is).
        def drawn_below():
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 400, 300)
            ring.draw(cairo.Context(surface), [1.0] * 40, 400, 300, cover, accent)
            data, stride = surface.get_data(), surface.get_stride()
            return any(
                data[y * stride + x * 4 + 3] for y in range(210, 300) for x in range(190, 211)
            )

        assert drawn_below()
        panel.update(_settings(visualizer_ring_rotates=False, visualizer_ring_split=True))
        assert scenes.options.ring_split and not drawn_below()
        assert scenes.shifted(accent, 1 / 3) == (0.0, 1.0, 0.0)
    finally:
        scenes.options.ring_rotates = scenes.options.colorful = True
        scenes.options.ring_split = False


def test_song_details_are_shown_as_the_settings_say(panel):
    song = _song()
    song.year, song.suffix, song.bit_rate = 1999, "flac", 900
    _show(panel)
    panel.update(_settings(song))
    assert panel.artist_name.get_text() == "Artist" and panel.album_name.get_text() == "Album"
    assert panel.song_format.get_text() == "1999  •  FLAC  •  900 kbps"

    panel.update(_settings(song, now_playing_show_album=False, now_playing_show_bit_rate=False))
    assert panel.artist_name.get_visible() and not panel.album_name.get_visible()
    assert panel.song_format.get_text() == "1999  •  FLAC"

    panel.update(
        _settings(
            song,
            now_playing_show_year=False,
            now_playing_show_format=False,
            now_playing_show_bit_rate=False,
        )
    )
    assert panel.album_name.get_visible() and not panel.song_format.get_visible()


def test_cover_pulses_with_how_loud_it_is_and_shakes_when_it_is_intense():
    motion = visualizers.CoverMotion("pulse")
    sizes = []
    # Louder and louder: the cover grows with it, through many sizes.
    for step in range(120):
        motion.advance([step / 120] * 16, 1 / 60)
        sizes.append(round(motion.scale, 3))
    assert sizes == sorted(sizes) and len(set(sizes)) > 20
    assert sizes[0] < 0.92 and 0.97 < sizes[-1] < 1.0

    # At its loudest it shakes.
    moved = set()
    for _ in range(30):
        motion.advance([1.0] * 16, 1 / 60)
        moved.add((round(motion.x, 2), round(motion.y, 2), round(motion.angle, 4)))
    assert motion.intensity > 0.9 and len(moved) > 10
    assert all(abs(x) <= 5 and abs(y) <= 5 for x, y, _ in moved)

    # Quieter than it just was: smaller again, and still.
    for _ in range(120):
        motion.advance([0.4] * 16, 1 / 60)
    assert motion.scale < 0.95 and (motion.x, motion.y, motion.angle) == (0.0, 0.0, 0.0)

    for _ in range(300):
        motion.advance(None, 1 / 60)  # silence
    assert motion.scale == pytest.approx(1 - 0.02 - 0.09)


def test_cover_bounces_to_the_beats_it_finds():
    motion = visualizers.CoverMotion("beat")
    quiet, kick = [0.3] * 16, [0.9] * 4 + [0.3] * 12
    for _ in range(60):
        motion.advance(quiet, 1 / 60)
    assert motion.scale == pytest.approx(0.89)
    motion.advance(kick, 1 / 60)
    assert motion.scale == pytest.approx(0.98)
    sizes = []
    for _ in range(20):
        motion.advance(quiet, 1 / 60)
        sizes.append(motion.scale)
    assert sizes == sorted(sizes, reverse=True) and len(set(sizes)) == 20  # eases back
    assert (motion.x, motion.y, motion.angle) == (0.0, 0.0, 0.0)


def test_a_lyrics_line_is_only_as_wide_as_its_text(panel, lyrics):
    lyrics.available["s1"] = _lyrics("short", "a line which is quite a bit longer than that")
    panel.get_toplevel().set_default_size(1200, 500)
    _show(panel)
    panel.update(_config(_song(), progress=0))
    _settle()
    short, longer = panel.lyrics_list.get_children()
    available = panel.lyrics_list.get_allocated_width()
    assert short.get_allocated_width() < longer.get_allocated_width() < available
    # In the middle, both of them.
    for row in (short, longer):
        left = row.get_allocation().x
        assert abs(left - (available - row.get_allocated_width() - left)) <= 1

    # The line under the pointer is the one whose text is there, and only that takes
    # a click: beside it there is nothing.
    place = short.get_allocation()
    y = place.y + place.height / 2
    press = lambda x: panel._on_lyrics_button_press(panel.lyrics_list, SimpleNamespace(x=x, y=y))
    assert panel.lyrics_row_at(place.x + place.width / 2, y) is short
    assert not press(place.x + place.width / 2)  # goes on to the list: the line is played
    for beside in (place.x - 30, place.x + place.width + 30):
        assert panel.lyrics_row_at(beside, y) is None
        assert press(beside)  # stops here

    moved = lambda x: panel._on_lyrics_pointer_moved(panel.lyrics_list, SimpleNamespace(x=x, y=y))
    moved(place.x + 5)
    assert short.get_style_context().has_class("pointed")
    moved(place.x - 30)
    assert not short.get_style_context().has_class("pointed")

    # Lines without times can't be played from: none of them is pointed at.
    lyrics.available["s2"] = _lyrics("short", "longer than that", synced=False)
    panel.update(_config(_song("s2")))
    _settle()
    row = panel.lyrics_list.get_children()[0]
    place = row.get_allocation()
    assert panel.lyrics_row_at(place.x + 5, place.y + 5) is None


def test_beats_are_where_the_bass_jumps():
    beats = visualizers.BeatDetector()
    quiet, kick = [0.3] * 4 + [0.9] * 12, [0.8] * 4 + [0.1] * 12
    for _ in range(60):
        assert not beats.advance(quiet, 0.016)  # steady bass, loud treble: no beat
    assert beats.pulse == 0.0

    assert beats.advance(kick, 0.016)
    assert beats.pulse == 1.0
    assert not beats.advance(kick, 0.016)  # the same beat still
    assert 0.5 < beats.pulse < 1.0
    for _ in range(100):
        beats.advance(quiet, 0.016)
    assert beats.pulse < 0.01
    assert beats.advance(kick, 0.016)  # the next one
    assert not beats.advance(None, 0.016)  # silence


def test_levels_are_measured_only_while_wanted():
    source = _Levels()
    feed = visualizers.LevelsFeed()
    feed.want("strip", True)
    assert feed.levels() is None  # nothing to measure them yet
    feed.set_source(source)
    assert source.enabled == [True] and feed.levels() == [1.0, 0.0]

    feed.want("edge", True, detailed=True)
    feed.want("bounce", True)
    assert source.enabled == [True, (True, True)]
    feed.want("edge", False)
    assert source.enabled[-1] is True
    feed.want("strip", False)
    assert source.enabled[-1] is True  # the bounce still wants them
    feed.want("bounce", False)
    assert source.enabled[-1] is False and feed.levels() is None


def test_lyrics_without_times_scroll_along_with_the_song(panel, lyrics):
    lyrics.available["s1"] = _lyrics(*(f"line {i}" for i in range(60)), synced=False)
    panel.get_toplevel().set_default_size(900, 400)
    _show(panel)
    panel.update(_config(_song(), progress=0))
    _settle()
    adjustment = panel.lyrics_scroll.get_vadjustment()
    scrollable = adjustment.get_upper() - adjustment.get_page_size()
    assert scrollable > 0 and adjustment.get_value() == 0

    panel.update_progress(timedelta(seconds=1))  # of 100
    assert adjustment.get_value() == pytest.approx(scrollable / 100)
    assert panel.unsynced_lyrics_scroll_target() == pytest.approx(scrollable / 100)

    # Far away (after a seek): scrolled there, not jumped.
    panel.update_progress(timedelta(seconds=50))
    if now_playing.animations_enabled():
        assert panel._lyrics_scrolling.running
    _settle(now_playing.LYRICS_SCROLL_MS + 300)
    assert adjustment.get_value() == pytest.approx(scrollable / 2)

    # Not right after scrolling by hand, and not when switched off.
    panel._on_lyrics_scrolled_by_hand()
    panel.update_progress(timedelta(seconds=51))
    assert adjustment.get_value() == pytest.approx(scrollable / 2)
    panel._lyrics_scrolled_by_hand_at = None
    panel.update(_settings(now_playing_lyrics_follow=False))
    panel.update_progress(timedelta(seconds=52))
    assert adjustment.get_value() == pytest.approx(scrollable / 2)
    panel.update(_settings(now_playing_lyrics_follow=True))
    panel.update_progress(timedelta(seconds=52))
    assert adjustment.get_value() == pytest.approx(scrollable * 0.52)


def test_lyrics_size_and_zoom_settings(panel, lyrics):
    lyrics.available["s1"] = _lyrics("zero", "ten")
    _show(panel)
    panel.update(_config(_song(), progress=0))
    _settle()
    scale = panel._scale
    css = panel._style_provider.to_string()
    assert (
        f"font-size: {round(16 * scale)}px" in css and "font-size: 1.1" in css
    )  # 1.18em, as GTK prints it

    panel.update(_settings(now_playing_lyrics_size="huge", now_playing_lyrics_zoom=False))
    css = panel._style_provider.to_string()
    assert f"font-size: {round(16 * 1.6 * scale)}px" in css
    assert "font-size: 1em" in css  # the line being sung is only bold
    assert all(row.zoom == 1.0 for row in panel.lyrics_list.get_children())

    panel.update(_settings(now_playing_lyrics_size="no such size"))
    assert f"font-size: {round(16 * scale)}px" in panel._style_provider.to_string()


def test_visualizer_rises_fast_and_falls_slowly(panel):
    visualizer = panel.visualizer
    assert visualizer.advance([1.0, 0.0], 0.1)
    assert visualizer._levels == [1.0, 0.0]
    assert visualizer.advance(None, 0.1)  # silence
    assert 0.5 < visualizer._levels[0] < 1.0
    assert visualizer._peaks[0] > visualizer._levels[0]
    for _ in range(100):
        visualizer.advance(None, 0.1)
    assert visualizer._levels == [0.0, 0.0] and visualizer._peaks == [0.0, 0.0]
    assert not visualizer.advance(None, 0.1)  # nothing to redraw


@pytest.mark.parametrize("kind", list(visualizers.visualizer_types(heavy=True)))
def test_every_visualizer_draws(panel, kind):
    import cairo

    visualizer = panel.visualizer
    visualizer.set_size_request(200, 60)
    visualizer.set_enabled(True)
    _show(panel)
    visualizer.set_kind(kind)
    visualizer.advance([0.2, 0.9, 0.5, 0.0], 0.1)
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 200, 60)
    visualizer.draw(cairo.Context(surface))
    assert any(surface.get_data())  # something was painted


def test_animation_moves_to_its_target(panel):
    values = []
    animation = now_playing.Animation(panel, 100, values.append)
    animation.move_to(5.0)  # not on screen: no animation
    assert values == [5.0] and not animation.running

    _show(panel)
    animation.move_to(1.0)
    if animation.running:  # unless animations are switched off
        _settle(600)
    assert values[-1] == 1.0 and not animation.running
    assert all(1.0 <= value <= 5.0 for value in values)


@pytest.fixture
def window(lyrics):
    if not Gtk.init_check([])[0]:
        pytest.skip("GTK needs a display")
    widget = main.MainWindow()
    widget.show_all()
    yield widget
    widget.destroy()
    _drain_events()


def test_cover_click_opens_the_view_and_a_tab_or_the_back_button_leaves_it(window):
    arrow = window.player_controls.album_art_arrow
    assert not window.now_playing_shown
    assert arrow.get_icon_name()[0] == "chevron-up-symbolic"
    window.player_controls.emit("now-playing-toggled")
    assert window.now_playing_shown
    assert arrow.get_icon_name()[0] == "chevron-down-symbolic"
    window.player_controls.emit("now-playing-toggled")
    assert not window.now_playing_shown
    assert arrow.get_icon_name()[0] == "chevron-up-symbolic"

    window.toggle_now_playing()
    window.now_playing_panel.emit("close")
    assert not window.now_playing_shown

    window.toggle_now_playing()
    window._on_tab_button_release()
    assert not window.now_playing_shown


@pytest.mark.parametrize(
    "action, tab",
    [
        ("on_go_to_album", "albums"),
        ("on_go_to_artist", "artists"),
        ("on_go_to_playlist", "playlists"),
        ("browse_to", "browse"),
    ],
)
def test_going_to_an_album_or_artist_leaves_the_view(window, action, tab):
    from sublime_music.app import SublimeMusicApp
    from sublime_music.ui.albums import AlbumSearchQuery

    state = SimpleNamespace(
        current_tab="songs",
        current_album_search_query=AlbumSearchQuery(AlbumSearchQuery.Type.RANDOM),
        album_navigation_token=0,
    )
    app = SimpleNamespace(
        window=window,
        app_config=SimpleNamespace(state=state, go_to_album_fallback_sort="NEWEST"),
        update_window=Mock(),
    )
    app._leave_now_playing = lambda: SublimeMusicApp._leave_now_playing(app)
    window.toggle_now_playing()
    assert window.now_playing_shown

    # (As "Go to album" in the menu of the playing song or of one in the queue does.)
    getattr(SublimeMusicApp, action)(app, None, GLib.Variant("s", "id1"))
    assert not window.now_playing_shown
    assert state.current_tab == tab
    app.update_window.assert_called_once_with()


def test_the_view_is_only_there_while_it_is_open(window):
    panel = window.now_playing_panel
    assert not panel.get_visible()  # show_all() on the window does not open it
    window.toggle_now_playing()
    assert panel.get_visible() and panel.get_mapped()
    window.toggle_now_playing()
    window.content._animation.jump_to(0.0)  # as when it has slid down
    assert not panel.get_visible()
    # It does not set the smallest size of the window.
    assert window.content.get_preferred_width()[0] == window.stack.get_preferred_width()[0]


def test_visualizer_settings_of_the_view_are_saved(window):
    refreshes = Mock()
    window.connect("refresh-window", refreshes)
    window.toggle_now_playing()
    window.now_playing_panel.visualizer_button.set_active(True)
    refreshes.assert_called_once_with(
        window, {"__settings__": {"visualizer_enabled": True}}, False
    )


def test_clicking_a_lyrics_line_seeks_through_the_player_controls(window):
    scrubs = Mock()
    window.player_controls.connect("song-scrub", scrubs)
    window.player_controls.update_scrubber(timedelta(0), timedelta(seconds=200), None)
    window.now_playing_panel.emit("seek", 50.0)
    scrubs.assert_called_once_with(window.player_controls, 25.0)


def test_playback_progress_reaches_the_view(window, lyrics):
    lyrics.available["s1"] = _lyrics("zero", "ten")
    window.toggle_now_playing()
    window.now_playing_panel.update(_config(_song()))
    _drain_events()
    window.player_controls.update_scrubber(timedelta(seconds=11), timedelta(seconds=100), None)
    assert _current(window.now_playing_panel) == ["ten"]


def test_about_shows_the_version(window):
    from sublime_music import __version__

    about = window._show_about()
    try:
        assert about.get_version() == __version__
        assert about.get_program_name() == "Sublime Music (Plus)"
        assert about.get_license_type() == Gtk.License.GPL_3_0
    finally:
        about.destroy()


def _hovered(controls):
    return [
        widget.get_style_context().has_class("hovered")
        for widget in (controls.album_art.image, controls.album_art_arrow)
    ]


def test_hovering_the_cover_greys_it_and_shows_the_arrow(window):
    controls = window.player_controls
    button = controls.album_art_button
    inside, outside = SimpleNamespace(x=5.0, y=5.0), SimpleNamespace(x=-3.0, y=5.0)
    assert _hovered(controls) == [False, False]

    controls._on_album_art_hover(button, inside, True)
    assert _hovered(controls) == [True, True]
    # "Leaving" with the pointer still on the cover (a click's grab, a tooltip) isn't.
    controls._on_album_art_hover(button, inside, False)
    assert _hovered(controls) == [True, True]
    controls._on_album_art_hover(button, outside, False)
    assert _hovered(controls) == [False, False]


def test_every_click_released_on_the_cover_toggles_the_view(window):
    controls = window.player_controls
    button = controls.album_art_button

    def release(x, mouse_button=1):
        return controls._on_album_art_button_release(
            button, SimpleNamespace(button=mouse_button, x=x, y=5.0)
        )

    assert release(5.0) and window.now_playing_shown
    assert release(5.0) and not window.now_playing_shown
    # Not the other buttons, and not when the pointer was moved off the cover.
    assert not release(5.0, mouse_button=3) and not window.now_playing_shown
    assert not release(-20.0) and not window.now_playing_shown


def test_cover_and_text_sizes_are_settings(panel):
    panel.get_toplevel().resize(1440, 840)
    _show(panel)
    panel.update(_settings())
    _settle()
    normal = panel.artwork.get_size_request()[0]

    def font(selector):
        css = panel._style_provider.to_string()
        start = css.index(selector + " {")
        return css[start : css.index("}", start)].split("font-size:")[1].strip(" ;\n")

    title, lyrics = font("#now-playing-title"), font("#now-playing-lyrics .lyrics-line")
    panel.update(_settings(now_playing_cover_size=50, now_playing_text_size=200))
    _settle()
    assert panel.artwork.get_size_request()[0] == pytest.approx(normal / 2, abs=10)
    assert int(font("#now-playing-title")[:-2]) == pytest.approx(int(title[:-2]) * 2, abs=1)
    assert font("#now-playing-lyrics .lyrics-line") == lyrics  # these have their own size

    # Bigger only as far as it fits.
    panel.update(_settings(now_playing_cover_size=200))
    _settle()
    size = panel.artwork.get_size_request()[0]
    assert normal < size < panel.get_allocated_height()


def test_the_cover_moves_down_for_the_cover_ring_and_the_ring_has_styles(panel):
    from sublime_music.ui import scenes

    panel.set_visualizer_source(_Levels())
    panel.get_toplevel().resize(1440, 840)
    _show(panel)
    ring = dict(visualizer_enabled=True, visualizer_heavy_enabled=True, visualizer_type="ring")
    try:
        panel.update(_settings(**ring))
        _settle()
        assert panel.song_box.get_margin_top() == 20
        top = panel.artwork.translate_coordinates(panel, 0, 0)[1]

        panel.update(_settings(visualizer_ring_cover_shift=100, **ring))
        _settle()
        moved = panel.artwork.translate_coordinates(panel, 0, 0)[1]
        assert moved > top + 10
        # All the way: what is under the cover ends where the view does.
        body = panel.song_box.get_parent()
        bottom = panel.song_box.translate_coordinates(body, 0, 0)[1]
        bottom += panel.song_box.get_allocated_height() + 20
        assert bottom == pytest.approx(body.get_allocated_height(), abs=2)

        panel.update(_settings(visualizer_ring_cover_shift=50, **ring))
        _settle()
        assert top < panel.artwork.translate_coordinates(panel, 0, 0)[1] < moved

        # Only for the ring.
        ripples = {**ring, "visualizer_type": "ripples"}
        panel.update(_settings(visualizer_ring_cover_shift=100, **ripples))
        _settle()
        assert panel.song_box.get_margin_top() == 20

        cover, accent = (200.0, 150.0, 100.0), Gdk.RGBA(0.2, 0.4, 0.9, 1)
        drawn = {}
        for style in list(scenes.RING_STYLES) + ["no such"]:
            panel.update(_settings(visualizer_ring_style=style, **ring))
            for split in (False, True):
                scenes.options.ring_split = split
                surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 400, 300)
                scenes.CoverRing(seed=1).draw(
                    cairo.Context(surface), [0.2, 0.9, 0.5, 0.7] * 10, 400, 300, cover, accent
                )
                drawn[style, split] = bytes(surface.get_data())
                assert any(drawn[style, split])
                # Split, nothing is under the cover.
                stride = surface.get_stride()
                below = any(
                    drawn[style, split][y * stride + x * 4 + 3]
                    for y in range(215, 300)
                    for x in range(190, 211)
                )
                assert below != split
        assert list(scenes.RING_STYLES) == ["rays", "wave", "dots"]
        assert len({drawn[style, False] for style in scenes.RING_STYLES}) == 3
        assert drawn["no such", False] == drawn["rays", False]
    finally:
        scenes.options.ring_style, scenes.options.ring_split = "rays", False


def test_the_queue_follows_the_song_which_is_playing(panel):
    shown = Mock()
    panel.on_queue_shown = shown
    _show(panel)
    panel.update(_config(_song("s1")))
    shown.assert_not_called()  # the lyrics are shown

    panel.pages.set_visible_child_name("queue")
    shown.reset_mock()
    panel.update(_config(_song("s1")))
    shown.assert_not_called()  # still the same song
    panel.update(_config(_song("s2")))
    shown.assert_called_once_with()


def test_the_song_page_shows_the_song_alone_in_the_middle(panel):
    panel.get_toplevel().resize(1200, 700)
    _show(panel)
    panel.update(_settings(now_playing_center_without_lyrics=False))
    _settle()

    def middle():
        x = panel.artwork.translate_coordinates(panel, 0, 0)[0]
        return x + panel.artwork.get_allocated_width() / 2

    width = panel.get_allocated_width()
    assert middle() == pytest.approx(width / 4, abs=12)  # in its half

    titles = [panel.pages.child_get_property(page, "title") for page in panel.pages]
    assert titles == ["Song", "Lyrics", "Queue"]
    assert panel.pages.get_visible_child_name() == "lyrics"  # still what it opens with
    panel.pages.set_visible_child_name("song")
    _settle(150)
    assert width / 4 + 12 < middle() < width / 2 - 2  # on its way: it slides
    _settle(600)
    assert middle() == pytest.approx(width / 2, abs=1)

    panel.pages.set_visible_child_name("queue")
    _settle(800)
    assert middle() == pytest.approx(width / 4, abs=12)


def test_the_cover_ring_is_upright_and_need_not_be_mirrored():
    from sublime_music.ui import scenes

    cover, accent = (200.0, 200.0, 100.0), Gdk.RGBA(0.2, 0.4, 0.9, 1)
    levels = [index / 40 for index in range(40)]

    def columns(**options):
        """How much is drawn in every column of pixels."""
        for name, value in options.items():
            setattr(scenes.options, name, value)
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 400, 400)
        scenes.CoverRing(seed=1).draw(cairo.Context(surface), levels, 400, 400, cover, accent)
        data, stride = bytes(surface.get_data()), surface.get_stride()
        return [sum(data[y * stride + x * 4 + 3] for y in range(400)) for x in range(400)]

    def lopsided(drawn):
        # How much the left half differs from the right one, of all that is drawn.
        return sum(abs(a - b) for a, b in zip(drawn, drawn[::-1])) / (2 * sum(drawn))

    try:
        for style in scenes.RING_STYLES:
            for split in (False, True):
                # Mirrored, the left is like the right: the ring is not askew.
                drawn = columns(ring_style=style, ring_split=split, ring_mirrored=True)
                assert lopsided(drawn) < 0.02, (style, split)
                # Not mirrored, the bass is on one side and the treble on the other.
                drawn = columns(ring_style=style, ring_split=split, ring_mirrored=False)
                assert lopsided(drawn) > 0.1, (style, split)
    finally:
        scenes.options.ring_style, scenes.options.ring_split = "rays", False
        scenes.options.ring_mirrored = True


def test_a_song_without_lyrics_moves_to_the_middle_of_the_lyrics_page(panel, lyrics):
    lyrics.available["has"] = _lyrics("one", "two")
    panel.get_toplevel().resize(1200, 700)
    _show(panel)

    def middle():
        x = panel.artwork.translate_coordinates(panel, 0, 0)[0]
        return x + panel.artwork.get_allocated_width() / 2

    width = panel.get_allocated_width()
    panel.update(_config(_song("none")))
    _settle(800)
    assert middle() == pytest.approx(width / 2, abs=1)
    assert panel.lyrics_message.get_opacity() == 0  # no need to say that there are none

    panel.update(_config(_song("has")))  # slides back for the lyrics
    _settle(800)
    assert middle() == pytest.approx(width / 4, abs=12) and _lines(panel) == ["one", "two"]

    # Unless the settings say that it stays where it is.
    panel.update(_settings(_song("none"), now_playing_center_without_lyrics=False))
    _settle(800)
    assert middle() == pytest.approx(width / 4, abs=12)
    assert panel.lyrics_message.get_opacity() == 1
    assert panel.lyrics_message.get_text() == "No lyrics were found for this song."


def test_scenes_are_drawn_behind_the_buttons_at_the_top_too(panel):
    panel.set_visualizer_source(_Levels())
    _show(panel)
    panel.update(
        _settings(visualizer_enabled=True, visualizer_heavy_enabled=True, visualizer_type="ring")
    )
    _settle()
    assert panel.scene.get_allocated_height() == panel.get_allocated_height()
    assert panel.scene.translate_coordinates(panel, 0, 0) == (0, 0)
    # The cover is found in it where it is.
    x, y, size = panel._cover_in_scene()
    top = panel.artwork.translate_coordinates(panel, 0, 0)[1]
    assert y == pytest.approx(top + size / 2, abs=1)


def test_the_cover_ring_can_show_more_bands_than_are_measured(panel):
    from sublime_music.ui import scenes

    assert scenes.denser([0.0, 1.0, 0.0], 2) == [0.0, 0.4, 0.8, 0.8, 0.4, 0.0]
    assert scenes.denser([0.5, 1.0], 1) == [0.5, 1.0] and scenes.denser([], 3) == []
    _show(panel)
    try:
        panel.update(_settings(visualizer_ring_density=300))
        assert scenes.options.ring_density == 3.0
        surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 400, 400)
        scenes.CoverRing(seed=1).draw(
            cairo.Context(surface),
            [0.5] * 40,
            400,
            400,
            (200.0, 200.0, 100.0),
            Gdk.RGBA(0, 0, 1, 1),
        )
        assert any(bytes(surface.get_data()))
        panel.update(_settings())
        assert scenes.options.ring_density == 1.0
    finally:
        scenes.options.ring_density = 1.0


def test_cover_can_pulse_with_the_volume_instead_of_the_bass():
    def intensity(effect, levels):
        motion = visualizers.CoverMotion(effect)
        for _ in range(120):
            motion.advance(levels, 1 / 60)
        return motion.intensity

    bass_only = [1.0] * 3 + [0.0] * 13
    treble_only = [0.0] * 3 + [0.8] * 13
    assert intensity("pulse", bass_only) > 0.8 > 0.3 > intensity("volume", bass_only)
    assert intensity("volume", treble_only) > 0.8 > intensity("pulse", treble_only)
    # Loud all over, both are at their most (and shake).
    assert intensity("pulse", [1.0] * 16) == intensity("volume", [1.0] * 16) == 1.0
    assert list(visualizers.COVER_EFFECTS) == ["pulse", "volume", "beat"]


def test_the_kind_of_visualizer_is_chosen_in_a_popover(panel):
    source = _Levels()
    panel.set_visualizer_source(source)
    _show(panel)
    panel.update(_settings(visualizer_enabled=True, visualizer_heavy_enabled=True))
    chooser = panel.visualizer_type
    assert isinstance(chooser, Gtk.MenuButton) and chooser.get_popover() is chooser.popover
    assert chooser._label.get_text() == "Bars"
    rows = chooser._list.get_children()
    assert [row.choice for row in rows] == [id_ for _, id_ in chooser.get_model()]
    assert [row.check.get_opacity() for row in rows[:2]] == [1.0, 0.0]

    changes = Mock()
    panel.connect("settings-changed", changes)
    chooser.popover.popup()
    aurora = next(row for row in rows if row.choice == "aurora")
    chooser._list.emit("row-activated", aurora)
    changes.assert_called_once_with(panel, {"visualizer_type": "aurora"})
    assert chooser.get_active_id() == "aurora" and chooser._label.get_text() == "Aurora"
    assert aurora.check.get_opacity() == 1.0 and rows[0].check.get_opacity() == 0.0
    assert panel.scene.enabled

    # Choosing what is chosen, or what is not there, changes nothing.
    changes.reset_mock()
    chooser._list.emit("row-activated", aurora)
    assert not chooser.set_active_id("no such")
    changes.assert_not_called()
    assert chooser.get_active_id() == "aurora"


def test_ripples_make_a_ring_for_every_hit_of_a_fast_burst():
    from sublime_music.ui import scenes

    cover = (200.0, 150.0, 100.0)
    quiet, hit = [0.1] * 16, [1.0] * 3 + [0.1] * 13

    def rings(hits_per_second, canvas_smoothing):
        """Two seconds of hits, each one frame long, drawn at 60 frames a second."""
        ripples = scenes.Ripples(seed=1)
        shown = list(quiet)
        every = round(60 / hits_per_second)
        made = 0
        for frame in range(120):
            heard = hit if frame % every == 1 else quiet  # (the first one is quiet)
            # What the canvas gives a scene: up fast, down slowly.
            shown = [
                level + (wanted - level) * 0.5 if wanted > level else max(wanted, level - 0.03)
                for level, wanted in zip(shown, heard)
            ]
            ripples.heard = heard if not canvas_smoothing else None
            before = len(ripples.rings)
            ripples.advance(shown, 1 / 60, 400, 300, cover)
            made += len(ripples.rings) > before
        return made

    # Twelve hits a second (sixteenth notes at 180 bpm): a ring for every one of them.
    assert rings(12, canvas_smoothing=False) == 24
    assert rings(4, canvas_smoothing=False) == 8
    # (From the evened out levels, which is what it went by before, most are missed.)
    assert rings(12, canvas_smoothing=True) < 12
    # Bass which stays loud is one hit, not many.
    ripples = scenes.Ripples(seed=1)
    ripples.heard = quiet
    ripples.advance(quiet, 1 / 60, 400, 300, cover)
    for _ in range(120):
        ripples.heard = hit
        ripples.advance(hit, 1 / 60, 400, 300, cover)
    assert len(ripples.rings) == 1


@pytest.mark.parametrize(
    "screen_hz, limit, expected",
    [(60, 60, 60), (60, 30, 30), (144, 60, 60), (144, 360, 144), (60, 24, 24), (240, 100, 100)],
)
def test_visualizers_move_no_more_often_than_the_frame_limit(screen_hz, limit, expected):
    feed = visualizers.LevelsFeed()
    feed.fps = limit
    frames = visualizers.FrameLimit(feed)
    # Ten seconds of frames which, as they do, come a little early or late.
    taken = sum(
        frames.take(int(frame * 1e6 / screen_hz + (137 * frame) % 400 - 200))
        for frame in range(screen_hz * 10)
    )
    assert taken / 10 == pytest.approx(expected, rel=0.04)


def test_aurora_is_one_of_the_kinds_for_everyone_and_moves_as_often_as_the_rest(panel):
    assert "aurora" in visualizers.visualizer_types(heavy=False)
    assert "ripples" not in visualizers.visualizer_types(heavy=False)
    assert list(visualizers.visualizer_types(heavy=True))[:5] == [
        "bars",
        "mirror",
        "blocks",
        "wave",
        "aurora",
    ]

    # It is light because the view around it is drawn with less work, not because it
    # moves less often: only the limit of the settings says how often.
    panel.set_visualizer_source(_Levels())
    _show(panel)
    panel.update(_settings(visualizer_enabled=True, visualizer_type="aurora"))
    assert panel.scene.kind == "aurora" and panel.scene.running
    steps = []
    step = panel.scene._step
    panel.scene._step = lambda *args: steps.append(1) or step(*args)
    _settle(1000)
    assert len(steps) >= 40


def test_aurora_looks_the_same_painted_only_where_its_lights_reach():
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 480, 320)
    context = cairo.Context(surface)
    levels = [0.2 + 0.05 * band for band in range(16)]
    scene = scenes.Aurora(seed=1)
    scene.advance(levels, 2.5, 480, 320, (120.0, 160.0, 100.0))
    scene.draw(context, levels, 480, 320, (120.0, 160.0, 100.0), Gdk.RGBA(0.2, 0.4, 0.9, 1))
    drawn = bytes(surface.get_data())
    small = scene._surface
    assert (small.get_width(), small.get_height()) == (60, 40)

    # The same lights, each painted over all of the small picture.
    reference = cairo.ImageSurface(cairo.FORMAT_ARGB32, 60, 40)
    whole = cairo.Context(reference)
    for light in range(5):
        mine = levels[light * 3 : (light + 1) * 3]
        level = sum(mine) / len(mine)
        x = 60 * (0.5 + 0.42 * math.sin(2.5 * (0.11 + 0.03 * light) + light * 2.1))
        y = 40 * (0.5 + 0.38 * math.cos(2.5 * (0.09 + 0.02 * light) + light))
        red, green, blue = scenes.shifted(Gdk.RGBA(0.2, 0.4, 0.9, 1), light / 5 * 0.6 + 0.025)
        glow = cairo.RadialGradient(x, y, 0, x, y, 40 * (0.25 + 0.55 * level))
        glow.add_color_stop_rgba(0, red, green, blue, 0.12 + 0.5 * level)
        glow.add_color_stop_rgba(1, red, green, blue, 0)
        whole.set_source(glow)
        whole.paint()
    assert bytes(small.get_data()) == bytes(reference.get_data())

    # The small picture is kept for the next frame, and that one starts empty.
    scene.draw(context, levels, 480, 320, (120.0, 160.0, 100.0), Gdk.RGBA(0.2, 0.4, 0.9, 1))
    assert scene._surface is small and bytes(small.get_data()) == bytes(reference.get_data())
    assert any(drawn)


def test_the_colours_of_the_scenes_are_worked_out_once():
    accent = Gdk.RGBA(0.2, 0.4, 0.9, 1)
    scenes._shifted.cache_clear()
    tint = scenes.tints(accent)
    assert tint(0.1) == scenes.shifted(accent, 0.1) == tint(0.1)
    assert scenes._shifted.cache_info().misses == 1
    scenes.options.colorful = False
    try:
        assert scenes.tints(accent)(0.1) == scenes.shifted(accent, 0.0)
    finally:
        scenes.options.colorful = True


def test_the_row_of_buttons_is_not_drawn_again_for_every_frame_of_a_scene(panel):
    panel.set_visualizer_source(_Levels())
    _show(panel)
    panel.update(_settings(visualizer_enabled=True, visualizer_type="aurora"))
    top = panel.visualizer_button.get_parent().get_parent()
    assert isinstance(top, now_playing.Still)
    assert panel.visualizer_button in top._watched and panel.visualizer_type in top._watched
    draws = []
    panel.visualizer_button.connect("draw", lambda *_: draws.append(1) and False)

    # Once what was shown has settled, a picture of the row is shown: the scene behind
    # it goes on moving, the buttons are drawn for the picture and then no more.
    _settle(600)  # (the view finds its size)
    top._live_until = 0.0
    _settle(400)
    assert panel.scene.running and top._picture is not None
    draws.clear()
    _settle(400)
    assert not draws

    # Anything which makes a button look different throws the picture away, and the
    # row is drawn as usual for a while (it may fade from one look to the other).
    panel.visualizer_button.set_state_flags(Gtk.StateFlags.PRELIGHT, False)
    assert top._picture is None
    _settle(300)
    assert len(draws) > 3 and top._picture is None
    top._live_until = 0.0
    _settle(300)
    assert top._picture is not None

    # So do another text on one of them, and a button that comes or goes.
    panel.visualizer_type.set_active_id("wave")
    assert top._picture is None
    top._live_until = 0.0
    panel.cover_motion_button.show()
    assert top._picture is None and top._live_until > 0


def test_the_tabs_are_not_drawn_while_the_view_covers_them():
    if not Gtk.init_check([])[0]:
        pytest.skip("GTK needs a display")
    content, panel = Gtk.Label(label="tabs"), Gtk.Label(label="panel")
    slider = now_playing.SlideUpOverlay(content, panel, 100)
    window = Gtk.Window()
    window.add(slider)
    window.show_all()
    _drain_events()
    draws = []
    content.connect_after("draw", lambda *_: draws.append(1) and False)

    def redraw():
        draws.clear()
        slider.queue_draw()
        _settle(100)
        return len(draws)

    try:
        assert not slider.covers_content and redraw()
        slider.show_panel(True)
        assert not slider.covers_content  # on its way up
        _settle(400)
        assert slider.covers_content and not redraw()
        slider.show_panel(False)
        assert not slider.covers_content and redraw()
        _settle(400)
        assert not slider.covers_content and redraw()
    finally:
        window.destroy()


def test_the_frame_limit_is_a_setting_for_the_visualizers_and_the_cover(panel):
    source = _Levels()
    panel.set_visualizer_source(source)
    _show(panel)
    assert panel.levels.fps == 60
    heavy = dict(
        visualizer_enabled=True, visualizer_heavy_enabled=True, visualizer_cover_enabled=True
    )
    panel.update(_settings(visualizer_fps=10, **heavy))
    assert panel.levels.fps == 10
    steps, moves = [], []
    step, advance = panel.visualizer._step, panel.cover.motion.advance
    panel.visualizer._step = lambda *args: steps.append(1) or step(*args)
    panel.cover.motion.advance = lambda *args: moves.append(1) or advance(*args)
    _settle(1000)
    assert 5 <= len(steps) <= 12 and 5 <= len(moves) <= 12

    panel.update(_settings(visualizer_fps=100000, **heavy))
    assert panel.levels.fps == 360
    panel.update(_settings(visualizer_fps="x", **heavy))
    assert panel.levels.fps == 60
