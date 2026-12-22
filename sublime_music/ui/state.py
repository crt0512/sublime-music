from dataclasses import dataclass, field
from datetime import timedelta
from enum import Enum
from typing import Any, Callable, Dict, List, Optional, Set, Tuple, Type

from ..adapters import AlbumSearchQuery, SongQuery
from ..adapters.api_objects import Genre, Song
from ..util import this_decade

# A play queue can hold a whole library (the Songs tab queues everything it lists).
# The queue itself is only a tuple of song IDs, which is cheap at any length. What is
# not cheap is whatever handles the queue song by song: the queue popover (song details
# and a cover per row), the MPRIS track list (sent over DBus in full whenever it
# changes) and saving the queue to the server (every ID goes into the request). Those
# work on a window of the queue around the current song instead, see
# play_queue_window.
#
# The queue popover: at most this many rows, of which up to QUEUE_VIEW_LEAD are before
# the current song. The window moves in steps of QUEUE_VIEW_STEP songs, so that the
# list isn't rebuilt on every song change.
QUEUE_VIEW_SIZE = 250
QUEUE_VIEW_LEAD = 50
QUEUE_VIEW_STEP = 100
# What is saved to the server (and so what another device can resume).
SERVER_QUEUE_SIZE = 1000
SERVER_QUEUE_LEAD = 50


def play_queue_window(
    current_index: int, length: int, size: int, lead: int, step: int = 1
) -> range:
    """
    The part of a play queue of ``length`` songs to handle song by song: at most
    ``size`` songs around ``current_index``, of which up to ``lead`` come before it.
    With ``step``, the window only moves once the current song has advanced that far.

    A queue which fits is covered whole, so short queues behave as they always did:

    >>> play_queue_window(40, 128, size=250, lead=50, step=100)
    range(0, 128)
    >>> play_queue_window(-1, 0, size=250, lead=50, step=100)
    range(0, 0)

    A long one:

    >>> play_queue_window(0, 20000, size=250, lead=50, step=100)
    range(0, 250)
    >>> play_queue_window(199, 20000, size=250, lead=50, step=100)
    range(50, 300)
    >>> play_queue_window(200, 20000, size=250, lead=50, step=100)
    range(150, 400)
    >>> play_queue_window(19999, 20000, size=250, lead=50, step=100)
    range(19750, 20000)
    >>> play_queue_window(5000, 20000, size=1000, lead=50)
    range(4950, 5950)
    """
    if length <= size:
        return range(0, length)
    current_index = min(max(current_index, 0), length - 1)
    start = (current_index // step) * step - lead
    start = min(max(start, 0), length - size)
    return range(start, start + size)


class RepeatType(Enum):
    NO_REPEAT = 0
    REPEAT_QUEUE = 1
    REPEAT_SONG = 2

    @property
    def icon(self) -> str:
        """
        Get the icon for the repeat type.

        >>> RepeatType.NO_REPEAT.icon, RepeatType.REPEAT_QUEUE.icon
        ('media-playlist-repeat-symbolic', 'media-playlist-repeat-symbolic')
        >>> RepeatType.REPEAT_SONG.icon
        'media-playlist-repeat-song-symbolic'
        """
        song_str = "-song" if self == RepeatType.REPEAT_SONG else ""
        return f"media-playlist-repeat{song_str}-symbolic"

    def as_mpris_loop_status(self) -> str:
        return ["None", "Playlist", "Track"][self.value]

    @staticmethod
    def from_mpris_loop_status(loop_status: str) -> "RepeatType":
        return {
            "None": RepeatType.NO_REPEAT,
            "Track": RepeatType.REPEAT_SONG,
            "Playlist": RepeatType.REPEAT_QUEUE,
        }[loop_status]


@dataclass
class UIState:
    """Represents the UI state of the application."""

    @dataclass(unsafe_hash=True)
    class UINotification:
        markup: str
        actions: Tuple[Tuple[str, Callable[[], None]], ...] = field(default_factory=tuple)
        icon: Optional[str] = None

    version: int = 1

    # Play state
    playing: bool = False
    current_song_index: int = -1
    play_queue: Tuple[str, ...] = field(default_factory=tuple)
    old_play_queue: Tuple[str, ...] = field(default_factory=tuple)
    _volume: Dict[str, float] = field(default_factory=lambda: {"this device": 100.0})
    is_muted: bool = False
    repeat_type: RepeatType = RepeatType.NO_REPEAT
    shuffle_on: bool = False
    song_progress: timedelta = timedelta()
    song_stream_cache_progress: Optional[timedelta] = timedelta()
    current_device: str = "this device"
    connecting_to_device: bool = False
    connected_device_name: Optional[str] = None
    available_players: Dict[Type, Set[Tuple[str, str]]] = field(default_factory=dict)

    # UI state
    current_tab: str = "albums"
    selected_album_id: Optional[str] = None
    album_navigation_token: int = 0
    selected_artist_id: Optional[str] = None
    artist_filter_text: str = ""
    artist_sort: str = "name_asc"
    selected_browse_element_id: Optional[str] = None
    selected_playlist_id: Optional[str] = None
    playlist_sort: str = "name_asc"
    album_sort_direction: str = "ascending"
    album_page_size: int = 30
    album_page: int = 0
    current_notification: Optional[UINotification] = None
    playlist_details_expanded: bool = True
    artist_details_expanded: bool = True
    loading_play_queue: bool = False

    # State for Album sort.
    class _DefaultGenre(Genre):
        def __init__(self):
            self.name = "Rock"

    current_album_search_query: AlbumSearchQuery = field(
        default_factory=lambda: AlbumSearchQuery(
            AlbumSearchQuery.Type.NEWEST,
            genre=UIState._DefaultGenre(),
            year_range=this_decade(),
        )
    )

    active_playlist_id: Optional[str] = None

    # State for the Songs tab.
    song_query: SongQuery = field(default_factory=SongQuery)
    song_columns: Optional[List[str]] = None  # visible columns in order; None: the defaults

    def __getstate__(self):
        state = self.__dict__.copy()
        del state["song_stream_cache_progress"]
        del state["current_notification"]
        del state["playing"]
        del state["available_players"]
        return state

    def __setstate__(self, state: Dict[str, Any]):
        self.__dict__.update(state)
        self.song_stream_cache_progress = None
        self.current_notification = None
        self.playing = False

    def __init_available_players__(self):
        from sublime_music.players import PlayerManager

        self.available_players = {pt: set() for pt in PlayerManager.available_player_types}

    def migrate(self):
        # Fields added after this state file was written get their defaults.
        if "artist_filter_text" not in self.__dict__:
            self.artist_filter_text = ""
        if "artist_sort" not in self.__dict__:
            self.artist_sort = "name_asc"
        if "song_query" not in self.__dict__:
            self.song_query = SongQuery()
        if "song_columns" not in self.__dict__:
            self.song_columns = None

    _current_song: Optional[Song] = None

    @property
    def current_song(self) -> Optional[Song]:
        if not self.play_queue or self.current_song_index < 0:
            return None

        from sublime_music.adapters import AdapterManager

        current_song_id = self.play_queue[self.current_song_index]

        if not self._current_song or self._current_song.id != current_song_id:
            self._current_song = AdapterManager.get_song_details(current_song_id).result()

        return self._current_song

    @property
    def next_song_index(self) -> Optional[int]:
        # If nothing is playing there is no next song
        if self.current_song_index < 0:
            return None

        if self.repeat_type == RepeatType.REPEAT_SONG:
            return self.current_song_index

        # If we are at the end of the play queue
        if self.current_song_index == len(self.play_queue) - 1:
            # If we are repeating the queue, jump back to the beginning
            if self.repeat_type == RepeatType.REPEAT_QUEUE:
                return 0

            # Otherwise, there isn't a next song
            return None

        # In all other cases, it's the song after the current one
        return self.current_song_index + 1

    @property
    def volume(self) -> float:
        return self._volume.get(self.current_device, 100.0)

    @volume.setter
    def volume(self, value: float):
        self._volume[self.current_device] = value
