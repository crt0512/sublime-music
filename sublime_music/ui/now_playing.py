"""
The Now Playing view: the playing song with a big cover, next to its lyrics or the play
queue. It takes the place of the tabs' content while it is shown (see MainWindow).
"""

import time
from bisect import bisect_right
from datetime import timedelta
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Tuple

import bleach
import cairo
from gi.repository import Gdk, GLib, GObject, Gtk, Pango

from ..adapters import AdapterManager, CacheMissError, Result, api_objects as API
from ..config import AppConfiguration
from . import util
from .common import IconButton, IconToggleButton, SpinnerImage
from .scenes import DEFAULT_RING_STYLE, RING_STYLES, options as scene_options
from .visualizer import (
    COVER_EFFECTS,
    DEFAULT_COVER_EFFECT,
    DEFAULT_FPS,
    MAX_FPS,
    FrameLimit,
    DEFAULT_VISUALIZER_TYPE,
    CoverMotion,
    LevelsFeed,
    SceneCanvas,
    Visualizer,
    placement,
    visualizer_types,
)

# The sizes of the view at scale 1: the scale follows the size of the view (see
# NowPlayingPanel.scale_for), so that a big window gets a big cover and big lyrics.
COVER_SIZE = 280
LYRICS_FONT_PX = 16
FONT_PX = {
    "#now-playing-title": 21,
    "#now-playing-artist": 16,
    "#now-playing-album": 13,
    "#now-playing-format": 13,
    "#now-playing-lyrics-message": 14,
    "#now-playing-lyrics .lyrics-line": LYRICS_FONT_PX,
}
# The view is this size (or bigger) at scale 1; the scale stays within these limits.
SCALE_1_SIZE = (1000, 600)
MIN_SCALE, MAX_SCALE = 0.95, 2.5
# The visualizer is as wide as the cover and this much of its height. The ones along the
# bottom edge of the view are this high at scale 1.
VISUALIZER_HEIGHT = 0.28
EDGE_VISUALIZER_HEIGHT = 110
# The sizes of the lyrics there are to choose from (the value of the
# ``now_playing_lyrics_size`` setting -> label, how much bigger than LYRICS_FONT_PX).
LYRICS_SIZES: Dict[str, Tuple[str, float]] = {
    "small": ("Small", 0.85),
    "normal": ("Normal", 1.0),
    "large": ("Large", 1.25),
    "huge": ("Huge", 1.6),
}
DEFAULT_LYRICS_SIZE = "normal"
# The room around the cover and what is under it.
SONG_BOX_MARGIN = 20
# How long the song takes to slide to the middle of the view when it is shown alone.
SONG_SLIDE_MS = 450
# What can be told about the song under its title (each has a setting,
# ``now_playing_show_<detail>``), and what the settings call it.
SONG_DETAILS: Dict[str, str] = {
    "artist": "Artist",
    "album": "Album",
    "year": "Year",
    "format": "File Format",
    "bit_rate": "Bit Rate",
}
# Lyrics without times follow the song by its progress. They are moved there right away,
# unless that is further than this (pixels; after a seek, say): then they scroll there.
UNSYNCED_LYRICS_JUMP = 60

# Where in the lyrics (0 = top, 1 = bottom of what is seen) the line being sung is kept.
LYRICS_FOCUS = 0.4
LYRICS_SCROLL_MS = 380
# The line being sung is this much bigger than the others (the font size of ".sung" in
# the style sheet), and takes this long to grow and to shrink back.
LYRICS_SUNG_ZOOM = 1.18
LYRICS_ZOOM_MS = 200
# The player tells where the song is only about ten times a second. In between, the
# lyrics go on by themselves (this often, seconds), for at most this long (when the
# player says nothing for longer, the song is paused or loading).
LYRICS_TICK_MS = 33
LYRICS_MAX_AHEAD = 0.3
# A line is marked this long (seconds) before it starts: by the time it has grown, it
# is being sung.
LYRICS_LEAD = 0.12
# The lyrics don't follow the song for this long (seconds) after they were scrolled by
# hand.
LYRICS_HANDS_OFF = 4.0


def ease_in_out(t: float) -> float:
    """
    Slow, fast, slow: where a movement is after the fraction ``t`` of its time.

    >>> [ease_in_out(t) for t in (0, 0.5, 1)]
    [0.0, 0.5, 1.0]
    >>> ease_in_out(0.25) < 0.25 < 0.75 < ease_in_out(0.75)
    True
    """
    t = max(0.0, min(1.0, t))
    return 4 * t**3 if t < 0.5 else 1 - (-2 * t + 2) ** 3 / 2


def ease_out(t: float) -> float:
    """
    Fast right away, then slowing down: for what has to feel prompt.

    >>> [ease_out(t) for t in (0, 1)]
    [0.0, 1.0]
    >>> ease_out(0.25) > 0.5
    True
    """
    t = max(0.0, min(1.0, t))
    return 1 - (1 - t) ** 3


def percent(app_config: Any, setting: str, default: int = 100) -> float:
    """
    A setting which is a percentage, as a factor.

    >>> from types import SimpleNamespace as S
    >>> percent(S(loudness=150), "loudness"), percent(S(), "loudness"), percent(S(a="x"), "a")
    (1.5, 1.0, 1.0)
    """
    try:
        return max(0.0, float(getattr(app_config, setting, default)) / 100)
    except (TypeError, ValueError):
        return default / 100


def animations_enabled() -> bool:
    settings = Gtk.Settings.get_default()
    return bool(settings and settings.get_property("gtk-enable-animations"))


class Animation:
    """Moves a value from where it is to a target over some time."""

    def __init__(
        self,
        widget: Gtk.Widget,
        duration_ms: int,
        apply: Callable[[float], None],
        ease: Callable[[float], float] = ease_in_out,
    ):
        """
        :param widget: the widget whose frame clock paces the animation.
        :param apply: called with every value on the way, the target being the last.
        :param ease: where the movement is after a fraction of its time.
        """
        self._ease = ease
        self._widget = widget
        self._duration = duration_ms * 1000  # the frame clock counts microseconds
        self._apply = apply
        self._tick: Optional[int] = None
        self._from = self._to = self.value = 0.0
        self._started: Optional[int] = None

    @property
    def running(self) -> bool:
        return self._tick is not None

    def stop(self):
        if self._tick is not None:
            self._widget.remove_tick_callback(self._tick)
            self._tick = None

    def jump_to(self, value: float):
        self.stop()
        self.value = value
        self._apply(value)

    def move_to(self, target: float):
        """Animates from the current value (wherever a running animation got)."""
        if not self._widget.get_mapped() or not animations_enabled():
            self.jump_to(target)
            return
        self._from, self._to, self._started = self.value, target, None
        if self._tick is None:
            self._tick = self._widget.add_tick_callback(self._on_tick)

    def _on_tick(self, _: Gtk.Widget, frame_clock: Gdk.FrameClock) -> bool:
        now = frame_clock.get_frame_time()
        if self._started is None:
            self._started = now
        fraction = (now - self._started) / self._duration
        if fraction >= 1:
            self._tick = None
            self.value = self._to
            self._apply(self._to)
            return False
        self.value = self._from + (self._to - self._from) * self._ease(fraction)
        self._apply(self.value)
        return True


class Backed(Gtk.Overlay):
    """
    Some content with a backdrop drawn behind it. (A Gtk.Overlay can only lay widgets
    over its child, so the backdrop is the child and the content lies over it; the
    content is what the size goes by, though.)
    """

    def __init__(self, backdrop: Gtk.Widget, content: Gtk.Widget):
        Gtk.Overlay.__init__(self)
        self.content = content
        self.add(backdrop)
        self.add_overlay(content)

    def do_get_preferred_width(self) -> Tuple[int, int]:
        return self.content.get_preferred_width()

    def do_get_preferred_height(self) -> Tuple[int, int]:
        return self.content.get_preferred_height()

    def do_get_preferred_height_for_width(self, width: int) -> Tuple[int, int]:
        return self.content.get_preferred_height_for_width(width)

    def do_get_preferred_width_for_height(self, height: int) -> Tuple[int, int]:
        return self.content.get_preferred_width_for_height(height)


class Still(Gtk.Box):
    """
    A box of things which rarely look different (buttons, say) on top of something that
    is redrawn all the time (the scenes of the visualizer). GTK draws everything in an
    area which is redrawn, so the buttons would be drawn for every frame of the scene,
    which takes much longer than the scene itself. This keeps a picture of them and
    shows that, until one of them changes.
    """

    # After a change, the things are drawn as usual for this long: they may fade from
    # one look to the other.
    SETTLE_SECONDS = 0.5
    # Room around the box for what its children draw outside of it (shadows).
    PAD = 8

    def __init__(self, **kwargs):
        Gtk.Box.__init__(self, **kwargs)
        self._picture: Optional[cairo.Surface] = None
        self._picture_size: Optional[Tuple[int, int, int]] = None
        self._live_until = 0.0
        self._watched: Dict[Gtk.Widget, List[int]] = {}
        self.connect("map", lambda _: self.touch())
        self.connect("destroy", self._on_destroy)

    def _on_destroy(self, _: Any):
        self._watched.clear()
        self._picture = None

    def touch(self, *_: Any):
        """Something looks different (or is about to): the picture is of no use."""
        self._picture = None
        self._live_until = time.monotonic() + self.SETTLE_SECONDS
        self._watch(self)
        self.queue_draw()

    def _watch(self, widget: Gtk.Widget):
        """Has every widget in the box tell when it changes (new ones too)."""
        if widget not in self._watched:
            # Pointer over it, pressed, focused, insensitive...; another theme; another
            # size; and any property (the text of a label, the icon of an image).
            self._watched[widget] = [
                widget.connect(signal, self._on_changed)
                for signal in ("state-flags-changed", "style-updated", "size-allocate", "notify")
            ]
        if isinstance(widget, Gtk.Container):
            widget.forall(self._watch)

    def _on_changed(self, *_: Any):
        # (Not while it is drawn: drawing must not ask for more drawing.)
        if self._picture is not None or time.monotonic() >= self._live_until:
            self.touch()
        else:
            self._live_until = time.monotonic() + self.SETTLE_SECONDS

    def do_draw(self, context: Any) -> bool:
        window = self.get_window()
        if window is None or time.monotonic() < self._live_until:
            return Gtk.Box.do_draw(self, context)
        width, height = self.get_allocated_width(), self.get_allocated_height()
        size = (width, height, self.get_scale_factor())
        picture = self._picture
        if picture is None or size != self._picture_size:
            picture = created = window.create_similar_surface(
                cairo.CONTENT_COLOR_ALPHA, width + 2 * self.PAD, height + 2 * self.PAD
            )
            self._picture, self._picture_size = picture, size
            onto = cairo.Context(created)
            onto.translate(self.PAD, self.PAD)
            Gtk.Box.do_draw(self, onto)
        context.set_source_surface(picture, -self.PAD, -self.PAD)
        context.paint()
        return False


class ChoiceButton(Gtk.MenuButton):
    """
    A button which says what is chosen, and opens a popover with a list to choose from
    (like the ones of the play queue and the downloads: it stays inside the window,
    which the list of a drop down does not). Used like a Gtk.ComboBoxText.
    """

    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_FIRST, GObject.TYPE_NONE, ())}

    MAX_LIST_HEIGHT = 420

    def __init__(self, **kwargs):
        Gtk.MenuButton.__init__(self, **kwargs)
        self._choices: List[Tuple[str, str]] = []  # (id, label)
        self._active: Optional[str] = None

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        self._label = Gtk.Label(xalign=0)
        box.pack_start(self._label, True, True, 0)
        box.pack_end(
            Gtk.Image.new_from_icon_name("pan-down-symbolic", Gtk.IconSize.BUTTON), False, False, 0
        )
        box.show_all()
        self.add(box)

        self._list = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE, name="choice-list")
        self._list.connect("row-activated", self._on_row_activated)
        scroll = Gtk.ScrolledWindow(
            hscrollbar_policy=Gtk.PolicyType.NEVER,
            propagate_natural_height=True,
            propagate_natural_width=True,
            max_content_height=self.MAX_LIST_HEIGHT,
        )
        scroll.add(self._list)
        scroll.show_all()
        self.popover = Gtk.Popover(name="choice-popover")
        self.popover.add(scroll)
        self.set_popover(self.popover)

    def append(self, id_: str, label: str):
        self._choices.append((id_, label))
        row = Gtk.ListBoxRow()
        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        box.pack_start(Gtk.Label(label=label, xalign=0), True, True, 0)
        check = Gtk.Image.new_from_icon_name("object-select-symbolic", Gtk.IconSize.MENU)
        check.set_opacity(0.0)
        box.pack_end(check, False, False, 0)
        row.add(box)
        row.choice, row.check = id_, check
        row.show_all()
        self._list.add(row)
        # The button is as wide as its longest choice: it does not change its size with
        # what is chosen.
        self._label.set_width_chars(max(len(label) for _, label in self._choices))

    def remove_all(self):
        self._choices = []
        self._active = None
        self._label.set_text("")
        for row in self._list.get_children():
            self._list.remove(row)

    def get_model(self) -> List[Tuple[str, str]]:
        """The choices, as (label, id) (the columns of a Gtk.ComboBoxText's model)."""
        return [(label, id_) for id_, label in self._choices]

    def get_active_id(self) -> Optional[str]:
        return self._active

    def set_active_id(self, id_: Optional[str]) -> bool:
        labels = dict(self._choices)
        if id_ not in labels:
            return False
        if id_ != self._active:
            self._active = id_
            self._label.set_text(labels[id_])
            for row in self._list.get_children():
                row.check.set_opacity(1.0 if row.choice == id_ else 0.0)
            self.emit("changed")
        return True

    def _on_row_activated(self, _: Gtk.ListBox, row: Gtk.ListBoxRow):
        self.popover.popdown()
        self.set_active_id(row.choice)


class SlidingBody(Gtk.Box):
    """
    Two halves side by side, the first of which can slide to the middle (``slide`` from
    0, in its half, to 1, in the middle): for showing it alone.
    """

    def __init__(self, spacing: int = 0):
        Gtk.Box.__init__(
            self, orientation=Gtk.Orientation.HORIZONTAL, homogeneous=True, spacing=spacing
        )
        self.slide = 0.0

    def set_slide(self, slide: float):
        self.slide = slide
        self.queue_allocate()

    def do_size_allocate(self, allocation: Gdk.Rectangle):
        Gtk.Box.do_size_allocate(self, allocation)
        children = self.get_children()
        if self.slide <= 0 or len(children) != 2 or not children[0].get_visible():
            return
        half = Gdk.Rectangle()
        half.width = max(1, (allocation.width - self.get_spacing()) // 2)
        half.height = allocation.height
        half.x = allocation.x + round((allocation.width - half.width) / 2 * min(1.0, self.slide))
        half.y = allocation.y
        children[0].size_allocate(half)


class SlideUpOverlay(Gtk.EventBox):
    """
    Shows its content, and a panel which slides up over it from the bottom edge and back
    down off it. (A Gtk.Stack can do that too, but only with its own, rather linear
    looking, easing.)
    """

    def __init__(self, content: Gtk.Widget, panel: Gtk.Widget, duration_ms: int):
        # An event box for its window: it clips the panel while it slides.
        Gtk.EventBox.__init__(self)
        self.panel = panel
        self.panel_shown = False
        # How much of the panel is up: 0 (none of it) to 1 (it covers the content).
        self._animation = Animation(self, duration_ms, self._set_position)
        self._overlay = Gtk.Overlay()
        self._overlay.add(content)
        # The content is not drawn while the panel covers all of it. (GTK draws what is
        # under something else too, and the panel may be redrawn many times a second.)
        content.connect("draw", lambda *_: self.covers_content)
        panel.set_no_show_all(True)
        self._overlay.add_overlay(panel)
        self._overlay.connect("get-child-position", self._on_get_child_position)
        self.add(self._overlay)

    def add_overlay(self, widget: Gtk.Widget):
        """Lays ``widget`` over the content and the panel."""
        self._overlay.add_overlay(widget)

    @property
    def position(self) -> float:
        return self._animation.value

    @property
    def covers_content(self) -> bool:
        """Whether nothing of the content can be seen for the panel."""
        return self.panel_shown and self.position >= 1 and self.panel.get_mapped()

    def show_panel(self, show: bool):
        if show == self.panel_shown:
            return
        self.panel_shown = show
        if show:
            self.panel.set_no_show_all(False)
            self.panel.show_all()
            self.panel.set_no_show_all(True)
        self._animation.move_to(1.0 if show else 0.0)

    def _set_position(self, position: float):
        if position <= 0 and not self.panel_shown:
            self.panel.hide()
        self._overlay.queue_allocate()

    def _on_get_child_position(
        self, overlay: Gtk.Overlay, widget: Gtk.Widget, allocation: Gdk.Rectangle
    ) -> bool:
        if widget is not self.panel:
            return False
        width, height = overlay.get_allocated_width(), overlay.get_allocated_height()
        allocation.x = 0
        allocation.y = round(height * (1 - self.position))
        allocation.width = width
        allocation.height = height
        return True


class NowPlayingPanel(Gtk.Box):
    __gsignals__ = {
        # The view wants to be left.
        "close": (GObject.SignalFlags.RUN_FIRST, GObject.TYPE_NONE, ()),
        # A line of synced lyrics was clicked: play from there (seconds into the song).
        "seek": (GObject.SignalFlags.RUN_FIRST, GObject.TYPE_NONE, (float,)),
        # Settings were changed in the view: a dict of the setting's name -> new value.
        "settings-changed": (GObject.SignalFlags.RUN_FIRST, GObject.TYPE_NONE, (object,)),
    }

    def __init__(self, play_queue_list: Gtk.TreeView):
        """
        :param play_queue_list: a list of the play queue to show on the queue page (see
            ``PlayerControls.create_play_queue_view``).
        """
        Gtk.Box.__init__(self, orientation=Gtk.Orientation.VERTICAL, name="now-playing")
        self.play_queue_list = play_queue_list
        self._song: Optional[API.Song] = None
        self._offline_mode = False
        self._cover_order_token = 0
        # The lyrics which are shown, and the song they were (or are being) loaded for.
        self._lyrics: Optional[API.Lyrics] = None
        self._lyrics_song_id: Optional[str] = None
        self._lyrics_token = 0
        self._line_starts: List[timedelta] = []
        self._current_line: Optional[int] = None
        self._progress: Optional[timedelta] = None
        self._progress_at = 0.0
        self._lyrics_tick: Optional[int] = None
        self._lyrics_scrolled_by_hand_at: Optional[float] = None
        self._scale: Optional[float] = None
        self._layout: Optional[Tuple] = None
        self._rescale_timeout: Optional[int] = None
        self._updating_settings = False
        # Settings (see update()).
        self._heavy_visualizers = False
        self._cover_effect = DEFAULT_COVER_EFFECT
        self._cover_bounciness = self._cover_shakiness = 1.0
        self._shown_details = set(SONG_DETAILS)
        self._cover_size = self._text_size = 1.0
        self._ring_cover_shift = 0.0
        self._lyrics_size = 1.0
        self._sung_zoom = LYRICS_SUNG_ZOOM
        self._follow_unsynced_lyrics = True
        self._center_without_lyrics = True
        self._lyrics_missing = False
        self._song_alone = 0.0
        self.levels = LevelsFeed()
        self._style_provider = Gtk.CssProvider()
        if screen := Gdk.Screen.get_default():
            Gtk.StyleContext.add_provider_for_screen(
                screen, self._style_provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 1
            )

        # Top row: leave on the left, lyrics/queue on the right.
        # (Still: the scenes are drawn behind it, many times a second.)
        top = Still(orientation=Gtk.Orientation.HORIZONTAL, margin=8)
        close_button = IconButton("chevron-down-symbolic", "Back to the library", relief=True)
        close_button.connect("clicked", lambda _: self.emit("close"))
        top.pack_start(close_button, False, False, 0)

        self.pages = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        top.pack_end(Gtk.StackSwitcher(stack=self.pages), False, False, 0)

        # The visualizer: on/off, and which one.
        visualizer_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, margin_end=12)
        visualizer_box.get_style_context().add_class("linked")
        self.visualizer_button = IconToggleButton(
            "visualizer-symbolic", "Show a visualizer of the music", relief=True
        )
        self.visualizer_button.connect("toggled", self._on_visualizer_toggled)
        visualizer_box.add(self.visualizer_button)
        self.visualizer_type = ChoiceButton(tooltip_text="The kind of visualizer")
        for kind, label in visualizer_types(heavy=False).items():
            self.visualizer_type.append(kind, label)
        self.visualizer_type.set_active_id(DEFAULT_VISUALIZER_TYPE)
        self.visualizer_type.set_no_show_all(True)
        self.visualizer_type.connect("changed", self._on_visualizer_type_changed)
        visualizer_box.add(self.visualizer_type)
        top.pack_end(visualizer_box, False, False, 0)

        # The cover moving with the music (one of the resource heavy things: only there
        # when those are enabled).
        self.cover_motion_button = IconToggleButton(
            "cover-motion-symbolic",
            "Move the cover with the music",
            relief=True,
            margin_end=12,
        )
        self.cover_motion_button.get_child().show_all()  # only the button is hidden
        self.cover_motion_button.set_no_show_all(True)
        self.cover_motion_button.connect("toggled", self._on_cover_motion_toggled)
        top.pack_end(self.cover_motion_button, False, False, 0)
        # (The top row and what is under it are packed together further down, over the
        # scenes: those may be drawn behind the buttons too.)

        self.body = body = SlidingBody(spacing=20)
        # The song slides to the middle when it is shown alone (the "song" page).
        self._song_slide = Animation(body, SONG_SLIDE_MS, self._slide_song_to)

        # The song.
        self.song_box = song_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            valign=Gtk.Align.CENTER,
            margin=SONG_BOX_MARGIN,
            spacing=4,
        )
        self.artwork = SpinnerImage(
            loading=False, image_name="now-playing-artwork", image_size=COVER_SIZE
        )
        self.artwork.set_size_request(COVER_SIZE, COVER_SIZE)
        self.cover = MovingCover(self.artwork, self.levels)
        self.cover.set_halign(Gtk.Align.CENTER)
        self.cover.set_margin_bottom(12)
        song_box.add(self.cover)

        def make_label(name: str) -> Gtk.Label:
            return Gtk.Label(
                name=name,
                use_markup=True,
                justify=Gtk.Justification.CENTER,
                ellipsize=Pango.EllipsizeMode.END,
                # So that long titles ellipsize instead of widening the window.
                max_width_chars=30,
            )

        self.song_title = make_label("now-playing-title")
        self.song_title.set_line_wrap(True)
        self.song_title.set_lines(2)
        self.artist_name = make_label("now-playing-artist")
        self.album_name = make_label("now-playing-album")
        self.song_format = make_label("now-playing-format")
        for label in (self.song_title, self.artist_name, self.album_name, self.song_format):
            song_box.add(label)

        self.visualizer = Visualizer(self.levels)
        self.visualizer.set_halign(Gtk.Align.CENTER)
        self.visualizer.set_margin_top(16)
        song_box.add(self.visualizer)
        body.pack_start(song_box, True, True, 0)

        # Lyrics page.
        self.lyrics_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        self.lyrics_scroll.connect("scroll-event", self._on_lyrics_scrolled_by_hand)
        # The lines move under a pointer which stays where it is.
        self.lyrics_scroll.get_vadjustment().connect(
            "value-changed", lambda _: self._point_at_row(self._lyrics_row_under_pointer())
        )
        self._lyrics_scrolling = Animation(
            self.lyrics_scroll,
            LYRICS_SCROLL_MS,
            self._scroll_lyrics_to,
            ease_out,
        )
        self.lyrics_box = lyrics_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.lyrics_message = Gtk.Label(
            name="now-playing-lyrics-message",
            valign=Gtk.Align.CENTER,
            vexpand=True,
            wrap=True,
            justify=Gtk.Justification.CENTER,
        )
        lyrics_box.pack_start(self.lyrics_message, True, True, 0)
        self.lyrics_list = Gtk.ListBox(
            name="now-playing-lyrics",
            selection_mode=Gtk.SelectionMode.NONE,
            activate_on_single_click=True,
        )
        self.lyrics_list.connect("row-activated", self._on_lyrics_row_activated)
        # A list box takes the whole width of a row's place for the row, whatever it is
        # allocated: which line the pointer is on, and what a click is for, is told here.
        self._pointed_row: Optional[Gtk.ListBoxRow] = None
        self.lyrics_list.add_events(
            Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.ENTER_NOTIFY_MASK
            | Gdk.EventMask.LEAVE_NOTIFY_MASK
        )
        self.lyrics_list.connect("motion-notify-event", self._on_lyrics_pointer_moved)
        self.lyrics_list.connect("enter-notify-event", self._on_lyrics_pointer_moved)
        # (Leaving too: the list is "left" for the row inside it and around a click, with
        # the pointer still on the line.)
        self.lyrics_list.connect("leave-notify-event", self._on_lyrics_pointer_moved)
        self.lyrics_list.connect("button-press-event", self._on_lyrics_button_press)
        lyrics_box.pack_start(self.lyrics_list, True, True, 0)
        # One of the two is shown, whatever show_all() is called on.
        self.lyrics_message.set_no_show_all(True)
        self.lyrics_list.set_no_show_all(True)
        self.lyrics_scroll.add(lyrics_box)
        self.pages.add_titled(self.lyrics_scroll, "lyrics", "Lyrics")

        # Queue page.
        queue_scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER)
        queue_scroll.add(play_queue_list)
        self.pages.add_titled(queue_scroll, "queue", "Queue")
        # Nothing beside the song: it has the view to itself. (The first of the buttons,
        # though the lyrics stay what the view opens with.)
        song_page = Gtk.Box()
        self.pages.add_titled(song_page, "song", "Song")
        self.pages.child_set_property(song_page, "position", 0)
        self.lyrics_scroll.show()
        self.pages.set_visible_child(self.lyrics_scroll)

        body.pack_start(self.pages, True, True, 0)

        # The visualizers along the bottom edge are laid over the song and the lyrics.
        self.edge_visualizer = Visualizer(self.levels, name="now-playing-edge-visualizer")
        self.edge_visualizer.set_valign(Gtk.Align.END)
        # The scenes are drawn behind all of it, the row of buttons at the top included
        # (what reaches up from the cover, like the Cover Ring, is not cut off there).
        self.scene = SceneCanvas(self.levels, self._cover_in_scene)
        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        content.pack_start(top, False, False, 0)
        content.pack_start(body, True, True, 0)
        body_overlay = Backed(self.scene, content)
        body_overlay.add_overlay(self.edge_visualizer)
        body_overlay.set_overlay_pass_through(self.edge_visualizer, True)
        self.pack_start(body_overlay, True, True, 0)

        self._show_song(None)
        self.pages.connect("notify::visible-child-name", self._on_page_changed)
        # The lyrics are only loaded while they can be seen.
        self.connect("map", lambda _: self._load_lyrics_if_needed())
        self.connect("map", self._update_lyrics_tick)
        self.connect("unmap", self._update_lyrics_tick)
        self.connect("size-allocate", self._on_size_allocate)
        self.connect("destroy", self._on_destroy)
        self._apply_layout(1.0, COVER_SIZE, 0, 0)

    def _on_destroy(self, _: Any):
        if self._rescale_timeout is not None:
            GLib.source_remove(self._rescale_timeout)
            self._rescale_timeout = None
        if self._lyrics_tick is not None:
            GLib.source_remove(self._lyrics_tick)
            self._lyrics_tick = None
        if screen := Gdk.Screen.get_default():
            Gtk.StyleContext.remove_provider_for_screen(screen, self._style_provider)

    # Size
    # =========================================================================
    @staticmethod
    def scale_for(width: int, height: int) -> float:
        """
        How much bigger than COVER_SIZE and FONT_PX things are in a view of this size.

        >>> NowPlayingPanel.scale_for(720, 600), NowPlayingPanel.scale_for(1440, 840)
        (0.95, 1.4)
        >>> NowPlayingPanel.scale_for(8000, 4000)
        2.5
        """
        scale = min(width / SCALE_1_SIZE[0], height / SCALE_1_SIZE[1])
        # In steps, so that resizing the window does not relayout for every pixel.
        return max(MIN_SCALE, min(MAX_SCALE, round(scale * 20) / 20))

    @staticmethod
    def cover_size_for(
        width: int,
        height: int,
        scale: float,
        visualizer: bool,
        cover: float = 1.0,
        text: float = 1.0,
    ) -> int:
        """
        The size of the cover in a view of this size: as the scale says, as long as it
        fits its half of the view, above the song's details (and the visualizer).

        >>> NowPlayingPanel.cover_size_for(1440, 840, 1.4, False)
        390
        >>> NowPlayingPanel.cover_size_for(720, 600, 0.95, False)
        260
        >>> NowPlayingPanel.cover_size_for(720, 400, 0.95, True)
        110

        ``cover`` and ``text`` are how much bigger than that the user wants the cover
        and the text about the song (which the cover leaves room for):

        >>> NowPlayingPanel.cover_size_for(1440, 840, 1.4, False, cover=0.5)
        190
        >>> NowPlayingPanel.cover_size_for(1440, 840, 1.4, False, cover=2.0, text=1.5)
        450
        """
        fits_width = width / 2 - 70
        fits_height = (height - 110 - 130 * scale * text) / (
            1 + VISUALIZER_HEIGHT if visualizer else 1
        )
        size = min(COVER_SIZE * scale * cover, fits_width, fits_height - (16 if visualizer else 0))
        return max(100, int(size / 10) * 10)

    def _on_size_allocate(self, _: Gtk.Widget, allocation: Gdk.Rectangle):
        # Not right away: a window which is being resized is allocated all the time, and
        # sizes must not be changed from within an allocation anyway.
        if self._rescale_timeout is None:
            self._rescale_timeout = GLib.timeout_add(120, self._on_rescale_timeout)

    def _on_rescale_timeout(self) -> bool:
        self._rescale_timeout = None
        self._rescale()
        return False

    def _rescale(self) -> bool:
        """Sizes everything for the size of the view; not (False) before it has one."""
        width, height = self.get_allocated_width(), self.get_allocated_height()
        if width <= 1 or height <= 1:
            return False
        scale = self.scale_for(width, height)
        cover_size = self.cover_size_for(
            width, height, scale, self.visualizer.enabled, self._cover_size, self._text_size
        )
        self._apply_layout(
            scale,
            cover_size,
            self.lyrics_scroll.get_allocated_height(),
            self.lyrics_scroll.get_allocated_width(),
        )
        self._apply_cover_shift()
        return True

    def _apply_cover_shift(self):
        """
        Moves the cover (and what is under it) down while the Cover Ring is shown, as
        far as the settings say, of the room there is: for the top of the ring to fit.
        """
        shift = 0
        if self._ring_cover_shift and self.scene.enabled and self.scene.kind == "ring":
            body = self.song_box.get_parent()
            needed = self.song_box.get_preferred_height()[1] - (
                self.song_box.get_margin_top() - SONG_BOX_MARGIN
            )
            room = max(0, body.get_allocated_height() - needed)
            shift = int(room * min(1.0, self._ring_cover_shift))
        if self.song_box.get_margin_top() != SONG_BOX_MARGIN + shift:
            self.song_box.set_margin_top(SONG_BOX_MARGIN + shift)

    def _font_factor(self, selector: str) -> float:
        """How much bigger than the scale makes it the user wants this text."""
        if "lyrics-line" in selector:
            return self._lyrics_size
        return 1.0 if "lyrics" in selector else self._text_size

    def _apply_layout(self, scale: float, cover_size: int, lyrics_height: int, lyrics_width: int):
        # Synced lyrics have room above the first and below the last line, so that these
        # can be where the line being sung is kept.
        synced = bool(self._lyrics and self._lyrics.synced)
        lyrics_margin = int(lyrics_height * LYRICS_FOCUS / 10) * 10 if synced else 12
        # A line which is not sung keeps to the sides, by so much that it still fits
        # when it is drawn as big as a sung one (while it zooms).
        zoom_room = int(lyrics_width * (1 - 1 / self._sung_zoom) / 2 / 10 + 1) * 10
        layout = (
            scale,
            cover_size,
            lyrics_margin,
            zoom_room,
            self._lyrics_size,
            self._sung_zoom,
            self._text_size,
        )
        if layout == self._layout:
            return
        self._layout = layout

        self._scale = scale
        sizes = {
            selector: size * self._font_factor(selector) for selector, size in FONT_PX.items()
        }
        css = "".join(
            f"{selector} {{ font-size: {round(size * scale)}px; }}\n"
            for selector, size in sizes.items()
        )
        css += f"#now-playing-lyrics .lyrics-line .plain {{ margin: 0 {zoom_room}px; }}\n"
        css += f"#now-playing-lyrics .lyrics-line .sung {{ font-size: {self._sung_zoom:g}em; }}\n"
        self._style_provider.load_from_data(css.encode())
        if cover_size != self.artwork.image_size:
            self.artwork.set_size_request(cover_size, cover_size)
            self.artwork.set_image_size(cover_size)
        self.visualizer.set_size_request(cover_size, int(cover_size * VISUALIZER_HEIGHT))
        self.edge_visualizer.set_size_request(-1, int(EDGE_VISUALIZER_HEIGHT * scale))
        self.lyrics_list.set_margin_top(lyrics_margin)
        self.lyrics_list.set_margin_bottom(lyrics_margin)
        # The lines are somewhere else now.
        GLib.idle_add(self._scroll_to_current_line, False)

    # Updating
    # =========================================================================
    def update(self, app_config: AppConfiguration, force: bool = False):
        song = app_config.state.current_song
        offline_changed = self._offline_mode != app_config.offline_mode
        self._offline_mode = app_config.offline_mode
        self._progress = app_config.state.song_progress if song else None
        self._show_settings(app_config)

        song_changed = (song.id if song else None) != (self._song.id if self._song else None)
        self._song = song
        if song_changed or force:
            self._show_song(song)
        if song_changed:
            self.emit_page_shown()  # the queue follows the song which is playing
        if song_changed or force or offline_changed:
            if song_changed:
                self._lyrics_song_id = None
            self._load_lyrics_if_needed(retry=force or offline_changed)

    def _show_song(self, song: Optional[API.Song]):
        if song is None:
            self.song_title.set_markup("<i>Nothing is playing</i>")
            self._show_song_details(None)
            self._cover_order_token += 1
            self.artwork.set_from_file(None)
            self.artwork.set_loading(False)
            return

        self.song_title.set_markup(bleach.clean(song.title or ""))
        self.song_title.set_tooltip_text(song.title)
        self._show_song_details(song)

        self._cover_order_token += 1
        self.update_cover_art(song.cover_art, order_token=self._cover_order_token)

    def _show_song_details(self, song: Optional[API.Song]):
        """Shows what the settings want to be told about the song (``SONG_DETAILS``)."""
        shown = self._shown_details
        artist = song.artist.name if song and song.artist and "artist" in shown else ""
        album = song.album.name if song and song.album and "album" in shown else ""
        details: List[Optional[str]] = []
        if song is not None:
            if "year" in shown and getattr(song, "year", None):
                details.append(str(song.year))
            if "format" in shown and (suffix := getattr(song, "suffix", None)):
                details.append(suffix.upper())
            if "bit_rate" in shown and (bit_rate := getattr(song, "bit_rate", None)):
                details.append(f"{bit_rate} kbps")
        format_text = util.dot_join(*details) if details else ""
        self.artist_name.set_markup(bleach.clean(artist or ""))
        self.album_name.set_markup(bleach.clean(album or ""))
        self.song_format.set_text(format_text)
        # A line which says nothing takes no room.
        for label, text in (
            (self.artist_name, artist),
            (self.album_name, album),
            (self.song_format, format_text),
        ):
            label.set_no_show_all(True)
            label.set_visible(bool(text))

    @util.async_callback(
        partial(AdapterManager.get_cover_art_uri, scheme="file"),
        before_download=lambda self: self.artwork.set_loading(True),
        on_failure=lambda self, e: self.artwork.set_loading(False),
    )
    def update_cover_art(
        self,
        cover_art_filename: str,
        app_config: AppConfiguration,
        force: bool = False,
        order_token: int | None = None,
        is_partial: bool = False,
    ):
        if order_token != self._cover_order_token:
            return
        self.artwork.set_from_file(cover_art_filename)
        self.artwork.set_loading(False)

    # Visualizer
    # =========================================================================
    def set_visualizer_source(self, source: Any):
        """
        :param source: what measures the music: the player manager (see
            ``PlayerManager.get_visualizer_levels``).
        """
        self.levels.set_source(source)
        self.visualizer.update_running()
        self.edge_visualizer.update_running()
        self.scene.update_running()
        self.cover.update_running()

    def _cover_in_scene(self) -> Optional[Tuple[float, float, float]]:
        """Where the cover is in the scene: the middle of it and its size."""
        position = self.artwork.translate_coordinates(self.scene, 0, 0)
        if position is None:
            return None
        width, height = self.artwork.get_allocated_width(), self.artwork.get_allocated_height()
        return position[0] + width / 2, position[1] + height / 2, float(min(width, height))

    def _show_settings(self, app_config: AppConfiguration):
        """Shows the view as the settings say (the ones it has not got default)."""
        heavy = bool(getattr(app_config, "visualizer_heavy_enabled", False))
        kind = getattr(app_config, "visualizer_type", DEFAULT_VISUALIZER_TYPE)
        if kind not in visualizer_types(heavy):
            kind = DEFAULT_VISUALIZER_TYPE

        self._updating_settings = True
        if heavy != self._heavy_visualizers:
            self._heavy_visualizers = heavy
            self.visualizer_type.remove_all()
            for value, label in visualizer_types(heavy).items():
                self.visualizer_type.append(value, label)
        self.visualizer_button.set_active(bool(getattr(app_config, "visualizer_enabled", False)))
        self.visualizer_type.set_active_id(kind)
        self._updating_settings = False
        self._apply_visualizer_settings()
        sizes = (
            max(0.25, percent(app_config, "now_playing_cover_size")),
            max(0.25, percent(app_config, "now_playing_text_size")),
        )
        shift = percent(app_config, "visualizer_ring_cover_shift", 0)
        if sizes != (self._cover_size, self._text_size) or shift != self._ring_cover_shift:
            self._cover_size, self._text_size = sizes
            self._ring_cover_shift = shift
            if not self._rescale():
                # Not on screen: the sizes still have to be right when it is.
                self._layout = None
                self._apply_layout(self._scale or 1.0, self.artwork.image_size or COVER_SIZE, 0, 0)
        self.levels.sensitivity = percent(app_config, "visualizer_sensitivity")
        try:
            fps = float(getattr(app_config, "visualizer_fps", DEFAULT_FPS))
        except (TypeError, ValueError):
            fps = float(DEFAULT_FPS)
        self.levels.fps = max(1.0, min(float(MAX_FPS), fps))
        scene_options.ring_rotates = bool(getattr(app_config, "visualizer_ring_rotates", True))
        scene_options.ring_split = bool(getattr(app_config, "visualizer_ring_split", False))
        scene_options.ring_density = max(1.0, percent(app_config, "visualizer_ring_density"))
        scene_options.ring_mirrored = bool(getattr(app_config, "visualizer_ring_mirrored", True))
        style = getattr(app_config, "visualizer_ring_style", DEFAULT_RING_STYLE)
        scene_options.ring_style = style if style in RING_STYLES else DEFAULT_RING_STYLE
        scene_options.colorful = bool(getattr(app_config, "visualizer_colorful", True))

        effect = getattr(app_config, "visualizer_cover_effect", DEFAULT_COVER_EFFECT)
        self._cover_effect = effect if effect in COVER_EFFECTS else DEFAULT_COVER_EFFECT
        self._cover_bounciness = percent(app_config, "visualizer_cover_bounciness")
        self._cover_shakiness = percent(app_config, "visualizer_cover_shakiness")
        self._updating_settings = True
        self.cover_motion_button.set_visible(heavy)
        self.cover_motion_button.set_active(
            bool(getattr(app_config, "visualizer_cover_enabled", False))
        )
        self._updating_settings = False
        self._apply_cover_motion()

        shown = {
            detail
            for detail in SONG_DETAILS
            if getattr(app_config, f"now_playing_show_{detail}", True)
        }
        if shown != self._shown_details:
            self._shown_details = shown
            self._show_song_details(self._song)

        self._follow_unsynced_lyrics = bool(getattr(app_config, "now_playing_lyrics_follow", True))
        self._center_without_lyrics = bool(
            getattr(app_config, "now_playing_center_without_lyrics", True)
        )
        self._update_song_slide()
        size = getattr(app_config, "now_playing_lyrics_size", DEFAULT_LYRICS_SIZE)
        lyrics_size = LYRICS_SIZES.get(size, LYRICS_SIZES[DEFAULT_LYRICS_SIZE])[1]
        zoom = bool(getattr(app_config, "now_playing_lyrics_zoom", True))
        sung_zoom = LYRICS_SUNG_ZOOM if zoom else 1.0
        if (lyrics_size, sung_zoom) != (self._lyrics_size, self._sung_zoom):
            self._lyrics_size, self._sung_zoom = lyrics_size, sung_zoom
            for row in self.lyrics_list.get_children():
                row.zoom = sung_zoom
            if not self._rescale():
                # Not on screen: the sizes still have to be right when it is.
                self._layout = None
                self._apply_layout(self._scale or 1.0, self.artwork.image_size or COVER_SIZE, 0, 0)

    def _apply_cover_motion(self):
        moving = self._heavy_visualizers and self.cover_motion_button.get_active()
        self.cover.set_effect(
            self._cover_effect if moving else "off",
            self._cover_bounciness,
            self._cover_shakiness,
        )

    def _on_cover_motion_toggled(self, button: Gtk.ToggleButton):
        self._apply_cover_motion()
        self._emit_settings({"visualizer_cover_enabled": button.get_active()})

    def _apply_visualizer_settings(self):
        enabled = self.visualizer_button.get_active()
        kind = self.visualizer_type.get_active_id() or DEFAULT_VISUALIZER_TYPE
        self.visualizer_type.set_visible(enabled)
        # One of: the one under the song, the one along the bottom edge, or the scene
        # behind it all.
        where = placement(kind)
        if where == "edge":
            self.edge_visualizer.set_kind(kind)
        elif where == "scene":
            self.scene.set_kind(kind)
        else:
            self.visualizer.set_kind(kind)
        self.edge_visualizer.set_enabled(enabled and where == "edge")
        self.scene.set_enabled(enabled and where == "scene")
        if (enabled and where == "strip") != self.visualizer.enabled:
            self.visualizer.set_enabled(enabled and where == "strip")
            self._on_size_allocate(self, self.get_allocation())  # the cover makes room
        self._apply_cover_shift()

    def _on_visualizer_toggled(self, button: Gtk.ToggleButton):
        self._apply_visualizer_settings()
        self._emit_settings({"visualizer_enabled": button.get_active()})

    def _on_visualizer_type_changed(self, combo: Gtk.ComboBoxText):
        self._apply_visualizer_settings()
        if kind := combo.get_active_id():
            self._emit_settings({"visualizer_type": kind})

    def _emit_settings(self, settings: Dict[str, Any]):
        if not self._updating_settings:
            self.emit("settings-changed", settings)

    def _slide_song_to(self, slide: float):
        self.body.set_slide(slide)
        self.scene.queue_draw()  # what is drawn around the cover goes with it

    def _update_song_slide(self):
        """
        The song is in the middle when it is shown alone: on the "song" page, and (if
        the settings say so) on the lyrics page while the song has no lyrics.
        """
        page = self.pages.get_visible_child_name()
        no_lyrics = page == "lyrics" and self._center_without_lyrics and self._lyrics_missing
        # (That there are none need not be said then.)
        self.lyrics_message.set_opacity(0.0 if no_lyrics else 1.0)
        alone = 1.0 if page == "song" or no_lyrics else 0.0
        if alone != self._song_alone:
            self._song_alone = alone
            self._song_slide.move_to(alone)

    def _on_page_changed(self, *_: Any):
        self._update_song_slide()
        if self.pages.get_visible_child_name() == "lyrics":
            self._load_lyrics_if_needed()
        self.emit_page_shown()

    def emit_page_shown(self):
        """Hook for the window: the queue page scrolls to the playing song."""
        if self.pages.get_visible_child_name() == "queue" and self.on_queue_shown:
            self.on_queue_shown()

    on_queue_shown: Any = None

    # Lyrics
    # =========================================================================
    def _load_lyrics_if_needed(self, retry: bool = False):
        song = self._song
        if not self.get_mapped() or self.pages.get_visible_child_name() != "lyrics":
            return
        if song is None:
            self._lyrics_song_id = None
            self._show_lyrics_message("")
            return
        if self._lyrics_song_id == song.id and not retry:
            return  # shown, or on their way

        self._lyrics_song_id = song.id
        self._lyrics_token += 1
        token = self._lyrics_token
        if not AdapterManager.can_get_song_lyrics():
            self._show_lyrics_message("This music provider has no lyrics.", missing=True)
            return

        self._show_lyrics_message("Loading the lyrics…", missing=None)
        AdapterManager.get_song_lyrics(song).add_done_callback(
            lambda result: GLib.idle_add(self._on_lyrics_loaded, token, result)
        )

    def _on_lyrics_loaded(self, token: int, result: Result) -> bool:
        if token != self._lyrics_token:
            return False  # another song by now
        try:
            lyrics = result.result()
        except CacheMissError:
            self._show_lyrics_message("The lyrics are not available offline.")
            return False
        except Exception:
            self._show_lyrics_message("The lyrics could not be loaded.")
            return False

        if lyrics is None or not any(line.text for line in lyrics.lines):
            self._show_lyrics_message("No lyrics were found for this song.", missing=True)
            return False
        self._show_lyrics(lyrics)
        return False

    def _show_lyrics_message(self, message: str, missing: Optional[bool] = False):
        """
        :param missing: whether the song has no lyrics (``None``: as before, while the
            ones of the next song are loaded).
        """
        if missing is not None:
            self._lyrics_missing = missing
        self._lyrics = None
        self._line_starts = []
        self._update_lyrics_tick()
        self._current_line = None
        self._pointed_row = None
        self._lyrics_scrolled_by_hand_at = None
        self._lyrics_scrolling.jump_to(0)
        for row in self.lyrics_list.get_children():
            self.lyrics_list.remove(row)
        self.lyrics_list.hide()
        self.lyrics_message.set_text(message)
        self.lyrics_message.show()
        self._update_song_slide()

    def _show_lyrics(self, lyrics: API.Lyrics):
        self._show_lyrics_message("")
        self.lyrics_message.hide()
        self._lyrics = lyrics
        for line in lyrics.lines:
            self.lyrics_list.add(
                LyricsRow(line.text, activatable=lyrics.synced, zoom=self._sung_zoom)
            )
        self.lyrics_list.show()

        style = self.lyrics_list.get_style_context()
        (style.add_class if lyrics.synced else style.remove_class)("synced")
        if lyrics.synced:
            self._line_starts = [line.start or timedelta(0) for line in lyrics.lines]
            self.update_progress(self._progress)
        self._update_lyrics_tick()
        self._rescale()  # synced lyrics have other margins

    def update_progress(self, progress: Optional[timedelta]):
        """Marks the line of synced lyrics which is sung at ``progress``."""
        if progress != self._progress:
            self._progress = progress
            self._progress_at = time.monotonic()
        if progress is None:
            return
        if not self._line_starts:
            self._follow_unsynced()
            return
        self._mark_line_at(progress + timedelta(seconds=LYRICS_LEAD))

    def _scroll_lyrics_to(self, value: float):
        # (There is nothing to scroll any more once the view was destroyed.)
        if adjustment := self.lyrics_scroll.get_vadjustment():
            adjustment.set_value(value)

    def _update_lyrics_tick(self, *_: Any):
        """Has the lyrics go on between what the player tells, while they are seen."""
        run = self.get_mapped() and bool(self._line_starts)
        if run and self._lyrics_tick is None:
            self._lyrics_tick = GLib.timeout_add(LYRICS_TICK_MS, self._on_lyrics_tick)
        elif not run and self._lyrics_tick is not None:
            GLib.source_remove(self._lyrics_tick)
            self._lyrics_tick = None

    def _on_lyrics_tick(self) -> bool:
        since = time.monotonic() - self._progress_at
        if self._progress is not None and since < LYRICS_MAX_AHEAD:
            self._mark_line_at(
                self._progress + timedelta(seconds=since + LYRICS_LEAD), going_on=True
            )
        return True

    def _mark_line_at(self, progress: timedelta, going_on: bool = False):
        """
        :param going_on: whether ``progress`` is a guess of how far the song has got
            since the player last told. (A guess never goes back a line.)
        """
        # The last line which has started (none before the first one starts).
        line: Optional[int] = bisect_right(self._line_starts, progress) - 1
        if line is not None and line < 0:
            line = None
        if line == self._current_line:
            return
        current = self._current_line
        if current is not None and current < len(self._line_starts):
            behind = self._line_starts[current] - progress
            # What the player tells is a little behind the guess, which is no reason to
            # go back to the line before (after a seek it is further behind).
            if going_on and behind > timedelta(0):
                return
            if line == (current - 1 if current else None) and behind < timedelta(
                seconds=LYRICS_MAX_AHEAD
            ):
                return

        rows = self.lyrics_list.get_children()
        for index, current in ((self._current_line, False), (line, True)):
            if index is not None and index < len(rows):
                rows[index].set_current(current)
        self._current_line = line
        self._scroll_to_current_line()

    def unsynced_lyrics_scroll_target(self) -> Optional[float]:
        """
        Where lyrics without times are scrolled to: as far through them as the song has
        been played. ``None`` when they are not there to scroll (or have times).
        """
        duration = getattr(self._song, "duration", None)
        if not self._lyrics or self._lyrics.synced or self._progress is None or not duration:
            return None
        adjustment = self.lyrics_scroll.get_vadjustment()
        scrollable = adjustment.get_upper() - adjustment.get_page_size()
        if scrollable <= 0:
            return None
        return scrollable * max(0.0, min(1.0, self._progress / duration))

    def _follow_unsynced(self):
        by_hand = self._lyrics_scrolled_by_hand_at
        if by_hand is not None and time.monotonic() - by_hand < LYRICS_HANDS_OFF:
            return
        if not self._follow_unsynced_lyrics or not self.get_mapped():
            return
        if self._lyrics_scrolling.running:
            return  # on its way to about there
        if (target := self.unsynced_lyrics_scroll_target()) is None:
            return
        adjustment = self.lyrics_scroll.get_vadjustment()
        self._lyrics_scrolling.value = adjustment.get_value()
        if abs(target - adjustment.get_value()) > UNSYNCED_LYRICS_JUMP:
            self._lyrics_scrolling.move_to(target)
        else:
            self._lyrics_scrolling.jump_to(target)

    def _on_lyrics_scrolled_by_hand(self, *_: Any) -> bool:
        self._lyrics_scrolling.stop()
        self._lyrics_scrolled_by_hand_at = time.monotonic()
        return False

    def lyrics_scroll_target(self) -> Optional[float]:
        """Where the lyrics have to be scrolled to for the line which is being sung."""
        rows = self.lyrics_list.get_children()
        adjustment = self.lyrics_scroll.get_vadjustment()
        if not self._line_starts:
            return None
        if self._current_line is None or self._current_line >= len(rows):
            return 0.0  # before the first line
        row = rows[self._current_line]
        position = row.translate_coordinates(self.lyrics_box, 0, 0)
        if position is None:
            return None
        page = adjustment.get_page_size()
        target = position[1] + row.get_allocated_height() / 2 - page * LYRICS_FOCUS
        return max(0.0, min(target, adjustment.get_upper() - page))

    def _scroll_to_current_line(self, animate: bool = True) -> bool:
        by_hand = self._lyrics_scrolled_by_hand_at
        if by_hand is not None and time.monotonic() - by_hand < LYRICS_HANDS_OFF:
            return False
        if not self.get_mapped() or (target := self.lyrics_scroll_target()) is None:
            return False
        # From where the lyrics are, which need not be where the last scrolling ended.
        self._lyrics_scrolling.value = self.lyrics_scroll.get_vadjustment().get_value()
        if animate:
            self._lyrics_scrolling.move_to(target)
        else:
            self._lyrics_scrolling.jump_to(target)
        return False

    def lyrics_row_at(self, x: float, y: float) -> Optional[Gtk.ListBoxRow]:
        """
        The line of synced lyrics whose text is at this place in the list (not one which
        is merely level with it).
        """
        if not (self._lyrics and self._lyrics.synced):
            return None
        row = self.lyrics_list.get_row_at_y(int(y))
        if row is None:
            return None
        allocation = row.get_allocation()
        inside = allocation.x <= x < allocation.x + allocation.width
        return row if inside else None

    def _lyrics_row_under_pointer(self) -> Optional[Gtk.ListBoxRow]:
        window = self.lyrics_list.get_window()
        seat = self.get_display().get_default_seat() if window else None
        pointer = seat.get_pointer() if seat else None
        if window is None or pointer is None or not self.lyrics_list.get_mapped():
            return None
        _, x, y, _ = window.get_device_position(pointer)
        allocation = self.lyrics_list.get_allocation()
        if not self.lyrics_list.get_has_window():
            # The position is in the window of the list's parent then.
            x, y = x - allocation.x, y - allocation.y
        if not (0 <= x < allocation.width and 0 <= y < allocation.height):
            return None
        # The pointer may be over something which lies over the lyrics.
        over = pointer.get_window_at_position()[0]
        return self.lyrics_row_at(x, y) if over is window else None

    def _point_at_row(self, row: Optional[Gtk.ListBoxRow]) -> bool:
        if row is not self._pointed_row:
            for other, pointed in ((self._pointed_row, False), (row, True)):
                if other is not None:
                    style = other.get_style_context()
                    (style.add_class if pointed else style.remove_class)("pointed")
            self._pointed_row = row
        return False

    def _on_lyrics_pointer_moved(self, _: Gtk.ListBox, event: Any) -> bool:
        return self._point_at_row(self.lyrics_row_at(event.x, event.y))

    def _on_lyrics_button_press(self, _: Gtk.ListBox, event: Gdk.EventButton) -> bool:
        # Beside the text of a line a click does nothing (instead of playing from the
        # line it is level with).
        return self.lyrics_row_at(event.x, event.y) is None

    def _on_lyrics_row_activated(self, _: Gtk.ListBox, row: Gtk.ListBoxRow):
        index = row.get_index()
        if self._lyrics and self._lyrics.synced and 0 <= index < len(self._line_starts):
            self.emit("seek", self._line_starts[index].total_seconds())


class LyricsRow(Gtk.ListBoxRow):
    """
    A line of lyrics. The line being sung is bold and bigger (LYRICS_SUNG_ZOOM, unless
    that is switched off), and zooms to that size and back.

    The line is there twice, plain and sung, and takes the room of the bigger one, so
    that a line which is sung neither wraps differently nor pushes the others around.
    Of the two, the one of the row's state is shown, drawn smaller or bigger while it
    zooms.
    """

    def __init__(self, text: str, activatable: bool, zoom: float = LYRICS_SUNG_ZOOM):
        """
        :param zoom: how much bigger the line is when it is sung, as the style says.
        """
        # Only as wide as its text: what lights up under the pointer, and can be clicked,
        # is the line and not the room beside it.
        Gtk.ListBoxRow.__init__(self, activatable=activatable, halign=Gtk.Align.CENTER)
        self.get_style_context().add_class("lyrics-line")
        self.text = text
        self.zoom = zoom
        self.current = False
        self._faces = Gtk.Stack(homogeneous=True)
        for name in ("plain", "sung"):
            label = Gtk.Label(
                # An empty line is a pause: keep its height.
                label=text or " ",
                wrap=True,
                justify=Gtk.Justification.CENTER,
                xalign=0.5,
            )
            label.get_style_context().add_class(name)
            self._faces.add_named(label, name)
        self.add(self._faces)
        # How big the line is drawn, compared to the face which is shown.
        self._zoom = Animation(self, LYRICS_ZOOM_MS, lambda _: self.queue_draw(), ease_out)
        self._zoom.value = 1.0
        self.show_all()

    def set_current(self, current: bool):
        if current == self.current:
            return
        self.current = current
        style = self.get_style_context()
        (style.add_class if current else style.remove_class)("current")
        # The other face is as big as this one was, when it is drawn at:
        shown = self._zoom.value * (1 / self.zoom if current else self.zoom)
        self._faces.set_visible_child_name("sung" if current else "plain")
        self._zoom.jump_to(shown)
        self._zoom.move_to(1.0)

    def do_draw(self, context: Any) -> bool:
        zoom = self._zoom.value
        if abs(zoom - 1.0) > 0.001:
            center_x, center_y = self.get_allocated_width() / 2, self.get_allocated_height() / 2
            context.translate(center_x, center_y)
            context.scale(zoom, zoom)
            context.translate(-center_x, -center_y)
        return Gtk.ListBoxRow.do_draw(self, context)


class MovingCover(Gtk.Box):
    """
    Holds the cover and, with an effect (see ``CoverMotion``), draws it moving with the
    music: smaller, bigger, shaking.
    """

    def __init__(self, cover: Gtk.Widget, feed: LevelsFeed):
        Gtk.Box.__init__(self)
        self.add(cover)
        self.effect = "off"
        self.bounciness = self.shakiness = 1.0
        self.motion: Optional[CoverMotion] = None
        self._feed = feed
        self._tick: Optional[int] = None
        self._last_frame_time: Optional[int] = None
        self._frames = FrameLimit(feed)
        self._drawn: Tuple[float, float, float, float] = (1.0, 0.0, 0.0, 0.0)
        self.connect("map", lambda _: self.update_running())
        self.connect("unmap", lambda _: self.update_running())
        self.connect("destroy", lambda _: self._feed.want(self, False))

    def set_effect(self, effect: str, bounciness: float = 1.0, shakiness: float = 1.0):
        """
        :param effect: one of ``COVER_EFFECTS``, or ``"off"``.
        :param bounciness, shakiness: see ``CoverMotion``.
        """
        self.bounciness, self.shakiness = bounciness, shakiness
        if self.motion is not None:
            self.motion.bounciness, self.motion.shakiness = bounciness, shakiness
        if effect != self.effect:
            self.effect = effect
            self.motion = None
            self.update_running()

    @property
    def running(self) -> bool:
        return self._tick is not None

    def update_running(self):
        run = self.effect != "off" and self.get_mapped() and self._feed.has_source
        self._feed.want(self, run)
        if run and self.motion is None:
            self.motion = CoverMotion(self.effect, self.bounciness, self.shakiness)
        if run and self._tick is None:
            self._last_frame_time = None
            self._frames.reset()
            self._tick = self.add_tick_callback(self._on_tick)
        elif not run and self._tick is not None:
            self.remove_tick_callback(self._tick)
            self._tick = None
            self.motion = None
            self._show((1.0, 0.0, 0.0, 0.0))

    def _show(self, drawn: Tuple[float, float, float, float]):
        if any(abs(new - old) > 0.0005 for new, old in zip(drawn, self._drawn)):
            self._drawn = drawn
            self.queue_draw()

    def _on_tick(self, _: Gtk.Widget, frame_clock: Gdk.FrameClock) -> bool:
        now = frame_clock.get_frame_time()
        if not self._frames.take(now):
            return True
        elapsed = 0.0 if self._last_frame_time is None else (now - self._last_frame_time) / 1e6
        self._last_frame_time = now
        if (motion := self.motion) is not None:
            motion.advance(self._feed.raw_levels(), min(elapsed, 0.1))
            self._show((motion.scale, motion.x, motion.y, motion.angle))
        return True

    def do_draw(self, context: Any) -> bool:
        scale, x, y, angle = self._drawn
        if self._drawn != (1.0, 0.0, 0.0, 0.0):
            center_x, center_y = self.get_allocated_width() / 2, self.get_allocated_height() / 2
            context.translate(center_x + x, center_y + y)
            context.rotate(angle)
            context.scale(scale, scale)
            context.translate(-center_x, -center_y)
        return Gtk.Box.do_draw(self, context)
