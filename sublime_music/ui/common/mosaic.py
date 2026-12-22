"""
Cover mosaics: one image made of up to four covers, for things which have songs but no
picture of their own (a playlist on a server which doesn't make one).
"""

import hashlib
import tempfile
from pathlib import Path
from typing import Any, Iterable, List, Optional, Sequence

from gi.repository import GdkPixbuf

# How many songs are looked at for covers. A playlist of whole albums has long runs
# of the same cover, and reading a cached song's cover is a database query each.
MOSAIC_SONGS_CONSIDERED = 60
MOSAIC_SIZE = 400  # pixels; shown at half of that at most

_directory: Optional[tempfile.TemporaryDirectory] = None


def mosaic_cover_ids(songs: Iterable[Any]) -> List[str]:
    """
    The covers which make up the mosaic for ``songs``: the first four different ones,
    in the order the songs come.

    >>> from types import SimpleNamespace as S
    >>> mosaic_cover_ids(S(cover_art=c) for c in ("a", "a", None, "b", "a", "c", "d", "e"))
    ['a', 'b', 'c', 'd']
    >>> mosaic_cover_ids([S(cover_art="a"), S(cover_art="")])
    ['a']
    """
    cover_ids: List[str] = []
    for i, song in enumerate(songs):
        if i >= MOSAIC_SONGS_CONSIDERED or len(cover_ids) == 4:
            break
        cover_id = song.cover_art
        if cover_id and cover_id not in cover_ids:
            cover_ids.append(cover_id)
    return cover_ids


def mosaic_layout(count: int) -> List[int]:
    """
    Which cover (by index) goes on each of the four tiles: top left, top right, bottom
    left, bottom right. Two or three covers are repeated diagonally rather than leaving
    tiles empty.

    >>> [mosaic_layout(n) for n in (1, 2, 3, 4)]
    [[0, 0, 0, 0], [0, 1, 1, 0], [0, 1, 2, 0], [0, 1, 2, 3]]
    """
    return [[0, 0, 0, 0], [0, 1, 1, 0], [0, 1, 2, 0], [0, 1, 2, 3]][min(count, 4) - 1]


def _tile(filename: str, size: int) -> GdkPixbuf.Pixbuf:
    """The image scaled to cover a ``size`` square, cropped to it around its centre."""
    pixbuf = GdkPixbuf.Pixbuf.new_from_file(filename)
    width, height = pixbuf.get_width(), pixbuf.get_height()
    scale = size / min(width, height)
    scaled = pixbuf.scale_simple(
        max(size, round(width * scale)),
        max(size, round(height * scale)),
        GdkPixbuf.InterpType.BILINEAR,
    )
    x = (scaled.get_width() - size) // 2
    y = (scaled.get_height() - size) // 2
    return scaled.new_subpixbuf(x, y, size, size)


def make_mosaic(filenames: Sequence[str]) -> Optional[str]:
    """
    Makes the mosaic of the image files (of which there are two to four) and returns
    its file name, or ``None`` if fewer than two of them are images. The file lives as
    long as the app runs, and the same covers give the same file. Doesn't touch any
    widget, so it may run on any thread.
    """
    global _directory
    tiles = []
    for filename in filenames[:4]:
        try:
            tiles.append(_tile(filename, MOSAIC_SIZE // 2))
        except Exception:
            continue  # not an image (any more); do without it
    if len(tiles) < 2:
        return None

    if _directory is None:
        _directory = tempfile.TemporaryDirectory(prefix="sublime-music-mosaics-")
    key = hashlib.sha1("\n".join(filenames[:4]).encode()).hexdigest()
    destination = Path(_directory.name, f"{key}.png")
    if not destination.exists():
        half = MOSAIC_SIZE // 2
        canvas = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, True, 8, MOSAIC_SIZE, MOSAIC_SIZE)
        canvas.fill(0x00000000)
        for position, tile_index in enumerate(mosaic_layout(len(tiles))):
            tile = tiles[tile_index]
            tile.copy_area(0, 0, half, half, canvas, (position % 2) * half, (position // 2) * half)
        # Written under another name first: two threads may make the same mosaic.
        partial = destination.with_name(f"{key}.{id(canvas)}.tmp")
        canvas.savev(str(partial), "png", [], [])
        partial.replace(destination)
    return str(destination)
