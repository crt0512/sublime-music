import logging
import platform
from concurrent.futures import CancelledError
from copy import deepcopy
from functools import partial
import dataclasses
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import bleach
from gi.repository import Gdk, GdkPixbuf, GLib, GObject, Gtk, Pango

from .. import __version__

from ..adapters import AdapterManager, DownloadProgress, Result, api_objects as API
from ..config import AppConfiguration, ProviderConfiguration
from ..players import PlayerManager
from ..players.chromecast import ChromecastPlayer
from ..players.upnp import UPnPPlayer
from ..ui import (
    albums,
    artists,
    browse,
    now_playing,
    player_controls,
    playlists,
    songs,
    util,
)
from ..ui.common import DigitsEntry, IconButton, IconMenuButton, SpinnerImage
from ..ui.settings import SettingsGroup, SettingsPage
from ..ui.scenes import DEFAULT_RING_STYLE, RING_STYLES
from ..ui.visualizer import (
    COVER_EFFECTS,
    DEFAULT_COVER_EFFECT,
    DEFAULT_VISUALIZER_TYPE,
    MAX_FPS,
    visualizer_types,
)
from ..util import resolve_path

# How long the Now Playing view takes to slide up or down.
NOW_PLAYING_SLIDE_MS = 550

ABOUT_WEBSITE = "https://github.com/crt0512/sublime-music"


class _SearchEntry(Gtk.SearchEntry):
    """Prefer the expanded search width without making it a minimum window width."""

    natural_width: int = 0
    compact: bool = False

    def do_get_preferred_width(self) -> Tuple[int, int]:
        minimum, natural = Gtk.SearchEntry.do_get_preferred_width(self)
        if self.compact:
            return min(minimum, 90), min(natural, 90)
        # Keep GTK's original theme-dependent natural width, not a character-count
        # approximation, while allowing the header to squeeze the entry when needed.
        return min(minimum, 120), max(natural, self.natural_width)

    def set_natural_width(self, width: int):
        self.natural_width = width
        self.queue_resize()

    def set_compact(self, compact: bool):
        if self.compact == compact:
            return
        self.compact = compact
        self.set_placeholder_text("Search..." if compact else "Search everything...")
        self.queue_resize()


# A slider in the settings is taken at its value once it was left alone for this long.
SETTINGS_SCALE_DELAY_MS = 200


def now_playing_defaults() -> Dict[str, Any]:
    """
    The settings of the Now Playing view (the ones on its page of the settings window)
    and what they are when nothing was changed.

    >>> defaults = now_playing_defaults()
    >>> defaults["visualizer_type"], defaults["now_playing_cover_size"]
    ('bars', 100)
    >>> sorted({name.split("_")[0] for name in defaults})
    ['now', 'visualizer']
    """
    return {
        field.name: field.default
        for field in dataclasses.fields(AppConfiguration)
        if field.name.startswith(("now_playing_", "visualizer_"))
    }


class MainWindow(Gtk.ApplicationWindow):
    """Defines the main window for Sublime Music."""

    __gsignals__ = {
        "song-clicked": (
            GObject.SignalFlags.RUN_FIRST,
            GObject.TYPE_NONE,
            (int, object, object),
        ),
        "songs-removed": (GObject.SignalFlags.RUN_FIRST, GObject.TYPE_NONE, (object,)),
        "refresh-window": (
            GObject.SignalFlags.RUN_FIRST,
            GObject.TYPE_NONE,
            (object, bool),
        ),
        "notification-closed": (GObject.SignalFlags.RUN_FIRST, GObject.TYPE_NONE, ()),
        "go-to": (GObject.SignalFlags.RUN_FIRST, GObject.TYPE_NONE, (str, str)),
    }

    _updating_settings: bool = False
    _visualizer_type_combo_heavy: bool = False
    visualizer_heavy_switch: Gtk.Switch
    visualizer_cover_effect_combo: Gtk.ComboBoxText
    _pending_downloads: Set[str] = set()
    _failed_downloads: Set[str] = set()
    _current_download_boxes: Dict[str, Gtk.Box] = {}
    _failed_downloads_box: Optional[Gtk.Label] = None
    _pending_downloads_label: Optional[Gtk.Label] = None
    _current_downloads_placeholder: Optional[Gtk.Label] = None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.set_default_size(1342, 756)
        self._last_search_query: Optional[str] = None
        self._search_pending = False
        self._search_timeout_id: Optional[int] = None
        self.searches: Set[Result] = set()
        self.connect("destroy", self._cancel_searches)

        # Create the stack
        self.albums_panel = albums.AlbumsPanel()
        self.songs_panel = songs.SongsPanel()
        self.artists_panel = artists.ArtistsPanel()
        self.browse_panel = browse.BrowsePanel()
        self.playlists_panel = playlists.PlaylistsPanel()
        self.stack = self._create_stack(
            Albums=self.albums_panel,
            Songs=self.songs_panel,
            Artists=self.artists_panel,
            Browse=self.browse_panel,
            Playlists=self.playlists_panel,
        )
        self.stack.set_transition_type(Gtk.StackTransitionType.SLIDE_LEFT_RIGHT)

        self.titlebar = self._create_headerbar(self.stack)
        self.set_titlebar(self.titlebar)

        flowbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        # Player Controls
        self.player_controls = player_controls.PlayerControls()
        self.player_controls.connect("song-clicked", lambda _, *a: self.emit("song-clicked", *a))
        self.player_controls.connect("songs-removed", lambda _, *a: self.emit("songs-removed", *a))
        self.player_controls.connect(
            "refresh-window",
            lambda _, *args: self.emit("refresh-window", *args),
        )

        # Now Playing: opened and left by clicking the cover in the player controls.
        now_playing_queue = self.player_controls.create_play_queue_view()
        self.now_playing_panel = now_playing.NowPlayingPanel(now_playing_queue)
        self.now_playing_panel.on_queue_shown = lambda: GLib.timeout_add(
            player_controls.QUEUE_OPEN_SCROLL_DELAY_MS,
            self.player_controls.scroll_to_playing_song,
            now_playing_queue,
        )
        self.now_playing_panel.connect("close", lambda _: self.show_now_playing(False))
        self.now_playing_panel.connect("seek", self._on_now_playing_seek)
        self.now_playing_panel.connect(
            "settings-changed", lambda _, settings: self._emit_settings_change(settings)
        )
        self.player_controls.connect("now-playing-toggled", lambda _: self.toggle_now_playing())
        self.player_controls.on_progress = self.now_playing_panel.update_progress

        # The tabs' content: Now Playing slides up over it, and back down off it.
        self.content = notification_container = now_playing.SlideUpOverlay(
            self.stack, self.now_playing_panel, NOW_PLAYING_SLIDE_MS
        )

        self.notification_revealer = Gtk.Revealer(
            valign=Gtk.Align.END,
            halign=Gtk.Align.CENTER,
            transition_type=Gtk.RevealerTransitionType.SLIDE_UP,
        )

        notification_box = Gtk.Box(can_focus=False, valign="start", spacing=10)
        notification_box.get_style_context().add_class("app-notification")

        self.notification_icon = Gtk.Image()
        notification_box.pack_start(self.notification_icon, True, False, 5)

        self.notification_text = Gtk.Label(use_markup=True)
        notification_box.pack_start(self.notification_text, True, False, 5)

        self.notification_actions = Gtk.Box()
        notification_box.pack_start(self.notification_actions, True, False, 0)

        notification_box.add(close_button := IconButton("window-close-symbolic"))
        close_button.connect("clicked", lambda _: self.emit("notification-closed"))

        self.notification_revealer.add(notification_box)

        notification_container.add_overlay(self.notification_revealer)
        flowbox.pack_start(notification_container, True, True, 0)

        flowbox.pack_start(self.player_controls, False, True, 0)

        self.add(flowbox)

        self.connect("button-release-event", self._on_button_release)
        connection_status_check = GLib.timeout_add_seconds(
            self.CONNECTION_STATUS_CHECK_SECONDS, self._check_connection_status
        )
        self.connect("destroy", lambda _: GLib.source_remove(connection_status_check))
        self.connect("size-allocate", self._on_size_allocate)

    def _on_size_allocate(self, _: Gtk.Widget, allocation: Gdk.Rectangle):
        # Budget for the expanded search independently of its current compact/focus
        # state, so resizing or focusing it cannot toggle the layout back and forth.
        entry_minimum = self.search_entry.get_preferred_width().minimum_width
        _, original_width = Gtk.SearchEntry.do_get_preferred_width(self.search_entry)
        full_header_width = (
            self.titlebar.get_preferred_width().minimum_width
            - entry_minimum
            + max(original_width, self.SEARCH_ENTRY_WIDTH)
        )
        self.search_entry.set_compact(allocation.width < full_header_width)

    # Now Playing
    # =========================================================================
    @property
    def now_playing_shown(self) -> bool:
        return self.content.panel_shown

    def show_now_playing(self, show: bool):
        if show == self.now_playing_shown:
            return
        self.content.show_panel(show)
        self.player_controls.set_now_playing_shown(show)
        if show:
            self.now_playing_panel.emit_page_shown()

    def toggle_now_playing(self):
        self.show_now_playing(not self.now_playing_shown)

    def _on_now_playing_seek(self, _: Any, seconds: float):
        duration = self.player_controls._scrubber_duration
        if duration and duration.total_seconds() > 0:
            percent = min(100.0, seconds / duration.total_seconds() * 100)
            self.player_controls.emit("song-scrub", percent)

    # Connection status
    # =========================================================================
    # How often (seconds) the indicator looks whether the server came back or went away.
    CONNECTION_STATUS_CHECK_SECONDS = 2
    _app_config: Optional[AppConfiguration] = None
    _connection_icon_basename = "list-add"
    _shown_connection_status: Optional[str] = None

    def _connection_status(self) -> Optional[str]:
        """What the indicator has to say; ``None`` for a provider without a server."""
        if not self._app_config or not AdapterManager.ground_truth_adapter_is_networked():
            return None
        if self._app_config.offline_mode:
            return "Offline"
        if AdapterManager.get_ping_status():
            return "Connected"
        return "Error Connecting to Server"

    def _update_connection_status(self):
        status = self._connection_status()
        self._shown_connection_status = status
        icon_basename = self._connection_icon_basename
        if status is None:
            self.server_connection_menu_button.set_icon(f"{icon_basename}-symbolic")
            self.connected_status_box.hide()
            return

        icon_status = status.split()[0].lower()
        self.server_connection_menu_button.set_icon(f"{icon_basename}-{icon_status}-symbolic")
        self.connection_status_icon.set_from_icon_name(
            f"server-{icon_status}-symbolic",
            Gtk.IconSize.BUTTON,
        )
        self.connection_status_label.set_text(status)
        self.connected_status_box.show_all()

    def _check_connection_status(self) -> bool:
        # Whether the server answers is found out in the background (by any request and
        # by the pings after one failed), which tells nobody: look for it.
        try:
            if self._connection_status() != self._shown_connection_status:
                self._update_connection_status()
        except Exception:
            logging.exception("Could not update the connection status")
        return True

    current_notification_hash = None
    current_other_providers: Tuple[ProviderConfiguration, ...] = ()

    def update(
        self,
        app_config: AppConfiguration,
        player_manager: PlayerManager,
        force: bool = False,
    ):
        notification = app_config.state.current_notification
        if notification and (h := hash(notification)) != self.current_notification_hash:
            self.current_notification_hash = h

            if notification.icon:
                self.notification_icon.set_from_icon_name(notification.icon, Gtk.IconSize.DND)
            else:
                self.notification_icon.set_from_icon_name(None, Gtk.IconSize.DND)

            self.notification_text.set_markup(notification.markup)

            for c in self.notification_actions.get_children():
                self.notification_actions.remove(c)

            for label, fn in notification.actions:
                self.notification_actions.add(action_button := Gtk.Button(label=label))
                action_button.connect("clicked", lambda _: fn())

            self.notification_revealer.show_all()
            self.notification_revealer.set_reveal_child(True)

        if notification is None:
            self.notification_revealer.set_reveal_child(False)

        # Update the Connected to label on the popup menu.
        if app_config.provider:
            self.connected_to_label.set_markup(f"<b>{app_config.provider.name}</b>")
            ui_info = app_config.provider.ground_truth_adapter_type.get_ui_info()
            icon_basename = ui_info.icon_basename
        else:
            self.connected_to_label.set_markup("<i>No Music Source Selected</i>")
            icon_basename = "list-add"

        self._app_config = app_config
        self._connection_icon_basename = icon_basename
        self._update_connection_status()

        self._updating_settings = True

        # Offline Mode Settings
        offline_mode = app_config.offline_mode
        self.offline_mode_switch.set_active(offline_mode)

        # Switch Provider options
        other_providers = tuple(
            v for k, v in app_config.providers.items() if k != app_config.current_provider_id
        )
        if self.current_other_providers != other_providers:
            self.current_other_providers = other_providers
            for c in self.provider_options_box.get_children():
                self.provider_options_box.remove(c)

            for provider in sorted(other_providers, key=lambda p: p.name.lower()):
                self.provider_options_box.pack_start(
                    self._create_switch_provider_button(provider),
                    False,
                    True,
                    0,
                )

            self.provider_options_box.show_all()
        self.switch_provider_button.set_visible(len(other_providers) > 0)

        # Main Settings
        self.notification_switch.set_active(app_config.song_play_notification)
        self.mpris_raise_switch.set_active(app_config.mpris_allow_raise)
        self.grab_media_keys_switch.set_active(app_config.grab_media_keys)
        self.confirm_queue_replacement_switch.set_active(app_config.confirm_queue_replacement)
        self.queue_replacement_warning_size_entry.set_value(
            app_config.queue_replacement_warning_size
        )
        self.queue_replacement_warning_size_entry.set_sensitive(
            app_config.confirm_queue_replacement
        )
        self.song_library_sync_interval_entry.set_value(
            app_config.song_library_sync_interval_minutes
        )
        self.song_library_sync_page_size_entry.set_value(app_config.song_library_sync_page_size)
        self.song_library_sync_parallel_requests_entry.set_value(
            app_config.song_library_sync_parallel_requests
        )
        self.resume_prompt_timeout_entry.set_value(app_config.resume_prompt_timeout_seconds)
        self.go_to_album_fallback_combo.set_active_id(app_config.go_to_album_fallback_sort)
        self.chromecast_enabled_switch.set_active(app_config.chromecast_enabled)
        self.upnp_enabled_switch.set_active(app_config.upnp_enabled)

        # Now Playing settings
        self.lyrics_size_combo.set_active_id(
            app_config.now_playing_lyrics_size
            if app_config.now_playing_lyrics_size in now_playing.LYRICS_SIZES
            else now_playing.DEFAULT_LYRICS_SIZE
        )
        self.lyrics_zoom_switch.set_active(app_config.now_playing_lyrics_zoom)
        self.lyrics_follow_switch.set_active(app_config.now_playing_lyrics_follow)
        heavy = app_config.visualizer_heavy_enabled
        if heavy != self._visualizer_type_combo_heavy:
            # The resource heavy kinds are only there to choose while they are enabled.
            self._visualizer_type_combo_heavy = heavy
            self.visualizer_type_combo.remove_all()
            for kind, kind_label in visualizer_types(heavy).items():
                self.visualizer_type_combo.append(kind, kind_label)
        self.visualizer_enabled_switch.set_active(app_config.visualizer_enabled)
        self.visualizer_type_combo.set_active_id(
            app_config.visualizer_type
            if app_config.visualizer_type in visualizer_types(heavy)
            else DEFAULT_VISUALIZER_TYPE
        )
        self.visualizer_type_combo.set_sensitive(app_config.visualizer_enabled)
        self.visualizer_heavy_switch.set_active(heavy)
        self.visualizer_sensitivity_scale.set_value(app_config.visualizer_sensitivity)
        self.visualizer_fps_entry.set_value(app_config.visualizer_fps)
        self.visualizer_ring_rotates_switch.set_active(app_config.visualizer_ring_rotates)
        self.visualizer_ring_split_switch.set_active(app_config.visualizer_ring_split)
        self.visualizer_ring_mirrored_switch.set_active(app_config.visualizer_ring_mirrored)
        self.visualizer_ring_density_scale.set_value(app_config.visualizer_ring_density)
        self.lyrics_center_without_switch.set_active(app_config.now_playing_center_without_lyrics)
        self.visualizer_ring_style_combo.set_active_id(
            app_config.visualizer_ring_style
            if app_config.visualizer_ring_style in RING_STYLES
            else DEFAULT_RING_STYLE
        )
        self.visualizer_ring_cover_shift_scale.set_value(app_config.visualizer_ring_cover_shift)
        self.now_playing_cover_size_scale.set_value(app_config.now_playing_cover_size)
        self.now_playing_text_size_scale.set_value(app_config.now_playing_text_size)
        self.visualizer_colorful_switch.set_active(app_config.visualizer_colorful)
        self.visualizer_cover_enabled_switch.set_active(app_config.visualizer_cover_enabled)
        self.visualizer_cover_effect_combo.set_active_id(
            app_config.visualizer_cover_effect
            if app_config.visualizer_cover_effect in COVER_EFFECTS
            else DEFAULT_COVER_EFFECT
        )
        self.visualizer_cover_bounciness_scale.set_value(app_config.visualizer_cover_bounciness)
        self.visualizer_cover_shakiness_scale.set_value(app_config.visualizer_cover_shakiness)
        for heavy_control in (
            self.visualizer_ring_rotates_switch,
            self.visualizer_ring_split_switch,
            self.visualizer_ring_mirrored_switch,
            self.visualizer_ring_density_scale,
            self.visualizer_ring_style_combo,
            self.visualizer_ring_cover_shift_scale,
            self.visualizer_colorful_switch,
            self.visualizer_cover_enabled_switch,
            self.visualizer_cover_effect_combo,
            self.visualizer_cover_bounciness_scale,
            self.visualizer_cover_shakiness_scale,
        ):
            heavy_control.set_sensitive(heavy)
        for detail, switch in self.song_detail_switches.items():
            switch.set_active(getattr(app_config, f"now_playing_show_{detail}"))

        # Player settings
        player_options = player_manager.get_configuration_options()
        player_settings = (
            player_options,
            app_config.player_config,
            app_config.chromecast_enabled,
            app_config.upnp_enabled,
        )
        if player_settings != getattr(self, "_player_settings", None):
            self._player_settings = deepcopy(player_settings)
            for c in self.player_settings_box.get_children():
                self.player_settings_box.remove(c)
        else:
            player_options = {}

        def emit_player_settings_change(
            player_name: str, option_name: str, value_extraction_fn: Callable, *args
        ):
            if self._updating_settings:
                return
            self.emit(
                "refresh-window",
                {
                    "__player_setting__": (
                        player_name,
                        option_name,
                        value_extraction_fn(*args),
                    )
                },
                False,
            )

        for player_name, options in player_options.items():
            if player_name == ChromecastPlayer.name and not app_config.chromecast_enabled:
                continue
            if player_name == UPnPPlayer.name and not app_config.upnp_enabled:
                continue
            player_group = SettingsGroup(player_name)
            self.player_settings_box.add(player_group)

            for option_name, descriptor in options.items():
                option_value = app_config.player_config.get(player_name, {}).get(option_name)
                control: Optional[Gtk.Widget] = None

                if type(descriptor) is tuple:
                    option_store = Gtk.ListStore(str)
                    for option in descriptor:
                        option_store.append([option])
                    combo = Gtk.ComboBox.new_with_model(option_store)
                    combo.set_id_column(0)
                    renderer_text = Gtk.CellRendererText()
                    combo.pack_start(renderer_text, True)
                    combo.add_attribute(renderer_text, "text", 0)
                    combo.set_active_id(option_value)
                    combo.connect(
                        "changed",
                        partial(
                            emit_player_settings_change,
                            player_name,
                            option_name,
                            lambda c: c.get_active_id(),
                        ),
                    )
                    control = combo

                elif descriptor == bool:
                    switch = Gtk.Switch(active=option_value)
                    switch.connect(
                        "notify::active",
                        partial(
                            emit_player_settings_change,
                            player_name,
                            option_name,
                            lambda s, _: s.get_active(),
                        ),
                    )
                    control = switch

                elif descriptor == int:
                    control = self._create_player_int_setting(
                        option_value,
                        partial(emit_player_settings_change, player_name, option_name),
                    )

                if control is not None:
                    player_group.add_row(option_name, control)

        self.player_settings_box.show_all()

        # Download Settings
        allow_song_downloads = app_config.allow_song_downloads
        self.allow_song_downloads_switch.set_active(allow_song_downloads)
        self.download_on_stream_switch.set_active(app_config.download_on_stream)
        self.prefetch_songs_entry.set_value(app_config.prefetch_amount)
        self.max_concurrent_downloads_entry.set_value(app_config.concurrent_download_limit)
        self.download_on_stream_switch.set_sensitive(allow_song_downloads)
        self.prefetch_songs_entry.set_sensitive(allow_song_downloads)
        self.max_concurrent_downloads_entry.set_sensitive(allow_song_downloads)

        self._updating_settings = False

        self.stack.set_visible_child_name(app_config.state.current_tab)

        active_panel = self.stack.get_visible_child()
        if hasattr(active_panel, "update"):
            active_panel.update(app_config, force=force)

        self.player_controls.update(app_config, force=force)
        self.now_playing_panel.set_visualizer_source(player_manager)
        self.now_playing_panel.update(app_config, force=force)

    def update_song_download_progress(self, song_id: str, progress: DownloadProgress):
        if progress.type == DownloadProgress.Type.QUEUED:
            if (
                song_id not in self._failed_downloads
                and song_id not in self._current_download_boxes.keys()
            ):
                self._pending_downloads.add(song_id)
        elif progress.type in (
            DownloadProgress.Type.DONE,
            DownloadProgress.Type.CANCELLED,
        ):
            # Remove and delete the box for the download if it exists.
            if song_id in self._current_download_boxes:
                self.current_downloads_box.remove(self._current_download_boxes[song_id])
                del self._current_download_boxes[song_id]

            # The download is no longer pending.
            if song_id in self._pending_downloads:
                self._pending_downloads.remove(song_id)
            if song_id in self._failed_downloads:
                self._failed_downloads.remove(song_id)
        elif progress.type == DownloadProgress.Type.ERROR:
            self._failed_downloads.add(song_id)
            if song_id in self._pending_downloads:
                self._pending_downloads.remove(song_id)
            # A download can fail before (or without) ever reporting progress.
            if song_id in self._current_download_boxes:
                self.current_downloads_box.remove(self._current_download_boxes[song_id])
                del self._current_download_boxes[song_id]
        elif progress.type == DownloadProgress.Type.PROGRESS:
            if song_id not in self._current_download_boxes:
                # Create and add the box to show the progress.
                self._current_download_boxes[song_id] = DownloadStatusBox(song_id)
                self._current_download_boxes[song_id].connect(
                    "cancel-clicked", self._on_download_box_cancel_click
                )
                self.current_downloads_box.add(self._current_download_boxes[song_id])

            if song_id in self._pending_downloads:
                self._pending_downloads.remove(song_id)
            if song_id in self._failed_downloads:
                self._failed_downloads.remove(song_id)

            self._current_download_boxes[song_id].update_progress(progress.progress_fraction)

        # Show or hide the "failed count" indicator.
        failed_download_count = len(self._failed_downloads)
        if failed_download_count > 0:
            if not self._failed_downloads_box:
                self._failed_downloads_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)

                self._failed_downloads_label = Gtk.Label(
                    label="",
                    halign=Gtk.Align.START,
                    name="current-downloads-list-failed-count",
                )
                self._failed_downloads_box.add(self._failed_downloads_label)

                retry_all_button = IconButton(
                    "view-refresh-symbolic", tooltip_text="Retry all failed downloads."
                )
                retry_all_button.connect("clicked", self._on_retry_all_clicked)
                self._failed_downloads_box.pack_end(retry_all_button, False, False, 0)

                self.current_downloads_box.pack_start(self._failed_downloads_box, False, False, 5)
            songs = util.pluralize("song", failed_download_count)
            self._failed_downloads_label.set_text(
                f"{failed_download_count} {songs} failed to download"
            )
        else:
            if self._failed_downloads_box:
                self.current_downloads_box.remove(self._failed_downloads_box)
                self._failed_downloads_box = None

        # Show or hide the "pending count" indicator.
        pending_download_count = len(self._pending_downloads)
        if pending_download_count > 0:
            if not self._pending_downloads_label:
                self._pending_downloads_label = Gtk.Label(
                    label="",
                    halign=Gtk.Align.START,
                    name="current-downloads-list-pending-count",
                )
                self.current_downloads_box.pack_end(self._pending_downloads_label, False, False, 5)
            songs = util.pluralize("song", pending_download_count)
            self._pending_downloads_label.set_text(f"+{pending_download_count} pending {songs}")
        else:
            if self._pending_downloads_label:
                self.current_downloads_box.remove(self._pending_downloads_label)
                self._pending_downloads_label = None

        # Show or hide the placeholder depending on whether or not there's anything to
        # show.
        current_downloads = (
            len(self._current_download_boxes) + pending_download_count + failed_download_count
        )
        if current_downloads == 0:
            if not self._current_downloads_placeholder:
                self._current_downloads_placeholder = Gtk.Label(
                    label="<i>No current downloads</i>",
                    use_markup=True,
                    name="current-downloads-list-placeholder",
                )
                self.current_downloads_box.add(self._current_downloads_placeholder)
        else:
            if self._current_downloads_placeholder:
                self.current_downloads_box.remove(self._current_downloads_placeholder)
                self._current_downloads_placeholder = None

        self.current_downloads_box.show_all()

        self.cancel_all_button.set_sensitive(current_downloads > 0)

    def _on_cancel_all_clicked(self, _):
        AdapterManager.cancel_download_songs(
            {*self._pending_downloads, *self._current_download_boxes.keys()}
        )
        self.emit("refresh-window", {}, False)

    def _on_download_box_cancel_click(self, _, song_id: str):
        AdapterManager.cancel_download_songs([song_id])

    def _on_retry_all_clicked(self, _):
        AdapterManager.batch_download_songs(
            self._failed_downloads,
            lambda _: None,
            lambda _: None,
        )

    def _create_stack(self, **kwargs: Gtk.Widget) -> Gtk.Stack:
        stack = Gtk.Stack()
        # Hidden panels must not impose their toolbar widths on the active tab.
        stack.set_hhomogeneous(False)
        for name, child in kwargs.items():
            child.connect(
                "song-clicked",
                lambda _, *args: self.emit("song-clicked", *args),
            )
            child.connect(
                "refresh-window",
                lambda _, *args: self.emit("refresh-window", *args),
            )
            stack.add_titled(child, name.lower(), name)
        return stack

    def _create_headerbar(self, stack: Gtk.Stack) -> Gtk.HeaderBar:
        """
        Configure the header bar for the window.
        """
        header = Gtk.HeaderBar()
        header.set_name("main-header")
        header.set_show_close_button(True)
        header.props.title = "Sublime Music"

        # Search
        self.search_entry = _SearchEntry(placeholder_text="Search everything...")
        self.search_entry.connect("focus-in-event", self._on_search_entry_focus)
        self.search_entry.connect("button-press-event", self._on_search_entry_button_press)
        self.search_entry.connect("focus-out-event", self._on_search_entry_loose_focus)
        self.search_entry.connect("changed", self._on_search_entry_changed)
        self.search_entry.connect("stop-search", self._on_search_entry_stop_search)
        header.pack_start(self.search_entry)

        # Search popup
        self._create_search_popup()

        # Stack switcher
        switcher = Gtk.StackSwitcher(stack=stack)
        header.set_custom_title(switcher)
        # Choosing a tab (also the one that is open) leaves the Now Playing view.
        for tab_button in switcher.get_children():
            tab_button.connect("button-release-event", self._on_tab_button_release)

        button_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=5)

        # Downloads
        self.downloads_popover = self._create_downloads_popover()
        self.downloads_menu_button = IconMenuButton(
            "folder-download-symbolic",
            tooltip_text="Show download status",
            popover=self.downloads_popover,
        )
        self.downloads_menu_button.connect("clicked", self._on_downloads_menu_clicked)
        self.downloads_popover.set_relative_to(self.downloads_menu_button)
        button_box.add(self.downloads_menu_button)

        # The settings have a window of their own, opened from the server menu.
        self.settings_window = self._create_settings_window()

        # Server icon, with the server menu
        self.server_connection_popover = self._create_server_connection_popover()
        self.server_connection_menu_button = IconMenuButton(
            "list-add-symbolic",
            tooltip_text="Music provider and settings",
            popover=self.server_connection_popover,
        )
        self.server_connection_menu_button.connect(
            "clicked", self._on_server_connection_menu_clicked
        )
        self.server_connection_popover.set_relative_to(self.server_connection_menu_button)
        button_box.add(self.server_connection_menu_button)

        header.pack_end(button_box)

        return header

    def _create_label(
        self, text: str, *args, halign: Gtk.Align = Gtk.Align.START, **kwargs
    ) -> Gtk.Label:
        label = Gtk.Label(
            *args,
            use_markup=True,
            halign=halign,
            ellipsize=Pango.EllipsizeMode.END,
            **kwargs,
        )
        label.set_markup(text)
        label.get_style_context().add_class("search-result-row")
        return label

    def _create_toggle_menu_button(
        self, label: str, settings_name: str
    ) -> Tuple[Gtk.Box, Gtk.Switch]:
        def on_active_change(toggle: Gtk.Switch, _):
            self._emit_settings_change({settings_name: toggle.get_active()})

        box = Gtk.Box()
        box.add(gtk_label := Gtk.Label(label=label))
        gtk_label.get_style_context().add_class("menu-label")
        switch = Gtk.Switch(active=True)
        switch.connect("notify::active", on_active_change)
        box.pack_end(switch, False, False, 0)
        box.get_style_context().add_class("menu-button")
        return box, switch

    def _create_model_button(
        self,
        text: str,
        clicked_fn: Callable | None = None,
        action_name: str | None = None,
        action_value: GLib.Variant | None = None,
        **kwargs,
    ) -> Gtk.ModelButton:
        model_button = Gtk.ModelButton(text=text, **kwargs)
        model_button.get_style_context().add_class("menu-button")
        if clicked_fn:
            model_button.connect("clicked", clicked_fn)
        if action_name:
            model_button.set_action_name(f"app.{action_name}")
        if action_value is not None:
            model_button.set_action_target_value(action_value)
        return model_button

    def _create_switch_provider_button(self, provider: ProviderConfiguration) -> Gtk.Box:
        box = Gtk.Box()
        provider_name_button = self._create_model_button(
            provider.name,
            action_name="switch-music-provider",
            action_value=GLib.Variant("s", provider.id),
        )
        provider_name_button.connect(
            "clicked", lambda *a: self.server_connection_popover.popdown()
        )
        box.pack_start(provider_name_button, True, True, 0)

        provider_delete_button = IconButton(
            icon_name="user-trash-symbolic",
            tooltip_text=f"Remove the {provider.name} music provider",
        )
        provider_delete_button.connect(
            "clicked", lambda *a: self.server_connection_popover.popdown()
        )
        provider_delete_button.set_action_name("app.remove-music-provider")
        provider_delete_button.set_action_target_value(GLib.Variant("s", provider.id))
        box.pack_end(provider_delete_button, False, False, 0)

        return box

    def _create_downloads_popover(self) -> Gtk.PopoverMenu:
        menu = Gtk.PopoverMenu()
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, name="downloads-menu")

        current_downloads_header = Gtk.Box()
        current_downloads_header.add(
            current_downloads_label := Gtk.Label(
                label="Current Downloads",
                name="menu-header",
            )
        )
        current_downloads_label.get_style_context().add_class("menu-label")
        self.cancel_all_button = IconButton(
            "process-stop-symbolic", "Cancel all downloads", sensitive=False
        )
        self.cancel_all_button.connect("clicked", self._on_cancel_all_clicked)
        current_downloads_header.pack_end(self.cancel_all_button, False, False, 0)
        vbox.add(current_downloads_header)

        self.current_downloads_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL, name="current-downloads-list"
        )
        self._current_downloads_placeholder = Gtk.Label(
            label="<i>No current downloads</i>",
            use_markup=True,
            name="current-downloads-list-placeholder",
        )
        self.current_downloads_box.add(self._current_downloads_placeholder)
        vbox.add(self.current_downloads_box)

        vbox.add(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        clear_cache = self._create_model_button("Clear Cache", menu_name="clear-cache")
        vbox.add(clear_cache)
        menu.add(vbox)

        # Create the "Add song(s) to playlist" sub-menu.
        clear_cache_options = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        # Back button
        clear_cache_options.add(Gtk.ModelButton(inverted=True, centered=True, menu_name="main"))

        # Clear Song File Cache
        menu_items = [
            ("Delete Cached Song Files", self._clear_song_file_cache),
            ("Delete Cached Song Files and Metadata", self._clear_entire_cache),
        ]
        for text, clicked_fn in menu_items:
            clear_song_cache = self._create_model_button(text, clicked_fn=clicked_fn)
            clear_cache_options.pack_start(clear_song_cache, False, True, 0)

        menu.add(clear_cache_options)
        menu.child_set_property(clear_cache_options, "submenu", "clear-cache")

        return menu

    def _create_server_connection_popover(self) -> Gtk.PopoverMenu:
        menu = Gtk.PopoverMenu()
        vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        # Current Server

        self.connected_to_label = self._create_label(
            "<i>No Music Source Selected</i>",
            name="connected-to-label",
            halign=Gtk.Align.CENTER,
        )
        vbox.add(self.connected_to_label)

        self.connected_status_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL, name="connected-status-row"
        )
        self.connected_status_box.pack_start(Gtk.Box(), True, True, 0)

        self.connection_status_icon = Gtk.Image.new_from_icon_name(
            "server-online", Gtk.IconSize.BUTTON
        )
        self.connection_status_icon.set_name("online-status-icon")
        self.connected_status_box.add(self.connection_status_icon)

        self.connection_status_label = Gtk.Label(label="Connected", name="connection-status-label")
        self.connected_status_box.add(self.connection_status_label)

        self.connected_status_box.pack_start(Gtk.Box(), True, True, 0)
        vbox.add(self.connected_status_box)

        # Offline Mode
        offline_box, self.offline_mode_switch = self._create_toggle_menu_button(
            "Offline Mode", "offline_mode"
        )
        vbox.add(offline_box)

        edit_button = self._create_model_button(
            "Edit Server...", action_name="edit-current-music-provider"
        )
        vbox.add(edit_button)

        vbox.add(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

        # Only shown while there is another provider to switch to, see update.
        self.switch_provider_button = self._create_model_button(
            "Switch Music Provider",
            menu_name="switch-provider",
            no_show_all=True,
        )
        vbox.add(self.switch_provider_button)

        add_new_music_provider_button = self._create_model_button(
            "Add New Music Provider...", action_name="add-new-music-provider"
        )
        vbox.add(add_new_music_provider_button)

        vbox.add(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
        vbox.add(self._create_model_button("Settings...", clicked_fn=self._show_settings))
        vbox.add(self._create_model_button("About Sublime Music", clicked_fn=self._show_about))
        menu.add(vbox)

        # Create the "Switch Provider" sub-menu.
        switch_provider_options = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)

        # Back button
        switch_provider_options.add(
            Gtk.ModelButton(inverted=True, centered=True, menu_name="main")
        )

        # Provider Options box
        self.provider_options_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        switch_provider_options.add(self.provider_options_box)

        menu.add(switch_provider_options)
        menu.child_set_property(switch_provider_options, "submenu", "switch-provider")
        return menu

    def _create_settings_window(self) -> Gtk.Window:
        """
        The application settings. The window is created once and hidden when closed, so
        that ``update`` can always set the controls.
        """
        window = Gtk.Window(
            title="Settings",
            transient_for=self,
            destroy_with_parent=True,
            type_hint=Gdk.WindowTypeHint.DIALOG,
        )
        window.set_default_size(820, 600)
        window.connect("delete-event", lambda *_: window.hide() or True)
        window.connect("key-press-event", self._on_settings_key_press)
        # A page per subject, chosen in the sidebar.
        pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        self.settings_pages = pages
        sidebar = Gtk.StackSidebar(stack=pages, name="settings-sidebar")
        layout = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        layout.pack_start(sidebar, False, False, 0)
        layout.pack_start(pages, True, True, 0)
        window.add(layout)

        def add_page(name: str, title: str) -> SettingsPage:
            page = SettingsPage()
            pages.add_titled(page, name, title)
            return page

        # GENERAL
        # ==============================================================================
        general = add_page("general", "General")
        desktop = general.add_group("Desktop")
        self.notification_switch = self._settings_switch(
            desktop,
            "Song Notifications",
            "song_play_notification",
            "Show a notification when another song starts playing.",
        )
        self.mpris_raise_switch = self._settings_switch(
            desktop,
            "Let Other Programs Bring Up the Window",
            "mpris_allow_raise",
            "The desktop's media controls (MPRIS) may focus Sublime Music.",
        )
        self.grab_media_keys_switch = self._settings_switch(
            desktop,
            "Always Take the Media Keys",
            "grab_media_keys",
            "Send the keyboard's media keys to Sublime Music even while another player "
            "is in use (GNOME, Cinnamon and MATE). When off, the desktop decides which "
            "player gets them.",
        )

        # PLAYBACK
        # ==============================================================================
        playback = add_page("playback", "Playback")
        play_queue = playback.add_group("Play Queue")
        self.confirm_queue_replacement_switch = self._settings_switch(
            play_queue,
            "Ask Before Replacing the Play Queue",
            "confirm_queue_replacement",
            "A double click on a song replaces the play queue.",
        )
        self.queue_replacement_warning_size_entry = self._settings_spin_button(
            play_queue,
            "Only Ask When It Is Longer Than",
            1,
            1000,
            1,
            "queue_replacement_warning_size",
            "Songs in the play queue which would be replaced.",
        )
        self.resume_prompt_timeout_entry = self._settings_spin_button(
            play_queue,
            "Hide the Resume Prompt After",
            0,
            600,
            1,
            "resume_prompt_timeout_seconds",
            "Seconds; 0 keeps it until it is answered.",
        )

        devices = playback.add_group("Devices")
        self.chromecast_enabled_switch = self._settings_switch(
            devices,
            "Chromecast",
            "chromecast_enabled",
            "Look for Chromecast devices on the network to play on.",
        )
        self.upnp_enabled_switch = self._settings_switch(
            devices,
            "UPnP / DLNA",
            "upnp_enabled",
            "Look for UPnP / DLNA renderers on the network to play on.",
        )

        # The players' own settings: update() fills them in.
        self.player_settings_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        playback.box.add(self.player_settings_box)

        # LIBRARY
        # ==============================================================================
        library = add_page("library", "Library")
        albums_group = library.add_group("Albums")
        self.go_to_album_fallback_combo = self._settings_combo(
            albums_group,
            "Go to Album From a Filtered View Sorts By",
            {t.name: label for t, label in albums.ALBUM_SORTS_LISTING_EVERY_ALBUM.items()},
            "go_to_album_fallback_sort",
            "Going to an album keeps the albums' sort when it shows every album. From "
            "one that shows only some (random, most played, most recently played, starred, "
            "by year or by genre), it switches to this sort, so that the album is there.",
        )

        song_library = library.add_group("Song Library")
        self.song_library_sync_interval_entry = self._settings_spin_button(
            song_library,
            "Sync Automatically Every",
            0,
            1440,
            5,
            "song_library_sync_interval_minutes",
            "Minutes; 0 only syncs when asked to.",
        )
        self.song_library_sync_page_size_entry = self._settings_spin_button(
            song_library,
            "Songs per Request When Syncing",
            50,
            1000,
            50,
            "song_library_sync_page_size",
            "The sync's progress counts up in steps of this many songs. Fewer songs per "
            "request show progress more often, but the whole sync takes longer.",
        )
        self.song_library_sync_parallel_requests_entry = self._settings_spin_button(
            song_library,
            "Parallel Requests When Syncing",
            1,
            16,
            1,
            "song_library_sync_parallel_requests",
            "How many of those requests are sent to the server at a time. More make the "
            "sync faster, as far as the server keeps up.",
        )

        downloads = library.add_group("Downloads")
        self.allow_song_downloads_switch = self._settings_switch(
            downloads, "Allow Song Downloads", "allow_song_downloads"
        )
        self.download_on_stream_switch = self._settings_switch(
            downloads,
            "Download Songs Which Are Streamed",
            "download_on_stream",
            "Keep a song which is played from the server, to play it from here next time.",
        )
        self.prefetch_songs_entry = self._settings_spin_button(
            downloads,
            "Songs to Fetch Ahead",
            0,
            10,
            1,
            "prefetch_amount",
            "The next songs of the play queue are downloaded before they are played.",
        )
        self.max_concurrent_downloads_entry = self._settings_spin_button(
            downloads, "Downloads at a Time", 0, 10, 1, "concurrent_download_limit"
        )

        # NOW PLAYING
        # ==============================================================================
        now_playing_page = add_page("now-playing", "Now Playing")
        size_group = now_playing_page.add_group(
            "Size", "On top of growing with the window. The cover only grows as far as it fits."
        )
        self.now_playing_cover_size_scale = self._settings_scale(
            size_group, "Cover", 50, 200, "now_playing_cover_size"
        )
        self.now_playing_text_size_scale = self._settings_scale(
            size_group,
            "Text",
            50,
            200,
            "now_playing_text_size",
            "The title of the song and what is under it. The lyrics have a size of their own.",
        )
        details_group = now_playing_page.add_group(
            "Song Details", "What is shown about the song under its title."
        )
        self.song_detail_switches = {
            detail: self._settings_switch(details_group, label, f"now_playing_show_{detail}")
            for detail, label in now_playing.SONG_DETAILS.items()
        }
        lyrics_group = now_playing_page.add_group("Lyrics")
        self.lyrics_size_combo = self._settings_combo(
            lyrics_group,
            "Text Size",
            {size: label for size, (label, _) in now_playing.LYRICS_SIZES.items()},
            "now_playing_lyrics_size",
            "On top of growing with the window.",
        )
        self.lyrics_zoom_switch = self._settings_switch(
            lyrics_group,
            "Enlarge the Line Being Sung",
            "now_playing_lyrics_zoom",
            "When off, the line is only bold.",
        )
        self.lyrics_follow_switch = self._settings_switch(
            lyrics_group,
            "Scroll Lyrics Without Times Along",
            "now_playing_lyrics_follow",
            "Lyrics which don't say when each line is sung scroll with the progress of "
            "the song.",
        )

        self.lyrics_center_without_switch = self._settings_switch(
            lyrics_group,
            "Songs Without Lyrics Move to the Middle",
            "now_playing_center_without_lyrics",
            "On the Lyrics page, the song slides to the middle of the view while it has "
            "no lyrics, and back to the side when the next one has them.",
        )

        visualizer_group = now_playing_page.add_group("Visualizer")
        self.visualizer_enabled_switch = self._settings_switch(
            visualizer_group,
            "Show a Visualizer",
            "visualizer_enabled",
            "Only for playback on this computer. Also switched by the button at the top "
            "of the Now Playing view.",
        )
        self.visualizer_type_combo = self._settings_combo(
            visualizer_group, "Kind", visualizer_types(heavy=False), "visualizer_type"
        )
        self._visualizer_type_combo_heavy = False
        self.visualizer_sensitivity_scale = self._settings_scale(
            visualizer_group,
            "Sensitivity",
            25,
            300,
            "visualizer_sensitivity",
            "How strongly the visualizers react. Raise it for quiet music, lower it "
            "when everything is at the top all the time.",
        )

        self.visualizer_fps_entry = self._settings_spin_button(
            visualizer_group,
            "Frames per Second (at Most)",
            10,
            MAX_FPS,
            5,
            "visualizer_fps",
            "How often the visualizers and the moving cover move. Fewer take less "
            "processor time; more than the screen shows makes no difference.",
        )

        heavy_group = now_playing_page.add_group(
            "Resource-Heavy Visualizers",
            "These take noticeably more processor time while the Now Playing view is "
            "open: the music is measured in more detail and more is drawn.",
        )
        self.visualizer_heavy_switch = self._settings_switch(
            heavy_group,
            "Enable Resource-Heavy Visualizers",
            "visualizer_heavy_enabled",
            "Adds the kinds drawn along the bottom edge of the view (Edge Spectrum, "
            "Edge Wave, Edge Mirror) and the ones drawn behind all of it (Cover Ring, "
            "Ripples, Aurora, Bubbles, Warp Speed, Confetti).",
        )
        self.visualizer_ring_rotates_switch = self._settings_switch(
            heavy_group,
            "The Cover Ring Turns",
            "visualizer_ring_rotates",
            "When off, it turns back to where it started and stays there.",
        )
        self.visualizer_ring_split_switch = self._settings_switch(
            heavy_group,
            "Open the Cover Ring Under the Cover",
            "visualizer_ring_split",
            "Leaves a gap in the ring where the title of the song is.",
        )
        self.visualizer_ring_mirrored_switch = self._settings_switch(
            heavy_group,
            "Mirror the Cover Ring",
            "visualizer_ring_mirrored",
            "Both sides alike: the bass at the top (or at both ends of the opening) and "
            "the treble opposite. When off, it goes from bass to treble once around.",
        )
        self.visualizer_ring_density_scale = self._settings_scale(
            heavy_group,
            "Bands of the Cover Ring",
            100,
            400,
            "visualizer_ring_density",
            "More than the ones which are measured are filled in between those: a "
            "finer ring, which takes hardly more processor time.",
        )
        self.visualizer_ring_style_combo = self._settings_combo(
            heavy_group, "The Cover Ring Is Drawn As", RING_STYLES, "visualizer_ring_style"
        )
        self.visualizer_ring_cover_shift_scale = self._settings_scale(
            heavy_group,
            "Move the Cover Down for the Cover Ring",
            0,
            100,
            "visualizer_ring_cover_shift",
            "So that the top of the ring fits in the view: how much of the room under "
            "the song is used for it.",
        )
        self.visualizer_colorful_switch = self._settings_switch(
            heavy_group,
            "Colourful",
            "visualizer_colorful",
            "When off, the visualizers behind the view only use the colour of the theme.",
        )

        cover_group = now_playing_page.add_group(
            "Moving Cover",
            "One of the resource-heavy things: only while those are enabled. With or "
            "without a visualizer shown.",
        )
        self.visualizer_cover_enabled_switch = self._settings_switch(
            cover_group,
            "The Cover Moves With the Music",
            "visualizer_cover_enabled",
            "Also switched by the button at the top of the Now Playing view.",
        )
        self.visualizer_cover_effect_combo = self._settings_combo(
            cover_group,
            "How",
            COVER_EFFECTS,
            "visualizer_cover_effect",
            "Pulsing follows how loud the bass (or all of the music) is, and shakes "
            "the cover when it gets intense. Bouncing looks for the beats, which "
            "works well for some songs and not at all for others.",
        )
        self.visualizer_cover_bounciness_scale = self._settings_scale(
            cover_group,
            "Bounciness",
            0,
            300,
            "visualizer_cover_bounciness",
            "How far the cover shrinks and grows.",
        )
        self.visualizer_cover_shakiness_scale = self._settings_scale(
            cover_group,
            "Shake Sensitivity",
            0,
            300,
            "visualizer_cover_shakiness",
            "How readily the cover shakes when pulsing: higher shakes sooner and "
            "harder, 0 never.",
        )

        # Everything on this page back to how it comes.
        self.now_playing_reset_button = Gtk.Button(
            label="Reset the Now Playing Settings",
            halign=Gtk.Align.END,
            tooltip_text="Sets everything on this page back to its default",
        )
        self.now_playing_reset_button.get_style_context().add_class("settings-reset")
        self.now_playing_reset_button.connect(
            "clicked", lambda _: self._emit_settings_change(now_playing_defaults())
        )
        now_playing_page.box.add(self.now_playing_reset_button)
        return window

    def _create_player_int_setting(self, option_value: Any, emit_change: Callable) -> Gtk.Box:
        """A number which is only changed once it is confirmed."""
        int_editor_box = Gtk.Box()
        entry = DigitsEntry(width_chars=8, text=str(option_value), sensitive=False)
        int_editor_box.add(entry)
        buttons_box = Gtk.Box()

        edit_button = IconButton("document-edit-symbolic", relief=True)
        confirm_button = IconButton("object-select-symbolic", relief=True)
        cancel_button = IconButton("process-stop-symbolic", relief=True)

        def on_edit_button_click(*a):
            entry.set_sensitive(True)
            buttons_box.remove(edit_button)
            buttons_box.add(cancel_button)
            buttons_box.add(confirm_button)
            buttons_box.show_all()

        def on_cancel_button_click(*a):
            entry.set_text(str(option_value))
            entry.set_sensitive(False)
            buttons_box.remove(cancel_button)
            buttons_box.remove(confirm_button)
            buttons_box.add(edit_button)
            buttons_box.show_all()

        edit_button.connect("clicked", on_edit_button_click)
        confirm_button.connect("clicked", partial(emit_change, lambda _: int(entry.get_text())))
        cancel_button.connect("clicked", on_cancel_button_click)
        buttons_box.add(edit_button)
        int_editor_box.add(buttons_box)
        return int_editor_box

    def _settings_switch(
        self,
        group: SettingsGroup,
        label: str,
        settings_name: str,
        description: Optional[str] = None,
    ) -> Gtk.Switch:
        switch = Gtk.Switch(active=True)
        switch.connect(
            "notify::active",
            lambda *_: self._emit_settings_change({settings_name: switch.get_active()}),
        )
        group.add_row(label, switch, description)
        return switch

    def _settings_spin_button(
        self,
        group: SettingsGroup,
        label: str,
        low: int,
        high: int,
        step: int,
        settings_name: str,
        description: Optional[str] = None,
    ) -> Gtk.SpinButton:
        entry = Gtk.SpinButton.new_with_range(low, high, step)
        entry.connect(
            "value-changed",
            lambda *_: self._emit_settings_change({settings_name: int(entry.get_value())}),
        )
        group.add_row(label, entry, description)
        return entry

    def _settings_scale(
        self,
        group: SettingsGroup,
        label: str,
        low: int,
        high: int,
        settings_name: str,
        description: Optional[str] = None,
    ) -> Gtk.Scale:
        """A setting which is a percentage, chosen with a slider (100 is marked)."""
        scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, low, high, 5)
        scale.set_size_request(220, -1)
        scale.set_value_pos(Gtk.PositionType.LEFT)
        if low < 100 < high:
            scale.add_mark(100, Gtk.PositionType.BOTTOM, None)
        scale.connect("format-value", lambda _, value: f"{int(value)}%")
        pending: List[int] = []

        def emit() -> bool:
            pending.clear()
            self._emit_settings_change({settings_name: int(scale.get_value())})
            return False

        def on_change(_: Gtk.Scale):
            # Not for every step of dragging it: every change saves the settings.
            for timeout in pending:
                GLib.source_remove(timeout)
            pending.clear()
            pending.append(GLib.timeout_add(SETTINGS_SCALE_DELAY_MS, emit))

        scale.connect("value-changed", on_change)
        scale.connect("destroy", lambda _: [GLib.source_remove(t) for t in pending])
        group.add_row(label, scale, description)
        return scale

    def _settings_combo(
        self,
        group: SettingsGroup,
        label: str,
        options: Dict[str, str],
        settings_name: str,
        description: Optional[str] = None,
    ) -> Gtk.ComboBoxText:
        """A setting chosen from ``options`` (value -> label)."""

        def on_change(combo: Gtk.ComboBoxText):
            if (value := combo.get_active_id()) is not None:
                self._emit_settings_change({settings_name: value})

        combo = Gtk.ComboBoxText()
        for value, option_label in options.items():
            combo.append(value, option_label)
        combo.connect("changed", on_change)
        group.add_row(label, combo, description)
        return combo

    def _show_settings(self, *args):
        self.server_connection_popover.popdown()
        self.settings_window.show_all()
        self.settings_window.present()

    def _on_settings_key_press(self, window: Gtk.Window, event: Gdk.EventKey) -> bool:
        if event.keyval == Gdk.KEY_Escape:
            window.hide()
            return True
        return False

    def _create_search_popup(self) -> Gtk.PopoverMenu:
        self.search_popup = Gtk.PopoverMenu(modal=False)

        # Only as tall as the results need (up to 700px, less if the window is short),
        # so that it is small before anything has been searched.
        self.search_results_scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True,
            max_content_height=700,
        )

        search_results_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            name="search-results",
        )
        self.search_results_loading = Gtk.Spinner(active=False, name="search-spinner")
        search_results_box.add(self.search_results_loading)

        # "Type to search" before searching, "No results" for an empty search. The
        # headers and this are managed by _update_search_layout; no_show_all keeps
        # show_all() from showing them regardless.
        self.search_placeholder = Gtk.Label(name="search-placeholder", no_show_all=True)
        search_results_box.add(self.search_placeholder)

        self._search_sections: List[Tuple[Gtk.Label, Gtk.Box]] = []
        for title in ("Songs", "Albums", "Artists", "Playlists"):
            header = self._create_label(title)
            header.get_style_context().add_class("search-result-header")
            header.set_no_show_all(True)
            results = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
            search_results_box.add(header)
            search_results_box.add(results)
            self._search_sections.append((header, results))
        (
            (_, self.song_results),
            (_, self.album_results),
            (_, self.artist_results),
            (_, self.playlist_results),
        ) = self._search_sections

        self.search_results_scroll.add(search_results_box)
        self.search_popup.add(self.search_results_scroll)

        self.search_popup.set_relative_to(self.search_entry)
        # Point at the magnifier icon; the height is set in _show_search.
        self._search_pointing = Gdk.Rectangle()
        self._search_pointing.x = 22
        self._search_pointing.width = 1
        self.search_popup.set_position(Gtk.PositionType.BOTTOM)

    # Event Listeners
    # =========================================================================
    def _on_button_release(self, win: Any, event: Gdk.EventButton) -> bool:
        if not self._event_in_widgets(event, self.search_entry, self.search_popup):
            self._hide_search()

        if not self._event_in_widgets(
            event,
            self.player_controls.device_button,
            self.player_controls.device_popover,
        ):
            self.player_controls.device_popover.popdown()

        if not self._event_in_widgets(
            event,
            self.player_controls.play_queue_button,
            self.player_controls.play_queue_popover,
        ):
            self.player_controls.play_queue_popover.popdown()

        if not self._event_in_widgets(
            event,
            self.player_controls.info_button,
            self.player_controls.info_popover,
        ):
            self.player_controls.info_popover.popdown()

        return False

    def _prompt_confirm_clear_cache(self, title: str, detail_text: str) -> Gtk.ResponseType:
        confirm_dialog = Gtk.MessageDialog(
            transient_for=self.get_toplevel(),
            message_type=Gtk.MessageType.WARNING,
            buttons=(
                Gtk.STOCK_CANCEL,
                Gtk.ResponseType.CANCEL,
                Gtk.STOCK_DELETE,
                Gtk.ResponseType.YES,
            ),
            text=title,
        )
        confirm_dialog.format_secondary_markup(detail_text)
        result = confirm_dialog.run()
        confirm_dialog.destroy()
        return result

    def _clear_song_file_cache(self, _):
        title = "Confirm Delete Song Files"
        detail_text = "Are you sure you want to delete all cached song files? Your song metadata will be preserved."  # noqa: 512
        if self._prompt_confirm_clear_cache(title, detail_text) == Gtk.ResponseType.YES:
            AdapterManager.clear_song_cache()
            self.emit("refresh-window", {}, True)

    def _clear_entire_cache(self, _):
        title = "Confirm Delete Song Files and Metadata"
        detail_text = "Are you sure you want to delete all cached song files and corresponding metadata?"  # noqa: 512
        if self._prompt_confirm_clear_cache(title, detail_text) == Gtk.ResponseType.YES:
            AdapterManager.clear_entire_cache()
            self.emit("refresh-window", {}, True)

    def _on_tab_button_release(self, *args) -> bool:
        self.show_now_playing(False)
        return False

    def _show_about(self, *args) -> Gtk.AboutDialog:
        self.server_connection_popover.popdown()
        about = Gtk.AboutDialog(
            transient_for=self,
            modal=True,
            program_name="Sublime Music (Plus)",
            version=__version__,
            comments=(
                "A native GTK client for Subsonic-compatible music servers.\n"
                "A maintained fork of Sublime Music, with fixes and extra features.\n\n"
                f"GTK {Gtk.get_major_version()}.{Gtk.get_minor_version()}."
                f"{Gtk.get_micro_version()}  •  Python {platform.python_version()}"
            ),
            website=ABOUT_WEBSITE,
            website_label="Source code and bug reports",
            license_type=Gtk.License.GPL_3_0,
            authors=["Sumner Evans (Sublime Music)", "The Sublime Music (Plus) contributors"],
        )
        try:
            icon_file = str(resolve_path("ui/icons/sublime-music.svg"))
            about.set_logo(GdkPixbuf.Pixbuf.new_from_file_at_size(icon_file, 128, 128))
        except Exception:
            about.set_logo_icon_name("sublime-music")
        about.connect("response", lambda dialog, _: dialog.destroy())
        about.present()
        return about

    def _on_downloads_menu_clicked(self, *args):
        self.downloads_popover.popup()
        self.downloads_popover.show_all()

    def _on_server_connection_menu_clicked(self, *args):
        self.server_connection_popover.popup()
        self.server_connection_popover.show_all()

    def _on_search_entry_focus(self, *args):
        self._show_search()

    def _on_search_entry_button_press(self, *args):
        self._show_search()

    def _on_search_entry_loose_focus(self, *args):
        self._hide_search()

    search_idx = 0

    def _cancel_searches(self, *args):
        self.search_idx += 1
        if self._search_timeout_id is not None:
            GLib.source_remove(self._search_timeout_id)
            self._search_timeout_id = None
        for search in self.searches:
            search.cancel()
        self.searches.clear()

    def _on_search_entry_changed(self, entry: Gtk.Entry):
        query = entry.get_text().strip()
        if query == self._last_search_query:
            return

        self._last_search_query = query
        self._cancel_searches()

        if not self.search_popup.is_visible():
            self._show_search()

        if query == "":
            self._search_pending = False
            self._set_search_loading(False)
            self._clear_search_results()
            return

        self._search_pending = True
        self._update_search_layout()
        self._search_timeout_id = GLib.timeout_add(200, self._start_search, query, self.search_idx)

    def _start_search(self, query: str, idx: int) -> bool:
        self._search_timeout_id = None

        def apply_results(result: API.SearchResult) -> bool:
            if idx == self.search_idx:
                self._update_search_results(result)
            return False

        def search_result_callback(result: API.SearchResult):
            GLib.idle_add(apply_results, result)

        def show_search_loading() -> bool:
            # Queued from the search's worker thread, so the search may be over by now.
            if idx == self.search_idx and self._search_pending:
                self._set_search_loading(True)
            return False

        def search_result_done(r: Result):
            try:
                r.result()
            except CancelledError:
                pass
            except Exception:
                logging.exception("Search failed")

            def done() -> bool:
                self.searches.discard(r)
                if idx == self.search_idx:
                    self._search_pending = False
                    self._set_search_loading(False)
                return False

            GLib.idle_add(done)

        search_result = AdapterManager.search(
            query,
            search_callback=search_result_callback,
            before_download=lambda: GLib.idle_add(show_search_loading),
        )
        self.searches.add(search_result)
        search_result.add_done_callback(search_result_done)
        return False

    def _on_search_entry_stop_search(self, entry: Any):
        self.search_popup.popdown()

    # Helper Functions
    # =========================================================================
    def _emit_settings_change(self, changed_settings: Dict[str, Any]):
        if self._updating_settings:
            return
        self.emit("refresh-window", {"__settings__": changed_settings}, False)

    SEARCH_ENTRY_WIDTH = 300  # preferred focused width; the entry can shrink independently
    SEARCH_POPOVER_EXTRA_WIDTH = 50  # extra room for result labels

    def _show_search(self):
        # Prefer a wider entry while focused, without raising the header's minimum.
        self.search_entry.set_natural_width(self.SEARCH_ENTRY_WIDTH)
        # Keep results comfortably wide even when the entry has to shrink: subtract
        # the popover's own padding and border from the preferred results width.
        style = self.search_popup.get_style_context()
        padding = style.get_padding(style.get_state())
        border = style.get_border(style.get_state())
        frame = padding.left + padding.right + border.left + border.right
        self.search_results_scroll.set_size_request(
            self.SEARCH_ENTRY_WIDTH - frame + self.SEARCH_POPOVER_EXTRA_WIDTH, -1
        )
        # Open below the entry's full height, with the same gap as the header bar's other
        # popovers (which point at their whole button).
        self._search_pointing.y = 0
        self._search_pointing.height = self.search_entry.get_allocated_height()
        self.search_popup.set_pointing_to(self._search_pointing)
        # The popover can't extend past the window: allow the space below the entry.
        entry_bottom = self.search_entry.translate_coordinates(
            self, 0, self.search_entry.get_allocated_height()
        )
        if entry_bottom:
            available = self.get_allocated_height() - entry_bottom[1] - 40
            self.search_results_scroll.set_max_content_height(max(100, min(700, available)))
        self.search_popup.show_all()
        self.search_results_loading.hide()
        self._update_search_layout()
        self.search_popup.popup()

    def _hide_search(self):
        self.search_popup.popdown()
        self.search_entry.set_natural_width(0)

    def _set_search_loading(self, loading_state: bool):
        if loading_state:
            self.search_results_loading.start()
            self.search_results_loading.show_all()
        else:
            self.search_results_loading.stop()
            self.search_results_loading.hide()
        self._update_search_layout()

    def _update_search_layout(self):
        """Shows only the headers of sections with results, or the placeholder."""
        any_results = False
        for header, results in self._search_sections:
            has_results = len(results.get_children()) > 0
            header.set_visible(has_results)
            any_results |= has_results

        if not self._last_search_query:
            placeholder = "Type to search"
        elif not any_results and not self._search_pending:
            placeholder = "No results"
        else:
            placeholder = None
        self.search_placeholder.set_text(placeholder or "")
        self.search_placeholder.set_visible(placeholder is not None)

    def _remove_all_from_widget(self, widget: Gtk.Widget):
        for c in widget.get_children():
            widget.remove(c)

    def _create_search_result_row(
        self, text: str, action_name: str, id: str, cover_art_id: Optional[str]
    ) -> Gtk.Button:
        def on_search_row_button_press(*args):
            self.emit("go-to", action_name, id)
            self._hide_search()

        row = Gtk.Button(relief=Gtk.ReliefStyle.NONE)
        row.connect("button-press-event", on_search_row_button_press)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        image = SpinnerImage(image_name="search-artwork", image_size=30)
        box.add(image)
        box.add(self._create_label(text))
        row.add(box)

        def image_callback(f: Result):
            image.set_loading(False)
            image.set_from_file(f.result())

        artwork_future = AdapterManager.get_cover_art_uri(cover_art_id, "file")
        artwork_future.add_done_callback(lambda f: GLib.idle_add(image_callback, f))

        return row

    def _clear_search_results(self):
        self._remove_all_from_widget(self.song_results)
        self._remove_all_from_widget(self.album_results)
        self._remove_all_from_widget(self.artist_results)
        self._remove_all_from_widget(self.playlist_results)
        self._update_search_layout()

    def _update_search_results(self, search_results: API.SearchResult):
        self._clear_search_results()

        # Songs
        if search_results.songs is not None:
            for song in search_results.songs:
                label_text = util.dot_join(
                    f"<b>{song.title}</b>",
                    song.artist.name if song.artist else None,
                )
                assert song.album and song.album.id
                self.song_results.add(
                    self._create_search_result_row(
                        bleach.clean(label_text), "album", song.album.id, song.cover_art
                    )
                )

            self.song_results.show_all()

        # Albums
        if search_results.albums is not None:
            for album in search_results.albums:
                label_text = util.dot_join(
                    f"<b>{album.name}</b>",
                    album.artist.name if album.artist else None,
                )
                assert album.id
                self.album_results.add(
                    self._create_search_result_row(
                        bleach.clean(label_text), "album", album.id, album.cover_art
                    )
                )

            self.album_results.show_all()

        # Artists
        if search_results.artists is not None:
            for artist in search_results.artists:
                assert artist.id
                self.artist_results.add(
                    self._create_search_result_row(
                        bleach.clean(artist.name),
                        "artist",
                        artist.id,
                        artist.artist_image_url,
                    )
                )

            self.artist_results.show_all()

        # Playlists
        if search_results.playlists is not None:
            for playlist in search_results.playlists:
                self.playlist_results.add(
                    self._create_search_result_row(
                        bleach.clean(playlist.name),
                        "playlist",
                        playlist.id,
                        playlist.cover_art,
                    )
                )

            self.playlist_results.show_all()

        self._update_search_layout()

    def _event_in_widgets(self, event: Gdk.EventButton, *widgets) -> bool:
        for widget in widgets:
            if not widget.is_visible():
                continue

            _, win_x, win_y = Gdk.Window.get_origin(self.get_window())
            widget_x, widget_y = widget.translate_coordinates(self, 0, 0)
            allocation = widget.get_allocation()

            bound_x = (win_x + widget_x, win_x + widget_x + allocation.width)
            bound_y = (win_y + widget_y, win_y + widget_y + allocation.height)

            # If the event is in this widget, return True immediately.
            if (bound_x[0] <= event.x_root <= bound_x[1]) and (
                bound_y[0] <= event.y_root <= bound_y[1]
            ):
                return True

        return False


class DownloadStatusBox(Gtk.Box):
    __gsignals__ = {
        "cancel-clicked": (GObject.SignalFlags.RUN_FIRST, GObject.TYPE_NONE, (str,)),
        "retry-clicked": (GObject.SignalFlags.RUN_FIRST, GObject.TYPE_NONE, (str,)),
    }

    def __init__(self, song_id: str):
        Gtk.Box.__init__(self, orientation=Gtk.Orientation.HORIZONTAL)

        self.song = AdapterManager.get_song_details(song_id).result()

        image = SpinnerImage(image_size=30, image_name="current-downloads-cover-art-image")
        self.add(image)

        artist = self.song.artist.name if self.song.artist else None
        label_text = util.dot_join(f"<b>{self.song.title}</b>", artist)
        self.song_label = Gtk.Label(
            label=bleach.clean(label_text),
            ellipsize=Pango.EllipsizeMode.END,
            max_width_chars=30,
            name="currently-downloading-song-title",
            use_markup=True,
            halign=Gtk.Align.START,
        )
        self.pack_start(self.song_label, True, True, 5)

        self.download_progress = Gtk.ProgressBar(show_text=True)
        self.add(self.download_progress)

        self.cancel_button = IconButton("process-stop-symbolic", tooltip_text="Cancel download")
        self.cancel_button.connect("clicked", lambda *a: self.emit("cancel-clicked", self.song.id))
        self.add(self.cancel_button)

        def image_callback(f: Result):
            image.set_loading(False)
            image.set_from_file(f.result())

        artwork_future = AdapterManager.get_cover_art_uri(self.song.cover_art, "file")
        artwork_future.add_done_callback(lambda f: GLib.idle_add(image_callback, f))

    def update_progress(self, progress_fraction: float):
        self.download_progress.set_fraction(progress_fraction)
