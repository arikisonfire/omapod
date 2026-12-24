"""Bugs in the windows and dialogs found in the reviews before 0.1.6 and 0.1.8, a test for each."""

import os
import shutil
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.test_library import make_env
from tests.test_regressions import FEED, Web, item, quick, rss

try:
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, GLib, Gtk
except (ImportError, ValueError):
    Gdk = None

DAY = 86400


def widgets(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from widgets(child)
        child = child.get_next_sibling()


@unittest.skipIf(Gdk is None or Gdk.Display.get_default() is None, "needs a display, e.g. xvfb-run")
class Interface(unittest.TestCase):
    """The app as pages and dialogs see it (ctx), with a real library; the dialogs opened are in self.dialogs."""

    def setUp(self):
        from omapod.config import Credentials

        Adw.init()
        self.tmp, self.settings, self.db, self.library = make_env()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self.db.close)
        self.web = Web()
        self.addCleanup(self.web.close)
        self.said, self.shown, self.dialogs = [], [], []
        self.window = Adw.Window(content=Gtk.Box(), default_width=900, default_height=700)
        self.app = SimpleNamespace(
            settings=self.settings, credentials=Credentials(Path(self.tmp) / "credentials.json"), db=self.db,
            library=self.library, window=self.window, textures=SimpleNamespace(get=lambda *_args: None),
            theme=SimpleNamespace(theme=SimpleNamespace(name="Theme")), show_feed=self.shown.append,
            toast=lambda text, *_args, **_more: self.said.append(text), preview_url=self.shown.append,
            subscribe_from_uri=self.shown.append)
        self.window.sidebar_collapsed = lambda: False
        self.present = Adw.Dialog.present
        present = mock.patch.object(Adw.Dialog, "present", lambda dialog, _parent=None: self.dialogs.append(dialog))
        present.start()
        self.addCleanup(present.stop)

    def main_loop(self, until=lambda: False, seconds=15):
        """Lets the main loop run, as threads hand it their results; returns what until() says at the end."""
        end, context = time.monotonic() + seconds, GLib.MainContext.default()
        while not until() and time.monotonic() < end:
            if not context.iteration(False):
                time.sleep(0.005)
        return until()

    def settle(self):
        """What waits for the main loop by now has had its turn afterwards, also behind a window that is being drawn."""
        turn = []
        GLib.idle_add(turn.append, True)
        self.assertTrue(self.main_loop(lambda: bool(turn)))
        self.main_loop(seconds=0.05)

    def open_preferences(self):
        from omapod.ui.preferences import Preferences

        preferences = Preferences(self.app)
        self.window.present()
        self.present(preferences, self.window)
        self.settle()
        preferences.toast = self.app.toast  # its own ones are in the dialog
        return preferences

    def answer(self, response, password=None):
        """Answers the dialog opened last."""
        dialog = self.dialogs.pop()
        if password is not None:
            next(w for w in widgets(dialog.get_extra_child()) if isinstance(w, Gtk.PasswordEntry)).set_text(password)
        dialog.emit("response", response)

    def file(self, name, content):
        path = Path(self.tmp) / name
        path.write_bytes(content if isinstance(content, bytes) else content.encode())
        return str(path)


class ShowNotes(Interface):
    def shown_after(self, notes):
        """What the label shows for the notes of an episode after those of another one."""
        from omapod.ui.widgets.shownotes import ShowNotes as Label

        label = Label(None)
        label.set_text("the episode before")
        label.set_notes(notes)
        return label.get_text()

    def test_tags_that_are_not_closed_or_cross_each_other(self):
        """The label does not take such markup at all: it kept the notes of the episode shown before."""
        link = '<a href="https://a.example">'
        for name, notes, text in (
                ("not closed", f"<p>See {link}this page</p><p>More</p>", "See this page\n\nMore"),
                ("crossed", f"<p>See <b>{link}this</b></a> page</p>", "See this page"),
                ("a link in a link", f"<p>{link}one {link}two</a></a> three</p>", "one two three"),
                ("a time in an address", f"<p>{link}x</a> https://b.example/12:34/1:02:03</p>",
                 "x https://b.example/12:34/1:02:03"),
                ("an entity at the end of an address", "<p>https://b.example/?a&amp;</p>", "https://b.example/?a&"),
                ("cut within a link", "<p>" + "text " * 19990 + link + "a link past the limit " * 9 + "</a></p>",
                 None)):
            with self.subTest(name):
                shown = self.shown_after(notes)
                self.assertNotIn("the episode before", shown)
                if text is not None:
                    self.assertEqual(shown.strip(), text)

    def test_formatting_and_links_are_kept(self):
        from omapod.ui.widgets.shownotes import to_markup

        for notes, markup in (
                ("<p><b>one <i>two</b> three</i> four</p>", "<b>one <i>two</i></b><i> three</i> four"),
                ("<h2>Topics</h2><p>1:02 <a href='https://a.example/?x=1&amp;y'>page</a></p>",
                 '<b>Topics</b>\n\n<a href="omapod-seek:1:02">1:02</a> <a href="https://a.example/?x=1&amp;y">page</a>'),
                ("(see https://a.example/Cast_(show)), or https://b.example.",
                 '(see <a href="https://a.example/Cast_(show)">https://a.example/Cast_(show)</a>), or '
                 '<a href="https://b.example">https://b.example</a>.'),
                ("<html><head><title>Notes</title><body><p>text</p></body></html>", "text")):
            with self.subTest(notes):
                self.assertEqual(to_markup(notes), markup)

    def test_formatting_that_never_ends_stays_light_for_the_label(self):
        from omapod.ui.widgets.shownotes import ShowNotes as Label

        label = Label(None)
        window = Gtk.Window(child=label)
        with quick(self):
            label.set_notes("<b><i><u><s><tt>" + "</b>x<b></i>x<i></u>x<u></s>x<s></tt>x<tt>" * 2400)
            label.measure(Gtk.Orientation.VERTICAL, 600)
        window.destroy()


class PodcastLists(Interface):
    def opml(self, *podcasts):
        outlines = "".join(f'<outline type="rss" text="{title}" xmlUrl="{url}"/>' for title, url in podcasts)
        return self.file("list.opml", f'<opml version="2.0"><body>{outlines}</body></opml>')

    def podcasts(self, count):
        """{path: address} of podcasts the server has."""
        for number in range(count):
            self.web.routes[f"/{number}"] = (200, FEED, rss(item(guid="a", url=self.web.base + "/a.mp3"),
                                                            title=f"Cast {number}"))
        return [(f"Cast {number}", f"{self.web.base}/{number}") for number in range(count)]

    def opened(self):
        return self.main_loop(lambda: bool(self.dialogs or self.said))

    def test_an_import_with_the_parental_control_on(self):
        """It subscribed without asking for the password. AntennaPod asks here, too."""
        from omapod.ui.dialogs import password_hash
        from omapod.ui.pages.add import import_opml_file

        self.settings.update({"parental_enabled": True, "parental_password_hash": password_hash("1234")})
        podcasts, titles = self.podcasts(2), lambda: [f.title for f in self.db.get_feeds()]
        for password, expected in (("4321", []), ("1234", ["Cast 0", "Cast 1"])):
            self.said.clear()
            import_opml_file(self.app, self.opml(*podcasts))
            self.assertTrue(self.opened())
            self.answer("ok")
            self.assertEqual(len(self.dialogs), 1, "no password was asked for")
            self.answer("ok", password)
            self.main_loop(lambda: "Import done." in self.said, 15 if expected else 0.3)
            self.assertEqual(sorted(titles()), expected)

    def test_an_import_says_once_that_it_is_done(self):
        """A message for each podcast, three seconds each, kept coming for minutes after a long list."""
        from omapod.events import bus
        from omapod.ui.pages.add import import_opml_file

        messages = []
        self.addCleanup(bus.unsubscribe, bus.subscribe("message", lambda text, kind="": messages.append(text)))
        import_opml_file(self.app, self.opml(*self.podcasts(3)))
        self.assertTrue(self.opened())
        self.answer("ok")
        self.assertTrue(self.main_loop(lambda: "Import done." in self.said))
        self.settle()
        self.assertEqual((messages, len(self.db.get_feeds())), ([], 3))

    def test_the_window_does_not_wait_while_a_list_is_read(self):
        from omapod.ui.pages import add

        threads, real = [], add.parse_opml
        with mock.patch.object(add, "parse_opml", lambda data: (threads.append(threading.current_thread()), real(data))[1]):
            add.import_opml_file(self.app, self.opml(("Cast", "https://a.example/feed")))
            self.assertTrue(self.opened())
        self.assertIsNot(threads[0], threading.main_thread())

    def test_long_names_and_long_lists(self):
        from omapod.ui.pages import add

        with mock.patch.object(add, "MAX_OPML_CHOICE", 3, create=True):
            add.import_opml_file(self.app, self.opml(*((f"{n}" + "W" * 20_000, f"https://a.example/{n}") for n in range(5))))
            self.assertTrue(self.opened())
        rows = self.dialogs[0].get_extra_child()
        self.assertLess(rows.measure(Gtk.Orientation.HORIZONTAL, -1).minimum, 300)
        self.assertEqual(sum(isinstance(w, Gtk.CheckButton) for w in widgets(rows)), 3)
        self.assertIn("3", self.dialogs[0].get_body())

    def test_addresses_other_apps_write(self):
        from omapod.feeds.opml import parse_opml

        found = parse_opml('<opml><body><outline text="A" xmlUrl="feed:https://a.example/a"/><outline text="B" '
                           'xmlUrl="ITPC://b.example/b"/><outline text="C" xmlUrl="feed://c.example/c"/><outline text="D" '
                           'xmlUrl="file:///etc/passwd"/><outline text="E" xmlUrl="E"/></body></opml>')
        self.assertEqual([entry["url"] for entry in found],
                         ["https://a.example/a", "https://b.example/b", "https://c.example/c"])

    def test_a_podcast_already_there_under_an_address_with_a_login(self):
        from omapod.ui.pages.add import import_opml_file

        self.podcasts(1)
        self.library.subscribe_url(self.web.base + "/0")
        import_opml_file(self.app, self.opml(("Cast", self.web.base.replace("://", "://me:secret@") + "/0")))
        self.assertTrue(self.opened())
        self.assertEqual(self.said, ["You are already subscribed to every podcast in this file."])


class ParentalControl(Interface):
    def setUp(self):
        from omapod.ui.dialogs import password_hash

        super().setUp()
        self.settings.update({"parental_enabled": True, "parental_password_hash": password_hash("1234")})
        self.preferences = self.open_preferences()

    def row(self, title):
        return next(w for w in widgets(self.preferences) if isinstance(w, Adw.SwitchRow) and w.get_title() == title)

    def test_switching_it_off(self):
        """The switch stayed on after the right password, though the control was off."""
        row = self.row("Enable")
        row.set_active(False)
        self.assertTrue(row.get_active() and self.settings.get("parental_enabled"))  # until the password is entered
        self.answer("ok", "4321")
        self.assertTrue(row.get_active() and self.settings.get("parental_enabled"))
        row.set_active(False)
        self.answer("ok", "1234")
        self.assertEqual((row.get_active(), self.settings.get("parental_enabled"), self.dialogs), (False, False, []))

    def test_what_it_restricts_takes_the_password_too(self):
        """One click on the switch below, and it asked no more. AntennaPod asks before it opens these settings."""
        row = self.row("Restrict subscribing")
        row.set_active(False)
        self.assertTrue(row.get_active() and self.settings.get("parental_require_subscribe"))
        self.answer("cancel")
        self.assertTrue(row.get_active() and self.settings.get("parental_require_subscribe"))
        row.set_active(False)
        self.answer("ok", "1234")
        self.assertFalse(row.get_active() or self.settings.get("parental_require_subscribe"))
        row.set_active(True)  # on again: no password
        self.assertTrue(self.settings.get("parental_require_subscribe"))
        self.assertEqual(self.dialogs, [])

    def test_a_podcast_taken_out_of_the_archive(self):
        from gi.repository import Gio

        from omapod.ui.pages.subscriptions import SubscriptionsPage

        self.web.routes["/feed"] = (200, FEED, rss(item(guid="a", url=self.web.base + "/a.mp3")))
        feed_id = self.library.subscribe_url(self.web.base + "/feed")
        self.library.archive([feed_id])
        group = Gio.SimpleActionGroup()
        SubscriptionsPage._feed_actions(SimpleNamespace(ctx=self.app), group)
        group.activate_action("restore", GLib.Variant("x", feed_id))
        self.assertTrue(self.db.get_feed(feed_id).is_archived)
        self.answer("ok", "1234")
        self.assertFalse(self.db.get_feed(feed_id).is_archived)


class AddPodcast(Interface):
    def page(self):
        from omapod.ui.pages.add import AddPage

        self.app.show_preferences = lambda *_args: None
        page = AddPage(self.app)
        self.addCleanup(page.destroy_page)
        return page

    def test_suggestions_for_another_country_that_come_late(self):
        """Both answers were shown, one below the other."""
        from omapod.net import search
        from omapod.ui.pages.add import COUNTRIES

        waits = {"US": threading.Event(), "GB": threading.Event()}

        def top(country, _limit, _subscribed):
            waits[country.upper()].wait(5)
            return [search.SearchResult(title=country, feed_url="https://a.example")]

        with mock.patch.object(search, "top_podcasts", top):
            page = self.page()
            page.country.set_selected(COUNTRIES.index("us"))
            page._load_discover()
            page.country.set_selected(COUNTRIES.index("gb"))
            waits["GB"].set()
            tiles = lambda: [w.result.title for w in widgets(page.discover) if hasattr(w, "result")]  # noqa: E731
            self.assertTrue(self.main_loop(tiles))
            waits["US"].set()
            self.main_loop(seconds=0.3)
            self.assertEqual(tiles(), ["gb"])

    def test_a_directory_that_fails_in_an_unexpected_way(self):
        """The page went on searching forever."""
        from omapod.net import search

        page = self.page()
        with mock.patch.object(search, "search", side_effect=AttributeError("odd answer")), \
                mock.patch.object(search, "top_podcasts", side_effect=AttributeError("odd answer")), \
                mock.patch.object(threading, "excepthook"):
            page.entry.set_text("something")
            page._search()
            page._load_discover()
            self.main_loop(lambda: not page.spinner.get_visible() and "odd" in page.discover_note.get_text())
        self.assertEqual((page.spinner.get_visible(), page.status.get_text(), page.discover_note.get_text()),
                         (False, "odd answer", "odd answer"))

    def test_links_to_podcasts(self):
        """Links written another way were ignored without a word."""
        from omapod.ui.app import OmaPodApp

        for link, address in (("feed:https://a.example/f", "https://a.example/f"),
                              ("podcast://a.example/f", "https://a.example/f"),
                              ("PODCAST://a.example/f", "https://a.example/f"),
                              ("HTTPS://a.example/f", "HTTPS://a.example/f"),
                              ("antennapod-subscribe://https%3A%2F%2Fa.example%2Ff%3Fx", "https://a.example/f?x")):
            with self.subTest(link):
                self.shown.clear()
                OmaPodApp.subscribe_from_uri(self.app, link)
                self.assertEqual(self.shown, [address])
        self.shown.clear()
        OmaPodApp.subscribe_from_uri(self.app, "mailto:someone@a.example")
        self.assertEqual((self.shown, len(self.said)), ([], 1))

    def test_an_address_without_https(self):
        from omapod.net import search
        from omapod.ui.app import OmaPodApp

        asked = []
        with mock.patch.object(search.http, "get_json", lambda url: asked.append(url) or {"results": [
                {"feedUrl": self.web.base + "/feed"}]}):
            self.web.routes["/feed"] = (200, FEED, rss(item(guid="a", url=self.web.base + "/a.mp3")))
            OmaPodApp.preview_url(self.app, "podcasts.apple.com/de/podcast/cast/id1234567890")
            self.assertTrue(self.main_loop(lambda: bool(self.shown or self.said)))
        self.assertEqual((asked, len(self.shown), self.said),
                         (["https://itunes.apple.com/lookup?id=1234567890"], 1, []))

    def test_a_file_the_app_is_opened_with(self):
        """Without .opml or .xml at the end of its name, nothing happened."""
        from gi.repository import Gio

        from omapod.ui.app import OmaPodApp

        self.app.activate = lambda: None
        path = self.file("podcasts.txt", '<opml><body><outline text="A" xmlUrl="https://a.example/a"/></body></opml>')
        OmaPodApp.do_open(self.app, [Gio.File.new_for_path(path)], 1, "")
        self.assertTrue(self.main_loop(lambda: bool(self.dialogs or self.shown)))
        self.assertEqual((len(self.dialogs), self.shown), (1, []))

    def test_a_website_with_several_feeds(self):
        """The feeds' names are the website's: long ones went over the edge, equal ones could not be told apart, and
        an underscore was lost."""
        from omapod.ui.dialogs import choose_feed

        chosen = []
        choose_feed(self.window, [{"title": "RSS", "url": "https://a.example/one_feed"}, {"title": "RSS",
                    "url": "https://a.example/two"}, {"title": "W" * 20_000, "url": "https://a.example/3"},
                    {"title": "", "url": "https://a.example/4"}], chosen.append)
        dialog = self.dialogs[0]
        labels = [dialog.get_response_label(f"c{index}") for index in range(4)]
        self.assertEqual(labels[:2], ["RSS https://a.example/one__feed", "RSS https://a.example/two"])
        self.assertLess(len(labels[2]), 100)
        self.assertEqual(labels[3], "https://a.example/4")
        dialog.emit("response", "c1")
        self.assertEqual(chosen, ["https://a.example/two"])


class Settings(Interface):
    def setUp(self):
        super().setUp()
        self.preferences = self.open_preferences()

    def row(self, title):
        return next(w for w in widgets(self.preferences) if isinstance(w, Adw.EntryRow) and w.get_title() == title)

    def apply(self, title, text):
        row = self.row(title)
        row.set_text(text)
        row.emit("apply")
        return row.get_text()

    def test_the_port_of_the_proxy(self):
        """A typing mistake was an error only the terminal saw; the row looked as if it had been saved."""
        self.assertEqual(self.apply("Port", " 3128 "), " 3128 ")
        for wrong in ("80a", "70000", "0", "-1", "3 128", "9" * 5000):
            with self.subTest(wrong[:9]):
                self.said.clear()
                self.assertEqual(self.apply("Port", wrong), "3128")
                self.assertEqual((self.settings.get("proxy")["port"], len(self.said)), (3128, 1))
        self.apply("Port", "")
        self.assertEqual(self.settings.get("proxy")["port"], 0)

    def test_speeds_with_a_decimal_comma(self):
        """"1,5" was read as 1 and 5: the presets were gone, and only 1.0 was left."""
        for typed, speeds in (("1,5", [1.5]), ("0,75, 1, 1,25", [0.75, 1.0, 1.25]), ("0,8; 1; 2", [0.8, 1.0, 2.0]),
                              ("1.5x, 2×", [1.5, 2.0]), ("1,1.25,1.5", [1.0, 1.25, 1.5]), ("1,2,3", [1.0, 2.0, 3.0]),
                              ("9, fast, nan, 1", [1.0])):
            with self.subTest(typed):
                shown = self.apply("Playback speed presets", typed)
                self.assertEqual(self.settings.get("speed_presets"), speeds)
                self.assertEqual(shown, ", ".join(f"{s}" for s in speeds))
        self.assertEqual(self.apply("Playback speed presets", "fast"), "1.0")  # kept, and shown again

    def choose(self, method, path):
        """Runs a folder dialog that ends with this path (None: a place that is no folder of this computer)."""
        chosen = SimpleNamespace(get_path=lambda: path)
        dialog = SimpleNamespace(select_folder=lambda _window, _cancel, done: done(dialog, None),
                                 select_folder_finish=lambda _result: chosen)
        with mock.patch.object(Gtk, "FileDialog", lambda **_more: dialog):
            method()

    def test_a_download_folder_that_cannot_be_used(self):
        """What went wrong was only in the terminal."""
        before = self.settings.get("downloads_dir")
        self.choose(self.preferences._choose_folder, None)
        self.assertEqual(self.said, ["Choose a folder on this computer."])
        self.said.clear()
        blocked = self.file("file", "x") + "/folder"
        with mock.patch("traceback.print_exc"):
            self.choose(self.preferences._choose_folder, blocked)
            self.main_loop(lambda: bool(self.said))
        self.assertEqual((len(self.said), self.settings.get("downloads_dir")), (1, before))

    def test_a_local_folder_that_is_none(self):
        from omapod.ui.pages.add import AddPage

        self.choose(lambda: AddPage._choose_folder(SimpleNamespace(ctx=self.app)), None)
        self.main_loop(lambda: bool(self.said))
        self.assertEqual(self.said, ["Choose a folder on this computer."])

    def test_an_export_that_fails_in_the_database(self):
        """Nothing was said: it looked as if there was a copy."""
        file = SimpleNamespace(get_path=lambda: self.tmp + "/copy.db")
        dialog = SimpleNamespace(save=lambda _window, _cancel, done: done(dialog, None), save_finish=lambda _result: file)

        def broken(_path):
            raise sqlite3.OperationalError("disk I/O error")

        with mock.patch.object(Gtk, "FileDialog", lambda **_more: dialog):
            self.preferences._save_dialog("Database export", "copy.db", broken)
        self.assertEqual(self.said, ["Export error: disk I/O error"])

    def test_devices_of_a_sync_server(self):
        from omapod.sync.providers import GpodderNet

        client = GpodderNet("https://a.example", "user", "pass", "here")
        answer = [{"id": "phone", "caption": "W" * 20_000}, {"id": 5, "caption": "x"}, {"caption": "no id"}, "text",
                  {"id": "tablet", "caption": ["x"]}, {"id": "watch"}]
        with mock.patch.object(client, "_request", lambda *_args, **_more: SimpleNamespace(json=lambda: answer)):
            devices = client.devices()
        self.assertEqual([d["id"] for d in devices], ["phone", "tablet", "watch"])
        self.assertEqual([d["caption"] for d in devices[1:]], ["tablet", "watch"])
        with mock.patch("omapod.ui.preferences.GpodderNet", lambda *_args: SimpleNamespace(
                login=lambda: None, devices=lambda: devices)):
            self.preferences._gpodder_devices("a.example", "user", "pass")
            self.assertTrue(self.main_loop(lambda: bool(self.dialogs)))
        self.assertLess(self.dialogs[0].get_extra_child().measure(Gtk.Orientation.HORIZONTAL, -1).natural, 2500)

    def test_a_login_that_was_given_up_for_another(self):
        """Its server took its time. When it answered at last, that account took the place of the one the user had
        logged in to instead, and what is subscribed and heard here went there."""
        from omapod.sync.providers import SyncError
        from omapod.ui import preferences as module

        accounts, preferences, others = [], self.open_preferences(), set(threading.enumerate())
        self.app.sync = SimpleNamespace(set_account=lambda sync: accounts.append(sync["server"]))
        self.app.sync_now = lambda: None

        def until(condition):
            self.assertTrue(self.main_loop(condition, 5))

        def ended(running=0):
            until(lambda: len(set(threading.enumerate()) - others) <= running)
            self.settle()

        def log_in(server):
            preferences._gpodder_devices(server, "user", "pass")

        def choose_device():
            until(lambda: bool(self.dialogs))
            self.answer("ok")

        def another_server():
            log_in("fast.example")
            choose_device()
            until(lambda: bool(accounts))

        def nextcloud():
            preferences._run_nextcloud_flow("https://cloud.example")

        for step in ("login", "configure_device"):
            for says_no in (False, True):
                for other in (None, another_server, nextcloud):
                    with self.subTest(step=step, says_no=says_no, other=other and other.__name__):
                        accounts.clear(), self.dialogs.clear(), self.said.clear()
                        answer, cloud = threading.Event(), threading.Event()

                        def asked(server, what):
                            if (server, what) == ("slow.example", step):
                                answer.wait(5)
                                if says_no:
                                    raise SyncError("no")

                        def client(server, *_args):
                            return SimpleNamespace(login=lambda: asked(server, "login"), devices=lambda: [],
                                                   configure_device=lambda *_args: asked(server, "configure_device"))

                        def start(_flow):
                            cloud.wait(5)
                            raise SyncError("the end")

                        with mock.patch.object(module, "GpodderNet", client), \
                                mock.patch.object(module.NextcloudLoginFlow, "start", start):
                            log_in("slow.example")
                            if step == "configure_device":
                                choose_device()
                            if other is not None:
                                other()
                            found = (list(accounts), list(self.dialogs), list(self.said))
                            answer.set()
                            ended(running=other is nextcloud)
                            now = (accounts, self.dialogs, self.said)
                            if other is not None:
                                self.assertEqual(now, found)
                            else:  # nobody else was asked: it goes on
                                self.assertNotEqual(now, found)
                            cloud.set()
                            ended()

    def test_access_granted_while_cancel_is_clicked(self):
        """The app password the Nextcloud made at that moment stayed valid there, and nobody knew of it."""
        from omapod.sync.providers import NextcloudLoginFlow
        from omapod.ui import preferences as module
        from tests.fakeserver import FakeServer
        from tests.test_library import FIX

        for name, polls in (("while the answer is on its way", 2), ("before omaPOD asks again", 1)):
            with self.subTest(name), FakeServer(str(FIX / "tone.mp3")) as server:
                asked, cancelled = threading.Event(), threading.Event()
                poll = NextcloudLoginFlow.poll

                def slow_poll(flow):
                    result = poll(flow)
                    if server.sync.login_polls == polls:
                        asked.set()
                        cancelled.wait(15)
                    return result

                preferences = self.open_preferences()
                clock = SimpleNamespace(sleep=lambda _seconds: time.sleep(0.02), monotonic=time.monotonic)
                with mock.patch.object(NextcloudLoginFlow, "poll", slow_poll), mock.patch.object(module, "time", clock):
                    preferences._run_nextcloud_flow(server.base)
                    self.app.open_uri = lambda _uri: True
                    self.assertTrue(self.main_loop(asked.is_set))
                    self.answer("cancel")
                    cancelled.set()
                    self.assertTrue(self.main_loop(lambda: server.sync.revoked, 5))
                self.assertEqual((self.dialogs, self.app.credentials.get("sync")), ([], {}))


class Clocks(Interface):
    """The computer's clock was ahead for a while, as after an empty battery, and what happens every so often was noted
    with that time. It did not happen again until that day came."""

    def setUp(self):
        super().setUp()
        self.ahead = int(time.time()) + 400 * DAY
        self.done = []
        self.app.library = SimpleNamespace(refreshing=False)
        self.app.sync = SimpleNamespace(poll_due=lambda: False)
        self.app.sync_now = lambda: self.done.append("sync")
        self.app.refresh_all = lambda **_more: self.done.append("refresh")
        self.app._check_for_update = lambda: None
        self.app._auto_backup = lambda: None

    def test_refreshing_and_synchronizing(self):
        from omapod.ui import app as module
        from omapod.ui.app import OmaPodApp

        self.app._refresh_due = lambda: OmaPodApp._refresh_due(self.app)
        self.settings.update({"refresh_interval_min": 60, "sync_provider": "nextcloud"})
        for noted, expected in ((self.ahead, ["refresh", "sync"]), (int(time.time()) - 10, []), (0, ["refresh", "sync"])):
            self.db.set_meta("last_refresh_all", str(noted))
            self.settings.set("sync_last_attempt", noted)
            with self.subTest(noted), mock.patch.object(module, "preload_modules"):
                for run in (lambda: OmaPodApp._startup_tasks(self.app), lambda: OmaPodApp._periodic(self.app)):
                    self.done.clear()
                    run()
                    self.assertEqual(self.done, expected)
                self.done.clear()
                OmaPodApp._on_window_active(self.app, SimpleNamespace(is_active=lambda: True), None)
                self.assertEqual(self.done, expected[1:])

    def test_backups(self):
        from omapod import config
        from omapod.ui import app as module
        from omapod.ui import preferences
        from omapod.ui.app import OmaPodApp

        patched = mock.patch.object(module, "paths", config.paths)  # those of this test
        patched.start()
        self.addCleanup(patched.stop)
        self.settings.update({"auto_db_export": True, "auto_db_export_last": self.ahead})
        OmaPodApp._auto_backup(self.app)
        self.assertEqual(len(list(config.paths.backups.glob("*.db"))), 1)
        self.assertLessEqual(self.settings.get("auto_db_export_last"), time.time() + 1)
        # And one that fails in the database is said, not raised.
        self.settings.set("auto_db_export_last", 0)
        with mock.patch.object(preferences, "export_database", side_effect=sqlite3.OperationalError("disk I/O error")):
            OmaPodApp._auto_backup(self.app)
        self.assertEqual(self.said, ["Automatic database backup failed: disk I/O error"])


class Themes(unittest.TestCase):
    def test_theme_files_with_odd_content(self):
        """omaPOD did not start with a theme like these."""
        from omapod.ui import theme

        for name, colors, shell in (
                ("no UTF-8", b'accent = "#ff\xe90000"\nbackground = "#000000"', b"[font]\nbase-size = 14 # gr\xf6\xdfer"),
                ("infinite", b'accent = "#ff0000"', b"[font]\nbase-size = inf\n[controls]\nnormal-fill-alpha = nan"),
                ("far too large", b"accent = 5", b"[font]\nbase-size = " + b"9" * 400 + b"\n[controls]\n"
                                                 b"normal-fill-alpha = " + b"9" * 400)):
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                Path(folder, "colors.toml").write_bytes(colors)
                Path(folder, "shell.toml").write_bytes(shell)
                Path(folder, "theme.name").write_bytes(b"Caf\xe9")
                with mock.patch.dict(os.environ, {"OMAPOD_THEME_DIR": folder}), \
                        mock.patch.object(theme, "STATE_CURRENT", Path(folder)):
                    css, _values = theme.render_css(theme.read_theme())
                self.assertIn("{", css)


class Pages(Interface):
    def test_a_podcast_or_an_episode_that_is_gone(self):
        from omapod.ui.app import OmaPodApp

        pushed = []
        self.app.window = SimpleNamespace(push=pushed.append, rail=SimpleNamespace(select_feed=pushed.append))
        with mock.patch("omapod.ui.pages.feed.FeedPage", lambda *_args: "page"), \
                mock.patch("omapod.ui.pages.episode.EpisodePage", lambda *_args: "page"):
            OmaPodApp.show_feed(self.app, 999)
            OmaPodApp.show_episode(self.app, 999)
        self.assertEqual(pushed, [])

    def test_a_section_of_the_home_screen_this_version_does_not_know(self):
        from omapod.ui.pages.home import SECTIONS, HomePage

        known = list(SECTIONS)[:2]
        self.settings.set("home_sections", [known[0], "of-a-newer-version", known[1]])
        HomePage._configure(SimpleNamespace(ctx=self.app))
        self.assertEqual(sum(isinstance(w, Gtk.CheckButton) for w in widgets(self.dialogs[0].get_extra_child())), 2)

    def open(self, popover):
        button = Gtk.MenuButton(popover=popover)
        self.window.set_content(button)
        self.window.present()
        self.settle()
        popover.popup()
        self.addCleanup(popover.popdown)

    def test_the_sleep_timer_shows_what_the_settings_say(self):
        from omapod.ui.widgets.dock import SleepPopover

        self.app.player = SimpleNamespace(sleep=None)
        popover = SleepPopover(self.app)
        self.settings.update({"sleep_minutes": 42, "sleep_auto_enable": True, "sleep_auto_from": 21, "sleep_auto_to": 5})
        self.open(popover)
        texts = " ".join(w.get_text() for w in widgets(popover) if isinstance(w, Gtk.Label))
        self.assertEqual((popover.spin.get_value(), popover.auto.get_active()), (42, True))
        self.assertIn("Between 21:00 and 5:00", texts)

    def test_the_volume_when_it_is_off(self):
        from omapod.ui.widgets.dock import VolumePopover

        self.app.player = SimpleNamespace(volume=0)
        popover = VolumePopover(self.app)
        self.open(popover)
        self.assertEqual(popover.value.get_text(), "0%")


if __name__ == "__main__":
    unittest.main()
