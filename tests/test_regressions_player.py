"""Bugs in playback, the control socket and the cover cache found in the review before 0.1.6."""

import io
import os
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest import mock

from tests.test_library import FIX
from tests.test_player import run_until
from tests.test_regressions import AUDIO, Web, WithLibrary, item

ROOT = Path(__file__).resolve().parent.parent
RATE = 8000


def sound(seconds):
    """A WAV file of silence: RATE bytes a second, and its header says exactly how long it is."""
    out = io.BytesIO()
    with wave.open(out, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(1)
        handle.setframerate(RATE)
        handle.writeframes(b"\x80" * RATE * seconds)
    return out.getvalue()


class Media:
    """Answers like a media host, with ranges. slow: seconds before it does. cut: the connection ends after this many
    bytes of the file, and with `gone` the host answers no more after that."""

    def __init__(self, data, slow=0.0, cut=0, gone=False):
        self.data, self.slow, self.cut, self.gone, self.closed, self.asked = data, slow, cut, gone, False, []

    def __call__(self, handler):
        wanted = handler.headers.get("Range")
        self.asked.append(wanted)
        if self.closed:
            handler.close_connection = True
            return
        time.sleep(self.slow)
        start = int(wanted[6:].split("-")[0]) if wanted else 0
        handler.send_response(206 if wanted else 200)
        for name, value in {"Content-Type": "audio/x-wav", "Accept-Ranges": "bytes", "Content-Length": len(self.data) - start,
                            "Content-Range": f"bytes {start}-{len(self.data) - 1}/{len(self.data)}"}.items():
            handler.send_header(name, str(value))
        handler.end_headers()
        try:
            handler.wfile.write(self.data[start:max(start, self.cut) if self.cut else None])
        except OSError:
            return
        if self.cut:
            self.closed = self.gone
            handler.close_connection = True


@unittest.skipUnless(shutil.which("mpv"), "mpv not installed")
class Playback(WithLibrary):
    def setUp(self):
        super().setUp()
        from omapod import config
        from omapod.events import bus
        from omapod.player.controller import PlayerController

        bus.attach_main_loop()
        self.player = self.library.player = PlayerController(self.library, self.settings, config.paths)
        self.addCleanup(self.player.shutdown)
        self.settings.set("smart_mark_played_secs", 0)
        self.actions = []
        self.library.sync_action = lambda episode, action, *rest: self.actions.append((episode.id, action, *rest))

    def episodes(self, **media):
        """One podcast with an episode for each name; the answer the server gives for it."""
        for name, answer in media.items():
            self.web.routes[f"/{name}.wav"] = answer
        feed_id = self.subscribe(*(item(name, f"{self.web.base}/{name}.wav", name, 1_760_000_000 + n)
                                   for n, name in enumerate(media)))
        by_guid = {e.guid: e.id for e in self.db.get_episodes(feed_id=feed_id)}
        return [by_guid[name] for name in media]

    def plays(self, episode_id, seconds=12):
        self.assertTrue(run_until(lambda: self.player.current_id() == episode_id and self.player.status == "playing",
                                  seconds), (self.player.current_id(), self.player.status, self.player.error))

    def rest(self, seconds):
        run_until(lambda: False, seconds)

    def test_pausing_an_episode_that_is_still_loading(self):
        """It started all the same as soon as it was there, and only then."""
        slow, = self.episodes(slow=Media(sound(20), slow=1.0))
        self.player.play_episode(slow)
        self.rest(0.3)
        self.player.pause()
        self.assertTrue(run_until(lambda: self.player.loaded, 8))
        self.rest(0.7)
        self.assertEqual((self.player.status, self.player.position, self.player.mpv.get("pause")), ("paused", 0, True))
        self.player.play()
        self.plays(slow)

    def test_moving_in_an_episode_that_is_still_loading(self):
        slow, = self.episodes(slow=Media(sound(60), slow=1.0))
        self.player.play_episode(slow)
        self.rest(0.3)
        self.player.seek(30_000)
        self.plays(slow)
        self.rest(0.8)
        self.assertGreaterEqual(self.player.position, 30_000)
        self.assertGreaterEqual(self.player.mpv.get("time-pos"), 30)

    def test_a_network_that_goes_does_not_finish_the_episode(self):
        """The episode was marked as played in the middle, went out of the queue, and the next one started."""
        cut, after = self.episodes(cut=Media(sound(40), cut=12 * RATE, gone=True), after=Media(sound(20)))
        self.library.add_to_queue([cut, after])
        self.settings.set("speed", 4.0)
        self.player.play_episode(cut)
        self.plays(cut)
        self.assertTrue(run_until(lambda: self.player.status != "playing" and self.player.error, 25))
        episode = self.db.get_episode(cut)
        self.assertEqual((self.player.current_id(), self.player.status, episode.is_played), (cut, "paused", False))
        # mpv reports the end up to a second before its sound is over, which is four seconds of the episode here
        self.assertTrue(8_000 < episode.position <= 12_500, episode.position)
        self.assertEqual(self.library.queue_ids(), [cut, after])
        self.assertEqual((self.actions[-1][:2], self.actions[-1][3]), ((cut, "play"), episode.position // 1000))

    def test_a_network_that_comes_back_goes_on_where_it_was(self):
        host = Media(sound(40), cut=8 * RATE, gone=True)
        cut, after = self.episodes(cut=host, after=Media(sound(20)))
        self.library.add_to_queue([cut, after])
        self.settings.set("speed", 4.0)
        opened = []
        real = self.player._open

        def reopen(*args, **more):
            if opened:
                host.closed, host.cut = False, 0  # back just in time
            opened.append(self.player.position)
            return real(*args, **more)

        self.player._open = reopen
        self.player.play_episode(cut)
        self.assertTrue(run_until(lambda: self.player.position > 9_000, 20), (opened, self.player.position))
        self.assertEqual((self.player.current_id(), len(opened)), (cut, 2), opened)
        self.assertTrue(4_000 < opened[1] <= 8_500, opened)
        self.player.seek(37_000)
        self.plays(after, 20)
        self.assertTrue(self.db.get_episode(cut).is_played)
        self.assertEqual(len(opened), 3)  # the episode, the episode again, the next one

    def test_an_episode_that_is_shorter_than_it_says_still_ends(self):
        """The length of many MP3 files is an estimate. What ends at the same place twice is over."""
        short = sound(30)[:9 * RATE]
        wrong, after = self.episodes(wrong=(200, {"Content-Type": "audio/x-wav"}, short), after=Media(sound(20)))
        self.library.add_to_queue([wrong, after])
        self.settings.set("speed", 4.0)
        self.player.play_episode(wrong)
        self.plays(after, 40)
        self.assertTrue(self.db.get_episode(wrong).is_played)

    def test_a_player_that_died_does_not_take_the_next_one_along(self):
        """Its last message, read after a new mpv was started, made omaPOD forget the new one: it kept playing, and
        nothing could stop it any more."""
        first, second = self.episodes(first=Media(sound(30)), second=Media(sound(30)))
        self.player.play_episode(first)
        self.plays(first)
        old = self.player.mpv
        old.process.kill()
        deadline = time.monotonic() + 5
        while old.alive and time.monotonic() < deadline:
            time.sleep(0.01)
        self.player.play_episode(second)
        self.plays(second)
        self.assertIsNotNone(self.player.mpv)
        self.assertTrue(self.player.mpv.alive)

    def test_mpv_ends_with_omapod_however_that_ends(self):
        code = ("from tests.test_library import make_env\nfrom omapod import config\n"
                "from omapod.player.controller import PlayerController\nimport time\n"
                "tmp, settings, db, library = make_env()\nplayer = PlayerController(library, settings, config.paths)\n"
                "assert player.ensure_mpv()\nprint(player.mpv.process.pid, tmp, flush=True)\ntime.sleep(60)")
        child = subprocess.Popen([sys.executable, "-B", "-c", code], cwd=ROOT, stdout=subprocess.PIPE, text=True)
        self.addCleanup(child.stdout.close)
        pid, folder = child.stdout.readline().split()
        self.addCleanup(shutil.rmtree, folder, True)
        child.kill()
        child.wait()

        def gone():
            try:
                return b"mpv" not in Path(f"/proc/{pid}/cmdline").read_bytes()
            except OSError:
                return True

        self.addCleanup(lambda: gone() or os.kill(int(pid), signal.SIGKILL))
        self.wait(gone, 5)

    def test_nothing_keeps_playing_when_the_position_cannot_be_saved(self):
        first, = self.episodes(first=Media(sound(30)))
        self.player.play_episode(first)
        self.plays(first)
        process = self.player.mpv.process
        with mock.patch.object(self.library, "save_position", side_effect=sqlite3.OperationalError("disk full")), \
                self.assertRaises(sqlite3.OperationalError):
            self.player.shutdown()
        self.assertIsNotNone(process.poll())

    def test_times_beyond_all_bounds(self):
        first, second = self.episodes(first=Media(sound(30)), second=Media(sound(30)))
        self.player.play_episode(first, start=False, start_at=10 ** 25)
        self.player.seek(10 ** 25)
        self.player.play_episode(second, start=False)
        self.player.seek(float("inf"))
        self.player.stop()
        self.assertLess(self.db.get_episode(first).position, 2 ** 53)
        self.db.set_meta("current_episode", str(10 ** 25))  # an imported library can name any
        self.player.restore_last()
        self.assertIsNone(self.player.episode)

    def test_the_other_devices_learn_where_it_was_stopped(self):
        """Also when it was unloaded rather than paused, and when it was heard again from an earlier place on."""
        first, = self.episodes(first=Media(sound(60)))
        self.player.play_episode(first, start_at=20_000)
        self.plays(first)
        self.player.pause()
        self.player.seek(5_000)
        self.player.play()
        self.rest(1.6)
        self.player.pause()
        self.assertEqual([action[2:4] for action in self.actions[-1:]], [(5, 6)])
        del self.actions[:]
        self.player.play()
        self.rest(1.6)
        self.player.seek(2_000)
        self.rest(1.6)
        self.player.stop()
        self.assertEqual([action[2:4] for action in self.actions], [(2, 3)])

    def test_an_episode_whose_file_is_gone_stops_the_one_before(self):
        folder = Path(self.tmp) / "books"
        folder.mkdir()
        shutil.copy(FIX / "tone.mp3", folder / "book.mp3")
        local = self.db.get_episodes(feed_id=self.library.add_local_folder(str(folder)))[0].id
        (folder / "book.mp3").unlink()
        first, = self.episodes(first=Media(sound(30)))
        self.player.play_episode(first)
        self.plays(first)
        self.player.play_episode(local)
        self.rest(0.5)
        self.assertEqual((self.player.status, bool(self.player.error)), ("paused", True))
        self.assertIsNone(self.player.mpv.get("path"))

    def test_an_episode_downloaded_meanwhile_plays_from_the_disk(self):
        self.web.routes["/tone.wav"] = (200, AUDIO, (FIX / "tone.mp3").read_bytes())
        episode_id, = self.episodes(tone=self.web.routes["/tone.wav"])
        self.db.set_meta("current_episode", episode_id)
        self.player.restore_last()
        downloads = self.manager()
        self.library.download([episode_id])
        self.assertTrue(run_until(lambda: self.db.get_episode(episode_id).is_downloaded and not downloads.active_ids()))
        self.player.play()
        self.plays(episode_id)
        self.assertEqual(self.player.mpv.get("path"), self.db.get_episode(episode_id).file_path)

    def test_a_favorite_set_elsewhere_shows_in_the_player(self):
        first, = self.episodes(first=Media(sound(30)))
        self.player.play_episode(first, start=False)
        self.library.set_favorite([first])
        self.assertTrue(run_until(lambda: self.player.state()["episode"]["favorite"], 2))

    def test_an_address_with_a_space_plays(self):
        self.web.routes["/Folge%201.wav"] = Media(sound(20))
        feed_id = self.subscribe(item("1", self.web.base + "/Folge 1.wav"))
        episode_id = self.db.get_episodes(feed_id=feed_id)[0].id
        self.player.play_episode(episode_id)
        self.plays(episode_id)

    def test_another_choice_while_a_start_waits_for_the_other_devices(self):
        first, = self.episodes(first=Media(sound(30)))
        self.player.play_episode(first, start=False)
        self.assertTrue(run_until(lambda: self.player.loaded, 8))
        self.player.sync_check = lambda done, follow: True
        self.player.play()
        self.assertEqual(self.player.status, "loading")
        self.player.sync_check = None
        self.assertFalse(self.player.play_episode(10 ** 6))  # none of the library
        self.assertEqual(self.player.status, "paused")
        # What another device did in the meantime stays as it is.
        self.player.sync_check = lambda done, follow: True
        self.player.play()
        self.db.update_episode(first, position=0, state=1)
        self.player.position = 7_000
        self.assertTrue(self.player.adopt_remote(first, 0, "finished"))
        self.assertEqual((self.db.get_episode(first).position, self.player.status), (0, "idle"))


class Messages(unittest.TestCase):
    def test_what_is_no_message_does_not_end_the_reader(self):
        """After a line that is a list, or nested very deeply, omaPOD heard no more of mpv."""
        from omapod.player.mpv import Mpv

        heard = []
        ours, theirs = socket.socketpair()
        self.addCleanup(ours.close)
        reader = threading.Thread(target=Mpv(heard.append)._read_loop, args=(ours,), daemon=True)
        reader.start()
        theirs.sendall(b'[1]\n7\n' + b"[" * 100_000 + b'\n{"event": "chapters", "data": "Caf\xe9 \\ud800"}\n{"eve')
        theirs.sendall(b'nt": "last"}\n')
        theirs.close()
        reader.join(5)
        self.assertEqual(heard, [{"event": "chapters", "data": "Caf\ufffd ?"}, {"event": "last"},
                                 {"event": "omapod-mpv-exit"}])

    def test_commands_of_a_program_that_hangs_up_at_once(self):
        import tempfile

        from omapod.events import bus
        from omapod.player.ipc import ControlServer

        bus.attach_main_loop()
        folder = tempfile.mkdtemp(prefix="omapod-test-")
        self.addCleanup(shutil.rmtree, folder, True)
        server = ControlServer(mock.Mock(), mock.Mock(), mock.Mock(), mock.Mock(), os.path.join(folder, "c.sock"))
        server.snapshot = lambda: {"type": "state"}
        done = []
        server.execute = lambda command, args: done.append(command) or True
        self.assertTrue(server.start())
        self.addCleanup(server.stop)
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.connect(os.path.join(folder, "c.sock"))
        self.assertTrue(run_until(lambda: server.clients, 5))
        client.sendall(b'{"cmd": "pause"}\n' + b"[" * 100_000 + b'\n[1]\n{"cmd": "rewind"}\n')
        client.close()
        run_until(lambda: len(done) == 2, 3)
        self.assertEqual(done, ["pause", "rewind"])
        self.assertTrue(run_until(lambda: not server.clients, 3))


class Covers(unittest.TestCase):
    def setUp(self):
        import tempfile

        from omapod.core.images import ImageCache

        self.web = Web()
        self.addCleanup(self.web.close)
        folder = Path(tempfile.mkdtemp(prefix="omapod-test-"))
        self.addCleanup(shutil.rmtree, folder, True)
        self.cache = ImageCache(folder / "images")
        self.addCleanup(self.cache._pool.shutdown)

    def png(self):
        import gi

        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf

        pixbuf = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, 600, 600)
        pixbuf.fill(0x336699FF)
        return pixbuf.save_to_bufferv("png", [], [])[1]

    def ask(self, url, *sizes):
        got, done = {}, threading.Semaphore(0)
        for size in sizes:
            self.cache.request(url, size, lambda path, size=size: (got.__setitem__(size, path), done.release()))
        for _size in sizes:
            self.assertTrue(done.acquire(timeout=20))
        return got

    def test_one_cover_in_several_sizes_is_one_download(self):
        """Lists, the player and the bar ask at the same time. Their downloads wrote into the same file."""
        picture = self.png() + b"\0" * 2_000_000

        def slowly(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "image/png")
            handler.send_header("Content-Length", str(len(picture)))
            handler.end_headers()
            for start in range(0, len(picture), 500_000):
                handler.wfile.write(picture[start:start + 500_000])
                time.sleep(0.005)

        for number in range(12):
            self.web.routes[f"/{number}.png"] = slowly
            got = self.ask(f"{self.web.base}/{number}.png", 64, 256, 512)
            self.assertTrue(all(path and os.path.getsize(path) for path in got.values()), got)
        self.assertEqual(len(self.web.requests), 12)
        self.assertEqual([p.name for p in self.cache.folder.iterdir() if p.suffix in (".part", ".tmp")], [])

    def test_the_login_page_of_a_network_does_not_become_the_cover(self):
        url = self.web.base + "/cover.png"
        self.web.routes["/cover.png"] = (200, {"Content-Type": "text/html"}, b"<html>Welcome to our hotel")
        self.assertEqual(self.ask(url, 64), {64: None})
        self.web.routes["/cover.png"] = (200, {"Content-Type": "image/png"}, self.png())
        self.cache._failed.clear()  # ten minutes later
        self.assertTrue(self.ask(url, 64)[64])


if __name__ == "__main__":
    unittest.main()
