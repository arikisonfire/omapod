"""Bugs found in the reviews before 0.1.6, 0.1.7 and 0.1.9, a test for each; what must not change along with them has
one, too."""

import errno
import gzip
import json
import os
import shutil
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from tests.test_library import FIX, make_env, new_partial_name

DAY = 86400
FEED = {"Content-Type": "application/rss+xml"}
AUDIO = {"Content-Type": "audio/mpeg"}


class Web:
    """A server on this computer. routes: path -> (status, headers, body), or a function that answers."""

    def __init__(self):
        self.routes, self.requests = {}, []
        web = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_GET(self):
                web.requests.append((self.path, dict(self.headers)))
                route = web.routes.get(self.path.split("?")[0], (404, {}, b""))
                if callable(route):
                    return route(self)
                status, headers, body = route
                self.send_response(status)
                for name, value in {"Content-Length": str(len(body)), **headers}.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body)

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *_args):
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def http_date(ts):
    return time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(ts))


def item(guid="", url="", title="Episode", at=1_760_000_000, duration="", size=20000):
    return ("<item>" + f"<title>{title}</title>" + (f'<guid isPermaLink="false">{guid}</guid>' if guid else "")
            + (f"<pubDate>{http_date(at)}</pubDate>" if at else "")
            + (f"<itunes:duration>{duration}</itunes:duration>" if duration else "")
            + (f'<enclosure url="{url}" length="{size}" type="audio/mpeg"/>' if url else "") + "</item>")


def rss(*items, title="Cast"):
    return ('<?xml version="1.0" encoding="utf-8"?><rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-'
            f'1.0.dtd"><channel><title>{title}</title>{"".join(items)}</channel></rss>').encode()


class quick:
    """The block has to be done within a time that work growing with the square of the input is far beyond."""

    def __init__(self, test, seconds=2):
        self.test, self.seconds = test, seconds

    def __enter__(self):
        self.start = time.monotonic()

    def __exit__(self, kind, *_rest):
        if kind is None:
            self.test.assertLess(time.monotonic() - self.start, self.seconds)


class WithLibrary(unittest.TestCase):
    def setUp(self):
        self.tmp, self.settings, self.db, self.library = make_env()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self.db.close)
        self.web = Web()
        self.addCleanup(self.web.close)

    def serve(self, *items, path="/feed", **more):
        self.web.routes[path] = (200, FEED, rss(*items, **more))
        return self.web.base + path

    def subscribe(self, *items, **more):
        return self.library.subscribe_url(self.serve(*items, **more))

    def refresh(self, feed_id, *items):
        self.serve(*items)
        return self.library.refresh_feed(feed_id, force=True)

    def titles(self, feed_id):
        return sorted(e.title for e in self.db.get_episodes(feed_id=feed_id))

    def manager(self):
        from omapod.net.downloads import DownloadManager

        manager = DownloadManager(self.library, self.settings)
        self.library.downloads = manager
        manager.start()
        self.addCleanup(manager.stop)
        return manager

    def wait(self, condition, seconds=15):
        deadline = time.monotonic() + seconds
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(condition(), "it did not happen in time")


# ---------------------------------------------------------------- feeds and what is in them


class EpisodesOfAFeed(WithLibrary):
    def test_a_daily_podcast_whose_episodes_share_a_title_keeps_them_all(self):
        """The next day's episode was taken for the one of the day before, with a new address: it replaced it, stayed
        "played" and was never announced."""
        url = self.web.base
        monday, tuesday = 1_760_000_000, 1_760_000_000 + DAY
        feed_id = self.subscribe(item("mon", url + "/mon.mp3", "The News", monday, "10:00"))
        self.library.mark_played([self.db.get_episodes(feed_id=feed_id)[0].id])
        result = self.refresh(feed_id, item("mon", url + "/mon.mp3", "The News", monday, "10:00"),
                              item("tue", url + "/tue.mp3", "The News", tuesday, "10:05"))
        self.assertEqual(len(result.new_ids), 1)
        episodes = {e.guid: e for e in self.db.get_episodes(feed_id=feed_id)}
        self.assertEqual({guid: e.is_played for guid, e in episodes.items()}, {"mon": True, "tue": False})
        self.assertTrue(episodes["tue"].is_new)

    def test_two_episodes_of_one_day_with_the_same_title_stay_two(self):
        url, morning = self.web.base, 1_760_000_000
        first = item("am", url + "/am.mp3", "Bulletin", morning, "5:00")
        feed_id = self.subscribe(first)
        self.refresh(feed_id, first, item("pm", url + "/pm.mp3", "Bulletin", morning + 6 * 3600, "5:00"))
        self.assertEqual({e.guid for e in self.db.get_episodes(feed_id=feed_id)}, {"am", "pm"})

    def test_an_episode_the_host_gave_a_new_identifier_and_address_is_still_the_same(self):
        url, at = self.web.base, 1_760_000_000
        old = [item(f"old-{n}", f"{url}/old/{n}.mp3", f"Part {n}", at + n * DAY, "30:00") for n in range(3)]
        feed_id = self.subscribe(*old)
        self.library.mark_played([e.id for e in self.db.get_episodes(feed_id=feed_id)])
        new = [item(f"new-{n}", f"{url}/new/{n}.mp3", f"Part {n}", at + n * DAY, "30:10") for n in range(3)]
        result = self.refresh(feed_id, *new)
        episodes = self.db.get_episodes(feed_id=feed_id)
        self.assertEqual((result.new_ids, len(episodes), all(e.is_played for e in episodes)), ([], 3, True))
        self.assertEqual({e.guid for e in episodes}, {"new-0", "new-1", "new-2"})
        self.assertTrue(all("/new/" in e.media_url for e in episodes))

    def heard(self, *saved):
        """A podcast with these items, each of them heard in part and downloaded: (its number, what is noted)."""
        feed_id = self.subscribe(*saved)
        for episode in self.db.get_episodes(feed_id=feed_id):
            self.db.update_episode(episode.id, state=0, position=60_000, file_path=f"/downloads/{episode.id}.mp3",
                                   downloaded_at=1)
        return feed_id, self.noted(feed_id)

    def noted(self, feed_id):
        return {e.id: (e.guid, e.media_url, e.title, e.pub_date, e.position, e.file_path)
                for e in self.db.get_episodes(feed_id=feed_id)}

    def test_a_new_episode_does_not_take_the_place_of_one_like_it(self):
        """Marketplace review of 0.1.8: two editions of one day with one title, about as long as each other, were
        taken for one when the feed listed only the later. It got the identifier of the later, but kept the file and
        what had been heard of the earlier one, and nothing new was announced."""
        url, at, midnight = self.web.base, 1_760_000_000, 1_760_054_400
        for name, saved, listed in (
                ("hours later", [item("am", url + "/am.mp3", "News", at, "5:00")],
                 [item("pm", url + "/pm.mp3", "News", at + 4 * 3600, "7:00")]),
                ("minutes later", [item("am", url + "/am.mp3", "News", at)],
                 [item("pm", url + "/pm.mp3", "News", at + 50)]),
                ("the day is all that is known", [item("am", url + "/am.mp3", "News", midnight, "5:00")],
                 [item("pm", url + "/pm.mp3", "News", midnight, "5:00")]),
                ("no identifiers", [item("", url + "/am.mp3", "News", midnight, "5:00")],
                 [item("", url + "/pm.mp3", "News", midnight, "5:00")]),
                ("an episode next to it is known",
                 [item("one", url + "/1.mp3", "One", at - DAY), item("am", url + "/am.mp3", "News", at)],
                 [item("one", url + "/1.mp3", "One", at - DAY), item("pm", url + "/pm.mp3", "News", at)]),
                ("one address after the other", [item("am", url + "/get?id=1", "News", at)],
                 [item("pm", url + "/get?id=2", "News", at)])):
            with self.subTest(name):
                feed_id, before = self.heard(*saved)
                result = self.refresh(feed_id, *listed)
                after = self.noted(feed_id)
                self.assertEqual(len(result.new_ids), 1)
                self.assertEqual({key: after[key] for key in before}, before)
                new = self.db.get_episode(result.new_ids[0])
                self.assertEqual((new.is_new, new.position, new.file_path), (True, 0, ""))
                self.library.unsubscribe([feed_id])

    def test_the_latest_episode_always_at_one_address(self):
        """latest.mp3: the news of nine o'clock were the ones of eight o'clock with another title, and already heard."""
        latest, at = self.web.base + "/latest.mp3", 1_760_000_000
        for name, saved, listed in (
                ("identifiers", item("8", latest, "News", at), item("9", latest, "News", at + 3600)),
                ("titles", item("", latest, "News at 8", at), item("", latest, "News at 9", at + 3600)),
                ("both", item("8", latest, "News at 8", at), item("9", latest, "News at 9", at + 3600)),
                ("no times", item("8", latest, "News at 8", 0), item("9", latest, "News at 9", 0))):
            with self.subTest(name):
                feed_id, before = self.heard(saved)
                result = self.refresh(feed_id, listed)
                after = self.noted(feed_id)
                self.assertEqual((len(result.new_ids), {key: after[key] for key in before}), (1, before))
                self.assertEqual(self.refresh(feed_id, listed).new_ids, [])  # and it stays the one it is
                self.library.unsubscribe([feed_id])

    def test_an_address_reused_for_another_edition_is_not_an_identifier(self):
        latest, day = self.web.base + "/latest.mp3", 1_760_054_400
        for name, saved, listed in (
                ("day only", item("am", latest, "News", day), item("pm", latest, "News", day)),
                ("different titles", item("am", latest, "Morning", day), item("pm", latest, "Evening", day)),
                ("older issue", item("pm", latest, "News", day + 100), item("am", latest, "News", day + 50)),
                ("address as guid", item(latest, latest, "Morning", day), item(latest, latest, "Evening", day + 60))):
            with self.subTest(name):
                feed_id, before = self.heard(saved)
                self.assertEqual(len(self.refresh(feed_id, listed).new_ids), 1)
                self.assertEqual(self.refresh(feed_id, listed).new_ids, [])
                self.assertEqual(self.refresh(feed_id, saved).new_ids, [])
                after = self.noted(feed_id)
                self.assertEqual({key: after[key] for key in before}, before)
                self.assertEqual(len(after), 2)
            self.library.unsubscribe([feed_id])

    def test_daily_editions_do_not_look_like_a_move_just_because_the_dates_agree(self):
        day = 1_760_054_400

        def editions(kind):
            return [item(f"{kind}{n}", f"{self.web.base}/{kind}{n}.mp3", "News", day + n * DAY) for n in range(2)]

        feed_id, before = self.heard(*editions("morning"))
        self.assertEqual(len(self.refresh(feed_id, *editions("evening")).new_ids), 2)
        after = self.noted(feed_id)
        self.assertEqual({key: after[key] for key in before}, before)

    def test_a_correction_makes_no_second_episode(self):
        url, at = self.web.base + "/a.mp3", 1_760_000_000
        saved = item("a", url, "Epsiode", at)
        for name, listed in (
                ("title", item("a", url, "Episode", at)),
                ("time", item("a", url, "Epsiode", at + 7 * DAY)),
                ("everything but the identifier", item("a", self.web.base + "/b.mp3", "Episode", at + DAY)),
                ("identifier", item("b", url, "Epsiode", at)),
                ("identifier and title", item("b", url, "Episode", at)),
                ("identifier gone, time of the request", item("", url, "Epsiode", at + 3600))):
            with self.subTest(name):
                feed_id, before = self.heard(saved)
                result = self.refresh(feed_id, listed)
                after = self.noted(feed_id)
                self.assertEqual((result.new_ids, list(after)), ([], list(before)))
                self.assertEqual([v[-2:] for v in after.values()], [v[-2:] for v in before.values()])
                self.library.unsubscribe([feed_id])

    def test_a_token_that_changes_with_every_request_makes_no_second_episode(self):
        """Without an identifier, or with the address as one. The size counts when only the day is known."""
        url, at, midnight = self.web.base + "/a.mp3?token=", 1_760_000_000, 1_760_054_400
        for name, episodes, saved, listed in (
                ("time", 1, item("", url + "1", at=at), item("", url + "2", at=at, size=20480)),
                ("address as identifier", 1, item(url + "1", url + "1", at=at), item(url + "2", url + "2", at=at)),
                ("day and size", 1, item("", url + "1", at=midnight), item("", url + "2", at=midnight)),
                ("day", 2, item("", url + "1", at=midnight), item("", url + "2", at=midnight, size=20480)),
                ("day, no size", 2, item("", url + "1", at=midnight, size=0),
                 item("", url + "2", at=midnight, size=0))):
            with self.subTest(name):
                feed_id, _before = self.heard(saved)
                self.refresh(feed_id, listed)
                self.assertEqual(len(self.noted(feed_id)), episodes)
                self.library.unsubscribe([feed_id])

    def test_a_podcast_that_moved_is_recognized_by_more_than_one_episode(self):
        """All identifiers and addresses are new. One episode in the place of one like it can be the next one."""
        url, at = self.web.base, 1_760_000_000
        old = [item(f"old-{n}", f"{url}/old/{n}.mp3", "News", at + n * DAY, "30:00") for n in range(3)]
        def moved(n, delay=0, duration=""):
            return item(f"n-{n}", f"{url}/new/{n}.mp3", "News", at + n * DAY + delay, duration)

        for name, new, known in (
                ("the whole podcast", [moved(n) for n in range(3)], 3),
                ("and an episode since", [moved(n) for n in (1, 2, 3)], 2),
                ("one episode", [moved(2)], 0),
                ("other times", [moved(n, delay=60) for n in range(3)], 0),
                ("other lengths", [moved(n, duration="50:00") for n in range(3)], 0)):
            with self.subTest(name):
                feed_id, before = self.heard(*old)
                result = self.refresh(feed_id, *new)
                self.assertEqual(len(new) - len(result.new_ids), known)
                self.assertEqual(len(self.noted(feed_id)), len(before) + len(result.new_ids))
                self.library.unsubscribe([feed_id])

    def test_an_identifier_that_is_the_first_address_of_the_file_stays_one(self):
        """Feeds that give the address as identifier keep it when the file moves."""
        first, later = self.web.base + "/a.mp3", self.web.base + "/cdn/a.mp3"
        feed_id = self.subscribe(item(first, first, "A"))
        for title in ("A, corrected", "A, corrected again"):
            with self.subTest(title):
                self.assertEqual(self.refresh(feed_id, item(first, later, title)).new_ids, [])
                episode, = self.db.get_episodes(feed_id=feed_id)
                self.assertEqual((episode.guid, episode.media_url, episode.title), (first, later, title))

    def test_episodes_that_only_have_an_address_are_recognized_when_all_of_them_move(self):
        """Some podcasts gave the address as identifier for years and have real ones only since. The recent episodes
        are still known then, which does not mean that the older ones are new."""
        recent = item("recent", self.web.base + "/recent.mp3", "Recent", 1_761_000_000)

        def older(folder, identifier, *numbers):
            addresses = {n: f"{self.web.base}/{folder}/{n}.mp3" for n in numbers}
            return [item(identifier(address), address, f"Part {n}", 1_760_000_000 + n * DAY)
                    for n, address in addresses.items()]

        address, none, real = (lambda url: url), (lambda url: ""), (lambda url: "id-" + url[-5:])
        for name, saved, listed, known in (
                ("address as identifier", older("old", address, 0, 1, 2), older("new", address, 0, 1, 2), 3),
                ("no identifier", older("old", none, 0, 1, 2), older("new", none, 0, 1, 2), 3),
                ("real ones from now on", older("old", address, 0, 1, 2), older("new", real, 0, 1, 2), 3),
                ("one episode", older("old", address, 0, 1, 2), older("new", address, 2), 0),
                ("one is where it was", older("old", address, 0, 1, 2),
                 older("old", address, 0) + older("new", address, 1, 2), 1)):
            with self.subTest(name):
                feed_id, before = self.heard(recent, *saved)
                result = self.refresh(feed_id, recent, *listed)
                self.assertEqual(len(listed) - len(result.new_ids), known)
                after = self.noted(feed_id)
                self.assertEqual(len(after), len(before) + len(result.new_ids))
                self.assertEqual([after[key][2:] for key in before], [before[key][2:] for key in before])
            self.library.unsubscribe([feed_id])

    def test_a_downloaded_episode_gets_the_new_address_of_its_file_as_well(self):
        """It kept the old one. Without an identifier the next refresh could not find it there and listed it again,
        and when its file was gone, the old address was played."""
        def parts(folder):
            return [item("", f"{self.web.base}/{folder}/{n}.mp3", f"Part {n}", 1_760_000_000 + n * DAY)
                    for n in range(3)]

        feed_id = self.subscribe(*parts("old"))
        downloaded = self.db.get_episodes(feed_id=feed_id)[0].id
        self.db.update_episode(downloaded, file_path="/downloads/1.mp3", downloaded_at=1, media_type="audio/ogg",
                               media_size=5)
        for refresh in ("first", "second"):
            with self.subTest(refresh):
                self.assertEqual(self.refresh(feed_id, *parts("new")).new_ids, [])
                self.assertTrue(all("/new/" in e.media_url for e in self.db.get_episodes(feed_id=feed_id)))
        episode = self.db.get_episode(downloaded)
        self.assertEqual((episode.file_path, episode.media_type, episode.media_size),
                         ("/downloads/1.mp3", "audio/ogg", 5))

    def test_a_podcast_that_gives_its_episodes_new_identifiers_keeps_them(self):
        """A website that moves to https often changes them all and leaves the files where they are. Most episodes come
        out on the hour or have no time at all: one of them says too little, several of different days say enough."""
        midnight = 1_760_054_400

        def episodes(kind, *days):
            return [item(f"{kind}-{day}", f"{self.web.base}/{day}.mp3", "News", midnight + day * DAY) for day in days]

        for name, listed, known in (
                ("all of them", episodes("new", 0, 1, 2), 3),
                ("and an episode since", episodes("new", 1, 2, 3), 2),
                ("only some of them", episodes("old", 0) + episodes("new", 1, 2), 3),
                ("one episode", episodes("new", 2), 0)):
            with self.subTest(name):
                feed_id, before = self.heard(*episodes("old", 0, 1, 2))
                result = self.refresh(feed_id, *listed)
                self.assertEqual(len(listed) - len(result.new_ids), known)
                after = self.noted(feed_id)
                self.assertEqual(len(after), len(before) + len(result.new_ids))
                self.assertEqual([after[key][1:] for key in before], [before[key][1:] for key in before])
            self.library.unsubscribe([feed_id])

    def test_two_addresses_reused_on_one_day_are_no_change_of_identifiers(self):
        def editions(kind):
            return [item(f"{kind}-{name}", f"{self.web.base}/{name}.mp3", name, 1_760_054_400)
                    for name in ("North", "South")]

        feed_id, before = self.heard(*editions("am"))
        self.assertEqual(len(self.refresh(feed_id, *editions("pm")).new_ids), 2)
        after = self.noted(feed_id)
        self.assertEqual({key: after[key] for key in before}, before)

    def test_two_items_that_name_the_same_file(self):
        """Podcasts that put one file ("become a member") into several episodes could not be subscribed at all."""
        url = self.web.base + "/teaser.mp3"
        feed_id = self.subscribe(item("a", url, "One"), item("b", url, "Two", 1_760_100_000))
        self.assertEqual(self.titles(feed_id), ["One"])  # the first one counts, as in AntennaPod
        self.refresh(feed_id, item("a", url, "One"), item("b", url, "Two", 1_760_100_000))
        self.assertEqual(self.titles(feed_id), ["One"])

    def test_the_download_log_mentions_a_double_episode_once(self):
        items = [item("same", f"{self.web.base}/{n}.mp3", "Twice", 1_760_000_000 + n) for n in range(20)]
        feed_id = self.subscribe(*items)
        self.db.add_log("media", 7, "Something else", "", False, "worth reading")
        for _time in range(5):
            self.refresh(feed_id, *items)
        self.assertEqual(sorted(row["title"] for row in self.db.get_log()), ["Something else", "Twice"])

    def test_an_episode_dated_in_the_future_does_not_keep_later_ones_out_of_the_inbox(self):
        now, url = int(time.time()), self.web.base
        ahead = item("typo", url + "/typo.mp3", "Next year already", now + 300 * DAY)
        feed_id = self.subscribe(item("old", url + "/old.mp3", "Old", now - 9 * DAY), ahead)
        result = self.refresh(feed_id, ahead, item("today", url + "/today.mp3", "Today", now - 60))
        self.assertEqual([self.db.get_episode(i).is_new for i in result.new_ids], [True])
        result = self.refresh(feed_id, ahead, item("archive", url + "/archive.mp3", "From the archive", now - 90 * DAY))
        self.assertEqual([self.db.get_episode(i).is_new for i in result.new_ids], [False])

    def test_an_address_that_is_none_costs_only_itself(self):
        feed_id = self.subscribe(item("bad", "http://[bad/x.mp3", "Broken"), item("ok", self.web.base + "/x.mp3", "Fine"))
        self.assertEqual({e.title: bool(e.media_url) for e in self.db.get_episodes(feed_id=feed_id)},
                         {"Broken": False, "Fine": True})
        from omapod.feeds.parser import discover_feeds, parse_feed

        page = '<link rel="alternate" type="application/rss+xml" href="http://[x"><link rel="alternate" ' \
               'type="application/rss+xml" href="/feed">'
        self.assertEqual([c["url"] for c in discover_feeds(page, "https://h.example/")], ["https://h.example/feed"])
        self.assertEqual(parse_feed(rss(item("a", "http://[bad/x.mp3"))).items[0].media_url, "")  # no base address

    def test_a_failure_nobody_foresaw_is_shown_on_the_podcast(self):
        feed_id = self.subscribe(item("a", self.web.base + "/a.mp3"))
        with mock.patch("omapod.core.library.parse_feed", side_effect=KeyError("surprise")), \
                mock.patch("traceback.print_exc"):
            results = self.library.refresh_all(force=True)
        self.assertTrue(results[0].error)
        self.assertEqual(self.db.get_feed(feed_id).refresh_error, "Unknown error")
        self.assertIn("surprise", self.db.get_log(1)[0]["detail"])
        self.assertFalse(self.refresh(feed_id, item("a", self.web.base + "/a.mp3")).error)
        self.assertEqual(self.db.get_feed(feed_id).refresh_error, "")

    def test_a_refresh_time_ahead_of_the_clock_does_not_stop_refreshes(self):
        feed_id = self.subscribe(item("a", self.web.base + "/a.mp3"))
        self.settings.set("refresh_interval_min", 60)
        for last, due in ((time.time() + 90 * DAY, True), (time.time() - 5, False), (time.time() - 7200, True)):
            self.db.update_feed(feed_id, last_refresh=int(last))
            del self.web.requests[:]
            self.library.refresh_all(only_due=True)
            self.assertEqual(bool(self.web.requests), due)

    def test_a_validator_that_cannot_go_into_a_header_is_not_sent(self):
        """An imported library can name any; the podcast was never refreshed again, without a word."""
        feed_id = self.subscribe(item("a", self.web.base + "/a.mp3"))
        for etag in ("a\r\nX-Injected: b", "\u2013"):
            with self.subTest(etag):
                self.db.update_feed(feed_id, etag=etag, last_modified=etag)
                self.assertEqual(self.library.refresh_feed(feed_id).error, "")
                self.assertNotIn("X-Injected", self.web.requests[-1][1])

    def test_ways_to_write_the_address_of_a_feed(self):
        url = self.serve(item("a", self.web.base + "/a.mp3"))
        feed_id = self.library.preview(url)
        host = url.removeprefix("http://")
        for written in ("feed:" + url, "FEED:" + url, "podcast:" + url, "HTTP://" + host, " " + url + " "):
            with self.subTest(written):
                self.db.delete_feed(feed_id)
                feed_id = self.library.preview(written)
                self.assertEqual(self.db.get_feed(feed_id).url.lower(), url)
        from omapod.net.http import HttpError

        for written in ("mailto:someone@h.example", "file:///etc/passwd", ""):
            with self.subTest(written), self.assertRaises(HttpError):
                self.library.preview(written)


class Meanwhile(WithLibrary):
    """A podcast is removed, or gets another address, while something for it is still under way."""

    def setUp(self):
        super().setUp()
        self.url = self.web.base
        self.feed_id = self.subscribe(item("a", self.url + "/a.mp3", "A"))

    def asked(self, action):
        """action(), once, when the podcast's server has answered and before omaPOD has the answer."""
        from omapod.net import http

        real, done = http.request, []

        def request(url, *args, **options):
            try:
                return real(url, *args, **options)
            finally:
                if url == self.url + "/feed" and not done:
                    done.append(1)
                    action()

        return mock.patch.object(http, "request", request)

    def another(self):
        """The podcast goes, another one comes."""
        self.library.unsubscribe([self.feed_id])
        with self.db.tx() as conn:
            self.other = self.db.insert_feed(conn, {"url": self.url + "/other", "title": "Other", "state": 1})

    def test_numbers_are_not_given_out_again(self):
        """Podcasts, episodes and what waits for the sync server got the numbers of ones that had just gone."""
        episode_id = self.db.get_episodes(feed_id=self.feed_id)[0].id
        self.settings.set("sync_provider", "nextcloud")
        self.library.sync_feed("https://example.org/a", True)
        waiting = self.db.sync_pending("sub")[0][0]
        self.library.unsubscribe([self.feed_id])
        self.db.sync_remove([row_id for row_id, _entry in self.db.sync_pending("sub")])
        again = self.subscribe(item("b", self.url + "/b.mp3", "B"))
        self.assertGreater(again, self.feed_id)
        self.assertGreater(self.db.get_episodes(feed_id=again)[0].id, episode_id)
        self.assertGreater(self.db.sync_pending("sub")[0][0], waiting)

    def test_nor_those_the_log_of_an_older_library_names(self):
        """Its button "Retry" downloads by number."""
        self.db.execute("DELETE FROM meta WHERE key LIKE 'here:%'")
        self.db.add_log("feed", 7, "Gone", "https://example.org/gone", False, "Error")
        self.db.add_log("media", 70, "Gone", "https://example.org/gone.mp3", False, "Error")
        feed_id = self.subscribe(item("b", self.url + "/b.mp3", "B"), path="/b")
        self.assertEqual((feed_id, self.db.get_episodes(feed_id=feed_id)[0].id), (8, 71))

    def test_the_answer_for_a_podcast_that_is_gone(self):
        """The one that came after it got its title and its episodes."""
        self.serve(item("a", self.url + "/a.mp3", "A"), item("b", self.url + "/b.mp3", "B"))
        with self.asked(self.another):
            result = self.library.refresh_feed(self.feed_id, force=True)
        self.assertEqual((result.error, result.new_ids), ("", []))
        self.assertEqual((self.db.get_feed(self.other).title, self.titles(self.other)), ("Other", []))

    def test_an_error_for_a_podcast_that_is_gone(self):
        """It was noted for the one that came after it, up to asking for its password."""
        from omapod.events import bus

        asked = []
        self.addCleanup(bus.unsubscribe, bus.subscribe("auth-required", asked.append))
        for status in (401, 404, 500):
            with self.subTest(status):
                self.feed_id = self.subscribe(item("a", self.url + "/a.mp3", "A"))
                self.web.routes["/feed"] = (status, {}, b"")
                with self.asked(self.another):
                    result = self.library.refresh_feed(self.feed_id, force=True)
                self.assertEqual((result.error, self.db.get_feed(self.other).refresh_error), ("", ""))
                self.assertEqual((list(self.db.get_log()), asked), ([], []))
                self.library.unsubscribe([self.other])

    def test_the_answer_from_an_address_that_was_changed(self):
        """The new address was asked only for what is newer than the version of the old one, and an address the user
        had just typed gave way to where the old one had moved."""
        body, typed = rss(item("b", self.url + "/b.mp3", "B")), self.url + "/typed"
        self.web.routes["/moved"] = (200, {**FEED, "ETag": '"old"'}, body)
        for name, answer in (("version", (200, {**FEED, "ETag": '"old"'}, body)),
                             ("moved", (301, {"Location": self.url + "/moved"}, b""))):
            with self.subTest(name):
                self.db.update_feed(self.feed_id, url=self.url + "/feed", etag="")
                self.web.routes["/feed"] = answer
                with self.asked(lambda: self.library.edit_feed_url(self.feed_id, typed)):
                    self.library.refresh_feed(self.feed_id, force=True)
                feed = self.db.get_feed(self.feed_id)
                self.assertEqual((feed.url, feed.etag, self.titles(feed.id)), (typed, "", ["A"]))

    def test_a_folder_that_is_removed_while_it_is_read(self):
        folder = Path(self.tmp) / "music"
        folder.mkdir()
        feed_id = self.library.add_local_folder(str(folder))
        shutil.copy(FIX / "tone.mp3", folder / "one.mp3")
        real = self.library._media_files

        def reads(path):
            files = real(path)
            self.library.unsubscribe([feed_id])
            return files

        with mock.patch.object(self.library, "_media_files", reads):
            self.assertEqual(self.library.refresh_feed(feed_id).error, "")
        self.assertEqual((list(self.db.get_log()), self.titles(feed_id)), ([], []))

    def test_chapters_of_an_episode_that_is_gone(self):
        episode_id = self.db.get_episodes(feed_id=self.feed_id)[0].id
        self.library.unsubscribe([self.feed_id])
        self.db.set_chapters(episode_id, [{"start": 0, "title": "Intro"}], "pod")
        self.assertEqual(list(self.db.query("SELECT * FROM chapters")), [])


class WhatFeedsCanContain(unittest.TestCase):
    def test_encodings_the_xml_parser_does_not_know(self):
        from omapod.feeds.opml import parse_opml
        from omapod.feeds.parser import parse_feed

        for name, codec, title in (("Shift_JIS", "cp932", "日本語①"), ("EUC-JP", "euc_jp", "日本語"),
                                   ("gb2312", "gb18030", "中文"), ("GBK", "gbk", "中文"), ("Big5", "big5", "中文"),
                                   ("EUC-KR", "cp949", "한국어"), ("windows-1251", "cp1251", "Привет")):
            with self.subTest(name):
                text = rss(item("1", "http://h.example/a.mp3"), title=title).decode().replace('"utf-8"', f'"{name}"')
                self.assertEqual(parse_feed(text.encode(codec), "http://h.example/").title, title)
                opml = (f'<?xml version="1.0" encoding="{name}"?><opml version="2.0"><body><outline text="{title}" '
                        'xmlUrl="http://h.example/f"/></body></opml>')
                self.assertEqual([entry["title"] for entry in parse_opml(opml.encode(codec))], [title])

    def test_encodings_nobody_uses_take_no_time(self):
        """Python decodes "punycode" in quadratic time, and it was used for a feed and for any answer that named it."""
        from omapod.feeds.parser import parse_feed
        from omapod.net.http import Response

        text = rss(item("1", "http://h.example/a.mp3")).decode().replace('"utf-8"', '"punycode"')
        with quick(self):
            parse_feed(text.encode() + b"<!--" + b"a" * 200_000 + b"-->", "http://h.example/")
            answer = Response("", 200, {"content-type": "text/plain; charset=punycode"}, b"a" * 200_000 + b"-99999")
            self.assertEqual(len(answer.text()), 200_006)

    def test_a_date_with_a_number_beyond_all_bounds(self):
        """An hour of twenty digits in one episode's date, and the whole podcast could not be read."""
        from omapod.feeds.parser import parse_date, parse_feed

        number = "9" * 25
        for date in (f"Mon, 5 Jan {number} 10:00:00 GMT", f"Mon, {number} Jan 2026 10:00:00 GMT",
                     f"Mon, 5 Jan 2026 {number}:00:00 GMT", f"Mon, 5 Jan 2026 10:00:{number} GMT",
                     f"Mon, 5 Jan 2026 10:00:00 +{number}", f"2026-01-05T{number}:00:00Z", f"{number}-01-05"):
            with self.subTest(date):
                self.assertEqual(parse_date(date), 0)
        feed = parse_feed(f"""<rss version="2.0"><channel><title>Cast</title>
            <item><guid>1</guid><title>Fine</title><pubDate>Mon, 5 Jan 2026 10:00:00 GMT</pubDate></item>
            <item><guid>2</guid><title>Typo</title><pubDate>Mon, 5 Jan 2026 {number}:00:00 GMT</pubDate></item>
            </channel></rss>""", "https://h.example/feed")
        self.assertEqual([i.title for i in feed.items], ["Fine", "Typo"])

    def test_dates_read_the_same_in_every_language(self):
        """strptime reads month names in the desktop's language: with German set, "1 Dec 2025" was no date any more."""
        import locale

        from omapod.feeds.parser import parse_date

        dates = {"Mo, 1 Dez 2025 10:00:00 +0100": 1_764_579_600, "Mon, 1 Dec 2025 10:00:00.250 +01:00": 1_764_579_600,
                 "Mon, 1 Dec 2025": 1_764_547_200, "12 März 2024 08:00:00": 1_710_230_400, "3. Mai 2024": 1_714_694_400,
                 "1 October 2025 09:30": 1_759_311_000, "Dec 5 2025 10:00:00": 1_764_928_800, "24.12.2025": 1_766_534_400}
        before = locale.setlocale(locale.LC_TIME)
        self.addCleanup(locale.setlocale, locale.LC_TIME, before)
        for language in ("C", "de_DE.UTF-8"):
            try:
                locale.setlocale(locale.LC_TIME, language)
            except locale.Error:
                continue  # not on this computer
            with self.subTest(language):
                self.assertEqual({text: parse_date(text) for text in dates}, dates)

    def test_long_runs_of_the_same_do_not_take_quadratic_time(self):
        from omapod.feeds.parser import FeedParseError, parse_feed
        from omapod.feeds.transcripts import parse_srt_vtt
        from omapod.net.http import _decompress

        with self.subTest("a feed that opens its root element again and again"), quick(self):
            with self.assertRaises(FeedParseError):
                parse_feed(b"<rss " * 60_000, "http://h.example/")
        with self.subTest("a transcript with a speaker made of spaces"), quick(self):
            parse_srt_vtt("1\n00:00:01.000 --> 00:00:02.000\n<v" + " " * 40_000 + "\n")
        with self.subTest("an answer of empty gzip parts"), quick(self):
            _decompress(gzip.compress(b"") * 60_000, "gzip", 64 * 1024 * 1024)
        real = bytes(range(256)) * 3000
        parts = b"".join(gzip.compress(real[start:start + 65536]) for start in range(0, len(real), 65536))
        self.assertEqual(_decompress(parts + b"\0" * 7, "gzip", 64 * 1024 * 1024), real)

    def test_a_website_is_searched_for_feeds_only_so_far(self):
        from omapod.feeds.parser import discover_feeds

        link = '<link rel="alternate" type="application/rss+xml" title="%s" href="/%d">'
        page = "<html><head>" + "".join(link % ("t" * 50_000, n) for n in range(300)) + "<p>x" * 2_000_000
        with quick(self, 1):
            found = discover_feeds(page, "https://h.example/")
        self.assertLessEqual(len(found), 50)
        self.assertLessEqual(max(len(candidate["title"]) for candidate in found), 500)

    def test_things_nested_very_deeply(self):
        from omapod.feeds.chapters import parse_json_chapters
        from omapod.feeds.parser import parse_feed
        from omapod.feeds.transcripts import parse_transcript

        self.assertFalse(parse_json_chapters("[" * 100_000))
        self.assertEqual(parse_transcript("[" * 100_000, "application/json"), [])
        deep = "<b>" * 60_000 + "text" + "</b>" * 60_000
        feed = rss("<item><title>T</title><guid>1</guid><description>%s</description></item>" % deep)
        self.assertEqual(parse_feed(feed, "http://h.example/").items[0].description, "text")

    def test_half_a_character_from_json_can_be_stored(self):
        from omapod.feeds.chapters import parse_json_chapters
        from omapod.feeds.transcripts import parse_transcript
        from omapod.net.http import Response

        chapters = parse_json_chapters('{"chapters": [{"startTime": 0, "title": "A \\ud800"}, {"startTime": 5, "title": "B"}]}')
        "".join(chapter["title"] for chapter in chapters).encode()
        said = parse_transcript('{"segments": [{"startTime": 0, "endTime": 1, "body": "x \\udfff"}]}', "application/json")
        said[0].text.encode()
        answer = Response("", 200, {"content-type": "application/json"}, b'{"\\ud83d": ["\\ud83d\\ude00", "\\ud83d"]}')
        self.assertEqual(answer.json(), {"?": ["😀", "?"]})

    def test_addresses_nobody_can_take_apart(self):
        from omapod.util import mail_link, web_url

        self.assertEqual((web_url("http://["), web_url("https://h.example/x")), ("", "https://h.example/x"))
        self.assertEqual(mail_link("mailto://["), "mailto:")


class Requests(WithLibrary):
    def test_addresses_as_people_write_them(self):
        """A space or an umlaut in an address: "Connection error", though browsers and AntennaPod open it."""
        from omapod.net import http

        self.web.routes["/Folge%2012%20%C3%BCber.mp3"] = (200, AUDIO, b"x" * 10)
        self.assertEqual(http.request(self.web.base + "/Folge 12 über.mp3").body, b"x" * 10)
        self.assertEqual(http.wire_address("https://bücher.example/a%20b/ü?q=ä b#c"),
                         "https://xn--bcher-kva.example/a%20b/%C3%BC?q=%C3%A4%20b#c")
        self.assertTrue(http.auth_allowed("https://bücher.example/f", "https://xn--bcher-kva.example/x"))
        self.assertFalse(http.auth_allowed("https://bücher.example/f", "https://bucher.example/x"))
        for url in ("http://[bad/", "http://h.example:port/", "http:///x", "https://straße.example/", "http://a\u200db.example/"):
            with self.subTest(url), self.assertRaises(http.HttpError):
                http.request(url)

    def test_an_answer_that_is_cut_off_is_not_taken_for_whole(self):
        from omapod.net import http

        self.web.routes["/cut"] = (200, {"Content-Length": "5000", "Connection": "close"}, b"only the start")
        with self.assertRaises(http.HttpError):
            http.request(self.web.base + "/cut")


# ---------------------------------------------------------------- downloads


class WithDownloads(WithLibrary):
    def setUp(self):
        super().setUp()
        self.audio = (FIX / "tone.mp3").read_bytes()
        self.downloads = self.manager()

    def episode(self, path="/a.mp3", **more):
        with self.db.tx() as conn:
            feed = self.db.get_feed_by_url(self.web.base + "/feed")
            feed_id = feed.id if feed else self.db.insert_feed(conn, {"url": self.web.base + "/feed", "title": "Cast"})
            return self.db.insert_episode(conn, {"feed_id": feed_id, "guid": path, "title": path.strip("/."),
                                                 "media_url": self.web.base + path, "media_type": "audio/mpeg", **more})

    def fetch(self, episode_id):
        self.library.download([episode_id])
        self.wait(lambda: not self.downloads.is_active(episode_id))
        return self.db.get_episode(episode_id)

    def folder(self):
        return Path(self.library.feed_folder(self.db.get_feed_by_url(self.web.base + "/feed")))

    def part(self, episode_id):
        """The file the unfinished download of an episode is in, as the library noted it."""
        from omapod.net.downloads import Partial

        noted = Partial.load(self.db.get_here("part", episode_id))
        self.assertTrue(noted.name, "no unfinished download noted")
        return self.folder().parent / noted.folder / noted.name

    def ranged(self, headers=None, seen=None, audio=None, cut=0):
        """Answers with ranges, as media servers do; the first `cut` bytes only when that is set."""
        def answer(handler):
            data = audio or self.audio
            wanted = handler.headers.get("Range")
            if seen is not None:
                seen.append(wanted)
            start = int(wanted.split("=")[1].split("-")[0]) if wanted else 0
            handler.send_response(206 if wanted else 200)
            handler.send_header("Content-Length", str(len(data) - start))
            for name, value in {**AUDIO, **(headers or {})}.items():
                handler.send_header(name, value)
            if wanted:
                handler.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            handler.end_headers()
            handler.wfile.write(data[start:cut or None])
            if cut:
                handler.close_connection = True
        return answer


class Downloads(WithDownloads):
    def test_an_empty_answer_is_no_episode(self):
        self.web.routes["/a.mp3"] = (200, AUDIO, b"")
        self.assertFalse(self.fetch(self.episode()).is_downloaded)
        self.assertFalse(self.db.get_log(1)[0]["success"])
        self.assertEqual(list(self.folder().iterdir()), [])

    def test_a_connection_that_breaks_says_so_and_goes_on_later(self):
        def cut(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "audio/mpeg")
            handler.send_header("Transfer-Encoding", "chunked")
            handler.end_headers()
            handler.wfile.write(b"400\r\n" + b"x" * 100)
            handler.close_connection = True

        self.web.routes["/a.mp3"] = cut
        episode_id = self.episode()
        self.assertFalse(self.fetch(episode_id).is_downloaded)
        self.assertIn("connection was lost", self.db.get_log(1)[0]["reason"])
        self.web.routes["/a.mp3"] = (200, {"Content-Length": "abc", "Connection": "close", **AUDIO}, self.audio)
        self.assertEqual(Path(self.fetch(episode_id).file_path).read_bytes(), self.audio)

    def test_a_file_that_changed_on_the_server_starts_again(self):
        """Hosts put other advertisements into an episode for every request. The rest of the new file was appended to
        the start of the old one."""
        other = bytes(reversed(self.audio))
        for name, before, after in (("etag", {"ETag": '"a"'}, {"ETag": '"b"'}),
                                    ("date", {"Last-Modified": http_date(1)}, {"Last-Modified": http_date(2)}),
                                    ("nothing said", {}, {"ETag": '"b"'})):
            with self.subTest(name):
                path = f"/{name.replace(' ', '-')}.mp3"
                episode_id = self.episode(path)
                self.web.routes[path] = self.ranged(before, cut=9000)
                self.assertFalse(self.fetch(episode_id).is_downloaded)
                longer = other if name != "nothing said" else other + b"more"
                self.web.routes[path] = self.ranged(after, audio=longer)
                self.assertEqual(Path(self.fetch(episode_id).file_path).read_bytes(), longer)

    def test_the_last_bytes_of_an_episode_the_server_calls_a_text(self):
        """Some hosts say text/plain. A short text is a message of the server, but the rest of an episode is not one."""
        audio = self.audio * (400_000 // len(self.audio) + 1)
        headers = {"Content-Type": "text/plain", "ETag": '"a"'}
        episode_id = self.episode()
        self.web.routes["/a.mp3"] = self.ranged(headers, audio=audio, cut=len(audio) - 5000)
        self.assertFalse(self.fetch(episode_id).is_downloaded)
        self.web.routes["/a.mp3"] = self.ranged(headers, audio=audio)
        self.assertEqual(Path(self.fetch(episode_id).file_path).read_bytes(), audio)

    def test_the_same_file_continues(self):
        for name, headers in (("etag", {"ETag": '"a"'}), ("date", {"Last-Modified": http_date(1)}), ("size", {}),
                              ("weak", {"ETag": 'W/"a"'})):
            with self.subTest(name):
                path, seen = f"/{name}.mp3", []
                episode_id = self.episode(path)
                self.web.routes[path] = self.ranged(headers, cut=9000)
                self.fetch(episode_id)
                self.web.routes[path] = self.ranged(headers, seen)
                self.assertEqual(Path(self.fetch(episode_id).file_path).read_bytes(), self.audio)
                self.assertEqual(seen, ["bytes=9000-"])

    def test_a_part_the_server_starts_elsewhere(self):
        """The answer to "from byte 9000" that begins at 0 was appended all the same."""
        episode_id = self.episode()
        self.web.routes["/a.mp3"] = self.ranged(cut=9000)
        self.fetch(episode_id)

        def from_zero(handler):
            handler.send_response(206 if handler.headers.get("Range") else 200)
            handler.send_header("Content-Type", "audio/mpeg")
            handler.send_header("Content-Length", str(len(self.audio)))
            handler.send_header("Content-Range", f"bytes 0-{len(self.audio) - 1}/{len(self.audio)}")
            handler.end_headers()
            handler.wfile.write(self.audio)

        self.web.routes["/a.mp3"] = from_zero
        self.assertEqual(Path(self.fetch(episode_id).file_path).read_bytes(), self.audio)

    def test_the_start_of_another_file_is_not_continued(self):
        """The episode has another address since: what is there is the start of the file at the old one."""
        episode_id = self.episode("/old.mp3")
        self.web.routes["/old.mp3"] = self.ranged(cut=9000)
        self.fetch(episode_id)
        part = self.part(episode_id)
        self.assertEqual(part.read_bytes(), self.audio[:9000])
        self.db.update_episode(episode_id, media_url=self.web.base + "/new.mp3")
        self.web.routes["/new.mp3"] = self.ranged(audio=bytes(reversed(self.audio)))
        self.assertEqual(Path(self.fetch(episode_id).file_path).read_bytes(), bytes(reversed(self.audio)))
        self.assertFalse(part.exists())

    def test_an_unfinished_download_goes_on_where_it_was_begun(self):
        """Not in the folder its podcast would have today: the host has given it another title since."""
        episode_id, seen = self.episode(), []
        self.web.routes["/a.mp3"] = self.ranged(cut=9000)
        self.fetch(episode_id)
        part = self.part(episode_id)
        self.db.update_feed(self.db.get_episode(episode_id).feed_id, title="Renamed")
        self.assertEqual(self.part(episode_id), part)
        self.web.routes["/a.mp3"] = self.ranged(seen=seen)
        done = Path(self.fetch(episode_id).file_path)
        self.assertEqual((seen, done.parent, done.read_bytes()), (["bytes=9000-"], part.parent, self.audio))
        self.assertEqual(self.db.here_ids("part"), [])
        self.fetch(other := self.episode("/b.mp3"))  # not found, so nothing of it stays: no file and no note
        self.assertEqual((self.db.here_ids("part"), self.db.get_episode(other).is_downloaded), ([], False))

    def test_a_download_that_had_only_just_begun_leaves_no_second_file(self):
        """omaPOD was killed before anything arrived, and the podcast has another title since."""
        from omapod.net.downloads import Partial

        episode_id, part = self.episode(), self.folder() / new_partial_name()
        part.parent.mkdir(parents=True)
        part.touch()
        self.db.set_here("part", episode_id, Partial(part.parent.name, part.name).dump())
        self.db.update_feed(self.db.get_episode(episode_id).feed_id, title="Renamed")
        self.web.routes["/a.mp3"] = (200, AUDIO, self.audio)
        done = Path(self.fetch(episode_id).file_path)
        self.assertEqual([path for path in part.parent.parent.rglob("*") if path.is_file()], [done])

    def test_unfinished_downloads_of_episodes_that_are_gone_do_not_stay(self):
        """A podcast can go while the background refresh downloads for it, and an episode with what it had noted."""
        self.web.routes["/a.mp3"] = self.web.routes["/b.mp3"] = self.ranged(cut=9000)
        gone, there = self.episode("/a.mp3"), self.episode("/b.mp3")
        self.fetch(gone)
        self.fetch(there)
        parts = self.part(gone), self.part(there)
        self.db.execute("DELETE FROM episodes WHERE id = ?", (gone,))
        self.library.cleanup_partials()
        self.assertEqual(([part.exists() for part in parts], self.db.here_ids("part")), ([False, True], [there]))

    def slow(self, started, release):
        def answer(handler):
            handler.send_response(200)
            handler.send_header("Content-Type", "audio/mpeg")
            handler.send_header("Content-Length", str(len(self.audio)))
            handler.end_headers()
            handler.wfile.write(self.audio[:5000])
            started.set()
            release.wait(10)
            handler.wfile.write(self.audio[5000:])
        return answer

    def test_quitting_keeps_what_arrived_and_cancelling_does_not(self):
        for action, kept in ((self.downloads.stop, True), (None, False)):
            started, release = threading.Event(), threading.Event()
            path = "/kept.mp3" if kept else "/cancelled.mp3"
            self.web.routes[path] = self.slow(started, release)
            episode_id = self.episode(path)
            if not kept:
                self.downloads = self.manager()
            self.library.download([episode_id])
            self.assertTrue(started.wait(10))
            part = self.part(episode_id)
            self.wait(lambda: part.exists() and part.stat().st_size == 5000)
            (action or (lambda: self.library.cancel_download(episode_id)))()
            release.set()
            self.wait(lambda: not self.downloads.is_active(episode_id))
            self.assertEqual(part.exists(), kept)

    def test_an_episode_cancelled_a_moment_ago_can_be_downloaded_again(self):
        started, release = threading.Event(), threading.Event()
        self.web.routes["/a.mp3"] = self.slow(started, release)
        episode_id = self.episode()
        self.library.download([episode_id])
        self.assertTrue(started.wait(10))
        self.library.cancel_download(episode_id)
        self.assertEqual(self.library.download([episode_id]), 1)
        release.set()
        self.wait(lambda: self.db.get_episode(episode_id).is_downloaded)
        self.assertEqual(Path(self.db.get_episode(episode_id).file_path).read_bytes(), self.audio)

    def test_what_the_user_deleted_or_cancelled_is_not_downloaded_again_automatically(self):
        self.settings.set("auto_download", True)
        self.web.routes["/a.mp3"] = (200, AUDIO, self.audio)
        episode_id = self.episode(state=-1)
        self.assertEqual(self.library.auto_download(), 1)
        self.wait(lambda: self.db.get_episode(episode_id).is_downloaded)
        self.library.delete_downloads([episode_id])
        self.db.update_episode(episode_id, state=-1)
        self.assertEqual(self.library.auto_download(), 0)
        started, release = threading.Event(), threading.Event()
        self.web.routes["/b.mp3"] = self.slow(started, release)
        other = self.episode("/b.mp3", state=-1)
        self.assertEqual(self.library.auto_download(), 1)
        self.assertTrue(started.wait(10))
        self.library.cancel_download(other)
        release.set()
        self.wait(lambda: not self.downloads.active_ids())
        self.assertEqual(self.library.auto_download(), 0)

    def test_files_of_an_added_folder_do_not_count_as_downloads(self):
        """A folder with more files than the episode limit stopped automatic downloads and cost the real ones."""
        folder = Path(self.tmp) / "books"
        folder.mkdir()
        for number in range(4):
            shutil.copy(FIX / "tone.mp3", folder / f"{number}.mp3")
        self.library.add_local_folder(str(folder))
        self.settings.update({"auto_download": True, "episode_cache": 3, "episode_cleanup": 0})
        self.web.routes["/a.mp3"] = self.web.routes["/b.mp3"] = (200, AUDIO, self.audio)
        first = self.fetch(self.episode("/a.mp3"))
        self.library.mark_played([first.id])
        self.db.update_episode(first.id, last_played=1, completed_at=1)
        self.episode("/b.mp3", state=-1)
        self.assertEqual(self.library.auto_download(), 1)
        self.assertTrue(Path(first.file_path).exists())

    def test_a_download_that_cannot_be_deleted_stays_in_the_library(self):
        self.web.routes["/a.mp3"] = (200, AUDIO, self.audio)
        episode = self.fetch(self.episode())
        with mock.patch("omapod.core.library.remove_download", side_effect=PermissionError(13, "Permission denied")):
            self.assertEqual(self.library.delete_downloads([episode.id]), 0)
        self.assertTrue(self.db.get_episode(episode.id).is_downloaded)
        self.assertEqual(self.library.delete_downloads([episode.id]), 1)
        self.assertFalse(Path(episode.file_path).exists())

    def test_moving_downloads_says_what_stays_and_waits_for_running_ones(self):
        from omapod.events import bus

        said = []
        bus.subscribe("message", lambda text, *_rest: said.append(text))
        for path in ("/a.mp3", "/b.mp3"):
            self.web.routes[path] = (200, AUDIO, self.audio)
        first, second = self.fetch(self.episode("/a.mp3")), self.fetch(self.episode("/b.mp3"))
        started, release = threading.Event(), threading.Event()
        self.web.routes["/c.mp3"] = self.slow(started, release)
        third = self.episode("/c.mp3")
        self.library.download([third])
        self.assertTrue(started.wait(10))
        target = Path(self.tmp) / "elsewhere"
        with self.assertRaises(ValueError):
            self.library.move_downloads(str(target))
        release.set()
        self.wait(lambda: self.db.get_episode(third).is_downloaded)
        real = os.link

        def link(name, *args, **more):
            if name.startswith("b"):
                raise OSError(28, "No space left on device")
            return real(name, *args, **more)

        with mock.patch("os.link", link), mock.patch("omapod.config._copy_into", side_effect=OSError(28, "No space left")):
            self.assertEqual(self.library.move_downloads(str(target)), 2)
        self.assertTrue(any("b.mp3" in text for text in said), said)
        self.assertTrue(Path(self.db.get_episode(first.id).file_path).is_relative_to(target))
        self.assertEqual(self.db.get_episode(second.id).file_path, second.file_path)

    def test_who_may_read_a_download_is_up_to_the_umask(self):
        """The download folder can be one that a media server of another account reads."""
        for umask, mode in ((0o022, 0o644), (0o077, 0o600)):
            with self.subTest(oct(umask)):
                self.addCleanup(os.umask, os.umask(umask))
                self.web.routes[f"/{umask}.mp3"] = (200, AUDIO, self.audio)
                done = Path(self.fetch(self.episode(f"/{umask}.mp3")).file_path)
                self.assertEqual(oct(done.stat().st_mode & 0o777), oct(mode))
                target = Path(self.tmp) / f"moved {umask}"
                with mock.patch("os.link", side_effect=OSError(errno.EXDEV, os.strerror(errno.EXDEV))):
                    self.library.move_downloads(str(target))  # to another file system: a copy
                copied = target / done.parent.name / done.name
                self.assertEqual(oct(copied.stat().st_mode & 0o777), oct(mode))

    def test_without_hard_links_a_finished_download_is_renamed_not_copied(self):
        """exFAT and some network folders know no second name for a file. A copy takes the room a second time: on a
        nearly full stick, the finished download was lost."""
        full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        for code in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
            with self.subTest(errno.errorcode[code]):
                path = f"/{errno.errorcode[code]}.mp3"
                self.web.routes[path] = (200, AUDIO, self.audio)
                episode_id = self.episode(path, title="same title")
                self.folder().mkdir(parents=True, exist_ok=True)
                (self.folder() / "same title.mp3").write_bytes(b"another file")
                with mock.patch("os.link", side_effect=OSError(code, os.strerror(code))), \
                        mock.patch("omapod.config._copy_into", side_effect=full):
                    done = Path(self.fetch(episode_id).file_path)
                files = {part.name: part.read_bytes() for part in self.folder().iterdir()}
                self.assertEqual(sorted(files), ["same title (2).mp3", "same title.mp3"])
                self.assertEqual((done.name, files["same title.mp3"]), ("same title (2).mp3", b"another file"))
                self.assertTrue(files[done.name] == self.audio)
                self.assertEqual(self.db.here_ids("part"), [])
                self.library.delete_downloads([episode_id])

    def test_a_finished_download_that_cannot_be_renamed_leaves_no_empty_file(self):
        real = os.replace

        def replace(source, *args, **more):
            if str(source).endswith(".part"):
                raise OSError(errno.EIO, os.strerror(errno.EIO))
            return real(source, *args, **more)

        self.web.routes["/a.mp3"] = (200, AUDIO, self.audio)
        with mock.patch("os.link", side_effect=OSError(errno.EPERM, os.strerror(errno.EPERM))), \
                mock.patch("os.replace", replace):
            episode = self.fetch(self.episode())
        self.assertFalse(episode.is_downloaded)
        self.assertEqual((list(self.folder().iterdir()), self.db.here_ids("part")), ([], []))

    def test_a_folder_that_does_not_answer_holds_up_only_its_download(self):
        """A folder on a server that is out of reach can keep whoever opens it waiting for minutes. Nothing the app
        saves meanwhile waits with it."""
        from omapod.net import downloads

        for step in ("open_podcast_folder", "create_partial"):
            with self.subTest(step):
                real, asked, answers = getattr(downloads, step), threading.Event(), threading.Event()
                self.addCleanup(answers.set)

                def waiting(*args, **more):
                    asked.set()
                    answers.wait(20)
                    return real(*args, **more)

                self.web.routes[f"/{step}.mp3"] = (200, AUDIO, self.audio)
                episode_id = self.episode(f"/{step}.mp3")
                with mock.patch.object(downloads, step, waiting):
                    self.library.download([episode_id])
                    self.assertTrue(asked.wait(10))
                    saving = threading.Thread(target=self.library.save_position, args=(episode_id, 1000), daemon=True)
                    saving.start()
                    saving.join(3)
                    waited = saving.is_alive()
                    answers.set()
                    self.wait(lambda: not self.downloads.is_active(episode_id))
                    saving.join(10)
                self.assertFalse(waited, "saving waited for the folder")
                self.assertTrue(self.db.get_episode(episode_id).is_downloaded)

    def test_a_download_the_other_process_begins_at_the_same_moment_is_left_to_it(self):
        """The app and the background refresh: both found nothing noted, and the other one was first."""
        from omapod.net import downloads

        episode_id, theirs, seen = self.episode(), new_partial_name(), []
        real = downloads.create_partial

        def beaten(folder_fd):
            self.db.set_here("part", episode_id, downloads.Partial(self.folder().name, theirs).dump())
            return real(folder_fd)

        self.web.routes["/a.mp3"] = self.ranged(seen=seen)
        with mock.patch.object(downloads, "create_partial", beaten):
            episode = self.fetch(episode_id)
        self.assertEqual((episode.is_downloaded, seen, list(self.folder().iterdir())), (False, [], []))
        self.assertEqual(self.part(episode_id).name, theirs)


class TwoLibraries(WithDownloads):
    """Marketplace review of 0.1.8: two libraries can use one download folder (two accounts and a shared media folder)
    and have the same podcast, with the same episode under the same number. Both called its unfinished download
    .<number>.part: each went on with the other's, and removing the podcast in one deleted it for the other."""

    def setUp(self):
        super().setUp()
        from omapod import config
        from omapod.core.library import Library
        from omapod.db import Database

        config._settings = self.settings  # one settings object, as in the app (downloads_dir reads it)
        self.settings.set("downloads_dir", str(Path(self.tmp) / "shared"))
        self.ours = self.db, self.library, self.downloads
        self.db = Database(Path(self.tmp) / "theirs.db")
        self.addCleanup(self.db.close)
        self.library = Library(self.db, self.settings)
        self.downloads = self.manager()
        self.theirs = self.db, self.library, self.downloads

    def use(self, library):
        self.db, self.library, self.downloads = library

    def begin(self, library):
        """The first 9000 bytes of the episode arrive in this library's download: (its number, the file)."""
        self.use(library)
        episode_id = self.episode()
        self.web.routes["/a.mp3"] = self.ranged(cut=9000)
        self.fetch(episode_id)
        return episode_id, self.part(episode_id)

    def test_removing_a_podcast_leaves_the_other_librarys_unfinished_download(self):
        for begun in (False, True):
            with self.subTest(begun=begun):
                their_id, theirs = self.begin(self.theirs)
                if begun:
                    our_id, ours = self.begin(self.ours)
                    self.assertNotEqual(ours, theirs)
                    self.assertEqual(ours.read_bytes(), self.audio[:9000])
                else:
                    self.use(self.ours)
                    our_id = self.episode()
                self.assertEqual(our_id, their_id)  # and the podcast has the same title: the same folder
                self.library.unsubscribe([self.db.get_episode(our_id).feed_id])
                self.assertEqual([part.name for part in theirs.parent.iterdir()], [theirs.name])
                self.use(self.theirs)
                seen = []
                self.web.routes["/a.mp3"] = self.ranged(seen=seen)
                self.assertEqual(Path(self.fetch(their_id).file_path).read_bytes(), self.audio)
                self.assertEqual(seen, ["bytes=9000-"])
                self.library.unsubscribe([self.db.get_episode(their_id).feed_id])

    def test_a_download_under_way_stays_the_other_librarys(self):
        """Cancelling, moving the downloads and tidying up at the start, too, only reach what this library began."""
        _their_id, theirs = self.begin(self.theirs)
        our_id, ours = self.begin(self.ours)
        self.library.cleanup_partials()
        self.assertTrue(ours.exists() and theirs.exists())
        self.library.move_downloads(str(Path(self.tmp) / "elsewhere"))
        self.assertEqual((ours.exists(), theirs.exists(), self.db.here_ids("part")), (False, True, []))
        self.assertFalse(self.db.get_episode(our_id).is_downloaded)

    def test_what_older_versions_left_goes_only_from_omapods_own_folder(self):
        """.<number>.part does not say whose it is. In a folder the user chose it could be the other library's."""
        self.use(self.ours)
        for chosen in (True, False):
            with self.subTest(chosen=chosen):
                if not chosen:
                    self.settings.reset("downloads_dir")
                episode_id = self.episode(f"/{chosen}.mp3")
                self.folder().mkdir(parents=True)
                old, other = self.folder() / f".{episode_id}.part", self.folder() / f".{episode_id + 1}.part"
                for part in (old, other):
                    part.write_bytes(self.audio[:9000])
                noted = {"url": self.web.base + f"/{chosen}.mp3", "etag": "", "modified": "", "total": len(self.audio)}
                self.db.set_here("part", episode_id, json.dumps(noted))  # as 0.1.8 did
                self.library.cleanup_partials()
                self.assertEqual((old.exists(), other.exists(), self.db.here_ids("part")), (chosen, True, []))
                seen = []
                self.web.routes[f"/{chosen}.mp3"] = self.ranged(seen=seen)
                self.assertEqual(Path(self.fetch(episode_id).file_path).read_bytes(), self.audio)
                self.assertEqual(seen, [None])  # from the start
                self.assertEqual((old.exists(), other.read_bytes()), (chosen, self.audio[:9000]))

    def test_a_new_partial_never_takes_an_existing_file(self):
        """Even a random name can already be in use. Only a file this library has noted may be resumed."""
        self.use(self.ours)
        episode_id = self.episode()
        self.folder().mkdir(parents=True)
        first, second = "a" * 16, "b" * 16
        other = self.folder() / f".omapod-{first}.part"
        other.write_bytes(b"not ours")
        self.web.routes["/a.mp3"] = self.ranged(cut=9000)
        with mock.patch("omapod.config.secrets.token_hex", side_effect=[first, second]):
            self.fetch(episode_id)
        self.assertEqual(other.read_bytes(), b"not ours")
        self.assertEqual(self.part(episode_id).read_bytes(), self.audio[:9000])

    def test_an_unreadable_note_does_not_authorize_deletion(self):
        self.use(self.ours)
        self.settings.reset("downloads_dir")
        episode_id = self.episode()
        self.folder().mkdir(parents=True)
        other = self.folder() / f".{episode_id}.part"
        other.write_bytes(b"not ours")
        self.db.set_here("part", episode_id, "{}")
        self.library.cleanup_partials()
        self.assertTrue(other.is_file())

    def test_a_finished_download_never_takes_the_name_of_another_file(self):
        """The name was looked up and then taken: a file the other library finished in between was gone."""
        from omapod.net.downloads import DownloadManager

        real = DownloadManager._target_name

        def target_name(*args):
            name = real(*args)
            (self.folder() / name).write_bytes(b"theirs")
            return name

        self.web.routes["/a.mp3"] = (200, AUDIO, self.audio)
        with mock.patch.object(DownloadManager, "_target_name", target_name):
            done = Path(self.fetch(self.episode()).file_path)
        files = {part.name: part.read_bytes() for part in self.folder().iterdir()}
        self.assertEqual(sorted(files), ["a.mp3 (2).mp3", "a.mp3.mp3"])
        self.assertEqual((files["a.mp3.mp3"], done.name), (b"theirs", "a.mp3 (2).mp3"))
        self.assertTrue(files[done.name] == self.audio)

    def test_a_download_that_cannot_get_its_name_leaves_nothing(self):
        self.web.routes["/a.mp3"] = (200, AUDIO, self.audio)
        with mock.patch("omapod.net.downloads.move_into", side_effect=OSError(5, "Input/output error")):
            episode = self.fetch(self.episode())
        self.assertFalse(episode.is_downloaded)
        self.assertEqual((list(self.folder().iterdir()), self.db.here_ids("part")), ([], []))


# ---------------------------------------------------------------- folders of files


class AddedFolders(WithLibrary):
    def setUp(self):
        super().setUp()
        self.folder = Path(self.tmp) / "audiobooks"
        (self.folder / "part one").mkdir(parents=True)
        for name in ("a.mp3", "part one/b.mp3"):
            shutil.copy(FIX / "tone.mp3", self.folder / name)

    def add(self):
        feed_id = self.library.add_local_folder(str(self.folder))
        ids = {e.title: e.id for e in self.db.get_episodes(feed_id=feed_id)}
        self.library.set_favorite([ids["a"]])
        self.library.save_position(ids["b"], 4000)
        return feed_id

    def kept(self, feed_id):
        episodes = {e.title: e for e in self.db.get_episodes(feed_id=feed_id)}
        return ("a" in episodes and bool(episodes["a"].favorite), "b" in episodes and episodes["b"].position == 4000)

    def mounted_at(self, *places):
        """As if drives were mounted there: os.path.ismount says so."""
        real = os.path.ismount
        return mock.patch("os.path.ismount", lambda path: Path(path) in [self.folder / p for p in places] or real(path))

    def test_a_drive_that_is_not_connected_costs_no_episodes(self):
        """Its mount point is an empty folder then: all episodes went, with their favorites and positions."""
        with self.mounted_at(""):
            feed_id = self.add()
        away = self.folder.rename(Path(self.tmp) / "drive")
        self.folder.mkdir()
        self.library.refresh_feed(feed_id)
        self.assertEqual(self.kept(feed_id), (True, True))
        self.assertIn("drive", self.db.get_feed(feed_id).refresh_error)
        self.library.refresh_feed(feed_id)  # and it stays that way however often it is looked at
        self.assertEqual(self.kept(feed_id), (True, True))
        self.folder.rmdir()
        away.rename(self.folder)
        with self.mounted_at(""):
            self.library.refresh_feed(feed_id)
        self.assertEqual((self.kept(feed_id), self.db.get_feed(feed_id).refresh_error), ((True, True), ""))

    def test_a_drive_mounted_inside_the_folder(self):
        with self.mounted_at("part one"):
            feed_id = self.add()
        shutil.rmtree(self.folder / "part one")
        (self.folder / "part one").mkdir()
        (self.folder / "a.mp3").unlink()  # this one the user deleted
        self.library.refresh_feed(feed_id)
        self.assertEqual(self.kept(feed_id), (False, True))

    def test_folders_and_files_that_cannot_be_read(self):
        feed_id = self.add()
        real = os.scandir

        def scandir(path="."):
            if Path(path).name == "part one":
                raise PermissionError(13, "Permission denied", str(path))
            return real(path)

        with mock.patch("os.scandir", scandir):
            self.library.refresh_feed(feed_id)
        self.assertEqual(self.kept(feed_id), (True, True))
        away = (self.folder / "a.mp3").rename(Path(self.tmp) / "a.mp3")
        (self.folder / "a.mp3").symlink_to(Path(self.tmp) / "not-there" / "a.mp3")  # a link onto a missing drive
        self.library.refresh_feed(feed_id)
        self.assertEqual(self.kept(feed_id), (True, True))
        (self.folder / "a.mp3").unlink()
        away.rename(self.folder / "a.mp3")
        self.library.refresh_feed(feed_id)
        self.assertEqual((self.kept(feed_id), self.db.get_feed(feed_id).refresh_error), ((True, True), ""))

    def test_an_empty_folder_of_a_podcast_from_before_is_left_alone(self):
        feed_id = self.add()
        self.db.execute("DELETE FROM meta WHERE key GLOB 'here:*'")
        shutil.rmtree(self.folder)
        self.folder.mkdir()
        self.library.refresh_feed(feed_id)
        self.assertEqual(self.kept(feed_id), (True, True))

    def test_deleted_files_still_take_their_episodes_along(self):
        feed_id = self.add()
        (self.folder / "a.mp3").unlink()
        (self.folder / "part one" / "b.mp3").unlink()
        self.library.refresh_feed(feed_id)
        self.assertEqual(self.db.get_episodes(feed_id=feed_id), [])

    def test_a_file_name_that_is_no_text(self):
        """One such name kept the whole folder from being read, without a word."""
        shutil.copy(FIX / "tone.mp3", os.fsencode(self.folder) + b"/caf\xe9.mp3")
        feed_id = self.library.add_local_folder(str(self.folder))
        self.assertEqual(self.titles(feed_id), ["a", "b"])
        self.assertIn("1 file has a name", self.db.get_feed(feed_id).refresh_error)
        entries = len(self.db.get_log())
        self.library.refresh_feed(feed_id)
        self.assertEqual(len(self.db.get_log()), entries)  # said once, not every hour

    def test_a_file_from_1970_counts_as_there(self):
        os.utime(self.folder / "a.mp3", (0, 0))
        feed_id = self.library.add_local_folder(str(self.folder))
        self.assertTrue(all(e.is_downloaded for e in self.db.get_episodes(feed_id=feed_id)))


# ---------------------------------------------------------------- the database


class Storage(WithLibrary):
    def test_the_reason_a_change_failed_is_the_one_reported(self):
        import sqlite3

        conn = self.db.conn()
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        conn.execute(f"PRAGMA max_page_count = {pages}")
        with self.assertRaisesRegex(sqlite3.OperationalError, "full"):
            with self.db.tx() as inside:
                for number in range(400):
                    inside.execute("INSERT INTO meta(key, value) VALUES(?, ?)", (f"k{number}", "x" * 4000))
        conn.execute("PRAGMA max_page_count = 1000000")
        self.db.set_meta("later", "works")
        self.assertEqual(self.db.get_meta("later"), "works")

    def test_search_takes_signs_literally_and_ignores_the_case_of_every_letter(self):
        feed_id = self.subscribe(item("1", self.web.base + "/1.mp3", "100% Wahrheit"),
                                 item("2", self.web.base + "/2.mp3", "Ärzte ohne Grenzen"),
                                 item("3", self.web.base + "/3.mp3", "snake_case"), title="Übermorgen")
        def found(text):
            return sorted(e.guid for e in self.db.search_episodes(text, feed_id=feed_id))

        self.assertEqual([found(text) for text in ("100%", "0% w", "%", "_", "ärzte", "ÄRZTE", "grenzen", "e_c")],
                         [["1"], ["1"], ["1"], ["3"], ["2"], ["2"], ["2"], ["3"]])
        self.assertEqual([len(self.db.search_feeds(text)) for text in ("übermorgen", "ÜBER", "%", "x")], [1, 1, 0, 0])

    def test_text_nobody_can_write_does_not_stop_the_library(self):
        feed_id = self.subscribe(item("1", self.web.base + "/1.mp3"))
        episode_id = self.db.get_episodes(feed_id=feed_id)[0].id
        self.db.update_episode(episode_id, title="a\ud800", psc_chapters=[{"title": "\udfff"}])
        self.db.set_chapters(episode_id, [{"start": 0, "title": "\ud800"}], "embedded")
        self.db.add_log("feed", feed_id, "\ud800", "http://h.example/\ud800", False, "\ud800", "\ud800" * 9000)
        self.assertEqual(self.db.get_episode(episode_id).title, "a?")
        self.assertLessEqual(len(self.db.get_log(1)[0]["detail"]), 4000)

    def test_an_imported_library_shows_no_more_chapters_than_a_feed_may_have(self):
        from omapod.feeds.chapters import MAX_CHAPTERS

        feed_id = self.subscribe(item("1", self.web.base + "/1.mp3"))
        episode_id = self.db.get_episodes(feed_id=feed_id)[0].id
        with self.db.tx() as conn:
            conn.executemany("INSERT INTO chapters(episode_id, start_ms, title) VALUES(?, ?, 'c')",
                             [(episode_id, number) for number in range(MAX_CHAPTERS + 500)])
        self.assertEqual(len(self.db.get_chapters(episode_id)), MAX_CHAPTERS)

    def test_notes_about_files_stay_on_the_computer_they_are_about(self):
        from omapod.db import Database, rebuild

        self.db.set_meta("last_refresh_all", 5)
        self.db.set_here("mounts", 3, '[""]')
        target = Path(self.tmp) / "other.db"
        target.touch()
        rebuild(self.db.path, str(target))
        other = Database(target)
        self.addCleanup(other.close)
        self.assertEqual((other.get_meta("last_refresh_all"), other.get_here("mounts", 3)), ("5", None))


if __name__ == "__main__":
    unittest.main()
