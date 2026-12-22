"""
The visualizers which are drawn behind the whole Now Playing view ("scenes"): they take
the levels of the music (see ``Player.get_visualizer_levels``) and keep things moving
with them. The whole view is redrawn for every frame, which makes them resource heavy,
but for the ones which get by with few frames (``light``).
"""

import colorsys
import math
import random
from functools import lru_cache
from typing import Callable, Dict, List, Optional, Tuple, Type

import cairo
from gi.repository import Gdk

# Where the cover is in the view: the middle of it (x, y) and its size.
Cover = Tuple[float, float, float]


def bass(levels: List[float]) -> float:
    """How loud the lowest fifth of the bands is (0 to 1)."""
    if not levels:
        return 0.0
    count = max(1, round(len(levels) * 0.2))
    return sum(levels[:count]) / count


def volume(levels: List[float]) -> float:
    """How loud all the bands are (0 to 1)."""
    return sum(levels) / len(levels) if levels else 0.0


class Options:
    """How the scenes are to look (settings of the user, the same for all of them)."""

    # Whether the Cover Ring turns (it turns back to where it started when not), and
    # whether it is left open under the cover, where the title of the song is.
    ring_rotates = True
    ring_split = False
    # Whether its two sides are alike (the bands go around low to high and back).
    ring_mirrored = True
    # How many times as many bands it shows as are measured (see ``denser``).
    ring_density = 1.0
    # How it is drawn (a key of RING_STYLES).
    ring_style = "rays"
    # Whether other colours than the theme's are used.
    colorful = True


options = Options()


def shifted(color: Gdk.RGBA, hue: float) -> Tuple[float, float, float]:
    """
    ``color`` with its hue turned by ``hue`` (1 is all the way around), and vivid enough
    to be told from the others even when the theme's colour is dull. The hue stays when
    the scenes are not to be colourful.

    >>> shifted(Gdk.RGBA(1, 0, 0, 1), 1 / 3)
    (0.0, 1.0, 0.0)
    """
    return _shifted(color.red, color.green, color.blue, hue if options.colorful else 0.0)


def tints(color: Gdk.RGBA) -> Callable[[float], Tuple[float, float, float]]:
    """``shifted`` for many hues of one colour (which is only looked at once)."""
    red, green, blue, colorful = color.red, color.green, color.blue, options.colorful
    return lambda hue: _shifted(red, green, blue, hue if colorful else 0.0)


# (The scenes ask for the colour of every one of their hundreds of things for every
# frame, and those keep their hues: working it out anew was a good part of the work.)
@lru_cache(maxsize=4096)
def _shifted(red: float, green: float, blue: float, hue: float) -> Tuple[float, float, float]:
    h, lightness, saturation = colorsys.rgb_to_hls(red, green, blue)
    red, green, blue = colorsys.hls_to_rgb(
        (h + hue) % 1.0, min(0.7, max(0.45, lightness)), max(0.6, saturation)
    )
    return round(red, 6), round(green, 6), round(blue, 6)


def denser(levels: List[float], density: float) -> List[float]:
    """
    ``density`` times as many levels, the ones in between the given ones filled in.
    (Measuring more bands costs processor time for every one of them; these cost next
    to nothing.)

    >>> denser([0.0, 1.0, 0.0], 2)
    [0.0, 0.4, 0.8, 0.8, 0.4, 0.0]
    >>> denser([0.5, 1.0], 1)
    [0.5, 1.0]
    """
    count = round(len(levels) * density)
    if count <= len(levels) or len(levels) < 2:
        return list(levels)
    result = []
    for index in range(count):
        at = index * (len(levels) - 1) / (count - 1)
        low = min(int(at), len(levels) - 2)
        result.append(round(levels[low] + (levels[low + 1] - levels[low]) * (at - low), 6))
    return result


class Rise:
    """Tells when a level jumps up to well above what it was lately (a hit)."""

    def __init__(
        self, threshold: float = 1.18, refractory: float = 0.18, average_seconds: float = 0.8
    ):
        """
        :param refractory: no hit is told this soon (seconds) after another.
        :param average_seconds: how long "lately" is: what the level was is forgotten
            within about that long. Short, hits which follow each other fast are told
            apart; long, only the ones which stand out of the whole passage are.
        """
        self._threshold = threshold
        self._refractory = refractory
        self._average_seconds = average_seconds
        self._average = 0.0
        self._last: float = -1.0
        self._since = 1.0

    def advance(self, level: float, elapsed: float) -> bool:
        self._since += elapsed
        rose = self._last >= 0 and level > self._last + 0.04
        self._last = level
        hit = (
            rose
            and level > self._average * self._threshold
            and level > self._average + 0.04
            and self._since >= self._refractory
        )
        self._average += (level - self._average) * min(1.0, elapsed / self._average_seconds)
        if hit:
            self._since = 0.0
        return hit


class Scene:
    """Something which moves with the music, drawn behind the view."""

    # Whether it shows enough of the bands to want more of them measured.
    detailed = False
    # Whether it takes little enough processor time not to count as resource heavy.
    light = False

    def __init__(self, seed: int | None = None):
        self.random = random.Random(seed)
        self.time = 0.0
        # The levels as they are measured (``None``: silence), which the canvas sets
        # before every advance. The ones given to advance and draw are evened out (up
        # fast, down slowly), which looks calm but blurs what follows each other fast.
        self.heard: Optional[List[float]] = None

    def advance(self, levels: List[float], elapsed: float, width: int, height: int, cover: Cover):
        """Moves on by ``elapsed`` seconds, with the music at ``levels``."""
        self.time += elapsed

    @property
    def idle(self) -> bool:
        """Whether nothing is moving by itself: no need to draw without new levels."""
        return True

    def draw(
        self,
        context: cairo.Context,
        levels: List[float],
        width: int,
        height: int,
        cover: Cover,
        accent: Gdk.RGBA,
    ):
        raise NotImplementedError()


class CoverRing(Scene):
    """The bands as rays around the cover, turning slowly."""

    detailed = True
    TURNS_PER_SECOND = 0.15 / (2 * math.pi)
    # How wide it is open under the cover when it is split (radians).
    GAP = math.radians(120)

    def __init__(self, seed: int | None = None):
        super().__init__(seed)
        # How far it has turned (radians).
        self.turned = 0.0

    def advance(self, levels: List[float], elapsed: float, width: int, height: int, cover: Cover):
        super().advance(levels, elapsed, width, height, cover)
        if options.ring_rotates:
            self.turned = (self.turned + elapsed * self.TURNS_PER_SECOND * 2 * math.pi) % (
                2 * math.pi
            )
        elif self.turned:
            # Back to where it started, the shorter way around, and quickly.
            away = self.turned if self.turned <= math.pi else self.turned - 2 * math.pi
            away *= max(0.0, 1 - 6 * elapsed)
            self.turned = math.fmod(away + 2 * math.pi, 2 * math.pi) if abs(away) > 0.002 else 0.0

    @property
    def idle(self) -> bool:
        return options.ring_rotates or not self.turned

    def draw(
        self,
        context: cairo.Context,
        levels: List[float],
        width: int,
        height: int,
        cover: Cover,
        accent: Gdk.RGBA,
    ):
        x, y, size = cover
        if not levels or size <= 0:
            return
        # Around the corners of the cover, and breathing with the bass.
        inner = size * (0.74 + 0.03 * bass(levels))
        # Low to high and back, so that the ring closes without a jump and both sides
        # are alike; or, when it is not to be mirrored, low to high once around.
        levels = denser(levels, options.ring_density)
        around = levels + levels[::-1] if options.ring_mirrored else list(levels)
        count = len(around)
        # Every band: where it is (the angle, and how far out it reaches).
        points = []
        for index, level in enumerate(around):
            if options.ring_split:
                # They go around from one side of the opening to the other.
                along = ((index + 0.5) / count + self.turned / (2 * math.pi)) % 1.0
                angle = math.pi / 2 + self.GAP / 2 + along * (2 * math.pi - self.GAP)
            else:
                angle = 2 * math.pi * (index + 0.5) / count + self.turned - math.pi / 2
            # (Half a step in: the first and the last are as far from where it starts,
            # which is straight up or the middle of the opening. Without that, the
            # whole ring was half a step askew.)
            points.append((angle, inner + 4 + level * size * 0.42, index, level))
        thickness = max(2.0, 2 * math.pi * inner / count * 0.55)
        context.set_line_cap(cairo.LINE_CAP_ROUND)
        context.set_line_join(cairo.LINE_JOIN_ROUND)

        if options.ring_style == "wave":
            # One line through all of them, and what it encloses filled lightly.
            points.sort()
            context.new_path()
            for angle, outer, _, _ in points:
                context.line_to(x + math.cos(angle) * outer, y + math.sin(angle) * outer)
            if not options.ring_split:
                context.close_path()
            outline = context.copy_path()
            first, last = points[0][0], points[-1][0]
            if options.ring_split:
                context.arc_negative(x, y, inner, last, first)
            else:
                context.new_sub_path()
                context.arc_negative(x, y, inner, 2 * math.pi, 0)
            context.close_path()
            red, green, blue = shifted(accent, 0.08)
            context.set_source_rgba(red, green, blue, 0.18 + 0.2 * bass(levels))
            context.fill()
            context.append_path(outline)
            red, green, blue = shifted(accent, 0.0)
            context.set_source_rgba(red, green, blue, 0.9)
            context.set_line_width(max(2.0, size * 0.012))
            context.stroke()
            return

        context.set_line_width(thickness)
        tint = tints(accent)
        for angle, outer, index, level in points:
            red, green, blue = tint(0.25 * index / count)
            context.set_source_rgba(red, green, blue, 0.35 + 0.6 * level)
            across, down = math.cos(angle), math.sin(angle)
            if options.ring_style == "dots":
                # Only where each of them reaches to.
                context.arc(
                    x + across * outer,
                    y + down * outer,
                    thickness * (0.5 + 0.5 * level),
                    0,
                    2 * math.pi,
                )
                context.fill()
                continue
            context.move_to(x + across * inner, y + down * inner)
            context.line_to(x + across * outer, y + down * outer)
            context.stroke()


# How the Cover Ring can be drawn (see Options.ring_style), and what the settings call it.
RING_STYLES: Dict[str, str] = {"rays": "Rays", "wave": "Wave", "dots": "Dots"}
DEFAULT_RING_STYLE = "rays"


class Ripples(Scene):
    """Rings which spread from the cover whenever the bass hits."""

    LIFETIME = 2.2
    # No more rings than this at a time (far more than any music makes: a ring for
    # every hit, however fast they follow each other, is the point).
    MOST_RINGS = 80

    def __init__(self, seed: int | None = None):
        super().__init__(seed)
        # Every hit counts, also in a fast burst of them: only the same hit is not
        # counted twice (it may rise over two measurements, which are 23 ms apart).
        self._hits = Rise(refractory=0.04, average_seconds=0.25)
        # Every ring: [age (seconds), how hard the hit was, hue]
        self.rings: List[List[float]] = []

    def advance(self, levels: List[float], elapsed: float, width: int, height: int, cover: Cover):
        super().advance(levels, elapsed, width, height, cover)
        for ring in self.rings:
            ring[0] += elapsed
        self.rings = [ring for ring in self.rings if ring[0] < self.LIFETIME]
        # From the levels as they are measured: evened out, a burst of hits is one.
        low = bass(self.heard if self.heard is not None else levels)
        if self._hits.advance(low, elapsed) and len(self.rings) < self.MOST_RINGS:
            self.rings.append([0.0, low, self.random.random() * 0.2])

    @property
    def idle(self) -> bool:
        return not self.rings

    def draw(
        self,
        context: cairo.Context,
        levels: List[float],
        width: int,
        height: int,
        cover: Cover,
        accent: Gdk.RGBA,
    ):
        x, y, size = cover
        reach = math.hypot(width, height)
        tint = tints(accent)
        for age, strength, hue in self.rings:
            progress = age / self.LIFETIME
            red, green, blue = tint(hue)
            context.set_source_rgba(red, green, blue, (1 - progress) ** 2 * (0.3 + 0.6 * strength))
            context.set_line_width(2 + 10 * strength * (1 - progress))
            context.arc(x, y, size * 0.55 + progress * reach * 0.6, 0, 2 * math.pi)
            context.stroke()


class Aurora(Scene):
    """Big soft lights which drift through the view, each glowing with some bands."""

    # Drawn this much smaller and stretched over the view: soft, and much less work.
    SHRINK = 8
    LIGHTS = 5
    light = True

    def __init__(self, seed: int | None = None):
        super().__init__(seed)
        # The small picture of the lights (kept from one frame to the next).
        self._surface: Optional[cairo.ImageSurface] = None

    @property
    def idle(self) -> bool:
        return False  # the lights drift

    def draw(
        self,
        context: cairo.Context,
        levels: List[float],
        width: int,
        height: int,
        cover: Cover,
        accent: Gdk.RGBA,
    ):
        if not levels:
            return
        small_width = max(1, width // self.SHRINK)
        small_height = max(1, height // self.SHRINK)
        surface = self._surface
        if surface is None or (surface.get_width(), surface.get_height()) != (
            small_width,
            small_height,
        ):
            surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, small_width, small_height)
            self._surface = surface
        small = cairo.Context(surface)
        small.set_operator(cairo.OPERATOR_CLEAR)
        small.paint()
        small.set_operator(cairo.OPERATOR_OVER)
        per_light = max(1, len(levels) // self.LIGHTS)
        for light in range(self.LIGHTS):
            mine = levels[light * per_light : (light + 1) * per_light] or levels[-1:]
            level = sum(mine) / len(mine)
            x = small_width * (
                0.5 + 0.42 * math.sin(self.time * (0.11 + 0.03 * light) + light * 2.1)
            )
            y = small_height * (0.5 + 0.38 * math.cos(self.time * (0.09 + 0.02 * light) + light))
            radius = min(small_width, small_height) * (0.25 + 0.55 * level)
            red, green, blue = shifted(accent, light / self.LIGHTS * 0.6 + self.time * 0.01)
            glow = cairo.RadialGradient(x, y, 0, x, y, radius)
            glow.add_color_stop_rgba(0, red, green, blue, 0.12 + 0.5 * level)
            glow.add_color_stop_rgba(1, red, green, blue, 0)
            small.set_source(glow)
            # (Only where it reaches to: beyond that there is nothing of it.)
            small.rectangle(
                math.floor(x - radius),
                math.floor(y - radius),
                math.ceil(2 * radius) + 2,
                math.ceil(2 * radius) + 2,
            )
            small.fill()
        del small

        context.save()
        context.scale(width / small_width, height / small_height)
        context.set_source_surface(surface, 0, 0)
        context.get_source().set_filter(cairo.FILTER_BILINEAR)
        context.paint()
        context.restore()


class Bubbles(Scene):
    """Bubbles rise from the bottom: more of them the louder it is, big ones for bass."""

    MOST = 70

    def __init__(self, seed: int | None = None):
        super().__init__(seed)
        # Every bubble: [x, y, radius, speed, wobble, hue]
        self.bubbles: List[List[float]] = []
        self._owed = 0.0

    def advance(self, levels: List[float], elapsed: float, width: int, height: int, cover: Cover):
        super().advance(levels, elapsed, width, height, cover)
        for bubble in self.bubbles:
            bubble[1] -= bubble[3] * elapsed
        self.bubbles = [bubble for bubble in self.bubbles if bubble[1] > -bubble[2]]
        if not levels:
            return
        self._owed += volume(levels) * 22 * elapsed
        while self._owed >= 1 and len(self.bubbles) < self.MOST:
            self._owed -= 1
            band = self.random.randrange(len(levels))
            # The low bands are the big, slow ones.
            lowness = 1 - band / len(levels)
            radius = 5 + 34 * levels[band] * (0.35 + 0.65 * lowness)
            self.bubbles.append(
                [
                    self.random.random() * width,
                    height + radius,
                    radius,
                    50 + 170 * (1 - lowness * 0.7) * (0.5 + self.random.random()),
                    self.random.random() * 2 * math.pi,
                    0.3 * band / len(levels),
                ]
            )
        self._owed = min(self._owed, 1.0)

    @property
    def idle(self) -> bool:
        return not self.bubbles

    def draw(
        self,
        context: cairo.Context,
        levels: List[float],
        width: int,
        height: int,
        cover: Cover,
        accent: Gdk.RGBA,
    ):
        swell = 1 + 0.3 * bass(levels)
        context.set_line_width(1.5)
        tint = tints(accent)
        for x, y, radius, _, wobble, hue in self.bubbles:
            red, green, blue = tint(hue)
            x += math.sin(self.time * 2 + wobble) * radius * 0.5
            context.arc(x, y, radius * swell, 0, 2 * math.pi)
            context.set_source_rgba(red, green, blue, 0.16)
            context.fill_preserve()
            context.set_source_rgba(red, green, blue, 0.6)
            context.stroke()
            # The shine.
            context.arc(x - radius * 0.35, y - radius * 0.35, radius * 0.16, 0, 2 * math.pi)
            context.set_source_rgba(1, 1, 1, 0.45)
            context.fill()


class WarpSpeed(Scene):
    """Stars fly out of the cover towards the edges, as fast as the music is loud."""

    STARS = 220

    def __init__(self, seed: int | None = None):
        super().__init__(seed)
        # Every star: [angle, distance from the cover, how fast it is, hue]
        self.stars: List[List[float]] = []
        self.speed = 0.0

    def _star(self, distance: float) -> List[float]:
        return [
            self.random.random() * 2 * math.pi,
            distance,
            0.4 + self.random.random(),
            self.random.random() * 0.25,
        ]

    def advance(self, levels: List[float], elapsed: float, width: int, height: int, cover: Cover):
        super().advance(levels, elapsed, width, height, cover)
        reach = math.hypot(width, height)
        if not self.stars:
            self.stars = [self._star(self.random.random() * reach) for _ in range(self.STARS)]
        # Cruising slowly when it is quiet, and jumping with the bass.
        wanted = 25 + 1400 * volume(levels) ** 2 + 900 * bass(levels) ** 3
        self.speed += (wanted - self.speed) * min(1.0, elapsed * 6)
        for index, star in enumerate(self.stars):
            # Faster the further out: that is what makes it look like depth.
            star[1] += self.speed * star[2] * (0.25 + star[1] / reach * 2.2) * elapsed
            if star[1] > reach:
                self.stars[index] = self._star(self.random.random() * 40)

    @property
    def idle(self) -> bool:
        return False  # the stars never stop

    def draw(
        self,
        context: cairo.Context,
        levels: List[float],
        width: int,
        height: int,
        cover: Cover,
        accent: Gdk.RGBA,
    ):
        x, y, size = cover
        reach = math.hypot(width, height)
        context.set_line_cap(cairo.LINE_CAP_ROUND)
        tint = tints(accent)
        for angle, distance, speed, hue in self.stars:
            far = distance / reach
            streak = 3 + self.speed * speed * (0.25 + far * 2.2) * 0.05
            red, green, blue = tint(hue)
            context.set_source_rgba(red, green, blue, min(0.95, 0.4 + far * 1.6))
            context.set_line_width(1.5 + far * 4.5)
            start = size * 0.5 + distance
            across, down = math.cos(angle), math.sin(angle)
            context.move_to(x + across * (start - streak), y + down * (start - streak))
            context.line_to(x + across * start, y + down * start)
            context.stroke()


class Confetti(Scene):
    """Every hit of the bass throws a handful of confetti out of the cover."""

    MOST = 320
    LIFETIME = 3.5
    GRAVITY = 900.0

    def __init__(self, seed: int | None = None):
        super().__init__(seed)
        self._hits = Rise()
        # Every piece: [x, y, speed x, speed y, age, turn, turning speed, hue, size]
        self.pieces: List[List[float]] = []

    def advance(self, levels: List[float], elapsed: float, width: int, height: int, cover: Cover):
        super().advance(levels, elapsed, width, height, cover)
        for piece in self.pieces:
            piece[3] += self.GRAVITY * elapsed
            piece[2] *= 1 - min(1.0, 0.8 * elapsed)  # the air slows it down
            piece[0] += piece[2] * elapsed
            piece[1] += piece[3] * elapsed
            piece[4] += elapsed
            piece[5] += piece[6] * elapsed
        self.pieces = [
            piece for piece in self.pieces if piece[4] < self.LIFETIME and piece[1] < height + 20
        ]
        low = bass(levels)
        if self._hits.advance(low, elapsed):
            x, y, size = cover
            for _ in range(min(int(12 + 40 * low), self.MOST - len(self.pieces))):
                angle = -math.pi / 2 + (self.random.random() - 0.5) * 2.6
                speed = (350 + 650 * self.random.random()) * (0.6 + low)
                self.pieces.append(
                    [
                        x + (self.random.random() - 0.5) * size,
                        y - size * 0.3,
                        math.cos(angle) * speed,
                        math.sin(angle) * speed,
                        0.0,
                        self.random.random() * math.pi,
                        (self.random.random() - 0.5) * 16,
                        self.random.random(),
                        5 + 7 * self.random.random(),
                    ]
                )

    @property
    def idle(self) -> bool:
        return not self.pieces

    def draw(
        self,
        context: cairo.Context,
        levels: List[float],
        width: int,
        height: int,
        cover: Cover,
        accent: Gdk.RGBA,
    ):
        tint = tints(accent)
        for x, y, _, _, age, turn, _, hue, size in self.pieces:
            red, green, blue = tint(hue)
            context.set_source_rgba(red, green, blue, min(1.0, (self.LIFETIME - age) * 1.5) * 0.9)
            context.save()
            context.translate(x, y)
            context.rotate(turn)
            # Seen more or less from the side as it tumbles.
            context.scale(1, 0.25 + 0.75 * abs(math.cos(turn * 1.7)))
            context.rectangle(-size / 2, -size / 4, size, size / 2)
            context.fill()
            context.restore()


# The scenes there are (the value of the ``visualizer_type`` setting -> label, scene).
SCENES: Dict[str, Tuple[str, Type[Scene]]] = {
    "ring": ("Cover Ring", CoverRing),
    "ripples": ("Ripples", Ripples),
    "aurora": ("Aurora", Aurora),
    "bubbles": ("Bubbles", Bubbles),
    "warp": ("Warp Speed", WarpSpeed),
    "confetti": ("Confetti", Confetti),
}
