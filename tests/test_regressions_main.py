"""Bugs in how omaPOD starts and in its command line found in the review before 0.1.6, a test for each."""

import contextlib
import io
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import unittest
from unittest import mock

from tests.test_library import make_env


class Starting(unittest.TestCase):
    def setUp(self):
        self.tmp, self.settings, self.db, _library = make_env()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.addCleanup(self.db.close)
        self.addCleanup(mock.patch.stopall)

    def waiting_import(self):
        """A database that waits to replace the library, and what says which of the two is in use."""
        from omapod import config

        pending = str(config.paths.db) + ".import"
        with contextlib.closing(sqlite3.connect(pending)) as conn:
            conn.execute("CREATE TABLE imported(x)")
            conn.commit()

        def imported():
            with contextlib.closing(sqlite3.connect(config.paths.db)) as conn:
                return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'imported'").fetchall())

        return pending, imported

    def test_an_import_waits_until_no_other_omapod_has_the_library_open(self):
        """The library was replaced under the omaPOD that was still quitting, or under the hourly refresh. What that one
        wrote after it was lost, and at its end it could delete the newest part of the new library."""
        from omapod import __main__ as main
        from omapod.config import instance_lock

        pending, imported = self.waiting_import()
        holder = instance_lock("app")
        waited = mock.patch.object(main.time, "sleep").start()
        main._apply_pending_import()
        self.assertFalse(imported())
        self.assertTrue(os.path.exists(pending))
        self.assertGreater(waited.call_count, 10)
        # The other one ends while this one waits.
        self.db.close()
        waited.side_effect = lambda _seconds: holder.close()
        main._apply_pending_import()
        self.assertTrue(imported())
        self.assertFalse(os.path.exists(pending))
        self.assertIsNotNone(instance_lock("app"))  # given back

    def test_an_import_is_left_to_an_omapod_that_runs(self):
        from omapod import __main__ as main
        from omapod.config import instance_lock
        from omapod.player import ipc

        pending, imported = self.waiting_import()
        lock = instance_lock("app")
        self.addCleanup(lock.close)
        sent = []
        mock.patch.object(ipc, "send_command", lambda _socket, command, **_more: (sent.append(command), ({"ok": True}, {}))[1]
                          ).start()
        waited = mock.patch.object(main.time, "sleep").start()
        self.assertEqual(main.main(["--refresh"]), 0)
        self.assertEqual(sent, ["refresh"])  # and the hourly refresh does not even ask for more
        main._apply_pending_import()
        self.assertEqual((waited.call_count, imported(), os.path.exists(pending)), (0, False, True))

    def test_only_a_background_refresh_is_asked_to_stop(self):
        """The number in the lock file can belong to any other program by now, which was ended."""
        from omapod import config

        lock = config.instance_lock("refresh")
        self.addCleanup(lock.close)
        other = subprocess.Popen(["sleep", "60"])
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        lock.truncate(0)
        lock.write(f"refresh {other.pid}\n")
        lock.flush()
        self.assertIsNone(config.instance_lock("app", stop_refresh=True))
        with self.assertRaises(subprocess.TimeoutExpired):
            other.wait(0.5)

    def test_no_signal_by_number(self):
        """Between the look at who has the number and the signal, the refresh can end and another program get the number."""
        from omapod import config

        holder = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "omapod", "--refresh"])
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        lock = config.instance_lock("refresh")
        self.addCleanup(lock.close)
        lock.truncate(0)
        lock.write(f"refresh {holder.pid}\n")
        lock.flush()
        with mock.patch.object(os, "kill", side_effect=AssertionError("a signal by number")):
            self.assertIsNone(config.instance_lock("app", stop_refresh=True))
        self.assertEqual(holder.wait(10), -signal.SIGTERM)

    def test_titles_in_the_terminal(self):
        """JSON leaves the control characters after U+007F as they are; to a terminal, U+009B is the start of an order."""
        from omapod import __main__ as main
        from omapod.player import ipc

        state = {"episode": {"title": "a\x9b31mb\x7f\x1b[0m\ud800 ü"}}
        mock.patch.object(ipc, "send_command", lambda *_args, **_more: ({"ok": False, "error": "no\x9b\x1b"}, state)).start()
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            main.main(["ctl", "state"])
        self.assertNotRegex(out.getvalue() + err.getvalue(), r"[\x00-\x09\x0b-\x1f\x7f-\x9f\ud800-\udfff]")
        self.assertEqual(main.json.loads(out.getvalue()), state)  # still the same


if __name__ == "__main__":
    unittest.main()
