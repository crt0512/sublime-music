import logging
import math
import os
import re
import threading
import time
from collections import deque
from datetime import timedelta
from typing import Callable, Deque, Dict, List, Optional, Tuple, Type, Union, cast

import mpv

from ..adapters.api_objects import Song
from .base import Player, PlayerDeviceEvent, PlayerEvent

REPLAY_GAIN_KEY = "Replay Gain"
GAPLESS_PLAYBACK_KEY = "Gapless Playback"

_MPV_LOG_LEVELS = {
    "fatal": logging.CRITICAL,
    "error": logging.ERROR,
    "warn": logging.WARNING,
    "info": logging.INFO,
}


def _forward_mpv_log(level: str, component: str, message: str):
    """
    Forward libmpv's log messages to Python logging.

    Only warnings and worse are requested from mpv, so this stays quiet normally, but
    things like "Audio device underrun detected" or ffmpeg decode errors end up in the
    app log with a timestamp instead of vanishing.
    """
    logging.getLogger("mpv").log(
        _MPV_LOG_LEVELS.get(level, logging.DEBUG), f"[{component}] {message.rstrip()}"
    )


class BandLevels:
    """
    Measures how loud the frequency bands of what mpv plays are, for the visualizer.

    mpv has no way to hand out the audio it plays, so an audio filter measures it: the
    audio is split into bands, and the level of every band is printed (by ffmpeg's
    ``ametadata``) into a pipe which is read here. The audio which is heard passes
    through unchanged: the filter is told the format of the audio (see
    :meth:`filter`) and keeps the sample format, rate and channels of what is heard.

    The filter runs ahead of what is heard (mpv buffers some audio), so the levels are
    kept with their time in the song, and :meth:`at` picks the ones for a position.
    """

    # How many bands are measured, normally and for the visualizers which show more
    # detail (every band costs about as much processor time as the next).
    BANDS = 16
    DETAILED_BANDS = 40
    FILTER_LABEL = "sublime-visualizer"
    _LOWEST_HZ = 50.0
    _HIGHEST_HZ = 8000.0
    # The bands are measured on a mono copy at this rate, this many samples at a time
    # (43 times a second).
    _SAMPLE_RATE = 22050
    _FRAME_SAMPLES = 512
    # Which level (dB) fills a band entirely: music has somewhat more energy in the low
    # bands, so the highest band gets there _TILT_DB earlier than the lowest.
    _FULL_DB = -10.0
    _TILT_DB = 5.0
    _RANGE_DB = 28.0
    # Levels further than this (seconds) ahead of the position are left from before a
    # seek, and ones this far behind it are too old to show.
    _MAX_AHEAD = 3.0
    _MAX_BEHIND = 0.5
    # The levels are measured 43 times a second: when none have been due for this long
    # (seconds), nothing is heard (the song is loading or has stalled), whatever the
    # player says about its position.
    _STALE_AFTER = 0.3

    def __init__(self) -> None:
        self._read_fd, self._write_fd = os.pipe()
        self._lock = threading.Lock()
        # (seconds into the song, level of each band)
        self._frames: Deque[Tuple[float, List[float]]] = deque(maxlen=512)
        self._last: Optional[List[float]] = None
        # When (time.monotonic()) the last levels became the ones which are heard.
        self._last_at = 0.0
        self.bands = self.BANDS
        threading.Thread(target=self._read, name="visualizer-levels", daemon=True).start()

    # mpv's names of sample formats -> ffmpeg's.
    _SAMPLE_FORMATS = {
        "u8": "u8",
        "s16": "s16",
        "s32": "s32",
        "s64": "s64",
        "float": "flt",
        "double": "dbl",
        "u8p": "u8p",
        "s16p": "s16p",
        "s32p": "s32p",
        "s64p": "s64p",
        "floatp": "fltp",
        "doublep": "dblp",
    }

    def filter(
        self, sample_format: str, sample_rate: int, channels: str, bands: int = BANDS
    ) -> Optional[str]:
        """
        The mpv audio filter (as for ``af add``) which feeds this.

        :param sample_format, sample_rate, channels: the format of the audio which is
            played, as in mpv's ``audio-params`` (``"s16"``, 44100, ``"stereo"``): what
            is heard stays in this format. Without it, ffmpeg would settle the two
            sides of the filter on a format of its liking (the low sample rate which
            is good enough for measuring).
        :param bands: how many bands to measure from now on.
        :returns: ``None`` for a format which cannot be kept for sure.
        """
        self.bands = bands
        self.clear()
        ffmpeg_format = self._SAMPLE_FORMATS.get(sample_format)
        if not ffmpeg_format or sample_rate <= 0 or not re.fullmatch(r"[a-z0-9.()]+", channels):
            return None
        if channels.startswith("unknown"):
            return None
        heard = f"aformat=sample_fmts={{}}:sample_rates={sample_rate}:channel_layouts={channels}"
        band_range = range(self.bands)
        octaves = math.log2(self._HIGHEST_HZ / self._LOWEST_HZ)
        band_octaves = octaves / (self.bands - 1)
        measured = []
        for band in band_range:
            frequency = self._LOWEST_HZ * 2 ** (octaves * band / (self.bands - 1))
            measured.append(
                f"[b{band}]bandpass=f={frequency:.1f}:width_type=o:w={band_octaves:.3f},"
                "astats=metadata=1:reset=1:measure_perchannel=none:measure_overall=RMS_level,"
                f"ametadata=mode=add:key=band:value={band},"
                f"ametadata=mode=print:file=/dev/fd/{self._write_fd}:direct=1[d{band}]"
            )
        graph = (
            # [o] is what is heard, [a] is measured.
            "asplit=2[o][a];"
            f"[a]pan=mono|c0=0.5*c0+0.5*c1,aresample={self._SAMPLE_RATE},"
            f"asetnsamples={self._FRAME_SAMPLES},"
            f"asplit={self.bands}{''.join(f'[b{band}]' for band in band_range)};"
            + ";".join(measured)
            # The measured bands are mixed back in, silenced: mpv only runs what its
            # output needs, and bands leading nowhere would fall behind the music.
            + f";{''.join(f'[d{band}]' for band in band_range)}"
            f"amix=inputs={self.bands}:normalize=0,volume=0,{heard.format('fltp')}[z];"
            # Mixing is done in floating point, which holds every sample of up to 24
            # bits exactly; the samples are put back into their format afterwards.
            f"[o]{heard.format('fltp')}[h];"
            "[h][z]amix=inputs=2:weights=1 0:normalize=0:duration=first,"
            + heard.format(ffmpeg_format)
        )
        return f"@{self.FILTER_LABEL}:lavfi=[{graph}]"

    def _read(self):
        # ametadata prints, for every band of every frame:
        #   frame:12   pts:6144    pts_time:0.278639
        #   band=3
        #   lavfi.astats.Overall.RMS_level=-23.411532
        position: Optional[float] = None
        band: Optional[int] = None
        levels: Dict[int, float] = {}
        with os.fdopen(self._read_fd, "r", errors="replace") as lines:
            for line in lines:
                try:
                    if line.startswith("frame:"):
                        frame_position = float(line.rsplit("pts_time:", 1)[1])
                        if frame_position != position:
                            position, levels = frame_position, {}
                    elif line.startswith("band="):
                        band = int(line[5:])
                    elif "RMS_level=" in line and band is not None and position is not None:
                        if band >= self.bands:
                            continue  # printed before the number of bands changed
                        levels[band] = self._level(band, float(line.rsplit("=", 1)[1]))
                        if len(levels) == self.bands:
                            frame = [levels[b] for b in range(self.bands)]
                            with self._lock:
                                if self._frames and position < self._frames[-1][0]:
                                    # Back in time: another song, or a seek. What was
                                    # measured ahead of the old position would be in
                                    # the way of this until its time came.
                                    self._frames.clear()
                                self._frames.append((position, frame))
                            levels = {}
                except (ValueError, IndexError, KeyError):
                    continue  # "nan", or a line which is not as expected

    def _level(self, band: int, decibels: float) -> float:
        if math.isnan(decibels):
            return 0.0
        full = self._FULL_DB - self._TILT_DB * band / (self.bands - 1)
        return max(0.0, min(1.0, 1 + (decibels - full) / self._RANGE_DB))

    def clear(self):
        with self._lock:
            self._frames.clear()
            self._last = None

    def at(self, position: float) -> Optional[List[float]]:
        """The levels which are heard ``position`` seconds into the song."""
        with self._lock:
            while self._frames:
                frame_position, levels = self._frames[0]
                if frame_position > position + self._MAX_AHEAD:
                    self._frames.popleft()  # from before a seek
                elif frame_position > position:
                    break  # not heard yet
                else:
                    self._frames.popleft()
                    if frame_position >= position - self._MAX_BEHIND:
                        self._last = levels
                        self._last_at = time.monotonic()
            if time.monotonic() - self._last_at > self._STALE_AFTER:
                self._last = None
            return self._last


class MPVPlayer(Player):
    enabled = True
    name = "Local Playback"
    can_start_playing_with_no_latency = True
    supported_schemes = {"http", "https", "file"}
    song_loaded = False

    _progress_value_lock = threading.Lock()
    _progress_value_count = 0

    _volume = 100.0
    _muted = False

    _is_mock = False

    supports_visualizer = True
    _band_levels: Optional[BandLevels] = None
    _visualizer_enabled = False
    # Where mpv said the playback was (seconds into the song), and when
    # (time.monotonic()); None when there is no position.
    _position: Optional[Tuple[float, float]] = None
    # Whether nothing is heard: paused, buffering, or nothing loaded.
    _idle = True
    # The format of the audio which is played (sample format, rate, channels), and the
    # one the visualizer's filter was made for (None: there is no filter).
    _audio_format: Optional[Tuple[str, int, str]] = None
    _visualizer_filter_format: Optional[Tuple[str, int, str, int]] = None
    _visualizer_bands = BandLevels.BANDS
    _visualizer_lock = threading.Lock()

    @staticmethod
    def get_configuration_options() -> Dict[str, Union[Type, Tuple[str, ...]]]:
        return {
            REPLAY_GAIN_KEY: ("Disabled", "Track", "Album"),
            GAPLESS_PLAYBACK_KEY: ("Disabled", "Enabled"),
        }

    def __init__(
        self,
        on_timepos_change: Callable[[Optional[float]], None],
        on_track_end: Callable[[], None],
        on_player_event: Callable[[PlayerEvent], None],
        player_device_change_callback: Callable[[PlayerDeviceEvent], None],
        config: Dict[str, Union[str, int, bool]],
    ):
        self.mpv = mpv.MPV(log_handler=_forward_mpv_log, loglevel="warn")
        self._mpv_version = MPVPlayer._parse_mpv_version(self.mpv.mpv_version)
        if MPVPlayer._is_mock:
            self.mpv.audio_device = "null"
        self.mpv.audio_client_name = "sublime-music"
        self.change_settings(config)

        @self.mpv.property_observer("time-pos")
        def time_observer(_, value: Optional[float]):
            self._position = None if value is None else (value, time.monotonic())
            on_timepos_change(value)
            if value is None and self._progress_value_count > 1:
                on_track_end()
                with self._progress_value_lock:
                    self._progress_value_count = 0

            if value:
                with self._progress_value_lock:
                    self._progress_value_count += 1

        @self.mpv.property_observer("core-idle")
        def idle_observer(_, value: Optional[bool]):
            self._idle = value is not False

        @self.mpv.property_observer("audio-params")
        def audio_params_observer(_, value: Optional[dict]):
            if not value:
                return  # nothing is loaded: the filter can stay as it is
            try:
                self._audio_format = (
                    str(value["format"]),
                    int(value["samplerate"]),
                    str(value["channels"]),
                )
            except (KeyError, ValueError):
                return
            self._update_visualizer_filter()

        @self.mpv.property_observer("demuxer-cache-time")
        def cache_size_observer(_, value: Optional[float]):
            on_player_event(
                PlayerEvent(
                    PlayerEvent.EventType.STREAM_CACHE_PROGRESS_CHANGE,
                    "this device",
                    stream_cache_duration=value,
                )
            )

        # Indicate to the UI that we exist.
        player_device_change_callback(
            PlayerDeviceEvent(
                PlayerDeviceEvent.Delta.ADD, type(self), "this device", "This Device"
            )
        )

    def change_settings(self, config: Dict[str, Union[str, int, bool]]):
        self.config = config
        self.mpv.replaygain = {
            "Disabled": "no",
            "Track": "track",
            "Album": "album",
        }.get(cast(str, config.get(REPLAY_GAIN_KEY, "Disabled")), "no")

    def refresh_players(self):
        # Don't do anything
        pass

    def set_current_device_id(self, device_id: str):
        # Don't do anything beacuse it should always be the "this device" ID.
        pass

    def shutdown(self):
        pass

    def reset(self):
        self.song_loaded = False
        with self._progress_value_lock:
            self._progress_value_count = 0

    @property
    def playing(self) -> bool:
        return not self.mpv.pause

    @property
    def gapless_playback(self) -> bool:
        return self.config.get(GAPLESS_PLAYBACK_KEY) == "Enabled"

    def get_volume(self) -> float:
        return self._volume

    def set_volume(self, volume: float):
        if not self._muted:
            self.mpv.volume = volume
        self._volume = volume

    def get_is_muted(self) -> bool:
        return self._muted

    def set_muted(self, muted: bool):
        self.mpv.volume = 0 if muted else self._volume
        self._muted = muted

    def set_visualizer_enabled(self, enabled: bool, detailed: bool = False):
        self._visualizer_enabled = enabled
        self._visualizer_bands = BandLevels.DETAILED_BANDS if detailed else BandLevels.BANDS
        self._update_visualizer_filter()

    def _update_visualizer_filter(self):
        """
        Has mpv measure the levels with a filter made for the format of the audio which
        is played, or removes the filter. (A song in another format gets a new filter,
        and so does another number of bands.)
        """
        with self._visualizer_lock:
            wanted = None
            if self._visualizer_enabled and self._audio_format:
                wanted = (*self._audio_format, self._visualizer_bands)
            if wanted == self._visualizer_filter_format:
                return
            try:
                audio_filter = None
                if wanted:
                    if self._band_levels is None:
                        self._band_levels = BandLevels()
                    self._band_levels.clear()
                    audio_filter = self._band_levels.filter(*wanted)
                if audio_filter:
                    # Replaces the filter for another format, as it has the same label.
                    self.mpv.command("af", "add", audio_filter)
                elif self._visualizer_filter_format:
                    self.mpv.command("af", "remove", f"@{BandLevels.FILTER_LABEL}")
                    wanted = None
                self._visualizer_filter_format = wanted if audio_filter else None
            except Exception:
                # An mpv/ffmpeg without one of the filters: there is no visualizer then.
                logging.exception("Could not switch the visualizer's audio filter")
                self._visualizer_filter_format = None

    def get_visualizer_levels(self) -> Optional[List[float]]:
        position = self._position
        if not self._visualizer_enabled or self._band_levels is None:
            return None
        if self._idle or position is None:
            return None
        # mpv tells the position every so often: it has moved on since.
        seconds, told_at = position
        return self._band_levels.at(seconds + min(time.monotonic() - told_at, 0.5))

    @staticmethod
    def _parse_mpv_version(version: str) -> Tuple[int, ...]:
        """
        Parses the ``mpv-version`` property into a comparable tuple.

        >>> MPVPlayer._parse_mpv_version("mpv v0.40.0")
        (0, 40, 0)
        >>> MPVPlayer._parse_mpv_version("mpv 0.37.0-dirty")
        (0, 37, 0)
        >>> MPVPlayer._parse_mpv_version("unknown")
        (0, 0, 0)
        """
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
        return tuple(int(group) for group in match.groups()) if match else (0, 0, 0)

    def _loadfile(self, uri: str, flags: str, options: Dict[str, str]):
        args: list = [uri, flags]
        if self._mpv_version >= (0, 38, 0):
            # mpv 0.38 inserted an ``index`` argument between the flags and the options.
            # Passing the options in its place fails with "Invalid value for mpv
            # parameter". -1 is the default index (the end of the playlist).
            args.append(-1)
        args.append(",".join(f"{k}={v}" for k, v in options.items()))
        self.mpv.command("loadfile", *args)

    def play_media(self, uri: str, progress: timedelta, song: Song):
        with self._progress_value_lock:
            self._progress_value_count = 0

        # Clears everything except the currently-playing song
        self.mpv.command("playlist-clear")

        self._loadfile(
            uri,
            "replace",
            {"force-seekable": "yes", "start": str(progress.total_seconds())},
        )
        self.mpv.pause = False
        self.song_loaded = True

    def pause(self):
        self.mpv.pause = True

    def play(self):
        self.mpv.pause = False

    def seek(self, position: timedelta):
        self.mpv.seek(str(position.total_seconds()), "absolute")

    def next_media_cached(self, uri: str, song: Song):
        if not self.gapless_playback:
            return

        # Ensure the only 2 things in the playlist are the current song
        # and the next song for gapless playback
        self.mpv.command("playlist-clear")
        self.mpv.command("loadfile", uri, "append")
