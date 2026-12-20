"""Writes to the archive: messages, chats, contacts, lid -> pn aliases. Everything is idempotent (the same batch twice
changes nothing), so the device can resend and the import can be re-run.

The lid problem: WhatsApp may key one person's messages by lid in one place and by phone number in another. Every
row keeps the raw jid and a canonical one (pn when the alias is known). learn_aliases() stores new pairs and re-keys
what was stored under the lid, merging the two conversations into one."""
from psycopg.types.json import Jsonb

from . import jids
from .normalize import message_row


def _account(cur):
    cur.execute("SELECT me_pn, me_lid FROM account WHERE id = 1")
    return cur.fetchone()


def set_me(cur, pn=None, lid=None):
    pn, lid = jids.normalize(pn), jids.normalize(lid)
    if pn or lid:
        cur.execute("UPDATE account SET me_pn = coalesce(%s, me_pn), me_lid = coalesce(%s, me_lid) WHERE id = 1",
                    (pn if pn and jids.is_pn(pn) else None, lid if lid and jids.is_lid(lid) else None))
    if pn and lid and jids.is_pn(pn) and jids.is_lid(lid):
        learn_aliases(cur, {(lid, pn)}, "account")


def canonical(cur, jid):
    if not jid or not jids.is_lid(jid):
        return jid
    cur.execute("SELECT pn FROM jid_alias WHERE lid = %s", (jid,))
    r = cur.fetchone()
    return r["pn"] if r else jid


def learn_aliases(cur, pairs, source):
    """Stores the (lid, pn) pairs not known yet and re-keys rows stored under those lids. Returns how many were new.
    A lid already mapped keeps its first pn (WhatsApp does not move a lid to another number)."""
    new = 0
    for lid, pn in sorted(pairs):
        cur.execute("INSERT INTO jid_alias (lid, pn, source) VALUES (%s, %s, %s) ON CONFLICT (lid) DO NOTHING",
                    (lid, pn, source))
        if cur.rowcount:
            new += 1
            rekey(cur, lid, pn)
    return new


def rekey(cur, lid, pn):
    """Moves everything stored under `lid` to `pn`. A message present under both keys is kept once (the pn copy)."""
    cur.execute("""
        DELETE FROM message m WHERE m.chat_jid = %(lid)s AND EXISTS (
            SELECT 1 FROM message o WHERE o.chat_jid = %(pn)s AND o.wa_id = m.wa_id AND o.from_me = m.from_me)
    """, {"lid": lid, "pn": pn})
    cur.execute("UPDATE message SET chat_jid = %s WHERE chat_jid = %s", (pn, lid))
    moved = cur.rowcount
    cur.execute("UPDATE message SET sender_jid = %s WHERE sender_jid = %s", (pn, lid))
    cur.execute("SELECT name FROM chat WHERE jid = %s", (lid,))
    old = cur.fetchone()
    if old:
        cur.execute("""
            INSERT INTO chat (jid, kind, name) VALUES (%s, 'direct', %s)
            ON CONFLICT (jid) DO UPDATE SET name = coalesce(chat.name, excluded.name)
        """, (pn, old["name"]))
        cur.execute("DELETE FROM chat WHERE jid = %s", (lid,))
    if moved or old:
        refresh_chats(cur, [pn])
    return moved


def refresh_chats(cur, chat_jids):
    """Counts and first/last time of the given chats, from their messages (the chat row is created if missing)."""
    for jid in set(filter(None, chat_jids)):
        cur.execute("""
            INSERT INTO chat (jid, kind, message_count, first_ts, last_ts)
            SELECT %(jid)s, %(kind)s, count(*), min(ts), max(ts) FROM message WHERE chat_jid = %(jid)s
            ON CONFLICT (jid) DO UPDATE SET message_count = excluded.message_count, first_ts = excluded.first_ts,
                last_ts = excluded.last_ts, updated_at = now()
        """, {"jid": jid, "kind": jids.kind(jid)})


def add_messages(cur, messages, source):
    """Stores WAMessages (BufferJSON form). Returns {"stored": n, "skipped": n, "aliases": n} - counts only."""
    acc = _account(cur)
    me_pn = acc["me_pn"]
    rows, pairs = [], set()
    for msg in messages or []:
        r = message_row(msg, source, me_pn)
        if not r:
            continue
        rows.append(r)
        pairs |= r["pairs"]
    aliases = learn_aliases(cur, pairs, "key_alt") if pairs else 0
    stored, touched = 0, set()
    for r in rows:
        chat = canonical(cur, r["raw_chat_jid"])
        sender = canonical(cur, r["raw_sender_jid"])
        cur.execute("""
            INSERT INTO message (chat_jid, raw_chat_jid, wa_id, from_me, sender_jid, raw_sender_jid, push_name, ts,
                                 type, body, source, raw)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (chat_jid, wa_id, from_me) DO NOTHING
            RETURNING id
        """, (chat, r["raw_chat_jid"], r["wa_id"], r["from_me"], sender, r["raw_sender_jid"], r["push_name"],
              r["ts"], r["type"], r["body"], r["source"], Jsonb(r["raw"])))
        got = cur.fetchone()
        if not got:
            continue
        stored += 1
        touched.add(chat)
        m = r["media"]
        if m:
            cur.execute("""
                INSERT INTO media (message_id, kind, mime, size, seconds, ptt, file_name, media_key, direct_path, url,
                                   file_sha256, file_enc_sha256)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT DO NOTHING
            """, (got["id"], m["kind"], m["mime"], m["size"], m["seconds"], m["ptt"], m["file_name"], m["media_key"],
                  m["direct_path"], m["url"], m["file_sha256"], m["file_enc_sha256"]))
        if r["push_name"] and r["raw_sender_jid"] and not r["from_me"]:
            cur.execute("""
                INSERT INTO contact (jid, notify) VALUES (%s, %s)
                ON CONFLICT (jid) DO UPDATE SET notify = excluded.notify, updated_at = now()
                WHERE contact.notify IS DISTINCT FROM excluded.notify
            """, (r["raw_sender_jid"], r["push_name"]))
    refresh_chats(cur, touched)
    return {"stored": stored, "skipped": len(messages or []) - stored, "aliases": aliases}


def add_chats(cur, chats):
    """Chat metadata (name, subject). Returns how many rows changed."""
    n, pairs = 0, set()
    for c in chats or []:
        if not isinstance(c, dict):
            continue
        raw = jids.normalize(c.get("id") or c.get("jid"))
        if not raw:
            continue
        pairs |= jids.pairs_from_contact({"id": raw, "lid": c.get("lidJid") or c.get("lid"),
                                          "phoneNumber": c.get("pnJid") or c.get("phoneNumber")})
    if pairs:
        learn_aliases(cur, pairs, "chat")
    for c in chats or []:
        if not isinstance(c, dict):
            continue
        raw = jids.normalize(c.get("id") or c.get("jid"))
        if not raw:
            continue
        name = c.get("name") or c.get("subject") or None
        jid = canonical(cur, raw)
        cur.execute("""
            INSERT INTO chat (jid, kind, name) VALUES (%s, %s, %s)
            ON CONFLICT (jid) DO UPDATE SET name = coalesce(excluded.name, chat.name), updated_at = now()
            WHERE excluded.name IS NOT NULL AND chat.name IS DISTINCT FROM excluded.name
        """, (jid, jids.kind(jid), name))
        n += cur.rowcount
    return n


def add_contacts(cur, contacts, source="contact"):
    """Contacts (Baileys 7: id, lid, phoneNumber, name, notify, verifiedName). Returns {"changed", "aliases"}."""
    pairs = set()
    for c in contacts or []:
        pairs |= jids.pairs_from_contact(c)
    aliases = learn_aliases(cur, pairs, source) if pairs else 0
    n = 0
    for c in contacts or []:
        if not isinstance(c, dict):
            continue
        jid = jids.normalize(c.get("id") or c.get("jid"))
        if not jid:
            continue
        name, notify = c.get("name") or None, c.get("notify") or None
        verified = c.get("verifiedName") or c.get("verified_name") or None
        if not (name or notify or verified):
            continue
        cur.execute("""
            INSERT INTO contact (jid, name, notify, verified_name) VALUES (%s, %s, %s, %s)
            ON CONFLICT (jid) DO UPDATE SET name = coalesce(excluded.name, contact.name),
                notify = coalesce(excluded.notify, contact.notify),
                verified_name = coalesce(excluded.verified_name, contact.verified_name), updated_at = now()
            WHERE (excluded.name, excluded.notify, excluded.verified_name)
                  IS DISTINCT FROM (contact.name, contact.notify, contact.verified_name)
        """, (jid, name, notify, verified))
        n += cur.rowcount
    return {"changed": n, "aliases": aliases}


def add_lid_mappings(cur, mappings, source="lid_mapping"):
    """[{lid, pn}] from Baileys (lid-mapping.update, history phoneNumberToLidMappings: {lidJid, pnJid})."""
    pairs = set()
    for m in mappings or []:
        if not isinstance(m, dict):
            continue
        p = jids.pair(m.get("lid") or m.get("lidJid"), m.get("pn") or m.get("pnJid"))
        if p:
            pairs.add(p)
    return learn_aliases(cur, pairs, source)


def set_device_state(cur, state):
    """Returns True when the state changed to logged_out and no alert was sent for this logout yet."""
    cur.execute("SELECT device_state FROM account WHERE id = 1")
    before = cur.fetchone()["device_state"]
    cur.execute("""
        UPDATE account SET device_seen_at = now(),
            device_state_at = CASE WHEN device_state IS DISTINCT FROM %(s)s THEN now() ELSE device_state_at END,
            device_state = %(s)s,
            alert_sent_at = CASE WHEN %(s)s = 'open' THEN NULL ELSE alert_sent_at END
        WHERE id = 1
    """, {"s": state})
    return state == "logged_out" and before != "logged_out"


def unresolved_lids(cur, limit=5000):
    """Lids still without a phone number: chats and senders first (they split conversations), then contacts."""
    cur.execute("""
        SELECT jid FROM (
            SELECT chat_jid AS jid, 0 AS prio FROM message WHERE chat_jid LIKE '%%@lid'
            UNION SELECT sender_jid, 1 FROM message WHERE sender_jid LIKE '%%@lid'
            UNION SELECT jid, 2 FROM contact WHERE jid LIKE '%%@lid'
        ) u
        WHERE NOT EXISTS (SELECT 1 FROM jid_alias a WHERE a.lid = u.jid)
        GROUP BY jid ORDER BY min(prio), jid LIMIT %s
    """, (limit,))
    return [r["jid"] for r in cur.fetchall()]


def stats(cur):
    """Counts for health checks and reports (no content)."""
    cur.execute("""
        SELECT (SELECT count(*) FROM message) AS messages,
               (SELECT count(*) FROM message WHERE from_me) AS own,
               (SELECT count(*) FROM chat) AS chats,
               (SELECT count(*) FROM chat WHERE jid LIKE '%%@lid') AS lid_chats,
               (SELECT count(*) FROM message WHERE chat_jid LIKE '%%@lid') AS lid_messages,
               (SELECT count(*) FROM jid_alias) AS aliases,
               (SELECT count(*) FROM contact) AS contacts,
               (SELECT count(*) FROM media) AS media,
               (SELECT count(*) FROM media WHERE kind = 'audio' AND ptt) AS voice_notes,
               (SELECT count(*) FROM media WHERE media_key IS NOT NULL AND direct_path IS NOT NULL) AS media_refs,
               (SELECT count(*) FROM media WHERE stored_path IS NOT NULL) AS media_stored,
               (SELECT count(*) FROM media WHERE text_kind = 'transcript') AS media_transcribed,
               (SELECT count(*) FROM media WHERE text_kind = 'description') AS media_described,
               (SELECT count(*) FROM media WHERE text IS NULL AND text_error IS NOT NULL) AS media_text_failed,
               (SELECT count(*) FROM media WHERE reupload_wanted_at IS NOT NULL) AS media_reupload_queued
    """)
    return dict(cur.fetchone())
