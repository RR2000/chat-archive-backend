"""One-off import of the archive of the old Home Assistant add-on (RR2000/ha-whatsapp-addon, /share/whatsapp/<client>):
JSON lines messages.jsonl, chats.jsonl, contacts.jsonl (media.jsonl only counted: the files are fetched again on
demand). The directory is only read. Safe to re-run: what is already there is skipped.

    python -m chat_archive.importer /import/default

Prints counts only (never names or text)."""
import json
import os
import sys

from psycopg.types.json import Jsonb

from . import config as config_mod
from . import db, jids, store

BATCH = 500


def _lines(path):
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                yield json.loads(line)
            except ValueError:
                yield None


def run(directory, out=sys.stdout):
    stats = {"contacts_lines": 0, "contacts_changed": 0, "chats_lines": 0, "chats_changed": 0, "message_lines": 0,
             "messages_stored": 0, "messages_skipped": 0, "broken_lines": 0, "aliases_learned": 0,
             "media_lines": 0}
    with db.tx() as cur:
        cur.execute("INSERT INTO import_run (source) VALUES (%s) RETURNING id", (os.path.abspath(directory),))
        run_id = cur.fetchone()["id"]

    # the account's own number: the sender of the archive's own messages
    for r in _lines(os.path.join(directory, "messages.jsonl")):
        if r and r.get("from_me") and jids.is_pn(jids.normalize(r.get("sender_jid"))):
            with db.tx() as cur:
                store.set_me(cur, pn=r["sender_jid"])
            break

    batch = []
    for r in _lines(os.path.join(directory, "contacts.jsonl")):
        stats["contacts_lines"] += 1
        if not r:
            stats["broken_lines"] += 1
            continue
        batch.append({"id": r.get("jid"), "name": r.get("name"), "notify": r.get("notify"),
                      "lid": r.get("lid"), "phoneNumber": r.get("phoneNumber")})
    with db.tx() as cur:
        c = store.add_contacts(cur, batch, "import")
    stats["contacts_changed"] += c["changed"]
    stats["aliases_learned"] += c["aliases"]

    batch = []
    for r in _lines(os.path.join(directory, "chats.jsonl")):
        stats["chats_lines"] += 1
        if not r:
            stats["broken_lines"] += 1
            continue
        batch.append({"id": r.get("jid"), "name": r.get("name")})
    with db.tx() as cur:
        stats["chats_changed"] += store.add_chats(cur, batch)

    def flush(msgs):
        with db.tx() as cur:
            m = store.add_messages(cur, msgs, "import")
        stats["messages_stored"] += m["stored"]
        stats["messages_skipped"] += m["skipped"]
        stats["aliases_learned"] += m["aliases"]

    batch = []
    for r in _lines(os.path.join(directory, "messages.jsonl")):
        stats["message_lines"] += 1
        raw = (r or {}).get("raw_json")
        if not isinstance(raw, dict):
            stats["broken_lines"] += 1
            continue
        batch.append(raw)
        if len(batch) >= BATCH:
            flush(batch)
            batch = []
    if batch:
        flush(batch)

    stats["media_lines"] = sum(1 for _ in _lines(os.path.join(directory, "media.jsonl")))
    with db.tx() as cur:
        stats["after"] = store.stats(cur)
        cur.execute("UPDATE import_run SET finished_at = now(), stats = %s WHERE id = %s", (Jsonb(stats), run_id))
    print(json.dumps(stats, default=str), file=out)
    return stats


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or not os.path.isdir(argv[0]):
        print("usage: python -m chat_archive.importer <directory with messages.jsonl>", file=sys.stderr)
        return 2
    db.init(config_mod.load())
    try:
        run(argv[0])
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
