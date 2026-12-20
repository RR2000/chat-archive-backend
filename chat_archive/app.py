"""The Flask app. Two ports in one process:

- public port (8080, swag in front): /health and the read-only API /api/v1/* for Zitadel tokens (Claude's
  raoul-claude, Raoul). GET only. Every request is logged in read_log and as one JSON line on stdout: who, route
  without values, status, number of results, duration. Never message content, names or search words.
- internal port (CA_INTERNAL_PORT, 8081, never published): /internal/* for the device container, bearer
  CA_INGEST_TOKEN. The device sends what Baileys gives (messages, chats, contacts, lid mappings, state) and all the
  normalization happens here, in one place.
"""
import hmac
import json
import logging
import sys
import time
from datetime import UTC, datetime

from flask import Flask, Response, g, jsonify, request

from . import auth, db, media, mediastore, notify, reupload, store
from . import config as config_mod

log = logging.getLogger("chat_archive")
MAX_LIMIT = 500


def create_app(cfg=None):
    cfg = cfg or config_mod.load()
    app = Flask(__name__)
    app.config["CA"] = cfg
    app.config["MAX_CONTENT_LENGTH"] = cfg["MAX_INGEST_BYTES"]
    app.json.sort_keys = False
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s")
    db.init(cfg)

    def internal():
        return str(request.environ.get("SERVER_PORT")) == str(cfg["INTERNAL_PORT"])

    @app.before_request
    def split_ports():
        g.t0 = time.monotonic()
        is_internal_route = request.path.startswith("/internal/")
        if is_internal_route != internal():
            return jsonify(error="not_found"), 404
        if is_internal_route:
            tok = request.headers.get("Authorization", "")
            want = cfg["INGEST_TOKEN"]
            if not want or len(want) < 32 or not hmac.compare_digest(tok.encode(), f"Bearer {want}".encode()):
                return jsonify(error="unauthorized"), 401
        elif request.path.startswith("/api/"):
            g.audit = {"route": request.url_rule.rule if request.url_rule else "?", "results": None}
            try:
                g.who = auth.principal(cfg, request.headers.get("Authorization"))
                auth.require_owner(cfg, g.who)
            except auth.AuthError as e:
                g.who = g.get("who") or ("", "", "")
                return jsonify(error=e.code), e.status
        return None

    @app.after_request
    def audit(resp):
        a = g.get("audit")
        if a is not None:
            who = g.get("who") or ("", "", "")
            ms = int((time.monotonic() - g.t0) * 1000)
            entry = {"ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "who": who[0], "user": who[1],
                     "acts_for": who[2], "method": request.method, "route": a["route"], "status": resp.status_code,
                     "results": a["results"], "ms": ms}
            print("audit " + json.dumps(entry), flush=True)
            try:
                with db.tx() as cur:
                    cur.execute("""INSERT INTO read_log (subject, subject_name, acts_for, route, status, results,
                                   duration_ms) VALUES (%s, %s, %s, %s, %s, %s, %s)""",
                                (who[0] or None, who[1] or None, who[2] or None, a["route"], resp.status_code,
                                 a["results"], ms))
            except Exception as e:
                log.warning("read_log not written: %s", type(e).__name__)
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        return resp

    def results(n):
        if g.get("audit") is not None:
            g.audit["results"] = n

    def limit_arg(default=100):
        try:
            return max(1, min(MAX_LIMIT, int(request.args.get("limit", default))))
        except ValueError:
            return default

    def offset_arg():
        try:
            return max(0, int(request.args.get("offset", 0)))
        except ValueError:
            return 0

    def ts_arg(name):
        v = request.args.get(name)
        if not v:
            return None
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            return "bad"
        return d if d.tzinfo else d.replace(tzinfo=UTC)

    # --- public -----------------------------------------------------------------------------------------------------
    @app.get("/health")
    def health():
        if not db.ping():
            return jsonify(ok=False), 503
        with db.tx() as cur:
            cur.execute("""SELECT device_state, extract(epoch FROM now() - device_seen_at)::int AS silent
                           FROM account WHERE id = 1""")
            a = cur.fetchone()
        stale = a["silent"] is None or a["silent"] > cfg["DEVICE_STALE_SECONDS"]
        return jsonify(ok=True, device=a["device_state"], device_stale=stale)

    @app.get("/api/v1/stats")
    def api_stats():
        with db.tx() as cur:
            s = store.stats(cur)
            cur.execute("SELECT device_state, device_state_at, device_seen_at FROM account WHERE id = 1")
            s["device"] = cur.fetchone()
        results(1)
        return jsonify(s)

    @app.get("/api/v1/chats")
    def api_chats():
        q = (request.args.get("q") or "").strip()
        lim, off = limit_arg(), offset_arg()
        with db.tx() as cur:
            cur.execute("""
                SELECT c.jid, c.kind, coalesce(c.name, cv.name, cv.notify, cv.verified_name) AS name,
                       c.message_count, c.first_ts, c.last_ts,
                       (SELECT array_agg(a.lid) FROM jid_alias a WHERE a.pn = c.jid) AS lids
                FROM chat c LEFT JOIN contact_view cv ON cv.jid = c.jid
                WHERE %(q)s = '' OR coalesce(c.name, cv.name, cv.notify, cv.verified_name, '') ILIKE %(like)s
                      OR c.jid ILIKE %(like)s
                ORDER BY c.last_ts DESC NULLS LAST, c.jid
                LIMIT %(lim)s OFFSET %(off)s
            """, {"q": q, "like": f"%{q}%", "lim": lim, "off": off})
            rows = cur.fetchall()
        results(len(rows))
        return jsonify(chats=rows)

    def message_select(where, params, order="m.ts DESC, m.id DESC"):
        return f"""
            SELECT m.id, m.chat_jid, m.wa_id, m.from_me, m.sender_jid,
                   coalesce(cv.name, cv.notify, m.push_name) AS sender_name, m.ts, m.type, m.body, m.source,
                   CASE WHEN md.message_id IS NULL THEN NULL ELSE json_build_object(
                       'kind', md.kind, 'mime', md.mime, 'size', md.size, 'seconds', md.seconds, 'voice_note', md.ptt,
                       'file_name', md.file_name, 'downloadable', md.media_key IS NOT NULL AND md.direct_path IS NOT NULL,
                       'stored', md.stored_path IS NOT NULL,
                       -- the text of the media (worker chat_archive.mediatext): what was said, or what the image shows
                       'text', md.text, 'text_kind', md.text_kind, 'text_language', md.text_language,
                       'transcript', CASE WHEN md.text_kind = 'transcript' THEN md.text END,
                       'description', CASE WHEN md.text_kind = 'description' THEN md.text END,
                       -- the original, fetched through the device while WhatsApp still has it
                       'url', CASE WHEN (md.media_key IS NOT NULL AND md.direct_path IS NOT NULL)
                                        OR md.stored_path IS NOT NULL
                                   THEN '/api/v1/messages/' || m.id || '/media' END) END AS media
            FROM message m
            LEFT JOIN media md ON md.message_id = m.id
            LEFT JOIN contact_view cv ON cv.jid = m.sender_jid
            WHERE {where}
            ORDER BY {order}
            LIMIT %(lim)s OFFSET %(off)s
        """, params

    @app.get("/api/v1/chats/<path:jid>/messages")
    def api_chat_messages(jid):
        before, after = ts_arg("before"), ts_arg("after")
        if "bad" in (before, after):
            return jsonify(error="bad_timestamp"), 400
        with db.tx() as cur:
            canon = store.canonical(cur, jid.strip())
            sql, params = message_select(
                "m.chat_jid = %(jid)s AND (%(before)s::timestamptz IS NULL OR m.ts < %(before)s)"
                " AND (%(after)s::timestamptz IS NULL OR m.ts > %(after)s)",
                {"jid": canon, "before": before, "after": after, "lim": limit_arg(), "off": offset_arg()})
            cur.execute(sql, params)
            rows = cur.fetchall()
        results(len(rows))
        return jsonify(chat=canon, messages=rows)

    @app.get("/api/v1/search")
    def api_search():
        q = (request.args.get("q") or "").strip()
        if not q or len(q) > 500:
            return jsonify(error="q_required"), 400
        chat = (request.args.get("chat") or "").strip()
        with db.tx() as cur:
            canon = store.canonical(cur, chat) if chat else ""
            sql, params = message_select(
                "(m.tsv @@ websearch_to_tsquery('italian', %(q)s) OR md.tsv @@ websearch_to_tsquery('italian', %(q)s))"
                " AND (%(chat)s = '' OR m.chat_jid = %(chat)s)",
                {"q": q, "chat": canon, "lim": limit_arg(50), "off": offset_arg()})
            cur.execute(sql, params)
            rows = cur.fetchall()
        results(len(rows))
        return jsonify(messages=rows)

    @app.get("/api/v1/messages/<int:mid>")
    def api_message(mid):
        with db.tx() as cur:
            sql, params = message_select("m.id = %(id)s", {"id": mid, "lim": 1, "off": 0})
            cur.execute(sql, params)
            row = cur.fetchone()
        results(1 if row else 0)
        if not row:
            return jsonify(error="not_found"), 404
        return jsonify(row)

    @app.get("/api/v1/messages/<int:mid>/media")
    def api_media(mid):
        """The decrypted file of a message, fetched now through the device. One message per request, never in bulk;
        with CA_MEDIA_STORE=on-fetch the bytes are also kept as an encrypted copy on the media share, which is served
        first next time. Its link is the "url" of the media in every message the API returns.

        A link WhatsApp no longer serves answers 410 "expired" and the message joins the queue of the re-upload batch
        (chat_archive/reupload.py). With ?reupload=1 the phone is asked now to upload it again (a "Finished syncing"
        notification on the phone), at most CA_REUPLOAD_API_PER_HOUR an hour, else 429 "reupload_rate_limited"."""
        with db.tx() as cur:
            cur.execute("""SELECT m.raw, md.mime, md.kind, md.size, md.stored_path FROM message m
                           JOIN media md ON md.message_id = m.id
                           WHERE m.id = %s AND ((md.media_key IS NOT NULL AND md.direct_path IS NOT NULL)
                                                OR md.stored_path IS NOT NULL)""", (mid,))
            row = cur.fetchone()
        if not row:
            results(0)
            return jsonify(error="no_media"), 404
        data = None
        if row["stored_path"] and mediastore.enabled(cfg):
            # the encrypted copy on the media share: no device, works after WhatsApp dropped the file
            try:
                data = mediastore.get(cfg, row["stored_path"])
            except mediastore.StoreError as e:
                log.warning("media store: message %s copy not readable (%s), asking the device", mid, e)
        if data is not None:
            results(1)
            return Response(data, mimetype=(row["mime"] or "application/octet-stream").split(";")[0].strip(),
                            headers={"Content-Disposition": f'attachment; filename="{mid}.{row["kind"]}"'})
        if row["size"] and row["size"] > cfg["MAX_MEDIA_BYTES"]:
            results(0)
            return jsonify(error="too_big"), 413
        try:
            try:
                data = media.fetch(cfg, row["raw"])
            except media.FetchError as e:
                if e.code != "expired":
                    raise
                with db.tx() as cur:
                    reupload.queue(cur, mid)
                if request.args.get("reupload") != "1":
                    results(0)
                    return jsonify(error="expired", reupload="queued for the night batch; ?reupload=1 asks the phone "
                                   f"now (at most {cfg['REUPLOAD_API_PER_HOUR']} an hour)"), 410
                try:
                    raw = reupload.single(cfg, mid, row["raw"])
                except reupload.RateLimited:
                    results(0)
                    return jsonify(error="reupload_rate_limited"), 429
                if raw is None:
                    results(0)
                    return jsonify(error="media_gone"), 410
                data = media.fetch(cfg, raw)
        except media.FetchError as e:
            if e.from_device and e.code != "expired":
                with db.tx() as cur:
                    cur.execute("UPDATE media SET fetch_error = %s WHERE message_id = %s", (e.code, mid))
            results(0)
            return jsonify(error=e.code), (413 if e.code == "too_big" else 410 if e.code == "expired"
                                           else 503 if e.transient else 502)
        with db.tx() as cur:
            cur.execute("UPDATE media SET fetch_error = NULL WHERE message_id = %s", (mid,))
        mediastore.keep(cfg, mid, data)
        results(1)
        return Response(data, mimetype=(row["mime"] or "application/octet-stream").split(";")[0].strip(),
                        headers={"Content-Disposition": f'attachment; filename="{mid}.{row["kind"]}"'})

    @app.get("/api/v1/contacts")
    def api_contacts():
        q = (request.args.get("q") or "").strip()
        with db.tx() as cur:
            cur.execute("""
                SELECT jid, name, notify, verified_name, raw_jids FROM contact_view
                WHERE %(q)s = '' OR coalesce(name, '') ILIKE %(like)s OR coalesce(notify, '') ILIKE %(like)s
                      OR jid ILIKE %(like)s
                ORDER BY coalesce(name, notify, jid) LIMIT %(lim)s OFFSET %(off)s
            """, {"q": q, "like": f"%{q}%", "lim": limit_arg(), "off": offset_arg()})
            rows = cur.fetchall()
        results(len(rows))
        return jsonify(contacts=rows)

    # --- internal (device) ------------------------------------------------------------------------------------------
    @app.post("/internal/ingest")
    def ingest():
        body = request.get_json(silent=True)
        if not isinstance(body, dict) or not isinstance(body.get("items", []), list):
            return jsonify(error="bad_request"), 400
        kind, items = body.get("kind"), body.get("items") or []
        source = body.get("source") if body.get("source") in ("history", "live", "append") else "live"
        with db.tx() as cur:
            me = body.get("me") or {}
            if me:
                store.set_me(cur, me.get("pn"), me.get("lid"))
            if kind == "messages":
                out = store.add_messages(cur, items, source)
            elif kind == "chats":
                out = {"changed": store.add_chats(cur, items)}
            elif kind == "contacts":
                out = store.add_contacts(cur, items)
            elif kind == "lid-mappings":
                out = {"aliases": store.add_lid_mappings(cur, items, body.get("mapping_source") or "lid_mapping")}
            else:
                return jsonify(error="bad_kind"), 400
        log.info("ingest %s %s: %s", kind, source, json.dumps(out))
        return jsonify(out)

    @app.post("/internal/state")
    def state():
        body = request.get_json(silent=True) or {}
        s = body.get("state")
        if s not in ("waiting_qr", "connecting", "open", "closed", "logged_out"):
            return jsonify(error="bad_state"), 400
        with db.tx() as cur:
            if body.get("me"):
                store.set_me(cur, body["me"].get("pn"), body["me"].get("lid"))
            alert = store.set_device_state(cur, s)
            if alert:
                cur.execute("UPDATE account SET alert_sent_at = now() WHERE id = 1")
        if alert:
            env = f" ({cfg['ENV_LABEL']})" if cfg["ENV_LABEL"] else ""
            notify.home_assistant(cfg, f"WhatsApp archive{env}: device logged out",
                                  "The linked device of chat-archive was logged out. Nothing is archived until it is "
                                  "linked again (new QR, with the phone).", level="critical", tag="chat-archive-logout")
            log.warning("device logged out: alert sent")
        return jsonify(ok=True)

    @app.get("/internal/unresolved-lids")
    def unresolved_lids():
        with db.tx() as cur:
            lids = store.unresolved_lids(cur)
        return jsonify(lids=lids)

    @app.get("/internal/health")
    def internal_health():
        return jsonify(ok=db.ping())

    @app.errorhandler(404)
    def not_found(_e):
        return jsonify(error="not_found"), 404

    @app.errorhandler(405)
    def not_allowed(_e):
        return jsonify(error="read_only"), 405

    @app.errorhandler(413)
    def too_big(_e):
        return jsonify(error="too_big"), 413

    return app
