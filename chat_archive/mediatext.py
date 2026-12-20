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

The worker never asks the phone to upload a file again: a message whose link expired (its date says so, or WhatsApp's
media server no longer has it) goes to the queue of the re-upload batch (chat_archive/reupload.py) and the worker moves
on; after the batch renewed its link, the worker takes it like any other. The night batch itself runs inside this loop
(CA_REUPLOAD_AT).

The desktop PC is often asleep or off: when the gateway does not answer, answers 5xx/429 (the desktop hook answers 503
"the home model is off") or times out, nothing is counted against the message and the worker waits
CA_TEXT_RETRY_SECONDS before asking again, never in a loop, and never wakes the PC. A message that fails by itself (the
file gone at WhatsApp, refused by the model) gets an error code, and is tried again later with a growing wait, at most
CA_TEXT_MAX_ATTEMPTS times.

Names: each voice note goes to Whisper with a prompt of names (its "initial prompt"), so names and nicknames come out
spelled as the people write them: the name of the chat and of the people who write in it, then the extra words of
CA_WHISPER_WORDS (nicknames kept outside the repo), then the people who write most in the whole archive; at most
CA_WHISPER_PROMPT_CHARS characters, the most important names last (Whisper keeps the end of a long prompt).

Images never move the GPU of the desktop PC: before each image the worker reads GET /desktop/models of the gateway and
uses only a model of CA_VISION_MODEL that is already loaded (and inside its hours, "name@from-to"); otherwise images
wait CA_VISION_SKIP_SECONDS and the voice notes go on (Whisper runs on the CPU). The state says loaded or not, not busy
or idle: qwen-9b has four slots, so an image runs next to a chat, never behind it; a one-slot model (qwen-35b) belongs
in the list only with hours when nobody chats. An image answer slower than CA_VISION_SLOW_SECONDS (it waited for
something) stops images for CA_VISION_BACKOFF_SECONDS.

Again with new names: python -m chat_archive.mediatext redo --days N marks the transcripts of the last N days; the
worker does them again after the new messages, the old text stays readable until then.

Logs: message id, kind, seconds, number of characters, number of names in the prompt, time taken, error codes. Never
the text, never a name.
"""
import argparse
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
from datetime import datetime
from zoneinfo import ZoneInfo

from . import config as config_mod
from . import db, media, mediastore, reupload

log = logging.getLogger("chat_archive.mediatext")
HEARTBEAT = os.environ.get("CA_TEXT_HEARTBEAT", "/tmp/mediatext.alive")  # noqa: S108 - tmpfs of the container
MAX_TEXT = 20000

VISION_PROMPT = (
    "Descrivi questa immagine in italiano, in una o due frasi brevi e concrete: cosa si vede. "
    "Se c'è del testo leggibile, trascrivilo tra virgolette. Non dire chi sono le persone e non fare ipotesi su "
    "identità, nomi, età o stati d'animo: descrivi solo ciò che si vede. Nessuna premessa, solo la descrizione."
)

TODO = """
    SELECT m.id, m.raw, m.ts, m.chat_jid, extract(epoch FROM now() - m.ts)::int AS age, md.kind, md.mime, md.size,
           md.seconds, md.text_attempts, md.direct_path
    FROM media md JOIN message m ON m.id = md.message_id
    WHERE (md.text IS NULL OR md.text_redo) AND md.kind = ANY(%(kinds)s)
      AND md.media_key IS NOT NULL AND md.direct_path IS NOT NULL AND md.reupload_wanted_at IS NULL
      AND md.text_attempts < %(max_attempts)s AND (md.text_next_at IS NULL OR md.text_next_at <= now())
      AND (m.ts > now() - make_interval(days => %(days)s) OR md.text_redo)
      AND (md.kind <> 'audio' OR coalesce(md.seconds, 0) <= %(max_seconds)s)
      AND (md.kind <> 'image' OR coalesce(md.size, 0) <= %(max_image)s)
    ORDER BY md.text_redo, m.ts DESC, m.id DESC
    LIMIT 1
"""

# names for the Whisper prompt: the chat, its people (by messages in the last year), the most active people overall
CHAT = """
    SELECT c.name, cv.name AS contact, cv.notify
    FROM (SELECT %s::text AS jid) j LEFT JOIN chat c ON c.jid = j.jid LEFT JOIN contact_view cv ON cv.jid = j.jid
"""
PEOPLE = """
    SELECT cv.name, cv.notify, s.push
    FROM (SELECT sender_jid AS jid, count(*) AS n,
                 (array_agg(push_name ORDER BY ts DESC) FILTER (WHERE push_name IS NOT NULL))[1] AS push
          FROM message
          WHERE NOT from_me AND sender_jid IS NOT NULL AND ts > now() - make_interval(days => %(days)s) {chat}
          GROUP BY sender_jid ORDER BY count(*) DESC, sender_jid LIMIT %(limit)s) s
    LEFT JOIN contact_view cv ON cv.jid = s.jid
    ORDER BY s.n DESC, s.jid
"""
CHAT_PEOPLE, CHAT_DAYS = 30, 365
FREQUENT_PEOPLE, FREQUENT_DAYS, FREQUENT_TTL = 60, 90, 3600
WORD = re.compile(r"[^\W\d_]+(?:['’.-][^\W\d_]+)*")

# state of the worker between messages (one process, one thread)
_state = {}


def reset():
    """Forget the cached names and the image pause (tests; a new process starts like this)."""
    _state.clear()
    _state.update(images_until=0.0, images_why=None, frequent_until=0.0, frequent=[], words_raw=None, words=[])


reset()


class Unavailable(Exception):
    """The gateway or the model behind it cannot answer now (PC asleep or off, gateway down): try again later."""


class Failed(Exception):
    """This message cannot get its text now (refused, empty answer): counted against it."""


def kinds(cfg):
    """The kinds worked on now: images not while they wait for the desktop PC (pause_images)."""
    out = []
    if cfg["TRANSCRIBE_MODEL"]:
        out.append("audio")
    if cfg["VISION_MODEL"] and time.monotonic() >= _state["images_until"]:
        out.append("image")
    return out


def next_item(cfg, todo_kinds):
    with db.tx() as cur:
        cur.execute(TODO, {"kinds": todo_kinds, "max_attempts": cfg["TEXT_MAX_ATTEMPTS"],
                           "days": cfg["TEXT_BACKFILL_DAYS"], "max_seconds": cfg["TEXT_MAX_AUDIO_SECONDS"],
                           "max_image": cfg["TEXT_MAX_IMAGE_BYTES"]})
        return cur.fetchone()


def extra_words(cfg):
    """The names of CA_WHISPER_WORDS (base64 of UTF-8 text, one per line or comma separated). Never logged."""
    raw = "".join(cfg["WHISPER_WORDS"].split())
    if raw != _state["words_raw"]:
        words = []
        if raw:
            try:
                text = base64.b64decode(raw, validate=True).decode("utf-8")
            except ValueError:  # binascii.Error and UnicodeDecodeError are both ValueError
                log.warning("media text: CA_WHISPER_WORDS is not base64 of UTF-8 text, ignored")
            else:
                words = [w.strip() for w in re.split(r"[,;\n]", text) if w.strip()]
        _state.update(words_raw=raw, words=words)
    return _state["words"]


def _people(cur, chat=None):
    sql = PEOPLE.format(chat="AND chat_jid = %(chat)s" if chat else "")
    cur.execute(sql, {"chat": chat, "days": CHAT_DAYS if chat else FREQUENT_DAYS,
                      "limit": CHAT_PEOPLE if chat else FREQUENT_PEOPLE})
    return [n for r in cur.fetchall() for n in (r["name"], r["notify"], r["push"])]


def chat_names(cur, chat_jid):
    """The chat's own names: its name (a group's subject, a person's contact name), then its people."""
    cur.execute(CHAT, (chat_jid,))
    r = cur.fetchone()
    return [r["name"], r["contact"], r["notify"], *_people(cur, chat_jid)]


def frequent_names(cur):
    """The people who write most in the whole archive (cached for an hour)."""
    if time.monotonic() >= _state["frequent_until"]:
        _state.update(frequent=_people(cur), frequent_until=time.monotonic() + FREQUENT_TTL)
    return _state["frequent"]


def _phrases(names, seen):
    """Each name as its words not seen yet (case-insensitive), one-letter words, digits and emoji left out."""
    out = []
    for name in names:
        words = []
        for w in WORD.findall(name or ""):
            k = w.casefold()
            if len(w) > 1 and k not in seen:
                seen.add(k)
                words.append(w)
        if words:
            out.append(" ".join(words))
    return out


def whisper_prompt(cfg, chat_jid):
    """(prompt, number of names): the names a voice note of this chat probably contains, most important LAST.

    Order of importance: the chat's own names, the extra words, the most active people. Cut at WHISPER_PROMPT_CHARS
    (about 2.5 characters a token for Italian names: 320 characters stay well inside the 224 tokens Whisper keeps), then
    reversed: Whisper drops the start of a prompt that is too long, so the chat's names are never the ones lost."""
    budget = cfg["WHISPER_PROMPT_CHARS"]
    if budget <= 0:
        return "", 0
    with db.tx() as cur:
        own = chat_names(cur, chat_jid)
        frequent = frequent_names(cur)
    seen = set()
    picked, used = [], 0
    for p in _phrases(own, seen) + _phrases(extra_words(cfg), seen) + _phrases(frequent, seen):
        cost = len(p) + (2 if picked else 0)
        if used + cost <= budget:
            picked.append(p)
            used += cost
    picked.reverse()
    return ", ".join(picked), len(picked)


def in_hours(hours, hour):
    """Whether hour (0-23) is inside "from-to" (to excluded, may wrap past midnight); empty = always."""
    if not hours:
        return True
    a, sep, b = hours.partition("-")
    a, b = int(a), int(b)
    if not sep or not (0 <= a <= 24 and 0 <= b <= 24):
        raise ValueError(hours)
    return a <= hour < b if a <= b else (hour >= a or hour < b)


def vision_models(cfg):
    """[(model, hours)] of CA_VISION_MODEL, in order of preference."""
    out = []
    for part in cfg["VISION_MODEL"].split(","):
        name, _, hours = part.strip().partition("@")
        if name.strip():
            out.append((name.strip(), hours.strip()))
    return out


def desktop_state(cfg):
    """GET /desktop/models of the gateway (root of CA_AI_BASE): names and load states of the models of the PC."""
    root = cfg["AI_BASE"][:-3] if cfg["AI_BASE"].endswith("/v1") else cfg["AI_BASE"]
    req = urllib.request.Request(f"{root}/desktop/models", headers={"Authorization": f"Bearer {cfg['AI_KEY']}"})
    with urllib.request.urlopen(req, timeout=10) as r:  # noqa: S310 - fixed URL of the stack
        out = json.loads(r.read(64 * 1024))
    return out if isinstance(out, dict) else {}


def vision_model(cfg):
    """(model, None) to describe an image now, or (None, why not): never a model that is not loaded already."""
    hour = datetime.now(ZoneInfo(cfg["TIMEZONE"])).hour
    try:
        wanted = [m for m, hours in vision_models(cfg) if in_hours(hours, hour)]
    except ValueError:
        return None, "bad_hours"
    if not wanted:
        return None, "outside_hours"
    try:
        state = desktop_state(cfg)
    except urllib.error.HTTPError as e:
        e.close()
        return None, f"state_{e.code}"
    except (urllib.error.URLError, OSError, ValueError):
        return None, "state_unreachable"
    if state.get("desktop") != "on":
        return None, "desktop_off"
    models = state.get("models") if isinstance(state.get("models"), dict) else {}
    for m in wanted:
        s = models.get(m)
        if isinstance(s, dict) and s.get("state") == "loaded":
            return m, None
    return None, "not_loaded"


def pause_images(seconds, why):
    _state["images_until"] = time.monotonic() + seconds
    if why != _state["images_why"]:
        log.info("media text: images wait (%s), again in %ss; voice notes go on", why, int(seconds))
        _state["images_why"] = why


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


def transcribe(cfg, item, data, prompt=""):
    """(text, language) of an audio, through POST /audio/transcriptions; prompt: names to spell right."""
    mime = (item["mime"] or "audio/ogg").split(";")[0].strip()
    ext = {"audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/wav": "wav",
           "audio/amr": "amr", "audio/webm": "webm"}.get(mime, "ogg")
    fields = {"model": cfg["TRANSCRIBE_MODEL"], "response_format": "verbose_json", "temperature": "0"}
    if cfg["TRANSCRIBE_LANGUAGE"]:
        fields["language"] = cfg["TRANSCRIBE_LANGUAGE"]
    if prompt:
        fields["prompt"] = prompt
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


def describe(cfg, item, data, model):
    """(text, "it") of an image, through POST /chat/completions with the image inline (data URL)."""
    mime = (item["mime"] or "image/jpeg").split(";")[0].strip()
    url = f"data:{mime};base64,{base64.b64encode(data).decode()}"
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": [{"type": "text", "text": VISION_PROMPT},
                                                  {"type": "image_url", "image_url": {"url": url}}]}],
        "max_tokens": 400,
        "temperature": 0.2,
        "stream": False,
    }).encode()
    # the model is loaded already (vision_model): the image and a short answer, about 10 s
    out = _post(cfg, "/chat/completions", body, "application/json", 120)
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
                       text_error = NULL, text_next_at = NULL, text_redo = false, fetch_error = NULL
                       WHERE message_id = %s""",
                    (text[:MAX_TEXT], kind, language, model, item["id"]))


def failed(cfg, item, code):
    attempts = item["text_attempts"] + 1
    wait = cfg["TEXT_RETRY_SECONDS"] * (4 ** (attempts - 1))
    with db.tx() as cur:
        cur.execute("""UPDATE media SET text_error = %s, text_attempts = %s,
                       text_next_at = now() + make_interval(secs => %s) WHERE message_id = %s""",
                    (code, attempts, wait, item["id"]))


def expired(item, why):
    """The link of this message no longer works: queued for the re-upload batch, the phone is not asked now."""
    with db.tx() as cur:
        reupload.queue(cur, item["id"])
    log.info("media text: message %s %s: link expired (%s), queued for the re-upload batch, phone not asked",
             item["id"], item["kind"], why)
    return "expired", 0


def run_once(cfg):
    """Works on the next message. Returns (outcome, seconds to wait before the next call)."""
    if reupload.due(cfg):
        # the night batch: the phone uploads the queued files again, all in one go; the worker then takes them
        reupload.run_batch(cfg, "nightly", beat=beat)
        return "reupload", 0
    if not cfg["AI_BASE"] or not (cfg["TRANSCRIBE_MODEL"] or cfg["VISION_MODEL"]):
        return "off", 3600
    todo = kinds(cfg)
    item = next_item(cfg, todo) if todo else None
    if not item:
        return "idle", cfg["TEXT_IDLE_SECONDS"]
    pause = cfg["TEXT_PAUSE_SECONDS"] if (item["age"] or 0) > cfg["TEXT_LIVE_SECONDS"] else 0
    if media.link_expired(item["direct_path"]):
        return expired(item, "link_date")
    model, names = None, 0
    if item["kind"] == "image":
        # before anything else: a model of the PC that is loaded already, or the image waits (never a swap)
        model, why = vision_model(cfg)
        if not model:
            pause_images(cfg["VISION_SKIP_SECONDS"], why)
            return "images_wait", 0
    t0 = time.monotonic()
    try:
        data = media.fetch(cfg, item["raw"])
    except media.FetchError as e:
        if e.code == "expired":
            return expired(item, "media_server")
        if e.transient:
            log.info("media text: device not available (%s), again in %ss", e.code, int(cfg["TEXT_DEVICE_RETRY_SECONDS"]))
            return "device", cfg["TEXT_DEVICE_RETRY_SECONDS"]
        failed(cfg, item, e.code)
        log.info("media text: message %s %s: %s (attempt %s)", item["id"], item["kind"], e.code, item["text_attempts"] + 1)
        return "failed", pause
    mediastore.keep(cfg, item["id"], data)  # the encrypted copy, only with CA_MEDIA_STORE=on-fetch
    try:
        if item["kind"] == "audio":
            prompt, names = whisper_prompt(cfg, item["chat_jid"])
            text, lang = transcribe(cfg, item, data, prompt)
            kind, model = "transcript", cfg["TRANSCRIBE_MODEL"]
        else:
            t1 = time.monotonic()
            text, lang = describe(cfg, item, data, model)
            kind = "description"
            if time.monotonic() - t1 > cfg["VISION_SLOW_SECONDS"]:
                pause_images(cfg["VISION_BACKOFF_SECONDS"], "slow_answer")
    except Unavailable as e:
        if item["kind"] == "image":  # the PC busy or gone for images: the voice notes go on
            pause_images(cfg["VISION_SKIP_SECONDS"], str(e))
            return "images_wait", 0
        log.info("media text: %s, again in %ss", e, int(cfg["TEXT_RETRY_SECONDS"]))
        return "unavailable", cfg["TEXT_RETRY_SECONDS"]
    except Failed as e:
        failed(cfg, item, str(e))
        log.info("media text: message %s %s: %s (attempt %s)", item["id"], item["kind"], e, item["text_attempts"] + 1)
        return "failed", pause
    finally:
        data = None
    save(item, text, kind, lang, model)
    if kind == "description" and _state["images_why"] and time.monotonic() >= _state["images_until"]:
        log.info("media text: images again with %s", model)
        _state["images_why"] = None
    log.info("media text: message %s %s%s -> %s characters in %.1f s%s", item["id"], item["kind"],
             f" {item['seconds']} s" if item["seconds"] else "", len(text), time.monotonic() - t0,
             f", prompt of {names} names" if names else "")
    return "done", pause


def redo(days):
    """Marks the transcripts of the last days to be made again (new names, a better model). Returns how many."""
    with db.tx() as cur:
        cur.execute("""UPDATE media md SET text_redo = true, text_attempts = 0, text_error = NULL, text_next_at = NULL
                       FROM message m
                       WHERE m.id = md.message_id AND md.kind = 'audio' AND md.text_kind = 'transcript'
                         AND md.text IS NOT NULL AND m.ts > now() - make_interval(days => %s)""", (days,))
        return cur.rowcount


def beat():
    try:
        with open(HEARTBEAT, "w") as f:
            f.write(str(int(time.time())))
    except OSError:
        pass


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m chat_archive.mediatext", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command")
    r = sub.add_parser("redo", help="transcribe again the voice notes of the last DAYS days (after the worker's queue)")
    r.add_argument("--days", type=int, required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(levelname)s %(name)s %(message)s")
    cfg = config_mod.load()
    db.init(cfg)
    if args.command == "redo":
        print(f"{redo(args.days)} transcripts marked: the worker makes them again after the new messages")
        return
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
