"""
Generates a "what the dashboard looked like on a past date" snapshot, for
filming/demo purposes - e.g. recording a walkthrough and wanting it to look
like it was filmed a few weeks ago.

    python scripts/generate_asof_snapshot.py 2026-11-20

Writes docs/data_asof.json in exactly the shape docs/data.json already is,
so the dashboard can render it unmodified. It never touches data/tracker.db
(opened read-only) or the real docs/data.json - viewing it is opt-in, via
?asof=1 on the dashboard URL (see the README's "Filming an 'as of' date"
section). The plain URL with no query string always shows live, current
data no matter what, so there's no way to accidentally leave the real site
looking stale.

For each video, this uses the view count from its LATEST snapshot *at or
before* the target date - a real, recorded number, not an estimate - and
recomputes the outlier baseline/ratio/flag from other videos' snapshots as
of that same date, using the exact method compute_baseline() in track.py
uses (median view count of the nearest-in-age videos on the same channel),
just pointed at historical data instead of live data. A video published
after the target date is dropped entirely. A video that doesn't yet have
any snapshot that old (most often: its channel was only added to tracking
after the target date) is also dropped, rather than showing it with a
current-day count mislabeled as historical - see the README for why this
one can't be worked around.
"""

import os
import sys
import json
import datetime
import statistics
import sqlite3

sys.path.insert(0, os.path.dirname(__file__))
from track import (  # noqa: E402
    OUTLIER_THRESHOLD,
    MIN_BASELINE_SAMPLES,
    TRAILING_COMPARISON_VIDEOS,
    format_duration,
)

ROOT = os.path.join(os.path.dirname(__file__), "..")
DB_PATH = os.path.join(ROOT, "data", "tracker.db")
ASOF_JSON_PATH = os.path.join(ROOT, "docs", "data_asof.json")


def main():
    if len(sys.argv) != 2:
        print("Usage: python scripts/generate_asof_snapshot.py YYYY-MM-DD")
        sys.exit(1)
    try:
        target_date = datetime.datetime.strptime(sys.argv[1], "%Y-%m-%d").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        print(f"'{sys.argv[1]}' isn't a YYYY-MM-DD date.")
        sys.exit(1)

    # Inclusive of the whole target day (up to but not including the next day).
    cutoff_dt = target_date + datetime.timedelta(days=1)
    cutoff_iso = cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

    if not os.path.exists(DB_PATH):
        print(f"No {DB_PATH} found - run the main tracker at least once first.")
        sys.exit(1)

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)  # read-only - never touches the real DB

    # Every (non-Short, published-by-cutoff) video's latest snapshot at or before
    # the cutoff, in one pass - this is the full candidate pool for both "what
    # shows up" and "what the baseline math compares against".
    rows = conn.execute(
        """
        SELECT v.video_id, v.channel_id, v.title, v.published_at, v.thumbnail_url, v.duration_seconds,
               s.view_count, s.days_since_upload, s.velocity, s.checked_at
        FROM videos v
        JOIN (
            SELECT s2.video_id, MAX(s2.checked_at) AS latest_checked
            FROM snapshots s2
            WHERE s2.checked_at <= ?
            GROUP BY s2.video_id
        ) latest ON latest.video_id = v.video_id
        JOIN snapshots s ON s.video_id = latest.video_id AND s.checked_at = latest.latest_checked
        WHERE v.is_short = 0 AND v.published_at <= ?
        """,
        (cutoff_iso, cutoff_iso),
    ).fetchall()

    channel_info = {
        r[0]: {"name": r[1], "tags": [t.strip() for t in (r[2] or "").split(",") if t.strip()] or ["uncategorized"]}
        for r in conn.execute("SELECT channel_id, name, niche FROM channels").fetchall()
    }
    # Videos published by the cutoff that got dropped purely because they have no
    # snapshot that old yet (almost always: their channel was added to tracking
    # after the target date) - reported so a surprising gap is explainable rather
    # than silent.
    eligible_total = conn.execute(
        "SELECT COUNT(*) FROM videos WHERE is_short = 0 AND published_at <= ?", (cutoff_iso,)
    ).fetchone()[0]
    skipped_no_history = eligible_total - len(rows)
    conn.close()

    by_channel = {}
    for (video_id, channel_id, title, published_at, thumbnail_url, duration_seconds,
         view_count, days_since_upload, velocity, checked_at) in rows:
        by_channel.setdefault(channel_id, []).append({
            "video_id": video_id, "title": title, "published_at": published_at,
            "thumbnail_url": thumbnail_url, "duration_seconds": duration_seconds,
            "view_count": view_count, "days_since_upload": days_since_upload, "velocity": velocity,
        })

    dashboard_rows = []

    for channel_id, videos in by_channel.items():
        info = channel_info.get(channel_id, {"name": channel_id, "tags": ["uncategorized"]})
        for v in videos:
            age_sorted = sorted(
                (o for o in videos if o["video_id"] != v["video_id"]),
                key=lambda o: abs(o["days_since_upload"] - v["days_since_upload"]),
            )
            pool = [o["view_count"] for o in age_sorted[:TRAILING_COMPARISON_VIDEOS]]
            baseline = statistics.median(pool) if len(pool) >= MIN_BASELINE_SAMPLES else None
            ratio = (v["view_count"] / baseline) if baseline else None
            is_outlier = bool(baseline and ratio is not None and ratio >= OUTLIER_THRESHOLD)

            dashboard_rows.append({
                "video_id": v["video_id"],
                "title": v["title"],
                "channel_id": channel_id,
                "channel_name": info["name"],
                "tags": info["tags"],
                "thumbnail": v["thumbnail_url"],
                "published_at": v["published_at"],
                "views": v["view_count"],
                "duration": format_duration(v["duration_seconds"]),
                "days_since_upload": round(v["days_since_upload"], 1),
                "velocity": round(v["velocity"], 1),
                "baseline": round(baseline, 1) if baseline else None,
                "ratio": round(ratio, 2) if ratio else None,
                "is_outlier": is_outlier,
                "url": f"https://www.youtube.com/watch?v={v['video_id']}",
            })

    dashboard_rows.sort(key=lambda r: r["published_at"], reverse=True)

    os.makedirs(os.path.dirname(ASOF_JSON_PATH), exist_ok=True)
    with open(ASOF_JSON_PATH, "w") as f:
        json.dump(
            {
                "generated_at": cutoff_dt.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "asof_date": sys.argv[1],
                "videos": dashboard_rows,
                "channels": sorted(set(r["channel_name"] for r in dashboard_rows)),
                "niches": sorted(set(t for r in dashboard_rows for t in r["tags"])),
                "channel_count": len(set(r["channel_id"] for r in dashboard_rows)),
            },
            f,
            indent=2,
        )

    print(f"Wrote {ASOF_JSON_PATH}: {len(dashboard_rows)} videos as of {sys.argv[1]}, "
          f"across {len(set(r['channel_id'] for r in dashboard_rows))} channels.")
    if skipped_no_history:
        print(f"Note: {skipped_no_history} video(s) published by this date were left out - "
              f"their channel has no tracking history that far back yet.")
    print("View it at: <your dashboard URL>/?asof=1 - commit docs/data_asof.json for it to show up there.")


if __name__ == "__main__":
    main()
