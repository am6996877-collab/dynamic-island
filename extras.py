"""Notifications, lyrics, app volumes, microphone and quick actions."""
import asyncio
import ctypes
import json
import logging
import os
import queue
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import winreg
from ctypes import wintypes
from datetime import datetime, timezone

from PySide6.QtCore import QObject, Signal

from logic import app_title, clamp, lyrics_id, parse_lrc
from sources import ROOT, user32

log = logging.getLogger("island")
APPS = ROOT / "apps"


# -------------------------------------------------------- notifications
class Notifications(QObject):
    """Announces new Windows notifications. Their text is never saved or logged."""

    arrived = Signal(object)  # dict: app, title, body, icon, aumid

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="notifications").start()

    def _run(self):
        try:
            asyncio.run(self._main())
        except Exception as error:
            log.warning("notifications stopped: %r", error)

    async def _main(self):
        from winrt.windows.ui.notifications import NotificationKinds
        from winrt.windows.ui.notifications.management import UserNotificationListener
        listener = UserNotificationListener.current
        seen = None
        failures = 0
        while True:
            if int(listener.get_access_status()) != 1:
                seen = None  # turned off in Windows settings
                await asyncio.sleep(10)
                continue
            try:
                items = {n.id: n for n in await listener.get_notifications_async(NotificationKinds.TOAST)}
                if seen is not None:
                    for number in sorted(items.keys() - seen):
                        note = await self._read(items[number])
                        if note:
                            self.arrived.emit(note)
                seen = set(items)
                failures = 0
            except Exception as error:
                failures += 1
                if failures == 1:
                    log.warning("notification read failed: %s", type(error).__name__)
            await asyncio.sleep(1 if failures < 5 else 15)

    async def _read(self, item):
        age = (datetime.now(timezone.utc) - item.creation_time).total_seconds()
        if age > 30:
            return None
        binding = item.notification.visual.get_binding("ToastGeneric")
        lines = [t.text.strip() for t in binding.get_text_elements() if t.text.strip()] if binding else []
        if not lines:
            return None
        app, aumid, icon = "", "", b""
        try:
            info = item.app_info
            app, aumid = info.display_info.display_name, info.app_user_model_id
            icon = await self._icon(info.display_info)
        except Exception:
            pass  # some desktop apps do not say who they are
        return {"app": app, "title": lines[0], "body": " ".join(lines[1:]), "icon": icon, "aumid": aumid}

    @staticmethod
    async def _icon(display):
        from winrt.windows.foundation import Size
        from winrt.windows.storage.streams import Buffer, InputStreamOptions
        try:
            stream = await display.get_logo(Size(64, 64)).open_read_async()
            size = min(stream.size, 2_000_000)
            buffer = Buffer(size)
            await stream.read_async(buffer, size, InputStreamOptions.READ_AHEAD)
            return bytes(memoryview(buffer))
        except Exception:
            return b""


def open_app(aumid):
    if aumid:
        try:
            os.startfile("shell:AppsFolder\\" + aumid)
        except OSError as error:
            log.warning("could not open the app: %r", error)


# --------------------------------------------------------------- lyrics
MUSIC_APPS = ("spotify", "anghami", "itunes", "applemusic", "zunemusic", "tidal", "deezer")


class Lyrics(QObject):
    """Looks up timed lyrics on lrclib.net by title and artist, for music apps only."""

    found = Signal(object, object)  # lyrics_id, [(seconds, line), ...] or None if it failed

    def __init__(self):
        super().__init__()
        self.jobs = queue.Queue()
        self.cache = {}

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="lyrics").start()

    def ask(self, track):
        if any(name in track["key"][0].lower() for name in MUSIC_APPS):
            self.jobs.put((lyrics_id(track), track["title"], track["artist"], track["duration"]))

    def _run(self):
        while True:
            job = self.jobs.get()
            while not self.jobs.empty():  # skipping quickly: only the last song matters
                job = self.jobs.get_nowait()
            key, title, artist, duration = job
            if key not in self.cache:
                try:
                    lines = self._fetch(title, artist, duration)
                except Exception as error:
                    log.info("lyrics lookup failed: %s", type(error).__name__)
                    self.found.emit(key, None)
                    continue  # not remembered, so it can be tried again
                if len(self.cache) > 200:
                    self.cache.clear()
                self.cache[key] = lines
            self.found.emit(key, self.cache[key])

    def _fetch(self, title, artist, duration):
        base = {"track_name": title, "artist_name": artist}
        if duration > 0:
            exact = self._get("get", base | {"duration": round(duration)})
            if exact and exact.get("syncedLyrics"):
                return parse_lrc(exact["syncedLyrics"])
        for item in self._get("search", base) or []:
            close = duration <= 0 or abs((item.get("duration") or 0) - duration) <= 4
            if close and item.get("syncedLyrics"):
                return parse_lrc(item["syncedLyrics"])
        return []

    @staticmethod
    def _get(path, query):
        url = f"https://lrclib.net/api/{path}?{urllib.parse.urlencode(query)}"
        request = urllib.request.Request(url, headers={"User-Agent": "dynamic-island/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=8) as reply:
                return json.loads(reply.read(3_000_000))
        except urllib.error.HTTPError as error:
            if error.code == 404:
                return None
            raise


# ---------------------------------------------------- mixer, microphone
class Mixer(QObject):
    """Volume of each app, and the microphone's mute switch."""

    apps_changed = Signal(object)  # [(name, level, muted), ...]
    mic_changed = Signal(object)   # muted, or None without a microphone

    def __init__(self):
        super().__init__()
        self.jobs = queue.Queue()
        self.watching = False  # apps are only listed while the Sound tab is open

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="mixer").start()

    def set_app(self, name, level):
        self.jobs.put(("app", name, clamp(level)))

    def mute_app(self, name, muted):
        self.jobs.put(("mute", name, muted))

    def mute_mic(self, muted):
        self.jobs.put(("mic", None, muted))

    def _run(self):
        import comtypes
        comtypes.CoInitialize()
        while True:
            jobs = []
            try:
                jobs.append(self.jobs.get(timeout=0.5 if self.watching else 1.0))
                while True:
                    jobs.append(self.jobs.get_nowait())
            except queue.Empty:
                pass
            # While dragging, only the newest value for each slider counts.
            for kind, name, value in {(j[0], j[1]): j for j in jobs}.values():
                try:
                    self._apply(kind, name, value)
                except Exception as error:
                    log.warning("mixer change failed: %r", error)
            try:
                mic = self._mic()
                self.mic_changed.emit(None if mic is None else bool(mic.GetMute()))
            except Exception:
                self.mic_changed.emit(None)
            if self.watching:
                try:
                    self.apps_changed.emit(self._apps())
                except Exception as error:
                    log.warning("mixer read failed: %r", error)

    @staticmethod
    def _mic():
        from comtypes import CLSCTX_ALL
        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume
        device = AudioUtilities.GetMicrophone()
        if device is None:
            return None
        return device.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None).QueryInterface(IAudioEndpointVolume)

    @staticmethod
    def _sessions():
        import psutil
        from pycaw.pycaw import AudioUtilities
        for session in AudioUtilities.GetAllSessions():
            try:
                if session.State != 2 and session.Process:
                    yield app_title(session.Process.name()), session
            except (psutil.Error, OSError):
                continue  # the app has just closed

    def _apps(self):
        apps = {}
        for name, session in self._sessions():
            sound = session.SimpleAudioVolume
            item = (session.State == 1, sound.GetMasterVolume(), bool(sound.GetMute()))
            if name == "RtkUWP":
                continue  # a Realtek background program
            if name not in apps or item[0] > apps[name][0]:
                apps[name] = item
        # Apps making sound come first.
        order = sorted(apps.items(), key=lambda a: (not a[1][0], a[0].lower()))
        return [(name, level, muted) for name, (_, level, muted) in order]

    def _apply(self, kind, name, value):
        if kind == "mic":
            mic = self._mic()
            if mic is not None:
                mic.SetMute(int(value), None)
            return
        for title, session in self._sessions():
            if title == name:
                sound = session.SimpleAudioVolume
                if kind == "app":
                    sound.SetMasterVolume(value, None)
                    sound.SetMute(0, None)
                else:
                    sound.SetMute(int(value), None)


# --------------------------------------------- who uses the mic or camera
CONSENT = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore"


def in_use(kind):
    """Names of the apps using "microphone" or "webcam" right now."""
    names = []

    def walk(path):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    child = winreg.EnumKey(key, i)
                    if child == "NonPackaged":
                        walk(path + "\\" + child)
                        continue
                    try:
                        with winreg.OpenKey(key, child) as app:
                            if winreg.QueryValueEx(app, "LastUsedTimeStop")[0] == 0:
                                names.append(app_title(child.split("#")[-1].split("_")[0].split(".")[-1]
                                                       if "#" not in child else child.split("#")[-1]))
                    except OSError:
                        pass
        except OSError:
            pass
    walk(CONSENT + "\\" + kind)
    return names


# -------------------------------------------------------- quick actions
def screenshot():
    os.startfile("ms-screenclip:")


def lock():
    user32.LockWorkStation()


THEME = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"


def dark_mode():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, THEME) as key:
            return winreg.QueryValueEx(key, "AppsUseLightTheme")[0] == 0
    except OSError:
        return False


def set_dark_mode(on):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, THEME, 0, winreg.KEY_SET_VALUE) as key:
        for name in ("AppsUseLightTheme", "SystemUsesLightTheme"):
            winreg.SetValueEx(key, name, 0, winreg.REG_DWORD, int(not on))

    def tell_windows():
        result = ctypes.c_size_t()
        user32.SendMessageTimeoutW(wintypes.HWND(0xFFFF), 0x1A, ctypes.c_size_t(0),
                                   ctypes.c_wchar_p("ImmersiveColorSet"), 2, 1000, ctypes.byref(result))
    threading.Thread(target=tell_windows, daemon=True).start()


def shortcuts():
    """The shortcuts in the apps folder, at most 16."""
    APPS.mkdir(exist_ok=True)
    return sorted((f for f in APPS.iterdir() if f.suffix.lower() in (".lnk", ".url")),
                  key=lambda f: f.name.lower())[:16]


def open_path(path):
    try:
        os.startfile(path)
    except OSError as error:
        log.warning("could not open %s: %r", path, error)
