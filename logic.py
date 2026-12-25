"""Decisions the island makes. No Windows or Qt code here, so it is easy to test."""
import colorsys
import re
from bisect import bisect_right

LOW_LEVELS = (20, 10)

WS_CAPTION = 0x00C00000
WS_THICKFRAME = 0x00040000
SHELL_CLASSES = {"Progman", "WorkerW", "Shell_TrayWnd", "XamlExplorerHostIslandWindow"}


PAGES = {"music": "player", "tools": "info", "sound": "sound", "apps": "apps"}


def choose_state(page, playing, toast, compact, lyrics=False):
    """Which shape the island should have. page is None unless the mouse is on it."""
    if page:
        return PAGES[page]
    if toast:
        return "note" if toast[0] == "note" else "toast"
    if compact:
        return "sliver"
    if playing:
        return "lyrics" if lyrics else "music"
    return "idle"


class BatteryEvents:
    """Turns battery readings into one-time events."""

    def __init__(self):
        self.plugged = None
        self.warned = set()

    def update(self, percent, plugged):
        first, was = self.plugged is None, self.plugged
        self.plugged = plugged
        if plugged:
            self.warned.clear()
            return None if first or was else "charging"
        reached = {level for level in LOW_LEVELS if percent <= level}
        new = reached - self.warned
        self.warned |= reached
        if new:
            return "low"
        return "unplugged" if was else None


def is_fullscreen(rect, monitor, style, window_class):
    """True for games and full-screen video, False for maximized windows."""
    if window_class in SHELL_CLASSES:
        return False
    covers = (rect[0] <= monitor[0] and rect[1] <= monitor[1]
              and rect[2] >= monitor[2] and rect[3] >= monitor[3])
    framed = (style & WS_CAPTION) == WS_CAPTION or bool(style & WS_THICKFRAME)
    return covers and not framed


def clamp(value, low=0.0, high=1.0):
    return max(low, min(high, value))


def fmt_time(seconds):
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{secs:02}" if hours else f"{minutes}:{secs:02}"


def live_position(position, age, duration, playing, rate=1.0):
    """Players report their position only now and then, so fill in the gap."""
    if playing:
        position += max(0.0, age) * (rate or 1.0)
    return clamp(position, 0.0, duration if duration > 0 else float("inf"))  # 0 means unknown


def title_song(title):
    """(song, artist, playing) from a window title such as "\u25b6 Song - Artist"."""
    playing = (title or "").startswith("\u25b6")
    song, dash, artist = (title or "").lstrip("\u25b6 ").rpartition(" - ")
    if not (dash and song.strip() and artist.strip()) or song.strip().lower().startswith("anghami"):
        return None
    return song.strip(), artist.strip(), playing


class TitlePlayer:
    """Follows a player that shows its song only in its window title, and keeps time itself."""

    def __init__(self, app):
        self.app = app
        self.song = None
        self.position, self.playing, self.seen = 0.0, False, 0.0
        self.timed = False  # the position is known only for songs seen from their start

    def update(self, title, now):
        found = title_song(title)
        if found is None:
            self.playing = False
            return None
        song = found[:2]
        if song != self.song:
            self.timed = self.song is not None
            self.song, self.position = song, 0.0
        elif self.playing:
            self.position += now - self.seen
        self.playing, self.seen = found[2], now
        return {"key": (self.app, *song), "title": song[0], "artist": song[1], "cover": b"",
                "playing": self.playing, "position": self.position, "duration": 0.0, "age": 0.0,
                "rate": 1.0, "read_at": now, "shuffle": False, "repeat": 0, "can_seek": False,
                "can_shuffle": False, "can_repeat": False, "can_next": True, "can_prev": True,
                "timed": self.timed}

    def restart(self):
        self.position, self.timed = 0.0, True


def pick_player(system, title, last):
    """Show the player that is playing; when both are paused, stay on the last one."""
    ready = {name: t for name, t in (("system", system), ("title", title)) if t}
    playing = [name for name, t in ready.items() if t["playing"]]
    for names in (playing, list(ready)):
        if names:
            return last if last in names else names[0]
    return None


def parse_lrc(text):
    """[(seconds, line), ...] from timed lyrics such as "[01:02.50]Hello"."""
    lines = []
    for row in text.splitlines():
        stamps = re.findall(r"\[(\d+):(\d+(?:\.\d+)?)\]", row)
        words = re.sub(r"\[[^\]]*\]", "", row).strip()
        lines += [(int(m) * 60 + float(s), words) for m, s in stamps]
    return sorted(lines)


def current_line(lines, position):
    """The line being sung, or "" before the first one and during breaks."""
    index = bisect_right(lines, position, key=lambda line: line[0]) - 1
    return lines[index][1] if index >= 0 else ""


def next_line_in(lines, position):
    """Seconds until the next line starts, or None after the last one."""
    index = bisect_right(lines, position, key=lambda line: line[0])
    return lines[index][0] - position if index < len(lines) else None


NAMES = {"msedge": "Edge", "msedgewebview2": "Web apps", "code": "VS Code", "vlc": "VLC",
         "whatsappdesktop": "WhatsApp", "whatsapp.root": "WhatsApp", "applicationframehost": "Windows app",
         "wallpaper64": "Wallpaper", "wallpaper32": "Wallpaper"}


def app_title(program):
    """"spotify.exe" becomes "Spotify"."""
    stem = re.sub(r"\.exe$", "", program, flags=re.IGNORECASE)
    return NAMES.get(stem.lower(), stem[:1].upper() + stem[1:])


def cover_colors(pixels):
    """(glow, light) as RGB 0..255 from an album cover's pixels, favoring vivid ones."""
    bins = {}
    for r, g, b in pixels:
        h, l, s = colorsys.rgb_to_hls(r / 255, g / 255, b / 255)
        weight = s * (1 - abs(2 * l - 1))
        total = bins.setdefault(int(h * 12) % 12, [0.0, 0.0, 0.0])
        total[0] += weight
        total[1] += weight * h
        total[2] += weight * s
    best = max(bins.values(), default=[0.0, 0.0, 0.0])
    if best[0] < 0.02 * max(1, len(pixels)):
        return (120, 120, 135), (215, 215, 225)  # a grey cover
    hue, strength = best[1] / best[0], max(0.45, min(0.8, best[2] / best[0]))
    return tuple(tuple(round(c * 255) for c in colorsys.hls_to_rgb(hue, light, strength))
                 for light in (0.46, 0.76))


def lyrics_id(track):
    """A song and its length: the same song with another length is looked up again."""
    return track["key"], round(track["duration"])
