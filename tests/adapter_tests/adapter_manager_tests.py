import hashlib
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import sleep
from types import SimpleNamespace
from typing import Any, Iterator, List, cast
from unittest import mock

import pytest

from sublime_music.adapters import (
    AdapterManager,
    CacheMissError,
    CachingAdapter,
    ConfigurationStore,
    DownloadProgress,
    Result,
    SearchResult,
    SongCacheStatus,
    SongQuery,
)
from sublime_music.adapters.filesystem import FilesystemAdapter
from sublime_music.adapters.manager import DownloadError, unique_path
from sublime_music.adapters.subsonic import SubsonicAdapter, api_objects as SubsonicAPI
from sublime_music.config import AppConfiguration, ProviderConfiguration


@pytest.fixture
def adapter_manager(tmp_path: Path):
    ConfigurationStore.MOCK = True
    subsonic_config_store = ConfigurationStore(
        server_address="https://subsonic.example.com",
        username="test",
        verify_cert=True,
        salt_auth=False,
    )
    subsonic_config_store.set_secret("password", "testpass")

    config = AppConfiguration(
        providers={
            "1": ProviderConfiguration(
                id="1",
                name="foo",
                ground_truth_adapter_type=SubsonicAdapter,
                ground_truth_adapter_config=subsonic_config_store,
                caching_adapter_type=FilesystemAdapter,
                caching_adapter_config=ConfigurationStore(),
            )
        },
        current_provider_id="1",
        cache_location=tmp_path,
    )
    AdapterManager.reset(config, lambda *a: None)
    yield
    AdapterManager.shutdown()


def test_result_immediate():
    result = Result(42)
    assert result.data_is_available
    assert result.result() == 42


def test_result_immediate_callback():
    callback_called = True

    def check_done_callback(f: Result):
        nonlocal callback_called
        assert f.result() == 42
        callback_called = True

    result = Result(42)
    result.add_done_callback(check_done_callback)
    assert callback_called


def test_result_future():
    def resolve_later() -> int:
        sleep(0.1)
        return 42

    result: Result[int] = Result(resolve_later)
    assert not result.data_is_available
    assert result.result() == 42
    assert result.data_is_available


def test_result_future_callback():
    def resolve_later() -> int:
        sleep(0.1)
        return 42

    check_done = False

    def check_done_callback(f: Result):
        nonlocal check_done
        assert result.data_is_available
        assert f.result() == 42
        check_done = True

    result: Result[int] = Result(resolve_later)
    result.add_done_callback(check_done_callback)

    # Should take much less than 1 seconds to complete. If the assertion fails, then the
    # check_done_callback failed.
    t = 0.0
    while not check_done:
        assert t < 1
        t += 0.1
        sleep(0.1)


def test_default_value():
    def resolve_fail() -> int:
        sleep(0.1)
        raise Exception()

    result = Result(resolve_fail, default_value=42)
    assert not result.data_is_available
    assert result.result() == 42
    assert result.data_is_available


def test_failed_result_without_default_value():
    def resolve_fail() -> int:
        sleep(0.1)
        raise Exception("boom")

    seen = []
    result: Result[int] = Result(resolve_fail)
    result.add_done_callback(lambda f: seen.append(str(f.exception())))

    with pytest.raises(Exception, match="boom"):
        result.result()
    assert seen == ["boom"]
    assert not result.data_is_available


def test_default_value_in_done_callback():
    def resolve_fail() -> int:
        sleep(0.1)
        raise Exception("boom")

    seen = []
    result = Result(resolve_fail, default_value=42)
    # The callback gets the Result, whose ``result()`` honours the default value.
    result.add_done_callback(lambda f: seen.append((f.result(), str(f.exception()))))

    t = 0.0
    while not seen:
        assert t < 1
        t += 0.1
        sleep(0.1)
    assert seen == [(42, "boom")]


def test_cancel():
    def resolve_later() -> int:
        sleep(0.1)
        return 42

    cancel_called = False

    def on_cancel():
        nonlocal cancel_called
        cancel_called = True

    result: Result[int] = Result(resolve_later, on_cancel=on_cancel)
    result.cancel()
    assert cancel_called
    assert not result.data_is_available
    with pytest.raises(Exception, match=""):
        result.result()


def test_get_song_details(adapter_manager: AdapterManager):
    # song = AdapterManager.get_song_details("1")
    # print(song)
    # assert 0
    # TODO (#180)
    pass


def test_cached_data_token(adapter_manager: AdapterManager):
    assert AdapterManager._instance and AdapterManager._instance.caching_adapter
    caching_adapter = AdapterManager._instance.caching_adapter
    token = AdapterManager.cached_data_token()
    assert token is not None
    assert AdapterManager.cached_data_token() == token

    caching_adapter.ingest_new_data(
        FilesystemAdapter.CachedDataKey.SONG,
        "1",
        SubsonicAPI.Song("1", "Song 1", album_id="a1", _album="foo"),
    )
    assert AdapterManager.cached_data_token() != token

    token = AdapterManager.cached_data_token()
    AdapterManager.current_download_ids.add("1")
    try:
        assert AdapterManager.cached_data_token() != token
    finally:
        AdapterManager.current_download_ids.discard("1")
    assert AdapterManager.cached_data_token() == token


def test_any_album_song_downloaded(adapter_manager: AdapterManager, tmp_path: Path):
    assert AdapterManager._instance and AdapterManager._instance.caching_adapter
    caching_adapter = AdapterManager._instance.caching_adapter
    KEYS = FilesystemAdapter.CachedDataKey
    caching_adapter.ingest_new_data(
        KEYS.SONG,
        "1",
        SubsonicAPI.Song("1", "Song 1", album_id="a1", _album="foo", path="foo/1.mp3"),
    )
    assert AdapterManager.any_album_song_downloaded(["a1"]) is False

    song_file = tmp_path / "song.mp3"
    song_file.write_bytes(b"song")
    caching_adapter.ingest_new_data(KEYS.SONG_FILE, "1", (None, song_file, None))
    assert AdapterManager.any_album_song_downloaded(["a1"]) is True
    assert AdapterManager.any_album_song_downloaded(["a2"]) is False


def test_search_result_sort():
    search_results1 = SearchResult(query="foo")
    search_results1.add_results(
        "artists",
        [
            # boo != foo so low match rate
            SubsonicAPI.ArtistAndArtistInfo(id=str(i), name=f"boo{i}")
            for i in range(30)
        ],
    )

    search_results2 = SearchResult(query="foo")
    search_results1.add_results(
        "artists",
        [
            # foo == foo, so high match rate
            SubsonicAPI.ArtistAndArtistInfo(id=str(i), name=f"foo{i}")
            for i in range(30)
        ],
    )

    # After unioning, the high match rate ones should be first, and only the top 20
    # should be included.
    search_results1.update(search_results2)
    assert [a.name for a in search_results1.artists] == [f"foo{i}" for i in range(20)]


def test_search_result_update():
    search_results1 = SearchResult(query="foo")
    search_results1.add_results(
        "artists",
        [
            SubsonicAPI.ArtistAndArtistInfo(id="1", name="foo"),
            SubsonicAPI.ArtistAndArtistInfo(id="2", name="another foo"),
        ],
    )

    search_results2 = SearchResult(query="foo")
    search_results2.add_results(
        "artists",
        [SubsonicAPI.ArtistAndArtistInfo(id="3", name="foo2")],
    )

    search_results1.update(search_results2)
    assert [a.name for a in search_results1.artists] == ["foo", "another foo", "foo2"]


def test_search_snapshots_rank_once_and_do_not_change(monkeypatch: pytest.MonkeyPatch):
    result = SearchResult("foo")
    result.add_results("artists", [SubsonicAPI.ArtistAndArtistInfo(id="1", name="foo")])
    snapshot = result.snapshot()
    result.add_results("artists", [SubsonicAPI.ArtistAndArtistInfo(id="2", name="foo two")])
    monkeypatch.setattr(snapshot, "_to_result", mock.Mock(side_effect=AssertionError))
    assert [a.id for a in snapshot.artists] == ["1"]
    assert [a.id for a in result.artists] == ["1", "2"]
    other = SearchResult("foo")
    other.add_results("artists", [SubsonicAPI.ArtistAndArtistInfo(id="3", name="foo three")])
    result.update(other)
    assert [a.id for a in result.artists] == ["1", "2", "3"]


@pytest.fixture
def search_executor(monkeypatch: pytest.MonkeyPatch):
    with ThreadPoolExecutor() as executor:
        monkeypatch.setattr(AdapterManager, "executor", executor)
        yield


def test_search_does_not_sleep_or_rank_on_ui_thread(
    search_executor: None, monkeypatch: pytest.MonkeyPatch
):
    main_thread = threading.get_ident()
    result = SearchResult("foo")
    result.add_results("artists", [SubsonicAPI.ArtistAndArtistInfo(id="1", name="foo")])
    adapter = SimpleNamespace(search=lambda query: result, is_networked=True)
    monkeypatch.setattr(
        AdapterManager,
        "_instance",
        SimpleNamespace(ground_truth_adapter=adapter, caching_adapter=None),
    )
    monkeypatch.setattr(AdapterManager, "_can_use_cache", lambda *args: False)
    monkeypatch.setattr(AdapterManager, "_ground_truth_can_do", lambda *args: True)
    monkeypatch.setattr(
        "sublime_music.adapters.manager.sleep",
        mock.Mock(side_effect=AssertionError("Search must not sleep in the worker")),
    )
    snapshots: List[SearchResult] = []

    def callback(snapshot: SearchResult):
        assert threading.get_ident() != main_thread
        assert all(
            name in snapshot.__dict__ for name in ("songs", "albums", "artists", "playlists")
        )
        snapshots.append(snapshot)

    assert AdapterManager.search("foo", callback).result() is False
    assert [a.id for a in snapshots[0].artists] == ["1"]


def test_server_search_failure_is_logged_without_ingesting_unbound_result(
    search_executor: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    adapter = SimpleNamespace(search=mock.Mock(side_effect=RuntimeError("test search failure")))
    cache = mock.Mock()
    monkeypatch.setattr(
        AdapterManager,
        "_instance",
        SimpleNamespace(ground_truth_adapter=adapter, caching_adapter=cache),
    )
    monkeypatch.setattr(AdapterManager, "_can_use_cache", lambda *args: False)
    monkeypatch.setattr(AdapterManager, "_ground_truth_can_do", lambda *args: True)
    assert AdapterManager.search("foo", mock.Mock()).result() is False
    assert "test search failure" in caplog.text
    cache.ingest_new_data.assert_not_called()


def test_search(adapter_manager: AdapterManager):
    # TODO (#180)
    return
    results = []

    # TODO (#180) ingest data

    def search_callback(result: SearchResult):
        results.append((result.artists, result.albums, result.songs, result.playlists))

    AdapterManager.search("ohea", search_callback=search_callback).result()

    # TODO (#180) test getting results from the server and updating using that
    while len(results) < 1:
        sleep(0.1)

    assert len(results) == 1


def _download_key(uri: str) -> str:
    return hashlib.sha1(uri.encode("utf8")).hexdigest()


def _download_result_waiting_on(uri: str, download_id: str) -> Result:
    """Starts a download while another thread is (pretending to be) downloading it."""
    with AdapterManager.download_set_lock:
        AdapterManager._in_progress_downloads.add(_download_key(uri))
    return AdapterManager._create_download_result(uri, download_id)


def _finish_other_download(uri: str, succeeded: bool):
    """Simulates the other thread finishing: writes the file on success, then releases."""
    sleep(0.5)
    if succeeded:
        assert AdapterManager._instance
        AdapterManager._instance.download_path.joinpath(_download_key(uri)).write_bytes(
            b"song data"
        )
    with AdapterManager.download_set_lock:
        AdapterManager._in_progress_downloads.discard(_download_key(uri))


def test_download_waits_for_other_thread(adapter_manager: AdapterManager):
    uri = "https://subsonic.example.com/rest/stream?id=1"
    result = _download_result_waiting_on(uri, "song-1")
    threading.Thread(target=_finish_other_download, args=(uri, True)).start()

    assert Path(result.result()).read_bytes() == b"song data"
    assert result.exception() is None


def test_download_fails_when_other_thread_failed(adapter_manager: AdapterManager):
    uri = "https://subsonic.example.com/rest/stream?id=2"
    result = _download_result_waiting_on(uri, "song-2")
    threading.Thread(target=_finish_other_download, args=(uri, False)).start()

    # The other download failed, so there is no file: this must be an error too, not a
    # path to a file that does not exist.
    with pytest.raises(Exception, match="failed to download in another thread"):
        result.result()
    assert result.exception() is not None


def test_song_library_sync_and_query(adapter_manager: AdapterManager):
    assert AdapterManager._instance
    assert AdapterManager.can_sync_song_library()
    assert AdapterManager.song_library_last_synced() is None
    with pytest.raises(CacheMissError):
        AdapterManager.get_song_library(SongQuery()).result()

    def search_response(*ids: str) -> str:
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

    server = cast(SubsonicAdapter, AdapterManager._instance.ground_truth_adapter)
    server._is_mock = True
    server._set_mock_data(iter([search_response("tr-1"), search_response("tr-1", "tr-2")]))

    AdapterManager.sync_song_library().result()
    assert AdapterManager.song_library_last_synced() is not None
    library = AdapterManager.get_song_library(
        SongQuery(sort_column="title", sort_descending=False)
    ).result()
    assert [(s.id, s.title, s.artist) for s in library] == [
        ("tr-1", "Song tr-1", "A"),
        ("tr-2", "Song tr-2", "A"),
    ]


def _ok_response() -> str:
    return json.dumps({"subsonic-response": {"status": "ok", "version": "1.15.0"}})


def test_set_song_starred_and_rating_update_the_cache(adapter_manager: AdapterManager):
    assert AdapterManager._instance and AdapterManager._instance.caching_adapter
    caching_adapter = AdapterManager._instance.caching_adapter
    caching_adapter.ingest_new_data(
        CachingAdapter.CachedDataKey.SONG, "tr-1", SubsonicAPI.Song("tr-1", title="One")
    )
    server = cast(SubsonicAdapter, AdapterManager._instance.ground_truth_adapter)
    server._is_mock = True
    server._set_mock_data(iter([_ok_response(), _ok_response(), _ok_response()]))

    AdapterManager.set_song_starred("tr-1", True).result()
    sleep(0.2)  # the cache update runs in the done callback
    assert AdapterManager.get_song_details("tr-1").result().starred is not None

    song = AdapterManager.get_song_details("tr-1").result()
    AdapterManager.set_song_rating(song, 4).result()
    sleep(0.2)  # the cache update runs in the done callback
    assert AdapterManager.get_song_details("tr-1").result().user_rating == 4

    AdapterManager.set_song_starred("tr-1", False).result()
    sleep(0.2)
    assert AdapterManager.get_song_details("tr-1").result().starred is None


def test_scrobble_bumps_the_cached_play_count(adapter_manager: AdapterManager):
    assert AdapterManager._instance and AdapterManager._instance.caching_adapter
    AdapterManager._instance.caching_adapter.ingest_new_data(
        CachingAdapter.CachedDataKey.SONG, "tr-1", SubsonicAPI.Song("tr-1", title="One")
    )
    server = cast(SubsonicAdapter, AdapterManager._instance.ground_truth_adapter)
    server._is_mock = True
    server._set_mock_data(_ok_response())

    song = AdapterManager.get_song_details("tr-1").result()
    AdapterManager.scrobble_song(song).result()
    sleep(0.2)
    assert AdapterManager.get_song_details("tr-1").result().play_count == 1


class _FakeResponse:
    """What ``requests.get`` returns, for downloads that never reach a server."""

    def __init__(
        self,
        status_code: int = 200,
        content_type: str = "image/jpeg",
        body: bytes = b"\xff\xd8\xff\xe0\x00\x10JFIF",
    ):
        self.status_code = status_code
        self.reason = "Reason"
        self.ok = status_code < 400
        self.headers = {"Content-Type": content_type, "Content-Length": str(len(body))}
        self._body = body

    def iter_content(self, block_size: int) -> Iterator[bytes]:
        for i in range(0, len(self._body), block_size):
            yield self._body[i : i + block_size]

    def json(self) -> Any:
        return json.loads(self._body)

    @property
    def text(self) -> str:
        return self._body.decode()


@pytest.mark.parametrize(
    "response, match, not_found",
    [
        (
            _FakeResponse(502, "text/html; charset=utf-8", b"<html>Bad Gateway</html>"),
            "HTTP 502",
            False,
        ),
        (_FakeResponse(404, "text/plain", b"no such file"), "HTTP 404", True),
        (_FakeResponse(200, "text/html", b"<html>please log in</html>"), "HTTP 200", False),
        (_FakeResponse(body=b""), "empty response", True),
        (
            _FakeResponse(content_type="application/octet-stream", body=b"not an image"),
            "not an image",
            False,
        ),
    ],
)
def test_download_rejects_what_is_not_the_file(
    adapter_manager: AdapterManager, response: _FakeResponse, match: str, not_found: bool
):
    assert AdapterManager._instance
    with mock.patch("sublime_music.adapters.manager.requests.get", return_value=response):
        result = AdapterManager._create_download_result(
            "https://subsonic.example.com/rest/getCoverArt?id=1", "1", expect_image=True
        )
        with pytest.raises(DownloadError, match=match) as excinfo:
            result.result()

    assert cast(DownloadError, excinfo.value).not_found is not_found
    # Nothing is left behind for the caching adapter (or a waiting thread) to pick up.
    assert list(AdapterManager._instance.download_path.iterdir()) == []


def test_download_accepts_an_image_without_a_content_type(adapter_manager: AdapterManager):
    response = _FakeResponse(content_type="application/octet-stream", body=b"\x89PNG\r\n\x1a\n...")
    with mock.patch("sublime_music.adapters.manager.requests.get", return_value=response):
        path = AdapterManager._create_download_result(
            "https://subsonic.example.com/rest/getCoverArt?id=2", "2", expect_image=True
        ).result()
    assert Path(path).read_bytes().startswith(b"\x89PNG")


def test_song_download_is_not_checked_for_an_image(adapter_manager: AdapterManager):
    response = _FakeResponse(content_type="audio/mpeg", body=b"ID3 not an image")
    with mock.patch("sublime_music.adapters.manager.requests.get", return_value=response):
        path = AdapterManager._create_download_result(
            "https://subsonic.example.com/rest/stream?id=3", "3"
        ).result()
    assert Path(path).read_bytes() == b"ID3 not an image"


def _song_response(**song: Any) -> str:
    return json.dumps({"subsonic-response": {"status": "ok", "version": "1.15.0", "song": song}})


def _cache_song(song_id: str, title: str, path: str, body: bytes, tmp_path: Path):
    """Puts a song's details and its file in the cache, as if it had been downloaded."""
    assert AdapterManager._instance and AdapterManager._instance.caching_adapter
    caching_adapter = AdapterManager._instance.caching_adapter
    caching_adapter.ingest_new_data(
        CachingAdapter.CachedDataKey.SONG,
        song_id,
        SubsonicAPI.Song(song_id, title=title, path=path, size=len(body)),
    )
    buffer_file = tmp_path.joinpath(f"{song_id}.buffer")
    buffer_file.write_bytes(body)
    caching_adapter.ingest_new_data(
        CachingAdapter.CachedDataKey.SONG_FILE, song_id, (path, str(buffer_file), len(body))
    )


def _record_download_progress() -> list:
    assert AdapterManager._instance
    progress: list = []
    AdapterManager._instance.on_song_download_progress = lambda song_id, p: progress.append(
        (song_id, p.type)
    )
    return progress


def test_unique_path_numbers_taken_names(tmp_path: Path):
    assert unique_path(tmp_path, "a.mp3") == tmp_path.joinpath("a.mp3")
    tmp_path.joinpath("a.mp3").touch()
    assert unique_path(tmp_path, "a.mp3") == tmp_path.joinpath("a (1).mp3")
    tmp_path.joinpath("a (1).mp3").touch()
    assert unique_path(tmp_path, "a.mp3") == tmp_path.joinpath("a (2).mp3")
    tmp_path.joinpath("noext").touch()
    assert unique_path(tmp_path, "noext") == tmp_path.joinpath("noext (1)")


def test_batch_export_songs_copies_cached_and_downloads_the_rest(
    adapter_manager: AdapterManager, tmp_path: Path
):
    assert AdapterManager._instance
    _cache_song("tr-1", "One", "A/B/01 One.mp3", b"one", tmp_path)
    server = cast(SubsonicAdapter, AdapterManager._instance.ground_truth_adapter)
    server._is_mock = True
    server._set_mock_data(_song_response(id="tr-2", title="Two", path="A/B/02 Two.mp3", size=3))
    progress = _record_download_progress()
    started: List[str] = []
    completed: List[str] = []

    destination = tmp_path.joinpath("exported")
    response = _FakeResponse(content_type="audio/mpeg", body=b"two")
    with mock.patch("sublime_music.adapters.manager.requests.get", return_value=response):
        export_result = AdapterManager.batch_export_songs(
            ["tr-1", "tr-2"], destination, started.append, completed.append
        ).result()

    assert export_result.failed == []
    assert sorted(export_result.saved) == [
        destination.joinpath("01 One.mp3"),
        destination.joinpath("02 Two.mp3"),
    ]
    assert destination.joinpath("01 One.mp3").read_bytes() == b"one"
    assert destination.joinpath("02 Two.mp3").read_bytes() == b"two"
    assert sorted(destination.iterdir()) == sorted(export_result.saved)  # no .part files

    # The cache is as it was: the cached song is still there, the downloaded one was not
    # added to it (and its download buffer was cleaned up).
    assert list(AdapterManager.get_cached_statuses(["tr-1", "tr-2"])) == [
        SongCacheStatus.CACHED,
        SongCacheStatus.NOT_CACHED,
    ]
    assert list(AdapterManager._instance.download_path.iterdir()) == []

    assert started == ["tr-2"]
    assert sorted(completed) == ["tr-1", "tr-2"]
    for song_id in ("tr-1", "tr-2"):
        assert (song_id, DownloadProgress.Type.QUEUED) in progress
        assert (song_id, DownloadProgress.Type.DONE) in progress
    assert not any(t == DownloadProgress.Type.ERROR for _, t in progress)


def test_batch_export_songs_offline_only_copies_cached_songs(
    adapter_manager: AdapterManager, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    assert AdapterManager._instance and AdapterManager._instance.caching_adapter
    _cache_song("tr-1", "One", "A/B/01 One.mp3", b"one", tmp_path)
    AdapterManager._instance.caching_adapter.ingest_new_data(
        CachingAdapter.CachedDataKey.SONG, "tr-2", SubsonicAPI.Song("tr-2", title="Two")
    )
    monkeypatch.setattr(AdapterManager, "_offline_mode", True)
    progress = _record_download_progress()

    destination = tmp_path.joinpath("exported")
    export_result = AdapterManager.batch_export_songs(["tr-1", "tr-2"], destination).result()

    assert export_result.saved == [destination.joinpath("01 One.mp3")]
    assert [(title, str(e)) for title, e in export_result.failed] == [
        ("Two", "the song is not downloaded, and offline mode is on")
    ]
    assert ("tr-2", DownloadProgress.Type.ERROR) in progress
    assert [p.name for p in destination.iterdir()] == ["01 One.mp3"]


def test_batch_export_songs_never_overwrites(adapter_manager: AdapterManager, tmp_path: Path):
    _cache_song("tr-1", "One", "A/B/01 One.mp3", b"one", tmp_path)
    destination = tmp_path.joinpath("exported")
    destination.mkdir()
    destination.joinpath("01 One.mp3").write_bytes(b"older")

    first = AdapterManager.batch_export_songs(["tr-1"], destination).result()
    second = AdapterManager.batch_export_songs(["tr-1"], destination).result()

    assert first.saved == [destination.joinpath("01 One (1).mp3")]
    assert second.saved == [destination.joinpath("01 One (2).mp3")]
    assert destination.joinpath("01 One.mp3").read_bytes() == b"older"
    assert destination.joinpath("01 One (2).mp3").read_bytes() == b"one"


def test_batch_export_songs_reports_a_failed_download(
    adapter_manager: AdapterManager, tmp_path: Path
):
    assert AdapterManager._instance
    server = cast(SubsonicAdapter, AdapterManager._instance.ground_truth_adapter)
    server._is_mock = True
    server._set_mock_data(_song_response(id="tr-2", title="Two", path="A/B/02 Two.mp3", size=3))
    progress = _record_download_progress()

    destination = tmp_path.joinpath("exported")
    response = _FakeResponse(502, "text/html; charset=utf-8", b"<html>Bad Gateway</html>")
    with mock.patch("sublime_music.adapters.manager.requests.get", return_value=response):
        export_result = AdapterManager.batch_export_songs(["tr-2"], destination).result()

    assert export_result.saved == []
    assert [(title, type(e)) for title, e in export_result.failed] == [("Two", DownloadError)]
    assert "HTTP 502" in str(export_result.failed[0][1])
    assert ("tr-2", DownloadProgress.Type.ERROR) in progress
    # Nothing half-done is left anywhere.
    assert list(destination.iterdir()) == []
    assert list(AdapterManager._instance.download_path.iterdir()) == []


def _subsonic_response(**content: Any) -> str:
    return json.dumps({"subsonic-response": {"status": "ok", "version": "1.15.0", **content}})


def test_reload_artist_library_asks_for_all_albums_instead_of_every_artist(
    adapter_manager: AdapterManager,
):
    assert AdapterManager._instance
    artists = [{"id": f"ar-{i}", "name": f"Artist {i}", "albumCount": i} for i in range(3)]
    albums = [
        {"id": f"al-{i}", "name": f"Album {i}", "artist": "Artist 2", "artistId": "ar-2"}
        for i in range(2)
    ] + [{"id": "al-x", "name": "Album X", "artist": "Artist 1", "artistId": "ar-1"}]
    responses = [
        _subsonic_response(
            artists={"ignoredArticles": "", "index": [{"name": "A", "artist": artists}]}
        ),
        _subsonic_response(albumList2={"album": albums}),
        _subsonic_response(albumList2={}),
    ]
    server = cast(SubsonicAdapter, AdapterManager._instance.ground_truth_adapter)
    server._is_mock = True
    # Three requests, however many artists there are. (A fourth would raise.)
    server._set_mock_data(iter(responses))

    AdapterManager.reload_artist_library().result()

    assert [a.id for a in AdapterManager.get_artists().result()] == ["ar-0", "ar-1", "ar-2"]
    # Each artist is complete in the cache: nothing is asked of the server.
    for artist_id, album_ids in (("ar-0", []), ("ar-1", ["al-x"]), ("ar-2", ["al-0", "al-1"])):
        artist = AdapterManager.get_artist(artist_id).result()
        assert sorted(a.id for a in artist.albums or []) == album_ids
        assert artist.album_count == len(album_ids)


def test_song_lyrics_are_asked_for_once_and_not_at_all_offline(
    adapter_manager: AdapterManager, monkeypatch: pytest.MonkeyPatch
):
    assert AdapterManager._instance
    server = AdapterManager._instance.ground_truth_adapter
    requests: List[str] = []

    def get_song_lyrics(song: Any) -> Any:
        requests.append(song.id)
        return None if song.id == "none" else f"lyrics of {song.id}"

    monkeypatch.setattr(server, "get_song_lyrics", get_song_lyrics)
    song, other, none = (SimpleNamespace(id=id_) for id_ in ("tr-1", "tr-2", "none"))

    assert AdapterManager.can_get_song_lyrics()
    assert AdapterManager.get_song_lyrics(song).result() == "lyrics of tr-1"
    assert AdapterManager.get_song_lyrics(song).result() == "lyrics of tr-1"
    # Also that a song has none is remembered.
    assert AdapterManager.get_song_lyrics(none).result() is None
    assert AdapterManager.get_song_lyrics(none).result() is None
    assert requests == ["tr-1", "none"]

    AdapterManager.on_offline_mode_change(True)
    try:
        assert AdapterManager.get_song_lyrics(song).result() == "lyrics of tr-1"
        with pytest.raises(CacheMissError):
            AdapterManager.get_song_lyrics(other).result()
        assert requests == ["tr-1", "none"]
    finally:
        AdapterManager.on_offline_mode_change(False)
