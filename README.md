# dynamic-island

A dynamic island for this laptop: a black pill at the top center of the main screen.

- **Normal:** time and battery, the current song while music plays, or a running timer.
- **Mouse over it:** four tabs.
  - **Music:** cover, current lyric, seek bar, shuffle, previous, play, next, repeat, volume and mute.
  - **Tools:** date, processor and memory use, timers, brightness and volume.
  - **Sound:** volume of up to five apps (click a name to mute it) and the microphone switch.
  - **Apps:** screenshot, lock, dark or light mode, and your favorite apps.
- **Colors:** the glow and sliders take their color from the album cover.
- **Mouse wheel on it:** volume.
- **Notifications:** new Windows notifications pop out. Click one to open its app.
- **Circles beside it:** orange while an app uses the microphone, green for the camera, red when the microphone is muted. Click the microphone to mute or unmute it.
- **Pop-ups:** volume, charger, low battery (20% and 10%), Caps Lock, new speakers or headphones, timer finished.
- **Right-click:** open with Windows, shrink over maximized windows, lyrics on or off, notifications on or off, choose apps, hide for 10 minutes, quit.

It hides in full-screen games and videos, dims when idle and moves a few pixels now and then to protect the OLED screen.

## Anghami

Anghami does not tell Windows what it plays, so the island reads the song from its window title and uses the media keys for play, next and previous. That means no cover, seek bar, shuffle or repeat. Lyrics start with the next song after the island first sees Anghami, and go out of step if you jump inside a song in Anghami.

## Favorite apps

Put up to 16 shortcuts in the `apps` folder (right-click the island, then **Choose apps...**).

## Privacy

- Lyrics: the title, artist and length of songs from music apps (Spotify, Anghami, iTunes, Apple Music, Media Player, Tidal, Deezer) are sent to lrclib.net. Browser videos are never looked up. Turn it off with **Show lyrics**.
- Notifications stay on this laptop. Their text is not saved or logged.

## Setup

```powershell
cd "E:\Claude Projects\dynamic-island"
py -3.14 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

## Run

Double-click the `Dynamic Island` shortcut in this folder (it is only on this laptop, not on GitHub), or:

```powershell
& "E:\Claude Projects\dynamic-island\.venv\Scripts\pythonw.exe" "E:\Claude Projects\dynamic-island\island.py"
```

## Open with Windows

```powershell
& "E:\Claude Projects\dynamic-island\.venv\Scripts\python.exe" "E:\Claude Projects\dynamic-island\island.py" --startup on
```

Use `--startup off` to stop that, or the right-click menu.

## Test

```powershell
cd "E:\Claude Projects\dynamic-island"
.\.venv\Scripts\python.exe -m unittest
.\.venv\Scripts\python.exe preview.py
```

`preview.py` draws every shape into `preview.png`. Problems are written to `island.log`.
