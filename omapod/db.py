"""SQLite storage.

One connection per thread (WAL mode), explicit transactions through
Database.tx(). All SQL lives here; the rules (what marking an episode as
played implies, auto-download, cleanup) live in core/library.py.
"""

import glob
import json
import os
import random
import re
import shutil
import sqlite3
import tempfile
import threading
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from .models import FEED_PREVIEW, FEED_SUBSCRIBED, LOCAL_PREFIX, NEW, PLAYED, UNPLAYED, Episode, Feed
from .util import now_s, plain_address, scrub_logins, split_login, whole_text

SCHEMA_VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS feeds (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL DEFAULT '',
    custom_title TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    image_url TEXT NOT NULL DEFAULT '',
    language TEXT NOT NULL DEFAULT '',
    feed_type TEXT NOT NULL DEFAULT '',
    podcast_guid TEXT NOT NULL DEFAULT '',
    funding TEXT NOT NULL DEFAULT '[]',
    next_page_url TEXT NOT NULL DEFAULT '',
    etag TEXT NOT NULL DEFAULT '',
    last_modified TEXT NOT NULL DEFAULT '',
    last_refresh INTEGER NOT NULL DEFAULT 0,
    last_refresh_attempt INTEGER NOT NULL DEFAULT 0,
    refresh_error TEXT NOT NULL DEFAULT '',
    state INTEGER NOT NULL DEFAULT 1,
    added INTEGER NOT NULL DEFAULT 0,
    keep_updated INTEGER NOT NULL DEFAULT 1,
    auto_download INTEGER NOT NULL DEFAULT -1,
    auto_delete INTEGER NOT NULL DEFAULT -1,
    new_episodes_action INTEGER NOT NULL DEFAULT -1,
    speed REAL NOT NULL DEFAULT -1,
    skip_silence INTEGER NOT NULL DEFAULT -1,
    skip_intro INTEGER NOT NULL DEFAULT 0,
    skip_ending INTEGER NOT NULL DEFAULT 0,
    volume_adaptation INTEGER NOT NULL DEFAULT 0,
    notify INTEGER NOT NULL DEFAULT 0,
    include_terms TEXT NOT NULL DEFAULT '',
    exclude_terms TEXT NOT NULL DEFAULT '',
    min_duration INTEGER NOT NULL DEFAULT -1,
    username TEXT NOT NULL DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    sort_order TEXT NOT NULL DEFAULT '',
    episode_filter TEXT NOT NULL DEFAULT '[]',
    tags TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS episodes (
    id INTEGER PRIMARY KEY,
    feed_id INTEGER NOT NULL REFERENCES feeds(id) ON DELETE CASCADE,
    guid TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    link TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    pub_date INTEGER NOT NULL DEFAULT 0,
    image_url TEXT NOT NULL DEFAULT '',
    media_url TEXT NOT NULL DEFAULT '',
    media_type TEXT NOT NULL DEFAULT '',
    media_size INTEGER NOT NULL DEFAULT 0,
    duration INTEGER NOT NULL DEFAULT 0,
    position INTEGER NOT NULL DEFAULT 0,
    played_duration INTEGER NOT NULL DEFAULT 0,
    last_played INTEGER NOT NULL DEFAULT 0,
    -- The history's time, like AntennaPod's 'last played time (history)': when the episode was last heard here or
    -- on another device, finished or marked as played. 0: not in the history.
    completed_at INTEGER NOT NULL DEFAULT 0,
    state INTEGER NOT NULL DEFAULT 0,
    favorite INTEGER NOT NULL DEFAULT 0,
    file_path TEXT NOT NULL DEFAULT '',
    downloaded_at INTEGER NOT NULL DEFAULT 0,
    download_failures INTEGER NOT NULL DEFAULT 0,
    auto_download INTEGER NOT NULL DEFAULT 1,
    season INTEGER NOT NULL DEFAULT 0,
    episode_number INTEGER NOT NULL DEFAULT 0,
    episode_type TEXT NOT NULL DEFAULT '',
    chapters_url TEXT NOT NULL DEFAULT '',
    chapters_type TEXT NOT NULL DEFAULT '',
    transcript_url TEXT NOT NULL DEFAULT '',
    transcript_type TEXT NOT NULL DEFAULT '',
    psc_chapters TEXT NOT NULL DEFAULT '[]',
    social_url TEXT NOT NULL DEFAULT '',
    has_chapters INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS episodes_feed ON episodes(feed_id, pub_date);
CREATE INDEX IF NOT EXISTS episodes_state ON episodes(state);
CREATE INDEX IF NOT EXISTS episodes_last_played ON episodes(last_played);
CREATE INDEX IF NOT EXISTS episodes_downloaded ON episodes(downloaded_at);
CREATE INDEX IF NOT EXISTS episodes_media_url ON episodes(media_url);
CREATE INDEX IF NOT EXISTS episodes_guid ON episodes(guid);
CREATE INDEX IF NOT EXISTS episodes_favorite ON episodes(favorite);
CREATE INDEX IF NOT EXISTS episodes_pub ON episodes(pub_date);
CREATE INDEX IF NOT EXISTS episodes_completed ON episodes(completed_at);
-- Holds what the numbers per podcast count, so that they stay in the index: the rows of the table are long with
-- their show notes, and every page shows such numbers.
CREATE INDEX IF NOT EXISTS episodes_counts ON episodes(feed_id, state, downloaded_at, pub_date, position, duration,
    media_size, played_duration, completed_at, media_url, file_path);

CREATE TABLE IF NOT EXISTS queue (
    episode_id INTEGER PRIMARY KEY REFERENCES episodes(id) ON DELETE CASCADE,
    pos REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS queue_pos ON queue(pos);

CREATE TABLE IF NOT EXISTS chapters (
    episode_id INTEGER NOT NULL REFERENCES episodes(id) ON DELETE CASCADE,
    start_ms INTEGER NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    image_url TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS chapters_episode ON chapters(episode_id, start_ms);

CREATE TABLE IF NOT EXISTS download_log (
    id INTEGER PRIMARY KEY,
    ts INTEGER NOT NULL,
    kind TEXT NOT NULL,
    ref_id INTEGER NOT NULL DEFAULT 0,
    title TEXT NOT NULL DEFAULT '',
    url TEXT NOT NULL DEFAULT '',
    success INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS download_log_ts ON download_log(ts);

CREATE TABLE IF NOT EXISTS listen_log (
    day TEXT NOT NULL,
    episode_id INTEGER NOT NULL,
    feed_id INTEGER NOT NULL,
    ms INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, episode_id)
);
CREATE INDEX IF NOT EXISTS listen_log_feed ON listen_log(feed_id);

CREATE TABLE IF NOT EXISTS sync_queue (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created INTEGER NOT NULL
);

-- The newest episode action time (epoch seconds) handled per episode ('url:…', 'guid:…', 'download:…'), applied
-- from the server or uploaded from here. Sync asks for actions again a while back; these are not applied twice.
CREATE TABLE IF NOT EXISTS sync_seen (
    key TEXT PRIMARY KEY,
    ts INTEGER NOT NULL
);

-- What other devices downloaded: their newest download or delete action per episode (media address as the server
-- knows it), for the Downloads page.
CREATE TABLE IF NOT EXISTS remote_downloads (
    episode TEXT PRIMARY KEY,
    guid TEXT NOT NULL DEFAULT '',
    downloaded INTEGER NOT NULL,
    ts INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

EPISODE_LIST_COLUMNS = (
    "e.id, e.feed_id, e.guid, e.title, e.link, e.pub_date, e.image_url, e.media_url, e.media_type, "
    "e.media_size, e.duration, e.position, e.played_duration, e.last_played, e.completed_at, e.state, "
    "e.favorite, e.file_path, e.downloaded_at, e.download_failures, e.auto_download, e.season, "
    "e.episode_number, e.episode_type, e.chapters_url, e.chapters_type, e.transcript_url, "
    "e.transcript_type, e.social_url, e.has_chapters"
)
EPISODE_JOIN = (
    "COALESCE(NULLIF(f.custom_title, ''), f.title, f.url) AS feed_title, f.image_url AS feed_image, "
    "f.author AS feed_author, f.url AS feed_url, f.state AS feed_state, q.pos AS queue_pos "
    "FROM episodes e JOIN feeds f ON f.id = e.feed_id LEFT JOIN queue q ON q.episode_id = e.id"
)
SELECT_EPISODES = f"SELECT {EPISODE_LIST_COLUMNS}, {EPISODE_JOIN}"
SELECT_EPISODES_FULL = f"SELECT {EPISODE_LIST_COLUMNS}, e.description, e.psc_chapters, {EPISODE_JOIN}"

# Filter tokens (AntennaPod's FeedItemFilter) -> SQL condition.
FILTERS = {
    "new": "e.state = -1",
    "not_new": "e.state != -1",
    "unplayed": "e.state != 1",
    "played": "e.state = 1",
    "paused": "e.position > 0 AND e.state != 1",
    "not_paused": "e.position = 0",
    "downloaded": "e.downloaded_at > 0",
    "not_downloaded": "e.downloaded_at = 0",
    "queued": "q.episode_id IS NOT NULL",
    "not_queued": "q.episode_id IS NULL",
    "favorite": "e.favorite = 1",
    "not_favorite": "e.favorite = 0",
    "has_media": "e.media_url != ''",
    "no_media": "e.media_url = '' AND e.file_path = ''",
    "subscribed": "f.state = 1",
}

# Sort keys (AntennaPod's SortOrder) -> SQL ORDER BY. Random/smart shuffle are done in Python.
SORTS = {
    "date_desc": "e.pub_date DESC, e.id DESC",
    "date_asc": "e.pub_date ASC, e.id ASC",
    "title_asc": "e.title COLLATE NOCASE ASC",
    "title_desc": "e.title COLLATE NOCASE DESC",
    "duration_asc": "e.duration ASC",
    "duration_desc": "e.duration DESC",
    "size_asc": "e.media_size ASC",
    "size_desc": "e.media_size DESC",
    "feed_asc": "feed_title COLLATE NOCASE ASC, e.pub_date DESC",
    "feed_desc": "feed_title COLLATE NOCASE DESC, e.pub_date DESC",
    "filename_asc": "e.file_path COLLATE NOCASE ASC, e.media_url ASC",
    "filename_desc": "e.file_path COLLATE NOCASE DESC, e.media_url DESC",
    "played_desc": "e.last_played DESC",
    "downloaded_desc": "e.downloaded_at DESC",
    "completed_desc": "e.completed_at DESC, e.pub_date DESC",
    "queue": "q.pos ASC",
}

FEED_COLUMNS = [
    "url", "title", "custom_title", "author", "description", "link", "image_url", "language",
    "feed_type", "podcast_guid", "funding", "next_page_url", "etag", "last_modified", "last_refresh",
    "last_refresh_attempt", "refresh_error", "state", "added", "keep_updated", "auto_download",
    "auto_delete", "new_episodes_action", "speed", "skip_silence", "skip_intro", "skip_ending",
    "volume_adaptation", "notify", "include_terms", "exclude_terms", "min_duration", "username",
    "password", "sort_order", "episode_filter", "tags",
]

EPISODE_COLUMNS = [
    "feed_id", "guid", "title", "link", "description", "pub_date", "image_url", "media_url",
    "media_type", "media_size", "duration", "position", "played_duration", "last_played",
    "completed_at", "state", "favorite", "file_path", "downloaded_at", "download_failures",
    "auto_download", "season", "episode_number", "episode_type", "chapters_url", "chapters_type",
    "transcript_url", "transcript_type", "psc_chapters", "social_url", "has_chapters",
]


# Columns that hold an address. None of them is ever stored with a login in it (util.split_login): addresses go
# to the sync server, into exports, the download log and to the bar widget, and a login must not go along.
FEED_ADDRESSES = ("link", "image_url", "next_page_url")
EPISODE_ADDRESSES = ("link", "image_url", "media_url", "chapters_url", "transcript_url", "social_url")


MAX_LOG_TEXT = 4000  # what a server answered, in the download log


def _encode(value):
    if isinstance(value, (list, dict)):
        value = json.dumps(value, ensure_ascii=False)
    if isinstance(value, str):
        return whole_text(value)
    if isinstance(value, bool):
        return int(value)
    return value


def _feed_values(values):
    """A podcast's values as they are stored. A login in its address (https://user:password@host/feed) becomes
    the podcast's login, unless one is given along, and the address is stored without it; its other addresses
    lose theirs. Every way a podcast gets into the library ends here: typed, from an OPML file, a link, a feed
    that moved, a sync server."""
    values = dict(values)
    url = values.get("url")
    if isinstance(url, str) and not url.startswith(LOCAL_PREFIX):
        values["url"], user, password = split_login(url)
        if (user or password) and not values.get("username") and not values.get("password"):
            values["username"], values["password"] = user, password
    for name in FEED_ADDRESSES:
        if isinstance(values.get(name), str):
            values[name] = plain_address(values[name])
    return values


def _episode_values(values):
    """An episode's values as they are stored: its addresses without a login (see _feed_values)."""
    if not any(isinstance(values.get(name), str) and "@" in values[name] for name in EPISODE_ADDRESSES):
        return values
    return {name: plain_address(value) if name in EPISODE_ADDRESSES and isinstance(value, str) else value
            for name, value in values.items()}


def _containing(text, columns):
    """An SQL condition and its parameters: one of the columns contains the text, whatever its case. LIKE ignores case
    only for A to Z, so a text with other letters is looked for in the ways it can be written ("ärzte", "Ärzte",
    "ÄRZTE"). % and _ stand for themselves."""
    text = whole_text(text)
    ways = [text] if text.isascii() else list(dict.fromkeys(
        (text, text.lower(), text.upper(), text.title(), text[:1].upper() + text[1:].lower())))
    patterns = ["%" + re.sub(r"([\\%_])", r"\\\1", way) + "%" for way in ways]
    condition = " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for column in columns for _way in ways)
    return f"({condition})", patterns * len(columns)


def smart_shuffle(episodes, newest_first=False):
    """AntennaPod's smart shuffle: interleave podcasts, keep each podcast in date order."""
    by_feed = {}
    for episode in episodes:
        by_feed.setdefault(episode.feed_id, []).append(episode)
    for items in by_feed.values():
        items.sort(key=lambda e: e.pub_date, reverse=newest_first)
    order = sorted(by_feed.values(), key=lambda items: items[0].pub_date, reverse=newest_first)
    result = []
    while order:
        next_round = []
        for items in order:
            result.append(items.pop(0))
            if items:
                next_round.append(items)
        order = next_round
    return result


def make_private(path):
    """Owner only (0600) for a database and its journal files: they hold the listening history and the passwords
    of protected podcasts. SQLite gives new journal files the database file's permissions."""
    path = str(path)
    for name in (path, path + "-wal", path + "-shm"):
        try:
            os.chmod(name, 0o600)
        except FileNotFoundError:
            pass


def discard_stale(folder, prefix):
    """Removes omaPOD's working copies (.snapshot-*, .import-*) that a killed run left in its data folder."""
    for stale in glob.glob(os.path.join(glob.escape(str(folder)), prefix + "*")):
        with suppress(OSError):
            os.unlink(stale)


def write_snapshot(conn, handle, folder):
    """Writes a consistent copy of the database behind `conn` (with what is still in its write-ahead log) into
    the open file `handle`: an export or a backup.

    SQLite writes only to a file it opens by name, and the folder an export goes to may be one that another
    account can write, where a symbolic link could wait under that name. So SQLite makes the copy in `folder`,
    which has to be omaPOD's own data folder (0700: nobody else can enter it, the library itself lives there),
    and the bytes go from there into the file that is already open (config.private_file)."""
    discard_stale(folder, ".snapshot-")
    fd, staging = tempfile.mkstemp(dir=folder, prefix=".snapshot-", suffix=".db")
    try:
        with os.fdopen(fd, "rb") as source:  # kept open: the copy is read back through this descriptor
            copy = sqlite3.connect(staging)
            try:
                conn.backup(copy)
            finally:
                copy.close()
            # The copy took over the library's write-ahead mode. As a plain single file it can be read wherever it
            # ends up (a read-only medium, say) without -wal and -shm files next to it. A new connection, which
            # reads the mode from the file; if that fails, the copy is complete all the same.
            with suppress(sqlite3.Error):
                plain = sqlite3.connect(staging)
                try:
                    plain.execute("PRAGMA journal_mode=DELETE")
                finally:
                    plain.close()
            shutil.copyfileobj(source, handle, 1024 * 1024)
    finally:
        for leftover in (staging, staging + "-journal", staging + "-wal", staging + "-shm"):
            with suppress(OSError):
                os.unlink(leftover)


# What a library brought from elsewhere may hold: its rows of these tables. What it kept for its sync server
# (sync_queue, sync_seen, remote_downloads) stays behind (see ui.preferences.prepare_import).
IMPORTED_TABLES = ("feeds", "episodes", "queue", "chapters", "download_log", "listen_log", "meta")
_LARGEST = 2 ** 53  # numbers beyond this are no time, size or count; they are kept to it


def _text(value):
    """Text as it can be read back: a value that is no valid UTF-8 would stop every query that meets it."""
    return None if value is None else bytes(value).decode("utf-8", "replace")


def rebuild(source, target):
    """Copies the rows of the library `source` (a file from anywhere, checked by ui.preferences.check_import)
    into a new library at `target`, an empty file, made from omaPOD's own schema. Nothing of the other file's
    structure comes along: not its column types, constraints, defaults, indexes, collations or extra columns,
    which would decide what omaPOD can write later. Each value becomes one of the column's type (text that is
    valid UTF-8, numbers within reach); one that is missing, the column's default; a row that still does not
    fit (no address, an address twice, an episode of no podcast) is left out."""
    with closing(sqlite3.connect(target, uri=True, isolation_level=None)) as conn:
        conn.create_function("omapod_text", 1, _text, deterministic=True)
        conn.execute("PRAGMA trusted_schema = OFF")
        conn.executescript(SCHEMA)
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
        conn.execute("ATTACH DATABASE ? AS old", (Path(source).absolute().as_uri() + "?mode=ro",))
        try:
            conn.execute("BEGIN")
            for table in IMPORTED_TABLES:
                theirs = {row[1] for row in conn.execute(f'PRAGMA old.table_info("{table}")')}
                names, values = [], []
                for _cid, name, kind, _notnull, default, _pk in conn.execute(f'PRAGMA main.table_info("{table}")'):
                    if name not in theirs:
                        continue  # the column's default
                    value = f'old."{table}"."{name}"'
                    if kind == "TEXT":
                        value = f"omapod_text(CAST({value} AS BLOB))"
                    elif kind == "INTEGER":
                        value = f"MIN(MAX(CAST({value} AS INTEGER), -{_LARGEST}), {_LARGEST})"
                    elif kind == "REAL":
                        value = f"MIN(MAX(CAST({value} AS REAL), -{_LARGEST}.0), {_LARGEST}.0)"
                    if default is not None:
                        value = f"COALESCE({value}, {default})"
                    names.append(f'"{name}"')
                    values.append(value)
                if names:
                    conn.execute(f'INSERT OR IGNORE INTO main."{table}" ({", ".join(names)}) '
                                 f'SELECT {", ".join(values)} FROM old."{table}"')
            conn.execute("DELETE FROM episodes WHERE feed_id NOT IN (SELECT id FROM feeds)")
            for table in ("queue", "chapters"):
                conn.execute(f"DELETE FROM {table} WHERE episode_id NOT IN (SELECT id FROM episodes)")
            # What was noted about files of the other computer (Database.set_here): those are not here.
            conn.execute("DELETE FROM meta WHERE key GLOB 'here:*'")
            # The statistics read the day as a date.
            conn.execute("DELETE FROM listen_log WHERE day NOT GLOB '[0-9][0-9][0-9][0-9]-[0-1][0-9]-[0-3][0-9]'")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.execute("DETACH DATABASE old")


class Database:
    def __init__(self, path):
        self.path = str(path)
        self._local = threading.local()
        self._write_lock = threading.RLock()
        if not os.path.exists(self.path):
            os.close(os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600))  # an empty file is a new database
        make_private(self.path)
        self.migrate()
        self.cleaned = self.take_logins_out_of_addresses()

    # -- connections ---------------------------------------------------

    def conn(self):
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self.path, timeout=30, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=30000")
            self._local.conn = conn
        return conn

    def close(self):
        conn = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def write_snapshot(self, handle):
        """A copy of the library into an open file (see write_snapshot above), made next to the library itself."""
        write_snapshot(self.conn(), handle, os.path.dirname(self.path))

    @contextmanager
    def tx(self):
        with self._write_lock:
            conn = self.conn()
            if conn.in_transaction:
                yield conn
                return
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                # On some errors (a full disk) SQLite has rolled back by itself. Doing it again fails, and that
                # error would stand in for the one that says what happened.
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise

    def revision(self):
        """Differs after every commit: data_version counts those of other connections (worker threads, the
        background refresh), total_changes this one's."""
        conn = self.conn()
        return conn.execute("PRAGMA data_version").fetchone()[0], conn.total_changes

    def query(self, sql, params=()):
        return self.conn().execute(sql, params).fetchall()

    def query_one(self, sql, params=()):
        return self.conn().execute(sql, params).fetchone()

    def scalar(self, sql, params=(), default=None):
        row = self.conn().execute(sql, params).fetchone()
        return row[0] if row is not None and row[0] is not None else default

    def execute(self, sql, params=()):
        with self.tx() as conn:
            return conn.execute(sql, params)

    def migrate(self):
        with self._write_lock:
            conn = self.conn()
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"The database was written by a newer omaPOD (schema {version}). Update omaPOD first."
                )
            conn.executescript(SCHEMA)
            conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def take_logins_out_of_addresses(self):
        """Applies the rule that no stored address carries a login (see _feed_values) to what is already there,
        every time the database opens: a library from omaPOD up to 0.1.4, which kept an address as it was typed
        or as a sync server named it, and one that was imported or put in place by hand. It is not done once and
        marked as done, because the mark would come along with such a library. Returns how much it changed.

        - A podcast's address: the login becomes the podcast's login if it has none.
        - Addresses of episodes, what waits to go to the sync server, the download log and what sync remembers
          about other devices: the login is dropped.
        A clean library costs a few index scans."""
        changed = 0
        with self.tx() as conn:
            names = ", ".join(("url",) + FEED_ADDRESSES)
            where = " OR ".join(f"{name} LIKE '%@%'" for name in ("url",) + FEED_ADDRESSES)
            for row in conn.execute(f"SELECT id, username, password, {names} FROM feeds WHERE {where}").fetchall():
                if row["url"].startswith(LOCAL_PREFIX):
                    continue
                values = {name: plain_address(row[name]) for name in FEED_ADDRESSES
                          if plain_address(row[name]) != row[name]}
                url, user, password = split_login(row["url"])
                if url != row["url"]:
                    values["url"] = self._free_address(conn, url, row["id"])
                    if (user or password) and not row["username"] and not row["password"]:
                        values.update(username=user, password=password)
                if values:
                    conn.execute(f"UPDATE feeds SET {', '.join(name + ' = ?' for name in values)} WHERE id = ?",
                                 list(values.values()) + [row["id"]])
                    changed += 1
            # media_url is in an index, so this reads no episode rows; an episode's other addresses lose a login
            # when its feed is read again (_episode_values), and they go nowhere but to the server they name.
            for row in conn.execute("SELECT id, media_url FROM episodes WHERE media_url LIKE '%@%'").fetchall():
                media_url = plain_address(row["media_url"])
                if media_url != row["media_url"]:
                    conn.execute("UPDATE episodes SET media_url = ? WHERE id = ?", (media_url, row["id"]))
                    changed += 1
            for row in conn.execute("SELECT id, payload FROM sync_queue WHERE payload LIKE '%@%'").fetchall():
                try:
                    payload = json.dumps(scrub_logins(json.loads(row["payload"])), ensure_ascii=False)
                except ValueError:
                    conn.execute("DELETE FROM sync_queue WHERE id = ?", (row["id"],))
                    continue
                if payload != row["payload"]:
                    conn.execute("UPDATE sync_queue SET payload = ? WHERE id = ?", (payload, row["id"]))
                    changed += 1
            for row in conn.execute("SELECT id, url FROM download_log WHERE url LIKE '%@%'").fetchall():
                if plain_address(row["url"]) != row["url"]:
                    conn.execute("UPDATE download_log SET url = ? WHERE id = ?", (plain_address(row["url"]), row["id"]))
                    changed += 1
            for row in conn.execute("SELECT episode FROM remote_downloads WHERE episode LIKE '%@%'").fetchall():
                if plain_address(row["episode"]) != row["episode"]:
                    conn.execute("UPDATE OR REPLACE remote_downloads SET episode = ? WHERE episode = ?",
                                 (plain_address(row["episode"]), row["episode"]))
                    changed += 1
            for row in conn.execute("SELECT key FROM sync_seen WHERE key LIKE '%@%'").fetchall():
                kind, colon, address = row["key"].partition(":")
                if colon and plain_address(address) != address:
                    conn.execute("UPDATE OR REPLACE sync_seen SET key = ? WHERE key = ?",
                                 (f"{kind}:{plain_address(address)}", row["key"]))
                    changed += 1
        return changed

    @staticmethod
    def _free_address(conn, url, feed_id):
        """url, or url with a mark behind "#" when another podcast has that address already: the same podcast was
        added twice, once with the login in its address. Both stay, each with its episodes. What follows "#" goes
        neither to the feed's server nor to the sync server (util.sync_feed_address)."""
        candidate, number = url, 1
        while conn.execute("SELECT 1 FROM feeds WHERE url = ? AND id != ?", (candidate, feed_id)).fetchone():
            number += 1
            candidate = f"{url}{'-' if '#' in url else '#'}{number}"
        return candidate

    # -- meta ------------------------------------------------------------

    def get_meta(self, key, default=None):
        row = self.query_one("SELECT value FROM meta WHERE key = ?", (key,))
        return row["value"] if row else default

    def set_meta(self, key, value):
        self.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                     (key, whole_text(str(value))))

    # Facts about this computer: which file the start of a download belongs to ("part", by episode), where the files of
    # an added folder are ("mounts", by podcast), the last id given out ("last", by table), how often the sync login
    # changed ("sync"). They do not come along with an imported library (rebuild).

    def get_here(self, kind, ref_id, default=None):
        return self.get_meta(f"here:{kind}:{ref_id}", default)

    def _new_id(self, conn, table):
        """The id for a new row of `table`: one that no row had before, also none that is gone. Whatever still names
        that one (a refresh or an upload under way, the download log) must not find another in its place. By itself
        SQLite gives the highest id out again once its row is deleted."""
        last = self.get_here("last", table)
        if last is None:  # nothing noted yet: a library from omaPOD up to 0.1.6, or an imported one
            kind = {"feeds": "feed", "episodes": "media"}.get(table)
            last = conn.execute("SELECT MAX(ref_id) FROM download_log WHERE kind = ?", (kind,)).fetchone()[0] or 0
        highest = conn.execute(f"SELECT MAX(id) FROM {table}").fetchone()[0] or 0
        new = max(highest, int(last)) + 1
        self.set_here("last", table, new)
        return new

    def set_here(self, kind, ref_id, value):
        self.set_meta(f"here:{kind}:{ref_id}", value)

    def forget_here(self, kind, ref_id):
        self.execute("DELETE FROM meta WHERE key = ?", (f"here:{kind}:{ref_id}",))

    def here_ids(self, kind):
        return [int(row[0].rpartition(":")[2]) for row in
                self.query("SELECT key FROM meta WHERE key GLOB ?", (f"here:{kind}:[0-9]*",))]

    # -- feeds -----------------------------------------------------------

    def feed_counts_sql(self):
        return (
            "SELECT f.*, "
            "(SELECT COUNT(*) FROM episodes e WHERE e.feed_id = f.id AND e.state = -1) AS count_new, "
            "(SELECT COUNT(*) FROM episodes e WHERE e.feed_id = f.id AND e.state != 1 AND (e.media_url != '' OR e.file_path != '')) AS count_unplayed, "
            "(SELECT COUNT(*) FROM episodes e WHERE e.feed_id = f.id AND e.downloaded_at > 0) AS count_downloaded, "
            "(SELECT COUNT(*) FROM episodes e WHERE e.feed_id = f.id AND e.downloaded_at > 0 AND e.state != 1) AS count_downloaded_unplayed, "
            "(SELECT COUNT(*) FROM episodes e WHERE e.feed_id = f.id) AS count_total, "
            "(SELECT COUNT(*) FROM episodes e WHERE e.feed_id = f.id AND e.state = 1) AS count_played, "
            "(SELECT MAX(e.pub_date) FROM episodes e WHERE e.feed_id = f.id) AS last_pub "
            "FROM feeds f"
        )

    def get_feeds(self, states=(FEED_SUBSCRIBED,), with_counts=True):
        placeholders = ",".join("?" * len(states))
        base = self.feed_counts_sql() if with_counts else "SELECT f.* FROM feeds f"
        rows = self.query(f"{base} WHERE f.state IN ({placeholders}) ORDER BY "
                          "COALESCE(NULLIF(f.custom_title, ''), f.title) COLLATE NOCASE", tuple(states))
        return [Feed.from_row(row) for row in rows]

    def get_feed(self, feed_id, with_counts=False):
        base = self.feed_counts_sql() if with_counts else "SELECT f.* FROM feeds f"
        row = self.query_one(f"{base} WHERE f.id = ?", (feed_id,))
        return Feed.from_row(row) if row else None

    def get_feed_by_url(self, url):
        row = self.query_one("SELECT * FROM feeds WHERE url = ?", (url,))
        return Feed.from_row(row) if row else None

    def insert_feed(self, conn, values):
        values = _feed_values(values)
        cols = [c for c in FEED_COLUMNS if c in values]
        sql = f"INSERT INTO feeds (id, {', '.join(cols)}) VALUES (?, {', '.join('?' * len(cols))})"
        return conn.execute(sql, [self._new_id(conn, "feeds")] + [_encode(values[c]) for c in cols]).lastrowid

    def update_feed(self, feed_id, conn=None, **values):
        values = _feed_values(values)
        cols = [c for c in FEED_COLUMNS if c in values]
        if not cols:
            return
        sql = f"UPDATE feeds SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?"
        params = [_encode(values[c]) for c in cols] + [feed_id]
        if conn is not None:
            conn.execute(sql, params)
        else:
            self.execute(sql, params)

    def delete_feed(self, feed_id):
        with self.tx() as conn:
            conn.execute("DELETE FROM listen_log WHERE feed_id = ?", (feed_id,))
            conn.execute("DELETE FROM feeds WHERE id = ?", (feed_id,))

    def all_tags(self):
        tags = set()
        for row in self.query("SELECT tags FROM feeds WHERE state != 0"):
            try:
                tags.update(json.loads(row["tags"] or "[]"))
            except ValueError:
                pass
        return sorted(tags, key=str.casefold)

    # -- episodes --------------------------------------------------------

    def _where(self, filters, feed_id=None, extra=None, params=None):
        clauses, values = [], []
        for token in filters or ():
            if token in FILTERS:
                clauses.append(FILTERS[token])
        if feed_id is not None:
            clauses.append("e.feed_id = ?")
            values.append(feed_id)
        if extra:
            clauses.append(extra)
            values += params or []  # in the order of the question marks
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", values

    def get_episodes(self, filters=(), sort="date_desc", feed_id=None, limit=None, offset=0, extra=None,
                     params=None, full=False):
        where, params = self._where(filters, feed_id, extra, params)
        sql = (SELECT_EPISODES_FULL if full else SELECT_EPISODES) + where
        python_sort = sort in ("random", "smart_shuffle_asc", "smart_shuffle_desc")
        if not python_sort:
            sql += " ORDER BY " + SORTS.get(sort, SORTS["date_desc"])
            if limit:
                sql += f" LIMIT {int(limit)} OFFSET {int(offset)}"
        episodes = [Episode.from_row(row) for row in self.query(sql, params)]
        if sort == "random":
            random.shuffle(episodes)
        elif sort.startswith("smart_shuffle"):
            episodes = smart_shuffle(episodes, newest_first=sort.endswith("desc"))
        if python_sort and limit:
            episodes = episodes[offset:offset + limit]
        return episodes

    def count_episodes(self, filters=(), feed_id=None, extra=None, params=None):
        where, params = self._where(filters, feed_id, extra, params)
        return self.scalar("SELECT COUNT(*) FROM episodes e JOIN feeds f ON f.id = e.feed_id "
                           "LEFT JOIN queue q ON q.episode_id = e.id" + where, params, 0)

    def get_episode(self, episode_id, full=True):
        sql = (SELECT_EPISODES_FULL if full else SELECT_EPISODES) + " WHERE e.id = ?"
        row = self.query_one(sql, (episode_id,))
        return Episode.from_row(row) if row else None

    def get_episodes_by_ids(self, ids, full=False):
        ids = [int(i) for i in ids]
        if not ids:
            return []
        placeholders = ",".join("?" * len(ids))
        rows = self.query((SELECT_EPISODES_FULL if full else SELECT_EPISODES) + f" WHERE e.id IN ({placeholders})", ids)
        by_id = {row["id"]: Episode.from_row(row) for row in rows}
        return [by_id[i] for i in ids if i in by_id]

    def feed_episode_rows(self, conn, feed_id):
        return conn.execute(
            "SELECT id, guid, title, media_url, pub_date, state, file_path, downloaded_at, duration, media_size, "
            "image_url, link, description, media_type, chapters_url, chapters_type, transcript_url, transcript_type, "
            "psc_chapters, season, episode_number, episode_type, social_url FROM episodes WHERE feed_id = ?",
            (feed_id,),
        ).fetchall()

    def insert_episode(self, conn, values):
        values = _episode_values(values)
        cols = [c for c in EPISODE_COLUMNS if c in values]
        sql = f"INSERT INTO episodes (id, {', '.join(cols)}) VALUES (?, {', '.join('?' * len(cols))})"
        return conn.execute(sql, [self._new_id(conn, "episodes")] + [_encode(values[c]) for c in cols]).lastrowid

    def update_episode(self, episode_id, conn=None, **values):
        values = _episode_values(values)
        cols = [c for c in EPISODE_COLUMNS if c in values]
        if not cols:
            return
        sql = f"UPDATE episodes SET {', '.join(c + ' = ?' for c in cols)} WHERE id = ?"
        params = [_encode(values[c]) for c in cols] + [episode_id]
        if conn is not None:
            conn.execute(sql, params)
        else:
            self.execute(sql, params)

    def update_episodes(self, ids, conn=None, **values):
        ids = [int(i) for i in ids]
        values = _episode_values(values)
        cols = [c for c in EPISODE_COLUMNS if c in values]
        if not ids or not cols:
            return
        placeholders = ",".join("?" * len(ids))
        sql = f"UPDATE episodes SET {', '.join(c + ' = ?' for c in cols)} WHERE id IN ({placeholders})"
        params = [_encode(values[c]) for c in cols] + ids
        if conn is not None:
            conn.execute(sql, params)
        else:
            self.execute(sql, params)

    def find_episode_for_sync(self, guid, media_url, podcast_url=None):
        """The episode another device's action means. AntennaPod matches by guid, then by media URL, but plenty
        of podcasts use guids like "1" or "episode-1": a guid counts together with its podcast's address, then
        the media URL decides, and a guid alone only when no other episode has it. When several podcasts have
        the file, a subscribed one comes first. Some podcasts have the latest episode always at the same media URL:
        without a guid that is the most recent one, and with a guid not known here it is none of them."""
        guid = guid.strip() if isinstance(guid, str) and guid.strip() != "null" else ""

        def identified(where, *values):
            """The only episode with that guid. One that is just the address of the file says no more than the address,
            until the file moves and the guid stays."""
            rows = self.query(SELECT_EPISODES + where + " LIMIT 2", values)
            return rows[0] if len(rows) == 1 and not guid == media_url == rows[0]["media_url"] else None

        row = identified(" WHERE e.guid = ? AND f.url = ?", guid, podcast_url) if guid and podcast_url else None
        if row:
            return Episode.from_row(row)
        if media_url:
            own = "" if guid == media_url else guid
            rows = self.query(SELECT_EPISODES + " WHERE e.media_url = ? ORDER BY f.url = ? DESC, e.guid = ? DESC, "
                              "f.state = 1 DESC, e.pub_date DESC LIMIT 2", (media_url, podcast_url or "", own or None))
            reused = len(rows) > 1 and self.query_one("SELECT 1 FROM episodes WHERE media_url = ? GROUP BY feed_id "
                                                      "HAVING COUNT(*) > 1 LIMIT 1", (media_url,))
            if rows and not reused:
                return Episode.from_row(rows[0])
            if reused:
                first, second = rows
                latest = first["feed_id"] != second["feed_id"] or first["pub_date"] > second["pub_date"]
                if first["guid"] == own if own else latest:
                    return Episode.from_row(first)
        row = identified(" WHERE e.guid = ?", guid) if guid else None
        return Episode.from_row(row) if row else None

    def search_episodes(self, text, feed_id=None, limit=200):
        extra, params = _containing(text, ("e.title", "e.description", "f.title", "f.custom_title", "f.author"))
        return self.get_episodes(("subscribed",) if feed_id is None else (), "date_desc", feed_id=feed_id,
                                 limit=limit, extra=extra, params=params)

    def search_feeds(self, text):
        where, params = _containing(text, ("f.title", "f.custom_title", "f.author", "f.description"))
        rows = self.query(self.feed_counts_sql() + f" WHERE f.state != 0 AND {where} ORDER BY f.title COLLATE NOCASE",
                          params)
        return [Feed.from_row(row) for row in rows]

    # -- queue -----------------------------------------------------------

    def queue_ids(self):
        return [row[0] for row in self.query("SELECT episode_id FROM queue ORDER BY pos")]

    def get_queue(self):
        return self.get_episodes(("queued",), sort="queue")

    def set_queue_order(self, conn, ids):
        conn.execute("DELETE FROM queue")
        conn.executemany("INSERT INTO queue(episode_id, pos) VALUES(?, ?)",
                         [(int(eid), float(index)) for index, eid in enumerate(ids)])

    # -- chapters --------------------------------------------------------

    def get_chapters(self, episode_id):
        from .feeds.chapters import MAX_CHAPTERS  # the limit for what a feed sends; an imported library has none

        return self.query("SELECT start_ms, title, url, image_url, source FROM chapters "
                          "WHERE episode_id = ? ORDER BY start_ms LIMIT ?", (episode_id, MAX_CHAPTERS))

    def set_chapters(self, episode_id, chapters, source):
        with self.tx() as conn:
            if conn.execute("SELECT 1 FROM episodes WHERE id = ?", (episode_id,)).fetchone() is None:
                return  # removed while its chapters were on their way
            conn.execute("DELETE FROM chapters WHERE episode_id = ?", (episode_id,))
            conn.executemany(
                "INSERT INTO chapters(episode_id, start_ms, title, url, image_url, source) VALUES(?, ?, ?, ?, ?, ?)",
                [(episode_id, int(c["start"]), whole_text(c.get("title") or ""),
                  whole_text(plain_address(c.get("url") or "")), whole_text(plain_address(c.get("image") or "")), source)
                 for c in chapters],
            )
            conn.execute("UPDATE episodes SET has_chapters = ? WHERE id = ?", (1 if chapters else 0, episode_id))

    # -- download log ------------------------------------------------------

    def add_log(self, kind, ref_id, title, url, success, reason="", detail=""):
        texts = [whole_text(str(text or ""))[:MAX_LOG_TEXT] for text in (title, plain_address(url or ""), reason, detail)]
        with self.tx() as conn:
            conn.execute("INSERT INTO download_log(ts, kind, ref_id, title, url, success, reason, detail) "
                         "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                         (now_s(), kind, ref_id or 0, *texts[:2], 1 if success else 0, *texts[2:]))
            conn.execute("DELETE FROM download_log WHERE id NOT IN (SELECT id FROM download_log ORDER BY ts DESC LIMIT 500)")

    def get_log(self, limit=200):
        return self.query("SELECT * FROM download_log ORDER BY ts DESC, id DESC LIMIT ?", (limit,))

    def in_log(self, kind, ref_id, reason, detail):
        """Whether the log says exactly this already."""
        return self.query_one("SELECT 1 FROM download_log WHERE kind = ? AND ref_id = ? AND reason = ? AND detail = ?",
                              (kind, ref_id, reason, whole_text(detail)[:MAX_LOG_TEXT])) is not None

    def clear_log(self):
        self.execute("DELETE FROM download_log")

    # -- listening statistics ---------------------------------------------

    def add_listened(self, episode_id, feed_id, ms, day):
        if ms <= 0:
            return
        self.execute("INSERT INTO listen_log(day, episode_id, feed_id, ms) VALUES(?, ?, ?, ?) "
                     "ON CONFLICT(day, episode_id) DO UPDATE SET ms = ms + excluded.ms",
                     (day, episode_id, feed_id, int(ms)))

    # -- sync queue --------------------------------------------------------

    def sync_enqueue(self, kind, payload):
        with self.tx() as conn:
            conn.execute("INSERT INTO sync_queue(id, kind, payload, created) VALUES(?, ?, ?, ?)",
                         (self._new_id(conn, "sync_queue"), kind, json.dumps(scrub_logins(payload), ensure_ascii=False),
                          now_s()))

    def sync_pending(self, kind):
        rows = self.query("SELECT id, payload FROM sync_queue WHERE kind = ? ORDER BY id", (kind,))
        result = []
        for row in rows:
            try:
                payload = scrub_logins(json.loads(row["payload"]))
            except ValueError:
                continue
            if isinstance(payload, dict):
                result.append((row["id"], payload))
        return result

    def sync_remove(self, ids):
        ids = list(ids)
        if not ids:
            return
        placeholders = ",".join("?" * len(ids))
        self.execute(f"DELETE FROM sync_queue WHERE id IN ({placeholders})", ids)

    def sync_generation(self):
        """Goes up with every login and logout (sync_clear). A sync belongs to the one it began with, and counts no more
        once that is over (sync.service.SyncService._check)."""
        return int(self.get_here("sync", "generation", 0))

    def sync_clear(self):
        """For another login, or none: forgets what waits for the server and what is known from it."""
        with self.tx() as conn:
            self.set_here("sync", "generation", self.sync_generation() + 1)
            conn.execute("DELETE FROM sync_queue")
            conn.execute("DELETE FROM sync_seen")
            conn.execute("DELETE FROM remote_downloads")

    def remote_download_states(self, episodes):
        """{media address: (downloaded, time)} for episodes other devices downloaded or deleted."""
        episodes = list(dict.fromkeys(episodes))
        states = {}
        for start in range(0, len(episodes), 500):
            chunk = episodes[start:start + 500]
            rows = self.query(f"SELECT episode, downloaded, ts FROM remote_downloads WHERE episode IN "
                              f"({','.join('?' * len(chunk))})", chunk)
            states.update((row["episode"], (bool(row["downloaded"]), row["ts"])) for row in rows)
        return states

    def set_remote_downloads(self, rows):
        """rows: (media address, guid, downloaded, time); an older action never replaces a newer one, unless that is
        from the future (see mark_sync_seen)."""
        with self.tx() as conn:
            conn.executemany(
                "INSERT INTO remote_downloads(episode, guid, downloaded, ts) VALUES(?, ?, ?, ?) "
                "ON CONFLICT(episode) DO UPDATE SET guid = excluded.guid, downloaded = excluded.downloaded, "
                "ts = excluded.ts WHERE excluded.ts >= remote_downloads.ts OR remote_downloads.ts > ?",
                [(plain_address(episode), guid or "", 1 if downloaded else 0, int(ts), now_s() + 86400)
                 for episode, guid, downloaded, ts in rows])

    def remote_downloads(self):
        """(media address, guid) of what other devices have downloaded, most recent first."""
        return [(row["episode"], row["guid"]) for row in
                self.query("SELECT episode, guid FROM remote_downloads WHERE downloaded = 1 ORDER BY ts DESC")]

    def sync_seen(self, keys):
        keys = list(dict.fromkeys(keys))
        seen = {}
        for start in range(0, len(keys), 500):
            chunk = keys[start:start + 500]
            rows = self.query(f"SELECT key, ts FROM sync_seen WHERE key IN ({','.join('?' * len(chunk))})", chunk)
            seen.update((row["key"], row["ts"]) for row in rows)
        return seen

    def mark_sync_seen(self, pairs, conn=None):
        """pairs: (key, epoch seconds); keeps the newest time per key, except one more than a day ahead (the clock of
        a device was wrong, see sync.service.sane)."""
        pairs = [(str(key), int(ts), now_s() + 86400) for key, ts in pairs if key and ts]
        if not pairs:
            return
        sql = ("INSERT INTO sync_seen(key, ts) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET "
               "ts = CASE WHEN ts > ? THEN excluded.ts ELSE MAX(ts, excluded.ts) END")
        if conn is not None:
            conn.executemany(sql, pairs)
        else:
            with self.tx() as own:
                own.executemany(sql, pairs)


def state_after_marking(played):
    return PLAYED if played else UNPLAYED


__all__ = ["Database", "FEED_PREVIEW", "FEED_SUBSCRIBED", "NEW", "PLAYED", "UNPLAYED", "smart_shuffle"]
