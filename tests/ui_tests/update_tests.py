from types import SimpleNamespace
from unittest.mock import Mock

import gi
import pytest

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")

from sublime_music import app
from sublime_music.adapters import Result
from sublime_music.config import AppConfiguration
from sublime_music.dbus import DBusManager


def test_window_updates_are_coalesced_without_losing_force(monkeypatch: pytest.MonkeyPatch):
    callbacks = []
    monkeypatch.setattr(app.GLib, "idle_add", lambda fn: callbacks.append(fn))
    application = Mock(
        window=SimpleNamespace(update=Mock()),
        app_config=object(),
        player_manager=object(),
        update_macos_media_session=Mock(),
        _window_update_pending=False,
        _window_update_force=False,
    )
    for force in (False, True, False):
        app.SublimeMusicApp.update_window(application, force=force)
    assert len(callbacks) == 1
    assert callbacks[0]() is False
    application.window.update.assert_called_once_with(
        application.app_config, application.player_manager, force=True
    )
    assert not application._window_update_pending


def test_mpris_raise_checks_live_setting():
    application = Mock(
        app_config=SimpleNamespace(mpris_allow_raise=False),
        window=SimpleNamespace(present=Mock()),
    )
    app.SublimeMusicApp.on_mpris_raise(application)
    application.window.present.assert_not_called()
    application.app_config.mpris_allow_raise = True
    app.SublimeMusicApp.on_mpris_raise(application)
    application.window.present.assert_called_once()


def test_mpris_advertises_raise_only_when_enabled(monkeypatch: pytest.MonkeyPatch):
    config = AppConfiguration()
    manager = Mock(second_microsecond_conversion=1_000_000)
    manager.get_config_and_player_manager.return_value = (config, Mock(song_loaded=False))
    monkeypatch.setattr(app.AdapterManager, "get_playlists", lambda **kwargs: Result([]))
    for enabled in (False, True, False):
        config.mpris_allow_raise = enabled
        assert DBusManager.property_dict(manager)["org.mpris.MediaPlayer2"]["CanRaise"] is enabled


def test_programmatic_tab_change_does_not_queue_duplicate_update():
    application = Mock(
        app_config=SimpleNamespace(state=SimpleNamespace(current_tab="albums")),
        update_window=Mock(),
    )
    stack = SimpleNamespace(get_visible_child_name=lambda: "albums")
    app.SublimeMusicApp.on_stack_change(application, stack, None)
    application.update_window.assert_not_called()


@pytest.mark.parametrize("grab", [True, False])
def test_media_keys_are_grabbed_only_while_the_setting_is_on(grab: bool):
    keys = Mock()
    application = Mock(desktop_media_keys=keys)
    app.SublimeMusicApp._set_media_keys_grabbed(application, grab)
    keys.shutdown.assert_called_once()
    assert keys.start.call_count == (1 if grab else 0)


def test_media_key_setting_takes_effect_without_a_restart():
    application = Mock(app_config=Mock(grab_media_keys=False))
    app.SublimeMusicApp.on_refresh_window.__wrapped__(  # type: ignore[attr-defined]
        application, None, {"__settings__": {"grab_media_keys": True}}
    )
    assert application.app_config.grab_media_keys is True
    application._set_media_keys_grabbed.assert_called_once_with(True)


def test_only_the_part_of_a_long_queue_around_the_current_song_is_saved():
    queue = tuple(str(i) for i in range(20000))
    state = SimpleNamespace(play_queue=queue, current_song_index=5000)
    application = Mock(app_config=SimpleNamespace(state=state))
    saved, index = app.SublimeMusicApp._play_queue_to_save(application)
    assert len(saved) == 1000 and saved[index] == "5000"
    assert saved == queue[4950:5950]

    state.play_queue, state.current_song_index = queue[:300], 299
    assert app.SublimeMusicApp._play_queue_to_save(application) == (queue[:300], 299)


def _clicking_app(play_queue: tuple, old_play_queue: tuple, shuffle_on: bool) -> Mock:
    state = SimpleNamespace(
        play_queue=play_queue,
        old_play_queue=old_play_queue,
        shuffle_on=shuffle_on,
        active_playlist_id="playlist",
    )
    application = Mock(
        app_config=SimpleNamespace(
            state=state, confirm_queue_replacement=False, queue_replacement_warning_size=1
        )
    )
    application._index_in_play_queue = lambda *args: app.SublimeMusicApp._index_in_play_queue(
        application, *args
    )
    return application


@pytest.mark.parametrize(
    "play_queue,shuffle_on,expected_index",
    [
        (("a", "b", "c", "d"), False, 2),
        (("d", "c", "a", "b"), True, 1),  # shuffled: where the song is now
    ],
)
def test_clicking_a_song_of_the_queued_table_jumps_to_it(
    play_queue: tuple, shuffle_on: bool, expected_index: int
):
    table = ["a", "b", "c", "d"]
    application = _clicking_app(play_queue, tuple(table), shuffle_on)
    metadata = {"active_playlist_id": None, "jump_if_queued": True}
    app.SublimeMusicApp.on_song_clicked(application, None, 2, table, metadata)
    application.play_song.assert_called_once_with(expected_index, reset=True)
    application._play_clicked_songs.assert_not_called()
    assert application.app_config.state.play_queue == play_queue
    assert application.app_config.state.active_playlist_id is None


@pytest.mark.parametrize(
    "table,metadata",
    [
        (["d", "c", "b", "a"], {"jump_if_queued": True}),  # the table was sorted differently
        (["a", "b", "c"], {"jump_if_queued": True}),  # ... or filtered
        (["a", "b", "c", "d"], {}),  # other views always replace the queue
    ],
)
def test_clicking_a_song_replaces_the_queue_when_the_table_is_not_what_is_queued(
    table: list, metadata: dict
):
    queue = ("a", "b", "c", "d")
    application = _clicking_app(queue, queue, False)
    app.SublimeMusicApp.on_song_clicked(application, None, 1, table, metadata)
    application.play_song.assert_not_called()
    application._play_clicked_songs.assert_called_once_with(1, tuple(table), metadata)
