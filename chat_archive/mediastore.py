"""The encrypted copy of the media on the media share: the original stays readable after WhatsApp drops it (its links
expire and the phone may no longer have the file to re-upload).

Off unless both are set:
  CA_MEDIA_DIR   the folder of the share inside the container (an Unraid share mounted on the host of the stack)
  CA_MEDIA_KEY   32 random bytes, base64 (OpenBao kv/ferraglia/chat-archive/<machine>, MEDIA_KEY): never in the share
and copies are made only when CA_MEDIA_STORE says so:
  off       (default) nothing is written;
  on-fetch  every media the archive fetches anyway (GET /api/v1/messages/<id>/media, the media text worker) is also
            stored; nothing is downloaded only to be stored.
The backfill of older media (python -m chat_archive.mediastore backfill ...) is a separate, explicit command, one file at
a time, with a size limit: run it only after Raoul has seen the size estimate (python -m chat_archive.mediastore
estimate, counts and sizes from the database only, nothing downloaded).

One file per distinct content (dedup: a sticker or a forwarded photo sent ten times is stored once):
  <dir>/<n[0:2]>/<n>.cam    n = HMAC-SHA256 of the plain bytes with a key derived from CA_MEDIA_KEY (hex)
The name is keyed, so the share does not tell whether a known file is in it (a plain SHA-256 would). Content:
  b"CAM1" + 12-byte nonce + AES-256-GCM(plain bytes, associated data b"CAM1" + n)
so a file renamed or swapped in the share fails to decrypt. media.stored_path = "<n[0:2]>/<n>.cam",
media.stored_sha256 = n, media.stored_at."""
import argparse
import base64
import hashlib
import hmac
import os
import secrets
import sys
import tempfile

MAGIC = b"CAM1"


class StoreError(Exception):
    pass


def _keys(cfg):
    try:
        key = base64.b64decode(cfg["MEDIA_KEY"], validate=True)
    except (ValueError, TypeError):
        raise StoreError("media_key_not_base64")
    if len(key) != 32:
        raise StoreError("media_key_not_32_bytes")
    derive = lambda label: hmac.new(key, label, hashlib.sha256).digest()  # noqa: E731
    return derive(b"chat-archive media name v1"), derive(b"chat-archive media encryption v1")


def enabled(cfg):
    return bool(cfg.get("MEDIA_DIR") and cfg.get("MEDIA_KEY"))


def store_on_fetch(cfg):
    return enabled(cfg) and cfg.get("MEDIA_STORE") == "on-fetch"


def name_of(cfg, data):
    return hmac.new(_keys(cfg)[0], data, hashlib.sha256).hexdigest()


def put(cfg, data):
    """Stores `data` encrypted (once per content). Returns (stored_path, name)."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    name_key, enc_key = _keys(cfg)
    n = hmac.new(name_key, data, hashlib.sha256).hexdigest()
    rel = f"{n[:2]}/{n}.cam"
    path = os.path.join(cfg["MEDIA_DIR"], rel)
    if os.path.exists(path):
        return rel, n
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    nonce = secrets.token_bytes(12)
    blob = MAGIC + nonce + AESGCM(enc_key).encrypt(nonce, data, MAGIC + n.encode())
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(blob)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return rel, n


def get(cfg, rel):
    """The plain bytes of a stored copy; raises StoreError if missing or not authentic."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    _, enc_key = _keys(cfg)
    n = os.path.basename(rel).removesuffix(".cam")
    try:
        with open(os.path.join(cfg["MEDIA_DIR"], rel), "rb") as f:
            blob = f.read()
    except OSError:
        raise StoreError("stored_copy_missing")
    if blob[:4] != MAGIC or len(blob) < 4 + 12 + 16:
        raise StoreError("stored_copy_bad")
    try:
        return AESGCM(enc_key).decrypt(blob[4:16], blob[16:], MAGIC + n.encode())
    except InvalidTag:
        raise StoreError("stored_copy_bad")


def record(cur, mid, rel, n):
    cur.execute("UPDATE media SET stored_path = %s, stored_sha256 = %s, stored_at = now() WHERE message_id = %s",
                (rel, n, mid))


def keep(cfg, mid, data):
    """After a fetch the archive needed anyway: the encrypted copy, if CA_MEDIA_STORE=on-fetch. Never raises (a full or
    missing share must not break a read): returns the stored path or None."""
    if not store_on_fetch(cfg):
        return None
    from . import db

    try:
        rel, n = put(cfg, data)
        with db.tx() as cur:
            record(cur, mid, rel, n)
        return rel
    except (StoreError, OSError) as e:
        import logging

        logging.getLogger("chat_archive").warning("media store: message %s not stored (%s)", mid,
                                                  getattr(e, "args", ["?"])[0] if isinstance(e, StoreError)
                                                  else type(e).__name__)
        return None


ESTIMATE = """
    SELECT md.kind, count(*) AS messages,
           count(*) FILTER (WHERE md.media_key IS NOT NULL AND md.direct_path IS NOT NULL) AS downloadable,
           count(*) FILTER (WHERE md.stored_path IS NOT NULL) AS stored,
           round(coalesce(sum(md.size), 0) / 1048576.0, 1) AS mb,
           round(coalesce(sum(md.size) FILTER (WHERE m.ts > now() - make_interval(days => %(days)s)), 0) / 1048576.0, 1)
               AS mb_window,
           round(coalesce((SELECT sum(s) FROM (SELECT max(x.size) AS s FROM media x WHERE x.kind = md.kind
                                               GROUP BY coalesce(x.file_sha256, x.message_id::text)) d), 0)
                 / 1048576.0, 1) AS mb_dedup
    FROM media md JOIN message m ON m.id = md.message_id
    GROUP BY md.kind ORDER BY md.kind
"""

BACKFILL = """
    SELECT m.id, m.raw, md.size FROM media md JOIN message m ON m.id = md.message_id
    WHERE md.stored_path IS NULL AND md.kind = ANY(%(kinds)s) AND md.media_key IS NOT NULL AND md.direct_path IS NOT NULL
      AND m.ts > now() - make_interval(days => %(days)s) AND coalesce(md.size, 0) <= %(max_bytes)s
      AND (md.fetch_error IS NULL OR md.fetch_error <> 'download_failed') AND md.reupload_wanted_at IS NULL
    ORDER BY m.ts DESC, m.id DESC
"""


def estimate(cur, days):
    cur.execute(ESTIMATE, {"days": days})
    return cur.fetchall()


def main(argv=None):
    """Counts and sizes only on stdout, never content or names."""
    import time

    from . import config as config_mod
    from . import db, media, reupload

    p = argparse.ArgumentParser(prog="python -m chat_archive.mediastore")
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("estimate", help="sizes from the database, nothing downloaded")
    e.add_argument("--days", type=int, default=30)
    b = sub.add_parser("backfill", help="store the encrypted copy of older media, one at a time")
    b.add_argument("--days", type=int, required=True)
    b.add_argument("--kinds", default="audio,image", help="comma separated: audio,image,sticker,video,document")
    b.add_argument("--max-mb", type=float, required=True, help="stop after this many MB fetched")
    b.add_argument("--max-file-mb", type=float, default=64)
    b.add_argument("--pause", type=float, default=5, help="seconds between files")
    a = p.parse_args(argv)
    cfg = config_mod.load()
    db.init(cfg)
    if a.cmd == "estimate":
        with db.tx() as cur:
            rows = estimate(cur, a.days)
        print("kind       messages  downloadable  stored      MB  MB(last %sd)  MB(dedup)" % a.days)
        for r in rows:
            print(f"{r['kind']:<10} {r['messages']:>8}  {r['downloadable']:>12}  {r['stored']:>6}  {r['mb']:>6}  "
                  f"{r['mb_window']:>11}  {r['mb_dedup']:>9}")
        return 0
    if not enabled(cfg):
        print("CA_MEDIA_DIR and CA_MEDIA_KEY are needed", file=sys.stderr)
        return 2
    _keys(cfg)
    budget, done, failed, got = a.max_mb * 1048576, 0, 0, 0
    with db.tx() as cur:
        cur.execute(BACKFILL, {"kinds": a.kinds.split(","), "days": a.days, "max_bytes": int(a.max_file_mb * 1048576)})
        todo = cur.fetchall()
    print(f"backfill: {len(todo)} media to store (last {a.days} days, {a.kinds}), budget {a.max_mb} MB")
    for item in todo:
        if got >= budget:
            print("backfill: budget reached")
            break
        try:
            data = media.fetch(cfg, item["raw"])
        except media.FetchError as err:
            if err.transient:
                print(f"backfill: device not available ({err.code}), stopping")
                break
            with db.tx() as cur:
                if err.code == "expired":
                    # never a re-upload from here: queued for the batch (python -m chat_archive.reupload)
                    reupload.queue(cur, item["id"])
                else:
                    cur.execute("UPDATE media SET fetch_error = %s WHERE message_id = %s", (err.code, item["id"]))
            failed += 1
            continue
        got += len(data)
        rel, n = put(cfg, data)
        with db.tx() as cur:
            record(cur, item["id"], rel, n)
        done += 1
        time.sleep(a.pause)
    print(f"backfill: stored {done}, failed {failed}, fetched {got / 1048576:.1f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())
