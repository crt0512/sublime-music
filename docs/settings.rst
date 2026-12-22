Settings
########

There are many settings available in Sublime Music. Some are application-wide
settings while others are are configurable on a per-music-provider basis.

Application Settings
--------------------

The following settings can be changed for the entire application. They can be
accessed via "Settings..." in the menu of the music provider button in the header,
which opens them in a window of their own.

Enable Song Notifications : (``bool``)
    If toggled on, a notification will be shown whenever a new song starts to
    play. The notification will contain the title, artist name, album name, and
    cover art of the song.

Allow MPRIS to Focus the Window : (``bool``, default off)
    Allows desktop media controls to bring Sublime Music to the foreground through
    MPRIS. When off, MPRIS reports that raising the window is unavailable and ignores
    raise requests. Playback controls still work.

Always Take the Media Keys : (``bool``, default off)
    On GNOME, Cinnamon and MATE: makes the keyboard's media keys (play/pause, next,
    previous...) always control Sublime Music while it runs, even when another player
    is in use. When off, the desktop decides which player gets the keys, as it does for
    every other player. Use it if the keys end up at an application which plays nothing.

Songs per Request When Syncing : (``int``, default 100)
    How many songs a sync of the song library (the Songs tab) asks the server for at
    a time. The progress counts up in these steps: fewer songs per request show
    progress more often, but the whole sync takes longer.

Parallel Requests When Syncing : (``int``, default 4)
    How many of those requests are sent to the server at a time. More make the sync
    faster, as far as the server keeps up; 1 asks for one page after the other.

Replay Gain : (Disabled | Track | Album)
    Configures the replay gain setting for the MPV player. You can disable this
    setting, or configure it to work on a track or album basis.

Serve Local Files to Chromecasts on the LAN : (``bool``)
    If checked, a local server will be started on your computer which will serve
    your locally cached music files to the Chromecast. If not checked, the
    Chromecast will always stream from the server.
    If you are having trouble playing on your Chromecast, try disabling this
    feature.

Enable Chromecast / Enable UPnP / DLNA : (``bool``)
    Whether to look for Chromecasts, resp. UPnP / DLNA renderers (network
    speakers, AV receivers, TVs, Kodi...), on the LAN. Switching one off also
    stops its LAN server and hides its settings. The device button in the
    player bar is hidden when both are off.

Stream Songs Through This Computer : (``bool``, default on)
    If on, UPnP / DLNA renderers get every song from Sublime Music: locally
    cached songs directly, and the others relayed from the music server. The
    renderer then only ever talks plain HTTP to a machine on its own network,
    which spares it HTTPS, VPNs and whatever else it may not cope with (many
    renderers are picky about what they will fetch). If off, the renderer
    streams everything from the music server directly.

    Songs in a format the renderer can't play (it says which it plays, and is
    believed when it refuses or immediately stops one) are transcoded to MP3:
    the music server is asked to, and if it doesn't, Sublime Music does it with
    ``ffmpeg`` (when it is installed), which takes a few seconds before the
    song starts.

The LAN servers listen on a free port picked by the operating system each time
Sublime Music starts; there is nothing to configure. If a firewall sits between
Sublime Music and the devices, it has to let the devices reach this computer.

Allow Song Downloads : (``bool``)
    If toggled on, this will allow songs to be downloaded and cached locally.

When Streaming, Also Download Song : (``bool``)
    If toggled on, when a song is streamed, it will also be downloaded. Once the
    download is complete, Sublime Music will stop streaming and switch to the
    downloaded version (if playing locally with MPV).

Number of Songs to Prefetch : (``int``)
    If the next :math:`n` songs in the play queue are not already downloaded,
    they will be downloaded.

Maximum Concurrent Downloads : (``int``)
    Specifies the maximum number of songs that should be downloaded at the same
    time.

Now Playing Settings
--------------------

The "Now Playing" page of the settings window is about the Now Playing view (the one
which slides up when the cover in the player controls is clicked). The button at the
bottom of the page sets all of it back to the defaults.

Size: Cover / Text : (50% to 200%, default 100%)
    How big the cover and the text about the song (its title and what is under it)
    are, on top of growing with the window. The cover only grows as far as it fits.

Song Details: Artist / Album / Year / File Format / Bit Rate : (``bool``, default on)
    What is shown about the song under its title.

Text Size : (Small | Normal | Large | Huge)
    The size of the lyrics.

Enlarge the Line Being Sung : (``bool``, default on)
    Whether the line of synced lyrics which is being sung grows. When off, it is only
    bold.

Scroll Lyrics Without Times Along : (``bool``, default on)
    Lyrics which don't say when each line is sung scroll with the progress of the
    song.

Songs Without Lyrics Move to the Middle : (``bool``, default on)
    On the Lyrics page, the song slides to the middle of the view while it has no
    lyrics, and back to the side when the next one has them.

Show a Visualizer / Kind : (``bool``, default off / Bars | Mirrored Bars | Blocks | Wave | Aurora)
    A visualizer of the music under the song (Aurora: soft lights behind the whole
    view). Only for playback on this computer.
    Also switched by the button at the top of the Now Playing view.

Sensitivity : (25% to 300%, default 100%)
    How strongly the visualizers react to the music.

Frames per Second (at Most) : (10 to 360, default 60)
    How often the visualizers and the moving cover move. Fewer take less processor
    time; more than the screen shows makes no difference.

Colourful : (``bool``, default on)
    When off, the visualizers behind the view (Aurora and the resource-heavy scenes)
    only use the colour of the theme.

Enable Resource-Heavy Visualizers : (``bool``, default off)
    Adds the kinds drawn along the bottom edge of the view and more of the ones drawn
    behind all of it (Cover Ring, Ripples, Bubbles, Warp Speed, Confetti), and
    lets the cover move with the music. These take more processor time while the
    Now Playing view is open (up to about twice as much as the others).

The Cover Ring : turns / is open under the cover / is mirrored / bands / drawn as / cover moved down
    How the Cover Ring looks: whether it turns, whether it leaves a gap where the
    title of the song is, whether both of its sides are alike, how many bands it
    shows (the ones beyond those which are measured are filled in between them),
    whether it is drawn as rays, a wave or dots, and how far the cover moves down to
    make room for the top of the ring.

Moving Cover : (``bool``, default off; Pulse and Shake With the Bass | Pulse and Shake With the Volume | Bounce to the Beat)
    The cover moves with the music: it pulses with how loud the bass (or all of the
    music) is and shakes when it gets intense, or bounces to the beats it finds. Bounciness (0% to 300%)
    is how far it shrinks and grows, Shake Sensitivity (0% to 300%) how readily it
    shakes (0 never). Needs the resource-heavy visualizers enabled; also switched by
    the button at the top of the Now Playing view.

Playlist Sorting and Refresh
----------------------------

The dropdown above the playlists sorts them by name, creation date, or modification
date, in either direction. The choice is remembered per music provider. Playlists
without a date are placed last when sorting by that date.

The refresh button above the list refreshes the playlist list and the selected
playlist's contents. Other playlists' cached contents are marked stale and fetched
again when opened; their cached songs remain available offline.

Music Provider Settings
-----------------------

Each server has the following configuration options:

Music Provider Name : (``string``)
    The friendly name of this server which is used throughout the UI to
    differentiate music providers.

Subsonic Music Provider Settings
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

The following settings are configurable when using Subsonic as the music
provider.

Server Address : (URI)
    The URI of the Subsonic-API-compliant server (specify the server root, do
    not include ``/api`` or any other suffix). If you don't include ``https://``
    at the front o

Username : (``string``)
    The username to login as.

Password : (``string``)
    The password to login with. Sublime Music will attempt to store it in the
    system keyring, but fall back to storing it in plaintext in the
    configuration.

Verify Certificate : (``bool``, default ``True``)
    Whether or not to verify the SSL certificate of the server.

    .. danger::

       Only turn this off if you are *absolutely certain* that your connection
       to your server is secure. One reasons this may be necessary is if you
       have a self-signed certificate.

Sync Play Queue : (``bool``, default ``True``)
    If on, Sublime Music will periodically save the play queue state so that you
    can resume on other devices.

    .. admonition:: Details

       Sublime Music will synchronise the play queue and song progress to the
       server every 15 seconds while playing a song. It will also sync whenever
       a song is is paused/played, or when the play queue is edited, and
       whenever a new song is started.

Local Network SSID : (``string``)
    If Sublime Music is connected to the given SSID, the Local Network Address
    will be used instead of the Server address when making network requests.

    .. admonition:: Details

       If this SSID is active (as reported by NetworkManager), then the *Local
       network address* will be used to connect to the Subsonic-API-compliant
       server instead of the *Server address*.

       This is useful if your internet provider does not allow you to connect to
       your internal network using the external IP of your network.

Local Network Address : (``string``)
    See *Local network SSID*
