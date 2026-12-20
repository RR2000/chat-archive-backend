"""The worker of the media text (chat_archive.mediatext) against a fake device and a fake AI gateway. Synthetic data only:
the "audio" and the "image" are a few fixed bytes, the transcript and the description are made up here."""
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from chat_archive import db, mediatext, store
from tests.conftest import FRIEND_PN, ME, wa
from tests.test_api import GOOD, FakeDevice

TRANSCRIPT = "domani porto la torta di mele alle otto"
DESCRIPTION = 'Una tazza di caffè su un tavolo di legno, con la scritta "buongiorno".'


class FakeGateway:
    """POST /v1/audio/transcriptions and /v1/chat/completions of the AI gateway: fixed answers, or an error status."""

    def __init__(self):
        outer = self
        self.status, self.calls = 200, []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                outer.calls.append((self.path, self.headers.get("Authorization"), self.headers.get("Content-Type"), body))
                if outer.status != 200:
                    out = {"error": {"message": "Il modello di casa è spento"}}
                elif self.path.endswith("/audio/transcriptions"):
                    out = {"text": f" {TRANSCRIPT}\n", "language": "italian", "duration": 4.0}
                else:
                    out = {"model": "qwen-9b", "choices": [{"message": {"role": "assistant", "content": DESCRIPTION}}]}
                raw = json.dumps(out).encode()
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_port}/v1"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()


@pytest.fixture
def env(app):
    dev, gw = FakeDevice(), FakeGateway()
    cfg = dict(app.config["CA"], DEVICE_URL=dev.url, AI_BASE=gw.url, AI_KEY="k" * 48, TEXT_PAUSE_SECONDS=5,
               TEXT_RETRY_SECONDS=600, TEXT_DEVICE_RETRY_SECONDS=60)
    yield cfg, dev, gw
    dev.srv.shutdown()
    gw.srv.shutdown()


def media_msg(wid, ts, kind="audio"):
    if kind == "audio":
        content = {"audioMessage": {"ptt": True, "seconds": 4, "mimetype": "audio/ogg; codecs=opus",
                                    "mediaKey": "a2V5", "directPath": "/p", "fileLength": "15"}}
    elif kind == "image":
        content = {"imageMessage": {"mimetype": "image/jpeg", "mediaKey": "a2V5", "directPath": "/i",
                                    "fileLength": "15", "caption": "guarda"}}
    else:
        content = {"videoMessage": {"mimetype": "video/mp4", "seconds": 3, "mediaKey": "a2V5", "directPath": "/v",
                                    "fileLength": "15"}}
    return {"key": {"remoteJid": FRIEND_PN, "fromMe": False, "id": wid}, "messageTimestamp": str(int(ts)),
            "message": content}


def seed():
    now = time.time()
    with db.tx() as cur:
        store.set_me(cur, pn=ME)
        store.add_messages(cur, [
            media_msg("OLD", now - 40 * 86400),             # 1: older than the backfill window
            media_msg("VOICE", now - 7200),                 # 2: two hours ago
            media_msg("IMG", now - 60, kind="image"),       # 3: live, newest
            media_msg("VID", now - 30, kind="video"),       # 4: videos are skipped
            wa(FRIEND_PN, "TXT", ts=int(now)),              # 5: no media
        ], "live")


def row(mid):
    with db.tx() as cur:
        cur.execute("""SELECT text, text_kind, text_language, text_model, text_error, text_attempts,
                              text_next_at > now() AS later FROM media WHERE message_id = %s""", (mid,))
        return cur.fetchone()


def test_newest_first_then_backfill_then_idle(env, public, caplog):
    cfg, dev, gw = env
    seed()
    caplog.set_level(logging.INFO)
    # the live image first, no pause after it
    assert mediatext.run_once(cfg) == ("done", 0)
    path, auth, ctype, body = gw.calls[0]
    assert path == "/v1/chat/completions" and auth == "Bearer " + "k" * 48 and ctype == "application/json"
    req = json.loads(body)
    assert req["model"] == "qwen-9b"
    parts = req["messages"][0]["content"]
    assert parts[1]["image_url"]["url"] == "data:image/jpeg;base64,T2dnUy1mYWtlLXZvaWNl"  # the device's bytes
    assert "italiano" in parts[0]["text"]
    assert row(3)["text"] == DESCRIPTION and row(3)["text_kind"] == "description"
    # then the voice note of two hours ago, with the pause of the backfill after it
    assert mediatext.run_once(cfg) == ("done", 5)
    path, _, ctype, body = gw.calls[1]
    assert path == "/v1/audio/transcriptions" and ctype.startswith("multipart/form-data; boundary=")
    assert b'name="model"\r\n\r\nwhisper\r\n' in body and b'name="response_format"\r\n\r\nverbose_json' in body
    assert b'filename="2.ogg"\r\nContent-Type: audio/ogg\r\n\r\nOggS-fake-voice\r\n' in body
    assert b'name="language"' not in body  # detected by Whisper
    r = row(2)
    assert (r["text"], r["text_kind"], r["text_language"], r["text_model"]) == (TRANSCRIPT, "transcript", "italian",
                                                                                 "whisper")
    # nothing else: the old voice note is outside the window, the video is not a kind of the worker
    assert mediatext.run_once(cfg) == ("idle", cfg["TEXT_IDLE_SECONDS"])
    assert row(1)["text"] is None and row(4)["text"] is None and len(dev.calls) == 2
    # never the text in the logs
    assert TRANSCRIPT not in caplog.text and "caffè" not in caplog.text and "characters" in caplog.text

    # the API returns the text with each message and the link to the original
    r = public.get("/api/v1/messages/2", headers=GOOD).json["media"]
    assert (r["text"], r["text_kind"], r["transcript"], r["description"]) == (TRANSCRIPT, "transcript", TRANSCRIPT, None)
    assert r["url"] == "/api/v1/messages/2/media"
    r = public.get("/api/v1/messages/3", headers=GOOD).json["media"]
    assert (r["description"], r["transcript"], r["text_language"]) == (DESCRIPTION, None, "it")
    # and the search finds what was said
    r = public.get("/api/v1/search?q=torta", headers=GOOD)
    assert [m["wa_id"] for m in r.json["messages"]] == ["VOICE"]
    s = public.get("/api/v1/stats", headers=GOOD).json
    assert (s["media_transcribed"], s["media_described"], s["media_text_failed"]) == (1, 1, 0)


def test_desktop_off_counts_nothing(env):
    cfg, dev, gw = env
    seed()
    gw.status = 503
    assert mediatext.run_once(cfg) == ("unavailable", 600)
    r = row(3)
    assert r["text"] is None and r["text_attempts"] == 0 and r["text_error"] is None
    gw.status = 200
    assert mediatext.run_once(cfg)[0] == "done"


def test_gateway_unreachable(env):
    cfg, _, _ = env
    seed()
    cfg = dict(cfg, AI_BASE="http://127.0.0.1:9/v1")
    assert mediatext.run_once(cfg) == ("unavailable", 600)
    assert row(3)["text_attempts"] == 0


def test_device_busy_waits(env):
    cfg, dev, gw = env
    seed()
    dev.status = 429
    assert mediatext.run_once(cfg) == ("device", 60)
    assert row(3)["text_attempts"] == 0 and not gw.calls


def test_message_failures_are_counted_and_retried_later(env):
    cfg, dev, gw = env
    seed()
    dev.status = 502                                      # the file is gone at WhatsApp
    assert mediatext.run_once(cfg) == ("failed", 0)
    r = row(3)
    assert (r["text_error"], r["text_attempts"], r["later"]) == ("download_failed", 1, True)
    dev.status = 200
    gw.status = 400                                       # the model refuses the voice note
    assert mediatext.run_once(cfg) == ("failed", 5)
    assert (row(2)["text_error"], row(2)["text_attempts"]) == ("refused_400", 1)
    assert mediatext.run_once(cfg)[0] == "idle"           # both wait for their next try
    with db.tx() as cur:
        cur.execute("UPDATE media SET text_next_at = now() - interval '1 second', text_attempts = %s",
                    (cfg["TEXT_MAX_ATTEMPTS"],))
    assert mediatext.run_once(cfg)[0] == "idle"           # given up after the last attempt


def test_switches(env):
    cfg, _, gw = env
    seed()
    assert mediatext.run_once(dict(cfg, AI_BASE="")) == ("off", 3600)
    assert mediatext.run_once(dict(cfg, VISION_MODEL=""))[0] == "done"   # images off: the voice note
    assert gw.calls[0][0] == "/v1/audio/transcriptions"
    assert mediatext.run_once(dict(cfg, VISION_MODEL="", TRANSCRIBE_MODEL="")) == ("off", 3600)


def test_forced_language_and_thinking_removed(env):
    cfg, _, gw = env
    seed()
    cfg = dict(cfg, TRANSCRIBE_LANGUAGE="it", VISION_MODEL="")
    mediatext.run_once(cfg)
    assert b'name="language"\r\n\r\nit\r\n' in gw.calls[0][3]
    item = {"mime": "image/jpeg", "id": 3}
    orig = mediatext._post
    mediatext._post = lambda *a: {"choices": [{"message": {"content": "<think>hmm</think>\n Un gatto."}}]}
    try:
        assert mediatext.describe(dict(cfg, VISION_MODEL="qwen-9b"), item, b"x") == ("Un gatto.", "it")
    finally:
        mediatext._post = orig
