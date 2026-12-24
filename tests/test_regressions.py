"""Bugs found in the reviews before 0.1.6 and 0.1.7, a test for each; what must not change along with them has one,
too."""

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

from tests.test_library import FIX, make_env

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


def item(guid="", url="", title="Episode", at=1_760_000_000, duration=""):
    return ("<item>" + f"<title>{title}</title>" + (f'<guid isPermaLink="false">{guid}</guid>' if guid else "")
            + (f"<pubDate>{http_date(at)}</pubDate>" if at else "")
            + (f"<itunes:duration>{duration}</itunes:duration>" if duration else "")
            + (f'<enclosure url="{url}" length="20000" type="audio/mpeg"/>' if url else "") + "</item>")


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


class Downloads(WithLibrary):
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

    def test_what_another_podcast_left_under_the_number_is_not_continued(self):
        """Up to 0.1.6 an episode could get the number of a deleted one, and unfinished downloads are named by them."""
        episode_id = self.episode("/old.mp3")
        self.web.routes["/old.mp3"] = self.ranged(cut=9000)
        self.fetch(episode_id)
        part = self.folder() / f".{episode_id}.part"
        self.assertTrue(part.exists())
        left_over = part.read_bytes()
        self.library.unsubscribe([self.db.get_episode(episode_id).feed_id])
        self.assertFalse(part.exists())  # nor does it stay behind
        again = self.episode("/new.mp3")
        self.folder().mkdir(parents=True, exist_ok=True)
        (self.folder() / f".{again}.part").write_bytes(left_over)
        self.web.routes["/new.mp3"] = self.ranged(audio=bytes(reversed(self.audio)))
        self.assertEqual(Path(self.fetch(again).file_path).read_bytes(), bytes(reversed(self.audio)))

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
            part = self.folder() / f".{episode_id}.part"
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
