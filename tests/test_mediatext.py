"""The worker of the media text (chat_archive.mediatext) against a fake device and a fake AI gateway. Synthetic data only:
the "audio" and the "image" are a few fixed bytes, the transcript, the description and every name are made up here."""
import base64
import json
import logging
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from zoneinfo import ZoneInfo

import pytest

from chat_archive import db, mediatext, store
from tests.conftest import FRIEND_PN, GROUP, ME, wa
from tests.test_api import GOOD, FakeDevice

TRANSCRIPT = "domani porto la torta di mele alle otto"
DESCRIPTION = 'Una tazza di caffè su un tavolo di legno, con la scritta "buongiorno".'


LOADED = {"desktop": "on", "models": {"qwen-9b": {"state": "loaded", "load_seconds": 20},
                                      "qwen-9b-think": {"state": "loaded", "load_seconds": 20},
                                      "qwen-35b": {"state": "unloaded", "load_seconds": 60}}}


class FakeGateway:
    """POST /v1/audio/transcriptions and /v1/chat/completions of the AI gateway: fixed answers, or an error status;
    GET /desktop/models: the load state of the desktop PC (desktop, or state_status for an error)."""

    def __init__(self):
        outer = self
        self.status, self.calls, self.gets = 200, [], []
        self.desktop, self.state_status = json.loads(json.dumps(LOADED)), 200

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.gets.append((self.path, self.headers.get("Authorization")))
                raw = json.dumps(outer.desktop if self.path == "/desktop/models" else {}).encode()
                self.send_response(outer.state_status if self.path == "/desktop/models" else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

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


@pytest.fixture(autouse=True)
def fresh_worker():
    mediatext.reset()
    yield
    mediatext.reset()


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
    assert gw.gets == [("/desktop/models", "Bearer " + "k" * 48)]   # asked before the image, at the gateway's root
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
    assert b'name="prompt"' not in body    # nobody in this chat has a name yet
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
    assert mediatext.run_once(cfg) == ("images_wait", 0)       # the image: images wait, the voice notes go on
    assert mediatext.run_once(cfg) == ("unavailable", 600)     # the voice note: Whisper is down too
    for mid in (2, 3):
        r = row(mid)
        assert r["text"] is None and r["text_attempts"] == 0 and r["text_error"] is None
    gw.status = 200
    assert mediatext.run_once(cfg)[0] == "done"
    assert row(2)["text"] == TRANSCRIPT and row(3)["text"] is None   # images still waiting


def test_gateway_unreachable(env):
    cfg, _, _ = env
    seed()
    cfg = dict(cfg, AI_BASE="http://127.0.0.1:9/v1")
    assert mediatext.run_once(cfg) == ("images_wait", 0)       # no state of the PC: no image
    assert mediatext.run_once(cfg) == ("unavailable", 600)
    assert row(3)["text_attempts"] == 0 and row(2)["text_attempts"] == 0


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
        assert mediatext.describe(cfg, item, b"x", "qwen-9b") == ("Un gatto.", "it")
    finally:
        mediatext._post = orig


# --- names for Whisper (all invented) -------------------------------------------------------------------------------

P1, P2, P3 = "390000000011@s.whatsapp.net", "390000000012@s.whatsapp.net", "390000000013@s.whatsapp.net"
WORDS = base64.b64encode("Zirlo\nBabbuino, Tavo".encode()).decode()


def seed_names():
    now = int(time.time())
    voice = media_msg("GVOICE", now - 60)
    voice["key"].update(remoteJid=GROUP, participant=P1)
    voice["pushName"] = "Tavo"
    with db.tx() as cur:
        store.set_me(cur, pn=ME)
        store.add_messages(cur, [
            *[wa(GROUP, f"G{i}", participant=P1, push="Tavo", ts=now - 600 + i) for i in range(3)],
            wa(GROUP, "G9", participant=P2, push="Zelinda 🌸", ts=now - 500),
            *[wa(P3, f"D{i}", push="Erny", ts=now - 400 + i) for i in range(5)],
            wa(GROUP, "MINE", from_me=True, ts=now - 300),
            voice,
        ], "live")
        store.add_chats(cur, [{"id": GROUP, "subject": "Gita al Lago Verde"}])
        store.add_contacts(cur, [{"id": P1, "name": "Ottavio Brambilla"}, {"id": P3, "name": "Ernesta Pozzi"}])
        cur.execute("SELECT message_id FROM media")
        return cur.fetchone()["message_id"]


def prompt_of(body):
    head = b'name="prompt"\r\n\r\n'
    if head not in body:
        return None
    return body.split(head, 1)[1].split(b"\r\n", 1)[0].decode()


def test_prompt_of_names_most_important_last(env, caplog):
    cfg, _, gw = env
    mid = seed_names()
    caplog.set_level(logging.INFO)
    cfg = dict(cfg, WHISPER_WORDS=WORDS)
    assert mediatext.run_once(cfg)[0] == "done"
    assert row(mid)["text"] == TRANSCRIPT
    # chat name, its people by messages (contact name, push name), the extra words, then the most active people;
    # each word once; reversed, so the chat's own names sit right before the audio
    assert prompt_of(gw.calls[0][3]) == ("Erny, Ernesta Pozzi, Babbuino, Zirlo, Zelinda, Tavo, Ottavio Brambilla, "
                                         "Gita al Lago Verde")
    # the log has the count, never a name
    assert "prompt of 8 names" in caplog.text
    for name in ("Gita", "Ottavio", "Tavo", "Zelinda", "Zirlo", "Babbuino", "Ernesta", "Erny"):
        assert name not in caplog.text


def test_prompt_budget_keeps_the_chat_names(env):
    cfg, _, gw = env
    seed_names()
    assert mediatext.run_once(dict(cfg, WHISPER_WORDS=WORDS, WHISPER_PROMPT_CHARS=40))[0] == "done"
    assert prompt_of(gw.calls[0][3]) == "Ottavio Brambilla, Gita al Lago Verde"


def test_prompt_off_and_bad_words(env, caplog):
    cfg, _, gw = env
    seed_names()
    assert mediatext.whisper_prompt(dict(cfg, WHISPER_PROMPT_CHARS=0), GROUP) == ("", 0)
    caplog.set_level(logging.INFO)
    bad = base64.b64encode("Zirlo".encode("utf-16")).decode()     # base64, but not UTF-8
    for words in ("Zirlo, Babbuino", bad):
        mediatext.reset()
        prompt, _ = mediatext.whisper_prompt(dict(cfg, WHISPER_WORDS=words), GROUP)
        assert "Zirlo" not in prompt and prompt.endswith("Gita al Lago Verde")
    assert caplog.text.count("CA_WHISPER_WORDS is not base64") == 2 and "Zirlo" not in caplog.text


def test_redo_after_the_new_messages(env):
    cfg, _, gw = env
    seed()
    cfg = dict(cfg, VISION_MODEL="")
    assert mediatext.run_once(cfg)[0] == "done"
    with db.tx() as cur:
        cur.execute("UPDATE media SET text = 'testo di prima' WHERE message_id = 2")
    assert mediatext.redo(1) == 1                       # the voice note of two hours ago (the old one has no text)
    now = time.time()
    with db.tx() as cur:
        store.add_messages(cur, [media_msg("NEW", now - 5)], "live")
    assert row(2)["text"] == "testo di prima"           # readable until made again
    assert mediatext.run_once(cfg) == ("done", 0)       # the new voice note first
    assert b'filename="6.ogg"' in gw.calls[-1][3]
    assert mediatext.run_once(cfg) == ("done", 5)       # then the redo
    assert b'filename="2.ogg"' in gw.calls[-1][3] and row(2)["text"] == TRANSCRIPT
    assert mediatext.run_once(cfg)[0] == "idle"
    assert mediatext.redo(1) == 2 and mediatext.redo(0) == 0


# --- images never move the GPU ----------------------------------------------------------------------------------------

def test_images_only_with_a_loaded_model(env, caplog):
    cfg, dev, gw = env
    seed()
    caplog.set_level(logging.INFO)
    for m in ("qwen-9b", "qwen-9b-think"):              # Open WebUI is on the big model
        gw.desktop["models"][m]["state"] = "unloaded"
    gw.desktop["models"]["qwen-35b"]["state"] = "loaded"
    assert mediatext.run_once(cfg) == ("images_wait", 0)
    assert not gw.calls and not dev.calls               # nothing downloaded, nothing asked of the model
    assert mediatext.run_once(cfg) == ("done", 5)       # the voice note goes on
    assert gw.calls[0][0] == "/v1/audio/transcriptions"
    assert mediatext.run_once(cfg) == ("idle", 30)      # images wait ten minutes: not even the state is asked
    assert len(gw.gets) == 1 and "image" not in mediatext.kinds(cfg)

    mediatext._state["images_until"] = 0                # ten minutes later, the 9B loading: still not
    gw.desktop["models"]["qwen-9b"]["state"] = "loading"
    assert mediatext.run_once(cfg) == ("images_wait", 0)
    assert caplog.text.count("images wait (not_loaded)") == 1     # one line per reason, not one per check

    hour = datetime.now(ZoneInfo("Europe/Rome")).hour
    mediatext._state["images_until"] = 0                # the big one allowed, but in other hours
    other = dict(cfg, VISION_MODEL=f"qwen-9b,qwen-35b@{(hour + 1) % 24}-{(hour + 2) % 24}")
    assert mediatext.run_once(other) == ("images_wait", 0)
    mediatext._state["images_until"] = 0                # in its hours: the loaded one is used
    now = dict(cfg, VISION_MODEL=f"qwen-9b,qwen-35b@{hour}-{(hour + 1) % 24}")
    assert mediatext.run_once(now) == ("done", 0)
    assert json.loads(gw.calls[-1][3])["model"] == "qwen-35b" and row(3)["text_model"] == "qwen-35b"
    assert "images again with qwen-35b" in caplog.text


@pytest.mark.parametrize("change", ["off", "old_gateway", "bad_hours", "slow"])
def test_images_wait(env, change):
    cfg, _, gw = env
    seed()
    if change == "off":
        gw.desktop = {"desktop": "off"}
    elif change == "old_gateway":
        gw.state_status = 404
    elif change == "bad_hours":
        cfg = dict(cfg, VISION_MODEL="qwen-9b@sera")
    else:                                               # an answer this slow waited behind something: back off
        cfg = dict(cfg, VISION_SLOW_SECONDS=-1, VISION_BACKOFF_SECONDS=1800)
        assert mediatext.run_once(cfg) == ("done", 0)
        assert "image" not in mediatext.kinds(cfg) and mediatext._state["images_until"] > time.monotonic() + 1700
        return
    assert mediatext.run_once(cfg) == ("images_wait", 0) and not gw.calls
    assert mediatext.run_once(cfg)[0] == "done" and gw.calls[0][0] == "/v1/audio/transcriptions"


def test_hours_and_models():
    assert mediatext.in_hours("", 3)
    assert mediatext.in_hours("1-7", 1) and not mediatext.in_hours("1-7", 7)
    assert mediatext.in_hours("22-6", 23) and mediatext.in_hours("22-6", 5) and not mediatext.in_hours("22-6", 12)
    for bad in ("7", "a-b", "3-30"):
        with pytest.raises(ValueError):
            mediatext.in_hours(bad, 3)
    cfg = {"VISION_MODEL": " qwen-9b, qwen-35b@1-7 ,"}
    assert mediatext.vision_models(cfg) == [("qwen-9b", ""), ("qwen-35b", "1-7")]
