import json
from unittest import mock

from chat_archive import db, store
from tests.conftest import FRIEND_LID, FRIEND_PN, GROUP, ME, internal_client, wa

GOOD = {"Authorization": "Bearer good"}


def seed():
    with db.tx() as cur:
        store.set_me(cur, pn=ME)
        store.add_contacts(cur, [{"id": FRIEND_PN, "name": "Friend"}])
        store.add_messages(cur, [wa(FRIEND_PN, "A", from_me=True, text="andiamo a mangiare la pizza", ts=1760000001),
                                 wa(FRIEND_LID, "B", text="ho mangiato due pizze", ts=1760000002),
                                 wa(GROUP, "C", participant=FRIEND_PN, text="niente", ts=1760000003)], "live")
        store.add_lid_mappings(cur, [{"lid": FRIEND_LID, "pn": FRIEND_PN}])


def test_token_checks(public):
    assert public.get("/api/v1/stats").status_code == 401
    assert public.get("/api/v1/stats", headers={"Authorization": "Bearer nope"}).status_code == 401
    assert public.get("/api/v1/stats", headers={"Authorization": "Bearer inactive"}).status_code == 401
    assert public.get("/api/v1/stats", headers={"Authorization": "Bearer otherproject"}).status_code == 401
    r = public.get("/api/v1/stats", headers={"Authorization": "Bearer norole"})
    assert r.status_code == 403 and r.json["error"] == "API_NO_ROLE"
    assert public.get("/api/v1/stats", headers=GOOD).status_code == 200


def test_only_the_owner(app, public):
    # the owner's own token and a machine user acting for the owner
    assert public.get("/api/v1/stats", headers={"Authorization": "Bearer owner"}).status_code == 200
    assert public.get("/api/v1/stats", headers=GOOD).status_code == 200
    # api.read is not enough: somebody else, or a machine user acting for somebody else
    for tok in ("stranger", "actsforother"):
        r = public.get("/api/v1/stats", headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 403 and r.json["error"] == "NOT_OWNER"
        r = public.get("/api/v1/search?q=pizza", headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 403 and r.json["error"] == "NOT_OWNER"
    # no owner in the API application's file (an older auth config): nobody, never everybody
    path = app.config["CA"]["API_CLIENT_FILE"]
    before = open(path, encoding="utf-8").read()
    data = json.loads(before)
    data.pop("owner_subject")
    try:
        open(path, "w", encoding="utf-8").write(json.dumps(data))
        r = public.get("/api/v1/stats", headers=GOOD)
        assert r.status_code == 403 and r.json["error"] == "NOT_OWNER"
    finally:
        open(path, "w", encoding="utf-8").write(before)


def test_refusals_are_logged_with_the_caller(public):
    public.get("/api/v1/stats", headers={"Authorization": "Bearer stranger"})
    with db.tx() as cur:
        cur.execute("SELECT subject, subject_name, acts_for, status FROM read_log ORDER BY id")
        rows = cur.fetchall()
    assert rows == [{"subject": "333", "subject_name": "friend", "acts_for": None, "status": 403}]


def test_read_only_and_ports(public):
    assert public.post("/api/v1/chats", headers=GOOD).status_code == 405
    assert public.delete("/api/v1/messages/1", headers=GOOD).status_code == 405
    # the ingest is not reachable on the public port, the API not on the internal one
    assert public.post("/internal/ingest", json={}).status_code == 404


def test_internal_requires_token(app):
    c = internal_client(app, token=None)
    assert c.post("/internal/ingest", json={"kind": "messages", "items": []}).status_code == 401
    assert c.post("/internal/ingest", json={}, headers={"Authorization": "Bearer " + "x" * 40}).status_code == 401
    assert internal_client(app).get("/api/v1/stats", headers=GOOD).status_code == 404


def test_chats_merged_and_messages(public):
    seed()
    r = public.get("/api/v1/chats", headers=GOOD)
    assert [(c["jid"], c["message_count"], c["name"]) for c in r.json["chats"]] == [
        (GROUP, 1, None), (FRIEND_PN, 2, "Friend")]
    assert r.json["chats"][1]["lids"] == [FRIEND_LID]
    # asking by the lid gives the merged conversation
    r = public.get(f"/api/v1/chats/{FRIEND_LID}/messages", headers=GOOD)
    assert r.json["chat"] == FRIEND_PN
    assert [m["wa_id"] for m in r.json["messages"]] == ["B", "A"]
    assert r.json["messages"][0]["sender_name"] == "Friend"
    r = public.get(f"/api/v1/chats/{FRIEND_PN}/messages?before=2025-10-09T08:53:22Z", headers=GOOD)
    assert [m["wa_id"] for m in r.json["messages"]] == ["A"]
    assert public.get(f"/api/v1/chats/{FRIEND_PN}/messages?before=x", headers=GOOD).status_code == 400


def test_italian_search(public):
    seed()
    r = public.get("/api/v1/search?q=pizza", headers=GOOD)
    assert sorted(m["wa_id"] for m in r.json["messages"]) == ["A", "B"]
    r = public.get(f"/api/v1/search?q=mangiare&chat={FRIEND_LID}", headers=GOOD)
    assert sorted(m["wa_id"] for m in r.json["messages"]) == ["A", "B"]
    assert public.get("/api/v1/search", headers=GOOD).status_code == 400


def test_reads_are_logged_without_content(public):
    seed()
    public.get("/api/v1/search?q=pizza", headers=GOOD)
    public.get("/api/v1/stats")
    with db.tx() as cur:
        cur.execute("SELECT subject, subject_name, acts_for, route, status, results FROM read_log ORDER BY id")
        rows = cur.fetchall()
    assert rows == [
        {"subject": "111", "subject_name": "raoul-claude", "acts_for": "222", "route": "/api/v1/search",
         "status": 200, "results": 2},
        {"subject": None, "subject_name": None, "acts_for": None, "route": "/api/v1/stats", "status": 401,
         "results": None}]


def test_message_and_contacts(public):
    seed()
    r = public.get("/api/v1/messages/1", headers=GOOD)
    assert r.json["wa_id"] == "A" and r.json["media"] is None
    assert public.get("/api/v1/messages/999", headers=GOOD).status_code == 404
    r = public.get("/api/v1/contacts?q=fri", headers=GOOD)
    assert [c["jid"] for c in r.json["contacts"]] == [FRIEND_PN]


def test_ingest_and_state(internal, public):
    r = internal.post("/internal/ingest", json={"kind": "messages", "source": "live", "me": {"pn": ME},
                                                "items": [wa(FRIEND_LID, "Z1")]})
    assert r.json == {"stored": 1, "skipped": 0, "aliases": 0}
    r = internal.post("/internal/ingest", json={"kind": "lid-mappings", "items": [{"lid": FRIEND_LID, "pn": FRIEND_PN}]})
    assert r.json == {"aliases": 1}
    r = internal.post("/internal/ingest", json={"kind": "contacts", "items": [{"id": FRIEND_PN, "name": "F"}]})
    assert r.json["changed"] == 1
    r = internal.post("/internal/ingest", json={"kind": "chats", "items": [{"id": GROUP, "subject": "G"}]})
    assert r.json == {"changed": 1}
    assert internal.post("/internal/ingest", json={"kind": "nope"}).status_code == 400
    with mock.patch("chat_archive.notify.urllib.request.urlopen") as up:
        assert internal.post("/internal/state", json={"state": "open"}).status_code == 200
        assert public.get("/health").json == {"ok": True, "device": "open", "device_stale": False}
        internal.post("/internal/state", json={"state": "logged_out"})
        internal.post("/internal/state", json={"state": "logged_out"})
        import time
        for _ in range(50):
            if up.call_count:
                break
            time.sleep(0.02)
        assert up.call_count == 1
        req = up.call_args[0][0]
        assert req.full_url == "http://home-assistant.invalid:8123/api/webhook/hook"
    assert internal.post("/internal/state", json={"state": "weird"}).status_code == 400


def test_health_without_device(public):
    assert public.get("/health").json == {"ok": True, "device": "unknown", "device_stale": True}


def test_unresolved_lids(internal):
    with db.tx() as cur:
        store.add_messages(cur, [wa(FRIEND_LID, "U1"), wa(GROUP, "U2", participant="222@lid")], "live")
        store.add_contacts(cur, [{"id": "333@lid", "notify": "x"}])
    assert internal.get("/internal/unresolved-lids").json == {"lids": [FRIEND_LID, "222@lid", "333@lid"]}
    internal.post("/internal/ingest", json={"kind": "lid-mappings", "mapping_source": "lid_store",
                                            "items": [{"lid": FRIEND_LID, "pn": FRIEND_PN}]})
    assert internal.get("/internal/unresolved-lids").json == {"lids": ["222@lid", "333@lid"]}


class FakeDevice:
    """The device: POST /media returns fixed bytes, or an error status (a message whose directPath starts with
    /renewed is always served: its link came from a re-upload); POST /reupload answers each message with
    reupload_answer(message) (default: a new link)."""

    def __init__(self):
        import json
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        outer = self
        self.status, self.calls, self.reupload_status = 200, [], 200
        self.reupload_answer = lambda m: {"ok": True, "directPath": f"/renewed/{m['key']['id']}?oe=7FFFFFFF",
                                          "url": None}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.calls.append((self.path, self.headers.get("Authorization"), body))
                if self.path == "/reupload":
                    req = json.loads(body)
                    payload = json.dumps({"results": [outer.reupload_answer(m) for m in req["messages"]]}).encode()
                    self.send_response(outer.reupload_status)
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                status = 200 if b'"directPath": "/renewed/' in body else outer.status
                payload = b"OggS-fake-voice" if status == 200 else b'{"error":"x"}'
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


def test_media_on_demand(app, public):
    dev = FakeDevice()
    app.config["CA"]["DEVICE_URL"] = dev.url
    voice = {"key": {"remoteJid": FRIEND_PN, "id": "V1"}, "messageTimestamp": "1760000000",
             "message": {"audioMessage": {"ptt": True, "seconds": 3, "mimetype": "audio/ogg; codecs=opus",
                                          "mediaKey": "a2V5", "directPath": "/p", "fileLength": "15"}}}
    with db.tx() as cur:
        store.add_messages(cur, [voice, wa(FRIEND_PN, "T1")], "live")
    r = public.get("/api/v1/messages/1/media", headers=GOOD)
    assert r.status_code == 200 and r.data == b"OggS-fake-voice" and r.mimetype == "audio/ogg"
    path, auth_header, body = dev.calls[0]
    assert path == "/media" and auth_header == "Bearer " + "I" * 40 and b'"V1"' in body
    assert public.get("/api/v1/messages/2/media", headers=GOOD).status_code == 404
    dev.status = 503
    r = public.get("/api/v1/messages/1/media", headers=GOOD)
    assert r.status_code == 503 and r.json["error"] == "device_not_connected"
    with db.tx() as cur:
        cur.execute("SELECT fetch_error FROM media WHERE message_id = 1")
        assert cur.fetchone()["fetch_error"] == "device_not_connected"
    assert public.get("/api/v1/messages/1/media").status_code == 401
    dev.srv.shutdown()
