import os
import time
from datetime import timedelta
from pathlib import Path

from sublime_music.adapters.api_objects import Song
from sublime_music.players.mpv import BandLevels, MPVPlayer

# from time import sleep


MPVPlayer._is_mock = True


def test_init():
    empty_fn = lambda *_, **__: None
    MPVPlayer(empty_fn, empty_fn, empty_fn, empty_fn, {"Replay Gain": "Disabled"})


def is_close(expected: float, value: float, delta: float = 0.5) -> bool:
    print(f"EXPECTED: {expected}, VALUE: {value}")  # noqa: T201
    return abs(value - expected) < delta


def test_play():
    empty_fn = lambda *_, **__: None
    mpv_player = MPVPlayer(empty_fn, empty_fn, empty_fn, empty_fn, {"Replay Gain": "Disabled"})

    song_path = Path(__file__).parent.joinpath("mock_data/test-song.mp3")
    mpv_player.play_media(str(song_path), timedelta(seconds=10), Song())

    # Test Mute and volume
    # ==================================================================================
    # Test normal volume change.
    assert mpv_player.get_volume() == 100
    mpv_player.set_volume(70)
    assert mpv_player.get_volume() == 70

    # Test mute
    assert not mpv_player.get_is_muted()
    mpv_player.set_muted(True)
    assert mpv_player.get_is_muted()

    # Test volume change when muted
    mpv_player.set_volume(50)
    assert mpv_player.get_volume() == 50
    # The volume of the actual player should still be muted.
    assert mpv_player.mpv.volume == 0

    # Unmute and the volume of the actual player should be what we set (50)
    mpv_player.set_muted(False)
    assert mpv_player.mpv.volume == 50

    # Test Play/Pause
    # ==================================================================================
    # Test Pause
    assert mpv_player.playing
    mpv_player.pause()
    assert not mpv_player.playing

    # Test play
    mpv_player.play()
    assert mpv_player.playing

    # # Test seek
    # for _ in range(10):
    #     sleep(0.1)
    #     if is_close(10, mpv_player.mpv.time_pos):
    #         break
    # else:
    #     raise Exception("Never was close")
    # mpv_player.seek(timedelta(seconds=20))

    # for _ in range(10):
    #     sleep(0.1)
    #     if is_close(20, mpv_player.mpv.time_pos):
    #         break
    # else:
    #     raise Exception("Never was close")

    # Pause so that it doesn't keep playing while testing
    mpv_player.pause()
    mpv_player.shutdown()


# Visualizer
# ======================================================================================
def _wait_for(condition, seconds: float = 10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if (value := condition()) is not None:
            return value
        time.sleep(0.02)
    return None


def _printed(position: float, decibels) -> str:
    """What the audio filter prints for one frame: every band's level."""
    return "".join(
        f"frame:7    pts:123    pts_time:{position}\n"
        f"band={band}\n"
        f"lavfi.astats.Overall.RMS_level={decibels(band)}\n"
        for band in range(BandLevels.BANDS)
    )


def test_band_levels_are_read_from_the_filter_and_picked_by_position():
    levels = BandLevels()
    audio_filter = levels.filter("s16", 44100, "stereo")
    assert f"/dev/fd/{levels._write_fd}" in audio_filter
    # What is heard keeps its format.
    assert audio_filter.endswith(
        "aformat=sample_fmts=s16:sample_rates=44100:channel_layouts=stereo]"
    )
    assert levels.filter("floatp", 96000, "5.1(side)") is not None
    assert levels.filter("some new format", 44100, "stereo") is None
    assert levels.filter("s16", 44100, "unknown3") is None
    assert levels.at(1.0) is None

    pipe = os.fdopen(os.dup(levels._write_fd), "w")
    pipe.write(_printed(1.0, lambda band: -10.0 if band == 0 else -100.0))
    pipe.write("something else\n")
    pipe.write(_printed(1.5, lambda band: "nan" if band == 0 else "-inf"))
    pipe.flush()
    assert _wait_for(lambda: len(levels._frames) == 2 or None)

    assert levels.at(0.5) is None  # nothing of this is heard yet
    first = levels.at(1.2)
    assert first[0] == 1.0 and set(first[1:]) == {0.0}
    assert levels.at(1.4) == first  # until the next frame is due
    assert set(levels.at(1.6)) == {0.0}

    # Measured far ahead of where the song is: left from before a seek, never due.
    pipe.write(_printed(60.0, lambda band: 0.0))
    pipe.flush()
    assert _wait_for(lambda: len(levels._frames) == 1 or None)
    assert set(levels.at(1.7)) == {0.0}
    assert not levels._frames
    pipe.write(_printed(2.0, lambda band: 0.0))
    pipe.close()
    assert _wait_for(lambda: len(levels._frames) == 1 or None)
    assert set(levels.at(2.1)) == {1.0}

    levels.clear()
    assert levels.at(2.1) is None


def test_band_levels_do_not_get_stuck():
    levels = BandLevels()
    with os.fdopen(os.dup(levels._write_fd), "w") as pipe:
        # Measured ahead in a song which is then left for another one (or sought back
        # in): what is still to come of the old position must not hold up the new one.
        pipe.write(_printed(2.0, lambda band: 0.0))
        pipe.write(_printed(2.1, lambda band: 0.0))
        pipe.write(_printed(0.1, lambda band: -100.0))
        pipe.write(_printed(0.2, lambda band: -100.0))
    assert _wait_for(lambda: len(levels._frames) == 2 or None)
    assert set(levels.at(0.15)) == {0.0}

    # Nothing new is due for a while (the song stalls or the next one loads): the last
    # levels are not what is heard any more.
    assert levels.at(0.15) is not None
    levels._last_at -= BandLevels._STALE_AFTER + 0.1
    assert levels.at(0.15) is None
    assert set(levels.at(0.25)) == {0.0}  # and on it goes


def test_band_levels_scale():
    levels = BandLevels()
    assert levels._level(0, -200.0) == 0.0
    assert levels._level(0, 0.0) == 1.0
    assert 0.4 < levels._level(0, -24.0) < 0.6
    # The high bands are quieter in music: they are full earlier.
    assert levels._level(BandLevels.BANDS - 1, -24.0) > levels._level(0, -24.0)


def test_visualizer_levels_of_a_playing_song():
    empty_fn = lambda *_, **__: None
    mpv_player = MPVPlayer(empty_fn, empty_fn, empty_fn, empty_fn, {"Replay Gain": "Disabled"})
    assert mpv_player.supports_visualizer
    assert mpv_player.get_visualizer_levels() is None

    song_path = Path(__file__).parent.joinpath("mock_data/test-song.mp3")
    mpv_player.play_media(str(song_path), timedelta(seconds=1), Song())
    mpv_player.set_visualizer_enabled(True)
    measured = _wait_for(mpv_player.get_visualizer_levels)
    assert [f["label"] for f in mpv_player.mpv.af] == [BandLevels.FILTER_LABEL]
    # The filter does not change the format of what is heard.
    decoded, heard = mpv_player.mpv.audio_params, mpv_player.mpv.audio_out_params
    for key in ("format", "samplerate", "channels"):
        assert heard[key] == decoded[key]
    assert measured is not None and len(measured) == BandLevels.BANDS
    assert all(0.0 <= level <= 1.0 for level in measured)

    # In detail: more bands.
    mpv_player.set_visualizer_enabled(True, detailed=True)
    detailed = _wait_for(
        lambda: (
            levels
            if (levels := mpv_player.get_visualizer_levels())
            and len(levels) == BandLevels.DETAILED_BANDS
            else None
        )
    )
    assert detailed is not None
    assert len(mpv_player.mpv.af) == 1

    mpv_player.pause()
    assert _wait_for(lambda: True if mpv_player.get_visualizer_levels() is None else None)

    mpv_player.set_visualizer_enabled(False)
    assert mpv_player.mpv.af == []
    assert mpv_player.get_visualizer_levels() is None
    mpv_player.mpv.terminate()
