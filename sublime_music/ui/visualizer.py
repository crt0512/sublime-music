"""
The visualizer of the Now Playing view: draws how loud the frequency bands of the music
are, as the player measures them (see ``Player.get_visualizer_levels``).
"""

import math
from typing import Any, Callable, Dict, List, Optional, Tuple

import cairo
from gi.repository import Gdk, Gtk

from .scenes import SCENES, Cover, Scene

# The kinds of visualization (the value of the ``visualizer_type`` setting -> label).
# The last ones are the scenes (see scenes.py) which take little processor time.
VISUALIZER_TYPES: Dict[str, str] = {
    "bars": "Bars",
    "mirror": "Mirrored Bars",
    "blocks": "Blocks",
    "wave": "Wave",
    **{kind: label for kind, (label, scene) in SCENES.items() if scene.light},
}
# The ones which take noticeably more processor time. Some are drawn along the bottom
# edge of the view, as wide as it is, from more bands than the others...
EDGE_VISUALIZER_TYPES: Dict[str, str] = {
    "edge-bars": "Edge Spectrum",
    "edge-wave": "Edge Wave",
    "edge-mirror": "Edge Mirror",
}
# ...and the others are the rest of the scenes, drawn behind the whole view.
HEAVY_VISUALIZER_TYPES: Dict[str, str] = {
    **EDGE_VISUALIZER_TYPES,
    **{kind: label for kind, (label, scene) in SCENES.items() if not scene.light},
}
DEFAULT_VISUALIZER_TYPE = "bars"


def visualizer_types(heavy: bool) -> Dict[str, str]:
    """The kinds there are to choose from, with the resource heavy ones or without."""
    return {**VISUALIZER_TYPES, **(HEAVY_VISUALIZER_TYPES if heavy else {})}


def placement(kind: str) -> str:
    """
    Where in the view a kind is drawn: in a ``"strip"`` under the song, along the bottom
    ``"edge"``, or as a ``"scene"`` behind everything.

    >>> placement("bars"), placement("edge-wave"), placement("bubbles")
    ('strip', 'edge', 'scene')
    """
    if kind in EDGE_VISUALIZER_TYPES:
        return "edge"
    return "scene" if kind in SCENES else "strip"


def wants_detail(kind: str) -> bool:
    """Whether a kind shows enough of the bands to have more of them measured."""
    return kind in EDGE_VISUALIZER_TYPES or (kind in SCENES and SCENES[kind][1].detailed)


# How fast (per second) a band rises to a higher level and falls to a lower one, and
# how fast the peak marks sink.
_RISE = 30.0
_FALL = 1.8
_PEAK_FALL = 0.45
# A change smaller than this is not worth a redraw.
_EPSILON = 0.002
_BLOCK_ROWS = 10


def spread(levels: List[float], count: int) -> List[float]:
    """
    ``count`` values along ``levels``, in between by a smooth curve through them (the
    player measures fewer bands than look good as bars).

    >>> spread([0.0, 1.0], 3)
    [0.0, 0.5, 1.0]
    >>> spread([0.5], 2)
    [0.5, 0.5]
    """
    if len(levels) < 2 or count < 2:
        return [levels[0] if levels else 0.0] * count
    values = []
    for index in range(count):
        position = index * (len(levels) - 1) / (count - 1)
        left = min(int(position), len(levels) - 2)
        t = position - left
        t = t * t * (3 - 2 * t)  # ease between the two bands
        values.append(levels[left] + (levels[left + 1] - levels[left]) * t)
    return values


# How many times a second the visualizers move and are drawn, unless the settings say
# otherwise, and the most that can be asked for.
DEFAULT_FPS = 60
MAX_FPS = 360


class FrameLimit:
    """
    Tells which of the frames of the screen a visualizer takes, for it to move no more
    often than its feed's ``fps`` (it cannot move more often than the screen shows).
    """

    def __init__(self, feed: "LevelsFeed"):
        self._feed = feed
        self._due: Optional[float] = None

    def reset(self):
        self._due = None

    def take(self, now: int) -> bool:
        """
        :param now: the time of the frame (microseconds, as the frame clock tells it).
        """
        interval = 1e6 / max(1.0, min(float(MAX_FPS), self._feed.fps))
        if self._due is None or now > self._due + 4 * interval:
            self._due = now  # the first frame, or the first one after a while
        # (A frame which is a little early is taken: frames do not come exactly on
        # time, and waiting for the next one would halve the rate.)
        if now < self._due - interval * 0.1:
            return False
        # From when it was due and not from now, so that the rate is the one asked
        # for on average, also where it does not divide the rate of the screen.
        self._due += interval
        return True


class LevelsFeed:
    """
    Where the visualizers get the levels of the music from. It has the source (the
    player manager) measure them only while one of them wants them, and with more
    detail only while one of them wants that.
    """

    def __init__(self) -> None:
        # An object with set_visualizer_enabled(enabled, detailed) and
        # get_visualizer_levels().
        self._source: Any = None
        # Who wants the levels -> whether in detail.
        self._wanted: Dict[Any, bool] = {}
        self._measuring: Optional[Tuple[bool, bool]] = None
        # How strongly the visualizers react: what the levels are multiplied by.
        self.sensitivity = 1.0
        # How many times a second the visualizers move at most (see FrameLimit).
        self.fps = float(DEFAULT_FPS)

    @property
    def has_source(self) -> bool:
        return self._source is not None

    def set_source(self, source: Any):
        if source is self._source:
            return
        if self._source is not None and self._measuring and self._measuring[0]:
            self._source.set_visualizer_enabled(False, False)
        self._source = source
        self._measuring = None
        self._update()

    def want(self, consumer: Any, wanted: bool, detailed: bool = False):
        """``consumer`` starts or stops using the levels."""
        if wanted:
            self._wanted[consumer] = detailed
        else:
            self._wanted.pop(consumer, None)
        self._update()

    def _update(self):
        measuring = (bool(self._wanted), any(self._wanted.values()))
        if self._source is None or measuring == self._measuring:
            return
        if self._measuring is None and not measuring[0]:
            return  # nothing was switched on, there is nothing to switch off
        self._measuring = measuring
        self._source.set_visualizer_enabled(*measuring)

    def raw_levels(self) -> Optional[List[float]]:
        """The level of every band right now; ``None`` while nothing is heard."""
        if self._source is None or not self._wanted:
            return None
        return self._source.get_visualizer_levels()

    def levels(self) -> Optional[List[float]]:
        """The levels as the visualizers show them: with ``sensitivity``."""
        levels = self.raw_levels()
        if levels is None or self.sensitivity == 1.0:
            return levels
        return [min(1.0, level * self.sensitivity) for level in levels]


class BeatDetector:
    """
    Finds the beats in the levels of the low bands: a beat is when the bass jumps up,
    to well above what it was lately.

    ``pulse`` jumps to 1 on a beat and falls back to 0 right after.
    """

    # The lowest bands, this share of all of them, are the bass.
    BASS_SHARE = 0.2
    # How much above its recent average (which follows it within about this many
    # seconds) the bass has to be, and how long after a beat there can't be another.
    THRESHOLD = 1.18
    MINIMUM_RISE = 0.04
    AVERAGE_SECONDS = 0.8
    REFRACTORY_SECONDS = 0.18
    # The pulse is down to a third after this long.
    PULSE_SECONDS = 0.24

    def __init__(self) -> None:
        self.pulse = 0.0
        self._average = 0.0
        self._bass: Optional[float] = None
        self._since_beat = 1.0

    def advance(self, levels: Optional[List[float]], elapsed: float) -> bool:
        """Takes the levels ``elapsed`` seconds after the last ones; whether a beat hit."""
        self.pulse *= math.exp(-elapsed / self.PULSE_SECONDS * 1.1)
        if self.pulse < 0.001:
            self.pulse = 0.0
        self._since_beat += elapsed
        if not levels:
            self._average *= math.exp(-elapsed / self.AVERAGE_SECONDS)
            self._bass = None
            return False

        bass_bands = max(1, round(len(levels) * self.BASS_SHARE))
        bass = sum(levels[:bass_bands]) / bass_bands
        # Loud bass which stays loud is one beat (if any), not many: it has to rise.
        rose = self._bass is not None and bass > self._bass + self.MINIMUM_RISE
        self._bass = bass
        beat = (
            rose
            and bass > self._average * self.THRESHOLD
            and bass > self._average + self.MINIMUM_RISE
            and self._since_beat >= self.REFRACTORY_SECONDS
        )
        follow = min(1.0, elapsed / self.AVERAGE_SECONDS)
        self._average += (bass - self._average) * follow
        if beat:
            self.pulse = 1.0
            self._since_beat = 0.0
        return beat


class Visualizer(Gtk.DrawingArea):
    """
    Draws the levels of the feed while it is enabled and can be seen, and has them
    measured only for as long.
    """

    def __init__(self, feed: LevelsFeed, name: str = "now-playing-visualizer") -> None:
        Gtk.DrawingArea.__init__(self, name=name)
        self.kind = DEFAULT_VISUALIZER_TYPE
        self.enabled = False
        self._feed = feed
        self._tick: Optional[int] = None
        self._last_frame_time: Optional[int] = None
        self._frames = FrameLimit(feed)
        self._levels: List[float] = []
        self._peaks: List[float] = []

        self.set_no_show_all(True)
        self.connect("map", lambda _: self.update_running())
        self.connect("unmap", lambda _: self.update_running())
        self.connect("destroy", lambda _: self._feed.want(self, False))

    # State
    # =========================================================================
    def set_enabled(self, enabled: bool):
        self.enabled = enabled
        self.set_visible(enabled)
        self.update_running()

    def set_kind(self, kind: str):
        if kind not in VISUALIZER_TYPES and kind not in HEAVY_VISUALIZER_TYPES:
            kind = DEFAULT_VISUALIZER_TYPE
        if kind != self.kind:
            self.kind = kind
            self.update_running()
            self.queue_draw()

    @property
    def running(self) -> bool:
        return self._tick is not None

    def update_running(self):
        """Call when the feed got its source."""
        run = self.enabled and self.get_mapped() and self._feed.has_source
        self._feed.want(self, run, detailed=wants_detail(self.kind))
        if run and self._tick is None:
            self._last_frame_time = None
            self._frames.reset()
            self._tick = self.add_tick_callback(self._on_tick)
        elif not run and self._tick is not None:
            self.remove_tick_callback(self._tick)
            self._tick = None
            self._levels, self._peaks = [], []
            self._stopped()

    def _stopped(self):
        """Hook: the visualizer is not drawn any more."""

    # Animation
    # =========================================================================
    def _on_tick(self, _: Gtk.Widget, frame_clock: Gdk.FrameClock) -> bool:
        now = frame_clock.get_frame_time()  # microseconds
        if not self._frames.take(now):
            return True
        elapsed = 0.0 if self._last_frame_time is None else (now - self._last_frame_time) / 1e6
        self._last_frame_time = now
        if self._step(self._feed.levels(), min(elapsed, 0.1)):
            self.queue_draw()
        return True

    def _step(self, target: Optional[List[float]], elapsed: float) -> bool:
        """What a frame does; returns whether to draw."""
        return self.advance(target, elapsed)

    def advance(self, target: Optional[List[float]], elapsed: float) -> bool:
        """
        Moves the shown levels towards ``target`` (``None``: silence) by ``elapsed``
        seconds: up fast, down slowly. Returns whether anything changed visibly.
        """
        if target is None:
            target = [0.0] * len(self._levels)
        if len(target) != len(self._levels):
            self._levels = [0.0] * len(target)
            self._peaks = [0.0] * len(target)

        changed = False
        for band, wanted in enumerate(target):
            level = self._levels[band]
            if wanted > level:
                new = level + (wanted - level) * min(1.0, _RISE * elapsed)
            else:
                new = max(wanted, level - _FALL * elapsed)
            peak = max(new, self._peaks[band] - _PEAK_FALL * elapsed)
            if abs(new - level) > _EPSILON or abs(peak - self._peaks[band]) > _EPSILON:
                changed = True
            self._levels[band], self._peaks[band] = new, peak
        return changed

    # Drawing
    # =========================================================================
    def _colors(self) -> Tuple[Gdk.RGBA, Gdk.RGBA]:
        style = self.get_style_context()
        found, accent = style.lookup_color("theme_selected_bg_color")
        foreground = style.get_color(style.get_state())
        return (accent if found else foreground), foreground

    def do_draw(self, context: cairo.Context) -> bool:
        width, height = self.get_allocated_width(), self.get_allocated_height()
        if not self._levels or width < 8 or height < 8:
            return False
        accent, foreground = self._colors()
        draw: Callable = {
            "mirror": self._draw_mirrored_bars,
            "blocks": self._draw_blocks,
            "wave": self._draw_wave,
            "edge-bars": self._draw_edge_bars,
            "edge-wave": self._draw_edge_wave,
            "edge-mirror": self._draw_edge_mirror,
        }.get(self.kind, self._draw_bars)
        draw(context, width, height, accent, foreground)
        return False

    def _bar_layout(self, width: int) -> Tuple[int, float, float]:
        """How many bars there are, how wide one is and the gap between two."""
        count = max(2, min(2 * len(self._levels) - 1, width // 6))
        gap = max(1.0, width / count * 0.3)
        return count, (width - gap * (count - 1)) / count, gap

    @staticmethod
    def _rounded_bar(context: cairo.Context, x: float, y: float, w: float, h: float):
        radius = min(w / 2, h / 2, 3)
        context.new_sub_path()
        context.arc(x + w - radius, y + radius, radius, -math.pi / 2, 0)
        context.arc(x + w - radius, y + h - radius, radius, 0, math.pi / 2)
        context.arc(x + radius, y + h - radius, radius, math.pi / 2, math.pi)
        context.arc(x + radius, y + radius, radius, math.pi, 3 * math.pi / 2)
        context.close_path()

    def _draw_bars(
        self,
        context: cairo.Context,
        width: int,
        height: int,
        accent: Gdk.RGBA,
        foreground: Gdk.RGBA,
    ):
        count, bar, gap = self._bar_layout(width)
        peaks = spread(self._peaks, count)
        usable = height - 4  # room for the peak marks at the top
        context.set_source_rgba(accent.red, accent.green, accent.blue, 0.9)
        for index, level in enumerate(spread(self._levels, count)):
            bar_height = max(2.0, level * usable)
            self._rounded_bar(context, index * (bar + gap), height - bar_height, bar, bar_height)
        context.fill()
        context.set_source_rgba(foreground.red, foreground.green, foreground.blue, 0.6)
        for index, peak in enumerate(peaks):
            if peak > 0.02:
                context.rectangle(index * (bar + gap), height - peak * usable - 4, bar, 2)
        context.fill()

    def _draw_mirrored_bars(
        self,
        context: cairo.Context,
        width: int,
        height: int,
        accent: Gdk.RGBA,
        foreground: Gdk.RGBA,
    ):
        count, bar, gap = self._bar_layout(width)
        context.set_source_rgba(accent.red, accent.green, accent.blue, 0.9)
        for index, level in enumerate(spread(self._levels, count)):
            bar_height = max(2.0, level * height)
            self._rounded_bar(
                context, index * (bar + gap), (height - bar_height) / 2, bar, bar_height
            )
        context.fill()

    def _draw_blocks(
        self,
        context: cairo.Context,
        width: int,
        height: int,
        accent: Gdk.RGBA,
        foreground: Gdk.RGBA,
    ):
        count, bar, gap = self._bar_layout(width)
        rows = max(3, min(_BLOCK_ROWS, height // 6))
        row_gap = 2.0
        block = (height - row_gap * (rows - 1)) / rows
        levels = spread(self._levels, count)
        peaks = spread(self._peaks, count)
        for lit, color, alpha in ((False, foreground, 0.08), (True, accent, 0.9)):
            context.set_source_rgba(color.red, color.green, color.blue, alpha)
            for index, level in enumerate(levels):
                lit_rows = round(level * rows)
                peak_row = round(peaks[index] * rows)
                for row in range(rows):
                    if (row < lit_rows or (row + 1 == peak_row and peak_row > 0)) == lit:
                        y = height - (row + 1) * block - row * row_gap
                        context.rectangle(index * (bar + gap), y, bar, block)
            context.fill()

    def _draw_wave(
        self,
        context: cairo.Context,
        width: int,
        height: int,
        accent: Gdk.RGBA,
        foreground: Gdk.RGBA,
    ):
        # A curve through the bands as they are: it is smooth by itself.
        levels = self._levels if len(self._levels) > 1 else self._levels * 2
        count = len(levels)
        step = width / (count - 1)
        points = [
            (index * step, height - 2 - level * (height - 4)) for index, level in enumerate(levels)
        ]
        context.move_to(0, height)
        context.line_to(*points[0])
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            middle = (x0 + x1) / 2
            context.curve_to(middle, y0, middle, y1, x1, y1)
        context.line_to(width, height)
        context.close_path()
        gradient = cairo.LinearGradient(0, 0, 0, height)
        gradient.add_color_stop_rgba(0, accent.red, accent.green, accent.blue, 0.85)
        gradient.add_color_stop_rgba(1, accent.red, accent.green, accent.blue, 0.15)
        context.set_source(gradient)
        context.fill_preserve()
        context.set_source_rgba(accent.red, accent.green, accent.blue, 1)
        context.set_line_width(1.5)
        context.stroke()

    # Along the bottom edge of the view: as wide as it is, rising from the edge.
    # ---------------------------------------------------------------------
    @staticmethod
    def _fade_up(context: cairo.Context, height: int, color: Gdk.RGBA, bottom: float, top: float):
        """Sets the colour, fading from ``bottom`` (alpha) at the edge up to ``top``."""
        gradient = cairo.LinearGradient(0, height, 0, 0)
        gradient.add_color_stop_rgba(0, color.red, color.green, color.blue, bottom)
        gradient.add_color_stop_rgba(1, color.red, color.green, color.blue, top)
        context.set_source(gradient)

    def _draw_edge_bars(
        self,
        context: cairo.Context,
        width: int,
        height: int,
        accent: Gdk.RGBA,
        foreground: Gdk.RGBA,
    ):
        count = max(8, width // 5)
        step = width / count
        bar = max(1.0, step - 1.5)
        peaks = spread(self._peaks, count)
        self._fade_up(context, height, accent, 0.95, 0.35)
        for index, level in enumerate(spread(self._levels, count)):
            bar_height = max(1.0, level * (height - 3))
            context.rectangle(index * step, height - bar_height, bar, bar_height)
        context.fill()
        context.set_source_rgba(foreground.red, foreground.green, foreground.blue, 0.5)
        for index, peak in enumerate(peaks):
            if peak > 0.02:
                context.rectangle(index * step, height - peak * (height - 3) - 2, bar, 1.5)
        context.fill()

    def _curve(self, context: cairo.Context, points: List[Tuple[float, float]]):
        context.line_to(*points[0])
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            middle = (x0 + x1) / 2
            context.curve_to(middle, y0, middle, y1, x1, y1)

    def _draw_edge_wave(
        self,
        context: cairo.Context,
        width: int,
        height: int,
        accent: Gdk.RGBA,
        foreground: Gdk.RGBA,
    ):
        levels = self._levels if len(self._levels) > 1 else self._levels * 2
        step = width / (len(levels) - 1)
        # Three layers of the same curve, lower and fainter each: it looks like depth.
        for scale, alpha in ((1.0, 0.25), (0.72, 0.4), (0.45, 0.75)):
            points = [
                (index * step, height - level * scale * (height - 2))
                for index, level in enumerate(levels)
            ]
            context.move_to(0, height)
            self._curve(context, points)
            context.line_to(width, height)
            context.close_path()
            self._fade_up(context, height, accent, alpha, alpha * 0.35)
            context.fill()

    def _draw_edge_mirror(
        self,
        context: cairo.Context,
        width: int,
        height: int,
        accent: Gdk.RGBA,
        foreground: Gdk.RGBA,
    ):
        # The low bands in the middle, the high ones out to both sides.
        half = max(4, width // 10)
        step = width / (2 * half)
        bar = max(1.0, step - 1.5)
        self._fade_up(context, height, accent, 0.95, 0.35)
        for index, level in enumerate(spread(self._levels, half)):
            bar_height = max(1.0, level * (height - 2))
            for x in (width / 2 + index * step, width / 2 - (index + 1) * step):
                context.rectangle(x, height - bar_height, bar, bar_height)
        context.fill()


class SceneCanvas(Visualizer):
    """
    Draws the scenes (see scenes.py) behind the whole view. They need to know where the
    cover is: ``cover`` tells (in the coordinates of this widget).
    """

    def __init__(self, feed: LevelsFeed, cover: Callable[[], Optional[Cover]]):
        super().__init__(feed, name="now-playing-scene")
        self.scene: Optional[Scene] = None
        self._cover = cover

    def set_kind(self, kind: str):
        if kind != self.kind or (self.scene is None and kind in SCENES):
            self.scene = SCENES[kind][1]() if kind in SCENES else None
        super().set_kind(kind)

    def _stopped(self):
        if self.scene is not None:
            self.scene = type(self.scene)()  # from the start the next time

    def _where(self) -> Tuple[int, int, Cover]:
        width, height = self.get_allocated_width(), self.get_allocated_height()
        return width, height, self._cover() or (width / 4, height / 2, min(width, height) / 3)

    def _step(self, target: Optional[List[float]], elapsed: float) -> bool:
        changed = self.advance(target, elapsed)
        if self.scene is None:
            return False
        width, height, cover = self._where()
        self.scene.heard = target
        self.scene.advance(self._levels, elapsed, width, height, cover)
        return changed or not self.scene.idle

    def do_draw(self, context: cairo.Context) -> bool:
        if self.scene is None:
            return False
        width, height, cover = self._where()
        accent, _ = self._colors()
        self.scene.draw(context, self._levels, width, height, cover, accent)
        return False


# What the cover can do with the music (the value of the ``visualizer_cover_effect``
# setting -> label).
COVER_EFFECTS: Dict[str, str] = {
    "pulse": "Pulse and Shake With the Bass",
    "volume": "Pulse and Shake With the Volume",
    "beat": "Bounce to the Beat",
}


DEFAULT_COVER_EFFECT = "pulse"


class CoverMotion:
    """
    How the cover moves with the music: how big it is drawn (``scale``, at most 1), how
    far off its place (``x`` and ``y``, pixels) and how much turned (``angle``).

    ``"pulse"`` follows how loud the music (mostly its bass) is, and shakes when that
    is intense; ``"volume"`` does the same with how loud all of it is, the bass
    counting no more than the rest. ``"beat"`` is at
    its small size and jumps to the big one on every beat it finds.
    """

    # The cover is drawn this much smaller when it is quiet, and never quite at its
    # size (to have room to shake).
    DEPTH = 0.09
    HEADROOM = 0.02
    # The levels (0 to 1) from which on the cover grows, and at which it is biggest.
    QUIET = 0.15
    LOUD = 0.85
    # All of the music together is not as loud as its bass alone.
    LOUD_VOLUME = 0.7
    # From how intense on (0 to 1) it shakes, and how far (pixels) and how much turned
    # (radians) at most.
    SHAKE_FROM = 0.8
    SHAKE_PIXELS = 5.0
    SHAKE_ANGLE = 0.022

    def __init__(self, effect: str, bounciness: float = 1.0, shakiness: float = 1.0):
        """
        :param bounciness: how much of ``DEPTH`` the cover moves by (1 = all of it, 0 =
            it stays as it is).
        :param shakiness: how readily it shakes: 1 = from ``SHAKE_FROM`` on, more =
            sooner (and harder), 0 = never.
        """
        self.effect = effect
        self.bounciness = max(0.0, bounciness)
        self.shakiness = max(0.0, shakiness)
        self.beats = BeatDetector()
        self.scale = 1.0
        self.x = self.y = self.angle = 0.0
        # How intense the music is (0 to 1).
        self.intensity = 0.0
        self._level = 0.0
        self._time = 0.0

    def advance(self, levels: Optional[List[float]], elapsed: float):
        self._time += elapsed
        self.beats.advance(levels, elapsed)
        # (Never so deep that the cover would become tiny.)
        depth = min(0.5, self.DEPTH * self.bounciness)
        if self.effect == "beat":
            self.intensity = self.beats.pulse
            self.scale = 1 - self.HEADROOM - depth * (1 - self.beats.pulse)
            self.x = self.y = self.angle = 0.0
            return

        level = 0.0
        if levels:
            bass_bands = max(1, round(len(levels) * BeatDetector.BASS_SHARE))
            low = sum(levels[:bass_bands]) / bass_bands
            overall = sum(levels) / len(levels)
            level = overall if self.effect == "volume" else 0.7 * low + 0.3 * overall
        # Up quickly, down slowly: it swells with the music instead of flickering.
        rate = 22.0 if level > self._level else 3.5
        self._level += (level - self._level) * min(1.0, rate * elapsed)
        loud = self.LOUD_VOLUME if self.effect == "volume" else self.LOUD
        self.intensity = max(0.0, min(1.0, (self._level - self.QUIET) / (loud - self.QUIET)))
        self.scale = 1 - self.HEADROOM - depth * (1 - self.intensity)

        shake = 0.0
        if self.shakiness > 0:
            # More readily: from a lower intensity on, and then further.
            shake_from = max(0.05, 1 - (1 - self.SHAKE_FROM) * self.shakiness)
            shake = max(0.0, (self.intensity - shake_from) / (1 - shake_from))
            shake *= min(2.0, max(1.0, self.shakiness))
        self.x = shake * self.SHAKE_PIXELS * math.sin(self._time * 2 * math.pi * 14)
        self.y = shake * self.SHAKE_PIXELS * 0.8 * math.sin(self._time * 2 * math.pi * 11 + 1)
        self.angle = shake * self.SHAKE_ANGLE * math.sin(self._time * 2 * math.pi * 9 + 2)
