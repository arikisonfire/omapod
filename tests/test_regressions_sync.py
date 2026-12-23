"""Bugs in the synchronization found in the review before 0.1.6, a test for each."""

import shutil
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


class Synchronizing(unittest.TestCase):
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

    def runs(self, service):
        self.assertTrue(service.run(), self.settings.get("sync_last_error"))

    def action(self, number, when, position=None, action="play", **more):
        episode = {2: "/ep2.m4a", 3: "/ep3.mp3"}[number]
        times = {} if position is None else {"started": 0, "position": position, "total": 3723}
        return {"podcast": self.feed, "episode": self.server.base + episode, "guid": f"ep-{number}", "action": action,
                "timestamp": when, **times, **more}

    def position(self, episode_id):
        return self.db.get_episode(episode_id).position // 1000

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


if __name__ == "__main__":
    unittest.main()
