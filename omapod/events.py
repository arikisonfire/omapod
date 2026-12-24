"""A tiny publish/subscribe bus.

Workers emit from any thread; when a GLib main loop drives the app, callbacks
always run on the main thread. Without a main loop (the headless refresh
command) callbacks run synchronously in the emitting thread.

Topics in use:
  feeds-changed       (feed_ids: set | None)
  episodes-changed    (episode_ids: set | None)
  queue-changed       ()
  downloads-changed   ()
  download-progress   (episode_id, received, total)
  refresh-state       (running: bool, done: int, total: int)
  player-state        (state: dict)
  sync-state          (running: bool, status: str)
  message             (text: str, kind: str)
"""

import threading
import traceback
from collections import defaultdict
from contextlib import contextmanager


class EventBus:
    def __init__(self):
        self._subscribers = defaultdict(list)
        self._lock = threading.Lock()
        self._deferred = threading.local()
        self._glib = None

    def attach_main_loop(self):
        from gi.repository import GLib

        self._glib = GLib

    def subscribe(self, topic, callback):
        with self._lock:
            self._subscribers[topic].append(callback)
        return (topic, callback)

    def unsubscribe(self, token):
        topic, callback = token
        with self._lock:
            if callback in self._subscribers.get(topic, []):
                self._subscribers[topic].remove(callback)

    @contextmanager
    def deferred(self):
        """What this thread emits in here goes out at the end. Meant to go around a transaction: whoever hears of a
        change reads the library, and would still find what was there before."""
        if getattr(self._deferred, "calls", None) is not None:
            yield  # inside of another one
            return
        self._deferred.calls = []
        try:
            yield
        finally:
            calls, self._deferred.calls = self._deferred.calls, None
            for function, args in calls:
                self.call(function, *args)

    def emit(self, topic, *args):
        self.call(self._dispatch, topic, args)

    def call(self, function, *args):
        """Runs function(*args) where callbacks run: on the main thread, or right here without a main loop. From another
        thread that is later, when what led to it may no longer be so."""
        if getattr(self._deferred, "calls", None) is not None:
            self._deferred.calls.append((function, args))
        elif self._glib is not None and threading.current_thread() is not threading.main_thread():
            self._glib.idle_add(self._run, function, args)
        else:
            self._run(function, args)

    def _dispatch(self, topic, args):
        with self._lock:
            callbacks = list(self._subscribers.get(topic, []))
        for callback in callbacks:
            self._run(callback, args)

    @staticmethod
    def _run(function, args):
        try:
            function(*args)
        except Exception:
            traceback.print_exc()
        return False  # once is enough for GLib


bus = EventBus()
