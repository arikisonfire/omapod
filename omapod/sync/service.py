"""The synchronization run, following AntennaPod's SyncService step by step:

1. subscriptions: download remote changes since the last sync, apply them,
   upload local changes (everything on the very first sync);
2. refresh podcasts that arrived from the server, so their episodes exist;
3. episode actions: download remote actions, apply only 'play' actions that
   are newer than local ones, upload local actions (on the first sync also
   the played state of every played episode).

omaPOD adds:
- the history follows when an episode was heard, on whichever device;
- the episode another device played last is picked up by the player, and
  before playback starts the latest positions are fetched (switching from
  the phone mid-episode);
- what other devices downloaded is listed on the Downloads page, and
  optionally downloaded here too (from their 'download' and 'delete'
  actions; Nextcloud's GPodder Sync up to 3.18 drops those);
- optionally, queue and favorites are shared between omaPOD computers as
  files in the user's Nextcloud. AntennaPod has no way to exchange them.
"""

import hashlib
import json
import socket
import sqlite3
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone

from ..config import SHARED_SYNC_RESET
from ..events import bus
from ..i18n import _, ngettext
from ..models import FEED_PREVIEW, FEED_SUBSCRIBED, LOCAL_PREFIX, NEW, PLAYED, UNPLAYED
from ..util import (MAX_SECONDS, clip, now_ms, now_s, plain_address, scrub_logins, split_login, sync_address,
                    sync_feed_address)
from .providers import GpodderNet, Nextcloud, SyncAuthError, SyncError, https_upgrade


# Version of the one-time correction of the history (see SyncService._repair_history).
HISTORY_REPAIR = 2
# What a sync can run into without a bug: the server's errors, the network, broken JSON.
EXPECTED_ERRORS = (SyncError, OSError, ValueError, KeyError)
# Podcasts a server may add in one run. Far beyond any library; a broken or hostile server could name millions.
MAX_NEW_SUBSCRIPTIONS = 5000
# What each part of a sync remembers of the account it ran for. All of it starts anew with another account.
ACCOUNT_RESET = {"sync_last_subscriptions": 0, "sync_last_actions": 0, "sync_last_attempt": 0,
                 "sync_last_success": None, "sync_last_error": "", "mirror_downloads_ready": False,
                 "remote_downloads_ready": False, "remote_downloads_seen": False, **SHARED_SYNC_RESET}
DAY = 86400


class AccountChanged(Exception):
    """The login a sync began with is over: the user logged out, or in again, or the app took over from the background
    refresh. Whatever the sync has not written by then, it does not write any more."""


def provider_from_credentials(creds):
    sync = (creds or {}).get("sync") or {}
    kind = sync.get("provider")
    if kind == "gpodder":
        return GpodderNet(sync.get("server") or "gpodder.net", sync.get("username", ""), sync.get("password", ""),
                          sync.get("device_id") or default_device_id())
    if kind == "nextcloud":
        return Nextcloud(sync.get("server", ""), sync.get("username", ""), sync.get("password", ""),
                         sync.get("cert_sha256", ""))
    return None


def default_device_id():
    host = socket.gethostname().split(".")[0] or "desktop"
    return f"omapod-{host}".lower()


def parse_timestamp(value):
    """An episode action's time in UTC, or None. AntennaPod and gpodder.net write UTC without a zone
    ('2026-10-24T19:00:00'); Nextcloud's GPodder Sync answers with one ('2026-10-24T19:00:00+00:00')."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) or str(value).strip().isdigit():
        try:
            return datetime.fromtimestamp(int(value), timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError:
        try:
            stamp = datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")
        except ValueError:
            return None
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=timezone.utc)
    try:
        return stamp.astimezone(timezone.utc)
    except OverflowError:  # the first or the last day there is, in another time zone
        return None


def epoch(value):
    """An episode action's time in epoch seconds, 0 when unknown."""
    stamp = parse_timestamp(value)
    return max(0, int(stamp.timestamp())) if stamp is not None else 0


def sane(when):
    """A time in epoch seconds, or 0 for one more than a day ahead. That comes from a device whose clock is wrong, and
    taken for real, nothing that happens in the years until then would count any more."""
    return when if when <= now_s() + DAY else 0


def rank(action):
    """Sorts episode actions by their time: one without a time first, then those of a clock that is ahead (see sane),
    then the others."""
    when = epoch(action.get("timestamp"))
    return (0 if not when else 2 if sane(when) else 1), when


def is_mark(action):
    """'Mark as played' and the bulk upload of a first sync send started = position = total. Their time says when
    that happened, not when the episode was heard."""
    return _int(action.get("started")) == _int(action.get("position")) == _int(action.get("total"))


def listening_times(actions):
    """From the play actions of one episode: when a device last listened to it, and when one first only marked
    it as played."""
    heard = marked = 0
    for action in actions:
        when = epoch(action.get("timestamp"))
        if not when:
            continue
        when = sane(when) or now_s()
        if is_mark(action):
            marked = min(marked, when) if marked else when
        else:
            heard = max(heard, when)
    return heard, marked


def history_time(episode, heard, marked):
    """completed_at (the history's time) after another device played an episode: when it was last heard
    anywhere. Being marked as played only counts while nothing else is known."""
    known = sane(episode.completed_at)
    if heard:
        return max(known, heard)
    return known or marked or now_s()


def seen_keys(action):
    """sync_seen keys of a play action: the media address and, when there is one, the guid (the server
    matches by either)."""
    keys = [f"url:{action.get('episode')}"] if action.get("episode") else []
    guid = str(action.get("guid") or "").strip()
    if guid and guid != "null":
        keys.append(f"guid:{guid}")
    return keys


def _int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _seconds(value):
    """Seconds in another device's action, or None when they are no usable number (infinite, or beyond what
    SQLite stores once in milliseconds)."""
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if abs(number) <= MAX_SECONDS else None


def sendable(action):
    """An episode action as it may go to the server, or None: its podcast and episode are plain web addresses
    (util.sync_address). Also for actions that waited in the queue since an earlier version, which kept
    addresses as they were typed."""
    podcast, episode = sync_feed_address(action.get("podcast")), sync_address(action.get("episode"))
    if not podcast or not episode:
        return None
    return dict(action, podcast=podcast, episode=episode)


def shared_entry(episode):
    """An episode in the queue or the favorites as omaPOD computers share it, or None when its podcast's or its
    own address is not one to tell a server (a folder's, or no plain web address)."""
    podcast, media = sync_feed_address(episode.feed_url), sync_address(episode.media_url)
    if not podcast or (episode.media_url and not media):
        return None
    item = {"podcast": podcast, "episode": media, "title": episode.title}
    if episode.guid:
        item["guid"] = episode.guid
    return item


def shared_entries(episodes):
    return [item for item in map(shared_entry, episodes) if item is not None]


def received_entry(item):
    """An entry as another computer shared it, the way this one keeps addresses: without a login (an omaPOD up
    to 0.1.4 may have written one). What else it holds stays (a later version may add to it), with no login in
    any of it either."""
    entry = scrub_logins(item)
    entry.update(podcast=plain_address(str(item.get("podcast") or "")),
                 episode=plain_address(str(item.get("episode") or "")))
    if "title" in entry:
        entry["title"] = clip(str(entry["title"]))
    return entry


def received_entries(remote):
    """(entries, as_sent) from a shared file: its episodes, or None when it has none to read, and whether they
    were written the way this version writes them. If not, the file is written anew."""
    shared = remote.get("episodes") if isinstance(remote, dict) else None
    if not isinstance(shared, list):
        return None, True
    entries = [received_entry(item) for item in shared if isinstance(item, dict)]
    return entries, entries == shared


def shared_key(item):
    return (str(item.get("podcast") or ""), str(item.get("episode") or ""))


def shared_hash(items):
    return hashlib.sha1(json.dumps([shared_key(i) for i in items]).encode("utf-8")).hexdigest()


def newest_actions(remote, local):
    """AntennaPod's EpisodeActionFilter: remote play actions that are newer than local ones."""
    local_latest = {}
    for action in local:
        key = (action.get("podcast"), action.get("episode"))
        local_latest[key] = max(local_latest.get(key, (0, 0)), rank(action))
    winners = {}
    for action in remote:
        if str(action.get("action", "")).lower() != "play":
            continue
        if not action.get("podcast") or not action.get("episode"):
            continue
        key, when = (action["podcast"], action["episode"]), rank(action)
        if local_latest.get(key, (0, 0)) > when or (key in winners and winners[key][0] > when):
            continue
        winners[key] = (when, action)
    return [action for _when, action in winners.values()]


class SyncService:
    # Light syncs (pull) that only fetch what other devices played: before playback starts and, on a Nextcloud,
    # every few minutes while nothing plays here, so the player and the bar show where the phone stopped.
    PULL_FRESH_S = 15  # a pull this recent is good enough before playback starts
    PULL_RETRY_S = 300  # after a failed pull (offline), playback does not wait for the server again this soon
    POLL_EVERY_S = {"nextcloud": 180}

    def __init__(self, library, settings, credentials):
        self.library = library
        self.db = library.db
        self.settings = settings
        self.credentials = credentials
        self._lock = threading.Lock()  # held while talking to the server, so that one thing happens at a time
        self._running_for = None  # the login (its generation) run() is busy with
        self._begun = 0.0  # when the last run() began
        self.running = False
        self._last_pull = 0.0
        self._pull_failed = 0.0
        self._https_tried = ""
        self._queue_token = bus.subscribe("queue-changed", self._on_queue_changed)

    def close(self):
        bus.unsubscribe(self._queue_token)

    def account(self):
        """The account the settings name right now, () when there is none."""
        sync = self.credentials.get("sync") if self.settings.get("sync_provider") else None
        return tuple(str(sync.get(part) or "") for part in ("provider", "server", "username", "device_id")
                     ) if sync else ()

    def set_account(self, sync):
        """Logs in with these credentials (credentials.json, section sync), or out (None). Whatever was remembered of
        the account before goes: the first sync with the new one starts from the beginning. A sync that is under way
        for the login before, here or in the background refresh, writes nothing from now on (_writing)."""
        with self.db.tx():
            self.settings.update({"sync_provider": "", **ACCOUNT_RESET})
            self.credentials.set("sync", None)
            self.db.sync_clear()
            self._last_pull = self._pull_failed = 0.0
        # Only now that all of it is written. If something cannot be (a full disk), omaPOD stays logged out, and never
        # has one account with what waits for another, or with its bookmarks.
        if sync:
            with self.db.tx():
                self.credentials.set("sync", sync)
                self.settings.set("sync_provider", sync["provider"])

    def provider(self):
        """The server of the present login, None without one. It asks _check before and after every request."""
        generation = self.db.sync_generation()  # first: if the login changes meanwhile, this one is over at once
        provider = provider_from_credentials(self.credentials.load()) if self.settings.get("sync_provider") else None
        return self._bind(provider, generation) if provider is not None else None

    def _bind(self, provider, generation):
        provider.generation, provider.account = generation, self.account()
        provider.check = lambda: self._check(provider)
        return provider

    def _check(self, provider):
        """AccountChanged once the login of this provider is over: what its server says no longer counts, and nothing
        more goes to it. The generation tells one login from the next, also of the same account; it is in the
        library, so the background refresh sees it as well."""
        if (self.library.stopping or self.db.sync_generation() != provider.generation
                or self.account() != provider.account):
            raise AccountChanged

    @contextmanager
    def _writing(self, provider):
        """Everything a sync changes here, it changes in such a block. The block holds the library's write lock, as
        set_account() does (it is SQLite's, so it holds between processes too): a login ends before the block or after
        it, and once it is over, the block is not entered (AccountChanged)."""
        with bus.deferred(), self.db.tx() as conn:
            self._check(provider)
            yield conn

    def _move_player(self, provider, move, *args):
        """Has the player follow another device: move is one of its methods. The player lives on the main thread, which
        gets to it later, and by then the login may be over. So move runs in a block of _writing() there: the player
        moves, and what it has loaded is stored, while the login of this sync lasts, or not at all."""
        def follow():
            try:
                with self._writing(provider):
                    move(*args)
            except AccountChanged:
                pass

        bus.call(follow)

    def _keep(self, provider, **values):
        """Settings that belong to the login of this sync. Written for another one, that one's first sync would not
        start from the beginning, and what is subscribed here would never reach it."""
        with self._writing(provider):
            for key, value in values.items():
                self.settings.set(key, value)

    def status(self, text):
        bus.emit("sync-state", self.running, text)

    def _prefer_https(self, provider):
        """A sync server stored with http:// is tried over https, once each time omaPOD runs. If it answers there
        (with a certificate the system trusts, or the one the user confirmed for it), the login is kept with
        https from then on, and the password no longer travels in plain text.

        Up to 0.1.1 the address a Nextcloud named for itself was stored after the login, and behind a proxy that
        ends TLS that is often http://, though the user had typed https://. A server that really has no https
        fails this try and stays as it is, with the warning in the sync settings."""
        sync = self.credentials.get("sync")
        server = str(sync.get("server") or "")
        candidate = https_upgrade(server)
        if not candidate or self._https_tried == server:
            return provider
        self._https_tried = server
        upgraded = provider_from_credentials({"sync": {**sync, "server": candidate}})
        if upgraded is None:
            return provider
        self._bind(upgraded, provider.generation)
        upgraded.timeout = 10
        try:
            upgraded.get_subscription_changes(int(time.time()))
        except EXPECTED_ERRORS:
            return provider
        with self._writing(provider):
            self.credentials.set("sync", {**sync, "server": candidate})
        upgraded.timeout = provider.timeout
        return self._bind(upgraded, provider.generation)

    def run(self, full=False):
        """Synchronize now. Runs in the calling worker thread. Returns True on success, False also when a sync of the
        same login is under way already. A light one (pull, push) is waited for."""
        asked = time.monotonic()
        if not full and self._running_for == self.db.sync_generation():
            return False
        with self._lock:
            provider = self.provider()
            if provider is None or (not full and self._begun > asked):  # another one ran while this one waited
                return False
            self._running_for, self._begun = provider.generation, time.monotonic()
            self.running = True
            try:
                return self._run(provider, full)
            finally:
                self.running, self._running_for = False, None

    def _run(self, provider, full):
        try:
            self._keep(provider, sync_last_attempt=now_s(),
                       **({"sync_last_subscriptions": 0, "sync_last_actions": 0} if full else {}))
            self.status(_("Sync started"))
            provider = self._prefer_https(provider)
            provider.login()
            new_feeds = self._sync_subscriptions(provider)
            if new_feeds:
                self.status(_("Waiting for subscriptions refresh…"))
                self.library.refresh_all(feed_ids=new_feeds, force=True)
            self._sync_actions(provider)
            if self.settings.get("sync_queue_favorites") and provider.shares_files:
                self.status(_("Synchronizing queue and favorites…"))
                self._sync_queue(provider)
                self._sync_favorites(provider)
            provider.logout()
            with self._writing(provider):
                self._last_pull, self._pull_failed = time.monotonic(), 0.0
                self._keep(provider, sync_last_success=True, sync_last_error="")
            self.running = False
            self.status(_("Synchronization successful"))
            return True
        except AccountChanged:
            self.running = False
            self.status("")
            return False
        except Exception as error:  # whatever a broken or hostile server causes, it must not stop the app or timer
            if not isinstance(error, EXPECTED_ERRORS):
                traceback.print_exc()
            message = str(error) or error.__class__.__name__
            self.running = False
            self.status(_("Synchronization failed"))
            try:
                self._keep(provider, sync_last_success=False, sync_last_error=message)
            except AccountChanged:
                return False
            except (OSError, sqlite3.Error):  # a full disk may be the very reason
                pass
            if self.settings.get("notify_sync_errors"):
                bus.emit("sync-error", message, isinstance(error, SyncAuthError))
            return False

    def pull_due(self, fresh_s=None):
        """Whether fetching other devices' positions is worth it now (not right after one, not while offline)."""
        if not self.settings.get("sync_provider") or not int(self.settings.get("sync_last_actions") or 0):
            return False
        now = time.monotonic()
        if self._pull_failed and now - self._pull_failed < self.PULL_RETRY_S:
            return False
        return not self._last_pull or now - self._last_pull >= (self.PULL_FRESH_S if fresh_s is None else fresh_s)

    def poll_due(self):
        """Whether the idle poll of this provider is due (Nextcloud only: it is the user's own server)."""
        every = self.POLL_EVERY_S.get(self.settings.get("sync_provider"))
        return bool(every) and self.pull_due(every)

    def pull(self, timeout=4, follow=True):
        """Fetch and apply what other devices played, without uploading anything. Runs in a worker thread and
        gives up quickly, so playback that waits for it starts anyway. Returns True when the server answered."""
        if not self._lock.acquire(timeout=0.5):
            return False  # a full sync is running and does this as well
        provider = None
        try:
            provider = self.provider()
            last = int(self.settings.get("sync_last_actions") or 0)
            if provider is None or not last:
                return False  # the first sync uploads too; it runs as a full sync
            provider.timeout = timeout
            changes = self._pull(provider, last, follow)
            with self._writing(provider):
                self._last_pull, self._pull_failed = time.monotonic(), 0.0
                self._keep(provider, sync_last_actions=changes.timestamp or last)
            return True
        except AccountChanged:
            return False
        except Exception as error:
            if not isinstance(error, EXPECTED_ERRORS):
                traceback.print_exc()
            if provider is not None and provider.generation == self.db.sync_generation():
                self._pull_failed = time.monotonic()  # another login does not wait for this server
            return False
        finally:
            self._lock.release()

    # -- subscriptions ---------------------------------------------------------

    def _local_subscription_urls(self):
        urls = (sync_feed_address(f.url) for f in self.db.get_feeds(states=(FEED_SUBSCRIBED,), with_counts=False)
                if not f.url.startswith(LOCAL_PREFIX))
        return list(dict.fromkeys(url for url in urls if url))

    def _sync_subscriptions(self, provider):
        last = int(self.settings.get("sync_last_subscriptions") or 0)
        self.status(_("Synchronizing subscriptions…"))
        changes = provider.get_subscription_changes(last)
        new_timestamp = changes.timestamp
        new_feeds, removed_ids = [], []
        with self._writing(provider) as conn:
            # Read once the server has answered, so that what was subscribed or removed here meanwhile counts.
            local = self._local_subscription_urls()
            local_set = set(local)
            pending = self.db.sync_pending("sub")
            # What waits in the queue is checked like everything that goes to the server (util.sync_address).
            queued_added = [u for u in (sync_feed_address(p.get("url")) for _id, p in pending
                                        if p.get("action") == "add") if u]
            queued_removed = [u for u in (sync_feed_address(p.get("url")) for _id, p in pending
                                          if p.get("action") == "remove") if u]
            # Another app may name a podcast with its login in the address (AntennaPod keeps an address as it was
            # typed). Here the login becomes the podcast's own and the address goes without it, and both forms are
            # the same podcast. omaPOD itself never sends the form with the login, not even back to this server.
            # Only plain web addresses are taken at all: no folder (local:…) is added or removed by a server.
            server_added, server_removed = set(), {sync_feed_address(named) for named in changes.removed} - {""}
            for named in changes.added[:MAX_NEW_SUBSCRIPTIONS]:
                address, user, secret = split_login(named)
                url = sync_feed_address(address)
                if not url:
                    continue
                server_added.add(url)
                if url in local_set or url in queued_removed:
                    continue
                if named != url and url in server_removed:
                    continue  # unsubscribed under its plain address, by this computer or another omaPOD
                existing = self.db.get_feed_by_url(url)
                if existing is not None:
                    if existing.state == FEED_PREVIEW:  # an archived one stays archived: that is local
                        self.db.update_feed(existing.id, conn=conn, state=FEED_SUBSCRIBED, keep_updated=1)
                        new_feeds.append(existing.id)
                    continue
                new_feeds.append(self.db.insert_feed(conn, {"url": url, "username": user, "password": secret,
                                                            "title": _("Unknown podcast"), "state": FEED_SUBSCRIBED,
                                                            "added": now_s()}))
                local_set.add(url)
            for url in sorted(server_removed):
                if url in queued_added:
                    continue
                feed = self.db.get_feed_by_url(url)
                if feed is not None and feed.state == FEED_SUBSCRIBED:
                    removed_ids.append(feed.id)
        for feed_id in removed_ids:
            # One by one, as this deletes files too: after a logout, the others stay. The server already knows, so no
            # 'remove' goes back into the sync queue.
            with self._writing(provider):
                self.library.unsubscribe([feed_id], sync=False)
        if last == 0:
            queued_added = list(dict.fromkeys(queued_added + local))
        queued_added = [u for u in queued_added if u not in server_added]
        queued_removed = [u for u in queued_removed if u not in server_removed]
        if queued_added or queued_removed:
            new_timestamp = provider.upload_subscription_changes(queued_added, queued_removed) or new_timestamp
        with self._writing(provider):
            self.db.sync_remove([row_id for row_id, _p in pending])
            self._keep(provider, sync_last_subscriptions=new_timestamp)
        if new_feeds or removed_ids:
            bus.emit("feeds-changed", None)
        return new_feeds

    # -- episode actions ---------------------------------------------------------

    def _sync_actions(self, provider):
        last = int(self.settings.get("sync_last_actions") or 0)
        self.status(_("Downloading episode changes…"))
        changes = self._pull(provider, last)
        new_timestamp = changes.timestamp
        everything = []

        def all_actions():
            # Everything the server knows, not only what is new; fetched once per run.
            if not everything:
                everything.extend(provider.get_episode_actions(0).actions if last else changes.actions)
            return everything

        if int(self.settings.get("history_repair") or 0) < HISTORY_REPAIR:
            self._repair_history(provider, all_actions())
        # The first time, everything the server knows: what other devices have downloaded right now.
        initial = not self.settings.get("remote_downloads_ready")
        newly = self._track_downloads(provider, all_actions() if initial else changes.actions)
        if self.settings.get("sync_mirror_downloads"):
            if not self.settings.get("mirror_downloads_ready"):
                # Just switched on: what is downloaded elsewhere right now, not only what is new.
                self._download_here(provider, self.db.remote_downloads())
                self._keep(provider, mirror_downloads_ready=True)
            elif not initial:
                self._download_here(provider, newly)
        self.status(_("Uploading episode changes…"))
        played = []
        if last == 0:
            self.status(_("Uploading played status…"))
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
            for episode in self.db.get_episodes(("played", "subscribed", "has_media")):
                if episode.feed_url.startswith(LOCAL_PREFIX):
                    continue
                seconds = episode.duration // 1000
                action = sendable({"podcast": episode.feed_url, "episode": episode.media_url, "action": "play",
                                   "timestamp": stamp, "started": seconds, "position": seconds, "total": seconds})
                if action is None:
                    continue
                if episode.guid:
                    action["guid"] = episode.guid
                played.append(action)
        uploaded = self._upload_actions(provider, played)
        self._keep(provider, sync_last_actions=uploaded or new_timestamp)

    def _upload_actions(self, provider, extra=()):
        """Upload the actions waiting here (plus extra ones). Returns the server's time, or None when there was
        nothing to upload."""
        pending = self.db.sync_pending("action")
        # Play actions that another device's newer one has overtaken meanwhile would only set it back: the server
        # keeps the last one uploaded, not the newest.
        seen = self.db.sync_seen(k for _id, payload in pending for k in seen_keys(payload))
        stale = [row_id for row_id, payload in pending if str(payload.get("action", "")).lower() == "play"
                 and epoch(payload.get("timestamp")) < max((sane(seen.get(k, 0)) for k in seen_keys(payload)),
                                                           default=0)]
        queued = [action for action in (sendable(payload) for row_id, payload in pending if row_id not in stale)
                  if action is not None] + list(extra)
        timestamp = None
        if queued:
            timestamp = provider.upload_episode_actions(queued)
        with self._writing(provider):
            # Asked for again on later syncs (they look back a while); they are this computer's own.
            self.db.mark_sync_seen([(key, epoch(a.get("timestamp"))) for a in queued for key in seen_keys(a)
                                    if str(a.get("action", "")).lower() == "play"]
                                   + [(f"download:{a.get('episode')}", epoch(a.get("timestamp"))) for a in queued
                                      if str(a.get("action", "")).lower() in ("download", "delete")])
            self.db.sync_remove([row_id for row_id, _p in pending])
        return timestamp

    def push(self, timeout=30):
        """Upload what was played here right away, after pausing and when quitting. A phone asks only for actions
        newer than its own last sync, so a position that reaches the server after that would never get there.
        Nothing is downloaded. Returns True when nothing is left waiting."""
        if not self.db.sync_pending("action"):
            return True
        if not self._lock.acquire(timeout=timeout):
            return False  # a sync still running; it or the next one uploads them
        try:
            provider = self.provider()
            if provider is None:
                return False
            provider.timeout = timeout
            self._upload_actions(provider)
            return True
        except AccountChanged:
            return False
        except Exception as error:  # offline, say: the next sync uploads them
            if not isinstance(error, EXPECTED_ERRORS):
                traceback.print_exc()
            return False
        finally:
            self._lock.release()

    def _pull(self, provider, last, follow=True):
        """Download remote actions and apply them; with follow, the player picks up the episode another device
        played last. Servers are asked a while back: they go by when an action happened, and a phone uploads
        late when it waits for Wi-Fi."""
        since = max(0, last - provider.actions_overlap) if last else 0
        changes = provider.get_episode_actions(since)
        # Before anything is applied. A time from the future (see sane) would mean that nothing is followed any more.
        activity = self.db.scalar("SELECT MAX(last_played) FROM episodes WHERE last_played <= ?",
                                  ((now_s() + DAY) * 1000,), 0)
        applied = self._apply_remote(provider, changes.actions)
        if follow:
            self._follow(provider, applied, activity)
        return changes

    def _plays_by_episode(self, remote):
        plays = {}
        for action in remote:
            if str(action.get("action", "")).lower() == "play" and action.get("episode"):
                plays.setdefault((action.get("podcast"), action["episode"]), []).append(action)
        return plays

    def _plays_here(self):
        player = self.library.player
        return player is not None and player.plays_here()

    def _apply_remote(self, provider, remote):
        """AntennaPod's processEpisodeActions, plus the history and the time last heard. Actions applied before
        and ones older than listening here are left out. Returns what was applied:
        (episode id, action time, position in ms, kind 'heard', 'finished' or 'marked') per episode."""
        smart = int(self.settings.get("smart_mark_played_secs") or 0) * 1000
        plays = self._plays_by_episode(remote)
        current = self.library.current_episode_id()
        playing = self._plays_here()
        changed, dequeue, applied, marks = set(), [], [], []
        with self._writing(provider) as conn:
            actions = newest_actions(remote, [payload for _id, payload in self.db.sync_pending("action")])
            seen = self.db.sync_seen(k for action in actions for key in seen_keys(action)
                                     for k in (key, "ahead:" + key))
            for action in actions:
                when, keys = epoch(action.get("timestamp")), seen_keys(action)
                if when and not sane(when):
                    # From a device whose clock is ahead: it counts once, as of now. The server keeps returning it, so
                    # it is recognized by its time. (Up to 0.1.5 that was remembered like any other.)
                    if any(seen.get(k) == when for key in keys for k in (key, "ahead:" + key)):
                        continue
                    keys, when, ahead = [], now_s(), [("ahead:" + key, when) for key in keys]
                else:
                    ahead = []
                if when and max((sane(seen.get(k, 0)) for k in keys), default=0) >= when:
                    continue  # applied before, or uploaded from here
                episode = self.db.find_episode_for_sync(action.get("guid"), action.get("episode"),
                                                        action.get("podcast"))
                if episode is None or not episode.media_url:
                    continue
                if episode.id == current and playing:
                    continue  # playing here: this computer is ahead and uploads when it pauses
                heard_here = episode.last_played if sane(episode.last_played // 1000) else 0
                if heard_here > when * 1000:
                    continue  # heard here since then (or it does not say when)
                position, total = _seconds(action.get("position", -1)), _seconds(action.get("total", -1))
                if position is None or total is None:
                    continue
                position = max(0, position) * 1000
                values = {"position": position}
                duration = episode.duration or (total * 1000 if total > 0 else 0)
                heard, marked = listening_times(plays.get((action.get("podcast"), action["episode"]), []))
                if heard:
                    values["last_played"] = max(heard_here, heard * 1000)
                if position > 0 and episode.state == NEW:
                    values["state"] = UNPLAYED
                kind = "marked" if is_mark(action) else "heard"
                if duration > 0 and position >= duration - smart:
                    values.update(state=PLAYED, position=0)
                    dequeue.append(episode.id)
                    kind = "finished" if kind == "heard" else kind
                values["completed_at"] = history_time(episode, heard, marked)
                if not episode.duration and duration:
                    values["duration"] = duration
                self.db.update_episode(episode.id, conn=conn, **values)
                marks += [(key, when) for key in keys] + ahead
                changed.add(episode.id)
                applied.append((episode.id, when, values["position"], kind))
            if dequeue:
                conn.execute(f"DELETE FROM queue WHERE episode_id IN ({','.join('?' * len(dequeue))})", dequeue)
            self.db.mark_sync_seen(marks, conn=conn)
        if changed:
            bus.emit("episodes-changed", changed)
            bus.emit("feeds-changed", None)
            if dequeue:
                bus.emit("queue-changed")
        for episode_id, _when, position, kind in applied:
            if episode_id == current:
                # The player has this episode loaded, paused: it moves to the other device's position.
                self._move_player(provider, self.library.player.adopt_remote, episode_id, position, kind)
        return applied

    def _follow(self, provider, applied, activity):
        """The episode another device played last, if that was after anything was heard here and it is not
        finished: the player gets it ready at that position (a running playback here is never interrupted)."""
        if not self.settings.get("sync_follow_playback"):
            return
        unfinished = [a for a in applied if a[3] == "heard" and a[1] * 1000 > activity]
        if not unfinished:
            return
        episode_id = max(unfinished, key=lambda a: a[1])[0]
        if episode_id == self.library.current_episode_id():
            return  # already loaded; _apply_remote moved it
        if self.library.player is not None:
            self._move_player(provider, self.library.player.follow_remote, episode_id)
            return
        with self._writing(provider):
            # Without a window (the background refresh): omaPOD starts with it.
            self.db.set_meta("current_episode", episode_id)

    def _repair_history(self, provider, remote):
        """Once: the history follows when episodes were last heard. omaPOD 0.1 put episodes finished elsewhere
        into the history at the time of the sync, could not read the times Nextcloud sends, and left out
        everything not heard to the end."""
        changed = set()
        with self._writing(provider) as conn:
            for (podcast, url), actions in self._plays_by_episode(remote).items():
                guid = next((a.get("guid") for a in actions if a.get("guid")), None)
                episode = self.db.find_episode_for_sync(guid, url, podcast)
                if episode is None:
                    continue
                heard, marked = listening_times(actions)
                heard_here = sane(episode.last_played // 1000)
                if heard or heard_here:
                    when = max(heard, heard_here)
                elif marked:
                    # Only ever marked as played: the earliest time is closest to when it was heard. An entry an
                    # older omaPOD made at sync time is later than that.
                    when = min(t for t in (sane(episode.completed_at), marked) if t)
                else:
                    continue
                values = {}
                if when != episode.completed_at:
                    values["completed_at"] = when
                if heard > heard_here:
                    values["last_played"] = heard * 1000
                if values:
                    self.db.update_episode(episode.id, conn=conn, **values)
                    changed.add(episode.id)
            # Heard here but not to the end: AntennaPod's history has these too.
            rows = conn.execute("SELECT id FROM episodes WHERE completed_at = 0 AND last_played > 0").fetchall()
            conn.execute("UPDATE episodes SET completed_at = last_played / 1000 WHERE completed_at = 0 "
                         "AND last_played > 0")
            changed.update(row[0] for row in rows)
            self._keep(provider, history_repair=HISTORY_REPAIR)
        if changed:
            bus.emit("episodes-changed", changed)

    # -- downloads made on other devices ---------------------------------------

    def _track_downloads(self, provider, remote):
        """Remember what other devices downloaded or deleted again (their newest action per episode) for the list
        on the Downloads page. Returns (media address, guid) of what turned up as downloaded elsewhere."""
        own_device = getattr(provider, "device_id", "")
        latest = {}
        for action in remote:
            kind = str(action.get("action", "")).lower()
            if kind not in ("download", "delete") or not action.get("episode"):
                continue
            if own_device and action.get("device") == own_device:
                continue  # gpodder.net says which device; Nextcloud does not
            # With no time to go by, or that of a clock that is ahead, it is older than whatever else is known.
            when = sane(epoch(action.get("timestamp"))) or 1
            current = latest.get(action["episode"])
            if current is None or when >= current[0]:
                latest[action["episode"]] = (when, kind, action)
        rows, newly = [], []
        with self._writing(provider):
            known = {episode: (state, sane(when)) for episode, (state, when) in
                     self.db.remote_download_states(latest).items()}
            for episode, (when, kind, action) in latest.items():
                downloaded, since = known.get(episode, (None, -1))
                if when < since or (when == since and downloaded == (kind == "download")):
                    continue  # known already (sync asks a while back)
                rows.append((episode, action.get("guid"), kind == "download", when))
                if kind == "download":
                    newly.append((episode, action.get("guid")))
            self.db.set_remote_downloads(rows)
            if latest:
                # GPodder Sync up to 3.18 throws download reports away; now they arrive.
                self._keep(provider, remote_downloads_seen=True)
            self._keep(provider, remote_downloads_ready=True)
        if rows:
            bus.emit("downloads-changed")
        return newly

    def _download_here(self, provider, entries):
        """Download what another device downloaded, unless it is played (the setting is on)."""
        ids = []
        for episode_url, guid in entries:
            episode = self.db.find_episode_for_sync(guid, episode_url)
            if (episode is None or episode.is_downloaded or episode.is_played or episode.is_local
                    or episode.feed_state != FEED_SUBSCRIBED):
                continue
            ids.append(episode.id)
        with self._writing(provider):
            count = self.library.download(ids, manual=False) if ids else 0
        if count:
            bus.emit("message", ngettext("Downloading {n} episode from your other devices",
                                         "Downloading {n} episodes from your other devices", count).format(n=count),
                     "info")

    # -- queue and favorites, shared between omaPOD computers -------------------

    def _queue_entries(self):
        return shared_entries(self.db.get_queue())

    def _on_queue_changed(self):
        if not self.settings.get("sync_queue_favorites"):
            return
        with self.db.tx():  # not while the login changes (set_account)
            if not self.settings.get("sync_provider") or (
                    shared_hash(self._queue_entries()) == self.settings.get("queue_sync_local")):
                return
            self.settings.set("queue_sync_changed", now_ms())
        bus.emit("sync-requested")

    def _with_own(self, ids):
        """The queue another computer shared, with the episodes that cannot be shared (those of a folder on this
        computer) where they were here: after the one they followed."""
        ids, queue = list(ids), self.db.get_queue()
        for place, episode in enumerate(queue):
            if shared_entry(episode) is None and episode.id not in ids:
                before = queue[place - 1].id if place else None
                ids.insert(ids.index(before) + 1 if before in ids else min(place, len(ids)), episode.id)
        return ids

    def _resolve(self, items, refresh=False):
        """Local episode ids for shared entries. With refresh, podcasts with episodes missing here are
        refreshed first (episodes published after this computer's last refresh)."""

        def lookup():
            ids, missing = [], set()
            for item in items:
                episode = self.db.find_episode_for_sync(item.get("guid"), item.get("episode"), item.get("podcast"))
                if episode is not None:
                    ids.append(episode.id)
                    continue
                feed = self.db.get_feed_by_url(item.get("podcast") or "")
                if feed is not None and feed.state == FEED_SUBSCRIBED:
                    missing.add(feed.id)
            return ids, missing

        ids, missing = lookup()
        if missing and refresh:
            self.library.refresh_all(feed_ids=sorted(missing), force=True)
            ids, _missing = lookup()
        return list(dict.fromkeys(ids))

    def _sync_queue(self, provider):
        """The queue has an order, so the newer change wins as a whole. Joining keeps both queues."""
        remote, etag = provider.get_shared("queue.json")
        local = self._queue_entries()
        shared, as_sent = received_entries(remote)
        modified, incoming = now_ms(), False
        if shared is None:
            result = local
        elif not self.settings.get("queue_sync_base"):
            known = {shared_key(i) for i in shared}
            result, incoming = shared + [i for i in local if shared_key(i) not in known], True
        else:
            local_changed = shared_hash(local) != self.settings.get("queue_sync_local")
            remote_changed = shared_hash(shared) != self.settings.get("queue_sync_base")
            local_time = _int(self.settings.get("queue_sync_changed"))
            if local_changed and not (remote_changed and _int(remote.get("modified")) > local_time):
                result, modified = local, local_time or modified
            else:
                result, incoming = shared, remote_changed
        here = shared_hash(local)
        if shared_hash(result) != here:
            ids = self._resolve(result, refresh=incoming)
            with self._writing(provider):
                if shared_hash(self._queue_entries()) != here:
                    return  # changed here meanwhile (podcasts may have been refreshed): the next run settles it
                ids = self._with_own(ids)
                replaced = ids != self.db.queue_ids()
                if replaced:
                    self.library.replace_queue(ids)
                here = shared_hash(self._queue_entries())
            if replaced:
                self.library.download_queued()
        if shared is None or not as_sent or shared_hash(result) != shared_hash(shared):
            data = {"version": 1, "modified": modified, "device": default_device_id(), "episodes": result}
            if provider.put_shared("queue.json", data, etag) is None:
                return  # another computer wrote in between; the next run settles it
        # Not the queue as it is by now: what was changed here during the upload has not been shared yet.
        self._keep(provider, queue_sync_base=shared_hash(result), queue_sync_local=here)

    def _sync_favorites(self, provider):
        """Favorites are a set: what either side added or removed since the last sync wins, nothing is lost."""
        def favorites():
            """{episode id: shared entry} of the favorites that can be shared."""
            entries = ((episode.id, shared_entry(episode)) for episode in self.db.get_episodes(("favorite",)))
            return {episode_id: entry for episode_id, entry in entries if entry is not None}

        def remembered(name):
            # What the last sync saw, with addresses as they are kept now (an earlier version kept logins in them).
            keys = self.settings.get(name)
            return {tuple(plain_address(str(part)) for part in key) for key in keys
                    if isinstance(key, (list, tuple)) and len(key) == 2} if isinstance(keys, list) else set()

        remote, etag = provider.get_shared("favorites.json")
        local_items = {shared_key(entry): entry for entry in favorites().values()}
        shared, as_sent = received_entries(remote)
        shared_items = {shared_key(i): i for i in shared} if shared is not None else None
        before, local_before = remembered("favorites_sync_base"), remembered("favorites_sync_local")
        current = set(shared_items) if shared_items is not None else before
        added, removed = set(local_items) - local_before, local_before - set(local_items)
        result = (current | added) - removed
        items = {**local_items, **(shared_items or {})}
        result_items = [items[k] if k in items else {"podcast": k[0], "episode": k[1]} for k in sorted(result)]
        wanted = set(self._resolve(result_items, refresh=bool(current - before)))
        with self._writing(provider):
            mine = favorites()  # only what can be shared: another favorite is not one the others took back
            if {shared_key(entry) for entry in mine.values()} != set(local_items):
                return  # changed here meanwhile (podcasts may have been refreshed): the next run settles it
            if wanted - set(mine):
                self.library.set_favorite(sorted(wanted - set(mine)), True, sync=False)
            if set(mine) - wanted:
                self.library.set_favorite(sorted(set(mine) - wanted), False, sync=False)
            here = sorted(list(shared_key(entry)) for entry in favorites().values())
        if shared_items is None or not as_sent or result != set(shared_items):
            data = {"version": 1, "modified": now_ms(), "device": default_device_id(), "episodes": result_items}
            if provider.put_shared("favorites.json", data, etag) is None:
                return
        # As with the queue: not the favorites as they are by now.
        self._keep(provider, favorites_sync_base=[list(k) for k in sorted(result)], favorites_sync_local=here)
