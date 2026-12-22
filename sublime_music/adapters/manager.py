import hashlib
import itertools
import logging
import os
import random
import re
import shutil
import tempfile
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from functools import partial
from pathlib import Path
from time import sleep
from typing import (
    Any,
    Callable,
    Dict,
    Generic,
    Hashable,
    Iterable,
    List,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypeVar,
    Union,
    cast,
)

import requests

from sublime_music.config import ProviderConfiguration

from ..util import resolve_path
from .adapter_base import (
    Adapter,
    AlbumSearchQuery,
    CacheMissError,
    CachingAdapter,
    LibrarySong,
    SongCacheStatus,
    SongQuery,
)
from .api_objects import (
    Album,
    Artist,
    Directory,
    Genre,
    Lyrics,
    Playlist,
    PlayQueue,
    SearchResult,
    Song,
)
from .filesystem import FilesystemAdapter
from .subsonic import SubsonicAdapter

REQUEST_DELAY: Optional[Tuple[float, float]] = None
if delay_str := os.environ.get("REQUEST_DELAY"):
    if "," in delay_str:
        high, low = map(float, delay_str.split(","))
        REQUEST_DELAY = (high, low)
    else:
        REQUEST_DELAY = (float(delay_str), float(delay_str))

NETWORK_ALWAYS_ERROR: bool = False
if os.environ.get("NETWORK_ALWAYS_ERROR"):
    NETWORK_ALWAYS_ERROR = True

DOWNLOAD_BLOCK_DELAY: Optional[float] = None
if delay_str := os.environ.get("DOWNLOAD_BLOCK_DELAY"):
    DOWNLOAD_BLOCK_DELAY = float(delay_str)

T = TypeVar("T")


# Request timeout in seconds
DOWNLOAD_WAIT_TIMEOUT = 600


class DownloadError(Exception):
    """
    A download request was answered with an error document instead of the file.

    :param not_found: whether the server said that the resource does not exist (as
        opposed to a transient failure), in which case asking again is pointless.
    """

    def __init__(self, message: str, not_found: bool = False):  # noqa: B042 (never pickled)
        super().__init__(message)
        self.not_found = not_found


def _describe_error_document(document: Any) -> Tuple[str, bool]:
    """
    Describes a JSON document which a server returned instead of a file.

    >>> _describe_error_document(
    ...     {"subsonic-response": {"error": {"code": 70, "message": "no cover found"}}}
    ... )
    ('server error 70: no cover found', True)
    >>> _describe_error_document({"unexpected": "document"})
    ("unexpected JSON response: {'unexpected': 'document'}", False)
    """
    try:
        error = document["subsonic-response"]["error"]
        code = error.get("code")
    except (KeyError, TypeError, AttributeError):
        return f"unexpected JSON response: {str(document)[:200]}", False
    # Subsonic error code 70 means "the requested data was not found".
    return f"server error {code}: {error.get('message')}", code == 70


def _has_image_magic(head: bytes) -> bool:
    r"""
    Whether the first bytes of a file identify a common image format.

    >>> _has_image_magic(b"\xff\xd8\xff\xe0\x00\x10JFIF")
    True
    >>> _has_image_magic(b"\x89PNG\r\n\x1a\n")
    True
    >>> _has_image_magic(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    True
    >>> _has_image_magic(b"<html><body>Bad Gateway</body></html>")
    False
    >>> _has_image_magic(b"")
    False
    """
    return (
        head.startswith(b"\xff\xd8\xff")
        or head.startswith(b"\x89PNG\r\n\x1a\n")
        or head.startswith((b"GIF87a", b"GIF89a"))
        or (head.startswith(b"RIFF") and head[8:12] == b"WEBP")
        or head.startswith(b"BM")
    )


def _looks_like_image(filename: Path) -> bool:
    with open(filename, "rb") as f:
        return _has_image_magic(f.read(12))


class Result(Generic[T]):
    """
    A result from a :class:`AdapterManager` function. This is effectively a wrapper
    around a :class:`concurrent.futures.Future`, but it resolves immediately if the data
    already exists.
    """

    _data: Optional[T] = None
    _future: Optional[Future] = None
    _default_value: Optional[T] = None
    _on_cancel: Optional[Callable[[], None]] = None
    _cancelled = False

    def __init__(
        self,
        data_resolver: Union[T, Callable[[], T]],
        *args,
        is_download: bool = False,
        default_value: T | None = None,
        on_cancel: Callable[[], None] | None = None,
    ):
        """
        Creates a :class:`Result` object.

        :param data_resolver: the actual data, or a function that will return the actual
            data. If the latter, the function will be executed by the thread pool.
        :param is_download: whether or not this result requires a file download. If it
            does, then it uses a separate executor.
        """
        if callable(data_resolver):
            if is_download:
                self._future = AdapterManager.download_executor.submit(data_resolver, *args)
            else:
                self._future = AdapterManager.executor.submit(data_resolver, *args)
            self._future.add_done_callback(self._on_future_complete)
        else:
            self._data = data_resolver

        self._default_value = default_value
        self._on_cancel = on_cancel

    def _on_future_complete(self, future: Future):
        try:
            self._data = future.result()
        except Exception:
            # The exception stays on the future: ``result()`` raises it and
            # ``exception()`` returns it. Re-raising it here would only make the executor
            # log a traceback for every failed request.
            if self._default_value:
                self._data = self._default_value

    def result(self) -> T:
        """
        Retrieve the actual data. If the data exists already, then return it, otherwise,
        blocking-wait on the future's result.
        """
        try:
            if self._data is not None:
                return self._data
            if self._future is not None:
                return self._future.result()

            raise Exception("AdapterManager.Result had neither _data nor _future member!")
        except Exception as e:
            if self._default_value:
                return self._default_value
            else:
                raise e

    def exception(self) -> Optional[BaseException]:
        """The exception raised while resolving the data, if any."""
        if self._future is None or not self._future.done() or self._future.cancelled():
            return None
        return self._future.exception()

    def add_done_callback(self, fn: Callable, *args):
        """
        Attaches the callable ``fn`` to the future. ``fn`` is always called with this
        :class:`Result` (never with the underlying future), so it can use :meth:`result`,
        which honours the default value, and :meth:`exception`.
        """
        if self._future is not None:
            self._future.add_done_callback(lambda _: fn(self, *args))
        else:
            # Run the function immediately if it's not a future.
            fn(self, *args)

    def cancel(self) -> bool:
        """Cancel the future, or do nothing if the data already exists."""
        if self._on_cancel:
            self._on_cancel()
        if self._future is not None:
            return self._future.cancel()
        self._cancelled = True
        return True

    def cancelled(self) -> bool:
        return self._cancelled

    @property
    def data_is_available(self) -> bool:
        """
        Whether or not the data is available at the current moment. This can be used to
        determine whether or not the UI needs to put the callback into a
        :class:`GLib.idle_add` call.
        """
        return self._data is not None


def export_filename(song: Song) -> str:
    r"""
    The name to save ``song``'s file under outside the cache ("Download to..."): the
    file name the server has it under, or else one built from its metadata.

    >>> from types import SimpleNamespace
    >>> defaults = dict(id="1", path=None, title="", track=None, suffix=None)
    >>> def song(**fields):
    ...     return SimpleNamespace(**{**defaults, **fields})
    >>> export_filename(song(path="ABBA/Arrival/05 Dancing Queen.mp3", title="Dancing Queen"))
    '05 Dancing Queen.mp3'
    >>> export_filename(song(path="ABBA\\Arrival\\05 Dancing Queen.mp3"))
    '05 Dancing Queen.mp3'
    >>> export_filename(song(title="Thunderstruck", track=4, suffix="flac"))
    '04 - Thunderstruck.flac'
    >>> export_filename(song(title="AC/DC Live"))
    'AC_DC Live'
    >>> export_filename(song(path="songs/.."))
    '1'
    """
    name = re.split(r"[\\/]", song.path)[-1] if song.path else ""
    if not name:
        name = song.title or ""
        if song.track:
            name = f"{song.track:02} - {name}"
        if song.suffix:
            name = f"{name}.{song.suffix}"
    name = re.sub(r"[\\/\0]", "_", name).strip()
    return song.id if name in ("", ".", "..") else name


def unique_path(directory: Path, filename: str) -> Path:
    """
    ``filename`` inside ``directory``, numbered like a browser numbers its downloads
    ("x (1).mp3", "x (2).mp3"...) when a file of that name is already there.
    """
    path = directory.joinpath(filename)
    stem, suffix = Path(filename).stem, Path(filename).suffix
    n = 0
    while path.exists():
        n += 1
        path = directory.joinpath(f"{stem} ({n}){suffix}")
    return path


def _place_file(source: Path, destination: Path, move: bool):
    """
    Puts ``source`` at ``destination`` (moving or copying it) by way of a ``.part`` file,
    so that a failure half way never leaves behind what looks like a complete song.
    """
    partial = destination.with_name(destination.name + ".part")
    try:
        if move:
            shutil.move(str(source), str(partial))
        else:
            shutil.copyfile(str(source), str(partial))
        os.replace(partial, destination)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


@dataclass
class SongExportResult:
    """What became of a "Download to..." batch: see :meth:`AdapterManager.batch_export_songs`."""

    saved: List[Path] = field(default_factory=list)
    # (song title, why) for each song that could not be saved.
    failed: List[Tuple[str, Exception]] = field(default_factory=list)


@dataclass
class DownloadProgress:
    class Type(Enum):
        QUEUED = 0
        PROGRESS = 1
        DONE = 2
        CANCELLED = 3
        ERROR = 4

    type: Type
    total_bytes: Optional[int] = None
    current_bytes: Optional[int] = None
    exception: Optional[Exception] = None

    @property
    def progress_fraction(self) -> Optional[float]:
        if self.current_bytes is None or self.total_bytes is None:
            return None
        return self.current_bytes / self.total_bytes


@dataclass
class _ArtistWithAlbums(Artist):
    """An artist of the index together with their albums from the list of all albums."""

    id: Optional[str]
    name: str
    album_count: Optional[int]
    artist_image_url: Optional[str]
    starred: Optional[datetime]
    albums: Optional[Sequence[Album]]


class AdapterManager:
    available_adapters: Set[Any] = {FilesystemAdapter, SubsonicAdapter}
    current_download_ids: Set[str] = set()
    # Downloads in progress, keyed by their temporary file name (a hash of the URI).
    _in_progress_downloads: Set[str] = set()
    download_set_lock = threading.Lock()
    executor: ThreadPoolExecutor = ThreadPoolExecutor()
    download_executor: ThreadPoolExecutor = ThreadPoolExecutor()
    is_shutting_down: bool = False
    _offline_mode: bool = False

    _song_download_jobs: Dict[str, Result[str]] = {}
    _cancelled_song_ids: Set[str] = set()
    # Cover art IDs which the server said it has no image for (until the next reset).
    _missing_cover_art_ids: Set[str] = set()

    @dataclass
    class _AdapterManagerInternal:
        ground_truth_adapter: Adapter
        on_song_download_progress: Callable[[str, DownloadProgress], None]
        caching_adapter: Optional[CachingAdapter] = None
        concurrent_download_limit: int = 5

        def __post_init__(self):
            self._download_dir = tempfile.TemporaryDirectory()
            self.download_path = Path(self._download_dir.name)
            self.download_limiter_semaphore = threading.Semaphore(self.concurrent_download_limit)

        def song_download_progress(self, file_id: str, progress: DownloadProgress):
            self.on_song_download_progress(file_id, progress)

        def shutdown(self):
            self.ground_truth_adapter.shutdown()
            if self.caching_adapter:
                self.caching_adapter.shutdown()
            self._download_dir.cleanup()

    _instance: Optional[_AdapterManagerInternal] = None

    def __init__(self):
        """
        This should not ever be called. You should only ever use the static methods on
        this class.
        """
        raise Exception(
            "Do not instantiate the AdapterManager. Only use the static methods on the class."  # noqa: 512
        )

    @staticmethod
    def initial_sync() -> Result[None]:
        assert AdapterManager._instance
        return Result(AdapterManager._instance.ground_truth_adapter.initial_sync)

    @staticmethod
    def ground_truth_adapter_is_networked() -> bool:
        assert AdapterManager._instance
        return AdapterManager._instance.ground_truth_adapter.is_networked

    @staticmethod
    def get_ping_status() -> bool:
        assert AdapterManager._instance
        return AdapterManager._instance.ground_truth_adapter.ping_status

    @staticmethod
    def shutdown():
        logging.info("AdapterManager shutdown start")
        AdapterManager.is_shutting_down = True
        for _, job in AdapterManager._song_download_jobs.items():
            job.cancel()

        AdapterManager.executor.shutdown()
        AdapterManager.download_executor.shutdown()
        if AdapterManager._instance:
            AdapterManager._instance.shutdown()

        logging.info("AdapterManager shutdown complete")

    @staticmethod
    def reset(
        config: Any,
        on_song_download_progress: Callable[[str, DownloadProgress], None],
    ):
        from sublime_music.config import AppConfiguration

        assert isinstance(config, AppConfiguration)

        # First, shutdown the current one...
        if AdapterManager._instance:
            AdapterManager._instance.shutdown()

        if AdapterManager.is_shutting_down:
            # ``shutdown()`` stopped the executors; a reset manager needs working ones.
            AdapterManager.executor = ThreadPoolExecutor()
            AdapterManager.download_executor = ThreadPoolExecutor()
            AdapterManager.is_shutting_down = False

        AdapterManager._missing_cover_art_ids = set()
        AdapterManager._lyrics = {}

        AdapterManager._offline_mode = config.offline_mode

        assert config.provider is not None
        assert isinstance(config.provider, ProviderConfiguration)
        assert config.cache_location

        source_data_dir = config.cache_location.joinpath(config.provider.id)
        source_data_dir.joinpath("g").mkdir(parents=True, exist_ok=True)
        source_data_dir.joinpath("c").mkdir(parents=True, exist_ok=True)

        ground_truth_adapter = config.provider.ground_truth_adapter_type(
            config.provider.ground_truth_adapter_config, source_data_dir.joinpath("g")
        )

        caching_adapter = None
        if (
            caching_adapter_type := config.provider.caching_adapter_type
        ) and config.provider.ground_truth_adapter_type.can_be_cached:
            caching_adapter = caching_adapter_type(
                config.provider.caching_adapter_config,
                source_data_dir.joinpath("c"),
                is_cache=True,
            )

        AdapterManager._instance = AdapterManager._AdapterManagerInternal(
            ground_truth_adapter,
            on_song_download_progress,
            caching_adapter=caching_adapter,
            concurrent_download_limit=config.concurrent_download_limit,
        )

    @staticmethod
    def on_offline_mode_change(offline_mode: bool):
        AdapterManager._offline_mode = offline_mode
        if (instance := AdapterManager._instance) and (
            (ground_truth_adapter := instance.ground_truth_adapter).is_networked
        ):
            ground_truth_adapter.on_offline_mode_change(offline_mode)

    # Data Helper Methods
    # ==================================================================================
    TAdapter = TypeVar("TAdapter", bound=Adapter)

    @staticmethod
    def _adapter_can_do(adapter: TAdapter, action_name: str) -> bool:
        return adapter is not None and getattr(adapter, f"can_{action_name}", False)

    @staticmethod
    def _ground_truth_can_do(action_name: str) -> bool:
        if not AdapterManager._instance:
            return False
        return AdapterManager._adapter_can_do(
            AdapterManager._instance.ground_truth_adapter, action_name
        )

    @staticmethod
    def _can_use_cache(force: bool, action_name: str) -> bool:
        if force:
            return False
        return (
            AdapterManager._instance is not None
            and AdapterManager._instance.caching_adapter is not None
            and AdapterManager._adapter_can_do(
                AdapterManager._instance.caching_adapter, action_name
            )
        )

    @staticmethod
    def _create_ground_truth_result(
        function_name: str,
        *params: Any,
        before_download: Callable[[], None] | None = None,
        partial_data: Any = None,
        **kwargs,
    ) -> Result:
        """
        Creates a Result using the given ``function_name`` on the ground truth adapter.
        """

        def future_fn() -> Any:
            assert AdapterManager._instance
            if (
                AdapterManager._offline_mode
                and AdapterManager._instance.ground_truth_adapter.is_networked
            ):
                raise CacheMissError(partial_data=partial_data)

            if before_download:
                before_download()
            fn = getattr(AdapterManager._instance.ground_truth_adapter, function_name)
            try:
                return fn(*params, **kwargs)
            except Exception as e:
                raise CacheMissError(partial_data=partial_data) from e

        return Result(future_fn)

    @staticmethod
    def _create_download_result(
        uri: str,
        id: str,
        before_download: Callable[[], None] | None = None,
        expected_size: int | None = None,
        expect_image: bool = False,
        **result_args,
    ) -> Result[str]:
        """
        Create a function to download the given URI to a temporary file, and return the
        filename. The returned function will spin-loop if the resource is already being
        downloaded to prevent multiple requests for the same download.

        :param expect_image: fail the download unless the server sent an image, so that
            whatever else it sent (an error page, an empty body) never gets cached as
            cover art.
        """
        download_cancelled = False

        def download_fn() -> str:
            assert AdapterManager._instance
            download_tmp_filename = AdapterManager._instance.download_path.joinpath(
                hashlib.sha1(bytes(uri, "utf8")).hexdigest()
            )

            # Downloads are deduplicated by URI rather than by ``id``: an ID is only unique
            # within its kind of resource, and on some servers a song and its cover art
            # share one. ``current_download_ids`` only reports which songs are downloading.
            download_key = download_tmp_filename.name
            resource_downloading = False
            with AdapterManager.download_set_lock:
                if download_key in AdapterManager._in_progress_downloads:
                    resource_downloading = True
                AdapterManager._in_progress_downloads.add(download_key)
                AdapterManager.current_download_ids.add(id)

            if before_download:
                before_download()

            expected_size_exists = expected_size is not None
            if expected_size_exists:
                AdapterManager._instance.song_download_progress(
                    id,
                    DownloadProgress(
                        DownloadProgress.Type.PROGRESS,
                        total_bytes=expected_size,
                        current_bytes=0,
                    ),
                )

            if resource_downloading:
                logging.info(f"{uri} already being downloaded.")

                # The resource is already being downloaded. Busy loop until it has
                # completed. Then, just return the path to the resource. The other
                # download always releases the ID when it finishes (see the ``finally``
                # below) and deletes its file if it failed, so the file only exists if
                # the download succeeded.
                t = 0.0
                while (
                    download_key in AdapterManager._in_progress_downloads
                    and t < DOWNLOAD_WAIT_TIMEOUT
                ):
                    sleep(0.2)
                    t += 0.2

                if download_key in AdapterManager._in_progress_downloads:
                    raise Exception(f"Timed out waiting for {uri} to be downloaded.")
                if not download_tmp_filename.exists():
                    raise Exception(f"{uri} failed to download in another thread.")
            else:
                logging.info(f"{uri} not found. Downloading...")
                try:
                    if REQUEST_DELAY is not None:
                        delay = random.uniform(*REQUEST_DELAY)
                        logging.info(f"REQUEST_DELAY enabled. Pausing for {delay} seconds")
                        sleep(delay)

                    if NETWORK_ALWAYS_ERROR:
                        raise Exception("NETWORK_ALWAYS_ERROR enabled")

                    # Wait 10 seconds to connect to the server and start downloading.
                    # Then, for each of the blocks, give 5 seconds to download (which
                    # should be more than enough for 1 KiB).
                    request = requests.get(uri, stream=True, timeout=(10, 5))
                    content_type = request.headers.get("Content-Type", "")
                    if "json" in content_type:
                        try:
                            document = request.json()
                        except ValueError:
                            document = request.text
                        raise DownloadError(*_describe_error_document(document))
                    if not request.ok or "text/html" in content_type:
                        # An error page (from the server, or from a proxy in front of
                        # it) is not the file. Caching it would show a broken image, or
                        # break playback, until the cache entry is refreshed.
                        raise DownloadError(
                            f"HTTP {request.status_code} {request.reason} "
                            f"({content_type or 'no content type'})",
                            request.status_code == 404,
                        )

                    total_size = int(request.headers.get("Content-Length", 0))
                    if expected_size_exists:
                        if total_size != expected_size:
                            raise Exception(
                                f"Download content size ({total_size})is not the "
                                f"expected size ({expected_size})."
                            )

                    block_size = 1024  # 1 KiB
                    total_consumed = 0

                    with open(download_tmp_filename, "wb+") as f:
                        for i, data in enumerate(request.iter_content(block_size)):
                            total_consumed += len(data)
                            f.write(data)

                            if download_cancelled:
                                AdapterManager._instance.song_download_progress(
                                    id,
                                    DownloadProgress(DownloadProgress.Type.CANCELLED),
                                )
                                raise Exception("Download Cancelled")

                            if i % 100 == 0:
                                # Only delay (if configured) and update the progress UI
                                # every 100 KiB.
                                if DOWNLOAD_BLOCK_DELAY is not None:
                                    sleep(DOWNLOAD_BLOCK_DELAY)

                                if expected_size_exists:
                                    AdapterManager._instance.song_download_progress(
                                        id,
                                        DownloadProgress(
                                            DownloadProgress.Type.PROGRESS,
                                            total_bytes=total_size,
                                            current_bytes=total_consumed,
                                        ),
                                    )

                    if total_consumed == 0:
                        # An empty response is not a file either; the server just has
                        # nothing for this id.
                        raise DownloadError("empty response from the server", True)
                    if expect_image and not (
                        content_type.startswith("image/")
                        or _looks_like_image(download_tmp_filename)
                    ):
                        raise DownloadError(
                            f"not an image ({content_type or 'no content type'})", False
                        )

                    # Everything succeeded.
                    if expected_size_exists:
                        AdapterManager._instance.song_download_progress(
                            id,
                            DownloadProgress(DownloadProgress.Type.DONE),
                        )
                except Exception as e:
                    # Don't leave a partial file behind: other threads waiting on this
                    # download use the file's existence to tell whether it succeeded.
                    download_tmp_filename.unlink(missing_ok=True)
                    if expected_size_exists and not download_cancelled:
                        # Something failed. Post an error.
                        AdapterManager._instance.song_download_progress(
                            id,
                            DownloadProgress(DownloadProgress.Type.ERROR, exception=e),
                        )
                    # Re-raise the exception so that we can actually handle it.
                    raise
                finally:
                    # Always release the download, even if there's an error.
                    with AdapterManager.download_set_lock:
                        AdapterManager._in_progress_downloads.discard(download_key)
                        AdapterManager.current_download_ids.discard(id)

            logging.info(f"{uri} downloaded. Returning.")
            return str(download_tmp_filename)

        def on_download_cancel():
            nonlocal download_cancelled
            download_cancelled = True

        return Result(download_fn, is_download=True, on_cancel=on_download_cancel, **result_args)

    @staticmethod
    def _create_caching_done_callback(
        cache_key: CachingAdapter.CachedDataKey, param: Optional[str]
    ) -> Callable[[Result], None]:
        """
        Create a function to let the caching_adapter ingest new data.

        :param cache_key: the cache key to ingest.
        :param params: the parameters to uniquely identify the cached item.
        """

        def future_finished(f: Result):
            assert AdapterManager._instance
            assert AdapterManager._instance.caching_adapter
            if (exception := f.exception()) is not None:
                logging.info(f"Not caching {cache_key} for {param!r}: {exception}")
                return
            AdapterManager._instance.caching_adapter.ingest_new_data(cache_key, param, f.result())

        return future_finished

    @staticmethod
    def get_supported_artist_query_types() -> Set[AlbumSearchQuery.Type]:
        assert AdapterManager._instance
        return AdapterManager._instance.ground_truth_adapter.supported_artist_query_types

    R = TypeVar("R")

    @staticmethod
    def _get_from_cache_or_ground_truth(
        function_name: str,
        param: Optional[Union[str, AlbumSearchQuery]],
        cache_key: CachingAdapter.CachedDataKey | None = None,
        before_download: Callable[[], None] | None = None,
        use_ground_truth_adapter: bool = False,
        allow_download: bool = True,
        on_result_finished: Callable[[Result], None] | None = None,
        **kwargs: Any,
    ) -> Result:
        """
        Get data from one of the adapters.

        :param function_name: The function to call on the adapter.
        :param param: The parameter to pass to the adapter function (also used for the
            cache parameter to uniquely identify the request).
        :param cache_key: The cache key to use to invalidate caches and ingest caches.
        :param before_download: Function to call before doing a network request.
        :param allow_download: Whether or not to allow a network request to retrieve the
            data.
        :param on_result_finished: A function to run after the result received from the
            ground truth adapter. (Has no effect if the result is from the caching
            adapter.)
        :param kwargs: The keyword arguments to pass to the adapter function.
        """
        assert AdapterManager._instance
        logging.info(f"START: {function_name}")
        partial_data = None
        if AdapterManager._can_use_cache(use_ground_truth_adapter, function_name):
            assert (caching_adapter := AdapterManager._instance.caching_adapter)
            try:
                logging.info(f"END: {function_name}: serving from cache")
                if param is None:
                    return Result(getattr(caching_adapter, function_name)(**kwargs))
                return Result(getattr(caching_adapter, function_name)(param, **kwargs))
            except CacheMissError as e:
                partial_data = e.partial_data
                logging.info(f"Cache Miss on {function_name}.")
            except Exception:
                logging.exception(f"Error on {function_name} retrieving from cache.")

        param_str = param.strhash() if isinstance(param, AlbumSearchQuery) else param
        if cache_key and AdapterManager._instance.caching_adapter and use_ground_truth_adapter:
            AdapterManager._instance.caching_adapter.invalidate_data(cache_key, param_str)

        if (
            not allow_download and AdapterManager._instance.ground_truth_adapter.is_networked
        ) or not AdapterManager._ground_truth_can_do(function_name):
            logging.info(f"END: NO DOWNLOAD: {function_name}")

            def cache_miss_result():
                raise CacheMissError(partial_data=partial_data)

            return Result(cache_miss_result)

        result = AdapterManager._create_ground_truth_result(
            function_name,
            *((param,) if param is not None else ()),
            before_download=before_download,
            partial_data=partial_data,
            **kwargs,
        )

        if AdapterManager._instance.caching_adapter:
            if cache_key:
                result.add_done_callback(
                    AdapterManager._create_caching_done_callback(cache_key, param_str)
                )

            if on_result_finished:
                result.add_done_callback(on_result_finished)

        logging.info(f"END: {function_name}")
        logging.debug(result)
        return result

    # Usage and Availability Properties
    # ==================================================================================
    @staticmethod
    def can_get_playlists() -> bool:
        return AdapterManager._ground_truth_can_do("get_playlists")

    @staticmethod
    def can_get_playlist_details() -> bool:
        return AdapterManager._ground_truth_can_do("get_playlist_details")

    @staticmethod
    def can_create_playlist() -> bool:
        return AdapterManager._ground_truth_can_do("create_playlist")

    @staticmethod
    def can_update_playlist() -> bool:
        return AdapterManager._ground_truth_can_do("update_playlist")

    @staticmethod
    def can_delete_playlist() -> bool:
        return AdapterManager._ground_truth_can_do("delete_playlist")

    @staticmethod
    def can_get_song_file_uri() -> bool:
        return AdapterManager._ground_truth_can_do("get_song_file_uri")

    @staticmethod
    def can_get_song_stream_uri() -> bool:
        return AdapterManager._ground_truth_can_do("get_song_stream_uri")

    @staticmethod
    def can_get_song_rating() -> bool:
        return AdapterManager._ground_truth_can_do("get_song_rating")

    @staticmethod
    def can_set_song_rating() -> bool:
        return AdapterManager._ground_truth_can_do("set_song_rating")

    @staticmethod
    def can_batch_download_songs() -> bool:
        # We can only download from the ground truth adapter.
        return AdapterManager._ground_truth_can_do("get_song_file_uri")

    @staticmethod
    def can_get_genres() -> bool:
        return AdapterManager._ground_truth_can_do("get_genres")

    @staticmethod
    def can_scrobble_song() -> bool:
        return AdapterManager._ground_truth_can_do("scrobble_song")

    @staticmethod
    def can_get_artists() -> bool:
        return AdapterManager._ground_truth_can_do("get_artists")

    @staticmethod
    def can_get_artist() -> bool:
        return AdapterManager._ground_truth_can_do("get_artist")

    @staticmethod
    def can_get_directory() -> bool:
        return AdapterManager._ground_truth_can_do("get_directory")

    @staticmethod
    def can_get_play_queue() -> bool:
        return AdapterManager._ground_truth_can_do("get_play_queue")

    @staticmethod
    def can_save_play_queue() -> bool:
        return AdapterManager._ground_truth_can_do("save_play_queue")

    @staticmethod
    def can_search() -> bool:
        return AdapterManager._ground_truth_can_do("search")

    # Data Retrieval Methods
    # ==================================================================================
    @staticmethod
    def get_playlists(
        before_download: Callable[[], None] = lambda: None,
        force: bool = False,  # TODO (#202): rename to use_ground_truth_adapter?
        allow_download: bool = True,
    ) -> Result[Sequence[Playlist]]:
        return AdapterManager._get_from_cache_or_ground_truth(
            "get_playlists",
            None,
            cache_key=CachingAdapter.CachedDataKey.PLAYLISTS,
            before_download=before_download,
            use_ground_truth_adapter=force,
            allow_download=allow_download,
        )

    @staticmethod
    def get_playlist_details(
        playlist_id: str,
        before_download: Callable[[], None] = lambda: None,
        force: bool = False,  # TODO (#202): rename to use_ground_truth_adapter?
        allow_download: bool = True,
    ) -> Result[Playlist]:
        return AdapterManager._get_from_cache_or_ground_truth(
            "get_playlist_details",
            playlist_id,
            cache_key=CachingAdapter.CachedDataKey.PLAYLIST_DETAILS,
            before_download=before_download,
            use_ground_truth_adapter=force,
            allow_download=allow_download,
        )

    @staticmethod
    def create_playlist(
        name: str, songs: Sequence[Song] | None = None
    ) -> Result[Optional[Playlist]]:
        def on_result_finished(f: Result[Optional[Playlist]]):
            assert AdapterManager._instance
            assert AdapterManager._instance.caching_adapter
            if playlist := f.result():
                AdapterManager._instance.caching_adapter.ingest_new_data(
                    CachingAdapter.CachedDataKey.PLAYLIST_DETAILS,
                    playlist.id,
                    playlist,
                )
            else:
                AdapterManager._instance.caching_adapter.invalidate_data(
                    CachingAdapter.CachedDataKey.PLAYLISTS, None
                )

        return AdapterManager._get_from_cache_or_ground_truth(
            "create_playlist",
            name,
            songs=songs,
            on_result_finished=on_result_finished,
            use_ground_truth_adapter=True,
        )

    @staticmethod
    def update_playlist(
        playlist_id: str,
        name: str | None = None,
        comment: str | None = None,
        public: bool = False,
        song_ids: Sequence[str] | None = None,
        append_song_ids: Sequence[str] | None = None,
        before_download: Callable[[], None] = lambda: None,
    ) -> Result[Playlist]:
        return AdapterManager._get_from_cache_or_ground_truth(
            "update_playlist",
            playlist_id,
            name=name,
            comment=comment,
            public=public,
            song_ids=song_ids,
            append_song_ids=append_song_ids,
            before_download=before_download,
            use_ground_truth_adapter=True,
            cache_key=CachingAdapter.CachedDataKey.PLAYLIST_DETAILS,
        )

    @staticmethod
    def delete_playlist(playlist_id: str):
        assert AdapterManager._instance
        ground_truth_adapter = AdapterManager._instance.ground_truth_adapter
        if AdapterManager._offline_mode and ground_truth_adapter.is_networked:
            raise AssertionError("You should never call delete_playlist in offline mode")

        # TODO (#190): make non-blocking?
        ground_truth_adapter.delete_playlist(playlist_id)

        if AdapterManager._instance.caching_adapter:
            AdapterManager._instance.caching_adapter.delete_data(
                CachingAdapter.CachedDataKey.PLAYLIST_DETAILS, playlist_id
            )

    @staticmethod
    def set_song_rating(song: Song, rating: int | None) -> Result[None]:
        assert AdapterManager._instance
        result = AdapterManager._create_ground_truth_result("set_song_rating", song.id, rating)
        if AdapterManager._instance and AdapterManager._instance.caching_adapter:

            def on_done(future: Result):
                """
                Update cache when things went well

                The API call doesn't return the updated object
                """
                if future.cancelled() or future.exception() is not None:
                    return
                # To make mypy happy
                assert AdapterManager._instance
                assert AdapterManager._instance.caching_adapter

                song.user_rating = rating
                AdapterManager._instance.caching_adapter.ingest_new_data(
                    CachingAdapter.CachedDataKey.SONG_RATING, song.id, rating
                )

            result.add_done_callback(on_done)
        return result

    @staticmethod
    def _get_networked_scheme() -> str:
        assert AdapterManager._instance
        networked_scheme_priority = ("https", "http")
        return sorted(
            AdapterManager._instance.ground_truth_adapter.supported_schemes,
            key=lambda s: networked_scheme_priority.index(s),
        )[0]

    @staticmethod
    def get_cover_art_uri(
        cover_art_id: Optional[str],
        scheme: str,
        size: int = 300,
        before_download: Callable[[], None] | None = None,
        force: bool = False,
        allow_download: bool = True,
    ) -> Result[str]:
        existing_filename = str(resolve_path("adapters/images/default-album-art.png"))
        if not AdapterManager._ground_truth_can_do("get_cover_art_uri") or not cover_art_id:
            return Result(existing_filename if scheme == "file" else "")

        cover_art_id_str: str = cover_art_id
        if force:
            AdapterManager._missing_cover_art_ids.discard(cover_art_id_str)
        elif cover_art_id_str in AdapterManager._missing_cover_art_ids:
            # The server already told us that this cover art does not exist.
            return Result(existing_filename if scheme == "file" else "")

        assert AdapterManager._instance
        supported_schemes = AdapterManager._instance.ground_truth_adapter.supported_schemes

        # If the scheme is supported natively, then return it.
        if scheme in supported_schemes:
            uri = AdapterManager._instance.ground_truth_adapter.get_cover_art_uri(
                cover_art_id, scheme, size=size
            )
            return Result(uri)

        # If the scheme is "file", then we may need to try to download.
        if scheme == "file" and ("http" in supported_schemes or "https" in supported_schemes):
            if AdapterManager._can_use_cache(force, "get_cover_art_uri"):
                assert AdapterManager._instance.caching_adapter
                try:
                    return Result(
                        AdapterManager._instance.caching_adapter.get_cover_art_uri(
                            cover_art_id, "file", size=size
                        )
                    )
                except CacheMissError as e:
                    if e.partial_data is not None:
                        existing_filename = cast(str, e.partial_data)
                    logging.info("Cache Miss on get_cover_art_uri.")
                except Exception:
                    logging.exception("Error on get_cover_art_uri retrieving from cache.")

            # If we are forcing, invalidate the existing cached data.
            if AdapterManager._instance.caching_adapter and force:
                AdapterManager._instance.caching_adapter.invalidate_data(
                    CachingAdapter.CachedDataKey.COVER_ART_FILE, cover_art_id
                )

            if not allow_download or (
                AdapterManager._offline_mode
                and AdapterManager._instance.ground_truth_adapter.is_networked
            ):
                return Result(existing_filename)

            # Create a download result.
            future = AdapterManager._create_download_result(
                AdapterManager._instance.ground_truth_adapter.get_cover_art_uri(
                    cover_art_id,
                    AdapterManager._get_networked_scheme(),
                    size=size,
                ),
                cover_art_id,
                before_download,
                expect_image=True,
                default_value=existing_filename,
            )

            def remember_if_missing(f: Result):
                exception = f.exception()
                if isinstance(exception, DownloadError) and exception.not_found:
                    AdapterManager._missing_cover_art_ids.add(cover_art_id_str)

            future.add_done_callback(remember_if_missing)

            if AdapterManager._instance.caching_adapter:
                future.add_done_callback(
                    AdapterManager._create_caching_done_callback(
                        CachingAdapter.CachedDataKey.COVER_ART_FILE, cover_art_id
                    )
                )

            return future

        return Result("")

    @staticmethod
    def get_song_file_uri(song: Song) -> str:
        assert AdapterManager._instance
        cached_song_filename = None
        if AdapterManager._can_use_cache(False, "get_song_file_uri"):
            assert (caching_adapter := AdapterManager._instance.caching_adapter)
            try:
                if "file" not in caching_adapter.supported_schemes:
                    raise Exception("file not a supported scheme")

                return caching_adapter.get_song_file_uri(song.id, "file")
            except CacheMissError as e:
                if e.partial_data is not None:
                    cached_song_filename = cast(str, e.partial_data)
                logging.info("Cache Miss on get_song_file_uri.")
            except Exception:
                logging.exception("Error on get_song_file_uri retrieving from cache.")

        ground_truth_adapter = AdapterManager._instance.ground_truth_adapter
        if (
            not AdapterManager._ground_truth_can_do("get_song_file_uri")
            or (ground_truth_adapter.is_networked and AdapterManager._offline_mode)
            or ("file" not in ground_truth_adapter.supported_schemes)
        ):
            raise CacheMissError(partial_data=cached_song_filename)

        return ground_truth_adapter.get_song_file_uri(song.id, "file")

    @staticmethod
    def get_song_stream_uri(song: Song) -> str:
        assert AdapterManager._instance
        if not AdapterManager._ground_truth_can_do("get_song_stream_uri"):
            raise Exception(f"Can't stream song '{song.title}'.")
        return AdapterManager._instance.ground_truth_adapter.get_song_stream_uri(song.id)

    @staticmethod
    def batch_download_songs(
        song_ids: Iterable[str],
        before_download: Callable[[str], None],
        on_song_download_complete: Callable[[str], None],
        one_at_a_time: bool = False,
        delay: float = 0.0,
    ) -> Result[None]:
        assert AdapterManager._instance
        if (
            AdapterManager._offline_mode
            and AdapterManager._instance.ground_truth_adapter.is_networked
        ):
            raise AssertionError("You should never call batch_download_songs in offline mode")

        # This only really makes sense if we have a caching_adapter.
        if not AdapterManager._instance.caching_adapter:
            return Result(None)

        cancelled = False
        AdapterManager._cancelled_song_ids -= set(song_ids)

        def do_download_song(song_id: str) -> Result:
            assert AdapterManager._instance
            assert AdapterManager._instance.caching_adapter

            if (
                AdapterManager.is_shutting_down
                or AdapterManager._offline_mode
                or cancelled
                or song_id in AdapterManager._cancelled_song_ids
            ):
                AdapterManager._instance.download_limiter_semaphore.release()
                AdapterManager._instance.song_download_progress(
                    song_id,
                    DownloadProgress(DownloadProgress.Type.CANCELLED),
                )
                return Result("", is_download=True)

            logging.info(f"Downloading {song_id}")

            # Download the actual song file.
            try:
                # If the song file is already cached, just indicate done immediately.
                AdapterManager._instance.caching_adapter.get_song_file_uri(song_id, "file")
                AdapterManager._instance.download_limiter_semaphore.release()
                AdapterManager._instance.song_download_progress(
                    song_id,
                    DownloadProgress(DownloadProgress.Type.DONE),
                )
                return Result("", is_download=True)
            except CacheMissError:
                # The song is not already cached.
                before_download(song_id)

                song = AdapterManager.get_song_details(song_id).result()

                # Download the song.
                song_tmp_filename_result: Result[str] = AdapterManager._create_download_result(
                    AdapterManager._instance.ground_truth_adapter.get_song_file_uri(
                        song_id, AdapterManager._get_networked_scheme()
                    ),
                    song_id,
                    lambda: before_download(song_id),
                    expected_size=song.size,
                )

                def on_download_done(f: Result):
                    assert AdapterManager._instance
                    assert AdapterManager._instance.caching_adapter
                    AdapterManager._instance.download_limiter_semaphore.release()

                    try:
                        if (exception := f.exception()) is not None:
                            logging.warning(f"Not caching song {song_id}: {exception}")
                        else:
                            AdapterManager._instance.caching_adapter.ingest_new_data(
                                CachingAdapter.CachedDataKey.SONG_FILE,
                                song_id,
                                (None, f.result(), None),
                            )
                    finally:
                        if AdapterManager._song_download_jobs.get(song_id):
                            del AdapterManager._song_download_jobs[song_id]

                        on_song_download_complete(song_id)

                song_tmp_filename_result.add_done_callback(on_download_done)
                AdapterManager._song_download_jobs[song_id] = song_tmp_filename_result
                return song_tmp_filename_result

        def do_batch_download_songs():
            sleep(delay)
            if AdapterManager.is_shutting_down or AdapterManager._offline_mode or cancelled:
                return
            assert AdapterManager._instance

            # Alert the UI that the downloads are queued.
            for song_id in song_ids:
                # Everything succeeded.
                AdapterManager._instance.song_download_progress(
                    song_id,
                    DownloadProgress(DownloadProgress.Type.QUEUED),
                )

            for song_id in song_ids:
                # Only allow a certain number of songs to be downloaded
                # simultaneously.
                AdapterManager._instance.download_limiter_semaphore.acquire()

                result = do_download_song(song_id)

                if one_at_a_time:
                    # Wait the file to download.
                    result.result()

        def on_cancel():
            nonlocal cancelled
            cancelled = True
            assert AdapterManager._instance

            # Cancel the individual song downloads
            AdapterManager.cancel_download_songs(song_ids)

            # Alert the UI that the downloads are cancelled.
            for song_id in song_ids:
                AdapterManager._instance.song_download_progress(
                    song_id,
                    DownloadProgress(DownloadProgress.Type.CANCELLED),
                )

        return Result(do_batch_download_songs, is_download=True, on_cancel=on_cancel)

    @staticmethod
    def cancel_download_songs(song_ids: Iterable[str]):
        assert AdapterManager._instance
        AdapterManager._cancelled_song_ids = AdapterManager._cancelled_song_ids.union(
            set(song_ids)
        )
        for song_id in song_ids:
            AdapterManager._instance.song_download_progress(
                song_id,
                DownloadProgress(DownloadProgress.Type.CANCELLED),
            )
            if AdapterManager._song_download_jobs.get(song_id):
                AdapterManager._song_download_jobs[song_id].cancel()
                del AdapterManager._song_download_jobs[song_id]

    @staticmethod
    def batch_export_songs(
        song_ids: Sequence[str],
        directory: Path,
        before_download: Callable[[str], None] = lambda _: None,
        on_song_download_complete: Callable[[str], None] = lambda _: None,
    ) -> Result[SongExportResult]:
        """
        Saves the songs' files into ``directory`` ("Download to..."), leaving the cache
        as it is: a song which is already cached is copied from there, any other one is
        downloaded. Downloads show up in the downloads menu like any other, and can be
        cancelled from there. Songs whose name is already taken in the directory get a
        numbered name rather than overwriting the file.

        Resolves, once every song has been dealt with, to what was saved and what could
        not be (cancelled songs are in neither list).
        """
        assert AdapterManager._instance
        song_ids = list(song_ids)
        cancelled = False
        export_result = SongExportResult()
        # Released once per song, whatever became of it.
        songs_done = threading.Semaphore(0)
        AdapterManager._cancelled_song_ids -= set(song_ids)

        def report(song_id: str, progress_type: DownloadProgress.Type, **kwargs):
            assert AdapterManager._instance
            AdapterManager._instance.song_download_progress(
                song_id, DownloadProgress(progress_type, **kwargs)
            )

        def do_export_song(song_id: str):
            assert AdapterManager._instance
            instance = AdapterManager._instance
            if (
                AdapterManager.is_shutting_down
                or cancelled
                or song_id in AdapterManager._cancelled_song_ids
            ):
                instance.download_limiter_semaphore.release()
                report(song_id, DownloadProgress.Type.CANCELLED)
                songs_done.release()
                return

            song: Optional[Song] = None
            # A fresh download is moved into place, a cached file is copied.
            move = False

            def fail(e: Exception):
                logging.warning(f"Could not save song {song_id} to {directory}: {e}")
                export_result.failed.append((song.title if song else song_id, e))
                report(song_id, DownloadProgress.Type.ERROR, exception=e)

            def finish(f: Result[str]):
                assert AdapterManager._instance
                AdapterManager._instance.download_limiter_semaphore.release()
                try:
                    if cancelled or song_id in AdapterManager._cancelled_song_ids:
                        # The download reported the cancellation itself.
                        return
                    if (exception := f.exception()) is not None:
                        raise exception
                    assert song
                    destination = unique_path(directory, export_filename(song))
                    _place_file(Path(f.result()), destination, move)
                    export_result.saved.append(destination)
                    report(song_id, DownloadProgress.Type.DONE)
                except Exception as e:
                    fail(e)
                finally:
                    if AdapterManager._song_download_jobs.get(song_id) is f:
                        del AdapterManager._song_download_jobs[song_id]
                    on_song_download_complete(song_id)
                    songs_done.release()

            try:
                song = AdapterManager.get_song_details(song_id).result()
                try:
                    uri: Optional[str] = AdapterManager.get_song_file_uri(song)
                except CacheMissError:
                    uri = None

                ground_truth_adapter = instance.ground_truth_adapter
                source_result: Result[str]
                if uri is not None:
                    source_result = Result(uri[7:] if uri.startswith("file://") else uri)
                elif not ground_truth_adapter.is_networked:
                    raise Exception("the song's file is missing")
                elif AdapterManager._offline_mode:
                    raise Exception("the song is not downloaded, and offline mode is on")
                else:
                    move = True
                    source_result = AdapterManager._create_download_result(
                        ground_truth_adapter.get_song_file_uri(
                            song_id, AdapterManager._get_networked_scheme()
                        ),
                        song_id,
                        lambda: before_download(song_id),
                        expected_size=song.size,
                    )
                    AdapterManager._song_download_jobs[song_id] = source_result
            except Exception as e:
                instance.download_limiter_semaphore.release()
                fail(e)
                on_song_download_complete(song_id)
                songs_done.release()
                return

            source_result.add_done_callback(finish)

        def do_batch_export_songs() -> SongExportResult:
            assert AdapterManager._instance
            directory.mkdir(parents=True, exist_ok=True)

            # Alert the UI that the downloads are queued.
            for song_id in song_ids:
                report(song_id, DownloadProgress.Type.QUEUED)

            for song_id in song_ids:
                # Only allow a certain number of songs to be downloaded simultaneously.
                AdapterManager._instance.download_limiter_semaphore.acquire()
                do_export_song(song_id)

            for _ in song_ids:
                songs_done.acquire()
            return export_result

        def on_cancel():
            nonlocal cancelled
            cancelled = True
            AdapterManager.cancel_download_songs(song_ids)

        return Result(do_batch_export_songs, is_download=True, on_cancel=on_cancel)

    @staticmethod
    def batch_permanently_cache_songs(
        song_ids: Sequence[str],
        before_download: Callable[[str], None],
        on_song_download_complete: Callable[[str], None],
    ) -> Result[None]:
        assert AdapterManager._instance
        # This only really makes sense if we have a caching_adapter.
        if not AdapterManager._instance.caching_adapter:
            return Result(None)
        # TODO (#74): actually implement this
        raise NotImplementedError()

    @staticmethod
    def batch_delete_cached_songs(song_ids: Sequence[str], on_song_delete: Callable[[str], None]):
        assert AdapterManager._instance

        # This only really makes sense if we have a caching_adapter.
        if not AdapterManager._instance.caching_adapter:
            return

        for song_id in song_ids:
            song = AdapterManager.get_song_details(song_id).result()
            AdapterManager._instance.caching_adapter.delete_data(
                CachingAdapter.CachedDataKey.SONG_FILE, song.id
            )
            on_song_delete(song_id)

    @staticmethod
    def get_song_details(
        song_id: str,
        allow_download: bool = True,
        before_download: Callable[[], None] = lambda: None,
        force: bool = False,
    ) -> Result[Song]:
        return AdapterManager._get_from_cache_or_ground_truth(
            "get_song_details",
            song_id,
            allow_download=allow_download,
            before_download=before_download,
            use_ground_truth_adapter=force,
            cache_key=CachingAdapter.CachedDataKey.SONG,
        )

    @staticmethod
    def get_genres(force: bool = False) -> Result[Sequence[Genre]]:
        return AdapterManager._get_from_cache_or_ground_truth(
            "get_genres",
            None,
            use_ground_truth_adapter=force,
            cache_key=CachingAdapter.CachedDataKey.GENRES,
        )

    @staticmethod
    def can_set_song_starred() -> bool:
        return AdapterManager._ground_truth_can_do("set_song_starred")

    @staticmethod
    def set_song_starred(song_id: str, starred: bool) -> Result[None]:
        assert AdapterManager._instance
        result = AdapterManager._create_ground_truth_result("set_song_starred", song_id, starred)
        if AdapterManager._instance.caching_adapter:
            caching_adapter: CachingAdapter = AdapterManager._instance.caching_adapter

            def on_done(future: Result):
                # The API call doesn't return the updated object: update the cache here.
                if future.cancelled() or future.exception() is not None:
                    return
                caching_adapter.ingest_new_data(
                    CachingAdapter.CachedDataKey.SONG_STARRED, song_id, starred
                )

            result.add_done_callback(on_done)
        return result

    @staticmethod
    def can_set_album_starred() -> bool:
        return AdapterManager._ground_truth_can_do("set_album_starred")

    @staticmethod
    def set_album_starred(album_id: str, starred: bool) -> Result[None]:
        assert AdapterManager._instance
        result = AdapterManager._create_ground_truth_result("set_album_starred", album_id, starred)
        if AdapterManager._instance.caching_adapter:
            caching_adapter: CachingAdapter = AdapterManager._instance.caching_adapter

            def on_done(future: Result):
                if future.cancelled() or future.exception() is not None:
                    return
                caching_adapter.ingest_new_data(
                    CachingAdapter.CachedDataKey.ALBUM_STARRED, album_id, starred
                )

            result.add_done_callback(on_done)
        return result

    # Song Library
    @staticmethod
    def can_sync_song_library() -> bool:
        return (
            AdapterManager._instance is not None
            and AdapterManager._instance.caching_adapter is not None
            and AdapterManager._ground_truth_can_do("get_all_songs")
        )

    @staticmethod
    def sync_song_library(
        on_progress: Callable[[int, Optional[int]], None] = lambda done, total: None,
        page_size: int = 1000,
        parallel_requests: int = 1,
    ) -> Result[None]:
        """
        Fetches the whole song library from the ground truth adapter and mirrors it in the
        caching adapter. Only ever call this on the user's request (or their schedule).
        """
        assert AdapterManager._instance
        assert AdapterManager._instance.caching_adapter
        caching_adapter: CachingAdapter = AdapterManager._instance.caching_adapter
        ground_truth_adapter = AdapterManager._instance.ground_truth_adapter

        def do_sync():
            if AdapterManager._offline_mode and ground_truth_adapter.is_networked:
                raise Exception("Cannot sync the song library in offline mode.")
            songs = ground_truth_adapter.get_all_songs(
                on_progress, page_size=page_size, parallel_requests=parallel_requests
            )
            caching_adapter.ingest_new_data(CachingAdapter.CachedDataKey.SONGS, None, songs)

        return Result(do_sync)

    @staticmethod
    def get_song_library(query: SongQuery) -> Result[Sequence[LibrarySong]]:
        """
        The mirrored song library. This never touches the network: the result fails with a
        :class:`CacheMissError` if the library has not been synced yet.
        """
        assert AdapterManager._instance
        assert AdapterManager._instance.caching_adapter
        caching_adapter: CachingAdapter = AdapterManager._instance.caching_adapter
        return Result(lambda: caching_adapter.get_song_library(query))

    @staticmethod
    def song_library_last_synced() -> Optional[datetime]:
        if not AdapterManager._instance or not AdapterManager._instance.caching_adapter:
            return None
        return AdapterManager._instance.caching_adapter.song_library_last_synced()

    # Lyrics are kept for the session only: the last songs', so that going back and
    # forth between them (or reopening the view) doesn't ask the server again.
    _LYRICS_KEPT = 50
    _lyrics: Dict[str, Optional[Lyrics]] = {}

    @staticmethod
    def can_get_song_lyrics() -> bool:
        return AdapterManager._ground_truth_can_do("get_song_lyrics")

    @staticmethod
    def get_song_lyrics(song: Song) -> Result[Optional[Lyrics]]:
        """
        The lyrics of the song, or ``None`` if it has none. Fails with a
        :class:`CacheMissError` in offline mode, unless they were loaded before.
        """
        lyrics_cache = AdapterManager._lyrics

        def get_lyrics() -> Optional[Lyrics]:
            if song.id in lyrics_cache:
                return lyrics_cache[song.id]
            assert AdapterManager._instance
            ground_truth_adapter = AdapterManager._instance.ground_truth_adapter
            if AdapterManager._offline_mode and ground_truth_adapter.is_networked:
                raise CacheMissError()
            lyrics = ground_truth_adapter.get_song_lyrics(song)
            lyrics_cache[song.id] = lyrics
            while len(lyrics_cache) > AdapterManager._LYRICS_KEPT:
                lyrics_cache.pop(next(iter(lyrics_cache)), None)
            return lyrics

        return Result(get_lyrics)

    @staticmethod
    def scrobble_song(song: Song) -> Result[None]:
        assert AdapterManager._instance
        result = AdapterManager._create_ground_truth_result("scrobble_song", song)
        if AdapterManager._instance.caching_adapter:
            caching_adapter: CachingAdapter = AdapterManager._instance.caching_adapter

            def on_done(future: Result):
                # Keep the cached play count fresh between syncs of the song library.
                if future.cancelled() or future.exception() is not None:
                    return
                caching_adapter.ingest_new_data(
                    CachingAdapter.CachedDataKey.SONG_PLAYED, song.id, None
                )

            result.add_done_callback(on_done)
        return result

    @staticmethod
    def get_artists(
        force: bool = False, before_download: Callable[[], None] = lambda: None
    ) -> Result[Sequence[Artist]]:
        def do_get_artists() -> Sequence[Artist]:
            return AdapterManager.sort_by_ignored_articles(
                AdapterManager._get_from_cache_or_ground_truth(
                    "get_artists",
                    None,
                    use_ground_truth_adapter=force,
                    before_download=before_download,
                    cache_key=CachingAdapter.CachedDataKey.ARTISTS,
                ).result(),
                key=lambda a: a.name,
                use_ground_truth_adapter=force,
            )

        return Result(do_get_artists)

    @staticmethod
    def _get_ignored_articles(use_ground_truth_adapter: bool) -> Set[str]:
        # TODO (#21) get this at first startup.
        if not AdapterManager._ground_truth_can_do("get_ignored_articles"):
            return set()
        try:
            ignored_articles: Set[str] = AdapterManager._get_from_cache_or_ground_truth(
                "get_ignored_articles",
                None,
                use_ground_truth_adapter=use_ground_truth_adapter,
                cache_key=CachingAdapter.CachedDataKey.IGNORED_ARTICLES,
            ).result()
            return set(map(str.lower, ignored_articles))
        except Exception:
            logging.exception("Failed to retrieve ignored_articles")
            return set()

    @staticmethod
    def _strip_ignored_articles(
        use_ground_truth_adapter: bool, ignored_articles: Set[str], string: str
    ) -> str:
        parts = string.split(maxsplit=1)
        if len(parts) > 1 and parts[0] in ignored_articles:
            return parts[1]
        return string

    _S = TypeVar("_S")

    @staticmethod
    def sort_by_ignored_articles(
        it: Iterable[_S],
        key: Callable[[_S], str],
        use_ground_truth_adapter: bool = False,
    ) -> List[_S]:
        ignored_articles = AdapterManager._get_ignored_articles(use_ground_truth_adapter)
        strip_fn = partial(
            AdapterManager._strip_ignored_articles,
            use_ground_truth_adapter,
            ignored_articles,
        )
        return sorted(it, key=lambda x: strip_fn(key(x).lower()))

    @staticmethod
    def get_artist(
        artist_id: str,
        before_download: Callable[[], None] = lambda: None,
        force: bool = False,
    ) -> Result[Artist]:
        def on_result_finished(f: Result[Artist]):
            if not force:
                return

            assert AdapterManager._instance
            assert AdapterManager._instance.caching_adapter
            if artist := f.result():
                for album in artist.albums or []:
                    AdapterManager._instance.caching_adapter.invalidate_data(
                        CachingAdapter.CachedDataKey.ALBUM, album.id
                    )

        return AdapterManager._get_from_cache_or_ground_truth(
            "get_artist",
            artist_id,
            before_download=before_download,
            use_ground_truth_adapter=force,
            cache_key=CachingAdapter.CachedDataKey.ARTIST,
            on_result_finished=on_result_finished,
        )

    @staticmethod
    def can_get_artist_info() -> bool:
        return AdapterManager._ground_truth_can_do("get_artist_info")

    @staticmethod
    def get_artist_info(
        artist_id: str,
        before_download: Callable[[], None] = lambda: None,
        force: bool = False,
    ) -> Result[Artist]:
        """
        What is known about the artist (biography, similar artists, picture, links), see
        :class:`Adapter.get_artist_info`. Much slower than :class:`get_artist` when it
        has to come from the server.
        """
        return AdapterManager._get_from_cache_or_ground_truth(
            "get_artist_info",
            artist_id,
            before_download=before_download,
            use_ground_truth_adapter=force,
            cache_key=CachingAdapter.CachedDataKey.ARTIST_INFO,
        )

    @staticmethod
    def reload_artist_library(
        on_progress: Callable[[int, int], None] = lambda done, total: None,
        is_cancelled: Callable[[], bool] = lambda: False,
    ) -> Result[None]:
        """
        Reloads every artist and their albums from the server.

        Where the server can list all albums, that takes a handful of requests (the
        artists, and the albums five hundred at a time, each of which says whose it is)
        instead of one request per artist. Otherwise the artists are asked for one after
        the other, with ``on_progress(done, total)`` called along the way and
        ``is_cancelled`` checked between them.

        The artists' info (biography and so on) is not reloaded: see
        :class:`get_artist_info`.
        """

        def reload() -> None:
            instance = AdapterManager._instance
            assert instance
            ground_truth, cache = instance.ground_truth_adapter, instance.caching_adapter
            if AdapterManager._offline_mode and ground_truth.is_networked:
                raise CacheMissError()

            bulk = (
                cache is not None
                and AdapterManager._ground_truth_can_do("get_artists")
                and AdapterManager._ground_truth_can_do("get_albums")
                and AlbumSearchQuery.Type.ALPHABETICAL_BY_NAME
                in ground_truth.supported_artist_query_types
            )
            if bulk:
                assert cache
                artists = ground_truth.get_artists()
                query = AlbumSearchQuery(AlbumSearchQuery.Type.ALPHABETICAL_BY_NAME)
                albums = ground_truth.get_albums(query)
                albums_by_artist: Dict[str, List[Album]] = {}
                for album in albums:
                    if album.artist and album.artist.id:
                        albums_by_artist.setdefault(album.artist.id, []).append(album)
                if is_cancelled() or AdapterManager._instance is not instance:
                    return
                cache.ingest_new_data(
                    CachingAdapter.CachedDataKey.ARTIST_LIBRARY,
                    None,
                    [
                        _ArtistWithAlbums(
                            id=artist.id,
                            name=artist.name,
                            album_count=len(albums_by_artist.get(artist.id or "", [])),
                            artist_image_url=artist.artist_image_url,
                            starred=artist.starred,
                            albums=albums_by_artist.get(artist.id or "", []),
                        )
                        for artist in artists
                    ],
                )
                cache.ingest_new_data(CachingAdapter.CachedDataKey.ALBUMS, query.strhash(), albums)
                return

            artists = AdapterManager.get_artists(force=True).result()
            for i, artist in enumerate(artists):
                if (
                    is_cancelled()
                    or AdapterManager.is_shutting_down
                    or AdapterManager._instance is not instance  # another server now
                ):
                    return
                on_progress(i, len(artists))
                if not artist.id:
                    continue
                try:
                    AdapterManager.get_artist(artist.id, force=True).result()
                except Exception:
                    logging.exception(f"Could not reload artist {artist.name}")

        return Result(reload)

    # Albums
    @staticmethod
    def get_albums(
        query: AlbumSearchQuery,
        sort_direction: str = "ascending",
        before_download: Callable[[], None] = lambda: None,
        use_ground_truth_adapter: bool = False,
    ) -> Result[Sequence[Album]]:
        return AdapterManager._get_from_cache_or_ground_truth(
            "get_albums",
            query,
            sort_direction=sort_direction,
            cache_key=CachingAdapter.CachedDataKey.ALBUMS,
            before_download=before_download,
            use_ground_truth_adapter=use_ground_truth_adapter,
        )

    @staticmethod
    def get_album(
        album_id: str,
        before_download: Callable[[], None] = lambda: None,
        force: bool = False,
    ) -> Result[Album]:
        return AdapterManager._get_from_cache_or_ground_truth(
            "get_album",
            album_id,
            before_download=before_download,
            use_ground_truth_adapter=force,
            cache_key=CachingAdapter.CachedDataKey.ALBUM,
        )

    # Browse
    @staticmethod
    def get_directory(
        directory_id: str,
        before_download: Callable[[], None] = lambda: None,
        force: bool = False,
    ) -> Result[Directory]:
        def do_get_directory() -> Directory:
            directory: Directory = AdapterManager._get_from_cache_or_ground_truth(
                "get_directory",
                directory_id,
                before_download=before_download,
                use_ground_truth_adapter=force,
                cache_key=CachingAdapter.CachedDataKey.DIRECTORY,
            ).result()
            directory.children = AdapterManager.sort_by_ignored_articles(
                directory.children,
                key=lambda c: (
                    cast(Directory, c).name or "" if hasattr(c, "name") else cast(Song, c).title
                ),
                use_ground_truth_adapter=force,
            )
            return directory

        return Result(do_get_directory)

    # Play Queue
    @staticmethod
    def get_play_queue() -> Result[Optional[PlayQueue]]:
        assert AdapterManager._instance
        return AdapterManager._create_ground_truth_result("get_play_queue")

    @staticmethod
    def save_play_queue(
        song_ids: Sequence[str],
        current_song_index: int | None = None,
        position: timedelta | None = None,
    ):
        assert AdapterManager._instance
        AdapterManager._create_ground_truth_result(
            "save_play_queue",
            song_ids,
            current_song_index=current_song_index,
            position=position,
        )

    @staticmethod
    def search(
        query: str,
        search_callback: Callable[[SearchResult], None],
        before_download: Callable[[], None] = lambda: None,
    ) -> Result[bool]:
        if query == "":
            search_callback(SearchResult(""))
            return Result(True)

        before_download()

        # Keep track of if the result is cancelled and if it is, then don't do anything
        # with any results.
        cancelled = False

        # This function actually does the search and calls the search_callback when each
        # of the futures completes. Returns whether or not it was cancelled.
        def do_search() -> bool:
            if cancelled:
                logging.info(f"Cancelled query {query} before caching adapter")
                return True

            assert AdapterManager._instance

            # Caching Adapter Results
            search_result = SearchResult(query)
            if AdapterManager._can_use_cache(False, "search"):
                assert AdapterManager._instance.caching_adapter
                try:
                    logging.info(f"Returning caching adapter search results for '{query}'.")
                    search_result.update(AdapterManager._instance.caching_adapter.search(query))
                    if not cancelled:
                        search_callback(search_result.snapshot())
                except Exception:
                    logging.exception("Error on caching adapter search")

            if not AdapterManager._ground_truth_can_do("search"):
                return False

            if cancelled:
                logging.info(f"Cancelled query {query} before server results")
                return True

            try:
                ground_truth_search_results = AdapterManager._instance.ground_truth_adapter.search(
                    query
                )  # noqa: E501
                search_result.update(ground_truth_search_results)
                if not cancelled:
                    search_callback(search_result.snapshot())
            except Exception:
                logging.exception(f"Failed getting search results from server for query '{query}'")
                return False

            if AdapterManager._instance.caching_adapter:
                AdapterManager._instance.caching_adapter.ingest_new_data(
                    CachingAdapter.CachedDataKey.SEARCH_RESULTS,
                    None,
                    ground_truth_search_results,
                )

            return False

        # When the future is cancelled (this will happen if a new search is created),
        # set cancelled to True so that the search function can abort.
        def on_cancel():
            nonlocal cancelled
            cancelled = True

        return Result(do_search, on_cancel=on_cancel)

    # Cache Status Methods
    # ==================================================================================
    @staticmethod
    def get_cached_statuses(song_ids: Sequence[str]) -> Sequence[SongCacheStatus]:
        assert AdapterManager._instance
        if not AdapterManager._instance.caching_adapter:
            return list(itertools.repeat(SongCacheStatus.NOT_CACHED, len(song_ids)))

        cached_statuses = AdapterManager._instance.caching_adapter.get_cached_statuses(song_ids)
        return [
            (
                SongCacheStatus.DOWNLOADING
                if (
                    song_id in AdapterManager.current_download_ids
                    and song_id not in AdapterManager._cancelled_song_ids
                )
                else cached_statuses[song_id]
            )
            for song_id in song_ids
        ]

    @staticmethod
    def any_album_song_downloaded(album_ids: Sequence[str]) -> Optional[bool]:
        """
        Whether any song of the given albums is downloaded (so playable offline), or
        ``None`` if the caching adapter can't tell with a single lookup.
        """
        if not AdapterManager._instance:
            return None
        if not (caching_adapter := AdapterManager._instance.caching_adapter):
            return False
        try:
            statuses = caching_adapter.get_album_cached_statuses(album_ids)
        except NotImplementedError:
            return None
        except Exception:
            logging.exception("Failed to get cached album song statuses")
            return None
        return any(
            s in (SongCacheStatus.CACHED, SongCacheStatus.PERMANENTLY_CACHED)
            for s in statuses.values()
        )

    @staticmethod
    def cached_data_token() -> Optional[Hashable]:
        """
        A value which changes whenever cached data (other than cover art) or the set of
        downloading songs changes, or ``None`` if that can't be known.
        """
        if not AdapterManager._instance:
            return None
        caching_adapter = AdapterManager._instance.caching_adapter
        version = getattr(caching_adapter, "data_version", None) if caching_adapter else None
        if version is None:
            return None
        try:
            downloading = frozenset(
                AdapterManager.current_download_ids - AdapterManager._cancelled_song_ids
            )
        except RuntimeError:
            return None  # changed by a download thread while copying it
        return (version, downloading)

    @staticmethod
    def clear_song_cache():
        assert AdapterManager._instance
        if not AdapterManager._instance.caching_adapter:
            return
        AdapterManager._instance.caching_adapter.delete_data(
            CachingAdapter.CachedDataKey.ALL_SONGS, None
        )

    @staticmethod
    def clear_entire_cache():
        assert AdapterManager._instance
        if not AdapterManager._instance.caching_adapter:
            return
        AdapterManager._instance.caching_adapter.delete_data(
            CachingAdapter.CachedDataKey.EVERYTHING, None
        )
