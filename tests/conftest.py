"""Test fixtures: a real Postgres (CA_TEST_DB_*; CI: the service container, already migrated by Flyway; on a PC the
migrations are applied here if the schema is missing), a fake Zitadel introspection endpoint, the Flask app.
All data here is synthetic."""
import glob
import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import psycopg
import pytest
from flask.testing import FlaskClient

from chat_archive import auth, db
from chat_archive import config as config_mod
from chat_archive.app import create_app

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = {
    "host": os.environ.get("CA_TEST_DB_HOST", "127.0.0.1"),
    "port": int(os.environ.get("CA_TEST_DB_PORT", "5432")),
    "dbname": os.environ.get("CA_TEST_DB_NAME", "chat_archive"),
    "user": os.environ.get("CA_TEST_DB_USER", "chat_archive"),
    "password": os.environ.get("CA_TEST_DB_PASSWORD", "chat_archive"),
}
INGEST_TOKEN = "I" * 40
PROJECT_ID = "300000000000000001"
OWNER = "222"  # the archive's owner; "good" is raoul-claude, acting for the owner (acts_for MjIy = base64 of 222)
TOKENS = {
    "good": {"active": True, "sub": "111", "username": "raoul-claude", "aud": [PROJECT_ID, "x"],
             f"urn:zitadel:iam:org:project:{PROJECT_ID}:roles": {"api.read": {}},
             "urn:zitadel:iam:user:metadata": {"acts_for": "MjIy"}},
    # the owner's own token (the assistant on ai. passes the user's Zitadel token: no acts_for)
    "owner": {"active": True, "sub": OWNER, "username": "raoul", "aud": [PROJECT_ID],
              f"urn:zitadel:iam:org:project:{PROJECT_ID}:roles": {"api.read": {}}},
    # api.read but somebody else: another user of ai., a machine user acting for another person
    "stranger": {"active": True, "sub": "333", "username": "friend", "aud": [PROJECT_ID],
                 f"urn:zitadel:iam:org:project:{PROJECT_ID}:roles": {"api.read": {}}},
    "actsforother": {"active": True, "sub": "114", "username": "other-claude", "aud": [PROJECT_ID],
                     f"urn:zitadel:iam:org:project:{PROJECT_ID}:roles": {"api.read": {}},
                     "urn:zitadel:iam:user:metadata": {"acts_for": "NDQ0"}},
    "norole": {"active": True, "sub": "112", "aud": [PROJECT_ID]},
    "otherproject": {"active": True, "sub": "113", "aud": ["999"],
                     "urn:zitadel:iam:org:project:roles": {"api.read": {}}},
    "inactive": {"active": False},
}


class FakeZitadel:
    def start(self):
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                n = int(self.headers.get("Content-Length", 0))
                body = self.rfile.read(n).decode()
                tok = dict(p.split("=", 1) for p in body.split("&") if "=" in p).get("token", "")
                data = dict(TOKENS.get(tok, {"active": False}))
                if data.get("active"):
                    data["iss"] = outer.issuer
                raw = json.dumps(data).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.issuer = f"http://127.0.0.1:{self.srv.server_port}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        return self

    def stop(self):
        self.srv.shutdown()


def migrate_if_needed():
    with psycopg.connect(**DB, autocommit=True) as c:
        if c.execute("SELECT to_regclass('public.message')").fetchone()[0]:
            return
        for f in sorted(glob.glob(os.path.join(ROOT, "migrations", "V*__*.sql")),
                        key=lambda p: int(re.match(r"V(\d+)__", os.path.basename(p)).group(1))):
            c.execute(open(f, encoding="utf-8").read())


@pytest.fixture(scope="session")
def zitadel():
    z = FakeZitadel().start()
    yield z
    z.stop()


@pytest.fixture(scope="session")
def app(zitadel, tmp_path_factory):
    migrate_if_needed()
    client_file = tmp_path_factory.mktemp("api") / "client.json"
    client_file.write_text(json.dumps({"client_id": "c", "client_secret": "s", "project_id": PROJECT_ID,
                                       "owner_subject": OWNER}))
    env = {
        "CA_INGEST_TOKEN": INGEST_TOKEN, "CA_OIDC_ISSUER": zitadel.issuer, "CA_API_CLIENT_FILE": str(client_file),
        "CA_HA_WEBHOOK_BASE": "http://home-assistant.invalid:8123/api/webhook/", "CA_HA_WEBHOOK_ID": "hook",
        "CA_ENV_LABEL": "test",
        "DB_HOST": DB["host"], "DB_PORT": str(DB["port"]), "DB_NAME": DB["dbname"], "DB_USER": DB["user"],
        "DB_PASSWORD": DB["password"],
    }
    a = create_app(config_mod.load(env))
    a.config["TESTING"] = True
    yield a
    db.close()


@pytest.fixture(autouse=True)
def clean(app):
    with db.tx() as cur:
        cur.execute("""TRUNCATE message, media, chat, contact, jid_alias, read_log, import_run, reupload_run
                       RESTART IDENTITY CASCADE""")
        cur.execute("""UPDATE account SET me_pn = NULL, me_lid = NULL, device_state = 'unknown', device_state_at = NULL,
                       device_seen_at = NULL, alert_sent_at = NULL""")
    auth.clear_cache()
    yield


@pytest.fixture
def public(app):
    return app.test_client()


class InternalClient(FlaskClient):
    """Requests on the internal port (the device container's side)."""

    def open(self, *args, **kwargs):
        kwargs.setdefault("base_url", "http://chat-archive_backend:8081")
        return super().open(*args, **kwargs)


def internal_client(app, token=INGEST_TOKEN):
    c = InternalClient(app, app.response_class, use_cookies=False)
    if token:
        c.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    return c


@pytest.fixture
def internal(app):
    return internal_client(app)


ME = "390000000001@s.whatsapp.net"
FRIEND_PN = "390000000002@s.whatsapp.net"
FRIEND_LID = "111111111111111@lid"
GROUP = "120363000000000001@g.us"


def wa(chat, wid, from_me=False, text="ciao", ts=1760000000, participant=None, push=None, **key_extra):
    """A synthetic WAMessage in the shapes Baileys uses."""
    key = {"remoteJid": chat, "fromMe": from_me, "id": wid, **key_extra}
    if participant:
        key["participant"] = participant
    m = {"key": key, "messageTimestamp": str(ts), "message": {"conversation": text}}
    if push:
        m["pushName"] = push
    return m
