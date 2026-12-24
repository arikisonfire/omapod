"""Bugs in the synchronization found in the reviews before 0.1.6, 0.1.7 and 0.1.8, a test for each."""

import copy
import json
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from tests.fakeserver import FakeServer
from tests.test_library import FIX, make_env


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


FUTURE = "2099-01-01T00:00:00"


class MainLoop:
    """Keeps what other threads hand to the main thread until it gets to it, as GLib does."""

    def __init__(self):
        self.waiting = []

    def idle_add(self, function, *args):
        self.waiting.append((function, args))

    def run(self):
        while self.waiting:
            function, args = self.waiting.pop(0)
            assert not function(*args), "GLib would call it again and again"


class SyncCase(unittest.TestCase):
    def setUp(self):
        self.tmp, self.settings, self.db, self.library = make_env()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self.db.close)
        self.server = self.another_server()
        self.feed = self.server.base + "/feed.xml"

    def another_server(self):
        server = FakeServer(str(FIX / "tone.mp3")).__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        return server

    def login(self, server, provider="nextcloud"):
        return {"provider": provider, "server": server.base, "username": "user", "password": "pass",
                "device_id": "omapod-test"}

    def service(self, provider="nextcloud"):
        from omapod.config import Credentials
        from omapod.sync.service import SyncService

        self.credentials = Credentials(Path(self.tmp) / "creds.json")
        self.credentials.save({"sync": self.login(self.server, provider)})
        self.settings.set("sync_provider", provider)
        service = SyncService(self.library, self.settings, self.credentials)
        self.addCleanup(service.close)
        return service

    def subscribe(self):
        """The podcast of the fake server; {guid: id} of its episodes."""
        feed_id = self.library.subscribe_url(self.feed)
        return {e.guid: e.id for e in self.db.get_episodes(feed_id=feed_id)}

    def numbered(self):
        """Subscribes, and returns the ids of episodes 1, 2 and 3 (the first has no identifier in the feed)."""
        self.subscribe()
        titles = {e.title: e.id for e in self.db.get_episodes()}
        return [next(titles[title] for title in titles if title.startswith(f"Episode {n}")) for n in (1, 2, 3)]

    def runs(self, service):
        self.assertTrue(service.run(), self.settings.get("sync_last_error"))

    def action(self, number, when, position=None, action="play", **more):
        episode = {2: "/ep2.m4a", 3: "/ep3.mp3"}[number]
        times = {} if position is None else {"started": 0, "position": position, "total": 3723}
        return {"podcast": self.feed, "episode": self.server.base + episode, "guid": f"ep-{number}", "action": action,
                "timestamp": when, **times, **more}

    def position(self, episode_id):
        return self.db.get_episode(episode_id).position // 1000


class Synchronizing(SyncCase):
    # ------------------------------------------------------------ a sync that cannot finish

    def test_a_disk_that_is_full_for_a_moment(self):
        """The first failure kept the lock: nothing was synchronized any more until omaPOD was started again."""
        service, real = self.service(), self.settings.set

        def full(key, value):
            if key.startswith("sync_"):
                raise OSError("No space left on device")
            real(key, value)

        with mock.patch.object(self.settings, "set", full):
            self.assertFalse(service.run())
        self.assertFalse(service.running)
        self.runs(service)

    def test_a_login_while_a_sync_is_under_way(self):
        """The bookmarks of the account before were kept for the new one, whose first sync then sent nothing."""
        from omapod.sync.providers import Nextcloud

        self.subscribe()
        service, other, real = self.service(), self.another_server(), Nextcloud.get_episode_actions

        def meanwhile(provider, since):
            changes = real(provider, since)
            service.set_account(self.login(other))
            return changes

        with mock.patch.object(Nextcloud, "get_episode_actions", meanwhile):
            self.assertFalse(service.run())
        self.assertEqual([self.settings.get(key) for key in ("sync_last_subscriptions", "sync_last_actions",
                                                            "sync_last_success", "sync_last_error")], [0, 0, None, ""])
        self.runs(service)
        self.assertTrue(other.sync.subscriptions[self.feed][0])

    def test_a_logout_while_a_sync_is_under_way(self):
        """The login just forgotten was written into the file again."""
        from omapod.sync import service as module
        from omapod.sync.providers import Nextcloud, SubscriptionChanges

        def meanwhile(provider, since):
            if self.settings.get("sync_provider"):
                self.settings.set("sync_provider", "")
                self.credentials.set("sync", None)
            return SubscriptionChanges()

        service = self.service()
        with mock.patch.object(module, "https_upgrade", lambda server: "https://127.0.0.1:1"), \
                mock.patch.object(Nextcloud, "get_subscription_changes", meanwhile):
            self.assertFalse(service.run())
        self.assertEqual(self.credentials.load(), {})

    # ------------------------------------------------------------ several at once

    def held(self, service):
        """Starts a light sync that waits for the server; returns what lets it go on."""
        from omapod.sync.providers import Nextcloud

        real, reached, go = Nextcloud.get_episode_actions, threading.Event(), threading.Event()

        def waits(provider, since):
            if not reached.is_set():
                reached.set()
                go.wait(10)
            return real(provider, since)

        patched = mock.patch.object(Nextcloud, "get_episode_actions", waits)
        patched.start()
        self.addCleanup(patched.stop)
        return reached, go

    def test_synchronize_now_during_a_light_sync(self):
        """It did nothing at all, without a word."""
        self.subscribe()
        service = self.service()
        self.runs(service)
        reached, go = self.held(service)
        light = threading.Thread(target=service.pull)
        light.start()
        self.assertTrue(reached.wait(5))
        results = []
        clicked = [threading.Thread(target=lambda: results.append(service.run())) for _click in range(3)]
        for thread in clicked:
            thread.start()
        time.sleep(0.2)
        go.set()
        for thread in [light, *clicked]:
            thread.join(20)
        self.assertEqual(sorted(results), [False, False, True])  # three clicks, one sync

    def test_a_second_sync_while_one_is_under_way(self):
        self.subscribe()
        service = self.service()
        reached, go = self.held(service)
        first = threading.Thread(target=service.run)
        first.start()
        self.assertTrue(reached.wait(5))
        self.assertFalse(service.run())  # at once
        go.set()
        first.join(20)
        self.assertTrue(self.settings.get("sync_last_success"))

    # ------------------------------------------------------------ clocks

    def test_times_at_the_edge_of_the_calendar(self):
        from omapod.sync.service import parse_timestamp

        episodes, service = self.subscribe(), self.service("gpodder")
        edges = ["0001-01-01T00:00:00+05:00", "9999-12-31T23:59:59-05:00"]
        for edge in edges:
            self.assertIsNone(parse_timestamp(edge))
        when = self.server.sync.tick()
        self.server.sync.actions += [(when, self.action(3, edge, 100)) for edge in edges]
        self.server.sync.actions.append((when, self.action(2, stamp(time.time()), 700)))
        self.runs(service)
        self.assertEqual(self.position(episodes["ep-2"]), 700)

    def test_a_device_whose_clock_is_ahead(self):
        """Its time was taken for real. Whatever happened to the episode after that did not count any more, and the
        player did not follow another device again."""
        episodes, service = self.subscribe(), self.service("gpodder")
        self.server.sync.add_actions([self.action(3, FUTURE, 600)])
        self.runs(service)
        episode = self.db.get_episode(episodes["ep-3"])
        self.assertEqual(episode.position, 600_000)
        self.assertLessEqual(max(episode.last_played // 1000, episode.completed_at), time.time() + 1)
        # Heard here meanwhile: the server repeats that action, which counts only once.
        self.db.update_episode(episode.id, position=900_000, last_played=int(time.time() * 1000))
        self.runs(service)
        self.assertEqual(self.position(episode.id), 900)
        # The same episode later on another device, then another one.
        self.server.sync.add_actions([self.action(3, stamp(time.time() + 5), 1200)])
        self.runs(service)
        self.assertEqual(self.position(episode.id), 1200)
        self.server.sync.add_actions([self.action(2, stamp(time.time() + 10), 300)])
        self.runs(service)
        self.assertEqual(self.position(episodes["ep-2"]), 300)
        self.assertEqual(self.db.get_meta("current_episode"), str(episodes["ep-2"]))

    def test_the_newest_action_is_not_the_one_of_a_clock_that_is_ahead(self):
        from omapod.sync.service import newest_actions

        now = time.time()
        ahead, real, older = (self.action(3, when, position) for when, position in
                              ((FUTURE, 600), (stamp(now), 1200), (stamp(now - 60), 900)))
        for order in ((ahead, real, older), (older, real, ahead), (real, ahead, older)):
            self.assertEqual([a["position"] for a in newest_actions(order, [])], [1200])
        self.assertEqual(newest_actions([ahead], [])[0]["position"], 600)
        self.assertEqual(newest_actions([real], [ahead])[0]["position"], 1200)  # the clock here was the wrong one

    def test_times_an_earlier_version_took_for_real(self):
        episodes, service = self.subscribe(), self.service("gpodder")
        self.runs(service)
        future = int(datetime(2099, 1, 1, tzinfo=timezone.utc).timestamp())
        for episode_id in episodes.values():
            self.db.update_episode(episode_id, last_played=future * 1000, completed_at=future, position=600_000)
        keys = [f"{kind}:{value}" for kind, value in (("guid", "ep-2"), ("guid", "ep-3"),
                                                     ("url", self.server.base + "/ep2.m4a"),
                                                     ("url", self.server.base + "/ep3.mp3"))]
        self.db.execute("DELETE FROM sync_seen")
        for key in keys:
            self.db.execute("INSERT INTO sync_seen(key, ts) VALUES(?, ?)", (key, future))
        # What it applied then does not come again, what happens now counts.
        self.server.sync.add_actions([self.action(3, FUTURE, 600), self.action(2, stamp(time.time()), 700)])
        self.db.update_episode(episodes["ep-3"], position=900_000)
        self.runs(service)
        self.assertEqual((self.position(episodes["ep-3"]), self.position(episodes["ep-2"])), (900, 700))
        # And what is heard here goes up.
        self.library.sync_action(self.db.get_episode(episodes["ep-3"]), "play", 900, 1000, 3723)
        self.runs(service)
        self.assertEqual([a["position"] for _ts, a in self.server.sync.actions if a["episode"].endswith("/ep3.mp3")],
                         [600, 1000])

    def test_a_download_reported_by_a_clock_that_is_ahead(self):
        """The list of what other devices have kept it for good, also when it was deleted there."""
        episodes, service = self.subscribe(), self.service("gpodder")
        self.server.sync.add_actions([self.action(number, FUTURE, action="download") for number in (2, 3)])
        self.runs(service)
        self.assertEqual({e.id for e in self.library.downloads_elsewhere()}, {episodes["ep-2"], episodes["ep-3"]})
        self.server.sync.add_actions([self.action(3, stamp(time.time()), action="delete")])
        self.runs(service)
        self.assertEqual({e.id for e in self.library.downloads_elsewhere()}, {episodes["ep-2"]})

    def test_a_server_whose_clock_was_ahead(self):
        """Asked for what is newer than that, it would have had nothing to say for years."""
        for provider in ("gpodder", "nextcloud"):
            with self.subTest(provider=provider):
                service = self.service(provider)
                self.settings.update({"sync_last_subscriptions": 0, "sync_last_actions": 0})
                self.server.sync.clock = int(time.time()) + 10 ** 9
                self.runs(service)
                self.assertLessEqual(self.settings.get("sync_last_subscriptions"), time.time() + 1)
                self.assertLessEqual(self.settings.get("sync_last_actions"), time.time() + 1)

    def test_this_computers_clock_ahead_of_the_server(self):
        """With Nextcloud, the time of the last sync was this computer's: what another device subscribed to in the
        hour after it never arrived here."""
        self.subscribe()
        service, state = self.service(), self.server.sync
        state.clock = int(time.time()) - 3600

        def tick():
            state.clock += 1
            return state.clock

        state.tick = tick
        self.runs(service)
        state.apply_subs([self.server.base + "/atom.xml"], [])
        self.runs(service)
        self.assertIsNotNone(self.db.get_feed_by_url(self.server.base + "/atom.xml"))
        self.assertIsNotNone(self.db.get_feed_by_url(self.feed))  # its own upload, answered again, changes nothing

    # ------------------------------------------------------------ logging in

    def test_a_network_that_is_gone_for_a_moment_while_logging_in(self):
        """The login was over then, though the user was still in the browser."""
        from omapod.net import http
        from omapod.sync.providers import NextcloudLoginFlow, SyncError

        flow = NextcloudLoginFlow(self.server.base)
        flow.start()
        self.assertIsNone(flow.poll())
        real = http.request
        for error in (http.HttpError("The server cannot be reached"), http.HttpError("busy", status=503)):
            with mock.patch.object(http, "request", side_effect=error):
                self.assertIsNone(flow.poll())
        with mock.patch.object(http, "request", side_effect=http.CertificateError("another certificate")), \
                self.assertRaises(SyncError):
            flow.poll()
        self.assertIs(http.request, real)
        self.assertEqual(flow.poll(), (self.server.base, "user", "pass"))



class LoginChanges(SyncCase):
    """The user logs out, or in again, while a sync is under way."""

    def setUp(self):
        super().setUp()
        self.other = self.another_server()
        self.prepare()

    def prepare(self):
        """A library and a server with something to do for every part of a sync: subscriptions, actions, the history,
        downloads elsewhere, queue and favorites."""
        from omapod.models import FEED_SUBSCRIBED
        from omapod.sync.service import shared_entry
        from tests.fakeserver import DAV

        now = int(time.time())
        self.service()
        first, second, _third = (self.db.get_episode(episode_id) for episode_id in self.numbered())
        with self.db.tx() as conn:
            self.db.insert_feed(conn, {"url": self.server.base + "/gone.xml", "title": "Gone",
                                       "state": FEED_SUBSCRIBED, "added": now})
        self.library.add_to_queue([first.id])
        self.library.set_favorite([first.id])
        self.db.update_episode(first.id, last_played=(now - 5000) * 1000)
        self.library.sync_action(first, "play", 0, 100, 3723)
        self.library.sync_action(first, "download")
        web = self.server.httpd
        web.sync.nextcloud_keeps_other_actions = True
        web.sync.apply_subs([self.server.base + "/new.xml"], [self.server.base + "/gone.xml"])
        web.sync.add_actions([self.action(2, stamp(now - 60), 50), self.action(3, stamp(now - 90), 3723),
                              self.action(2, stamp(now - 50), action="download")])
        web.dav_folders.add(DAV + ".omapod/")
        unknown = {**shared_entry(second), "episode": self.server.base + "/unknown.mp3", "guid": "unknown"}
        for name, etag in (("queue", '"1"'), ("favorites", '"2"')):
            shared = {"version": 1, "modified": (now + 5) * 1000, "episodes": [shared_entry(second), unknown]}
            web.dav[f"{DAV}.omapod/{name}.json"] = json.dumps(shared).encode(), etag
        web.dav_version = 5
        self.settings.update({"history_repair": 0, "sync_queue_favorites": True, "sync_mirror_downloads": True})
        self.db.query("PRAGMA wal_checkpoint(TRUNCATE)")
        self.kept = copy.deepcopy(web.sync), dict(web.dav), set(web.dav_folders)

    def open(self, folder):
        """omaPOD on the files in this folder."""
        from omapod.config import Credentials, Settings
        from omapod.core.library import Library
        from omapod.db import Database
        from omapod.sync.service import SyncService

        library = Library(Database(folder / "library.db"), Settings(folder / "settings.json"))
        library.downloads, library.refresh_all = mock.Mock(), mock.Mock(return_value=[])
        self.addCleanup(library.db.close)
        service = SyncService(library, library.settings, Credentials(folder / "creds.json"))
        self.addCleanup(service.close)
        return service

    def fresh(self):
        folder = Path(tempfile.mkdtemp(dir=self.tmp))
        shutil.copy(self.db.path, folder / "library.db")
        shutil.copy(self.settings.path, folder / "settings.json")
        shutil.copy(self.credentials.path, folder / "creds.json")
        web = self.server.httpd
        web.sync, web.dav, web.dav_folders = copy.deepcopy(self.kept[0]), dict(self.kept[1]), set(self.kept[2])
        web.requests = []
        return folder

    def everything(self, app, service):
        """All that the sync of this service could have changed or asked for, as the app sees it."""
        tables = [row[0] for row in app.db.query("SELECT name FROM sqlite_master WHERE type = 'table'")]
        return {**{table: [tuple(row) for row in app.db.query(f"SELECT * FROM {table}")] for table in tables},
                "settings": json.loads(app.settings.path.read_text()), "login": app.credentials.load(),
                "requests": len(self.server.httpd.requests), "refreshed": service.library.refresh_all.call_count,
                "downloads": service.library.downloads.enqueue.call_count}

    def changes(self):
        """The ways a login ends: (name, the login that follows, whether another process changes it)."""
        again = self.login(self.server)
        return [("logout", None, False), ("the same account again", again, False),
                ("another account", self.login(self.other), False), ("in another process", again, True)]

    def end_login(self, point, count):
        """Runs a sync once for every way a login can end and for each of the `count` times that point() comes by, and
        ends the login there. Nothing may change from then on, and nobody may be asked for anything."""
        for name, login, elsewhere in self.changes():
            for number in range(count):
                with self.subTest(name, number=number):
                    folder = self.fresh()
                    service = self.open(folder)
                    app, found = service, {}
                    if elsewhere:  # another omaPOD on the same files, which hears nothing of what happens in this one
                        app = self.open(folder)
                        app.close()

                    def passing(times=[0]):
                        times[0] += 1
                        if times[0] == number + 1:
                            app.set_account(login)
                            found.update(self.everything(app, service))

                    with point(service, passing):
                        self.assertFalse(service.run())
                    self.assertEqual(self.everything(app, service), found)
                    service.close()

    def counted(self, point):
        """How often point() comes by in a sync that nothing disturbs."""
        times, service = [], self.open(self.fresh())
        with point(service, lambda: times.append(1)):
            self.assertTrue(service.run(), service.settings.get("sync_last_error"))
        service.close()
        return len(times)

    def test_during_any_request(self):
        """What the server answered was written all the same: play history, what counts as uploaded, the queue of the
        next account emptied."""
        from omapod.net import http

        def answering(_service, passing):
            real = http.request

            def request(*args, **options):
                response = real(*args, **options)
                passing()
                return response

            return mock.patch.object(http, "request", request)

        count = self.counted(answering)
        self.assertGreater(count, 8)
        self.end_login(answering, count)

    def test_between_two_requests(self):
        """The next one still went out, with the password of a login that was over."""
        def told(service, passing):
            real = service.status

            def status(text):
                real(text)
                if "refresh" not in text:  # the podcasts that came are in the library by then: they are refreshed
                    passing()

            return mock.patch.object(service, "status", status)

        count = self.counted(told) - 1  # the last one says that it is done
        self.assertGreater(count, 5)
        self.end_login(told, count)

    def test_before_anything_is_written(self):
        def writing(service, passing):
            real = service._writing

            def before(provider):
                if not service.db.conn().in_transaction:  # within a block, a login change has to wait (see below)
                    passing()
                return real(provider)

            return mock.patch.object(service, "_writing", before)

        count = self.counted(writing)
        self.assertGreater(count, 15)
        self.end_login(writing, count)

    def test_while_the_login_is_read(self):
        """The old server would be asked, and the new login would get its answers."""
        from omapod.sync.service import AccountChanged

        service, done = self.open(self.fresh()), []
        real = service.credentials.load

        def load():
            read = real()
            if not done:
                done.append(1)
                service.set_account(self.login(self.other))
            return read

        with mock.patch.object(service.credentials, "load", load):
            provider = service.provider()
        self.assertEqual(provider.base, self.server.base)
        with self.assertRaises(AccountChanged):
            provider.get_episode_actions(0)
        self.assertEqual(self.server.httpd.requests, [])

    def test_what_is_put_in_line_while_the_user_logs_out(self):
        """It stayed there, for the next account."""
        service = self.open(self.fresh())
        library = service.library
        episode, real = library.db.get_episodes(("has_media",))[0], library.sync_enabled
        for name, put in (("sub", lambda: library.sync_feed("https://example.org/feed", True)),
                          ("action", lambda: library.sync_action(episode, "play", 0, 5, 10))):
            with self.subTest(name):
                service.set_account(self.login(self.server))
                logout = threading.Thread(target=service.set_account, args=(None,))

                def enabled():
                    answer = real()
                    if logout.ident is None:
                        logout.start()
                        logout.join(0.2)
                    return answer

                with mock.patch.object(library, "sync_enabled", enabled):
                    put()
                logout.join(5)
                self.assertEqual(service.db.sync_pending(name), [])

    def test_a_login_change_waits_for_what_is_being_written(self):
        """And what was begun is written as a whole."""
        service = self.open(self.fresh())
        provider = service.provider()
        logout = threading.Thread(target=service.set_account, args=(None,))
        with service._writing(provider):
            logout.start()
            logout.join(0.2)
            self.assertTrue(logout.is_alive())
            service._keep(provider, sync_last_actions=5)
        logout.join(5)
        self.assertEqual(service.settings.get("sync_last_actions"), 0)

    def played_elsewhere(self, number, change=None):
        """A sync in a thread of its own, with episode `number` in the player. What another device played reaches the
        player through the main loop: change(service, folder) comes first. Returns the player, and what it, the library
        and the settings had before the main loop got to it and afterwards."""
        from omapod.events import bus
        from omapod.player.controller import PlayerController

        folder, loop = self.fresh(), MainLoop()
        service = self.open(folder)
        titles = {episode.title: episode.id for episode in service.db.get_episodes()}
        service.db.set_meta("current_episode", next(titles[t] for t in titles if t.startswith(f"Episode {number}")))
        player = service.library.player = PlayerController(service.library, service.settings, None)
        self.addCleanup(bus.unsubscribe, ("episodes-changed", player._on_episodes_changed))
        for topic, move in (("remote-playback", player.adopt_remote), ("remote-follow", player.follow_remote)):
            self.addCleanup(bus.unsubscribe, bus.subscribe(topic, move))  # how the player heard of it up to 0.1.7
        player.restore_last()

        def state():
            found = self.everything(service, service)
            # When the queue was changed here, by whomever: it stays, and the next login begins with it.
            found["settings"].pop("queue_sync_changed", None)
            return {**found, "player": (player.episode and player.episode.title, player.position, player.status)}

        with mock.patch.object(bus, "_glib", loop):
            sync = threading.Thread(target=service.run)
            sync.start()
            sync.join(20)
            self.assertTrue(service.settings.get("sync_last_success"))
            if change is not None:
                change(service, folder)
            before = state()
            with mock.patch("traceback.print_exc") as failed:  # all that would tell of an error in there
                loop.run()
            self.assertFalse(failed.called)
        service.close()
        return player, before, state()

    def test_the_player_moves_to_what_another_device_played(self):
        """Episode 2 was heard there last, episode 3 to the end."""
        for number in (1, 2, 3):
            with self.subTest(loaded=number):
                player, before, _after = self.played_elsewhere(number)
                self.assertTrue(before["player"][0].startswith(f"Episode {number}"))
                self.assertTrue(player.episode.title.startswith("Episode 2"))
                self.assertEqual((player.position, player.status), (50000, "paused"))
                self.assertEqual(player.library.db.get_meta("current_episode"), str(player.episode.id))

    def test_the_player_gets_to_it_when_the_login_is_over(self):
        """It moved all the same, and what it had loaded then was stored."""
        for name, login, elsewhere in self.changes():
            def change(service, folder):
                app = self.open(folder) if elsewhere else service
                app.set_account(login)

            for number in (1, 2, 3):
                with self.subTest(name, loaded=number):
                    _player, before, after = self.played_elsewhere(number, change)
                    self.assertTrue(after["player"][0].startswith(f"Episode {number}"))
                    self.assertEqual(before, after)

    def test_a_login_change_waits_for_the_player(self):
        """What it stores is stored while the login lasts that it was found out for."""
        from omapod.player.controller import PlayerController

        for number, move in ((1, "follow_remote"), (2, "adopt_remote")):
            with self.subTest(move):
                real, waited = getattr(PlayerController, move), []

                def moving(player, *args):
                    logout = threading.Thread(target=service.set_account, args=(None,))
                    logout.start()
                    logout.join(0.2)
                    waited.append(logout)
                    self.assertTrue(logout.is_alive())
                    return real(player, *args)

                def before(found, _folder):
                    nonlocal service
                    service = found

                service = None
                with mock.patch.object(PlayerController, move, moving):
                    player, _before, _after = self.played_elsewhere(number, before)
                waited[0].join(5)
                self.assertFalse(service.settings.get("sync_provider"))
                self.assertEqual(player.position, 50000)

    def test_the_password_of_the_login_before(self):
        """It was written back when its server turned out to have https."""
        from omapod.sync import service as module
        from omapod.sync.providers import Nextcloud, SubscriptionChanges

        service, new, done = self.open(self.fresh()), {**self.login(self.server), "password": "another"}, []

        def answers(_provider, _since):
            if not done:
                done.append(1)
                service.set_account(None)
                service.set_account(new)
            return SubscriptionChanges()

        with mock.patch.object(module, "https_upgrade", lambda server: "https://127.0.0.1:1"), \
                mock.patch.object(Nextcloud, "get_subscription_changes", answers):
            self.assertFalse(service.run())
        self.assertEqual(service.credentials.get("sync"), new)

    def test_the_background_refresh_leaves_the_rest_to_the_app(self):
        """Asked to make way, it synchronized to the end, next to the app that was starting."""
        from omapod.net import http

        service, real = self.open(self.fresh()), http.request

        def request(*args, **options):
            service.library.stopping = True
            return real(*args, **options)

        with mock.patch.object(http, "request", request):
            self.assertFalse(service.run())
        self.assertEqual(len(self.server.httpd.requests), 1)

    def test_a_login_that_cannot_be_stored(self):
        """omaPOD is logged out then. The new account with the bookmarks of the old one would miss what came before, and
        it would get what waited for the old one."""
        full = OSError("No space left on device"), sqlite3.OperationalError("database or disk is full")
        for owner, name, error in (("credentials", "set", full[0]), ("db", "sync_clear", full[1])):
            with self.subTest(name):
                service = self.open(self.fresh())
                service.settings.set("sync_last_actions", 5)
                with mock.patch.object(getattr(service, owner), name, side_effect=error):
                    with self.assertRaises(type(error)):
                        service.set_account(self.login(self.other))
                self.assertIsNone(service.provider())
                self.assertEqual(service.settings.get("sync_last_actions"), 0)
                service.set_account(self.login(self.other))
                self.assertEqual(service.db.sync_pending("action"), [])

    def test_a_login_from_before_the_background_refresh_synchronizes(self):
        """It read the settings when it began, with the bookmarks of the old login. The new server is asked for
        everything all the same."""
        folder = self.fresh()
        for name in ("sync_last_subscriptions", "sync_last_actions"):
            self.open(folder).settings.set(name, 5)
        refresh, app = self.open(folder), self.open(folder)
        app.set_account(self.login(self.other))
        self.assertTrue(refresh.run())
        asked = [path for method, path in self.other.httpd.requests if method == "GET" and "since=" in path]
        self.assertEqual([path.partition("since=")[2].partition("&")[0] for path in asked], ["0", "0"])

    def test_a_failed_request_of_the_login_before(self):
        """The first look at what other devices played waited five minutes because the old server was gone."""
        from omapod.sync.providers import Nextcloud, SyncError

        service = self.open(self.fresh())
        service.settings.set("sync_last_actions", 5)

        def gone(_provider, _since):
            service.set_account(self.login(self.other))
            raise SyncError("gone")

        with mock.patch.object(Nextcloud, "get_episode_actions", gone):
            self.assertFalse(service.pull())
        service.settings.set("sync_last_actions", 5)
        self.assertTrue(service.pull_due())


class Meanwhile(SyncCase):
    """What the user changes while the server is being asked, and what the window shows."""

    def during(self, name, action):
        """action() once, when the server has done what was asked and omaPOD has not heard yet."""
        from omapod.sync.providers import Nextcloud

        real, done = getattr(Nextcloud, name), []

        def asked(provider, *args):
            answer = real(provider, *args)
            if not done and args[0] != "favorites.json" * (name == "put_shared" and self.wanted == "queue.json"):
                done.append(1)
                action()
            return answer

        return mock.patch.object(Nextcloud, name, asked)

    def sharing(self):
        service = self.service()
        self.settings.set("sync_queue_favorites", True)
        ids = self.numbered()
        self.runs(service)
        return service, ids

    def favorites(self):
        return sorted(e.id for e in self.db.get_episodes(("favorite",)))

    def test_a_podcast_unsubscribed_during_the_upload(self):
        """It came back with the next sync: the new entry had got the number of the one being uploaded, and was
        deleted with it."""
        service = self.service()
        self.subscribe()
        feed_id = self.db.get_feed_by_url(self.feed).id
        self.wanted = ""
        with self.during("upload_subscription_changes", lambda: self.library.unsubscribe([feed_id])):
            self.runs(service)
        self.assertEqual([entry["action"] for _id, entry in self.db.sync_pending("sub")], ["remove"])
        self.runs(service)
        self.assertFalse(self.server.sync.subscriptions[self.feed][0])
        self.assertIsNone(self.db.get_feed_by_url(self.feed))

    def test_the_queue_changed_during_the_upload(self):
        """The next sync took the change back."""
        service, ids = self.sharing()
        self.library.add_to_queue([ids[0]])
        self.wanted = "queue.json"
        with self.during("put_shared", lambda: self.library.add_to_queue([ids[1]])):
            self.runs(service)
        for _sync in range(2):
            self.runs(service)
            self.assertEqual(self.db.queue_ids(), [ids[0], ids[1]])

    def test_a_favorite_added_during_the_upload(self):
        """The next sync took it back."""
        service, ids = self.sharing()
        self.library.set_favorite([ids[0]])
        self.wanted = "favorites.json"
        with self.during("put_shared", lambda: self.library.set_favorite([ids[1]])):
            self.runs(service)
        for _sync in range(2):
            self.runs(service)
            self.assertEqual(self.favorites(), sorted((ids[0], ids[1])))

    def test_what_changed_is_told_once_it_can_be_read(self):
        """The window reads the library when it hears of a change, on a connection of its own."""
        from omapod.events import bus
        from omapod.sync.service import shared_entry

        service, ids = self.sharing()
        self.library.set_favorite([ids[2]])
        self.runs(service)
        self.share(service, "queue.json", [shared_entry(self.db.get_episode(i)) for i in (ids[1], ids[0])])
        self.share(service, "favorites.json", [shared_entry(self.db.get_episode(ids[1]))])
        self.server.sync.apply_subs([], [self.server.base + "/gone.xml"])
        with self.db.tx() as conn:
            self.db.insert_feed(conn, {"url": self.server.base + "/gone.xml", "title": "Gone", "state": 1})
        seen = {}

        def look(*_args):
            window = sqlite3.connect(self.db.path)
            for name, query in (("queue", "SELECT episode_id FROM queue ORDER BY pos"),
                                ("favorites", "SELECT id FROM episodes WHERE favorite = 1"),
                                ("podcasts", "SELECT title FROM feeds")):
                seen[name] = [row[0] for row in window.execute(query)]
            window.close()

        for topic in ("queue-changed", "episodes-changed", "feeds-changed"):
            self.addCleanup(bus.unsubscribe, bus.subscribe(topic, look))
        bus.emit("feeds-changed", None)
        self.assertEqual((seen["queue"], seen["favorites"], len(seen["podcasts"])), ([], [ids[2]], 2))
        self.settings.set("auto_download_queue", True)
        queued, looked = [], threading.Event()

        def download():
            queued.extend(self.db.queue_ids())
            looked.set()

        with mock.patch.object(self.library, "auto_download", download):
            self.runs(service)
            self.assertTrue(looked.wait(5))
        self.assertEqual((seen["queue"], seen["favorites"], len(seen["podcasts"])), ([ids[1], ids[0]], [ids[1]], 1))
        self.assertEqual(queued, [ids[1], ids[0]])  # the thread that downloads what is in the queue, too

    def test_events_wait_for_the_end_of_the_block(self):
        from omapod.events import EventBus

        bus, heard = EventBus(), []
        bus.subscribe("topic", heard.append)
        with self.assertRaises(KeyError), bus.deferred():
            bus.emit("topic", 1)
            with bus.deferred():
                bus.emit("topic", 2)
            self.assertEqual(heard, [])
            raise KeyError
        self.assertEqual(heard, [1, 2])
        bus.emit("topic", 3)
        self.assertEqual(heard, [1, 2, 3])

    def share(self, service, name, episodes):
        """Another computer writes the shared file."""
        provider = service.provider()
        _data, etag = provider.get_shared(name)
        provider.put_shared(name, {"version": 1, "modified": 9999999999999, "episodes": episodes}, etag)

    def test_changes_while_podcasts_are_refreshed_for_a_shared_queue(self):
        """Another computer put an episode into the queue that is not known here yet. What was put in here until its
        podcast was refreshed got lost."""
        service, ids = self.sharing()
        unknown = {"podcast": self.feed, "episode": self.server.base + "/new.mp3", "guid": "new", "title": "New"}
        for name in ("queue.json", "favorites.json"):
            self.share(service, name, [unknown])
        real, added = self.library.refresh_all, []

        def refresh(**options):
            episode_id = ids[len(added)]
            added.append(episode_id)
            (self.library.add_to_queue if len(added) == 1 else self.library.set_favorite)([episode_id])
            return real(**options)

        with mock.patch.object(self.library, "refresh_all", refresh):
            self.runs(service)
        self.assertEqual(len(added), 2)
        self.assertEqual((self.db.queue_ids(), self.favorites()), ([added[0]], [added[1]]))

    def test_episodes_of_a_folder_stay_in_the_queue(self):
        """They cannot be shared, and a queue from another computer took them out."""
        from omapod.sync.service import shared_entry

        service, ids = self.sharing()
        folder = Path(self.tmp) / "music"
        folder.mkdir()
        for name in ("one.mp3", "two.mp3"):
            shutil.copy(FIX / "tone.mp3", folder / name)
        self.library.add_local_folder(str(folder))
        one, two = (e.id for e in self.db.get_episodes(("downloaded",), sort="title_asc"))
        first, second, third = ids
        self.library.replace_queue([one, first, two, second])
        self.runs(service)
        self.share(service, "queue.json", [shared_entry(self.db.get_episode(i)) for i in (third, first)])
        self.runs(service)
        self.assertEqual(self.db.queue_ids(), [one, third, first, two])


if __name__ == "__main__":
    unittest.main()
