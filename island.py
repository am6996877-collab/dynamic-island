"""A dynamic island for Windows: time, battery, music and volume at the top of the screen."""
import logging
import math
import sys
import time
import unicodedata
import winsound
from datetime import datetime
from logging.handlers import RotatingFileHandler

import psutil
from PySide6.QtCore import QFileInfo, QPointF, QRectF, QSettings, Qt, QTimer
from PySide6.QtGui import (QAction, QColor, QCursor, QFont, QFontMetricsF, QGuiApplication,
                           QImage, QPainter, QPainterPath, QPen, QPixmap)
from PySide6.QtWidgets import QApplication, QFileIconProvider, QMenu, QWidget

import extras
import sources
from logic import (BatteryEvents, choose_state, clamp, cover_colors, current_line, fmt_time,
                   live_position, lyrics_id, next_line_in)

log = logging.getLogger("island")

WINDOW = (560, 280)
TOP = 8
SIZES = {
    "sliver": (64, 7), "idle": (150, 30), "music": (270, 34), "toast": (250, 40),
    "lyrics": (400, 50), "note": (360, 62),
    "info": (400, 242), "player": (400, 242), "sound": (400, 242), "apps": (400, 242),
}
VIOLET = QColor(116, 77, 169)
LIGHT = QColor(190, 160, 240)
WHITE = QColor(255, 255, 255)
GREY = QColor(255, 255, 255, 150)
TRACK = QColor(255, 255, 255, 45)
GREEN = QColor(96, 211, 130)
RED = QColor(255, 99, 99)
ORANGE = QColor(255, 159, 67)
SLIDERS = ("seek", "volume", "brightness")


def font(size, bold=False):
    f = QFont("Segoe UI")
    f.setPixelSize(size)
    f.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    return f


def right_to_left(text):
    """True when the first letter is Arabic, Hebrew or similar."""
    for letter in text:
        kind = unicodedata.bidirectional(letter)
        if kind in ("L", "R", "AL"):
            return kind != "L"
    return False


def faded(color, alpha):
    return QColor(color.red(), color.green(), color.blue(), alpha)


def round_pen(color, width):
    return QPen(color, width, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)


class Island(QWidget):
    def __init__(self, media, volume, screen, mixer, lyrics, notes, live=True):
        super().__init__(None, Qt.WindowType.FramelessWindowHint | Qt.WindowType.Tool
                         | Qt.WindowType.WindowStaysOnTopHint
                         | Qt.WindowType.WindowDoesNotAcceptFocus
                         | Qt.WindowType.NoDropShadowWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setWindowTitle("Dynamic Island")
        self.setFixedSize(*WINDOW)

        self.media, self.volume, self.screen_light = media, volume, screen
        self.mixer, self.lyrics = mixer, lyrics
        self.settings = QSettings(str(sources.ROOT / "settings.ini"), QSettings.Format.IniFormat)
        self.compact_on = self.settings.value("compact_over_maximized", False, type=bool)

        self.lyrics_on = self.settings.value("lyrics", True, type=bool)
        self.notes_on = self.settings.value("notifications", True, type=bool)

        self.glow, self.light = VIOLET, LIGHT
        self.lines = []              # timed lyrics of the current song
        self.asked = None            # the song whose lyrics were asked for
        self.lyrics_wait = 0.0       # when to try again after a failed lookup
        self.waiting = []            # notifications not shown yet
        self.note_icon = None
        self.app_levels = []         # (name, level, muted) for the Sound tab
        self.mic_muted = None        # None without a microphone
        self.mic_apps, self.cam_apps = [], []
        self.launchers = []          # (path, icon) for the Apps tab
        self.track = None
        self.cover = None
        self.cover_bytes = b""
        self.level, self.muted = 0.0, False
        self.power = sources.battery()
        self.battery_events = BatteryEvents()
        self.brightness = None       # 0..1, or None when it cannot be changed
        self.usage = (0, 0)          # processor and memory, percent
        self.timer_end = None
        self.caps = None
        self.page = "music"
        self.toast = None            # (kind, value)
        self.toast_until = 0.0
        self.hovered = False
        self.hover_since = None
        self.maximized = False
        self.hidden_until = 0.0
        self.menu_open = False

        self.state = "idle"
        self.w, self.h = map(float, SIZES["idle"])
        self.vw = self.vh = 0.0
        self.content = 1.0           # fade of what is inside the pill
        self.dim = 1.0
        self.shift = (0, 0)
        self.active_at = time.monotonic()
        self.last_frame = time.monotonic()
        self.hits = {}               # name -> clickable area
        self.drag = None             # "seek", "volume" or "brightness"
        self.drag_value = 0.0
        self.wheel = 0
        self.minute = None

        self.frames = QTimer(self, interval=16, timerType=Qt.TimerType.PreciseTimer)
        self.frames.timeout.connect(self.frame)
        if live:
            media.changed.connect(self.on_media)
            volume.changed.connect(self.on_volume)
            volume.device_changed.connect(lambda name: self.show_toast("device", name, 3))
            screen.changed.connect(self.on_brightness)
            mixer.apps_changed.connect(self.on_apps)
            mixer.mic_changed.connect(self.on_mic)
            lyrics.found.connect(self.on_lyrics)
            notes.arrived.connect(self.on_note)
            for interval, job in ((80, self.poll_mouse), (250, self.poll_repaint),
                                  (500, self.poll_window), (1000, self.poll_privacy), (2000, self.poll_battery),
                                  (120_000, self.poll_shift)):
                timer = QTimer(self, interval=interval)
                timer.timeout.connect(job)
                timer.start()
            app = QGuiApplication.instance()
            app.primaryScreenChanged.connect(self.place)
            QGuiApplication.primaryScreen().geometryChanged.connect(self.place)
        self.place()

    # ------------------------------------------------------- position
    def place(self, *_):
        area = QGuiApplication.primaryScreen().geometry()
        self.move(area.x() + (area.width() - self.width()) // 2, area.y())

    def pill(self, size=None):
        w, h = size or (self.w, self.h)
        top = 2 if self.state == "sliver" else TOP
        return QRectF((self.width() - w) / 2 + self.shift[0], top + self.shift[1], w, h)

    # ---------------------------------------------------------- input
    def on_media(self, track):
        self.track = track
        data = track["cover"] if track else b""
        if data != self.cover_bytes:
            self.cover_bytes = data
            image = QImage.fromData(data) if data else QImage()
            self.cover = None if image.isNull() else QPixmap.fromImage(image)
            self.glow, self.light = VIOLET, LIGHT
            if self.cover:
                small = image.scaled(24, 24).convertToFormat(QImage.Format.Format_RGB32)
                pixels = [small.pixelColor(x, y).getRgb()[:3] for x in range(24) for y in range(24)]
                self.glow, self.light = (QColor(*c) for c in cover_colors(pixels))
        self.ask_lyrics()
        self.refresh()

    def ask_lyrics(self):
        # A player can announce a new song while still giving the old one's length,
        # so a changed length means asking again.
        song = lyrics_id(self.track) if self.track else None
        if song != self.asked:
            if not (song and self.asked and song[0] == self.asked[0]):
                self.lines = []
            self.asked = None
        if (self.lyrics_on and song and self.track["playing"] and self.asked is None
                and self.track.get("timed", True)  # without a position, no line can be picked
                and time.monotonic() >= self.lyrics_wait):
            self.asked = song
            self.lyrics.ask(self.track)

    def on_lyrics(self, song, lines):
        if song != self.asked:
            return
        if lines is None:  # no connection: try again in a while
            self.asked, self.lyrics_wait = None, time.monotonic() + 20
        else:
            self.lines = lines
            self.refresh()

    def on_note(self, note):
        # Nothing pops up over a full-screen game.
        if self.notes_on and self.isVisible():
            self.waiting = self.waiting[-4:] + [(time.monotonic(), note)]

    def next_note(self, now):
        self.waiting = [w for w in self.waiting if now - w[0] < 60]
        if self.waiting and not self.toast and not self.hovered:
            note = self.waiting.pop(0)[1]
            image = QImage.fromData(note["icon"]) if note["icon"] else QImage()
            self.note_icon = None if image.isNull() else QPixmap.fromImage(image)
            self.show_toast("note", note, 5)

    def on_apps(self, apps):
        if not (self.drag or "").startswith("app:"):
            self.app_levels = apps
            self.update()

    def on_mic(self, muted):
        if muted != self.mic_muted:
            self.mic_muted = muted
            self.update()

    def poll_privacy(self):
        mic, cam = extras.in_use("microphone"), extras.in_use("webcam")
        for apps, before, what in ((mic, self.mic_apps, "microphone"), (cam, self.cam_apps, "camera")):
            new = [name for name in apps if name not in before]
            if new and not (self.toast and self.toast[0] == "note"):
                self.show_toast("privacy", f"{new[0]} uses your {what}", 3)
        if (mic, cam) != (self.mic_apps, self.cam_apps):
            self.mic_apps, self.cam_apps = mic, cam
            self.update()

    def on_volume(self, level, muted, popup):
        if self.drag != "volume":
            self.level = level
        self.muted = muted
        if popup:
            self.show_toast("volume", level)
        self.refresh()

    def on_brightness(self, level):
        if self.drag != "brightness":
            self.brightness = level if level >= 0 else None
            self.update()

    def poll_battery(self):
        if self.state == "info":
            self.usage = (psutil.cpu_percent(), psutil.virtual_memory().percent)
            self.update()
        self.power = sources.battery()
        if self.power:
            event = self.battery_events.update(*self.power)
            if event:
                self.show_toast(event, self.power[0], 5 if event == "low" else 3)

    def poll_window(self):
        if self.menu_open:
            return  # raising the island now would cover its own menu
        full, self.maximized = sources.front_window()
        visible = not full and time.monotonic() >= self.hidden_until
        if visible != self.isVisible():
            self.hovered = False
            self.setVisible(visible)
        if visible:
            sources.keep_on_top(int(self.winId()))
            self.refresh()

    def poll_shift(self):
        # Move a little now and then so the OLED screen wears evenly.
        step = int(time.time() // 120)
        self.shift = ((step * 2) % 5 - 2, step % 3)
        self.update()

    def poll_mouse(self):
        if not self.isVisible() or self.drag or self.menu_open:
            return
        margin = 6 if self.hovered else 1
        size = SIZES[self.state] if self.hovered else None
        inside = self.pill(size).adjusted(-margin, -margin, margin, margin).contains(
            QPointF(self.mapFromGlobal(QCursor.pos())))
        now = time.monotonic()
        if not inside:
            self.hover_since = None
            if self.hovered:
                self.hovered = self.mixer.watching = False
                self.refresh()
        elif self.toast and self.toast[0] == "note" and not self.hovered:
            self.toast_until = max(self.toast_until, now + 1.5)  # time to read or click it
        elif not self.hovered:
            # A short wait, so passing over it does not open it.
            self.hover_since = self.hover_since or now
            if now - self.hover_since >= 0.15:
                self.hovered = True
                self.toast = None
                self.page = "music" if self.track else "tools"
                self.screen_light.read()
                self.usage = (psutil.cpu_percent(), psutil.virtual_memory().percent)
                self.refresh()

    def poll_repaint(self):
        now = time.monotonic()
        if self.toast and now > self.toast_until:
            self.toast = None
            self.refresh()
        self.next_note(now)
        if self.timer_end and now >= self.timer_end:
            self.timer_end = None
            self.hovered = False
            self.show_toast("timer", None, 10)
            winsound.PlaySound("SystemExclamation", winsound.SND_ALIAS | winsound.SND_ASYNC)
        caps = sources.caps_lock()
        if self.caps is not None and caps != self.caps:
            self.show_toast("caps", caps)
        self.caps = caps
        minute = datetime.now().minute
        if minute != self.minute or self.timer_end or self.state in ("music", "lyrics", "player"):
            self.minute = minute
            self.update()
        if self.lines and self.track and self.track["playing"]:
            wait = next_line_in(self.lines, self.position())
            if wait is not None and wait < 0.3:  # change the line right on time
                QTimer.singleShot(int(wait * 1000) + 20, self.update)
        if self.state not in ("idle", "sliver"):
            self.active_at = now
        if self.state == "idle" and now - self.active_at > 60 and self.dim > 0.55:
            self.frames.start()

    def show_toast(self, kind, value, seconds=1.8):
        if not self.hovered:
            self.toast, self.toast_until = (kind, value), time.monotonic() + seconds
            self.refresh()

    # ------------------------------------------------------ animation
    def refresh(self):
        if self.page == "music" and not self.track:
            self.page = "tools"
        state = choose_state(self.page if self.hovered else None,
                             bool(self.track and self.track["playing"]), self.toast,
                             self.compact_on and self.maximized, bool(self.lines))
        if state != self.state:
            self.state = state
            self.content = 0.0
            self.hits = {}
            self.active_at = time.monotonic()
            if not self.frames.isActive():
                self.last_frame = time.monotonic()
                self.frames.start()
        self.update()

    def frame(self):
        now = time.monotonic()
        dt = min(now - self.last_frame, 0.033)
        self.last_frame = now
        tw, th = SIZES[self.state]
        # A spring: quick, with a small overshoot.
        for _ in range(2):
            step = dt / 2
            self.vw += ((tw - self.w) * 420 - self.vw * 32) * step
            self.vh += ((th - self.h) * 420 - self.vh * 32) * step
            self.w += self.vw * step
            self.h += self.vh * step
        self.content = min(1.0, self.content + dt * 5)
        resting = self.state == "idle" and now - self.active_at > 60
        goal = 0.55 if resting else 1.0
        self.dim += clamp(goal - self.dim, -dt, dt * 6)
        still = (abs(tw - self.w) < 0.2 and abs(th - self.h) < 0.2
                 and abs(self.vw) < 2 and abs(self.vh) < 2)
        if still and self.content >= 1 and abs(goal - self.dim) < 0.01:
            self.w, self.h, self.vw, self.vh, self.dim = float(tw), float(th), 0.0, 0.0, goal
            self.frames.stop()
        self.update()

    # -------------------------------------------------------- drawing
    def paintEvent(self, _):
        self.hits = {}  # rebuilt below, so only visible buttons can be clicked
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        p.setOpacity(self.dim)
        pill = self.pill()
        radius = min(pill.height() / 2, 26)
        p.setPen(Qt.PenStyle.NoPen)
        for spread in (6, 4.5, 3, 1.5):
            p.setBrush(faded(self.glow, 28))
            p.drawRoundedRect(pill.adjusted(-spread, -spread, spread, spread),
                              radius + spread, radius + spread)
        p.setBrush(QColor(0, 0, 0))
        p.setPen(QPen(faded(self.glow, 130), 1))
        p.drawRoundedRect(pill, radius, radius)
        if not self.hovered:
            self.draw_bubbles(p, pill)
        if self.state == "sliver":
            return
        clip = QPainterPath()
        clip.addRoundedRect(pill, radius, radius)
        p.setClipPath(clip)
        p.setOpacity(self.dim * self.content)
        # Lay out at the final size, so text does not jump while it grows.
        getattr(self, "draw_" + self.state)(p, self.pill(SIZES[self.state]))
        if self.hovered:
            self.draw_tabs(p, self.pill(SIZES[self.state]))

    def draw_tabs(self, p, r):
        names = ["music"] if self.track else []
        names += ["tools", "sound", "apps"]
        x = r.center().x() - len(names) * 35
        for name in names:
            area = QRectF(x + 3, r.bottom() - 34, 64, 22)
            on = name == self.page
            if on:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(255, 255, 255, 36))
                p.drawRoundedRect(area, 11, 11)
            self.text(p, area, name.title(), 11, WHITE if on else GREY, bold=on,
                      align=Qt.AlignmentFlag.AlignHCenter)
            self.hits["tab:" + name] = area
            x += 70

    def draw_bubbles(self, p, pill):
        """Small circles beside the island while an app uses the microphone or camera."""
        shown = []
        if self.mic_muted or self.mic_apps:
            shown.append("mic")
        if self.cam_apps:
            shown.append("cam")
        x = pill.right() + 24
        for name in shown:
            c = QPointF(x, TOP + 15 + self.shift[1])
            color = GREEN if name == "cam" else RED if self.mic_muted else ORANGE
            p.setPen(QPen(faded(color, 150), 1))
            p.setBrush(QColor(0, 0, 0))
            p.drawEllipse(c, 13, 13)
            if name == "mic":
                self.draw_mic(p, c, color)
                self.hits["mic"] = QRectF(c.x() - 14, c.y() - 14, 28, 28)
            else:
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(color)
                p.drawRoundedRect(QRectF(c.x() - 7, c.y() - 4, 9, 8), 2, 2)
                lens = QPainterPath(QPointF(c.x() + 3, c.y()))
                lens.lineTo(c.x() + 7, c.y() - 3.5)
                lens.lineTo(c.x() + 7, c.y() + 3.5)
                p.drawPath(lens)
            x += 32

    def draw_mic(self, p, c, color):
        x, y = c.x(), c.y()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)
        p.drawRoundedRect(QRectF(x - 2.5, y - 7, 5, 9), 2.5, 2.5)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(round_pen(color, 1.4))
        p.drawArc(QRectF(x - 5, y - 6, 10, 10), 180 * 16, 180 * 16)
        p.drawLine(QPointF(x, y + 4), QPointF(x, y + 7))
        if self.mic_muted:
            p.drawLine(QPointF(x - 6, y - 6), QPointF(x + 6, y + 6))

    def draw_lyrics(self, p, r):
        self.draw_cover(p, QRectF(r.left() + 9, r.top() + 8, 34, 34), 9)
        width = r.width() - (122 if self.timer_end else 92)
        self.text(p, QRectF(r.left() + 54, r.top() + 6, width, 16), self.track["title"], 11, GREY)
        self.text(p, QRectF(r.left() + 54, r.top() + 22, width, 20), self.line(), 13, bold=True, smallest=10)
        if self.timer_end:
            self.text(p, QRectF(r.right() - 64, r.top(), 50, r.height()), self.timer_left(), 12, self.light,
                      bold=True, align=Qt.AlignmentFlag.AlignRight)
        else:
            self.draw_bars(p, r.right() - 14, r.center().y())

    def line(self):
        return current_line(self.lines, self.position()) or "♪"

    def draw_note(self, p, r):
        if not self.toast or self.toast[0] != "note":
            return
        note = self.toast[1]
        icon = QRectF(r.left() + 13, r.top() + 13, 36, 36)
        if self.note_icon:
            p.drawPixmap(icon, self.note_icon, QRectF(self.note_icon.rect()))
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(self.glow)
            p.drawRoundedRect(icon, 10, 10)
            self.text(p, icon, (note["app"] or note["title"])[:1].upper(), 17, bold=True,
                      align=Qt.AlignmentFlag.AlignHCenter)
        title = f"{note['title']}  ·  {note['app']}" if note["app"] else note["title"]
        body = " ".join(note["body"].split())
        self.text(p, QRectF(r.left() + 62, r.top() + 10, r.width() - 84, 20), title, 13, bold=True)
        self.text(p, QRectF(r.left() + 62, r.top() + 31, r.width() - 84, 20), body, 12, GREY)
        self.hits["note"] = QRectF(r)

    def draw_sound(self, p, r):
        self.draw_volume_row(p, r, r.top() + 28)
        rows = self.app_levels[:5]
        y = r.top() + 60
        if not rows:
            self.text(p, QRectF(r.left() + 22, y - 9, 300, 18), "No apps are using sound", 12, GREY)
        for name, level, muted in rows:
            area = QRectF(r.left() + 20, y - 11, 82, 22)
            self.text(p, area, name, 12, QColor(255, 255, 255, 90) if muted else WHITE)
            self.hits["appmute:" + name] = area
            bar = QRectF(r.left() + 108, y - 2.5, r.width() - 172, 5)
            self.draw_slider(p, bar, 0 if muted else level, knob=True)
            self.hits["app:" + name] = bar
            self.text(p, QRectF(r.right() - 58, y - 10, 40, 20), "Mute" if muted else f"{round(level * 100)}%",
                      11, GREY, align=Qt.AlignmentFlag.AlignRight)
            y += 25
        y = r.top() + 183
        if self.mic_muted is None:
            self.text(p, QRectF(r.left() + 22, y - 9, 200, 18), "No microphone", 12, GREY)
            return
        self.draw_mic(p, QPointF(r.left() + 29, y), RED if self.mic_muted else WHITE)
        words = "Microphone is muted" if self.mic_muted else "Microphone is on"
        self.text(p, QRectF(r.left() + 46, y - 10, 200, 20), words, 12)
        self.chip(p, "mic", "Unmute" if self.mic_muted else "Mute", QRectF(r.right() - 86, y - 12, 66, 24))

    def draw_apps(self, p, r):
        width = (r.width() - 52) / 3
        for i, (name, label) in enumerate((("do:screenshot", "Screenshot"), ("do:lock", "Lock"),
                                           ("do:dark", "Light mode" if extras.dark_mode() else "Dark mode"))):
            self.chip(p, name, label, QRectF(r.left() + 20 + i * (width + 6), r.top() + 18, width, 30))
        if not self.launchers:
            self.text(p, QRectF(r.left() + 20, r.top() + 90, r.width() - 40, 20),
                      "Right-click and pick Choose apps to add some here", 12, GREY,
                      align=Qt.AlignmentFlag.AlignHCenter)
        for i, (path, icon) in enumerate(self.launchers):
            c = QPointF(r.left() + 42.5 + i % 8 * 45, r.top() + 92 + i // 8 * 52)
            area = QRectF(c.x() - 21, c.y() - 21, 42, 42)
            name = f"open:{i}"
            if self.over(area):
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(255, 255, 255, 32))
                p.drawRoundedRect(area, 11, 11)
                self.text(p, QRectF(r.left() + 20, r.top() + 180, r.width() - 40, 18), path.stem, 11, GREY,
                          align=Qt.AlignmentFlag.AlignHCenter)
            p.drawPixmap(QRectF(c.x() - 15, c.y() - 15, 30, 30), icon, QRectF(icon.rect()))
            self.hits[name] = area

    def load_launchers(self):
        provider = QFileIconProvider()
        self.launchers = [(path, provider.icon(QFileInfo(str(path))).pixmap(48, 48))
                          for path in extras.shortcuts()]

    def over(self, area):
        return area.contains(QPointF(self.mapFromGlobal(QCursor.pos())))

    def text(self, p, rect, value, size, color=WHITE, bold=False, align=Qt.AlignmentFlag.AlignLeft,
             smallest=None):
        f = font(size, bold)
        while smallest and size > smallest and QFontMetricsF(f).horizontalAdvance(value) > rect.width():
            size -= 1
            f = font(size, bold)
        p.setFont(f)
        p.setPen(color)
        value = QFontMetricsF(f).elidedText(value, Qt.TextElideMode.ElideRight, rect.width())
        # Arabic reads from the right, so its "..." belongs on the left.
        p.setLayoutDirection(Qt.LayoutDirection.RightToLeft if right_to_left(value)
                             else Qt.LayoutDirection.LeftToRight)
        p.drawText(rect, align | Qt.AlignmentFlag.AlignAbsolute | Qt.AlignmentFlag.AlignVCenter
                   | Qt.TextFlag.TextSingleLine, value)

    def draw_battery(self, p, x, cy):
        percent, plugged = self.power
        color = GREEN if plugged else RED if percent <= 20 else WHITE
        p.setPen(QPen(GREY, 1))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(x, cy - 5, 20, 10), 3, 3)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(GREY)
        p.drawRoundedRect(QRectF(x + 21, cy - 2, 2, 4), 1, 1)
        p.setBrush(color)
        p.drawRoundedRect(QRectF(x + 2, cy - 3, max(2, 16 * percent / 100), 6), 1.5, 1.5)

    def draw_cover(self, p, rect, radius):
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)
        p.save()
        p.setClipPath(path, Qt.ClipOperation.IntersectClip)
        if self.cover:
            side = min(self.cover.width(), self.cover.height())
            source = QRectF((self.cover.width() - side) / 2, (self.cover.height() - side) / 2, side, side)
            p.drawPixmap(rect, self.cover, source)
        else:
            p.fillRect(rect, self.glow)
            self.text(p, rect, "♪", int(rect.height() * 0.6), align=Qt.AlignmentFlag.AlignHCenter)
        p.restore()

    def draw_bars(self, p, right, cy, height=14):
        playing = self.track and self.track["playing"]
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self.light)
        t = time.monotonic()
        for i in range(4):
            wave = abs(math.sin(t * (2.1 + i * 0.7) + i * 1.3)) if playing else 0.0
            h = 3 + (height - 3) * wave
            p.drawRoundedRect(QRectF(right - 18 + i * 5, cy - h / 2, 3, h), 1.5, 1.5)

    def draw_idle(self, p, r):
        clock = datetime.now().strftime("%H:%M")
        if self.timer_end:
            self.text(p, QRectF(r.left() + 16, r.top(), 50, r.height()), clock, 13, bold=True)
            self.text(p, QRectF(r.right() - 74, r.top(), 60, r.height()), self.timer_left(), 13, self.light,
                      bold=True, align=Qt.AlignmentFlag.AlignRight)
            return
        if not self.power:
            self.text(p, r, clock, 13, bold=True, align=Qt.AlignmentFlag.AlignHCenter)
            return
        cy = r.center().y()
        self.text(p, QRectF(r.left() + 16, r.top(), 50, r.height()), clock, 13, bold=True)
        self.draw_battery(p, r.right() - 72, cy)
        self.text(p, QRectF(r.right() - 48, r.top(), 34, r.height()), f"{self.power[0]}%", 11,
                  GREY, align=Qt.AlignmentFlag.AlignRight)

    def draw_music(self, p, r):
        self.draw_cover(p, QRectF(r.left() + 7, r.top() + 5, 24, 24), 7)
        self.text(p, QRectF(r.left() + 40, r.top(), r.width() - (105 if self.timer_end else 80), r.height()),
                  self.track["title"], 13, bold=True)
        if self.timer_end:
            self.text(p, QRectF(r.right() - 64, r.top(), 50, r.height()), self.timer_left(), 12, self.light,
                      bold=True, align=Qt.AlignmentFlag.AlignRight)
        else:
            self.draw_bars(p, r.right() - 13, r.center().y())

    def draw_toast(self, p, r):
        if not self.toast:
            return
        kind, value = self.toast
        cy = r.center().y()
        if kind == "volume":
            self.draw_speaker(p, QPointF(r.left() + 25, cy))
            self.draw_slider(p, QRectF(r.left() + 46, cy - 2.5, 145, 5), 0 if self.muted else self.level)
            label = "Mute" if self.muted else f"{round(self.level * 100)}%"
            self.text(p, QRectF(r.right() - 54, r.top(), 40, r.height()), label, 12, GREY,
                      align=Qt.AlignmentFlag.AlignRight)
            return
        if kind in ("device", "caps", "timer", "privacy"):
            words = {"device": value, "privacy": value, "caps": f"Caps Lock {'on' if value else 'off'}", "timer": "Time's up!"}[kind]
            self.text(p, r.adjusted(18, 0, -18, 0), words, 13, self.light if kind == "timer" else WHITE, bold=True,
                      align=Qt.AlignmentFlag.AlignHCenter)
            return
        words = {"charging": "Charging", "unplugged": "On battery", "low": "Battery low"}[kind]
        self.draw_battery(p, r.left() + 18, cy)
        self.text(p, QRectF(r.left() + 52, r.top(), 130, r.height()), words, 13, bold=True)
        self.text(p, QRectF(r.right() - 64, r.top(), 46, r.height()), f"{value}%", 13,
                  RED if kind == "low" else GREEN if kind == "charging" else GREY,
                  align=Qt.AlignmentFlag.AlignRight)

    def draw_info(self, p, r):
        now = datetime.now()
        self.text(p, QRectF(r.left() + 22, r.top() + 12, 90, 34), now.strftime("%H:%M"), 26, bold=True)
        self.text(p, QRectF(r.left() + 108, r.top() + 14, 120, 34),
                  f"{now:%A}, {now.day} {now:%b}", 12, GREY)
        if self.power:
            self.draw_battery(p, r.right() - 78, r.top() + 31)
            self.text(p, QRectF(r.right() - 54, r.top() + 14, 36, 34), f"{self.power[0]}%", 11, GREY,
                      align=Qt.AlignmentFlag.AlignRight)
        y = r.top() + 68
        for x, name, value in ((r.left() + 22, "Processor", self.usage[0]),
                               (r.center().x() + 8, "Memory", self.usage[1])):
            self.text(p, QRectF(x, y - 9, 62, 18), name, 11, GREY)
            self.draw_slider(p, QRectF(x + 62, y - 2, 62, 4), value / 100)
            self.text(p, QRectF(x + 130, y - 9, 34, 18), f"{round(value)}%", 11, GREY)
        y = r.top() + 101
        if self.timer_end:
            self.text(p, QRectF(r.left() + 22, y - 12, 130, 24), f"Timer {self.timer_left()}", 13, self.light, bold=True)
            chips = (("timer_add", "+5 min"), ("timer_stop", "Cancel"))
        else:
            self.text(p, QRectF(r.left() + 22, y - 12, 80, 24), "Timer", 12, GREY)
            chips = (("timer_5", "5 min"), ("timer_15", "15 min"), ("timer_25", "25 min"))
        x = r.right() - 20 - len(chips) * 72 + 6
        for name, label in chips:
            self.chip(p, name, label, QRectF(x, y - 12, 66, 24))
            x += 72
        self.draw_brightness_row(p, r, r.top() + 144)
        self.draw_volume_row(p, r, r.top() + 178)

    def chip(self, p, name, label, area):
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(self.glow if self.over(area) else QColor(255, 255, 255, 32))
        p.drawRoundedRect(area, 12, 12)
        self.text(p, area, label, 11, align=Qt.AlignmentFlag.AlignHCenter)
        self.hits[name] = area

    def timer_left(self):
        return fmt_time(math.ceil(max(0.0, self.timer_end - time.monotonic())))

    def draw_player(self, p, r):
        t = self.track
        if not t:
            return
        left, right = r.left() + 20, r.right() - 20
        self.draw_cover(p, QRectF(left, r.top() + 14, 50, 50), 11)
        self.text(p, QRectF(left + 64, r.top() + 16, right - left - 96, 24), t["title"], 15, bold=True)
        self.text(p, QRectF(left + 64, r.top() + 39, right - left - 96, 20), t["artist"], 12, GREY)
        self.draw_bars(p, right, r.top() + 39, 18)
        if self.lines:
            self.text(p, QRectF(left, r.top() + 69, right - left, 20), self.line(), 13, self.light, bold=True,
                      align=Qt.AlignmentFlag.AlignHCenter, smallest=10)

        duration = t["duration"]
        y = r.top() + 102
        if duration > 0:
            position = self.drag_value * duration if self.drag == "seek" else self.position()
            self.text(p, QRectF(left, y - 9, 44, 18), fmt_time(position), 10, GREY)
            self.text(p, QRectF(right - 44, y - 9, 44, 18), fmt_time(duration), 10, GREY,
                      align=Qt.AlignmentFlag.AlignRight)
            bar = QRectF(left + 48, y - 2.5, right - left - 96, 5)
            self.draw_slider(p, bar, position / duration, knob=t["can_seek"])
            if t["can_seek"]:
                self.hits["seek"] = bar
        y = r.top() + 137
        cx = r.center().x()
        self.button(p, "shuffle", QPointF(cx - 124, y), t["can_shuffle"], t["shuffle"])
        self.button(p, "previous", QPointF(cx - 62, y), t["can_prev"])
        self.button(p, "play", QPointF(cx, y), True)
        self.button(p, "next", QPointF(cx + 62, y), t["can_next"])
        self.button(p, "repeat", QPointF(cx + 124, y), t["can_repeat"], t["repeat"] > 0)
        self.draw_volume_row(p, r, r.top() + 178)

    def draw_brightness_row(self, p, r, y):
        c = QPointF(r.left() + 31, y)
        p.setPen(round_pen(WHITE, 1.6))
        for i in range(8):
            a = i * math.pi / 4
            p.drawLine(QPointF(c.x() + 6 * math.cos(a), c.y() + 6 * math.sin(a)),
                       QPointF(c.x() + 8 * math.cos(a), c.y() + 8 * math.sin(a)))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(WHITE)
        p.drawEllipse(c, 3.5, 3.5)
        known = self.brightness is not None
        bar = QRectF(r.left() + 56, y - 2.5, r.width() - 120, 5)
        self.draw_slider(p, bar, self.brightness or 0, knob=known)
        if known:
            self.hits["brightness"] = bar
        label = f"{round(self.brightness * 100)}%" if known else "–"
        self.text(p, QRectF(r.right() - 58, y - 10, 40, 20), label, 11, GREY,
                  align=Qt.AlignmentFlag.AlignRight)

    def draw_volume_row(self, p, r, y):
        speaker = QPointF(r.left() + 31, y)
        self.draw_speaker(p, speaker)
        self.hits["mute"] = QRectF(speaker.x() - 14, y - 13, 28, 26)
        bar = QRectF(r.left() + 56, y - 2.5, r.width() - 120, 5)
        self.draw_slider(p, bar, 0 if self.muted else self.level, knob=True)
        self.hits["volume"] = bar
        label = "Mute" if self.muted else f"{round(self.level * 100)}%"
        self.text(p, QRectF(r.right() - 58, y - 10, 40, 20), label, 11, GREY,
                  align=Qt.AlignmentFlag.AlignRight)

    def draw_slider(self, p, bar, value, knob=False):
        value = clamp(value)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(TRACK)
        p.drawRoundedRect(bar, 2.5, 2.5)
        p.setBrush(self.light)
        if value > 0:
            p.drawRoundedRect(QRectF(bar.left(), bar.top(), max(5, bar.width() * value), bar.height()), 2.5, 2.5)
        if knob:
            p.setBrush(WHITE)
            p.drawEllipse(QPointF(bar.left() + bar.width() * value, bar.center().y()), 5.5, 5.5)

    def draw_speaker(self, p, c):
        x, y = c.x() - 9, c.y()
        body = QPainterPath(QPointF(x, y - 3))
        for dx, dy in ((4, -3), (9, -7), (9, 7), (4, 3), (0, 3)):
            body.lineTo(x + dx, y + dy)
        body.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(WHITE)
        p.drawPath(body)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(round_pen(WHITE, 1.6))
        if self.muted or self.level == 0:
            p.drawLine(QPointF(x + 12, y - 3), QPointF(x + 18, y + 3))
            p.drawLine(QPointF(x + 18, y - 3), QPointF(x + 12, y + 3))
            return
        for size in (4, 8) if self.level > 0.5 else (4,):
            p.drawArc(QRectF(x + 10 - size, y - size, size * 2, size * 2), -45 * 16, 90 * 16)

    def button(self, p, name, c, enabled, on=False):
        area = QRectF(c.x() - 18, c.y() - 18, 36, 36)
        if enabled:
            self.hits[name] = area
            if self.over(area):
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QColor(255, 255, 255, 28))
                p.drawEllipse(area)
        color = QColor(255, 255, 255, 60) if not enabled else self.light if on else WHITE
        x, y = c.x(), c.y()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(color)

        def triangle(ax, size, way):
            path = QPainterPath(QPointF(ax, y - size))
            path.lineTo(ax + way * size * 1.5, y)
            path.lineTo(ax, y + size)
            path.closeSubpath()
            p.drawPath(path)

        if name == "play":
            if self.track["playing"]:
                p.drawRoundedRect(QRectF(x - 8, y - 9, 5.5, 18), 1.5, 1.5)
                p.drawRoundedRect(QRectF(x + 2.5, y - 9, 5.5, 18), 1.5, 1.5)
            else:
                triangle(x - 6, 10, 1)
        elif name in ("next", "previous"):
            way = 1 if name == "next" else -1
            triangle(x - way * 7, 7, way)
            p.drawRoundedRect(QRectF(x + way * 5.5 - 1.25, y - 7, 2.5, 14), 1, 1)
        else:
            p.setBrush(Qt.BrushStyle.NoBrush)
            p.setPen(round_pen(color, 1.7))

            def arrow(ax, ay, way):
                p.drawLine(QPointF(ax, ay), QPointF(ax - way * 3, ay - 3))
                p.drawLine(QPointF(ax, ay), QPointF(ax - way * 3, ay + 3))

            if name == "shuffle":
                for a, b in ((-5, 5), (5, -5)):
                    path = QPainterPath(QPointF(x - 9, y + a))
                    path.cubicTo(x, y + a, x, y + b, x + 9, y + b)
                    p.drawPath(path)
                    arrow(x + 9, y + b, 1)
            else:
                p.drawRoundedRect(QRectF(x - 9, y - 5, 18, 10), 4, 4)
                p.setPen(QPen(QColor(0, 0, 0), 4))
                p.drawPoint(QPointF(x + 1, y - 5))
                p.drawPoint(QPointF(x - 1, y + 5))
                p.setPen(round_pen(color, 1.7))
                arrow(x + 3, y - 5, 1)
                arrow(x - 3, y + 5, -1)
                if self.track["repeat"] == 1:
                    self.text(p, QRectF(x + 5, y + 2, 12, 12), "1", 9, color, bold=True)

    # ------------------------------------------------------- controls
    def position(self):
        t = self.track
        age = t["age"] + time.monotonic() - t["read_at"]
        return live_position(t["position"], age, t["duration"], t["playing"], t["rate"])

    def hit(self, point):
        for name, area in self.hits.items():
            grow = 9 if self.is_slider(name) else 0
            if area.adjusted(-grow, -grow, grow, grow).contains(point):
                return name
        return None

    @staticmethod
    def is_slider(name):
        return bool(name) and (name in SLIDERS or name.startswith("app:"))

    def drag_to(self, x):
        bar = self.hits.get(self.drag)
        if bar is None:  # the song ended in the middle of a drag
            return
        self.drag_value = clamp((x - bar.left()) / bar.width())
        if self.drag == "volume":
            self.set_volume(self.drag_value)
        elif self.drag == "brightness":
            # Never fully dark, so the screen cannot be lost.
            self.brightness = max(0.05, self.drag_value)
            self.screen_light.set_level(self.brightness)
        elif self.drag.startswith("app:"):
            app = self.drag[4:]
            self.app_levels = [(n, self.drag_value, False) if n == app else (n, level, muted)
                               for n, level, muted in self.app_levels]
            self.mixer.set_app(app, self.drag_value)
        self.update()

    def set_volume(self, level):
        self.level, self.muted = clamp(level), False
        self.volume.set_level(self.level)
        self.update()

    def mousePressEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        name = self.hit(event.position())
        t = self.track
        if self.is_slider(name):
            self.drag = name
            self.drag_to(event.position().x())
        elif name == "mute":
            self.muted = not self.muted
            self.volume.set_muted(self.muted)
        elif name and name.startswith("tab:"):
            self.page = name[4:]
            self.mixer.watching = self.page == "sound"
            if self.page == "apps":
                self.load_launchers()
            self.refresh()
        elif name == "note":
            extras.open_app(self.toast[1]["aumid"])
            self.toast = None
            self.refresh()
        elif name == "mic":
            self.mic_muted = not self.mic_muted
            self.mixer.mute_mic(self.mic_muted)
        elif name and name.startswith("appmute:"):
            app = name[8:]
            for n, _, muted in self.app_levels:
                if n == app:
                    self.mixer.mute_app(app, not muted)
            self.app_levels = [(n, level, muted != (n == app)) for n, level, muted in self.app_levels]
        elif name == "do:screenshot":
            self.hide_for(2)  # so the island is not in the picture
            QTimer.singleShot(300, extras.screenshot)
        elif name == "do:lock":
            extras.lock()
        elif name == "do:dark":
            extras.set_dark_mode(not extras.dark_mode())
        elif name and name.startswith("open:"):
            extras.open_path(self.launchers[int(name[5:])][0])
        elif name == "timer_add":
            self.timer_end += 300
        elif name == "timer_stop":
            self.timer_end = None
        elif name and name.startswith("timer_"):
            self.timer_end = time.monotonic() + int(name[6:]) * 60
        elif t and name == "play":
            t["position"], t["age"], t["read_at"] = self.position(), 0.0, time.monotonic()
            t["playing"] = not t["playing"]
            self.media.play_pause()
        elif t and name == "next":
            self.media.next()
        elif t and name == "previous":
            self.media.previous()
        elif t and name == "shuffle":
            t["shuffle"] = not t["shuffle"]
            self.media.set_shuffle(t["shuffle"])
        elif t and name == "repeat":
            # Windows numbers these: 0 off, 1 this track, 2 whole list.
            t["repeat"] = {0: 2, 2: 1, 1: 0}[t["repeat"]]
            self.media.set_repeat(t["repeat"])
        self.update()

    def mouseMoveEvent(self, event):
        if self.drag:
            self.drag_to(event.position().x())

    def mouseReleaseEvent(self, event):
        if self.drag == "seek" and self.track:
            t = self.track
            t["position"], t["age"], t["read_at"] = (self.drag_value * t["duration"], 0.0,
                                                     time.monotonic())
            self.media.seek(t["position"])
        self.drag = None
        self.update()

    def wheelEvent(self, event):
        self.wheel += event.angleDelta().y()
        steps = int(self.wheel / 120)
        if steps:
            self.wheel -= steps * 120
            self.set_volume(self.level + steps * 0.02)
            self.show_toast("volume", self.level)

    def contextMenuEvent(self, event):
        menu = QMenu(self)
        startup = QAction("Open with Windows", menu, checkable=True, checked=sources.startup_enabled())
        startup.toggled.connect(sources.set_startup)
        compact = QAction("Shrink over maximized windows", menu, checkable=True, checked=self.compact_on)
        compact.toggled.connect(self.set_compact)
        lyrics = QAction("Show lyrics", menu, checkable=True, checked=self.lyrics_on)
        lyrics.toggled.connect(self.set_lyrics)
        notes = QAction("Show notifications", menu, checkable=True, checked=self.notes_on)
        notes.toggled.connect(self.set_notes)
        menu.addActions([startup, compact, lyrics, notes])
        menu.addSeparator()
        menu.addAction("Choose apps...", lambda: extras.open_path(extras.APPS))
        menu.addAction("Hide for 10 minutes", lambda: self.hide_for(600))
        menu.addAction("Quit", QApplication.quit)
        # The menu needs to be the active window, or clicking elsewhere would not close it.
        QTimer.singleShot(0, lambda: sources.user32.SetForegroundWindow(int(menu.winId())))
        self.menu_open = True
        menu.exec(event.globalPos())
        self.menu_open = False
        menu.deleteLater()

    def set_compact(self, on):
        self.compact_on = on
        self.settings.setValue("compact_over_maximized", on)
        self.refresh()

    def set_lyrics(self, on):
        self.lyrics_on = on
        self.settings.setValue("lyrics", on)
        self.lines, self.asked = [], None
        self.ask_lyrics()
        self.refresh()

    def set_notes(self, on):
        self.notes_on = on
        self.settings.setValue("notifications", on)
        self.waiting = []

    def hide_for(self, seconds):
        self.hidden_until = time.monotonic() + seconds
        self.hovered = False
        self.hide()


def main():
    handler = RotatingFileHandler(sources.ROOT / "island.log", maxBytes=200_000, backupCount=1,
                                  encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(message)s")
    sys.excepthook = lambda *error: log.error("crash", exc_info=error)

    if "--startup" in sys.argv:
        sources.set_startup(sys.argv[-1] == "on")
        print("Opens with Windows:", sources.startup_enabled())
        return 0
    if not sources.only_copy():
        return 0
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    media, volume, screen = sources.Media(), sources.Volume(), sources.Brightness()
    mixer, lyrics, notes = extras.Mixer(), extras.Lyrics(), extras.Notifications()
    island = Island(media, volume, screen, mixer, lyrics, notes)
    island.show()
    extras.APPS.mkdir(exist_ok=True)
    for source in (media, volume, screen, mixer, lyrics, notes):
        source.start()
    log.info("started")
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
