"""Run with: .venv\\Scripts\\python.exe -m unittest -v"""
import os
import time
import unittest
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QPointF, Qt
from PySide6.QtGui import QMouseEvent, QWheelEvent
from PySide6.QtCore import QEvent
from PySide6.QtWidgets import QApplication

import logic
from island import SIZES, Island, right_to_left

app = QApplication.instance() or QApplication([])


def track(**changes):
    base = dict(key="k", title="Song", artist="Artist", cover=b"", playing=True, position=60.0,
                duration=200.0, age=0.0, rate=1.0, read_at=time.monotonic(), shuffle=False, repeat=0,
                can_seek=True, can_shuffle=True, can_repeat=True, can_next=True, can_prev=True)
    return base | changes


class LogicTests(unittest.TestCase):
    def test_state_order(self):
        choose = logic.choose_state
        self.assertEqual(choose("music", True, ("volume", 1), True), "player")
        self.assertEqual(choose("tools", False, None, False), "info")
        self.assertEqual(choose(None, True, ("volume", 1), True), "toast")
        self.assertEqual(choose(None, True, ("note", {}), True), "note")
        self.assertEqual(choose(None, True, None, True), "sliver")
        self.assertEqual(choose(None, True, None, False), "music")
        self.assertEqual(choose(None, True, None, False, True), "lyrics")
        self.assertEqual(choose(None, False, None, False, True), "idle")

    def test_lyrics(self):
        lines = logic.parse_lrc("[ar:Someone]\n[00:10.50]One\n[00:20.00][00:40.00]Two\n[00:30.00]")
        self.assertEqual([t for t, _ in lines], [10.5, 20, 30, 40])
        self.assertEqual([logic.current_line(lines, t) for t in (5, 11, 25, 31, 99)],
                         ["", "One", "Two", "", "Two"])
        self.assertEqual(logic.current_line([], 5), "")

    def test_reading_direction(self):
        self.assertTrue(right_to_left("... \u0645\u0631\u062d\u0628\u0627 hello"))
        self.assertFalse(right_to_left("Hello \u0645\u0631\u062d\u0628\u0627"))
        self.assertFalse(right_to_left("\u266a 12:30"))

    def test_time_to_the_next_line(self):
        lines = [(10.0, "a"), (12.0, "b")]
        self.assertEqual(logic.next_line_in(lines, 9.5), 0.5)
        self.assertEqual(logic.next_line_in(lines, 10.0), 2.0)
        self.assertIsNone(logic.next_line_in(lines, 12.0))
        self.assertIsNone(logic.next_line_in([], 1.0))

    def test_song_from_a_window_title(self):
        read = logic.title_song
        self.assertEqual(read("\u25b6 Wesh Ghadab - Hamo Bika"), ("Wesh Ghadab", "Hamo Bika", True))
        self.assertEqual(read("One - Two - Singer"), ("One - Two", "Singer", False))
        for other in ("Anghami", "Anghami - Play music", "", None, " - "):
            self.assertIsNone(read(other))

    def test_title_player_keeps_time(self):
        player = logic.TitlePlayer("anghami")
        self.assertIsNone(player.update(None, 0))
        first = player.update("\u25b6 A - X", 10)
        self.assertEqual((first["title"], first["artist"], first["playing"]), ("A", "X", True))
        self.assertFalse(first["timed"])  # joined in the middle of the song
        second = player.update("\u25b6 B - X", 20)
        self.assertTrue(second["timed"])
        self.assertEqual(second["position"], 0)
        self.assertEqual(player.update("\u25b6 B - X", 25)["position"], 5)
        self.assertEqual(player.update("B - X", 26)["position"], 6)
        self.assertEqual(player.update("B - X", 60)["position"], 6)  # paused
        self.assertEqual(player.update("\u25b6 B - X", 61)["position"], 6)
        self.assertEqual(player.update("\u25b6 B - X", 63)["position"], 8)

    def test_which_player_is_shown(self):
        pick = logic.pick_player
        on, off = {"playing": True}, {"playing": False}
        self.assertEqual(pick(on, off, "title"), "system")
        self.assertEqual(pick(off, on, "system"), "title")
        self.assertEqual(pick(off, off, "title"), "title")  # paused: stay on the last one
        self.assertEqual(pick(off, off, "system"), "system")
        self.assertEqual(pick(None, off, "system"), "title")
        self.assertEqual(pick(on, None, "title"), "system")
        self.assertIsNone(pick(None, None, "title"))

    def test_position_without_a_length(self):
        self.assertEqual(logic.live_position(10, 5, 0, True), 15)

    def test_buttons_reach_the_shown_player(self):
        import sources
        media = sources.Media()
        media._send = MagicMock()
        with patch("sources.press_key") as press:
            media.next()
            press.assert_not_called()
            media.source = "title"
            media.play_pause(), media.next(), media.previous()
        self.assertEqual([c.args[0] for c in press.call_args_list], [0xB3, 0xB0, 0xB1])
        media._send.assert_called_once()
        media.loop.close()

    def test_playback_is_asked_for_anew(self):
        """Windows updates a kept session up to 10 seconds late."""
        import asyncio
        import sources
        asked, reads = [], []

        class Manager:
            @staticmethod
            async def request_async():
                asked.append(len(asked))
                return MagicMock(get_current_session=lambda number=len(asked): number)

        class Stop(BaseException):
            pass

        media = sources.Media()

        async def read():
            reads.append(media.session)
            media.wake.set()
            if len(reads) == 3:
                raise Stop
        media._read = read
        with patch.dict("sys.modules", {"winrt.windows.media.control": MagicMock(
                GlobalSystemMediaTransportControlsSessionManager=Manager)}):
            with self.assertRaises(Stop):
                asyncio.run(media._main())
        media.loop.close()
        self.assertEqual(reads, [1, 2, 3])

    def test_cover_colors(self):
        glow, _ = logic.cover_colors([(200, 30, 30)] * 60 + [(128, 128, 128)] * 40)
        self.assertGreater(glow[0], glow[2] + 60)
        self.assertEqual(logic.cover_colors([(90, 90, 90)] * 50)[0], (120, 120, 135))
        self.assertEqual(logic.cover_colors([])[0], (120, 120, 135))

    def test_app_names(self):
        self.assertEqual([logic.app_title(n) for n in ("spotify.exe", "msedge.exe", "Code.exe")],
                         ["Spotify", "Edge", "VS Code"])

    def test_battery_events_fire_once(self):
        b = logic.BatteryEvents()
        self.assertIsNone(b.update(50, False))
        self.assertEqual(b.update(50, True), "charging")
        self.assertIsNone(b.update(51, True))
        self.assertEqual(b.update(51, False), "unplugged")
        self.assertEqual(b.update(20, False), "low")
        self.assertIsNone(b.update(19, False))
        self.assertEqual(b.update(10, False), "low")
        b.update(10, True)
        self.assertEqual(b.update(10, False), "low")

    def test_fullscreen(self):
        screen = (0, 0, 2880, 1800)
        self.assertTrue(logic.is_fullscreen(screen, screen, 0x90000000, "Game"))
        maximized = (-16, -16, 2896, 1816)
        self.assertFalse(logic.is_fullscreen(maximized, screen, 0x15CF0000, "Chrome_WidgetWin_1"))
        self.assertFalse(logic.is_fullscreen(screen, screen, 0x90000000, "WorkerW"))
        self.assertFalse(logic.is_fullscreen((0, 0, 800, 600), screen, 0x90000000, "Game"))

    def test_time(self):
        self.assertEqual(logic.fmt_time(65), "1:05")
        self.assertEqual(logic.fmt_time(3725), "1:02:05")
        self.assertEqual(logic.live_position(10, 5, 200, True), 15)
        self.assertEqual(logic.live_position(10, 5, 200, False), 10)
        self.assertEqual(logic.live_position(199, 5, 200, True), 200)


class ControlTests(unittest.TestCase):
    def setUp(self):
        self.media, self.volume, self.light = MagicMock(), MagicMock(), MagicMock()
        self.mixer, self.lyrics = MagicMock(), MagicMock()
        self.island = Island(self.media, self.volume, self.light, self.mixer, self.lyrics, MagicMock(),
                             live=False)
        self.island.lyrics_on = self.island.notes_on = True
        self.island.level = 0.5
        self.open(track())

    def open(self, value):
        self.island.track, self.island.hovered = value, True
        self.island.refresh()
        self.island.w, self.island.h = SIZES[self.island.state]
        self.island.grab()  # drawing records where the buttons are

    def mouse(self, kind, point):
        held = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else Qt.MouseButton.LeftButton
        event = QMouseEvent(kind, point, point, Qt.MouseButton.LeftButton, held,
                            Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(self.island, event)
        self.island.grab()

    def click(self, name):
        point = self.island.hits[name].center()
        self.mouse(QEvent.Type.MouseButtonPress, point)
        self.mouse(QEvent.Type.MouseButtonRelease, point)

    def test_track_buttons(self):
        for name, call in (("play", self.media.play_pause), ("next", self.media.next),
                           ("previous", self.media.previous)):
            self.click(name)
            call.assert_called_once()

    def test_shuffle_and_repeat(self):
        self.click("shuffle")
        self.media.set_shuffle.assert_called_once_with(True)
        for _ in range(3):
            self.click("repeat")
        self.assertEqual([c.args[0] for c in self.media.set_repeat.call_args_list], [2, 1, 0])

    def test_seek_only_on_release(self):
        bar = self.island.hits["seek"]
        self.mouse(QEvent.Type.MouseButtonPress, bar.center())
        end = QPointF(bar.left() + bar.width() * 0.75, bar.center().y())
        self.mouse(QEvent.Type.MouseMove, end)
        self.media.seek.assert_not_called()
        self.mouse(QEvent.Type.MouseButtonRelease, end)
        self.assertAlmostEqual(self.media.seek.call_args.args[0], 150, delta=1)

    def test_volume_drag_clamps(self):
        bar = self.island.hits["volume"]
        self.mouse(QEvent.Type.MouseButtonPress, bar.center())
        self.assertAlmostEqual(self.volume.set_level.call_args.args[0], 0.5, places=2)
        self.mouse(QEvent.Type.MouseMove, QPointF(bar.right() + 500, bar.center().y()))
        self.assertEqual(self.volume.set_level.call_args.args[0], 1.0)

    def test_mute_and_wheel(self):
        self.click("mute")
        self.volume.set_muted.assert_called_once_with(True)
        point = QPointF(240, 30)
        QApplication.sendEvent(self.island, QWheelEvent(
            point, point, QPoint(), QPoint(0, 120), Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False))
        self.assertAlmostEqual(self.volume.set_level.call_args.args[0], 0.52, places=2)

    def test_unsupported_controls_are_off(self):
        self.open(None)
        self.open(track(can_seek=False, can_shuffle=False, can_next=False))
        self.assertFalse({"seek", "shuffle", "next"} & set(self.island.hits))

    def test_volume_works_without_music(self):
        self.open(None)
        self.assertEqual(self.island.state, "info")
        self.assertIn("volume", self.island.hits)

    def test_tools_page_and_timer(self):
        self.island.brightness = 0.6
        self.click("tab:tools")
        self.assertEqual(self.island.state, "info")
        self.click("timer_5")
        self.assertAlmostEqual(self.island.timer_end - time.monotonic(), 300, delta=2)
        self.click("timer_add")
        self.assertEqual(self.island.timer_left()[:2], "10")
        self.click("timer_stop")
        self.assertIsNone(self.island.timer_end)
        self.click("tab:music")
        self.assertEqual(self.island.state, "player")

    def test_brightness_never_goes_dark(self):
        self.island.brightness = 0.6
        self.open(None)
        bar = self.island.hits["brightness"]
        self.mouse(QEvent.Type.MouseButtonPress, bar.center())
        self.mouse(QEvent.Type.MouseMove, QPointF(bar.left() - 100, bar.center().y()))
        self.assertEqual(self.light.set_level.call_args.args[0], 0.05)

    def test_timer_rings(self):
        self.island.hovered = False
        self.island.timer_end = time.monotonic() - 1
        with patch("island.winsound.PlaySound") as sound:
            self.island.poll_repaint()
        sound.assert_called_once()
        self.assertEqual(self.island.toast[0], "timer")

    def test_island_does_not_cover_its_menu(self):
        with patch("island.sources.front_window", return_value=(False, False)), \
                patch("island.sources.keep_on_top") as raised:
            self.island.show()
            self.island.menu_open = True
            self.island.poll_window()
            raised.assert_not_called()
            self.island.menu_open = False
            self.island.poll_window()
            raised.assert_called_once()
        self.island.hide()

    def test_app_volumes(self):
        self.island.app_levels = [("Spotify", 0.4, False), ("Chrome", 1.0, False)]
        self.click("tab:sound")
        self.assertTrue(self.mixer.watching)
        bar = self.island.hits["app:Spotify"]
        self.click("app:Spotify")
        self.assertEqual(self.mixer.set_app.call_args.args[0], "Spotify")
        self.assertAlmostEqual(self.mixer.set_app.call_args.args[1], 0.5, delta=0.01)
        self.click("appmute:Chrome")
        self.mixer.mute_app.assert_called_once_with("Chrome", True)
        self.assertEqual([a[2] for a in self.island.app_levels], [False, True])

    def test_mic_bubble(self):
        self.island.hovered = False
        self.island.mic_muted, self.island.mic_apps = False, []
        self.open_closed()
        self.assertNotIn("mic", self.island.hits)
        self.island.mic_apps = ["Discord"]
        self.island.grab()
        self.click("mic")
        self.mixer.mute_mic.assert_called_once_with(True)

    def open_closed(self):
        self.island.refresh()
        self.island.w, self.island.h = SIZES[self.island.state]
        self.island.grab()

    def test_notifications_queue_and_click(self):
        self.island.hovered = False
        note = dict(app="WhatsApp", title="Sam", body="Hello", icon=b"", aumid="App!Id")
        self.island.show()
        self.island.on_note(note)
        self.island.on_note(note | {"title": "Lee"})
        self.island.next_note(time.monotonic())
        self.open_closed()
        self.assertEqual((self.island.state, len(self.island.waiting)), ("note", 1))
        with patch("island.extras.open_app") as opened:
            self.click("note")
        opened.assert_called_once_with("App!Id")
        self.island.hide()
        self.island.waiting = []
        self.island.on_note(note)  # hidden for a full-screen game
        self.assertEqual(self.island.waiting, [])

    def test_lyrics_belong_to_the_song(self):
        self.island.hovered = False
        self.island.on_media(track(key=("Spotify.exe", "A", "B")))
        self.lyrics.ask.assert_called_once()
        self.island.on_lyrics((("Spotify.exe", "old", "B"), 200), [(0.0, "wrong")])
        self.assertEqual(self.island.lines, [])
        self.island.on_lyrics((("Spotify.exe", "A", "B"), 200), [(0.0, "right")])
        self.assertEqual((self.island.state, self.island.line()), ("lyrics", "right"))
        self.island.on_media(track(key=("Spotify.exe", "C", "B")))
        self.assertEqual(self.island.lines, [])

    def test_line_changes_on_time(self):
        self.island.hovered = False
        self.island.on_media(track(position=60.0))
        self.island.lines = [(0.0, "one"), (60.1, "two")]
        self.island.refresh()
        self.island.frames.stop()
        self.island.update = MagicMock()
        self.island.poll_repaint()
        self.island.update.reset_mock()
        end = time.monotonic() + 0.25
        while time.monotonic() < end and not self.island.update.called:
            QApplication.processEvents()
        self.assertTrue(self.island.update.called)
        self.assertEqual(self.island.line(), "two")

    def test_lyrics_when_the_length_arrives_late(self):
        self.island.hovered = False
        song = ("Spotify.exe", "New", "B")
        self.island.on_media(track(key=song, duration=154.0))  # still the old song's length
        self.island.on_lyrics((song, 154), [])
        self.island.on_media(track(key=song, duration=206.1))
        self.assertEqual(self.lyrics.ask.call_count, 2)
        self.island.on_lyrics((song, 206), [(0.0, "found")])
        self.assertEqual(self.island.line(), "found")

    def test_lyrics_retry_after_no_connection(self):
        self.island.hovered = False
        song = track(key=("Spotify.exe", "New", "B"))
        self.island.on_media(song)
        self.island.on_lyrics(self.island.asked, None)
        self.island.on_media(song)
        self.assertEqual(self.lyrics.ask.call_count, 1)  # waits first
        self.island.lyrics_wait = 0
        self.island.on_media(song)
        self.assertEqual(self.lyrics.ask.call_count, 2)

    def test_no_lyrics_when_the_position_is_unknown(self):
        song = track(key=("anghami", "A", "B"), duration=0.0)
        self.island.on_media(song | {"timed": False})
        self.lyrics.ask.assert_not_called()
        self.island.on_media(song | {"timed": True})
        self.lyrics.ask.assert_called_once()

    def test_browser_titles_are_never_looked_up(self):
        from extras import Lyrics
        source = Lyrics()
        source.ask(track(key=("Chrome", "A video", "Someone")))
        self.assertTrue(source.jobs.empty())
        source.ask(track(key=("Spotify.exe", "A song", "Someone")))
        self.assertFalse(source.jobs.empty())

    def test_quick_buttons(self):
        with patch("island.extras.lock") as lock, patch("island.extras.set_dark_mode") as dark, \
                patch("island.extras.dark_mode", return_value=True):
            self.click("tab:apps")
            self.click("do:lock")
            self.click("do:dark")
        lock.assert_called_once()
        dark.assert_called_once_with(False)


if __name__ == "__main__":
    unittest.main()
