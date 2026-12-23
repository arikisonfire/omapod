"""Episode downloads: a small worker pool with resume, progress and cancel.

A download is written to <download folder>/<podcast>/.<episode id>.part and gets its name when it is complete. What
arrived of one that was interrupted stays there, and the library remembers which file on which server it is the start
of (Partial), so that it goes on only with the rest of that same file.
The download folder can be one the user chose, and one that other accounts write too (a shared media folder), so
nothing in it is opened, truncated, renamed or deleted by its name: the podcast's folder is opened once, without
following a symbolic link, and the file is created in it, written through its open descriptor and renamed
relative to the folder (see "Folders other people may be able to write" in config.py)."""

import contextlib
import errno
import fcntl
import json
import os
import re
import shutil
import threading
import time
import urllib.error
from collections import deque
from dataclasses import asdict, dataclass
from http.client import HTTPException
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ..config import is_same_file, name_taken, open_partial, open_podcast_folder, partial_name
from ..events import bus
from ..i18n import _
from ..util import safe_filename
from . import http

MIME_EXT = {
    "audio/mpeg": ".mp3", "audio/mp3": ".mp3", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".aac",
    "audio/ogg": ".ogg", "audio/opus": ".opus", "audio/flac": ".flac", "audio/wav": ".wav", "audio/x-wav": ".wav",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm", "video/x-matroska": ".mkv",
    "video/x-m4v": ".m4v",
}
KNOWN_EXT = set(MIME_EXT.values()) | {".m4b", ".oga", ".mka", ".m4v"}
# A download that the server does not announce a size for stops here: an endless stream would fill the disk.
# Generous, as feeds often state a wrong size (0 or 1 are common).
UNKNOWN_SIZE_LIMIT = 2 * 1024 * 1024 * 1024
FREE_SPACE_RESERVE = 50 * 1024 * 1024  # what a download leaves free on the disk
SPACE_CHECK_EVERY = 32 * 1024 * 1024
# A download that gets less than this in a minute is given up: a server that sends a few bytes now and then would
# otherwise keep one of the few download workers for days. What arrived stays, and the download can go on later.
SLOW_SECONDS = 60
SLOW_BYTES = 64 * 1024
SMALL_TEXT = 100 * 1024  # a text shorter than this is a message of the server, not an episode (as in AntennaPod)


@dataclass
class Job:
    episode_id: int
    manual: bool
    title: str = ""
    received: int = 0
    total: int = 0
    state: str = "queued"
    cancelled: bool = False
    discard: bool = False  # cancelled by the user: what arrived is not kept
    again: "Job | None" = None  # asked for again before the worker noticed that it was cancelled
    last_emit: float = 0.0


@dataclass
class Partial:
    """Which file the start in a .part file belongs to: its address and what the server said about it. Many hosts put
    other advertisements into an episode for every request, and the ids of episodes are given anew when a podcast goes:
    the start of one file with the end of another would be a broken episode."""
    url: str = ""
    etag: str = ""
    modified: str = ""
    total: int = 0

    @classmethod
    def of(cls, url, response, total):
        etag, modified = (response.headers.get(name) or "" for name in ("ETag", "Last-Modified"))
        # They go back to the server in a header. A weak ETag names no exact file.
        return cls(url, etag if http.sendable(etag) and not etag.startswith("W/") else "",
                   modified if http.sendable(modified) else "", total)

    @classmethod
    def load(cls, text):
        try:
            values = json.loads(text or "")
            return cls(str(values["url"]), str(values["etag"]), str(values["modified"]), int(values["total"]))
        except (ValueError, TypeError, KeyError):
            return cls()

    def dump(self):
        return json.dumps(asdict(self))

    def continues(self, other):
        """Whether `other`, what the server says now, is the same file, going by what it said both times."""
        if self.url != other.url or (self.total and other.total and self.total != other.total):
            return False
        if self.etag and other.etag:
            return self.etag == other.etag
        if self.modified and other.modified:
            return self.modified == other.modified
        return bool(self.total and other.total)


def _content_range(response):
    """(first byte, size of the whole file or 0) from a 206 answer; (None, 0) when it does not say."""
    match = re.match(r"(?i)^\s*bytes\s+(\d{1,18})-\d{1,18}/(\d{1,18}|\*)\s*$", response.headers.get("Content-Range") or "")
    if match is None:
        return None, 0
    return int(match.group(1)), 0 if match.group(2) == "*" else int(match.group(2))


def _content_length(response):
    """The Content-Length, 0 when there is none or it is no number."""
    value = (response.headers.get("Content-Length") or "").strip()
    return int(value) if value.isascii() and value.isdigit() and len(value) <= 18 else 0


class DownloadManager:
    def __init__(self, library, settings):
        self.library = library
        self.settings = settings
        self._lock = threading.Condition()
        self._pending = deque()
        self._jobs = {}
        self._workers = []
        self._stopping = False
        self._held = False

    def start(self):
        count = max(1, min(8, int(self.settings.get("parallel_downloads") or 4)))
        for index in range(count):
            worker = threading.Thread(target=self._run, name=f"download-{index}", daemon=True)
            worker.start()
            self._workers.append(worker)

    def stop(self):
        """Ends all downloads. What arrived stays, and they go on where they were the next time."""
        with self._lock:
            self._stopping = True
            for job in self._jobs.values():
                job.cancelled = True
            self._lock.notify_all()

    # -- public API ------------------------------------------------------

    def enqueue(self, episode, manual=True):
        with self._lock:
            job = Job(episode.id, manual, title=episode.title, total=episode.media_size or 0)
            running = self._jobs.get(episode.id)
            if running is not None:
                if not running.cancelled or running.again is not None:
                    return False
                # Cancelled a moment ago; its worker may wait for the network up to half a minute until it notices.
                running.again = job
            else:
                self._jobs[episode.id] = job
                self._pending.append(job)
                self._lock.notify()
        bus.emit("downloads-changed")
        bus.emit("episodes-changed", {episode.id})
        return True

    def cancel(self, episode_id):
        with self._lock:
            job = self._jobs.get(episode_id)
            if job is None:
                return False
            job.cancelled = job.discard = True
            job.again = None
            if job in self._pending:
                self._pending.remove(job)
                del self._jobs[episode_id]
        bus.emit("downloads-changed")
        bus.emit("episodes-changed", {episode_id})
        return True

    @contextlib.contextmanager
    def held(self):
        """No download starts in the meantime. Yields False, and holds nothing, while one is running."""
        with self._lock:
            free = not self._held and len(self._pending) == len(self._jobs)
            if free:
                self._held = True
        try:
            yield free
        finally:
            if free:
                with self._lock:
                    self._held = False
                    self._lock.notify_all()

    def is_active(self, episode_id):
        with self._lock:
            return episode_id in self._jobs

    def active_ids(self):
        with self._lock:
            return set(self._jobs)

    def progress(self, episode_id):
        with self._lock:
            job = self._jobs.get(episode_id)
            if job is None:
                return None
            return job.received, job.total, job.state

    def jobs(self):
        with self._lock:
            return [(j.episode_id, j.title, j.received, j.total, j.state) for j in self._jobs.values()]

    # -- worker ------------------------------------------------------------

    def _run(self):
        while True:
            with self._lock:
                while (not self._pending or self._held) and not self._stopping:
                    self._lock.wait()
                if self._stopping:
                    return
                job = self._pending.popleft()
                job.state = "running"
            try:
                self._download(job)
            except Exception as error:  # keep the worker alive
                import traceback

                traceback.print_exc()
                self.library.download_failed(job.episode_id, _("Unknown error"), repr(error), job.manual)
            finally:
                with self._lock:
                    self._jobs.pop(job.episode_id, None)
                    if job.again is not None and not self._stopping:
                        self._jobs[job.episode_id] = job.again
                        self._pending.append(job.again)
                        self._lock.notify()
                bus.emit("downloads-changed")
                bus.emit("episodes-changed", {job.episode_id})

    def _target_name(self, folder_fd, episode, mime):
        """A free name in the podcast's (open) folder for the finished download."""
        url_name = unquote(os.path.basename(urlsplit(episode.media_url).path))
        ext = os.path.splitext(url_name)[1].lower()
        if ext not in KNOWN_EXT:
            ext = MIME_EXT.get((mime or episode.media_type or "").split(";")[0].strip().lower(), ".mp3")
        base = safe_filename(episode.title or os.path.splitext(url_name)[0] or f"episode-{episode.id}", 100)
        name = f"{base}{ext}"
        counter = 2
        while name_taken(folder_fd, name):
            name = f"{base} ({counter}){ext}"
            counter += 1
        return name

    def _download(self, job):
        episode = self.library.db.get_episode(job.episode_id, full=False)
        if episode is None or job.cancelled:
            return
        feed = self.library.db.get_feed(episode.feed_id)
        if feed is None:
            return
        folder = self.library.feed_folder(feed)
        part = partial_name(episode.id)
        try:
            folder_fd = open_podcast_folder(folder.name, create=True, root=folder.parent)
        except OSError as error:
            reason, detail = http.describe_error(error)
            if error.errno in (errno.ENOTDIR, errno.ELOOP):
                reason = _("“{folder}” in the download folder is a link or a file, not a folder, so omaPOD does "
                           "not download into it.").format(folder=folder.name)
            self.library.download_failed(episode.id, reason, detail, job.manual)
            return
        try:
            try:
                handle = open_partial(folder_fd, part)
            except OSError as error:
                self.library.download_failed(episode.id, *http.describe_error(error), job.manual)
                return
            with handle:
                # Locked while it is written: the background refresh and the app must never write one file at
                # once.
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return  # the other process is downloading it right now
                try:
                    self._fetch(job, episode, feed, folder, folder_fd, part, handle)
                finally:
                    # Nothing arrived: no empty file stays behind (if the name is still this file's).
                    with contextlib.suppress(OSError):
                        if not os.fstat(handle.fileno()).st_size and is_same_file(folder_fd, part, handle):
                            os.unlink(part, dir_fd=folder_fd)
        finally:
            os.close(folder_fd)

    def _fetch(self, job, episode, feed, folder, folder_fd, part, handle):
        """Downloads into `handle`, the open .part file named `part` in the open folder `folder_fd` (`folder` is
        its path, for the library). Everything goes through these two descriptors."""
        if self._attempt(job, episode, feed, folder, folder_fd, part, handle):
            handle.truncate(0)  # stays open and locked: the same file starts again
            self._attempt(job, episode, feed, folder, folder_fd, part, handle)

    def _attempt(self, job, episode, feed, folder, folder_fd, part, handle):
        """One request for an episode. True when what is there cannot be continued and has to go before the next one
        (at most once: nothing is there then)."""

        def discard():
            self.library.db.forget_here("part", episode.id)
            with contextlib.suppress(OSError):
                if is_same_file(folder_fd, part, handle):
                    os.unlink(part, dir_fd=folder_fd)

        def fail(reason, detail):
            self.library.download_failed(episode.id, reason, detail, job.manual)
            return False

        lost = _("The server connection was lost before completing the download")
        not_media = _("File type error"), _("The server sent a web page instead of the episode.")
        known = Partial.load(self.library.db.get_here("part", episode.id))
        if known.url != episode.media_url:
            handle.truncate(0)  # the start of some other file, or of one that nothing is known about
        offset = os.fstat(handle.fileno()).st_size
        headers = {"Accept": "*/*"}
        if offset:
            headers["Range"] = f"bytes={offset}-"
            if known.etag or known.modified:
                headers["If-Range"] = known.etag or known.modified  # the rest if it is still that file, else all of it
        # The podcast's password goes only to its own server, also at the end of a redirect (statistics prefixes).
        # Media hosts elsewhere (CDNs, statistics services) never get it, not even when they ask for it.
        auth = feed.login
        try:
            response, _chain = http.open_url(episode.media_url, headers=headers, auth=auth, auth_url=feed.url,
                                             timeout=30)
        except urllib.error.HTTPError as error:
            error.close()
            if error.code == 416 and offset:
                return True
            reason, detail = http.describe_error(error, episode.media_url)
            if error.code == 401:
                reason = http.withheld(feed.url, error.geturl()) or reason
            return fail(reason, detail)
        except Exception as error:
            return fail(*http.describe_error(error, episode.media_url))
        failed = None
        with response:
            length = _content_length(response)
            begins, whole = _content_range(response) if response.status == 206 else (0, 0)
            if response.status == 206:
                now = Partial.of(episode.media_url, response, whole)
                if begins != offset or (offset and not known.continues(now)):
                    return bool(offset) or fail(_("HTTP data error"), f"a part nobody asked for, from byte {begins}")
            else:
                offset = 0
            complete = whole or (offset + length if length else 0)  # 0: the server does not say
            mime = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if mime.startswith("text/html") or (mime.startswith("text/") and 0 < complete < SMALL_TEXT):
                return fail(*not_media)
            free = shutil.disk_usage(folder_fd).free
            if length and free < length + FREE_SPACE_RESERVE:
                return fail(_("There is not enough space left on your device."),
                            f"{length} bytes needed, {free} free")
            # With a Content-Length, http.client reads no further than that; without one, the limit applies.
            limit = offset + length if length else max(2 * (episode.media_size or 0), UNKNOWN_SIZE_LIMIT)
            job.total = complete or episode.media_size or 0
            job.received = offset
            checked = offset
            handle.truncate(offset)  # what is there continues (offset is its size), or it starts again at 0
            handle.seek(offset)
            if not offset:
                self.library.db.set_here("part", episode.id,
                                         Partial.of(episode.media_url, response, complete).dump())
            slow_since, slow_from = time.monotonic(), offset
            while True:
                if job.cancelled:
                    break
                try:
                    # read1: what has arrived, not a full buffer. A slow server is noticed, and cancelling works,
                    # within one wait for the network.
                    chunk = response.read1(256 * 1024)
                except (OSError, HTTPException) as error:
                    handle.flush()
                    return fail(lost, http.describe_error(error, episode.media_url)[1])
                if not chunk:
                    break
                if job.received + len(chunk) > limit:
                    failed = (_("The server sent far more data than expected."),
                              f"more than {limit} bytes without a Content-Length")
                    break
                try:
                    handle.write(chunk)
                    handle.flush()
                except OSError as error:
                    failed = http.describe_error(error)
                    if error.errno in (errno.ENOSPC, errno.EDQUOT):
                        failed = _("There is not enough space left on your device."), str(error)
                    break
                job.received += len(chunk)
                if time.monotonic() - slow_since >= SLOW_SECONDS:
                    if job.received - slow_from < SLOW_BYTES:
                        return fail(lost, f"less than {SLOW_BYTES} bytes in {SLOW_SECONDS} s")
                    slow_since, slow_from = time.monotonic(), job.received
                if job.received - checked >= SPACE_CHECK_EVERY:
                    checked = job.received
                    free = shutil.disk_usage(folder_fd).free
                    if free < FREE_SPACE_RESERVE:
                        failed = (_("There is not enough space left on your device."),
                                  f"{free} bytes free after {job.received} bytes")
                        break
                now = time.monotonic()
                if now - job.last_emit > 0.25:
                    job.last_emit = now
                    bus.emit("download-progress", episode.id, job.received, job.total)
        if job.cancelled or failed:
            if failed or job.discard:
                discard()
            return fail(*failed) if failed else False
        if job.received < complete:
            return fail(lost, f"{job.received} of {complete} bytes")
        if not job.received or (mime.startswith("text/") and job.received < SMALL_TEXT):
            discard()
            return fail(*not_media) if job.received else fail(
                _("The server sent an empty file instead of the episode."), "0 bytes")
        name = self._target_name(folder_fd, episode, mime)
        try:
            os.replace(part, name, src_dir_fd=folder_fd, dst_dir_fd=folder_fd)
        except OSError as error:
            discard()
            return fail(*http.describe_error(error))
        self.library.db.forget_here("part", episode.id)
        self.library.download_finished(episode.id, folder / name, job.received, job.manual)
        return False


def files_size(paths):
    total = 0
    for path in paths:
        try:
            total += Path(path).stat().st_size
        except OSError:
            pass
    return total
