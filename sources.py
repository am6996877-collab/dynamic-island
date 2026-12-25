"""Talks to Windows: music, volume, battery, full-screen check and startup entry."""
import asyncio
import ctypes
import logging
import queue
import threading
import time
import winreg
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from logic import TitlePlayer, clamp, is_fullscreen, pick_player

log = logging.getLogger("island")
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


# ---------------------------------------------------------------- music
class Media(QObject):
    """Follows whatever Windows says is playing (Spotify, browsers, VLC...).

    Anghami tells Windows nothing, so its song is read from its window title and
    it is controlled with the keyboard's media keys.
    """

    changed = Signal(object)  # dict, or None when nothing is open

    def __init__(self):
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.session = None
        self.wake = None
        self.track_key = None
        self.cover = b""
        self.cover_tries = 0
        self.anghami = TitlePlayer("anghami")
        self.source = "system"  # or "title" for Anghami

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="media").start()

    def _run(self):
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._main())
        except Exception:
            log.exception("media thread stopped")

    async def _main(self):
        from winrt.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager as Manager)
        self.wake = asyncio.Event()
        while True:
            try:
                # Ask anew each time: Windows updates a kept session up to 10 seconds late.
                manager = await Manager.request_async()
                self.session = manager.get_current_session()
                system = await self._read() if self.session else None
                other = self.anghami.update(window_title("anghami.exe"), time.monotonic())
                self.source = pick_player(system, other, self.source) or "system"
                self.changed.emit(other if self.source == "title" else system)
            except Exception as error:
                log.warning("media read failed: %r", error)
                self.changed.emit(None)
            try:
                await asyncio.wait_for(self.wake.wait(), 0.3)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()

    async def _read(self):
        s = self.session
        props = await s.try_get_media_properties_async()
        info = s.get_playback_info()
        line = s.get_timeline_properties()
        can = info.controls
        if not props.title:
            return None
        key = (s.source_app_user_model_id, props.title, props.artist)
        if key != self.track_key:
            self.track_key, self.cover, self.cover_tries = key, b"", 0
        # Players often publish the cover a moment after the title.
        if not self.cover and self.cover_tries < 5:
            self.cover_tries += 1
            self.cover = await self._cover(props.thumbnail)
        start = line.start_time.total_seconds()
        age = 0.0
        updated = line.last_updated_time
        if updated and updated.year > 2000:
            age = (datetime.now(timezone.utc) - updated).total_seconds()
        return {
            "key": key,
            "title": props.title,
            "artist": props.artist,
            "cover": self.cover,
            "playing": int(info.playback_status) == 4,
            "position": line.position.total_seconds() - start,
            "duration": line.end_time.total_seconds() - start,
            "age": age,
            "rate": info.playback_rate or 1.0,
            "read_at": time.monotonic(),
            "shuffle": bool(info.is_shuffle_active),
            "repeat": int(info.auto_repeat_mode) if info.auto_repeat_mode is not None else 0,
            "can_seek": can.is_playback_position_enabled,
            "can_shuffle": can.is_shuffle_enabled,
            "can_repeat": can.is_repeat_enabled,
            "can_next": can.is_next_enabled,
            "can_prev": can.is_previous_enabled,
        }

    async def _cover(self, reference):
        if reference is None:
            return b""
        from winrt.windows.storage.streams import Buffer, InputStreamOptions
        try:
            stream = await reference.open_read_async()
            size = min(stream.size, 8_000_000)
            buffer = Buffer(size)
            await stream.read_async(buffer, size, InputStreamOptions.READ_AHEAD)
            return bytes(memoryview(buffer))
        except Exception as error:
            log.info("no cover: %r", error)
            return b""

    def _send(self, action):
        async def go():
            session = self.session
            if session is None:
                return
            try:
                await action(session)
                await asyncio.sleep(0.15)
            except Exception as error:
                log.warning("media command failed: %r", error)
            self.wake.set()
        if self.wake is not None:
            asyncio.run_coroutine_threadsafe(go(), self.loop)

    def _press(self, key):
        press_key(key)
        if self.wake is not None:
            self.loop.call_soon_threadsafe(self.loop.call_later, 0.15, self.wake.set)

    def play_pause(self):
        if self.source == "title":
            return self._press(0xB3)
        self._send(lambda s: s.try_toggle_play_pause_async())

    def next(self):
        if self.source == "title":
            return self._press(0xB0)
        self._send(lambda s: s.try_skip_next_async())

    def previous(self):
        if self.source == "title":
            self.anghami.restart()
            return self._press(0xB1)
        self._send(lambda s: s.try_skip_previous_async())

    def seek(self, seconds):
        def action(s):
            start = s.get_timeline_properties().start_time.total_seconds()
            return s.try_change_playback_position_async(int((start + seconds) * 10_000_000))
        self._send(action)

    def set_shuffle(self, on):
        self._send(lambda s: s.try_change_shuffle_active_async(on))

    def set_repeat(self, mode):
        from winrt.windows.media import MediaPlaybackAutoRepeatMode
        self._send(lambda s: s.try_change_auto_repeat_mode_async(MediaPlaybackAutoRepeatMode(mode)))


# --------------------------------------------------------------- volume
class Volume(QObject):
    """Reads and sets the Windows master volume."""

    changed = Signal(float, bool, bool)  # level 0..1, muted, show a pop-up
    device_changed = Signal(str)         # name of the new speakers or headphones

    def __init__(self):
        super().__init__()
        self.jobs = queue.Queue()

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="volume").start()

    def set_level(self, level):
        self.jobs.put(("level", clamp(level)))

    def set_muted(self, muted):
        self.jobs.put(("mute", muted))

    def _run(self):
        import comtypes
        comtypes.CoInitialize()
        from pycaw.pycaw import AudioUtilities
        endpoint = device_id = last = None
        checked = 0.0
        while True:
            try:
                if endpoint is None or time.monotonic() - checked > 3:
                    checked = time.monotonic()
                    device = AudioUtilities.GetSpeakers()
                    if endpoint is None or device.id != device_id:
                        # New speakers or headphones: show their name, not the volume jump.
                        if device_id not in (None, device.id):
                            self.device_changed.emit(device.FriendlyName or "New sound device")
                        device_id, endpoint, last = device.id, device.EndpointVolume, None
                ours = False
                try:
                    job = self.jobs.get(timeout=0.12)
                    while True:
                        self._apply(endpoint, job)
                        ours = True
                        job = self.jobs.get_nowait()
                except queue.Empty:
                    pass
                now = (round(endpoint.GetMasterVolumeLevelScalar(), 3), bool(endpoint.GetMute()))
                if now != last:
                    self.changed.emit(now[0], now[1], last is not None and not ours)
                    last = now
            except Exception as error:
                log.warning("volume failed: %r", error)
                endpoint = None
                checked = 0.0
                time.sleep(2)

    @staticmethod
    def _apply(endpoint, job):
        kind, value = job
        if kind == "level":
            endpoint.SetMasterVolumeLevelScalar(value, None)
            if value > 0 and endpoint.GetMute():
                endpoint.SetMute(0, None)
        else:
            endpoint.SetMute(int(value), None)


# ----------------------------------------------------------- brightness
class Brightness(QObject):
    """Reads and sets the brightness of the laptop's own screen."""

    changed = Signal(float)  # 0..1, or -1 when it is not available

    def __init__(self):
        super().__init__()
        self.jobs = queue.Queue()

    def start(self):
        threading.Thread(target=self._run, daemon=True, name="brightness").start()
        self.read()

    def read(self):
        self.jobs.put(None)

    def set_level(self, level):
        self.jobs.put(clamp(level))

    def _run(self):
        import comtypes
        import comtypes.client
        comtypes.CoInitialize()
        while True:
            job = self.jobs.get()
            while not self.jobs.empty():  # while dragging, only the newest value counts
                job = self.jobs.get_nowait() or job
            try:
                wmi = comtypes.client.CoGetObject(r"winmgmts:root\WMI", dynamic=True)
                if job is not None:
                    for item in wmi.ExecQuery("SELECT * FROM WmiMonitorBrightnessMethods WHERE Active=TRUE"):
                        values = item.Methods_.Item('WmiSetBrightness').InParameters.SpawnInstance_()
                        values.Properties_.Item('Timeout').Value = 0
                        values.Properties_.Item('Brightness').Value = round(job * 100)
                        item.ExecMethod_('WmiSetBrightness', values)
                else:
                    level = -1.0
                    for item in wmi.ExecQuery("SELECT * FROM WmiMonitorBrightness WHERE Active=TRUE"):
                        level = item.Properties_.Item('CurrentBrightness').Value / 100
                    self.changed.emit(level)
            except Exception as error:
                log.warning("brightness failed: %r", error)
                self.changed.emit(-1.0)


# -------------------------------------------------------------- battery
class _PowerStatus(ctypes.Structure):
    _fields_ = [("ac", ctypes.c_ubyte), ("flag", ctypes.c_ubyte), ("percent", ctypes.c_ubyte),
                ("saver", ctypes.c_ubyte), ("life", wintypes.DWORD), ("full", wintypes.DWORD)]


def battery():
    """(percent, plugged in), or None on a PC without a battery."""
    status = _PowerStatus()
    if not kernel32.GetSystemPowerStatus(ctypes.byref(status)) or status.percent > 100:
        return None
    return status.percent, status.ac == 1


# -------------------------------------------------------------- windows
class _MonitorInfo(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("monitor", wintypes.RECT),
                ("work", wintypes.RECT), ("flags", wintypes.DWORD)]


user32.GetForegroundWindow.restype = wintypes.HWND
user32.MonitorFromWindow.restype = wintypes.HANDLE
user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_MonitorInfo)]
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.IsZoomed.argtypes = [wintypes.HWND]
user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                ctypes.c_int, ctypes.c_int, wintypes.UINT]
user32.SetForegroundWindow.argtypes = [wintypes.HWND]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]


_EnumProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
user32.EnumWindows.argtypes = [_EnumProc, wintypes.LPARAM]
user32.InternalGetWindowText.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def window_title(program):
    """The title of the program's window that has " - " in it, or None. Other titles are ignored."""
    found = []

    def look(hwnd, _):
        text = ctypes.create_unicode_buffer(512)
        user32.InternalGetWindowText(hwnd, text, 512)  # never waits for a busy window
        if " - " in text.value:
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            process = kernel32.OpenProcess(0x1000, False, pid.value)
            if process:
                path, size = ctypes.create_unicode_buffer(1024), wintypes.DWORD(1024)
                if (kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size))
                        and path.value.lower().endswith("\\" + program)):
                    found.append(text.value)
                kernel32.CloseHandle(process)
        return not found
    user32.EnumWindows(_EnumProc(look), 0)
    return found[0] if found else None


def press_key(key):
    """Press and release a media key."""
    user32.keybd_event(key, 0, 1, 0)
    user32.keybd_event(key, 0, 3, 0)


def front_window():
    """(full screen?, maximized?) for the active window on the main screen."""
    hwnd = user32.GetForegroundWindow()
    if not hwnd:
        return False, False
    info = _MonitorInfo(size=ctypes.sizeof(_MonitorInfo))
    user32.GetMonitorInfoW(user32.MonitorFromWindow(hwnd, 2), ctypes.byref(info))
    if not info.flags & 1:
        return False, False
    rect = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(rect))
    name = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, name, 256)
    m = info.monitor
    full = is_fullscreen((rect.left, rect.top, rect.right, rect.bottom),
                         (m.left, m.top, m.right, m.bottom),
                         user32.GetWindowLongW(hwnd, -16), name.value)
    return full, bool(user32.IsZoomed(hwnd))


def caps_lock():
    return bool(user32.GetKeyState(0x14) & 1)


def keep_on_top(hwnd):
    # Topmost, without moving, resizing or taking the keyboard.
    user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)


_mutex = None


def only_copy():
    """False when the island is already running."""
    global _mutex
    _mutex = kernel32.CreateMutexW(None, False, "DynamicIslandForLaptop")
    return ctypes.get_last_error() != 183


# -------------------------------------------------------------- startup
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "DynamicIsland"
ROOT = Path(__file__).resolve().parent


def startup_enabled():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            return bool(winreg.QueryValueEx(key, RUN_NAME)[0])
    except FileNotFoundError:
        return False


def set_startup(on):
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        if on:
            command = f'"{ROOT / ".venv/Scripts/pythonw.exe"}" "{ROOT / "island.py"}"'
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, command)
        else:
            try:
                winreg.DeleteValue(key, RUN_NAME)
            except FileNotFoundError:
                pass
