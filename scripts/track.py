"""
YouTube channel tracker.

Runs on a schedule (see .github/workflows/track.yml). Each run:
  1. Resolves every channel in channels.yaml (a pasted URL, or a raw channel ID)
     to its real channel ID, caching the lookup so it only happens once per channel.
  2. Pulls recent uploads for each channel (YouTube Data API).
  3. Records a views snapshot for every video still inside the active tracking window.
  4. Compares each video's current view count to the median view count of similarly-
     timed videos on the same channel (nearest by publish date, whichever side) ->
     flags outliers.
  5. Writes docs/data.json, the file the static dashboard (docs/index.html) reads.
  6. If any video newly crossed the outlier threshold since the last run, batches
     them into one Claude API call for a pattern digest, then sends a Telegram alert.

All secrets are read from environment variables (set as GitHub Actions secrets).
Nothing here runs API calls at import time, so it's safe to read even before you've
filled in real keys.
"""

import os
import re
import json
import sqlite3
import statistics
import sys
import threading
import time
import datetime
from urllib.parse import urlparse

# When stdout isn't a terminal - exactly the case for a GitHub Actions log - Python
# switches from line-buffered to fully block-buffered output: print() calls get held in
# an internal buffer and only actually reach the log in occasional large chunks, not as
# they happen. Every progress line added to this script (per-channel status, slow-call
# warnings, timeouts) was always subject to this - a run that's genuinely still working
# could sit with nothing new visible in the log for a long time, looking indistinguishable
# from one that's actually frozen. This forces every print() to flush immediately instead,
# so what you see in the Actions log is always exactly what's happening right now.
try:
    sys.stdout.reconfigure(line_buffering=True)
except Exception:
    pass

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
import yaml

YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "PLACEHOLDER_YOUTUBE_API_KEY")
ANTHROPIC_API_KEY = os.environ.get("ANTHROPIC_API_KEY", "PLACEHOLDER_ANTHROPIC_API_KEY")
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "PLACEHOLDER_TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "PLACEHOLDER_TELEGRAM_CHAT_ID")

# --- tunables -----------------------------------------------------------
# There is no age cutoff by default - every video a channel has ever uploaded
# stays tracked and gets its view count refreshed every run. Set a per-channel
# 'since: YYYY-MM-DD' in channels.yaml if you want to limit a specific channel
# to only its videos from that date forward instead of its full history.
OUTLIER_THRESHOLD = 1.5       # current views must beat this multiple of the channel baseline
MIN_BASELINE_SAMPLES = 4      # need at least this many comparable videos to trust a baseline
TRAILING_COMPARISON_VIDEOS = 15  # baseline = median CURRENT VIEW COUNT of the N other videos on
                                  # this channel whose publish date is closest to this video's -
                                  # whichever direction is nearer (published just before it, or
                                  # just after), not a fixed window. This used to compare
                                  # velocity (views per day since upload) instead of raw views,
                                  # which sounds more "fair" but backfires badly: every video's
                                  # velocity decays hard over its own first day or two (an early
                                  # burst from subscriber notifications and the algorithm testing
                                  # it), so a video's still-elevated early velocity was constantly
                                  # getting compared against other videos' already-settled,
                                  # decayed velocity - making almost every recent upload look like
                                  # a huge outlier, on every channel, regardless of upload
                                  # cadence. Comparing raw view counts instead sidesteps that
                                  # entirely: a video's total views so far is just compared to
                                  # what similarly-timed videos on the same channel have racked up
                                  # - no rate, no decay curve, nothing that spikes in the first
                                  # few hours and fades. The tradeoff is that a brand-new video
                                  # won't clear the bar purely because it opened fast; it needs to
                                  # have genuinely out-accumulated its peers by the time it's
                                  # checked, which can still happen within hours for something
                                  # that's really taking off.
EXCLUDE_SHORTS = True          # Shorts are identified by duration and skipped entirely -
SHORTS_MAX_SECONDS = 180        # not stored, not shown, not counted in the outlier baseline.
                                 # YouTube's own Shorts limit is 3 minutes; drop to 60 if you
                                 # want the older, stricter definition.
CLAUDE_MODEL = "claude-sonnet-4-5"
MAX_PAGES_PER_CHANNEL = 200   # hard circuit breaker: 200 pages = 10,000 videos. A channel
                              # that can't finish paging through its backlog within that cap
                              # just gets its most recent 10,000 videos captured (still saved -
                              # nothing's lost) and the run moves on; anything further back in
                              # that channel's history is left untracked rather than ever again
                              # blocking every other channel, or the whole job, indefinitely.
                              # Fine for outlier detection, which only cares about recent
                              # activity anyway.
PER_CHANNEL_TIMEOUT_SECONDS = 20  # Hard ceiling on how long we'll wait for a single
                                   # channel's network step before giving up on it and moving
                                   # on. This used to be enforced with a SIGALRM-based
                                   # interrupt, which turned out not to be reliable here - a
                                   # signal has to wait for Python to get control back before
                                   # it can run, and some blocking C-level calls (DNS
                                   # resolution being the classic case) don't hand control
                                   # back until they're done, so the alarm just... didn't fire
                                   # on the exact thing it was meant to catch. This version
                                   # doesn't try to interrupt the stuck call at all - it runs
                                   # it in a background thread and simply stops waiting after
                                   # the timeout, abandoning that thread (it may finish on its
                                   # own later, harmlessly, with nothing left reading its
                                   # result). That's reliable regardless of what the call is
                                   # stuck doing, because it never depends on the stuck code
                                   # cooperating.
SNAPSHOT_RETENTION_DAYS = 30  # How far back the raw snapshots history log is kept. This
                              # table is the only thing in the database that grows without
                              # bound (it gets a new row per video per run, forever), and it's
                              # what pushed data/tracker.db over GitHub's 100MB file-size limit
                              # once. The current-state used for outlier detection lives in
                              # latest_snapshot instead and is NOT affected by this - only the
                              # "as-of filming" history lookup can't see further back than this
                              # many days. Raise it if you want more history and are watching
                              # the database size; lower it if the db is creeping up again.
# -------------------------------------------------------------------------


class ChannelTimedOut(Exception):
    pass


def run_with_hard_timeout(fn, *args, timeout=PER_CHANNEL_TIMEOUT_SECONDS, **kwargs):
    """Runs fn(*args, **kwargs) on a fresh background thread and waits up to
    `timeout` seconds for a result. If it doesn't come back in time, raises
    ChannelTimedOut immediately and stops waiting - the thread is marked daemon,
    so it's free to keep running (or never finish) in the background without
    blocking anything else, including the script's own normal exit at the end of
    the run; nothing here ever looks at its result either way.

    A fresh thread per call (rather than one shared worker pool) matters: if we
    reused a single worker and abandoned a stuck call on it, the next channel's
    call would queue up behind that still-stuck thread and have no chance to run
    at all, let alone finish within its own timeout - turning one stuck channel
    into every channel after it failing instantly too.

    Only ever call this around pure network/API code with no database access - an
    abandoned call that later tried to write to the shared sqlite connection from
    this background thread, after the main loop has moved on to a different
    channel, would be a real correctness problem. Everything that touches `conn`
    stays in the main thread, after this returns successfully."""
    box = {}

    def _runner():
        try:
            box["value"] = fn(*args, **kwargs)
        except Exception as e:  # noqa: BLE001 - re-raised on the calling thread below
            box["error"] = e

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join(timeout=timeout)
    if t.is_alive():
        raise ChannelTimedOut(
            f"took longer than {timeout}s without a response - something below our own "
            f"HTTP timeout is stuck (most likely DNS, or Google throttling this API key)"
        )
    if "error" in box:
        raise box["error"]
    return box.get("value")


ROOT = os.path.join(os.path.dirname(__file__), "..")
DB_PATH = os.path.join(ROOT, "data", "tracker.db")
DATA_JSON_PATH = os.path.join(ROOT, "docs", "data.json")
CHANNELS_YAML = os.path.join(ROOT, "channels.yaml")

YT_API = "https://www.googleapis.com/youtube/v3"

TRAILING_SEGMENTS = ("videos", "about", "featured", "playlists", "community", "streams", "shorts")

# A plain requests.get() opens a brand-new TCP+TLS connection to googleapis.com for every
# single call. A Session reuses a warm connection across calls on the SAME thread instead,
# and its Retry adapter automatically retries a handful of times (with a short backoff) on a
# dropped connection or a transient 5xx/429 from Google. This used to be one Session shared
# by every call, including the background threads that run_with_hard_timeout() spins up and
# sometimes abandons - and that was a real bug: requests.Session is documented as NOT safe
# for concurrent use from multiple threads, so an abandoned-but-still-running thread could
# end up contending on the exact same connection pool as whatever channel's thread runs
# next, with no guarantee that goes well. Each thread now gets its own Session (threading.
# local below), so an abandoned thread's connection is fully isolated and can never affect
# a later, healthy call - at the cost of losing connection reuse *across* channels, which is
# a trivial price next to "the whole run can wedge itself solid."
_thread_local = threading.local()


def _get_session():
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        retry = Retry(total=3, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503, 504], allowed_methods=["GET"])
        adapter = HTTPAdapter(max_retries=retry, pool_connections=4, pool_maxsize=4)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        _thread_local.session = session
    return session


def init_db(conn):
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS channels (
            channel_id TEXT PRIMARY KEY,
            name TEXT,
            niche TEXT,
            uploads_playlist_id TEXT
        );
        CREATE TABLE IF NOT EXISTS videos (
            video_id TEXT PRIMARY KEY,
            channel_id TEXT,
            title TEXT,
            published_at TEXT,
            thumbnail_url TEXT
        );
        CREATE TABLE IF NOT EXISTS snapshots (
            video_id TEXT,
            checked_at TEXT,
            view_count INTEGER,
            days_since_upload REAL,
            velocity REAL
        );
        CREATE TABLE IF NOT EXISTS outlier_state (
            video_id TEXT PRIMARY KEY,
            is_outlier INTEGER DEFAULT 0,
            first_flagged_at TEXT
        );
        CREATE TABLE IF NOT EXISTS channel_lookup (
            ref TEXT PRIMARY KEY,
            channel_id TEXT,
            resolved_name TEXT
        );
        CREATE TABLE IF NOT EXISTS latest_snapshot (
            video_id TEXT PRIMARY KEY,
            channel_id TEXT,
            view_count INTEGER,
            days_since_upload REAL,
            checked_at TEXT
        );
        """
    )
    conn.commit()
    _ensure_column(conn, "videos", "is_short", "INTEGER DEFAULT 0")
    _ensure_column(conn, "videos", "duration_seconds", "INTEGER")
    conn.commit()
    # compute_baseline() used to query the full snapshots log directly, once per
    # non-Short video every run (roughly 13,000 times) - and that table has no natural
    # cap, growing by one row per tracked video EVERY run forever (over 1.4 million rows
    # at the time this was added). Measured directly against the real production
    # database: ~1.6s per query against that unindexed, ever-growing table - roughly 6
    # HOURS total for a full run just on this one step (not any network call - this is
    # almost certainly what the original multi-hour hangs actually were).
    #
    # The first fix tried was just adding an index to snapshots. That works (~0.3ms per
    # query) but has its own real cost: indexing a 1.4-million-row table that only ever
    # grows added about 60MB to the committed database file, which is exactly what then
    # made data/tracker.db exceed GitHub's 100MB per-file hard limit and get its commit
    # rejected outright.
    #
    # latest_snapshot instead holds exactly one row per video - its current snapshot,
    # overwritten in place every run rather than appended to - so it never grows past
    # the number of videos being tracked. compute_baseline() only ever needed "this
    # video's current standing compared to its similarly-timed siblings", never the
    # full history (the full snapshots log is untouched and still serves that - it's
    # what the as-of filming feature reads from), so there was never a need to query
    # the big table for this at all. Net result: faster than even the indexed version
    # (~0.01ms/query) and the database barely grows (one small indexed table over
    # ~40,000 videos, not an index over 1.4 million+ history rows).
    conn.execute("CREATE INDEX IF NOT EXISTS idx_latest_snapshot_channel ON latest_snapshot(channel_id)")
    conn.commit()
    # One-time backfill for a database that already has history in `snapshots` but
    # hasn't been through a run with this table yet - populates it from each video's
    # most recent existing snapshot, exactly once (if it's already populated, or there's
    # no history yet, this is a cheap no-op).
    already_backfilled = conn.execute("SELECT 1 FROM latest_snapshot LIMIT 1").fetchone()
    has_history = conn.execute("SELECT 1 FROM snapshots LIMIT 1").fetchone()
    if not already_backfilled and has_history:
        print("First run with latest_snapshot - backfilling it from existing snapshot history once...")
        backfill_start = time.time()
        conn.execute(
            """
            INSERT INTO latest_snapshot (video_id, channel_id, view_count, days_since_upload, checked_at)
            SELECT s.video_id, v.channel_id, s.view_count, s.days_since_upload, s.checked_at
            FROM snapshots s
            JOIN videos v ON v.video_id = s.video_id
            JOIN (SELECT video_id, MAX(checked_at) AS mc FROM snapshots GROUP BY video_id) latest
              ON latest.video_id = s.video_id AND latest.mc = s.checked_at
            WHERE v.is_short = 0
            """
        )
        conn.commit()
        print(f"Backfill done in {time.time() - backfill_start:.1f}s")


def _ensure_column(conn, table, column, coltype):
    """Adds a column to an existing table if it's not already there - lets an
    older tracker.db (from before this column existed) upgrade in place instead
    of needing to be recreated."""
    cols = [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {coltype}")


DURATION_RE = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")


def parse_duration_seconds(iso_duration):
    if not iso_duration:
        return None
    m = DURATION_RE.match(iso_duration)
    if not m:
        return None
    h, mnt, s = (int(x) if x else 0 for x in m.groups())
    return h * 3600 + mnt * 60 + s


def load_channel_entries():
    with open(CHANNELS_YAML) as f:
        cfg = yaml.safe_load(f) or {}
    return cfg.get("channels", []) or []


def channel_tags(entry):
    """A channel can be grouped under more than one tag now (e.g. both "hairloss"
    and "competitors"), via 'tags: [a, b]' in channels.yaml. The old single
    'niche: x' field still works exactly as before - it's just treated as a
    one-item tag list - so nothing already in channels.yaml needs to change.
    If a channel somehow has both, they're merged (deduped, order preserved).
    Falls back to a single "uncategorized" tag if neither is set."""
    tags = []
    for t in entry.get("tags") or []:
        t = str(t).strip()
        if t and t not in tags:
            tags.append(t)
    niche = entry.get("niche")
    if niche:
        niche = str(niche).strip()
        if niche and niche not in tags:
            tags.append(niche)
    return tags or ["uncategorized"]


def yt_get(path, params):
    params = {**params, "key": YOUTUBE_API_KEY}
    start = time.time()
    r = _get_session().get(f"{YT_API}/{path}", params=params, timeout=30)
    elapsed = time.time() - start
    if elapsed > 5:
        # A normal call to this API takes well under a second. If one is taking
        # several seconds (but still under the 30s timeout, so it never raises
        # an error), that's invisible anywhere else - it just looks like the
        # whole run is frozen for however long this keeps happening. Surfacing
        # it here is what makes "slow" distinguishable from "stuck".
        print(f"    (slow API call: {path} took {elapsed:.1f}s)")
    r.raise_for_status()
    return r.json()


def parse_channel_ref(entry):
    """Figure out what kind of reference an entry gives us: a raw channel ID,
    an @handle, or a legacy /c/ or /user/ vanity name."""
    if entry.get("id"):
        return {"type": "id", "value": entry["id"]}

    url = (entry.get("url") or "").strip()
    if not url:
        return None

    path = urlparse(url).path if "://" in url else url
    parts = [p for p in path.strip("/").split("/") if p]
    if parts and parts[-1].lower() in TRAILING_SEGMENTS:
        parts = parts[:-1]
    if not parts:
        return None

    first = parts[0]
    if first == "channel" and len(parts) > 1:
        return {"type": "id", "value": parts[1]}
    if first.startswith("@"):
        return {"type": "handle", "value": first}
    if first in ("c", "user") and len(parts) > 1:
        return {"type": "legacy", "value": parts[1]}
    # bare handle with no leading @ and no slash, e.g. someone pasted just "BlackMensBeard"
    if len(parts) == 1:
        return {"type": "handle", "value": "@" + first.lstrip("@")}
    return None


def resolve_channel_id(conn, ref):
    """Resolve a parsed reference to (channel_id, display_name), using a cached
    lookup table so each channel only costs API quota once, ever."""
    cache_key = f"{ref['type']}:{ref['value']}"
    row = conn.execute(
        "SELECT channel_id, resolved_name FROM channel_lookup WHERE ref=?", (cache_key,)
    ).fetchone()
    if row and row[0]:
        return row[0], row[1]

    channel_id, name = None, None

    if ref["type"] == "id":
        channel_id = ref["value"]
        data = run_with_hard_timeout(yt_get, "channels", {"part": "snippet", "id": channel_id})
        items = data.get("items", [])
        if items:
            name = items[0]["snippet"]["title"]

    elif ref["type"] == "handle":
        data = run_with_hard_timeout(yt_get, "channels", {"part": "snippet", "forHandle": ref["value"]})
        items = data.get("items", [])
        if items:
            channel_id = items[0]["id"]
            name = items[0]["snippet"]["title"]

    elif ref["type"] == "legacy":
        data = run_with_hard_timeout(yt_get, "channels", {"part": "snippet", "forUsername": ref["value"]})
        items = data.get("items", [])
        if items:
            channel_id = items[0]["id"]
            name = items[0]["snippet"]["title"]
        else:
            # Old /c/ vanity URLs aren't always real "usernames" - fall back to a
            # search lookup. Costs more quota (100 units) so this only fires once
            # per channel, ever, thanks to the cache above.
            data = run_with_hard_timeout(
                yt_get, "search", {"part": "snippet", "q": ref["value"], "type": "channel", "maxResults": 1}
            )
            items = data.get("items", [])
            if items:
                channel_id = items[0]["snippet"]["channelId"]
                name = items[0]["snippet"]["title"]

    if channel_id:
        conn.execute(
            "INSERT OR REPLACE INTO channel_lookup (ref, channel_id, resolved_name) VALUES (?,?,?)",
            (cache_key, channel_id, name),
        )
        conn.commit()
    return channel_id, name


def ensure_uploads_playlist(conn, channel_id, name, tags):
    # The channels table's "niche" column is purely informational (nothing reads it
    # back for filtering - the dashboard's tag filter works off docs/data.json,
    # built fresh from channels.yaml every run), so multiple tags are just joined
    # into one readable string here.
    niche = ", ".join(tags)
    cur = conn.execute("SELECT uploads_playlist_id FROM channels WHERE channel_id=?", (channel_id,))
    row = cur.fetchone()
    if row and row[0]:
        conn.execute("UPDATE channels SET name=?, niche=? WHERE channel_id=?", (name, niche, channel_id))
        conn.commit()
        return row[0]
    data = run_with_hard_timeout(yt_get, "channels", {"part": "contentDetails", "id": channel_id})
    items = data.get("items", [])
    if not items:
        print(f"WARN: channel {channel_id} not found")
        return None
    uploads_id = items[0]["contentDetails"]["relatedPlaylists"]["uploads"]
    conn.execute(
        """INSERT INTO channels (channel_id, name, niche, uploads_playlist_id) VALUES (?,?,?,?)
           ON CONFLICT(channel_id) DO UPDATE SET
             name=excluded.name, niche=excluded.niche, uploads_playlist_id=excluded.uploads_playlist_id""",
        (channel_id, name, niche, uploads_id),
    )
    conn.commit()
    return uploads_id


def fetch_new_video_ids(uploads_playlist_id, known_ids, cutoff_iso=None, channel_label=""):
    """Pages through a channel's uploads (newest first) and returns only the
    video IDs we haven't already got in the database. Stops as soon as it hits
    a video we already know about - since uploads are newest-first, everything
    after that point is already known too, so there's no need to keep paging.
    This keeps ongoing runs cheap no matter how big a channel's back catalogue is.
    If cutoff_iso is set (from a channel's 'since' date), it also stops there.

    Prints a progress line for every page after the first. The common case
    (a channel we've already backfilled) only ever needs page 1, so this adds
    no noise there - it only shows up once a channel needs a second page,
    which is exactly the situation that used to look identical to a
    genuinely stuck run (no output at all, sometimes for hours) until it
    either finished or got killed. Now it prints as it goes instead."""
    new_ids = []
    page_token = None
    page_count = 0
    channel_start = time.time()
    while True:
        data = yt_get(
            "playlistItems",
            {"part": "contentDetails", "playlistId": uploads_playlist_id, "maxResults": 50, "pageToken": page_token},
        )
        page_count += 1
        stop = False
        for item in data.get("items", []):
            vid = item["contentDetails"]["videoId"]
            published_at = item["contentDetails"].get("videoPublishedAt")
            if vid in known_ids:
                stop = True
                break
            if cutoff_iso and published_at and published_at < cutoff_iso:
                stop = True
                break
            new_ids.append(vid)
        if page_count > 1:
            elapsed = time.time() - channel_start
            print(f"    ...{channel_label}: page {page_count}, {elapsed:.1f}s elapsed ({len(new_ids)} new videos found so far)")
        page_token = data.get("nextPageToken")
        if not page_token or stop:
            break
        if page_count >= MAX_PAGES_PER_CHANNEL:
            print(
                f"    WARN: {channel_label} hit the {MAX_PAGES_PER_CHANNEL}-page safety cap "
                f"({len(new_ids)} most recent videos captured) - stopping here for this run "
                f"instead of blocking every other channel behind it. Anything older than this "
                f"point in the channel's history won't get backfilled (the next run will see "
                f"these as already-known and stop at the same point again) - fine for outlier "
                f"tracking, which only ever needs recent activity, but worth knowing about."
            )
            break
    return new_ids


def get_known_video_ids(conn, channel_id):
    """Every video we've ever seen for this channel, Shorts included - used only to
    know where to stop paging through the channel's upload playlist."""
    rows = conn.execute("SELECT video_id FROM videos WHERE channel_id=?", (channel_id,)).fetchall()
    return {r[0] for r in rows}


def get_trackable_video_ids(conn, channel_id):
    """Known videos we still want to refresh stats for - excludes anything already
    identified as a Short, so we stop spending quota re-checking videos we don't
    display anywhere."""
    if not EXCLUDE_SHORTS:
        return get_known_video_ids(conn, channel_id)
    rows = conn.execute(
        "SELECT video_id FROM videos WHERE channel_id=? AND is_short=0", (channel_id,)
    ).fetchall()
    return {r[0] for r in rows}


def fetch_stats(video_ids):
    results = {}
    total_batches = (len(video_ids) + 49) // 50
    for batch_num, i in enumerate(range(0, len(video_ids), 50), start=1):
        batch = video_ids[i : i + 50]
        if not batch:
            continue
        try:
            data = run_with_hard_timeout(
                yt_get, "videos", {"part": "snippet,statistics,contentDetails", "id": ",".join(batch)}
            )
            for item in data.get("items", []):
                results[item["id"]] = item
        except Exception as e:
            # Same reasoning as the per-channel loop: one bad batch (a timeout, a
            # transient API error) should cost us just those ~50 videos' stats for
            # this run, never the whole run.
            print(f"WARN: stats batch {batch_num}/{total_batches} failed - {e}")
        if batch_num % 10 == 0 or batch_num == total_batches:
            print(f"  ...refreshed stats batch {batch_num}/{total_batches}")
    return results


def format_duration(seconds):
    """Formats a duration in seconds as YouTube itself does: M:SS under an hour,
    H:MM:SS at or above one. Returns None if we don't have a duration for this
    video (e.g. the API omitted contentDetails for it)."""
    if seconds is None:
        return None
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def parse_dt(s):
    return datetime.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=datetime.timezone.utc)


def upsert_video(conn, channel_id, vid, info, is_short, duration_seconds):
    snippet = info["snippet"]
    thumb = (snippet.get("thumbnails", {}).get("medium") or snippet.get("thumbnails", {}).get("default") or {}).get(
        "url", ""
    )
    # ON CONFLICT overwrites title/thumbnail_url/duration_seconds every run, so if a
    # creator renames a video or swaps its thumbnail after upload, the dashboard picks
    # that up on the very next run - nothing here is "set once at creation and forgotten".
    conn.execute(
        """INSERT INTO videos (video_id, channel_id, title, published_at, thumbnail_url, is_short, duration_seconds)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(video_id) DO UPDATE SET title=excluded.title, thumbnail_url=excluded.thumbnail_url,
             is_short=excluded.is_short, duration_seconds=excluded.duration_seconds""",
        (vid, channel_id, snippet.get("title", ""), snippet.get("publishedAt"), thumb, int(is_short), duration_seconds),
    )


def record_snapshot(conn, channel_id, vid, view_count, days_since_upload, now_iso):
    velocity = view_count / max(days_since_upload, 0.25)
    conn.execute(
        "INSERT INTO snapshots (video_id, checked_at, view_count, days_since_upload, velocity) VALUES (?,?,?,?,?)",
        (vid, now_iso, view_count, days_since_upload, velocity),
    )
    # Mirrors the same point-in-time snapshot into the compact "current state" table
    # compute_baseline() reads from - see init_db()'s comment on latest_snapshot for why
    # this exists separately from the full snapshots log above (which is untouched and
    # still the full history, used by the as-of filming feature).
    conn.execute(
        """INSERT INTO latest_snapshot (video_id, channel_id, view_count, days_since_upload, checked_at)
           VALUES (?,?,?,?,?)
           ON CONFLICT(video_id) DO UPDATE SET
             channel_id=excluded.channel_id, view_count=excluded.view_count,
             days_since_upload=excluded.days_since_upload, checked_at=excluded.checked_at""",
        (vid, channel_id, view_count, days_since_upload, now_iso),
    )
    return velocity


def prune_old_snapshots(conn, now):
    """Delete snapshots rows older than SNAPSHOT_RETENTION_DAYS and reclaim the freed disk
    space with VACUUM, so the database settles into a roughly constant size instead of
    growing forever. Only the historical snapshots log is touched - latest_snapshot (what
    outlier detection actually reads) is a separate, already-compact table and is
    untouched. Deleting old rows alone wouldn't shrink data/tracker.db: SQLite reuses the
    freed space internally but won't hand it back to the OS without VACUUM, which is why
    both steps are needed. Tested against a copy of the real production database: both
    steps together take well under a second even at ~1.4M rows, so running this every
    single run (not just occasionally) is cheap.
    """
    cutoff_iso = (now - datetime.timedelta(days=SNAPSHOT_RETENTION_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cur = conn.execute("DELETE FROM snapshots WHERE checked_at < ?", (cutoff_iso,))
    deleted = cur.rowcount
    conn.commit()
    if deleted:
        vacuum_start = time.time()
        conn.execute("VACUUM")
        print(
            f"Pruned {deleted} snapshot rows older than {SNAPSHOT_RETENTION_DAYS} days "
            f"and reclaimed the space with VACUUM in {time.time() - vacuum_start:.1f}s"
        )
    else:
        print(f"No snapshot rows older than {SNAPSHOT_RETENTION_DAYS} days to prune")


def compute_baseline(conn, channel_id, video_id, days_since_upload):
    """Median CURRENT VIEW COUNT of the TRAILING_COMPARISON_VIDEOS other videos on this
    channel whose current age is closest to this video's - whichever side is nearer,
    published just before it or just after. (Sorting by "current age closest to this
    video's" is equivalent to sorting by "published closest in time to this video" -
    every video's age is just measured from the same "now", so the nearest-in-age
    videos and the nearest-in-publish-date videos are the same set.)

    This used to compare velocity (views per day since upload) instead of raw view
    counts. That backfired: a video's velocity is highest in its first few hours (a
    burst from subscriber notifications and the algorithm testing it) and decays hard
    over the following day or so, purely as a function of time, not quality. Comparing
    a brand-new video's still-elevated velocity against other videos' already-settled,
    decayed velocity made almost every recent upload look like a huge outlier,
    regardless of channel or upload cadence - confirmed directly against production
    data, where 18 of 21 videos under a day old were being wrongly flagged this way.
    Comparing raw view counts instead sidesteps the whole problem: there's no rate to
    decay, just "how many views does this video have so far compared to what
    similarly-timed videos on this channel had at this point" - so a video only clears
    the bar by genuinely out-accumulating its peers, not by having a fast first hour
    that later flatlines.

    This does NOT exclude videos currently flagged as outliers from the comparison
    pool. An earlier version did, on the theory that one hit shouldn't drag its own
    baseline up - but that turned out to be actively dangerous: excluding flagged
    videos from the pool, forever, meant that if a channel ever had a bad run where
    most of its videos got wrongly flagged (e.g. from the intra-run ordering bug this
    file used to have), every future run's baseline got computed from whatever tiny
    handful of videos were never flagged - almost always old, low-view ones - which
    made the *next* run's baseline artificially low too, re-flagging nearly everything
    again. That's a self-reinforcing trap a channel could never recover from on its
    own. Using the plain median instead is naturally robust to a minority of real
    outliers in the pool anyway (the median only moves if *more than half* the
    comparison videos are outliers, which at that point just reflects a genuine
    step-change in the channel's scale, not noise) - so there's no need for the
    exclusion, and removing it makes the whole system self-correcting instead of
    self-entrenching.

    This used to instead require a candidate to fall inside a fixed +/-40% age
    window, which could come up short of the required MIN_BASELINE_SAMPLES on a
    channel that's thin on history or was recently backfilled - even when there
    was perfectly good comparable data just outside that window. Sorting by
    nearness and taking the closest N instead means it always uses whatever's
    actually closest in time, and only gives up if the channel truly doesn't have
    enough tracked videos at all yet.

    Candidates are restricted to videos the main loop currently treats as trackable -
    joined against `videos` here (rather than filtering within latest_snapshot itself)
    specifically to exclude Shorts. Without this, a handful of Shorts that happen to
    have a snapshot on record (e.g. from a run where duration data was briefly missing
    and a video got misclassified for one run before being corrected) could still show
    up here even though they're excluded everywhere else. Shorts naturally have tiny
    view counts, so if enough of them land near a video's age they can dominate the
    "nearest 15" pool and crater the baseline for real videos.

    Reads from latest_snapshot (this channel's other videos' single most recent
    snapshot each) rather than the full snapshots log - see init_db()'s comment on
    that table for why: this never needed the full history, only "where does each
    video currently stand", and querying the full ever-growing log for that, 13,000
    times a run, was the real reason full runs used to take hours."""
    rows = conn.execute(
        """
        SELECT ls.view_count, ABS(ls.days_since_upload - ?) AS age_diff
        FROM latest_snapshot ls
        JOIN videos v ON v.video_id = ls.video_id
        WHERE ls.channel_id = ? AND ls.video_id != ? AND v.is_short = 0
        ORDER BY age_diff ASC
        LIMIT ?
        """,
        (days_since_upload, channel_id, video_id, TRAILING_COMPARISON_VIDEOS),
    ).fetchall()
    view_counts = [r[0] for r in rows]
    if len(view_counts) < MIN_BASELINE_SAMPLES:
        return None
    return statistics.median(view_counts)


def claude_digest_enabled():
    """Lets the per-run Claude pattern-digest be switched off without touching
    code: set the CLAUDE_DIGEST_ENABLED repo VARIABLE (not secret - it's not
    sensitive) to "false" in Settings -> Secrets and variables -> Actions ->
    Variables. Unset, or anything other than "false", leaves it on. Outlier
    detection itself is unaffected either way - this only gates the Claude
    call and the Telegram message that includes its digest."""
    return os.environ.get("CLAUDE_DIGEST_ENABLED", "true").strip().lower() != "false"


def call_claude_digest(new_outliers):
    if not new_outliers:
        return None
    if not claude_digest_enabled():
        print("Skipping Claude digest: CLAUDE_DIGEST_ENABLED is set to false")
        return None
    if ANTHROPIC_API_KEY.startswith("PLACEHOLDER"):
        print("Skipping Claude digest: ANTHROPIC_API_KEY not set yet")
        return None
    prompt = (
        "These YouTube videos just started outperforming their own channel's normal baseline. "
        "For each I give the title, channel, tags, and how many times its usual pace it's beating.\n"
        "Identify recurring title/hook/structural patterns across them, call out anything that shows up "
        "in more than one channel or tag, and note anything worth testing on other channels I run. "
        "Be concise and concrete - no generic advice.\n\n"
    )
    for v in new_outliers:
        tags = ", ".join(v["tags"])
        prompt += f"- \"{v['title']}\" | channel: {v['channel_name']} | tags: {tags} | {v['ratio']:.1f}x baseline\n"
    try:
        # The lambda keeps requests.post's own timeout=60 separate from
        # run_with_hard_timeout's own timeout= (a touch higher, at 65s, so the
        # request's own timeout - a normal, already-handled error - fires first in
        # the ordinary case; this is only the backstop for a DNS-style hang that
        # bypasses requests' own timeout entirely).
        r = run_with_hard_timeout(
            lambda: requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": ANTHROPIC_API_KEY,
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={"model": CLAUDE_MODEL, "max_tokens": 600, "messages": [{"role": "user", "content": prompt}]},
                timeout=60,
            ),
            timeout=65,
        )
        r.raise_for_status()
        return r.json()["content"][0]["text"]
    except Exception as e:
        print(f"WARN: Claude digest call failed: {e}")
        return None


def send_telegram(text):
    if TELEGRAM_BOT_TOKEN.startswith("PLACEHOLDER") or TELEGRAM_CHAT_ID.startswith("PLACEHOLDER"):
        print("Skipping Telegram send: credentials not set yet. Message would have been:\n" + text)
        return
    try:
        run_with_hard_timeout(
            lambda: requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                json={"chat_id": TELEGRAM_CHAT_ID, "text": text[:4000], "disable_web_page_preview": True},
                timeout=30,
            ),
            timeout=35,
        )
    except Exception as e:
        print(f"WARN: Telegram send failed: {e}")


def resolve_all_channels(conn, entries):
    """Turns channels.yaml entries (URLs, handles, or raw IDs) into a clean list
    of {id, name, tags, since} dicts, resolving+caching each one against the API."""
    resolved = []
    for entry in entries:
        try:
            ref = parse_channel_ref(entry)
            if not ref:
                print(f"WARN: couldn't parse channel entry: {entry}")
                continue
            channel_id, resolved_name = resolve_channel_id(conn, ref)
            if not channel_id:
                print(f"WARN: couldn't resolve channel for: {entry}")
                continue
            name = entry.get("name") or resolved_name or channel_id
            resolved.append(
                {"id": channel_id, "name": name, "tags": channel_tags(entry), "since": entry.get("since")}
            )
        except Exception as e:
            print(f"WARN: error resolving channel entry {entry} - {e}")
        time.sleep(0.05)
    return resolved


def channel_cutoff(channel):
    """A channel can set 'since: YYYY-MM-DD' in channels.yaml to only track its
    videos from that date forward. Without it, there's no cutoff at all - the
    channel's full history gets tracked and kept up to date forever."""
    since = channel.get("since")
    if not since:
        return None
    try:
        d = datetime.datetime.strptime(str(since), "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
        return d.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        print(f"WARN: couldn't parse 'since' date {since!r} for {channel.get('name')} - tracking full history")
        return None


def main():
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    os.makedirs(os.path.dirname(DATA_JSON_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    entries = load_channel_entries()
    if not entries:
        print("No channels configured in channels.yaml yet - add some and re-run. Exiting.")
        conn.close()
        return

    channels = resolve_all_channels(conn, entries)
    if not channels:
        print("None of the channels in channels.yaml could be resolved. Check the URLs and re-run.")
        conn.close()
        return

    print(f"Resolved {len(channels)} channels. Fetching uploads for each one now...")

    now = datetime.datetime.now(datetime.timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")

    video_channel_map = {}
    all_video_ids = []
    total_new = 0
    channel_start_time = time.time()

    for i, channel in enumerate(channels, start=1):
        label = f"[{i}/{len(channels)}] {channel['name']}"
        try:
            uploads_id = ensure_uploads_playlist(conn, channel["id"], channel["name"], channel["tags"])
            if not uploads_id:
                print(f"{label}: no uploads playlist - skipped")
                continue
            known_ids = get_known_video_ids(conn, channel["id"])
            new_ids = run_with_hard_timeout(
                fetch_new_video_ids, uploads_id, known_ids, channel_cutoff(channel), channel_label=label
            )
            total_new += len(new_ids)
            # Refresh every non-Short video this channel has ever had, not just what's
            # new this run. Already-classified Shorts are excluded here so we stop
            # spending quota on them; newly-discovered videos still get checked once
            # so we can find out whether they're Shorts in the first place.
            channel_video_ids = get_trackable_video_ids(conn, channel["id"]) | set(new_ids)
            for v in channel_video_ids:
                video_channel_map[v] = channel["id"]
            all_video_ids.extend(channel_video_ids)
            print(f"{label}: {len(new_ids)} new, {len(channel_video_ids)} tracked total")
        except Exception as e:
            # One problem channel (deleted, no uploads playlist, a transient API error,
            # a ChannelTimedOut from run_with_hard_timeout above, etc.) should never take
            # the whole run down - log it and move on.
            print(f"WARN: skipping channel {channel.get('name', channel.get('id'))} this run - {e}")
        time.sleep(0.05)

    elapsed_min = (time.time() - channel_start_time) / 60
    all_video_ids = list(dict.fromkeys(all_video_ids))
    print(
        f"Done fetching all channels in {elapsed_min:.1f} min. "
        f"Refreshing {len(all_video_ids)} videos ({total_new} new) across {len(channels)} channels"
    )

    stats = fetch_stats(all_video_ids)
    channel_names = {c["id"]: c["name"] for c in channels}
    channel_tags_map = {c["id"]: c["tags"] for c in channels}

    print(f"Computing outlier baselines for {len(stats)} videos...")
    outlier_calc_start = time.time()
    new_outliers = []
    dashboard_rows = []

    skipped_shorts = 0
    for video_num, (vid, info) in enumerate(stats.items(), start=1):
        if video_num % 500 == 0:
            elapsed = time.time() - outlier_calc_start
            print(f"  ...baseline progress: {video_num}/{len(stats)} videos, {elapsed:.1f}s elapsed")
        channel_id = video_channel_map.get(vid)
        if not channel_id:
            continue

        duration_seconds = parse_duration_seconds(info.get("contentDetails", {}).get("duration"))
        is_short = bool(duration_seconds is not None and duration_seconds <= SHORTS_MAX_SECONDS)
        upsert_video(conn, channel_id, vid, info, is_short, duration_seconds)

        if EXCLUDE_SHORTS and is_short:
            # Classified and stored (so we don't keep re-discovering it every run),
            # but it gets no snapshot, no baseline contribution, and no dashboard row.
            skipped_shorts += 1
            continue

        published_at = parse_dt(info["snippet"]["publishedAt"])
        days_since_upload = max((now - published_at).total_seconds() / 86400, 0)
        view_count = int(info.get("statistics", {}).get("viewCount", 0))
        velocity = record_snapshot(conn, channel_id, vid, view_count, days_since_upload, now_iso)

        # baseline/ratio compare this video's raw view count against similarly-timed
        # videos on the same channel - see compute_baseline's docstring for why this
        # is views, not velocity.
        baseline = compute_baseline(conn, channel_id, vid, days_since_upload)
        ratio = (view_count / baseline) if baseline else None
        is_outlier = bool(baseline and ratio is not None and ratio >= OUTLIER_THRESHOLD)

        prev = conn.execute("SELECT is_outlier FROM outlier_state WHERE video_id=?", (vid,)).fetchone()
        was_outlier = bool(prev and prev[0])
        conn.execute(
            """INSERT INTO outlier_state (video_id, is_outlier, first_flagged_at) VALUES (?,?,?)
               ON CONFLICT(video_id) DO UPDATE SET
                 is_outlier=excluded.is_outlier,
                 first_flagged_at = CASE
                   WHEN excluded.is_outlier=1 AND outlier_state.is_outlier=0 THEN excluded.first_flagged_at
                   ELSE outlier_state.first_flagged_at
                 END""",
            (vid, int(is_outlier), now_iso if (is_outlier and not was_outlier) else None),
        )

        if is_outlier and not was_outlier:
            new_outliers.append(
                {
                    "video_id": vid,
                    "title": info["snippet"]["title"],
                    "channel_name": channel_names.get(channel_id, channel_id),
                    "tags": channel_tags_map.get(channel_id, ["uncategorized"]),
                    "ratio": ratio or 0,
                    "views": view_count,
                }
            )

        dashboard_rows.append(
            {
                "video_id": vid,
                "title": info["snippet"]["title"],
                "channel_id": channel_id,
                "channel_name": channel_names.get(channel_id, channel_id),
                "tags": channel_tags_map.get(channel_id, ["uncategorized"]),
                "thumbnail": (info["snippet"].get("thumbnails", {}).get("medium") or {}).get("url", ""),
                "published_at": info["snippet"]["publishedAt"],
                "views": view_count,
                "duration": format_duration(duration_seconds),
                "days_since_upload": round(days_since_upload, 1),
                "velocity": round(velocity, 1),
                "baseline": round(baseline, 1) if baseline else None,
                "ratio": round(ratio, 2) if ratio else None,
                "is_outlier": is_outlier,
                "url": f"https://www.youtube.com/watch?v={vid}",
            }
        )

    conn.commit()
    print(f"Done computing baselines in {time.time() - outlier_calc_start:.1f}s")

    dashboard_rows.sort(key=lambda r: r["published_at"], reverse=True)
    with open(DATA_JSON_PATH, "w") as f:
        json.dump(
            {
                "generated_at": now_iso,
                "videos": dashboard_rows,
                "channels": sorted(set(r["channel_name"] for r in dashboard_rows)),
                "niches": sorted(set(t for r in dashboard_rows for t in r["tags"])),
                "channel_count": len(channels),
            },
            f,
            indent=2,
        )

    print(f"Skipped {skipped_shorts} Shorts this run (duration <= {SHORTS_MAX_SECONDS}s)")
    print(f"New outliers this run: {len(new_outliers)}")
    if new_outliers:
        digest = call_claude_digest(new_outliers)
        lines = [f"{len(new_outliers)} new outlier video(s) detected:\n"]
        for o in new_outliers:
            lines.append(f"- {o['title']} ({o['channel_name']}) - {o['ratio']:.1f}x baseline, {o['views']:,} views")
        if digest:
            lines.append("\nPattern digest:\n" + digest)
        send_telegram("\n".join(lines))

    prune_old_snapshots(conn, now)
    conn.close()


if __name__ == "__main__":
    main()
