"""Re-uploads from the phone, all in one go.

A media file WhatsApp no longer serves (its link expired) comes back only if the phone uploads it again (Baileys
updateMediaMessage), and the phone shows a "Finished syncing" notification for each request. So nothing in the background
asks one by one: the worker of the media text, the media store backfill and the API put such a message in the queue
(media.reupload_wanted_at), and this batch asks the phone for the queued files in quick succession, newest first
(CA_REUPLOAD_CONCURRENCY in flight, at most CA_REUPLOAD_MAX_ITEMS files and CA_REUPLOAD_MAX_MB per run), then stores the
new links. The worker of the media text then downloads them like any other message.

    python -m chat_archive.reupload --limit 10      by hand (docker exec into the text container): the 10 newest
    python -m chat_archive.reupload --dry-run       what a run would ask, nothing sent
    python -m chat_archive.reupload --status        the queue and the last runs

At night the worker of the media text runs it by itself at CA_REUPLOAD_AT (local time, default 03:30, "off" = never),
within CA_REUPLOAD_WINDOW_HOURS of it, once a night, and only after a first run by hand (so the first one is watched).

Outcomes per message: a new link (the media leaves the queue, the text worker takes it); "not on the phone" or "cannot
decrypt" (gone for good: out of the queue, the text worker gives up on it); anything else stays queued for the next run,
at most CA_REUPLOAD_MAX_ATTEMPTS times. A chunk where the phone answered nothing at all (off, no network) stops the run
without counting anything against the messages.

The API asks for a single message at once only with GET /api/v1/messages/<id>/media?reupload=1, at most
CA_REUPLOAD_API_PER_HOUR an hour (single()). Every run is a row of reupload_run. Logs and output: counts and message ids,
never content.
"""
import argparse
import logging
import sys
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from psycopg.types.json import Jsonb

from . import db, media

log = logging.getLogger("chat_archive.reupload")

GONE = ("not_on_phone", "decryption_error", "no_path", "not_media")

QUEUE = """
    SELECT m.id, m.raw, md.size FROM media md JOIN message m ON m.id = md.message_id
    WHERE md.reupload_wanted_at IS NOT NULL AND md.media_key IS NOT NULL AND md.direct_path IS NOT NULL
    ORDER BY m.ts DESC NULLS LAST, m.id DESC
    LIMIT %s
"""


class RateLimited(Exception):
    """The API asked the phone CA_REUPLOAD_API_PER_HOUR times in the last hour already."""


def queue(cur, mid):
    """Puts a message whose link expired in the queue of the batch (the phone is not asked now)."""
    cur.execute("""UPDATE media SET reupload_wanted_at = coalesce(reupload_wanted_at, now()), fetch_error = 'expired'
                   WHERE message_id = %s""", (mid,))


def queued(cur):
    cur.execute("SELECT count(*) AS n FROM media WHERE reupload_wanted_at IS NOT NULL")
    return cur.fetchone()["n"]


def apply(cfg, row, res):
    """Stores the phone's answer for one message: "ok", "gone" or "failed" (still queued unless out of attempts)."""
    mid = row["id"]
    with db.tx() as cur:
        if res.get("ok") and res.get("directPath"):
            try:
                raw = media.with_new_link(row["raw"], res["directPath"], res.get("url"))
            except ValueError:
                res = {"ok": False, "error": "no_path"}
            else:
                cur.execute("UPDATE message SET raw = %s WHERE id = %s", (Jsonb(raw), mid))
                cur.execute("""UPDATE media SET direct_path = %s, url = coalesce(%s, url), reupload_wanted_at = NULL,
                               reupload_at = now(), reupload_error = NULL, reupload_attempts = reupload_attempts + 1,
                               fetch_error = NULL, text_error = NULL, text_next_at = NULL
                               WHERE message_id = %s""", (res["directPath"], res.get("url"), mid))
                return "ok"
        code = str(res.get("error") or "failed")[:40]
        cur.execute("""UPDATE media SET reupload_at = now(), reupload_error = %s, reupload_attempts = reupload_attempts + 1
                       WHERE message_id = %s RETURNING reupload_attempts""", (code, mid))
        attempts = cur.fetchone()["reupload_attempts"]
        if code in GONE or attempts >= cfg["REUPLOAD_MAX_ATTEMPTS"]:
            cur.execute("""UPDATE media SET reupload_wanted_at = NULL, fetch_error = %s, text_error = %s,
                           text_attempts = greatest(text_attempts, %s) WHERE message_id = %s""",
                        ("media_gone" if code in GONE else "reupload_failed",) * 2 + (cfg["TEXT_MAX_ATTEMPTS"], mid))
            return "gone"
        return "failed"


def _pick(cfg, limit):
    with db.tx() as cur:
        cur.execute(QUEUE, (limit,))
        rows = cur.fetchall()
        left = queued(cur)
    budget, used, out = cfg["REUPLOAD_MAX_MB"] * 1048576, 0, []
    for r in rows:
        size = r["size"] or 0
        if out and used + size > budget:
            break
        used += size
        out.append(r)
    return out, left, used


def run_batch(cfg, source, limit=None, dry_run=False, beat=None):
    """One run of the batch (source "manual" or "nightly"). Returns its counts. beat(): called before each chunk (the
    health file of the text worker: a chunk takes at most chunk / concurrency x 60 s)."""
    limit = max(1, min(limit or cfg["REUPLOAD_MAX_ITEMS"], cfg["REUPLOAD_MAX_ITEMS"]))
    rows, total, size = _pick(cfg, limit)
    summary = {"source": source, "queued": total, "asked": 0, "ok": 0, "gone": 0, "failed": 0,
               "mb": round(size / 1048576, 1), "note": None}
    if dry_run or not rows:
        summary["picked"] = len(rows)
        return summary
    with db.tx() as cur:
        cur.execute("INSERT INTO reupload_run (source) VALUES (%s) RETURNING id", (source,))
        run_id = cur.fetchone()["id"]
    t0 = time.monotonic()
    chunk = max(1, min(50, cfg["REUPLOAD_CHUNK"]))
    for i in range(0, len(rows), chunk):
        part = rows[i:i + chunk]
        if beat:
            beat()
        try:
            results = media.reupload(cfg, [r["raw"] for r in part], "batch")
        except media.FetchError as e:
            summary["note"] = e.code
            break
        if all(not r.get("ok") and r.get("error") == "timeout" for r in results):
            summary["note"] = "phone_not_answering"   # nothing counted against these messages
            summary["asked"] += len(part)
            break
        summary["asked"] += len(part)
        for row, res in zip(part, results, strict=True):
            summary[apply(cfg, row, res)] += 1
    with db.tx() as cur:
        cur.execute("""UPDATE reupload_run SET finished_at = now(), asked = %s, ok = %s, gone = %s, failed = %s, note = %s
                       WHERE id = %s""", (summary["asked"], summary["ok"], summary["gone"], summary["failed"],
                                          summary["note"], run_id))
        summary["queued"] = queued(cur)
    log.info("reupload (%s): %s asked to the phone, %s ok, %s gone, %s failed%s, %.0f s; %s still queued", source,
             summary["asked"], summary["ok"], summary["gone"], summary["failed"],
             f" ({summary['note']})" if summary["note"] else "", time.monotonic() - t0, summary["queued"])
    return summary


def single(cfg, mid, raw):
    """The API's request for one message: asks the phone now, within the hourly limit. Returns the WAMessage with the new
    link, or None (the phone does not have the file any more, or it failed). Raises RateLimited, media.FetchError."""
    with db.tx() as cur:
        cur.execute("SELECT pg_advisory_xact_lock(4242001)")
        cur.execute("""SELECT count(*) AS n FROM reupload_run
                       WHERE source = 'api' AND started_at > now() - interval '1 hour'""")
        n = cur.fetchone()["n"]
        if n >= cfg["REUPLOAD_API_PER_HOUR"]:
            raise RateLimited()
        cur.execute("INSERT INTO reupload_run (source, asked) VALUES ('api', 1) RETURNING id", ())
        run_id = cur.fetchone()["id"]
    log.info("reupload (api): message %s asked to the phone (%s of %s this hour)", mid, n + 1,
             cfg["REUPLOAD_API_PER_HOUR"])
    try:
        res = media.reupload(cfg, [raw], "api")[0]
    except media.FetchError as e:
        with db.tx() as cur:
            cur.execute("UPDATE reupload_run SET finished_at = now(), failed = 1, note = %s WHERE id = %s", (e.code, run_id))
        raise
    outcome = apply(cfg, {"id": mid, "raw": raw}, res)
    with db.tx() as cur:
        cur.execute(f"UPDATE reupload_run SET finished_at = now(), {outcome} = 1 WHERE id = %s", (run_id,))
        if outcome != "ok":
            return None
        cur.execute("SELECT raw FROM message WHERE id = %s", (mid,))
        return cur.fetchone()["raw"]


def _night_start(cfg, now):
    """The start of tonight's window (aware datetime), or None when the night batch is off."""
    at = (cfg["REUPLOAD_AT"] or "").strip().lower()
    if not at or at == "off":
        return None
    h, _, m = at.partition(":")
    local = now.astimezone(ZoneInfo(cfg["TIMEZONE"]))
    start = local.replace(hour=int(h), minute=int(m or 0), second=0, microsecond=0)
    if local < start:
        start -= timedelta(days=1)
    return start


def due(cfg, now=None):
    """Whether the night batch should run now: inside its window, not run yet tonight, after a first run by hand, and
    something queued."""
    now = now or datetime.now(UTC)
    try:
        start = _night_start(cfg, now)
    except ValueError:
        return False
    if start is None or now - start > timedelta(hours=cfg["REUPLOAD_WINDOW_HOURS"]):
        return False
    with db.tx() as cur:
        cur.execute("""SELECT EXISTS (SELECT 1 FROM reupload_run WHERE source = 'manual' AND asked > 0) AS watched,
                              EXISTS (SELECT 1 FROM reupload_run WHERE source = 'nightly' AND started_at >= %s) AS done,
                              EXISTS (SELECT 1 FROM media WHERE reupload_wanted_at IS NOT NULL) AS todo""", (start,))
        r = cur.fetchone()
    return r["watched"] and not r["done"] and r["todo"]


def status():
    with db.tx() as cur:
        cur.execute("""SELECT md.kind, count(*) AS n, round(coalesce(sum(md.size), 0) / 1048576.0, 1) AS mb,
                              min(m.ts)::date AS oldest, max(m.ts)::date AS newest
                       FROM media md JOIN message m ON m.id = md.message_id
                       WHERE md.reupload_wanted_at IS NOT NULL GROUP BY 1 ORDER BY 1""")
        q = cur.fetchall()
        cur.execute("""SELECT id, source, started_at, finished_at, asked, ok, gone, failed, note FROM reupload_run
                       ORDER BY id DESC LIMIT 10""")
        runs = cur.fetchall()
    return q, runs


def main(argv=None):
    from . import config as config_mod

    p = argparse.ArgumentParser(prog="python -m chat_archive.reupload", description=__doc__.split("\n")[0])
    p.add_argument("--limit", type=int, help="at most this many files (default and cap: CA_REUPLOAD_MAX_ITEMS)")
    p.add_argument("--dry-run", action="store_true", help="count what a run would ask, send nothing")
    p.add_argument("--status", action="store_true", help="the queue and the last runs")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s")
    cfg = config_mod.load()
    db.init(cfg)
    try:
        if a.status:
            q, runs = status()
            print("queue (kind, messages, MB, oldest, newest):")
            for r in q:
                print(f"  {r['kind']:<9} {r['n']:>5} {r['mb']:>7} {r['oldest']} {r['newest']}")
            print("last runs (id, source, started, seconds, asked, ok, gone, failed, note):")
            for r in runs:
                secs = (r["finished_at"] - r["started_at"]).total_seconds() if r["finished_at"] else None
                print(f"  {r['id']:>4} {r['source']:<8} {r['started_at']:%Y-%m-%d %H:%M} "
                      f"{secs if secs is None else round(secs)} {r['asked']} {r['ok']} {r['gone']} {r['failed']} "
                      f"{r['note'] or ''}")
            return 0
        s = run_batch(cfg, "manual", a.limit, a.dry_run)
        print(" ".join(f"{k}={v}" for k, v in s.items()))
        return 0 if s["note"] is None else 1
    finally:
        db.close()


if __name__ == "__main__":
    sys.exit(main())
