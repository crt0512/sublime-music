from concurrent.futures import Future
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Tuple

import gi
import pytest

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")

from gi.repository import Gio, GObject, Gtk  # noqa: E402

from sublime_music.adapters import Result, SongCacheStatus  # noqa: E402
from sublime_music.ui import util  # noqa: E402


class _Model(GObject.GObject):
    id = GObject.Property(type=str)
    name = GObject.Property(type=str)

    def __init__(self, id: str, name: str):
        GObject.GObject.__init__(self)
        self.id = id
        self.name = name


def _model_store(*models: Tuple[str, str]) -> Gio.ListStore:
    store = Gio.ListStore()
    for id_, name in models:
        store.append(_Model(id_, name))
    return store


def _model_rows(store: Gio.ListStore) -> List[Tuple[str, str]]:
    return [(model.id, model.name) for model in store]


def test_diff_model_store_keeps_store_when_nothing_changed():
    store = _model_store(("1", "a"), ("2", "b"))
    original_models = store[:]

    # The models in the store have a different reference count and different wrapper
    # objects than the freshly created ones. Only the property values must matter.
    util.diff_model_store(store, [_Model("1", "a"), _Model("2", "b")])

    assert len(store) == 2
    assert all(model is original for model, original in zip(store, original_models))


def test_diff_model_store_replaces_store_when_changed():
    store = _model_store(("1", "a"), ("2", "b"))

    util.diff_model_store(store, [_Model("1", "a"), _Model("2", "bb"), _Model("3", "c")])
    assert _model_rows(store) == [("1", "a"), ("2", "bb"), ("3", "c")]

    util.diff_model_store(store, [_Model("3", "c")])
    assert _model_rows(store) == [("3", "c")]

    util.diff_model_store(store, [])
    assert _model_rows(store) == []

    util.diff_model_store(store, [_Model("4", "d")])
    assert _model_rows(store) == [("4", "d")]


class _SignalCounter:
    def __init__(self, store: Gtk.ListStore):
        self.changed = self.inserted = self.deleted = 0
        store.connect("row-changed", lambda *_: self._count("changed"))
        store.connect("row-inserted", lambda *_: self._count("inserted"))
        store.connect("row-deleted", lambda *_: self._count("deleted"))

    def _count(self, name: str):
        setattr(self, name, getattr(self, name) + 1)


def _song_store(*rows: List) -> Gtk.ListStore:
    store = Gtk.ListStore(bool, str, str)
    for row in rows:
        store.append(row)
    return store


def _song_rows(store: Gtk.ListStore) -> List[List]:
    return [row[:] for row in store]


def test_diff_song_store_edits_changed_cells_in_place():
    store = _song_store([True, "", "one"], [True, "", "two"], [False, "", "three"])
    counter = _SignalCounter(store)

    util.diff_song_store(
        store,
        [
            [True, "folder-download-symbolic", "one"],
            [True, "", "two"],
            [True, "view-pin-symbolic", "three"],
        ],
    )

    assert _song_rows(store) == [
        [True, "folder-download-symbolic", "one"],
        [True, "", "two"],
        [True, "view-pin-symbolic", "three"],
    ]
    assert (counter.changed, counter.inserted, counter.deleted) == (3, 0, 0)


def test_diff_song_store_removes_trailing_rows():
    store = _song_store([True, "", "one"], [True, "", "two"], [False, "", "three"])
    counter = _SignalCounter(store)

    util.diff_song_store(store, [[True, "", "one"]])

    assert _song_rows(store) == [[True, "", "one"]]
    assert (counter.changed, counter.inserted, counter.deleted) == (0, 0, 2)


def test_diff_song_store_appends_new_rows():
    store = _song_store([True, "", "one"])
    counter = _SignalCounter(store)

    # Tuples are used for the rows of some stores (for example the genre combo box).
    util.diff_song_store(store, [(True, "", "one"), (False, "", "two"), (True, "x", "three")])

    assert _song_rows(store) == [[True, "", "one"], [False, "", "two"], [True, "x", "three"]]
    assert (counter.changed, counter.inserted, counter.deleted) == (0, 2, 0)


def test_diff_song_store_from_empty_and_to_empty():
    store = _song_store()

    util.diff_song_store(store, [[True, "", "one"], [False, "", "two"]])
    assert _song_rows(store) == [[True, "", "one"], [False, "", "two"]]

    util.diff_song_store(store, [])
    assert _song_rows(store) == []


@pytest.fixture
def popovers(monkeypatch: pytest.MonkeyPatch) -> List[Gtk.PopoverMenu]:
    """Every popover menu that ``show_song_popover`` creates while the test runs."""
    created: List[Gtk.PopoverMenu] = []

    class RecordingPopoverMenu(Gtk.PopoverMenu):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

    monkeypatch.setattr(util.Gtk, "PopoverMenu", RecordingPopoverMenu)
    return created


def _show_song_popover(
    monkeypatch: pytest.MonkeyPatch,
    popovers: List[Gtk.PopoverMenu],
    offline: bool,
    status: SongCacheStatus,
) -> Dict[str, Gtk.ModelButton]:
    def submit(fn: Callable, *args: Any) -> Future:
        # Complete immediately (the real executors may have been shut down by other tests).
        future: Future = Future()
        future.set_result(fn(*args))
        return future

    monkeypatch.setattr(util.AdapterManager, "executor", SimpleNamespace(submit=submit))
    song = SimpleNamespace(id="s1", parent_id=None, album=None, artist=None)
    monkeypatch.setattr(util.AdapterManager, "get_song_details", lambda _: Result(song))
    monkeypatch.setattr(
        util.AdapterManager, "get_cached_statuses", lambda ids: [status] * len(ids)
    )
    monkeypatch.setattr(util.AdapterManager, "get_playlists", lambda: Result([]))

    window = Gtk.OffscreenWindow()
    label = Gtk.Label(label="song")
    window.add(label)
    window.show_all()
    util.show_song_popover(["s1"], 0, 0, label, offline)
    # The song details arrive through the main loop.
    while Gtk.events_pending():
        Gtk.main_iteration()

    (popover,) = popovers
    main_menu = popover.get_children()[0]
    return {
        b.get_property("text"): b
        for b in main_menu.get_children()
        if isinstance(b, Gtk.ModelButton)
    }


@pytest.mark.parametrize(
    "offline, status, offered",
    [
        (False, SongCacheStatus.NOT_CACHED, True),
        (False, SongCacheStatus.CACHED, True),
        # Offline, only a song whose file is in the cache can be saved somewhere.
        (True, SongCacheStatus.CACHED, True),
        (True, SongCacheStatus.PERMANENTLY_CACHED, True),
        (True, SongCacheStatus.NOT_CACHED, False),
        (True, SongCacheStatus.DOWNLOADING, False),
    ],
)
def test_song_popover_offers_download_to(
    monkeypatch: pytest.MonkeyPatch,
    popovers: List[Gtk.PopoverMenu],
    offline: bool,
    status: SongCacheStatus,
    offered: bool,
):
    buttons = _show_song_popover(monkeypatch, popovers, offline, status)
    button = buttons["Download song to..."]
    if offered:
        assert button.get_action_name() == "app.download-to"
        assert button.get_action_target_value().unpack() == ["s1"]
    else:
        assert button.get_action_name() is None
        assert not button.get_sensitive()


def _run_main_loop_until(done: Callable[[], bool], seconds: float = 5):
    import time

    from gi.repository import GLib

    context = GLib.MainContext.default()
    deadline = time.monotonic() + seconds
    while not done() and time.monotonic() < deadline:
        context.iteration(False)
    assert done()


def test_run_in_slices_spreads_work_over_turns_of_the_main_loop(
    monkeypatch: pytest.MonkeyPatch,
):
    import time

    from gi.repository import GLib

    monkeypatch.setattr(util, "MAIN_LOOP_SLICE_SECONDS", 0.002)
    ran: List[int] = []

    def work(i: int):
        time.sleep(0.003)
        ran.append(i)
        if i == 1:
            raise ValueError("one failing update must not stop the others")

    for i in range(4):
        util.run_in_slices(lambda i=i: work(i))
    assert ran == []  # never called by the caller itself

    context = GLib.MainContext.default()
    turns = 0
    while len(ran) < 4 and turns < 100:
        context.iteration(False)
        turns += 1
    assert ran == [0, 1, 2, 3]
    assert turns >= 4  # each took longer than a slice


def test_async_callback_in_background_loads_and_prepares_off_the_main_thread(
    monkeypatch: pytest.MonkeyPatch,
):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    # Another test may have shut the shared one down.
    executor = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(util.AdapterManager, "executor", executor)
    main_thread = threading.current_thread()
    threads: Dict[str, Any] = {}
    calls: List[Any] = []

    def load(value: str, before_download: Any = None, force: bool = False) -> Result:
        threads["load"] = threading.current_thread()
        return Result(value)

    def prepare(value: str) -> str:
        threads["prepare"] = threading.current_thread()
        return value.upper()

    class Widget:
        @util.async_callback(load, prepare=prepare)
        def show(self, value: str, app_config: Any = None, **kwargs: Any):
            threads["show"] = threading.current_thread()
            calls.append((value, kwargs["order_token"], kwargs["is_partial"]))

    Widget().show("songs", order_token=7, in_background=True)
    assert calls == []  # the caller never waits for it
    _run_main_loop_until(lambda: bool(calls))
    assert calls == [("SONGS", 7, False)]
    assert threads["load"] is not main_thread and threads["prepare"] is not main_thread
    assert threads["show"] is main_thread

    # Without it, available data is still handled at once, as before.
    Widget().show("now")
    assert calls[-1] == ("NOW", None, False)
    executor.shutdown()
