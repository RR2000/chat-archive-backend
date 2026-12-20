"""The text of the media: voice notes and other audio get a transcript, images a short description, so every message of
the archive can be read as text (API, summaries, the WhatsApp tool of Open WebUI).

    python -m chat_archive.mediatext        (service "text" of the stack chat-archive, same image as the backend)

Both go through the AI gateway of ferraglia (LiteLLM, OpenAI-compatible, CA_AI_BASE with the key CA_AI_KEY): audio to
POST /audio/transcriptions (model CA_TRANSCRIBE_MODEL, Whisper on the desktop PC), images to POST /chat/completions
(model CA_VISION_MODEL, the Qwen of the desktop PC with its image projector). The bytes come from the device, exactly like
GET /api/v1/messages/<id>/media, and live only in memory for the length of one request: never written anywhere.

Queue: media of kind audio/image with a download reference and no text yet, from the last CA_TEXT_BACKFILL_DAYS days,
newest first, one at a time. So a live voice note goes next, and the backfill of older messages follows slowly (a pause
of CA_TEXT_PAUSE_SECONDS after each message older than CA_TEXT_LIVE_SECONDS).

The desktop PC is often asleep or off: when the gateway does not answer, answers 5xx/429 (the desktop hook answers 503
"the home model is off") or times out, nothing is counted against the message and the worker waits
CA_TEXT_RETRY_SECONDS before asking again, never in a loop, and never wakes the PC. A message that fails by itself (the
file gone at WhatsApp, refused by the model) gets an error code, and is tried again later with a growing wait, at most
CA_TEXT_MAX_ATTEMPTS times.

Logs: message id, kind, seconds, number of characters, time taken, error codes. Never the text, never a name.
"""
import base64
import json
import logging
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid

from . import config as config_mod
from . import db, media

log = logging.getLogger("chat_archive.mediatext")
HEARTBEAT = os.environ.get("CA_TEXT_HEARTBEAT", "/tmp/mediatext.alive")  # noqa: S108 - tmpfs of the container
MAX_TEXT = 20000

VISION_PROMPT = (
    "Descrivi questa immagine in italiano, in una o due frasi brevi e concrete: cosa si vede. "
    "Se c'è del testo leggibile, trascrivilo tra virgolette. Non dire chi sono le persone e non fare ipotesi su "
    "identità, nomi, età o stati d'animo: descrivi solo ciò che si vede. Nessuna premessa, solo la descrizione."
)

TODO = """
    SELECT m.id, m.raw, m.ts, extract(epoch FROM now() - m.ts)::int AS age, md.kind, md.mime, md.size, md.seconds,
           md.text_attempts
    FROM media md JOIN message m ON m.id = md.message_id
    WHERE md.text IS NULL AND md.kind = ANY(%(kinds)s)
      AND md.media_key IS NOT NULL AND md.direct_path IS NOT NULL
      AND md.text_attempts < %(max_attempts)s AND (md.text_next_at IS NULL OR md.text_next_at <= now())
      AND m.ts > now() - make_interval(days => %(days)s)
      AND (md.kind <> 'audio' OR coalesce(md.seconds, 0) <= %(max_seconds)s)
      AND (md.kind <> 'image' OR coalesce(md.size, 0) <= %(max_image)s)
    ORDER BY m.ts DESC, m.id DESC
    LIMIT 1
"""


class Unavailable(Exception):
    """The gateway or the model behind it cannot answer now (PC asleep or off, gateway down): try again later."""


class Failed(Exception):
    """This message cannot get its text now (refused, empty answer): counted against it."""


def kinds(cfg):
    out = []
    if cfg["TRANSCRIBE_MODEL"]:
        out.append("audio")
    if cfg["VISION_MODEL"]:
        out.append("image")
    return out


def next_item(cfg):
    with db.tx() as cur:
        cur.execute(TODO, {"kinds": kinds(cfg), "max_attempts": cfg["TEXT_MAX_ATTEMPTS"],
                           "days": cfg["TEXT_BACKFILL_DAYS"], "max_seconds": cfg["TEXT_MAX_AUDIO_SECONDS"],
                           "max_image": cfg["TEXT_MAX_IMAGE_BYTES"]})
        return cur.fetchone()


def _post(cfg, path, body, content_type, timeout):
    req = urllib.request.Request(f"{cfg['AI_BASE']}{path}", data=body, method="POST",
                                 headers={"Authorization": f"Bearer {cfg['AI_KEY']}", "Content-Type": content_type})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed URL of the stack
            raw = r.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as e:
        e.close()
        if e.code >= 500 or e.code in (408, 429):
            raise Unavailable(f"gateway_{e.code}")
        if e.code in (401, 403, 404):
            # the key or the model name is wrong: a setting, not this message; logged, retried later like an outage
            raise Unavailable(f"gateway_refused_{e.code}")
        raise Failed(f"refused_{e.code}")
    except (urllib.error.URLError, OSError):  # connection refused, unreachable, timeout
        raise Unavailable("gateway_unreachable")
    try:
        return json.loads(raw)
    except ValueError:
        raise Failed("bad_answer")


def multipart(fields, file_field, file_name, file_type, data):
    boundary = uuid.uuid4().hex
    out = []
    for k, v in fields.items():
        out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    out.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{file_field}"; filename="{file_name}"\r\n'
               f"Content-Type: {file_type}\r\n\r\n".encode())
    out.append(data)
    out.append(f"\r\n--{boundary}--\r\n".encode())
    return b"".join(out), f"multipart/form-data; boundary={boundary}"


def transcribe(cfg, item, data):
    """(text, language) of an audio, through POST /audio/transcriptions."""
    mime = (item["mime"] or "audio/ogg").split(";")[0].strip()
    ext = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/wav": "wav",
           "audio/amr": "amr", "audio/webm": "webm"}.get(mime, "ogg")
    fields = {"model": cfg["TRANSCRIBE_MODEL"], "response_format": "verbose_json", "temperature": "0"}
    if cfg["TRANSCRIBE_LANGUAGE"]:
        fields["language"] = cfg["TRANSCRIBE_LANGUAGE"]
    body, ctype = multipart(fields, "file", f"{item['id']}.{ext}", mime, data)
    # CPU on the desktop: about 2x real time plus the language detection; a model switch is not involved
    timeout = 120 + 3 * (item["seconds"] or 60)
    out = _post(cfg, "/audio/transcriptions", body, ctype, timeout)
    text = out.get("text")
    if not isinstance(text, str):
        raise Failed("no_text")
    lang = out.get("language") if isinstance(out.get("language"), str) else (cfg["TRANSCRIBE_LANGUAGE"] or None)
    return " ".join(text.split()), lang


_THINK = re.compile(r"<think>.*?</think>", re.S)


def describe(cfg, item, data):
    """(text, "it") of an image, through POST /chat/completions with the image inline (data URL)."""
    mime = (item["mime"] or "image/jpeg").split(";")[0].strip()
    url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
    body = json.dumps({
        "model": cfg["VISION_MODEL"],
        "messages": [{"role": "user", "content": [{"type": "text", "text": VISION_PROMPT},
                                                  {"type": "image_url", "image_url": {"url": url}}]}],
        "max_tokens": 400,
        "temperature": 0.2,
        "stream": False,
    }).encode()
    # a model switch on the PC (about 10-35 s) plus the image and a short answer
    out = _post(cfg, "/chat/completions", body, "application/json", 300)
    try:
        text = out["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise Failed("no_text")
    text = _THINK.sub("", text or "").strip()
    if not text:
        raise Failed("empty_answer")
    return text, "it"


def save(item, text, kind, language, model):
    with db.tx() as cur:
        cur.execute("""UPDATE media SET text = %s, text_kind = %s, text_language = %s, text_model = %s, text_at = now(),
                       text_error = NULL, text_next_at = NULL, fetch_error = NULL WHERE message_id = %s""",
                    (text[:MAX_TEXT], kind, language, model, item["id"]))


def failed(cfg, item, code):
    attempts = item["text_attempts"] + 1
    wait = cfg["TEXT_RETRY_SECONDS"] * (4 ** (attempts - 1))
    with db.tx() as cur:
        cur.execute("""UPDATE media SET text_error = %s, text_attempts = %s,
                       text_next_at = now() + make_interval(secs => %s) WHERE message_id = %s""",
                    (code, attempts, wait, item["id"]))


def run_once(cfg):
    """Works on the next message. Returns (outcome, seconds to wait before the next call)."""
    if not cfg["AI_BASE"] or not kinds(cfg):
        return "off", 3600
    item = next_item(cfg)
    if not item:
        return "idle", cfg["TEXT_IDLE_SECONDS"]
    pause = cfg["TEXT_PAUSE_SECONDS"] if (item["age"] or 0) > cfg["TEXT_LIVE_SECONDS"] else 0
    t0 = time.monotonic()
    try:
        data = media.fetch(cfg, item["raw"])
    except media.FetchError as e:
        if e.transient:
            log.info("media text: device not available (%s), again in %ss", e.code, int(cfg["TEXT_DEVICE_RETRY_SECONDS"]))
            return "device", cfg["TEXT_DEVICE_RETRY_SECONDS"]
        failed(cfg, item, e.code)
        log.info("media text: message %s %s: %s (attempt %s)", item["id"], item["kind"], e.code, item["text_attempts"] + 1)
        return "failed", pause
    try:
        if item["kind"] == "audio":
            text, lang = transcribe(cfg, item, data)
            kind, model = "transcript", cfg["TRANSCRIBE_MODEL"]
        else:
            text, lang = describe(cfg, item, data)
            kind, model = "description", cfg["VISION_MODEL"]
    except Unavailable as e:
        log.info("media text: %s, again in %ss", e, int(cfg["TEXT_RETRY_SECONDS"]))
        return "unavailable", cfg["TEXT_RETRY_SECONDS"]
    except Failed as e:
        failed(cfg, item, str(e))
        log.info("media text: message %s %s: %s (attempt %s)", item["id"], item["kind"], e, item["text_attempts"] + 1)
        return "failed", pause
    finally:
        data = None
    save(item, text, kind, lang, model)
    log.info("media text: message %s %s%s -> %s characters in %.1f s", item["id"], item["kind"],
             f" {item['seconds']} s" if item["seconds"] else "", len(text), time.monotonic() - t0)
    return "done", pause


def beat():
    try:
        with open(HEARTBEAT, "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s")
    cfg = config_mod.load()
    db.init(cfg)
    if not cfg["AI_BASE"] or not cfg["AI_KEY"]:
        log.warning("media text: CA_AI_BASE or CA_AI_KEY empty, nothing to do (README, media text)")
    else:
        log.info("media text: %s via %s, last %s days, newest first", "+".join(kinds(cfg)) or "nothing",
                 cfg["AI_BASE"], cfg["TEXT_BACKFILL_DAYS"])
    while True:
        beat()
        try:
            _, wait = run_once(cfg) if cfg["AI_KEY"] else ("off", 3600)
        except Exception as e:  # the database restarting, a bug: never a tight loop, never content in the log
            log.warning("media text: error %s, again in 60 s", type(e).__name__)
            wait = 60
        end = time.monotonic() + wait
        while time.monotonic() < end:
            time.sleep(min(30, max(0.0, end - time.monotonic())))
            beat()


if __name__ == "__main__":
    main()
