v0.15.0
========

**Features**

* A Now Playing view: click the cover in the player controls to see the playing song
  with a big cover, next to its lyrics or the play queue (the buttons at the top right
  switch between the two). The view slides up over the tabs; the arrow at its top
  left, another click on the cover, or any of the tabs sends it back down. Hovering
  the cover shows which way it will go.
* Lyrics, in the Now Playing view. OpenSubsonic servers (gonic, Navidrome...) are
  asked for the lyrics of the song itself, other servers look them up by artist and
  title. Lyrics which come with times follow the song: the line being sung is
  bold and zooms to a bigger size, is scrolled to smoothly (and on time: the lyrics
  keep going between the ten times a second the player says where the song is), and
  clicking a line plays
  from there (the line under the pointer lights up to show it; beside its text
  nothing lights up and a click does nothing). After scrolling the
  lyrics by hand they stay put for a few seconds.
  Lyrics without times scroll along with the progress of the song.
* The cover and the text of the Now Playing view grow with the window.
* A visualizer in the Now Playing view, under the song: the button next to
  Lyrics / Queue switches it on and off, and the drop down beside it picks bars,
  mirrored bars, blocks, a wave, or Aurora (soft lights drifting behind the whole
  view). It works for playback on this computer (not for
  Chromecast or UPnP devices), only measures the music while it is on screen, and
  leaves what is heard as it is, sample for sample.
* Resource-heavy visualizers, which have to be enabled in the settings as they take
  noticeably more processor time:

  * three kinds drawn along the bottom edge of the Now Playing view, as wide as the
    window and from more frequency bands (Edge Spectrum, Edge Wave, Edge Mirror);
  * five more scenes drawn behind the whole view: Cover Ring (the bands as rays
    around the cover), Ripples (rings spreading from the cover with the bass),
    Bubbles, Warp Speed (stars flying out of the
    cover as fast as the music is loud) and Confetti (a handful with every hit of
    the bass);
  * the cover moving with the music: pulsing with how loud its bass (or all of it)
    is and shaking when it gets intense, or bouncing to the beats it finds. A button
    at the top of the view switches it on and off, and the settings say how far it
    bounces and how readily it shakes.
* The settings window has pages (General, Playback, Library, Now Playing) of grouped
  settings which say what they do, instead of one long list. The Now Playing page
  is new: the size of the lyrics, whether the line being sung grows, whether lyrics
  without times scroll along, which details of the song are shown under its title
  (artist, album, year, file format, bit rate), and the visualizers: how sensitive
  they are, whether the Cover Ring turns (it turns back to where it started when
  not), whether it is left open under the cover, where the title of the song is,
  whether its two sides mirror each other, how many bands it shows, whether it is drawn as rays, a wave or dots, how far the cover moves down for the
  top of the ring to fit, and whether the scenes use other colours than the theme's.
  How many frames a second the visualizers move at most can be set (60 unless
  changed, up to 360).
  The visualizers drawn behind the whole view take about half the processor time
  they did: while the view covers the tabs those are not drawn under it any more,
  the row of buttons at the top is not drawn anew for every frame, and the colours
  of a scene are worked out once.
  The size of the cover and of the text about the song can be set too, and a button
  at the bottom of the page sets all of it back to the defaults.
* The play queue in the Now Playing view is the same list as the queue popover's:
  double click plays a song, right click opens its menu, and songs can be dragged to
  reorder them.
* The play queue in the Now Playing view scrolls to the song which starts playing.
* A third page next to Lyrics / Queue in the Now Playing view, Song, shows the song
  alone: the cover and its details slide to the middle of the view. On the Lyrics
  page, a song without lyrics slides to the middle too, and back when the next one
  has them (which can be switched off in the settings).
* The scenes are drawn behind the row of buttons at the top of the Now Playing view
  too, so the Cover Ring is no longer cut off under it.
* The playing song is highlighted in the play queue the way a selected song is,
  instead of having a play icon stamped on its cover. A click on the only selected
  song of the queue unselects it again.
* "About Sublime Music" in the music provider menu shows the version and where the
  project lives.

**Bug Fixes**

* The connection indicator no longer gets stuck on "Error Connecting to Server".
  After a request failed, the server was only pinged once more (the other retries
  were skipped as "pinged a moment ago") and then never again, and an answer did not
  reach the indicator until something else updated the window. The server is now
  pinged until it answers (every 30 seconds after the first few tries), the indicator
  looks for changes every two seconds, and leaving offline mode asks the server right
  away.

* Scrolling the play queue no longer lags: every cover in it was read from disk and
  scaled again each time its row was drawn, many times a second while scrolling.
  The scaled covers are kept now.

* "Go to album" and "Go to artist" (in the menu of the playing song or of a song in
  the play queue) close the Now Playing view, which used to stay over the album or
  artist it went to.

* The visualizers can no longer hold on to old levels: levels measured ahead of the
  position in a song which is then left (or sought back in) were in the way of the
  new ones until their time came, and levels which are not followed by new ones
  within a moment now count as silence.

v0.14.5
========

**Features**

* Double-clicking a song on the Songs tab plays it with everything the table lists as
  the play queue, so playback simply carries on down the list (and "previous" goes
  back up it). This replaces "Play from here" and its setting.
* Double-clicking another song of a table which already is the play queue jumps to
  that song in the queue instead of replacing the queue (so nothing is asked, and a
  shuffled queue keeps its order). After sorting or filtering the table differently,
  the next double click queues the new order.
* The play queue opens scrolled to the playing song, and has a button which scrolls
  back to it.
* Play queues of any length: the queue popover, the MPRIS track list and the queue
  saved to the server cover the part of a long queue around the current song (the
  popover says which), so queueing a whole library no longer freezes the app. The
  whole queue is still played, shuffled and remembered between runs.
* The refresh button of the Artists tab now reloads the list and every artist's
  albums, in a handful of requests (the server's list of all albums says whose each
  one is) rather than one request per artist. That takes seconds for a library of
  thousands of albums, and afterwards every artist opens from the cache. Clicking the
  button again stops it.
* The settings have moved from the gear menu in the header into a window of their
  own, opened with "Settings..." in the music provider menu. The gear button is gone.
* "Edit Configuration..." in the music provider menu is now called "Edit Server...".
  Its dialog has a Cancel button (next to "Change Type"), and cancelling no longer
  keeps what was typed.
* "Switch Music Provider" is only offered when there is another provider.
* The Songs tab's sync button uses the same refresh icon as the other tabs.
* Syncing the song library asks the server for several pages of songs at a time,
  which makes it faster, and for 100 songs per page, so that the progress counts up
  in small steps. Both are settings ("Songs per Request When Syncing", "Parallel
  Requests When Syncing").
* Playlists without a picture from the server show a mosaic of the covers of their
  first songs instead of the placeholder.
* Playlists show whether each song is starred (click the star to change it) and its
  rating, if the music server supports them.
* Taking the keyboard's media keys away from other players (GNOME, Cinnamon, MATE) is
  now opt-in via "Always Take the Media Keys" in Settings, and off by default. Without
  it the desktop decides which player gets the keys, through MPRIS.

**Bug Fixes**

* The Artists tab no longer freezes when opening an artist with many albums: the
  artist, the albums' songs and their download statuses are read on worker threads,
  covers are decoded off the interface thread, and the album list (like the artist
  list) is built a few entries at a time. Each album's songs are also read once, not
  twice.
* Fixed a crash (or a frozen window) when an artist with many albums was refreshed
  or opened while covers still had to be downloaded: the "loading" spinner of a cover
  was switched on from the download thread. The same mistake is fixed for the Browse
  tab and the search.
* The app's helper processes (the server ping, the file servers for Chromecast and
  UPnP devices) now exit when the app crashes or is killed. They used to live on and
  keep the app's name on the session bus, after which the app would not start again
  until they were killed.
* Opening or refreshing an artist no longer waits for the artist's info (biography,
  similar artists, picture), which the server looks up at Last.fm and can take
  seconds over. The albums show as soon as the server lists them, and the info is
  requested, cached and refreshed on its own and fills in when it arrives.
* Albums which are no longer on the server (for example after it rescanned and gave
  them new IDs) are removed from the cache when the song library is synced, and when
  an artist is refreshed. They used to stay listed with their artist and on the Albums
  tab, as albums which never load.
* Refreshing an artist no longer greys out the songs of albums built after it.
* Right-clicking a song on the Songs tab no longer acts on ticked songs elsewhere in
  the table ("Go to album" went to a ticked song's album). The ticked songs are used
  when the right-clicked song is one of them.
* MPRIS clients asking for track metadata no longer make the app read the details of
  every song in the play queue.

v0.14.4
========

**Features**

* Playlists can be sorted by name, creation date, or modification date, in either
  direction. The choice is saved per music provider.
* MPRIS window focusing is now opt-in via "Allow MPRIS to Focus the Window" in
  Settings, and is off by default. Media playback controls are unaffected.
* The song lists on the Albums and Artists tabs show each song's rating next to its
  duration, if the music server supports ratings.
* Right-clicking songs offers "Download song to...", which asks for a folder and saves
  the songs' files into it (copying already-cached songs instead of downloading them
  again). Files already in the folder are never overwritten. The folder chooser remembers
  where you last saved to.

**Bug Fixes**

* Refreshing the playlist list also refreshes the selected playlist's contents and
  marks other playlists' contents stale so they are fetched again when opened.
* "Go to album" scrolls to an already-open album again and no longer reuses another
  album's details at the same position after a query change. Automatic loading in
  "All" mode waits until navigation scrolling finishes.
* Window updates are coalesced, programmatic tab changes no longer queue duplicate
  updates, and unchanged player settings no longer rebuild their widgets.
* Search debounces typing before starting work instead of making workers sleep for
  up to 1.3 seconds. Result ranking runs off the GTK thread and is cached; stale
  queued results can no longer replace a newer query's results.
* Searching the local cache no longer looks up each song's and album's artist with a
  separate database query, which made every search take seconds with big libraries.
* Switching to the Artists tab is faster: song cache statuses are read with a single
  query, and the artist list is only rebuilt when the artists shown change. The
  artist's albums are no longer reloaded at all unless cached data, downloads or the
  current song changed, and an album's songs (and, offline, whether any of an artist's
  songs are downloaded) are loaded with a single query.
* "Go to album" no longer gives up scrolling to the album when replacing the albums
  shown in "All" mode moves the view before the album is laid out.
* Closing an album on the Albums tab animates again, instead of the albums below it
  jumping up at once. Closing no longer rebuilds all of the album tiles below it,
  which made the interface hang for a moment with many albums shown.
* Cover art on the Albums tab no longer flashes empty when opening or closing an
  album.

v0.14.3
========
This literally only exists because of this :

* I forgot to add centering to the seek bar in 0.14.2 ...

lol

v0.14.2
========

Version 0.14.1 was skipped because it proved to be hella unstable lol.
This release includes all changes since the v0.14.0 "release" commit (``25e4371``).

**Features**

* UPnP / DLNA renderers (network speakers, AV receivers, smart TVs, Kodi,
  gmediarender...) on the LAN appear alongside Chromecasts in the device menu.
  Supports playback, pause, seeking, volume, mute, cover art and song metadata.

  * By default, cached songs are served directly from this computer and other songs
    are relayed from the music server, avoiding HTTPS and connectivity problems on
    picky renderers. "Stream Songs Through This Computer" in Settings > UPnP / DLNA
    switches between this and direct streaming from the music server.
  * Unsupported song formats can be transcoded to MP3: the music server is asked
    first, with local ``ffmpeg`` transcoding as a fallback when it is installed.
  * UPnP discovery and its LAN server can be disabled independently of Chromecast
    support in Settings > Devices. The device button is hidden when both are off.

* Songs tab:

  * Inclusive minimum/maximum rating filters, combinable with text filters and
    presets. Unrated songs count as zero; "Any" leaves a bound unrestricted.
  * "Randomize song order" shuffles the filtered results. The order stays stable
    during ordinary refreshes and across restarts until randomized again; clicking
    a column header returns to normal sorting.

* Artists tab: case-insensitive name filtering and sorting by name (A-Z or Z-A) or
  album count (most or least first). Filtering and sorting work locally without
  fetching the artist list again, preserve navigation, and are saved across restarts.
* The "Add song(s) to playlist" menu is searchable and scrollable, with a height
  that fits the window. Typing filters playlist names, Enter chooses the first match,
  and an empty result shows "No matching playlists".
* Right-clicking the currently playing title in the player bar opens the same song
  menu as the play queue, including "Remove song from queue".
* The window remembers its size and maximized state, and restores within the current
  monitor's work area when moving to a smaller screen.
* Narrower header/player controls and separate filter/pagination rows allow
  split-screen windows at high display scaling. Hidden tabs no longer impose their
  minimum width on the active tab, and focusing search no longer forces a wider window.

  * Song title, album and artist information take priority over seek-bar width.
    The seek bar shrinks in narrow windows and expands to its normal preferred
    width when space allows.
  * In narrow windows, global search shrinks and shows "Search..." instead of
    "Search everything...". Wider windows restore the full label and normal search
    sizing, without clearing the query or running it again.
  * Playlists and Artists sidebars start at 200px and can be dragged narrower
    (about 160px, depending on the theme). Long names ellipsize, with full names
    available in tooltips. Playlist creation and artist filtering still fit.

**Bug Fixes**

* Fixed Albums "All" mode opening an album a batch away after scrolling and closing
  details. Closing now merges the two grids; tile activation uses album identity, and
  batch eviction commits its offsets before notifying selection changes.
* Fixed album scroll-position jumps when batches are dropped, selection of the first
  album in descending order, and pending album switches being lost or getting stuck
  during resizing or with animations disabled.
* Fixed the Playlists and Artists tabs forcing a half-width window wider once artwork
  loads. Detail actions now sit below the metadata rather than requiring a third
  horizontal column; artist biographies also wrap long unbroken text.
* Fixed drag-and-drop song reordering in the play queue and playlists on macOS 11
  and later, using a drag target that survives GDK's MIME-type handling.
* Song-rating completion and playlist-menu callbacks now update GTK on the main
  thread rather than executor threads.
* Settings and UI state are saved atomically, so an interrupted save does not leave
  a truncated configuration or state file. Automatic saves run every 30 seconds.
* macOS Cmd+Q, Dock Quit and logout now use the normal shutdown path that saves
  settings and the play queue. SIGTERM also triggers an orderly shutdown.
* Chromecast and UPnP LAN servers use a free port chosen by the OS instead of a fixed
  port, avoiding conflicts. The obsolete "LAN Server Port Number" setting is removed
  from existing configurations automatically.
* LAN streaming supports HTTP HEAD and byte-range requests, uses HTTP/1.1 and DLNA
  metadata for strict renderers, and selects the local address reachable by the
  playback device rather than assuming the default network route is appropriate.
* Chromecast local-file support is offered only while its LAN server is running;
  disabling local-file serving stops the server.

**Packaging and Documentation**

* ``ffmpeg`` is now recommended by Debian packages for local UPnP transcoding.
  UPnP discovery and control use SSDP and SOAP directly, without a new Python dependency.
* macOS packages use a dedicated application icon, rendered at all required sizes,
  and the local-network permission description now includes UPnP / DLNA discovery.
* Updated the README, screenshots link, feature overview and LAN playback settings
  documentation.

**Tests**

* Added UPnP discovery/playback and LAN serving/relay/transcoding tests, plus
  configuration-migration and player-manager coverage.
* Added regression tests for song rating/random filters, artist search/sorting,
  current-song context menus, narrow layouts, and album batch loading/selection,
  including discrete wheel scrolling, descending order and disabled animations.
* Added populated wide/narrow/wide resize tests for readable song metadata and
  compact search, plus loaded-artwork tab switching, sidebar dragging, long names
  and playlist creation in half-width windows.

v0.14.0
=======

**Dependency Changes:** On macOS, ``pyobjc-framework-MediaPlayer`` is used for the Now
Playing integration and the appearance check (bundled into the app, and installed into
``.venv`` by ``make venv``). It is optional everywhere else.

**Packaging Changes:**

* ``BUNDLE=2`` builds a fully self-contained package with PyInstaller: Python, GTK,
  PyGObject, libmpv (with ffmpeg) and the Python dependencies are all inside, only glibc,
  X11 and OpenGL come from the system. ``make freeze`` builds just the frozen app.
* ``make pkg`` builds a self-contained ``Sublime Music.app`` by default (``BUNDLE=0`` for
  a thin app using the Mac's own Python and GTK). The installer always installs into
  ``/Applications``.
* MacPorts is supported next to Homebrew for building on macOS. ``MACOS_PKGMGR=brew`` or
  ``MACOS_PKGMGR=macports`` picks one when both are installed (Homebrew by default);
  ``MACOS_PREFIX`` still overrides the prefix directly.
* The bundled Python dependencies are pinned in ``packaging/vendor-requirements.txt``;
  ``make vendor-lock`` refreshes them.
* ``make venv`` installs the app's dependencies into ``.venv`` itself (only PyGObject comes
  from the system), so removing distribution packages can't break ``make run`` or
  ``make test``.
* Build instructions moved from the README to ``BUILD.md``.

**Features**

* Albums tab:

  * Opening an album smoothly scrolls its cover art into the middle of the view.
  * Up to 100 albums per page, or "All", which shows 50 albums and loads more as you
    scroll (at most 200 at a time, so that big libraries stay somewhat responsive).
  * Starred albums show a small star next to their title.
  * Open albums have a star button for the album and a star column for each song.
  * Only the song that is playing is shown in bold in an open album's song list.
  * "Go to album" (from search and elsewhere) keeps the current sort unless their filtered
    (random, most played, starred, by year...) in which case it then switches to a
    sort that shows every album, chosen in Settings > Albums (recently added by default).
  * The default sort is now "recently added".

* Player bar:

  * A star button for the song that is playing.
  * The song's format and bit rate are shown under its title.
  * An info button shows all of the song's metadata (path, size, play count, dates...),
    and the values can be copied.
  * Clicking the progress bar or the volume slider actually jumps to where you clicked
    even on setups with weird window managers and goofy scaling solutions.
  

* Media keys:

  * On GNOME, Cinnamon and MATE the keyboard's media keys go to Sublime Music (grabbed
    through the settings daemon, again whenever its window gets focus) instead of to
    whichever app registered with MPRIS first.
  * On macOS, Sublime Music appears in Control Center / Now Playing and follows the
    media keys.

* Songs tab: the song that is playing is shown in bold, and rows are striped.
* "Play from here" queues a configurable number of songs (Settings > Play Queue) and
  shows how many.
* Chromecast support can be switched off completely in Settings > Devices (no device
  discovery, no LAN server, no device button).
* The "resume the play queue?" prompt hides itself after 5 seconds (configurable in
  Settings > Play Queue, 0 = never).
* The search popover is only as tall as its results, shows a hint before searching and
  "No results" for an empty search, and is as wide as the search bar + relative 50px.
* The settings popover scrolls when the window is too small to show all settings.
* macOS: the app follows the system's light/dark appearance (and that without stalling MPV).
* The window has the app's icon, and the taskbar matches it to its launcher (``StartupWMClass``)
* libmpv's warnings and errors (audio underruns, decode errors...) now show in the app log.

**Bug Fixes**

* Space, Home and End work in every text field (the Songs tab's search box, for one)
  instead of controlling playback.
* Fixed most large albums sometimes showing their songs out of order until one was clicked
  (multi-disc albums are now always sorted by disc and track).
    * Still happens occasionally for some random albums with weird metadata.
* The play/pause button is now actually round ... with its icon centred.
* Fixed ``gdk_pixbuf_composite`` warnings, and the play queue not marking the playing
  song, for songs with non-square cover art.
* The apps connection status is right from the start instead of showing offline until the
  first background ping.
* macOS: fixed the Chromecast LAN server and the background server ping, and the time
  labels no longer jitter as the seconds change.
* Chromecast: works with pychromecast 9 to 14 (listener registration and mute state),
  stops device discovery on quit, and logs launch and load errors.
* Fixed an error building the settings menu for number player settings (such as the
  Chromecast LAN port).
* Repeated searches for the same text are not run again; clearing the search clears the
  results.

**Performance**

* Cover art in the Albums tab and spinner animations are processed off the main thread,
  so scrolling doesn't stutter while albums are added.

**Notes**

* Note on Chromecast fixes : I (crt0512) personally dont have any Chromecast devices at home,
  testing was done at my workplace where we do have them, forgot to take screenshots/pictures,
  might make them someday.
* There might be a bunch of stuff I forgot because my "Versioning" and "Commit Messages"
  are total trash tbh.

v0.13.0
=======

This is the first release of the *Sublime Music (Plus)* fork, made after upstream
reached end of maintenance.

**Python Version Requirements:** Python 3.10 or later, tested with 3.13.

**Dependency Changes:** ``deepdiff`` and ``Levenshtein`` are no longer dependencies.

**Packaging Changes:** 

The project is now built with a ``Makefile`` in the repository root (``make deb``, ``make install``, ``make uninstall``, ``make build``, ``make pkg``).
Packages bundle the pure-Python dependencies by default; set ``BUNDLE=0`` for a thin package that uses the distribution's Python packages. 
The athodeNix flake, pre-commit, GitHub Actions and pip-tools lock files are gone.

**Features**

* Songs tab: the whole library in one sortable, filterable table with presets, configurable columns, star/rating in the table, a Sync button, and optional timed auto-sync (Settings > Song Library).
* Play queue: a "Clear Queue" button, and an optional confirmation (replace / add / cancel) when playing over a queue longer than a configurable size (Settings > Play Queue).
* Albums tab: switching albums animates the details closed and open again.

**Bug Fixes**

* Fixed a ``RecursionError`` flood from ``deepdiff`` with modern PyGObject.
* Fixed playback with mpv 0.38 and later (``loadfile`` arguments).
* Fixed ``python -m sublime_music`` doing nothing.
* Fixed downloads racing on servers where a song and its cover art share an id, and partial files being left behind after failed downloads.
* Fixed error pages, empty responses and other non-images being cached as cover art.
* Fixed the artist index deleting artists that songs and albums still refer to.
* Fixed album details crashing on albums with an untagged track.
* Large speed-ups in the Albums, Artists and Browse tabs (bulk cache ingestion, fewer widget rebuilds).

v0.12.0
=======

**Python Version Requirements:** This release requires Python 3.10 or later.

**Dependency Changes:** ``bottle`` and ``pychromecast`` are now required
dependencies.

**Packaging Changes:** I have switched away from Poetry to Flit+pip-tools. This
means that there is now a ``requirements.txt`` file that can be used to install
Sublime Music. The dependencies are listed in the ``pyproject.toml`` file, but
running it does not require the exact versions specified in that file, so it
should be easier for distribution package managers to package the project.

* Sort songs by track number in the Browse tab. Contributed by @jordannewport.
* The ``salt_auth`` method is automatically disabled when using Ampache.
  Contribtued by @BenjaminSchaaf.
* Added basic Gapless Playback support for mpv. Contributed by @t11230.
* Added Ctrl-Q keyboard shortcut to quit application. Contributed by
  @buckmelanoma.
* Added the ability to rate songs. Contributed by @LoveIsGrief and @cquike.

**Bug Fixes**

* Fixed a bug with updating the playlist song list. Contributed by @TheBlueMatt.
* Fixed a bug where using unsupported playlist sort methods via DBUS would cause
  an exception. Contributed by @cquike.
* Fixed deepdiff comparison of GObjects. Contributed by @cquike. (#340)
* Fixed deepdiff failure with dataclasses under Python 3.11. Contributed by
  @baldurmen. (#346)

**Internal Changes**

* The ``fuzzywuzzy`` project is now called ``thefuzz``. Contributed by
  @edwardbetts.
* Migrated to GitHub and updated the CI to use GitHub Actions.
* Added a pre-commit configuration file for enforcing proper formatting at
  commit-time.
* Converted the Nix shell to a flake.
* Moved documentation to docs.sublimemusic.app.
* Allowed line lengths of 100 characters.

v0.11.16
========

* Bug fix release: fixed a regression caused by the "fix" in v0.11.15.

v0.11.15
========

* Bug fix release: fixed another issue with adding a new music source. (#325)

v0.11.14
========

* Bug fix release: fixed issue with adding a new music source. Thanks to @wangd2
  for the contribution. (#320, !68)

v0.11.13
========

* Updated requirement for ``bleach`` dependency to ``>=3.3.0`` to allow for
  compatibility with the ``4.0.0`` release
* Implemented logic to automatically fall back to http protocol when https
  failed. Thanks to @thelostpolaris for the contribution. (#302)

**Deprecations**

* Official Flatpak support has been dropped (#309)

v0.11.12
========

**Dependency bumps** (attention: package maintainers):

* ``bleach``: ``^3.2.1 -> ^3.3.0``
* ``keyring``: ``^21.4.0 -> ^23.0.0``
* ``pychromecast``: ``^7.3.0 -> ^9.1.1``

**Bug Fixes**

* Fixed some bugs with Chromecast active device highlighting. (#274)

**Documentation**

* A man page has been added and is installed via the Arch package. Thanks to
  @baldurmen for the contribution.

**Code Health and Infrastructure**

* Converted to ``poetry-core``. Thanks to @SuperSandro2000 for the contribution.
* Converted to use ``bleach`` for all HTML sanitization tasks. (#276)

v0.11.11
========

**Bug Fixes**

* Fixed some issues for Ampache compatibility. Thanks to @BenjaminSchaaf for the
  contribution. (#272)
* Improved compatibility with the MPRIS DBUS spec. Thanks to @esiqveland for the
  contribution.
* Fixed a few bugs with ignored articles.
* Fixed GI import warning. Thanks to @baldurmen for the contribution.
* Fixed issues related to the new year.

**Documentation**

* Improved NixOS docs.

**Infrastructure**

* Convert entirely over to ``poetry`` from ``setuptools`` for building and
  deploying and updated the documentation accordingly.
* Add a custom check to ensure that the version in ``pyproject.toml`` matches
  with the other instances of the version.
* Converted to using the ``flatpak-poetry-generator`` instead of the
  ``flatpak-pip-generator`` for Flatpak builds. Thanks to @BenjaminSchaaf for
  the contribution.
* Improvements to the sourcehut build pipelines.
* Improvements to the shell.nix for development.

v0.11.10
========

* Added the ability to use Salt Authentication. Thanks to @acompagno for the
  contribution!
* Fixed issue where the Flatpak couldn't respond to media keys due to a DBus
  name mismatch.
* Fixed bug where song titles were escaped incorrectly in the album songs view.
  Thanks to @edwargix for the contribution!

**Infrastructure**

* Added a ``shell.nix`` file
* Use the built-in Nix shell handling in direnv for making the development
  environment more deterministic.
* The Flatpak is saved on as an asset on each sourcehut build.

v0.11.9
=======

**The wait is over!** Thanks to help from jlanda_, the **Flatpak** is back!  The
Flatpak requires ``org.gnome.SDK//3.38`` and ``org.gnome.Platform//3.38`` to be
installed on your system.

.. _jlanda: https://gitlab.com/jlanda

**Bug Fixes**

* Fixed regressions with Chromecast playback.

**Infrastructure**

* Switched from Pipenv to Poetry because Poetry is so much faster.
* Added a ``.envrc`` file for direnv users.
* Started migrating from GitLab to sr.ht due to usability regressions in GitLab.
* **Package name change:** The package name is now ``sublime_music`` instead of
  ``sublime``.

v0.11.8
=======

**Bug Fixes**

* Fixed regression where you couldn't delete playlists.
* Added loading indicator to the play queue when using the load play queue
  button. (#130)

v0.11.7
=======

**Bug Fixes**

* Fixed issue where songs in the playlist list would stay selected even after
  their downloads were deleted when in Offline Mode. (#221)
* Fixed issue where the playlist image would continually load if the playlist
  refresh failed.

**Distro Packages**

* Sublime Music is now in Debian Testing:
  https://packages.debian.org/bullseye/sublime-music
* Sublime Music is in NixOS Unstable:
  https://nixos.org/nixos/packages.html?attr=sublime-music&channel=nixpkgs-unstable&query=sublime-music
  (thanks to @albakham)
* Package maintainers now have the option to move the following directories to
  ``/usr/share/sublime-music``: ``adapters/icons``, ``adapters/images``,
  ``adapters/subsonic/icons``, ``dbus/mpris_specs/``, ``ui/icons/``, and
  ``ui/images/``. Sublime Music will look first in the directory where the
  ``sublime/__init__.py`` file is installed for those files, and then fall back
  to ``/usr/share/sublime-music`` for finding those files. (#179)

v0.11.6
=======

**Bug Fixes**

* Fixes more bugs with search not working in certain situations. (#253)

v0.11.5
=======

**Bug Fixes**

* Fixes more bugs with search not working in certain situations. (#253)

v0.11.4
=======

Improved the way that the version is retrieved for building the documentation to
make it easier to package for the AUR.

v0.11.2
=======

**Bug Fixes**

* Fixes bug where search didn't work in certain situations. (#253)
* Fixed bug when you deleted a song and then re-downloaded it.
* Fixed issue where all of the next N songs started downloading at once instead
  of one at a time when prefetching songs for the play queue.
* Improved performance of the searching for songs in the playlist list. (#28)

v0.11.1
=======

**Feature Improvements**

* Albums are sorted by year on the Artists detail view. (Contributed by
  @sentriz.)
* If the server doesn't support it, the Load Play Queue button on the Play Queue
  popup is now hidden. (#203)
* If the server doesn't support them, the "by year" and "by genre" sort options
  on the Albums tab are disabled. (#203)
* The app ID has been changed from ``com.sumnerevans.SublimeMusic`` to
  ``app.sublimemusic.SublimeMusic``. (#170)
* Better errors are shown on the Configure Provider dialog when there are SSL
  errors connecting to the Subsonic server. (#236)
* Playlists are prefetched on server connect to avoid lots of cache miss errors
  on the DBus diffing.

**Bug Fixes**

* Fixed issue where users couldn't log in to LMS due to Sublime Music always
  sending version number "1.15.0" instead of figuring out what version of the
  API the server actually reports.
* Fixed issue where edits to the music provider configurations were applied even
  if ESC was pressed. (#247)
* Fixed issue where pressing next/previous would start playing even if the
  player was paused. (#131)
* Fixed issue where using DBUS to go next/previous ignored when no song was
  playing. (#185)

**Under the Hood**

* Improved the API for getting song URIs from the adapters.

v0.11.0
=======

.. note::

   This version does not have a Flatpak due to issues getting Python 3.8 working
   within the Flatpak environment. See `Issue #218
   <https://gitlab.com/sumner/sublime-music/-/issues/218_>`_

**New Website:** Sublime Music has a website! https://sublimemusic.app

**Distro Packages**

* Sublime Music is now available in Debian Unstable, and hopefully soon in
  Debian Testing.
* *For package maintainers:*

  The following dependencies were added:

  * ``semver``

  The following dependencies were removed:

  * ``pyyaml``

  The following dependencies are now optional:

  * ``pychromecast``
  * ``bottle``

**Feature Improvements**

* Player settings now get applied immediately, rather than after restarting
  Sublime Music.
* Getting the list of Chromecasts for the Device popup now happens much faster.

**Bug Fixes**

* Loading the play queue from the server is now more reliable and works properly
  with Gonic. (Contributed by @sentriz.)
* *Fixed Regression*: The load play queue button in the play queue popup works
  again.
* Caching behavior has been greatly improved.
* The Subsonic adapter disables saving and loading the play queue if the server
  doesn't implement the Subsonic API v1.12.0.

**Under the Hood**

* The API for players has been greatly improved and is now actually documented
  which will enable more player types in the future. Additionally, a Player
  Manager has been put in between the core logic of the app and the player logic
  which will help facilitate easier API transitions in the future.

v0.10.3
=======

This is a hotfix release. I forgot to add the Subsonic logo resources to
``setup.py``. All of the interesting updates happened in `v0.10.2`_.

.. _v0.10.2: https://gitlab.com/sublime-music/sublime-music/-/releases/v0.10.2

v0.10.2
=======

.. note::

   This version does not have a Flatpak due to issues getting Python 3.8 working
   within the Flatpak environment. See `Issue #218
   <https://gitlab.com/sublime-music/sublime-music/-/issues/218_>`_

.. warning::

   This version is not compatible with any previous versions. If you have run a
   previous version of Sublime Music, please delete your cache (likely in
   ``~/.local/share/sublime-music``) and your existing configuration (likely in
   ``~/.config/sublime-music``) and re-run Sublime Music to restart the
   configuration process.

Features
--------

**Improvements to configuring Music Sources**

* The mechanism for adding new *Music Sources* (the *Server* nomenclature has)
  been dropped in favor of the more generic *Music Source*) has been totally
  revamped. It now is a multi-stage dialog that will (in the future) allow you
  to connect to more than just Subsonic-compatible servers.
* The configuration form for Subsonic is no longer just a massive list of
  options. Instead, there is an "Advanced Settings" section that is collapsed by
  default.
* The configuration dialog automatically checks if you can connect to the server
  and shows you any errors which means there is no need to click "Test
  Connection to Server" any more!
* Adding and removing music sources is now done directly in the server popup
  (see below for details).

**Offline Mode**

* You can enable *Offline Mode* from the server menu.
* Features that require network access are disabled in offline mode.
* You can still browse anything that is already cached offline.

**Albums Tab Improvements**

* The Albums tab is now paginated with configurable page sizes.
* You can sort the Albums tab ascending or descending.
* Opening an closing an album on the Albums tab now has a nice animation and the
  album details panel is visually inset.
* The "Go to Album" functionality from the context menu is much more reliable.
* The album results can now be served from the cache much more often meaning
  less latency when trying to load albums (this is a byproduct of the Offline
  Mode work).

**Player Controls**

* The amount of the song that is cached is now shown while streaming a song.
* The notification for resuming a play queue is now a non-modal notification
  that pops up right above the player controls.

**New Icons**

* The Devices button now uses the Chromecast logo. It uses a different icon
  depending on whether or not you are playing on a Chromecast.
* Custom icons for "Add to play queue", and "Play next" buttons. Thanks to
  `@samsartor`_ for contributing the SVGs!
* A new icon for indicating the connection state to the Subsonic server.
  Contributed by `@samsartor`_.
* A new icon for that data wasn't able to be loaded due to being offline.
  Contributed by `@samsartor`_.

.. _@samsartor: https://gitlab.com/samsartor

**Application Menus**

* **Settings**

  * Settings are now in the popup under the gear icon rather than in a separate
    popup window.

* **Downloads**

  * A new Downloads popup shows the currently downloading songs.
  * You can now cancel song downloads and retry failed downloads.
  * You can now clear the cache (either the entire cache or just the song files)
    via options in the Downloads popup.

* **Server**

  * A new Server popup shows the connection state to the server in both the icon
    and the popup.
  * You can enable *Offline Mode* from this menu.
  * You can edit the current music source's configuration, switch to a different
    music source, or add a whole new music source via this menu.

**Other Features**

* You can now collapse the Artist details and the Playlist details so that you
  have more room to view the actual content.

Under The Hood
--------------

This release has a ton of under-the-hood changes to make things more robust
and performant.

* The cache is now stored in a SQLite database.
* The cache and configuration no longer get corrupted when Sublime Music fails
  to write to disk due to errors.
* A generic `Adapter API`_ has been created which means that Sublime Music is no
  longer reliant on Subsonic. This means that in the future, more backends can
  be added.

.. _Adapter API: https://sublime-music.gitlab.io/sublime-music/adapter-api.html

v0.9.2
======

* **Flatpak support is back!** After resolving a build error that's been
  plaguing us since **v0.8.9**, we once again have a Flatpak build!

  The Flatpak now also exports a ``.desktop`` file and an AppStream manifest
  file.

* The ``keyring`` dependency is now optional.
* The ``.desktop`` file doesn't hard-code the exec path anymore.

v0.9.1
======

* **macOS Support Alpha:** support for macOS is now in alpha. There is very
  little documentation, and quite a few hacks, but core functionality works.
* Sublime Music is more resilient to certain libraries or functionalities not
  existing on the system. (Namely libnotify, NetworkManager, and DBus)
* Sublime Music now prompts you to confirm you actually want to delete the
  playlist. (#81)
* Playlist and Artist info now scroll with the rest of the content which makes
  Sublime Music usable on smaller screens. (#152)
* Worked with deluan_ to support the Navidrome_ server.

* **Bug Fixes**

  * Sublime Music no longer explodes when you say "don't save password" in your
    keyring notification popup.
  * The ``NM`` library is used instead of the deprecated ``NetworkManager`` and
    ``NMClient``. (Contributed by @anarcat.)
  * Sublime Music will crash less often due to missing dependencies.
  * Fixed some bugs where the state of the application wouldn't update when you
    deleted/downloaded songs from certain parts of the application.

.. _deluan: https://www.deluan.com/
.. _Navidrome: https://www.navidrome.org/

v0.9.0
======

This is the first ``v0.9.*`` release. I've decided to bump the minor version,
since this is the first release where I feel that all core functionality works.
All of the releases in the ``v0.9.*`` series will build towards the ``v1.0.0``
release.

* New logo that isn't total garbage. By mountdesign_ on Fiverr_. (#110)
* Cover art for a given album is now only stored once at high resolution and
  scaled whenever used.
* The shuffle and repeat buttons are now toggle buttons, and no longer rely on
  the icon theme to provide context as to whether they are activated or not.
  (#125)
* Added support for Replay Gain option which is available from the Application
  Settings dialog. (#137)
* All of the buttons that are only icons now have tooltips describing what they
  do.

* **Bug Fixes**

  * The year inputs on the Albums tab no longer allow for non-numeric inputs,
    and are generally way less janky. (#123)
  * When dealing with track covers, the ``song.coverArt`` property is used
    instead of the ``song.id``. (Contributed by @sentriz.)
  * The Albums tab no longer loads infinitely when there are more than 500
    albums in the results. (Contributed by @sentriz.)
  * The Albums tab doesn't flicker every single time an ``update`` is called
    from the top level. (#114)
  * Fixed issue with setting the title of the "Edit/Add Server" dialog.

* **Infrastructure**

  * Enabled a bunch of flake8 linter extensions including:

    * Enforcing using type hints on all function declarations.
    * Enforcing no ``print`` statements via flake8 instead of my janky script.
    * Enforcing no use of ``%`` style string formatting.

    These changes resulted in a *lot* of code cleanup.

.. _mountdesign: https://www.fiverr.com/mountdesign
.. _Fiverr: https://www.fiverr.com

v0.8.13
=======

**Hotfix Release**: the previous release had a few major bugs which are
show-stoppers. This release fixes them.

* **Bug Fixes**

  * Fixed issue where Browse didn't work the first time you opened the app to
    that tab.
  * Fixed issue where refresh didn't work on the Artists tab.
  * Fixed issue displaying with incorrectly sized cover art in the player
    controls.

* **Infrastructure**

  * All TODOs in the code must now have corresponding issues.

v0.8.12
=======

:Milestone: Beta 3

* When album cover art is not provided by the server, a default album art image
  is used (Contributed by @sentriz.)
* **New Setting**: *Serve locally cached files over the LAN to Chromecast
  devices*: If checked, a local server will be started on your computer which
  will serve your locally cached music files to the Chromecast. If not checked,
  the Chromecast will always stream from the server.
* When serving local files, the internal server now only exposes one song at a
  time via a token and the song's token is randomized.
* The *Sync enabled* setting was renamed to *Play queue sync enabled*.

* **Bug Fixes**

  * Fixed issue where the UI was still in a "Playing" state after removing all
    songs from the play queue.
  * Fixed a multitude of problems where the wrong data would load if you quickly
    move around between cached and un-cached information.
  * When you use the Google Home app to cause the device that Sublime is using
    to "Stop Casting", Sublime now shows as paused.
  * The Chromecast device list are only requested after the first time you click
    on the Devices button.
  * Seeking now works with the mouse and keyboard.

* **Documentation**

  * Updated the CONTRIBUTING document to the current state of the Sublime Music
    codebase.
  * Added documentation for all of the settings available in Sublime Music.

* **Infrastructure**

  * Fixed logo build step.
  * Moved ``player`` module to root instead of being under ``ui.common``.

v0.8.11
=======

* Added a logo. It's pretty bad, but it's something.
* Added a ``.desktop`` file for the app.
* Standardized the way that command line parameters are handled to use Python's
  ``argparse`` instead of the GTK argument parsing.

* **Infrastructure**

  * Added build step for logo at various different sizes.

v0.8.10
=======

* Converted to use use ``logging`` instead of ``print`` statements. Log file and
  level configurable using the ``-l|--logfile`` and ``-m|--loglevel``
  parameters.
* Added busy-wait on Chromecast retrieval when already getting Chromecasts.

* **Bug Fix:** Sublime Music no longer crashes when selecting a server for the
  first time.

* **Documentation**

  * Added automated documentation of the ``sublime`` Python module using Sphinx
    and automated parameter documentation using ``sphinx-autodoc-typehints``.
  * Started documenting more of the classes including type hints.
  * Added some screenshots.

* **Infrastructure**

  * Auto-deploy of documentation to GitLab Pages:
    https://sublime-music.gitlab.io/sublime-music.
  * Code coverage report now available for latest ``master`` at
    https://sublime-music.gitlab.io/sublime-music/htmlcov.
  * Lint step also disallows ``print()`` statements in code.

v0.8.9
======

**Note:** this release does not have Flatpak support due to a dependency issue
that I haven't been able to crack. Please install from PyPi or the AUR. (If you
are a Flatpak expert, I would greatly appreciate help fixing the issue. See
#79.)

* Global Search

  * Search for and go to Songs, Artists, Albums, and Playlists.
  * Works online and offline (when online, the search results from the server
    are included).
  * Uses a fuzzy matching algorithm for ranking results.

* Browse by filesystem structure via the "Browse" tab.

* Passwords are now stored in the system keyring rather than in plain text.

  **Note:** You will have to re-enter your password in the *Configure Servers*
  dialog to make Sublime Music successfully connect to your server again.

* The play queue now behaves properly when there are many instances of the same
  song in the play queue.

* The play queue can now be reordered, and songs can be added and removed from
  it. Right click also works on the play queue.

* The Local Network SSID and Local Network Address settings now actually work.
  It only checks the SSID on startup or new server connect for now.

* ``CacheManager`` now returns RAM results immediately instead of using a
  future. This means it returns data faster to the UI if it's already cached.

* **Bug Fixes:**

  * Pressing ESC on the Playlist edit dialog no longer deletes the playlist.
  * DBus functions no longer block on `CacheManager` results which was causing
    long startup times.

* **Infrastructure**:

  * Added a ``Pipfile`` and made the CI/CD build use it for testing.
  * Upgraded the Flatpak dependencies on ``org.gnome.Platform`` and
    ``org.gnome.Sdk`` to ``3.34`` which allows us to have much faster Flatpak
    build times.
  * Added ``mypy`` tests to the build process.

v0.8.8
======

* Removed the ``gobject`` dependency from ``setup.py`` which hopefully fixes the
  issue with AUR installs.
* Don't scrobble songs until 5 seconds into the song.
* Added "Play All" and "Shuffle All" to the Artists view.
* Don't load the device list every single time the Devices button is pressed.
* Indicator for the currently active device in the Devices list.
* **Bug Fixes:**

  * Fixed a few of the icons.

v0.8.7
======

* **Flatpak support!** Everything works with Flatpak now, and the Flatpak is
  configured to use the local ``XDG`` directories.
* Switch between multiple Subsonic API compliant servers.
* Fixed a few of the icons to make them use the ``-symbolic`` version.
* Infrastructure:

  * Automatically cut a release when a ``v*`` tag is present. (This creates a
    PyPi release and a new release in the Releases tab.)
  * Protected the ``v*`` tag so that only maintainers can deploy releases.

v0.8.6
======

* Pre-beta release
* First release to be released to the AUR
* Everything is more or less working. Most of the main user flows are fully
  supported.
* Browse songs using Album, Artist, and Playlist views.
* Connect to a Subsonic API compliant server.
* Play music through Chromecasts on the same LAN.
* DBus MPRIS interface integration for controlling Sublime Music via
  ``playerctl``, ``i3status-rust``, KDE Connect, and other DBus MPRIS clients.
* Play queue.
* Create/delete/edit Playlists.
* Cache songs for offline listening.
