"""Draws every shape of the island into preview.png, without touching the real one."""
import time
from unittest.mock import MagicMock

from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPixmap
from PySide6.QtWidgets import QApplication

from island import SIZES, WINDOW, Island
from test_island import track

app = QApplication.instance() or QApplication([])
SCALE = 2
sheet = QPixmap(WINDOW[0] * 2 * SCALE, WINDOW[1] * 6 * SCALE)
sheet.setDevicePixelRatio(SCALE)
sheet.fill(QColor(40, 30, 60))
p = QPainter(sheet)

cover = QPixmap(200, 200)
q = QPainter(cover)
shade = QLinearGradient(0, 0, 200, 200)
shade.setColorAt(0, QColor(255, 150, 70))
shade.setColorAt(1, QColor(80, 40, 160))
q.fillRect(cover.rect(), shade)
q.end()

song = track(title="A song with quite a long name that has to be cut", artist="Some Artist")
cases = [
    dict(), dict(track=song), dict(toast=("volume", 0.64)), dict(toast=("charging", 47)),
    dict(toast=("low", 20), power=(20, False)), dict(hovered=True, page="tools"),
    dict(hovered=True, track=song | {"shuffle": True, "repeat": 1}, lines=[(0.0, "This is the line being sung now")]),
    dict(toast=("note", dict(app="WhatsApp", title="Sam", body="Are you coming tonight?", icon=b"", aumid="")),
         mic_apps=["Discord"], cam_apps=["Discord"]),
    dict(hovered=True, page="sound", track=song, mic_muted=False,
         app_levels=[("Spotify", 0.4, False), ("Discord", 0.9, False), ("Chrome", 1.0, True)]),
    dict(hovered=True, page="apps", track=song),
    dict(track=song, lines=[(0.0, "This is the line being sung now")], mic_apps=["Discord"], mic_muted=True),
    dict(hovered=True, page="tools", track=song, timer_end=time.monotonic() + 754),
]
for i, case in enumerate(cases):
    island = Island(*[MagicMock() for _ in range(6)], live=False)
    island.level, island.power, island.cover = 0.64, (47, i == 3), cover
    island.brightness, island.usage = 0.63, (12, 54)
    for name, value in case.items():
        setattr(island, name, value)
    if case.get("page") == "apps":
        island.load_launchers()
    island.refresh()
    island.frames.stop()
    island.w, island.h = SIZES[island.state]
    island.content = 1.0
    shot = QPixmap(WINDOW[0] * SCALE, WINDOW[1] * SCALE)
    shot.setDevicePixelRatio(SCALE)
    shot.fill(QColor(0, 0, 0, 0))
    island.render(shot)
    p.drawPixmap(i % 2 * WINDOW[0], i // 2 * WINDOW[1], shot)
p.end()
sheet.save("preview.png")
print("saved preview.png")
