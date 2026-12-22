import hashlib
import json
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import sleep
from types import SimpleNamespace
from typing import Any, Dict, Generator, List, Tuple

from unittest.mock import Mock

import pytest
from dateutil.tz import tzutc

from sublime_music.adapters import ConfigurationStore
from sublime_music.adapters.subsonic import SubsonicAdapter, api_objects as SubsonicAPI

MOCK_DATA_FILES = Path(__file__).parent.joinpath("mock_data")


@pytest.fixture
def adapter(tmp_path: Path):
    ConfigurationStore.MOCK = True
    config = ConfigurationStore(
        server_address="https://subsonic.example.com",
        username="test",
        verify_cert=True,
        salt_auth=False,
    )
    config.set_secret("password", "testpass")

    adapter = SubsonicAdapter(config, tmp_path)
    adapter._is_mock = True
    # The availability flag is shared between adapter instances; start from "unknown".
    adapter._server_available.value = False  # type: ignore
    adapter._last_ping_timestamp.value = 0.0  # type: ignore

    yield adapter
    adapter.shutdown()


@pytest.fixture
def salt_auth_adapter(tmp_path: Path):
    ConfigurationStore.MOCK = True
    config = ConfigurationStore(
        server_address="https://subsonic.example.com",
        username="test",
        verify_cert=True,
        salt_auth=True,
    )
    config.set_secret("password", "testpass")

    adapter = SubsonicAdapter(config, tmp_path)
    adapter._is_mock = True

    yield adapter
    adapter.shutdown()


def mock_data_files(request_name: str, mode: str = "r") -> Generator[Tuple[Path, Any], None, None]:
    """
    Yields all of the files, and each of the elements of in the file (separated by a
    line of ='s), for all files in the mock_data directory that start with
    ``request_name``. This only works for text such as JSON.
    """
    sep_re = re.compile(r"=+\n")

    num_files = 0
    for file in MOCK_DATA_FILES.iterdir():
        if file.name.split("-")[0] == request_name:
            with open(file, mode) as f:
                parts: List[str] = []
                aggregate: List[str] = []
                for line in f:
                    if sep_re.match(line):
                        parts.append("\n".join(aggregate))
                        aggregate = []
                        continue
                    aggregate.append(line)

                parts.append("\n".join(aggregate))
                print(file)  # noqa: T201
                num_files += 1
                yield file, iter(parts)

    # Make sure that is at least one test file
    assert num_files > 0


def mock_json(**obj: Any) -> str:
    return json.dumps({"subsonic-response": {"status": "ok", "version": "1.15.0", **obj}})


def camel_to_snake(name: str) -> str:
    name = re.sub("(.)([A-Z][a-z]+)", r"\1_\2", name)
    return re.sub("([a-z0-9])([A-Z])", r"\1_\2", name).lower()


def test_plain_auth_logic(adapter: SubsonicAdapter):
    expected = {
        "u": "test",
        "p": "testpass",
        "c": "Sublime Music",
        "f": "json",
        "v": "1.8.0",
    }
    assert sorted(expected.items()) == sorted(adapter._get_params().items())


def test_salt_auth_logic(salt_auth_adapter: SubsonicAdapter):
    expected = {"u": "test", "c": "Sublime Music", "f": "json", "v": "1.8.0"}

    params = salt_auth_adapter._get_params()
    assert "p" not in params
    assert "s" in params
    salt = params["s"]
    assert "t" in params
    assert params["t"] == hashlib.md5(f"testpass{salt}".encode()).hexdigest()
    assert all(key in params and params[key] == expected[key] for key in expected)


def test_migrate_configuration_populate_salt_auth():
    config = ConfigurationStore(
        server_address="https://subsonic.example.com",
        username="test",
        verify_cert=True,
    )
    SubsonicAdapter.migrate_configuration(config)
    assert "salt_auth" in config
    assert config["salt_auth"]


def test_migrate_configuration_salt_auth_present():
    config = ConfigurationStore(
        server_address="https://subsonic.example.com",
        username="test",
        verify_cert=True,
        salt_auth=False,
    )
    SubsonicAdapter.migrate_configuration(config)
    assert "salt_auth" in config
    assert not config["salt_auth"]


def test_make_url(adapter: SubsonicAdapter):
    assert adapter._make_url("foo") == "https://subsonic.example.com/rest/foo.view"


def test_ping_status(adapter: SubsonicAdapter):
    # Mock a connection error
    adapter._set_mock_data(Exception())
    assert not adapter.ping_status

    # Simulate some sort of ping error
    for filename, data in mock_data_files("ping_failed"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)
        assert not adapter.ping_status

    # Simulate valid ping
    adapter._set_mock_data(mock_json())
    # typing doesn't support multiprocessing.Value very well
    adapter._last_ping_timestamp.value = 0.0  # type: ignore
    adapter._set_ping_status()
    assert adapter.ping_status


def _run_ping_loop(adapter: SubsonicAdapter, monkeypatch, answers_after: int, n: int = 5):
    """Runs the background ping loop right here; the server answers the nth ping."""
    from sublime_music.adapters.subsonic import adapter as adapter_module

    waits: List[float] = []
    pings: List[int] = []

    def ping(url: str, timeout: int = 2, **kwargs: Any):
        pings.append(timeout)
        if len(pings) < answers_after:
            adapter._server_available.value = False  # type: ignore
            adapter._last_ping_timestamp.value = datetime.now().timestamp()  # type: ignore
            raise Exception("no answer")
        adapter._server_available.value = True  # type: ignore

    monkeypatch.setattr(adapter_module, "exit_when_parent_dies", lambda: None)
    monkeypatch.setattr(adapter_module.signal, "signal", lambda *_: None)
    monkeypatch.setattr(adapter_module, "sleep", waits.append)
    monkeypatch.setattr(adapter, "_get_json", ping)
    adapter._check_ping_thread(n)
    return pings, waits


def test_pings_go_on_until_the_server_answers(adapter: SubsonicAdapter, monkeypatch):
    # The request which failed just now must not make the retries be skipped as "pinged
    # a moment ago", and the pings don't give up after the first few.
    adapter._last_ping_timestamp.value = datetime.now().timestamp()  # type: ignore
    pings, waits = _run_ping_loop(adapter, monkeypatch, answers_after=9)
    assert len(pings) == 9
    assert adapter.ping_status
    # The waits double, then stay at the retry interval.
    assert waits == [1, 2, 4, 8, 16, 30, 30, 30]
    assert max(pings) == 12  # the timeouts stop growing too


def test_one_ping_is_enough_for_a_server_which_answers(adapter: SubsonicAdapter, monkeypatch):
    adapter._server_available.value = True  # type: ignore  # from before, maybe stale
    pings, waits = _run_ping_loop(adapter, monkeypatch, answers_after=1)
    assert len(pings) == 1 and waits == []


def test_offline_mode_stops_the_pings_and_leaving_it_asks_the_server(
    adapter: SubsonicAdapter, monkeypatch
):
    started: List[int] = []
    monkeypatch.setattr(adapter, "_exponential_backoff", started.append)
    process = adapter._ping_process = Mock()

    adapter.on_offline_mode_change(False)  # was not offline: nothing to do
    assert started == [] and adapter._ping_process is process

    adapter.on_offline_mode_change(True)
    process.terminate.assert_called_once()
    assert adapter._ping_process is None and started == []

    adapter.on_offline_mode_change(False)
    assert started == [5]


def test_get_playlists(adapter: SubsonicAdapter):
    expected = [
        SubsonicAPI.Playlist(
            id="2",
            name="Test",
            song_count=132,
            duration=timedelta(seconds=33072),
            created=datetime(2020, 3, 27, 5, 38, 45, 0, tzinfo=tzutc()),
            changed=datetime(2020, 4, 9, 16, 3, 26, 0, tzinfo=tzutc()),
            comment="Foo",
            owner="foo",
            public=True,
            cover_art="pl-2",
        ),
        SubsonicAPI.Playlist(
            id="3",
            name="Bar",
            song_count=23,
            duration=timedelta(seconds=847),
            created=datetime(2020, 3, 27, 5, 39, 4, 0, tzinfo=tzutc()),
            changed=datetime(2020, 3, 27, 5, 45, 23, 0, tzinfo=tzutc()),
            comment="",
            owner="foo",
            public=False,
            cover_art="pl-3",
        ),
    ]

    for filename, data in mock_data_files("get_playlists"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)
        assert adapter.get_playlists() == sorted(expected, key=lambda e: e.name)

    # When playlists is null, expect an empty list.
    adapter._set_mock_data(mock_json())
    assert adapter.get_playlists() == []


def test_get_playlist_details(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_playlist_details"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        playlist_details = adapter.get_playlist_details("2")

        # Make sure that the song count is correct even if it's not provided.
        # Old versions of Subsonic don't have these properties.
        assert len(playlist_details.songs) == 2
        assert playlist_details.duration == timedelta(seconds=470)

        # Make sure that at least the first song got decoded properly.
        assert playlist_details.songs[0] == SubsonicAPI.Song(
            id="202",
            parent_id="318",
            title="What a Beautiful Name",
            _album="What a Beautiful Name - Single",
            album_id="48",
            _artist="Hillsong Worship",
            artist_id="38",
            track=1,
            year=2016,
            _genre="Christian & Gospel",
            cover_art="318",
            size=8381640,
            duration=timedelta(seconds=238),
            path="/".join(
                (
                    "Hillsong Worship",
                    "What a Beautiful Name - Single",
                    "01 What a Beautiful Name.m4a",
                )
            ),
            disc_number=1,
            bit_rate=256,
            suffix="m4a",
            created=datetime(2020, 3, 27, 5, 17, 7, tzinfo=tzutc()),
            play_count=20,
        )


def test_create_playlist(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("create_playlist"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        adapter.create_playlist(
            name="Foo",
            songs=[
                SubsonicAPI.Song(
                    id="202",
                    parent_id="318",
                    title="What a Beautiful Name",
                    _album="What a Beautiful Name - Single",
                    album_id="48",
                    _artist="Hillsong Worship",
                    artist_id="38",
                    track=1,
                    year=2016,
                    _genre="Christian & Gospel",
                    cover_art="318",
                    duration=timedelta(seconds=238),
                    path="/".join(
                        (
                            "Hillsong Worship",
                            "What a Beautiful Name - Single",
                            "01 What a Beautiful Name.m4a",
                        )
                    ),
                    disc_number=1,
                )
            ],
        )


def test_update_playlist(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("update_playlist"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        result_playlist = adapter.update_playlist(
            "1", name="Foo", comment="Bar", public=True, song_ids=["202"]
        )

        assert result_playlist.comment == "Bar"
        assert result_playlist.public is False


def test_get_song_details(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_song_details"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        song = adapter.get_song_details("1")
        assert (song.id, song.title, song.year, song.cover_art, song.duration) == (
            "1",
            "Sweet Caroline",
            2017,
            "544",
            timedelta(seconds=203),
        )
        assert song.path and song.path.endswith("Sweet Caroline.mp3")
        assert song.parent_id == "544"
        assert song.artist
        assert (song.artist.id, song.artist.name) == ("60", "Neil Diamond")
        assert song.album
        assert (song.album.id, song.album.name) == ("88", "50th Anniversary Collection")
        assert song.genre and song.genre.name == "Pop"


def test_get_song_details_missing_data(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_song_details_no_albumid"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        song = adapter.get_song_details("1")
        assert (song.id, song.title, song.year, song.cover_art, song.duration) == (
            "1",
            "Sweet Caroline",
            2017,
            "544",
            timedelta(seconds=203),
        )
        assert song.path and song.path.endswith("Sweet Caroline.mp3")
        assert song.parent_id == "544"
        assert song.artist
        assert (song.artist.id, song.artist.name) == ("60", "Neil Diamond")
        assert song.album
        assert (song.album.id, song.album.name) == (None, "50th Anniversary Collection")
        assert song.genre and song.genre.name == "Pop"

    for filename, data in mock_data_files("get_song_details_no_artistid"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        song = adapter.get_song_details("1")
        assert (song.id, song.title, song.year, song.cover_art, song.duration) == (
            "1",
            "Sweet Caroline",
            2017,
            "544",
            timedelta(seconds=203),
        )
        assert song.path and song.path.endswith("Sweet Caroline.mp3")
        assert song.parent_id == "544"
        assert song.artist
        assert (song.artist.id, song.artist.name) == (None, "Neil Diamond")
        assert song.album
        assert (song.album.id, song.album.name) == ("88", "50th Anniversary Collection")
        assert song.genre and song.genre.name == "Pop"


def test_get_genres(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_genres"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        genres = adapter.get_genres()

        assert len(genres) == 2
        assert [g.name for g in genres] == ["Country", "Pop"]


def test_get_artists(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_artists"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        artists = adapter.get_artists()
        assert len(artists) == 7
        assert {a.name for a in artists} == {
            "Adele",
            "Austin  French",
            "The Afters",
            "The Band Perry",
            "Basshunter",
            "Zac Brown Band",
            "Zach Williams",
        }


def test_get_ignored_articles(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_artists"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        ignored_articles = adapter.get_ignored_articles()
        assert ignored_articles == {"The", "El", "La", "Los", "Las", "Le", "Les"}


def test_get_ignored_articles_from_cached_get_artists(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_artists"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        adapter.get_artists()
        ignored_articles = adapter.get_ignored_articles()
        assert ignored_articles == {"The", "El", "La", "Los", "Las", "Le", "Les"}


def test_get_artist(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_artist"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        artist = adapter.get_artist("3")
        assert artist.album_count == 1
        assert artist.albums and len(artist.albums) == 1
        assert ("3", "Kane Brown") == (artist.albums[0].id, artist.albums[0].name)
        assert artist.artist_image_url == "ar-3"
        assert artist.name == "Kane Brown"
        # The info is a request of its own (the next response in the file), which
        # getting the artist doesn't wait for.
        assert artist.biography is None
        assert not artist.similar_artists

        info = adapter.get_artist_info("3")
        assert info.id == "3"
        assert info.biography and len(info.biography) > 0
        assert info.artist_image_url is None  # no picture: the artist's cover stays
        assert info.similar_artists
        assert len(info.similar_artists) == 20
        assert (first_similar := info.similar_artists[0])
        assert first_similar
        assert first_similar.name == "Luke Combs"
        assert first_similar.artist_image_url == "ar-158"


def test_get_artist_with_good_image_url(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_artist_good_image_url"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        artist = adapter.get_artist("3")
        assert artist.album_count == 1
        assert artist.albums and len(artist.albums) == 1
        assert artist.name == "Kane Brown"
        assert ("3", "Kane Brown") == (artist.albums[0].id, artist.albums[0].name)
        info = adapter.get_artist_info("3")
        assert info.biography and len(info.biography) > 0
        assert (
            info.artist_image_url
            == "http://entertainermag.com/wp-content/uploads/2017/04/Kane-Brown-Web-Optimized.jpg"  # noqa: E501
        )


def test_get_play_queue(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_play_queue"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        play_queue = adapter.get_play_queue()
        assert play_queue
        assert play_queue.current_index and play_queue.current_index == 1
        assert play_queue.position == timedelta(milliseconds=98914)
        assert play_queue.username == "sumner"
        assert play_queue.changed == datetime(2020, 5, 12, 5, 16, 32, 114000, tzinfo=timezone.utc)
        assert play_queue.songs and len(play_queue.songs) == 5

        song = play_queue.songs[0]
        assert song.album and song.album.name == "Despacito"
        assert song.artist and song.artist.name == "Peter Bence"
        assert song.genre and song.genre.name == "Classical"


def test_get_album(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_album"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        album = adapter.get_album("243")
        assert (
            album.id,
            album.name,
            album.cover_art,
            album.song_count,
            album.year,
            album.duration,
        ) == (
            "243",
            "What You See Is What You Get",
            "al-243",
            17,
            2019,
            timedelta(seconds=3576),
        )
        assert album.artist
        assert (album.artist.id, album.artist.name) == ("158", "Luke Combs")
        assert album.genre and album.genre.name == "Country"
        assert album.songs
        assert len(album.songs) == 17
        assert [s.title for s in album.songs] == [
            "Beer Never Broke My Heart",
            "Refrigerator Door",
            "Even Though I'm Leaving",
            "Lovin' On You",
            "Moon Over Mexico",
            "1, 2 Many",
            "Blue Collar Boys",
            "New Every Day",
            "Reasons",
            "Every Little Bit Helps",
            "Dear Today",
            "What You See Is What You Get",
            "Does To Me",
            "Angels Workin' Overtime",
            "All Over Again",
            "Nothing Like You",
            "Better Together",
        ]


def test_get_music_directory(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("get_music_directory"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        directory = adapter.get_directory("3")
        assert directory.id == "60"
        assert directory.name == "Luke Bryan"
        assert directory.parent_id == "root"
        assert directory.children and len(directory.children) == 1
        child = directory.children[0]
        assert isinstance(child, SubsonicAPI.Directory)
        assert child.id == "542"
        assert child.name == "Crash My Party"
        assert child.parent_id == "60"

    for filename, data in mock_data_files("get_indexes"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        directory = adapter.get_directory("root")
        assert directory.id == "root"
        assert directory.parent_id is None
        assert len(directory.children) == 7
        child = directory.children[0]
        assert isinstance(child, SubsonicAPI.Directory)
        assert child.id == "73"
        assert child.name == "The Afters"
        assert child.parent_id == "root"


def test_search(adapter: SubsonicAdapter):
    for filename, data in mock_data_files("search3"):
        logging.info(filename)
        logging.debug(data)
        adapter._set_mock_data(data)

        search_results = adapter.search("3")
        assert len(search_results._songs) == 7
        assert len(search_results._artists) == 2
        assert len(search_results._albums) == 4


def test_directory_parent_sentinel_means_root():
    # gonic reports "-1" as the parent of its library root; a missing parent means "root".
    assert SubsonicAPI.Directory.from_dict({"id": "al-1", "parent": "-1"}).parent_id == "root"
    assert SubsonicAPI.Directory.from_dict({"id": "al-2"}).parent_id == "root"
    assert SubsonicAPI.Directory.from_dict({"id": "al-3", "parent": "al-2"}).parent_id == "al-2"
    assert SubsonicAPI.Directory.from_dict({"id": "root"}).parent_id is None


# Song library
# ======================================================================================
def _search_response(*ids: str) -> str:
    songs = [{"id": i, "title": f"Song {i}", "artist": "A", "artistId": "ar-1"} for i in ids]
    return json.dumps(
        {
            "subsonic-response": {
                "status": "ok",
                "version": "1.15.0",
                "searchResult3": {"song": songs},
            }
        }
    )


def test_get_all_songs_lists_the_whole_library(adapter: SubsonicAdapter):
    adapter._set_mock_data(
        iter(
            [
                _search_response("tr-1"),  # the probe
                _search_response("tr-1", "tr-2"),
                _search_response("tr-3", "tr-4"),
                _search_response("tr-5"),  # short page: the end
            ]
        )
    )
    progress = []
    songs = adapter.get_all_songs(lambda done, total: progress.append((done, total)), page_size=2)
    assert [s.id for s in songs] == ["tr-1", "tr-2", "tr-3", "tr-4", "tr-5"]
    assert progress == [(2, None), (4, None), (5, None)]


def test_get_all_songs_in_parallel_keeps_the_order_and_stops_after_the_end(
    adapter: SubsonicAdapter, monkeypatch: pytest.MonkeyPatch
):
    library = [f"tr-{i}" for i in range(11)]
    requested = []
    lock = threading.Lock()

    def search_songs(query: str, count: int, offset: int) -> List[SimpleNamespace]:
        with lock:
            requested.append((count, offset))
        # Later pages answer first, as they may with requests in parallel.
        sleep(0.02 * max(0, 3 - offset // 2))
        return [SimpleNamespace(id=id_) for id_ in library[offset : offset + count]]

    monkeypatch.setattr(adapter, "_search_songs", search_songs)
    progress = []
    songs = adapter.get_all_songs(
        lambda done, total: progress.append(done), page_size=2, parallel_requests=4
    )

    assert [s.id for s in songs] == library
    assert progress[-1] == 11 and progress == sorted(progress)
    # The probe, then two rounds of four pages: the second round finds the end.
    assert sorted(requested) == [(1, 0)] + [(2, offset) for offset in range(0, 16, 2)]


def test_get_all_songs_falls_back_to_walking_albums(adapter: SubsonicAdapter):
    error = json.dumps(
        {
            "subsonic-response": {
                "status": "failed",
                "version": "1.15.0",
                "error": {"code": 10, "message": "no"},
            }
        }
    )
    album_list = json.dumps(
        {
            "subsonic-response": {
                "status": "ok",
                "version": "1.15.0",
                "albumList2": {
                    "album": [{"id": "al-1", "name": "One"}, {"id": "al-2", "name": "Two"}]
                },
            }
        }
    )
    empty_album_list = json.dumps(
        {"subsonic-response": {"status": "ok", "version": "1.15.0", "albumList2": {}}}
    )

    def album(album_id: str, *song_ids: str) -> str:
        songs = [
            {"id": i, "title": f"Song {i}", "album": "x", "albumId": album_id} for i in song_ids
        ]
        return json.dumps(
            {
                "subsonic-response": {
                    "status": "ok",
                    "version": "1.15.0",
                    "album": {"id": album_id, "name": "x", "song": songs},
                }
            }
        )

    adapter._set_mock_data(
        iter(
            [
                error,  # the probe fails: this server cannot list everything
                album_list,
                empty_album_list,
                album("al-1", "tr-1", "tr-2"),
                album("al-2", "tr-3"),
            ]
        )
    )
    progress = []
    songs = adapter.get_all_songs(lambda done, total: progress.append((done, total)))
    assert [s.id for s in songs] == ["tr-1", "tr-2", "tr-3"]
    assert progress == [(1, 2), (2, 2)]


def test_song_fast_from_dict_matches_the_decoder():
    children: List[Dict[str, Any]] = [
        {
            "id": 202,
            "title": "What a Beautiful Name",
            "parent": "318",
            "album": "Single",
            "albumId": "48",
            "artist": "Hillsong Worship",
            "artistId": "38",
            "track": 1,
            "discNumber": 0,
            "year": 2016,
            "genre": "Christian & Gospel",
            "genres": [{"name": "Christian & Gospel"}, {"name": "Worship"}],
            "displayAlbumArtist": "Hillsong",
            "albumArtists": [{"id": "38", "name": "Hillsong Worship"}],
            "coverArt": "318",
            "size": 8381640,
            "duration": 238,
            "bitRate": 256,
            "suffix": "m4a",
            "path": "a/b.m4a",
            "created": "2020-03-27T05:17:07.000Z",
            "starred": "2026-09-22T21:19:53.354670347Z",
            "played": "2024-01-02T03:04:05+01:00",
            "playCount": 20,
            "userRating": 4,
        },
        {"id": "tr-1", "title": "Bare"},
        {"id": "tr-2", "name": "Named like a directory entry", "albumArtists": [{"name": "AA"}]},
    ]
    for child in children:
        assert SubsonicAPI.Song.fast_from_dict(child) == SubsonicAPI.Song.from_dict(child)


def test_set_song_starred_uses_star_and_unstar(adapter: SubsonicAdapter):
    calls = []

    def record(url: str, **params: Any) -> None:
        calls.append((url.rsplit("/", 1)[-1], params))

    adapter._get_json = record  # type: ignore
    adapter.set_song_starred("tr-1", True)
    adapter.set_song_starred("tr-1", False)
    assert calls == [("star.view", {"id": "tr-1"}), ("unstar.view", {"id": "tr-1"})]


def test_get_album_sorts_songs_by_disc_and_track(adapter: SubsonicAdapter):
    # As some servers list a multi-disc album: grouped oddly, disc 2 first.
    songs = [
        {"id": "d2t1", "title": "x", "discNumber": 2, "track": 1},
        {"id": "d1t2", "title": "x", "discNumber": 1, "track": 2},
        {"id": "untagged", "title": "x"},
        {"id": "d2t2", "title": "x", "discNumber": 2, "track": 2},
        {"id": "d1t1", "title": "x", "discNumber": 1, "track": 1},
    ]
    adapter._set_mock_data(mock_json(album={"id": "al", "name": "Big", "song": songs}))
    album = adapter.get_album("al")
    assert [s.id for s in album.songs] == ["untagged", "d1t1", "d1t2", "d2t1", "d2t2"]


def test_set_album_starred_uses_album_id(adapter: SubsonicAdapter):
    calls = []

    def record(url: str, **params: Any) -> None:
        calls.append((url.rsplit("/", 1)[-1], params))

    adapter._get_json = record  # type: ignore
    adapter.set_album_starred("al-1", True)
    adapter.set_album_starred("al-1", False)
    assert calls == [("star.view", {"albumId": "al-1"}), ("unstar.view", {"albumId": "al-1"})]


def _response(**content: Any) -> str:
    return json.dumps({"subsonic-response": {"status": "ok", "version": "1.15.0", **content}})


def _lyrics_song() -> SimpleNamespace:
    return SimpleNamespace(id="tr-1", title="Title", artist=SimpleNamespace(name="Artist"))


def test_song_lyrics_prefer_the_synced_version_of_an_opensubsonic_server(adapter: SubsonicAdapter):
    plain = {"synced": False, "line": [{"value": "plain"}]}
    synced = {
        "synced": True,
        "offset": 500,
        "line": [{"start": 1500, "value": " one "}, {"start": 4000, "value": ""}],
    }
    adapter._set_mock_data(
        iter(
            [
                _response(openSubsonicExtensions=[{"name": "songLyrics", "versions": [1]}]),
                _response(lyricsList={"structuredLyrics": [plain, synced]}),
                # The extensions are only asked for once.
                _response(lyricsList={"structuredLyrics": [plain]}),
            ]
        )
    )
    lyrics = adapter.get_song_lyrics(_lyrics_song())
    assert lyrics and lyrics.synced
    # A positive offset makes the lines appear sooner.
    assert [(line.text, line.start) for line in lyrics.lines] == [
        ("one", timedelta(seconds=1)),
        ("", timedelta(seconds=3.5)),
    ]

    lyrics = adapter.get_song_lyrics(_lyrics_song())
    assert lyrics and not lyrics.synced
    assert [(line.text, line.start) for line in lyrics.lines] == [("plain", None)]


def test_song_lyrics_fall_back_when_the_server_fails_for_the_song(adapter: SubsonicAdapter):
    error = json.dumps(
        {
            "subsonic-response": {
                "status": "failed",
                "version": "1.15.0",
                "error": {"code": 70, "message": "couldn't find a track with that id"},
            }
        }
    )
    adapter._set_mock_data(
        iter(
            [
                _response(openSubsonicExtensions=[{"name": "songLyrics", "versions": [1]}]),
                error,
                _response(lyrics={"value": "by title"}),
            ]
        )
    )
    lyrics = adapter.get_song_lyrics(_lyrics_song())
    assert lyrics and [line.text for line in lyrics.lines] == ["by title"]

    # Some servers also answer the lookup by title with an error when it finds nothing.
    adapter._set_mock_data(iter([error, error]))
    assert adapter.get_song_lyrics(_lyrics_song()) is None


def test_song_lyrics_fall_back_to_the_lookup_by_artist_and_title(adapter: SubsonicAdapter):
    error = json.dumps(
        {"subsonic-response": {"status": "failed", "error": {"code": 0, "message": "no"}}}
    )
    adapter._set_mock_data(
        iter(
            [
                error,  # not an OpenSubsonic server
                _response(lyrics={"artist": "Artist", "title": "Title", "value": "one\ntwo\n"}),
                _response(lyrics={}),
            ]
        )
    )
    lyrics = adapter.get_song_lyrics(_lyrics_song())
    assert lyrics and not lyrics.synced
    assert [line.text for line in lyrics.lines] == ["one", "two"]
    assert adapter.get_song_lyrics(_lyrics_song()) is None
