"""mpv as a subprocess, controlled with its JSON commands over a pair of connected sockets.

The pair has no name in the file system, so no other program gets at this mpv,
and mpv quits as soon as omaPOD's end of it is gone, however omaPOD ended.

A reader thread parses mpv's messages; property changes and events are
handed to `on_message` (from that thread; the controller hops to the main
loop itself). Requests that need an answer block briefly with a timeout.
"""

import itertools
import json
import os
import shutil
import socket
import subprocess
import threading

from .. import USER_AGENT
from ..util import load_json


# Far longer than anything mpv sends omaPOD. Its messages carry what a media file says about itself (tags,
# chapters), and a line without an end would otherwise grow until memory runs out.
MAX_MESSAGE = 64 * 1024 * 1024


class MpvError(Exception):
    pass


class Mpv:
    def __init__(self, on_message):
        self.on_message = on_message
        self.process = None
        self.sock = None
        self._send_lock = threading.Lock()
        self._pending = {}
        self._ids = itertools.count(1)
        self._observe_ids = itertools.count(1)
        self._reader = None
        self.alive = False

    @staticmethod
    def available():
        return shutil.which("mpv") is not None

    def start(self, volume=100):
        if self.alive:
            return
        ours, theirs = socket.socketpair()
        # --tls-verify: mpv does not check certificates by default, and a stream of a protected podcast carries
        # its password, which ffmpeg hands to whoever answers in the server's place. With it, ffmpeg checks the
        # certificate and the host name against the system's certificate authorities before anything is sent, on
        # redirects, retries and HLS segments too, like the rest of omaPOD.
        # --demuxer=lavf: what a media host sends is read as a media file by ffmpeg, never by mpv's own readers
        # for playlists, archives, cue sheets or edit lists. Left to itself, mpv takes an answer that is a
        # playlist for one, of any length, and goes on to play the addresses in it.
        args = [
            "mpv", "--idle=yes", "--no-config", "--no-terminal", f"--input-ipc-client=fd://{theirs.fileno()}",
            "--tls-verify=yes", "--demuxer=lavf",
            "--audio-display=no", "--vid=no", "--force-window=no", "--keep-open=no", "--ytdl=no",
            "--cache=yes", "--demuxer-max-bytes=64MiB", "--demuxer-readahead-secs=60",
            "--audio-client-name=omaPOD", f"--user-agent={USER_AGENT}", f"--volume={int(volume)}",
            "--volume-max=150", "--input-default-bindings=yes", "--hwdec=auto-safe", "--title=omaPOD",
            "--save-position-on-quit=no", "--resume-playback=no",
        ]
        ao = os.environ.get("OMAPOD_MPV_AO")
        if ao:
            args.append(f"--ao={ao}")
        try:
            self.process = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                            stderr=subprocess.DEVNULL, pass_fds=(theirs.fileno(),),
                                            start_new_session=True)
        except OSError:
            ours.close()
            raise
        finally:
            theirs.close()  # mpv has its own copy
        self.sock, self.alive = ours, True
        self._reader = threading.Thread(target=self._read_loop, args=(ours,), name="mpv-reader", daemon=True)
        self._reader.start()
        try:
            self._send({"command": ["get_property", "pid"]}, wait=True, timeout=10)  # answers once mpv is up
            if not self.alive:
                raise MpvError("mpv quit at once")
        except MpvError:
            self.kill()
            raise

    def _read_loop(self, sock):
        buffer = bytearray()
        while True:
            try:
                chunk = sock.recv(65536)
            except OSError:
                chunk = b""
            if not chunk:
                break
            buffer += chunk
            if b"\n" in chunk:  # only looked for in what is new, and a long line is copied once
                *lines, rest = buffer.split(b"\n")
                buffer = bytearray(rest)
                for line in lines:
                    self._take(line)
            if len(buffer) > MAX_MESSAGE:
                buffer.clear()  # dropped; the rest of that line does not parse when its end comes, and is skipped
        self.alive = False
        for slot in list(self._pending.values()):
            slot["event"].set()
        self._pending.clear()
        self._hand_on({"event": "omapod-mpv-exit"})

    def _take(self, line):
        """One line from mpv. Names and titles in it are what a media file says: not always valid text, nor short."""
        try:
            message = load_json(line.decode("utf-8", "replace"))
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        if "event" in message:
            self._hand_on(message)
            return
        slot = self._pending.pop(message.get("request_id"), None)
        if slot is not None:  # nobody waits for most answers
            slot["response"] = message
            slot["event"].set()

    def _hand_on(self, message):
        try:
            self.on_message(message)
        except Exception:  # the reader goes on
            import traceback

            traceback.print_exc()

    def _send(self, payload, wait=False, timeout=2.0):
        if not self.alive:
            raise MpvError("mpv is not running")
        request_id = next(self._ids)
        payload["request_id"] = request_id
        slot = None
        if wait:
            slot = {"event": threading.Event(), "response": None}
            self._pending[request_id] = slot
        data = (json.dumps(payload) + "\n").encode("utf-8")
        with self._send_lock:
            try:
                self.sock.sendall(data)
            except OSError as error:
                self._pending.pop(request_id, None)
                raise MpvError(str(error)) from None
        if not wait:
            return None
        if not slot["event"].wait(timeout):
            self._pending.pop(request_id, None)
            raise MpvError("mpv did not answer in time")
        response = slot["response"] or {}
        if response.get("error") not in (None, "success"):
            raise MpvError(response.get("error"))
        return response.get("data")

    def command(self, *args, wait=False):
        return self._send({"command": list(args)}, wait=wait)

    def command_named(self, name, wait=False, **kwargs):
        return self._send({"command": dict(name=name, **kwargs)}, wait=wait)

    def set(self, name, value):
        try:
            self._send({"command": ["set_property", name, value]})
        except MpvError:
            pass

    def get(self, name, default=None, timeout=1.0):
        try:
            return self._send({"command": ["get_property", name]}, wait=True, timeout=timeout)
        except MpvError:
            return default

    def observe(self, name):
        observe_id = next(self._observe_ids)
        self._send({"command": ["observe_property", observe_id, name]})
        return observe_id

    def loadfile(self, url, options=None):
        """Replace the current file. Options are per-file mpv options (start, http-header-fields...)."""
        self.command_named("loadfile", url=url, flags="replace", options=options or {})

    def quit(self):
        if self.alive:
            try:
                self.command("quit")
            except MpvError:
                pass
        if self.process is not None:
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.kill()
        self._cleanup()

    def kill(self):
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        self._cleanup()

    def _cleanup(self):
        self.alive = False
        if self.sock is not None:
            self.sock.close()
            self.sock = None
