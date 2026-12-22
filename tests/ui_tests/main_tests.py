from typing import Callable, List
from unittest.mock import Mock

import gi
import pytest

gi.require_version("Gtk", "3.0")
from gi.repository import GLib, Gtk

from sublime_music.adapters import Result, SearchResult
from sublime_music.config import AppConfiguration
from sublime_music.ui import main
from sublime_music.ui.state import UIState


@pytest.fixture
def window(monkeypatch: pytest.MonkeyPatch):
    if not Gtk.init_check([])[0]:
        pytest.skip("GTK needs a display")
    widget = main.MainWindow()
    monkeypatch.setattr(widget, "_show_search", Mock())
    yield widget
    widget.destroy()
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)


def test_search_debounces_typing_before_starting_work(
    window: main.MainWindow, monkeypatch: pytest.MonkeyPatch
):
    search = Mock(return_value=Result(False))
    monkeypatch.setattr(main.AdapterManager, "search", search)
    window.search_entry.set_text("f")
    window.search_entry.set_text("fo")
    window.search_entry.set_text("foo")
    search.assert_not_called()
    loop = GLib.MainLoop()
    GLib.timeout_add(300, lambda: loop.quit() or False)
    loop.run()
    search.assert_called_once()
    assert search.call_args.args == ("foo",)
    assert not window._search_pending


def test_stale_queued_results_and_completion_do_not_replace_new_search(
    window: main.MainWindow, monkeypatch: pytest.MonkeyPatch
):
    requests: List[Callable[[SearchResult], None]] = []

    def search(
        query: str, search_callback: Callable[[SearchResult], None], before_download: Callable
    ) -> Result[bool]:
        requests.append(search_callback)
        return Result(False)

    monkeypatch.setattr(main.AdapterManager, "search", search)
    render = Mock()
    loading = Mock()
    monkeypatch.setattr(window, "_update_search_results", render)
    monkeypatch.setattr(window, "_set_search_loading", loading)
    window._last_search_query = "first"
    window._start_search("first", window.search_idx)
    requests[0](SearchResult("first"))
    window.search_entry.set_text("second")
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)
    render.assert_not_called()
    loading.assert_not_called()
    assert window._search_pending


def test_clearing_query_cancels_pending_search(
    window: main.MainWindow, monkeypatch: pytest.MonkeyPatch
):
    search = Mock()
    monkeypatch.setattr(main.AdapterManager, "search", search)
    window.search_entry.set_text("foo")
    assert window._search_timeout_id is not None
    window.search_entry.set_text("")
    assert window._search_timeout_id is None
    assert not window._search_pending
    search.assert_not_called()


def test_unchanged_player_settings_keep_existing_widgets(
    window: main.MainWindow, monkeypatch: pytest.MonkeyPatch
):
    config = AppConfiguration()
    state = UIState(current_tab="browse")
    monkeypatch.setattr(AppConfiguration, "state", property(lambda _: state))
    player_manager = Mock()
    player_manager.get_configuration_options.return_value = {"Local Playback": {"Gain": int}}
    config.player_config = {"Local Playback": {"Gain": 5}}
    monkeypatch.setattr(main.AdapterManager, "ground_truth_adapter_is_networked", lambda: False)
    monkeypatch.setattr(window.browse_panel, "update", Mock())
    monkeypatch.setattr(window.player_controls, "update", Mock())
    window.update(config, player_manager)
    children = window.player_settings_box.get_children()
    window.update(config, player_manager)
    assert window.player_settings_box.get_children() == children
    config.player_config["Local Playback"]["Gain"] = 10
    window.update(config, player_manager)
    assert window.player_settings_box.get_children() != children
    assert not window.mpris_raise_switch.get_active()


def test_settings_have_their_own_window_opened_from_the_provider_menu(window: main.MainWindow):
    assert not window.settings_window.get_visible()
    window._show_settings()
    assert window.settings_window.get_visible()
    # Closing only hides it: the window's update keeps setting its controls.
    window.settings_window.close()
    while Gtk.events_pending():
        Gtk.main_iteration()
    assert not window.settings_window.get_visible()
    window.notification_switch.set_active(False)
    window._show_settings()
    assert window.settings_window.get_visible()


def test_settings_are_pages_of_groups_with_the_now_playing_settings(
    window: main.MainWindow, monkeypatch: pytest.MonkeyPatch
):
    pages = window.settings_pages
    assert [pages.child_get_property(page, "name") for page in pages.get_children()] == [
        "general",
        "playback",
        "library",
        "now-playing",
    ]

    config = AppConfiguration()
    state = UIState(current_tab="browse")
    monkeypatch.setattr(AppConfiguration, "state", property(lambda _: state))
    player_manager = Mock()
    player_manager.get_configuration_options.return_value = {}
    monkeypatch.setattr(main.AdapterManager, "ground_truth_adapter_is_networked", lambda: False)
    monkeypatch.setattr(window.browse_panel, "update", Mock())
    monkeypatch.setattr(window.player_controls, "update", Mock())
    monkeypatch.setattr(window.now_playing_panel, "update", Mock())
    refreshes = Mock()
    window.connect("refresh-window", refreshes)

    def kinds():
        model = window.visualizer_type_combo.get_model()
        return [row[1] for row in model]

    config.visualizer_type = "edge-wave"  # left from when the heavy ones were enabled
    window.update(config, player_manager)
    refreshes.assert_not_called()  # showing the settings changes none
    assert kinds() == ["bars", "mirror", "blocks", "wave", "aurora"]
    # (Aurora is there without the heavy ones, so its colours can be chosen too.)
    assert window.visualizer_colorful_switch.get_sensitive()
    assert window.visualizer_type_combo.get_active_id() == "bars"
    assert not window.visualizer_cover_effect_combo.get_sensitive()
    assert window.visualizer_cover_effect_combo.get_active_id() == "pulse"
    assert not window.visualizer_cover_enabled_switch.get_active()
    assert not window.visualizer_cover_enabled_switch.get_sensitive()
    assert window.visualizer_sensitivity_scale.get_value() == 100
    assert all(switch.get_active() for switch in window.song_detail_switches.values())
    assert list(window.song_detail_switches) == ["artist", "album", "year", "format", "bit_rate"]
    assert window.lyrics_size_combo.get_active_id() == "normal"
    assert window.lyrics_zoom_switch.get_active() and window.lyrics_follow_switch.get_active()

    config.visualizer_heavy_enabled = True
    window.update(config, player_manager)
    assert kinds()[5:8] == ["edge-bars", "edge-wave", "edge-mirror"]
    assert kinds()[8:] == ["ring", "ripples", "bubbles", "warp", "confetti"]
    assert window.visualizer_type_combo.get_active_id() == "edge-wave"
    assert window.visualizer_cover_effect_combo.get_sensitive()

    assert window.visualizer_cover_enabled_switch.get_sensitive()
    assert window.visualizer_cover_shakiness_scale.get_sensitive()

    refreshes.reset_mock()
    window.visualizer_cover_effect_combo.set_active_id("beat")
    refreshes.assert_called_once_with(
        window, {"__settings__": {"visualizer_cover_effect": "beat"}}, False
    )
    refreshes.reset_mock()
    window.song_detail_switches["bit_rate"].set_active(False)
    refreshes.assert_called_once_with(
        window, {"__settings__": {"now_playing_show_bit_rate": False}}, False
    )

    # A slider is taken at its value once it is left alone, not at every step.
    refreshes.reset_mock()
    monkeypatch.setattr(main, "SETTINGS_SCALE_DELAY_MS", 20)
    for value in (110, 150, 180):
        window.visualizer_sensitivity_scale.set_value(value)
    refreshes.assert_not_called()
    loop = GLib.MainLoop()
    GLib.timeout_add(120, loop.quit)
    loop.run()
    refreshes.assert_called_once_with(
        window, {"__settings__": {"visualizer_sensitivity": 180}}, False
    )
    refreshes.reset_mock()
    window.lyrics_size_combo.set_active_id("huge")
    refreshes.assert_called_once_with(
        window, {"__settings__": {"now_playing_lyrics_size": "huge"}}, False
    )


def test_connection_status_follows_the_server_between_updates(
    window: main.MainWindow, monkeypatch: pytest.MonkeyPatch
):
    answers = [False]
    monkeypatch.setattr(main.AdapterManager, "ground_truth_adapter_is_networked", lambda: True)
    monkeypatch.setattr(main.AdapterManager, "get_ping_status", lambda: answers[0])
    window._app_config = config = AppConfiguration()
    window._connection_icon_basename = "subsonic"
    window._update_connection_status()
    assert window.connection_status_label.get_text() == "Error Connecting to Server"

    # The server answers a ping in the background: nothing updates the window.
    answers[0] = True
    assert window._check_connection_status()  # the check goes on
    assert window.connection_status_label.get_text() == "Connected"

    answers[0] = False
    window._check_connection_status()
    assert window.connection_status_label.get_text() == "Error Connecting to Server"

    config.offline_mode = True
    window._check_connection_status()
    assert window.connection_status_label.get_text() == "Offline"

    # A provider without a server has no status, and a failing check is not the end.
    monkeypatch.setattr(main.AdapterManager, "ground_truth_adapter_is_networked", lambda: False)
    window._check_connection_status()
    assert not window.connected_status_box.get_visible()
    monkeypatch.setattr(
        main.AdapterManager, "ground_truth_adapter_is_networked", Mock(side_effect=AssertionError)
    )
    assert window._check_connection_status()


def test_switch_provider_is_hidden_without_another_provider(window: main.MainWindow):
    # The menu is shown with show_all, which must leave the button alone.
    window.switch_provider_button.set_visible(False)
    window.server_connection_popover.show_all()
    assert not window.switch_provider_button.get_visible()
    window.switch_provider_button.set_visible(True)
    window.server_connection_popover.show_all()
    assert window.switch_provider_button.get_visible()


def test_editing_a_provider_can_be_cancelled_without_keeping_changes(window: main.MainWindow):
    from sublime_music.adapters import ConfigurationStore
    from sublime_music.adapters.subsonic import SubsonicAdapter
    from sublime_music.config import ProviderConfiguration
    from sublime_music.ui.configure_provider import ConfigureProviderDialog

    ConfigurationStore.MOCK = True
    store = ConfigurationStore(
        server_address="https://music.example.com", username="me", verify_cert=True
    )
    provider = ProviderConfiguration("1", "My Server", SubsonicAdapter, store)
    dialog = ConfigureProviderDialog(window, provider)
    try:
        # Editing starts on the configuration page, where there used to be no way out
        # but "Change Type".
        assert dialog.cancel_button.get_visible() and dialog.cancel_button.get_label() == "Cancel"
        assert dialog.back_button.get_visible() and dialog.back_button.get_label() == "Change Type"

        dialog.name_field.set_text("Renamed")
        responses = []
        dialog.connect("response", lambda _, response: responses.append(response))
        dialog.cancel_button.clicked()
        while Gtk.events_pending():
            Gtk.main_iteration()
        assert responses == [Gtk.ResponseType.DELETE_EVENT]
        assert provider.name == "My Server"
    finally:
        dialog.destroy()


def test_now_playing_settings_can_be_reset(window: main.MainWindow):
    refreshes = Mock()
    window.connect("refresh-window", refreshes)
    window.now_playing_reset_button.clicked()
    (_, updates, force), _ = refreshes.call_args
    defaults = AppConfiguration()
    settings = updates["__settings__"]
    assert not force and len(settings) > 20
    # All of the page's settings, and no others, at what they are for a new user.
    assert all(name.startswith(("now_playing_", "visualizer_")) for name in settings)
    assert all(getattr(defaults, name) == value for name, value in settings.items())
    for name in ("visualizer_enabled", "visualizer_ring_split", "now_playing_text_size"):
        assert name in settings
    assert "song_library_sync_page_size" not in settings and "offline_mode" not in settings
