# chat-archive-backend

The WhatsApp archive of raoulrondinella.dev: one account (Raoul's), every message (own and others), chats including
groups, contacts, Italian full-text search, and a read-only API for scripts (the Claude sessions) with Zitadel tokens.
Deployed by the stack `chat-archive` of [ferraglia](https://github.com/RR2000/ferraglia) (private).

Three images from this repo:

| image | what |
|---|---|
| `ghcr.io/rr2000/chat-archive-backend` | Flask + gunicorn: public API on 8080 (swag in front), internal ingest on 8081, importer CLI, media text worker |
| `ghcr.io/rr2000/chat-archive-backend-migrations` | Flyway migrations, run by the deploy before the app |
| `ghcr.io/rr2000/chat-archive-backend-device` | Node 22 + Baileys 7.2.3 (pinned): the WhatsApp linked device |

## How it fits

```
phone ──(WhatsApp multi-device)── device ──POST /internal/*──> backend ──> Postgres (database chat_archive)
                                    │                            │
                                    │ new_whatsapp_message       └── GET /api/v1/* <── Zitadel token (raoul-claude, Raoul)
                                    └──────────────> Home Assistant (only with CA_HA_EVENTS=on)
```

- **device** keeps the WhatsApp session (volume `/data/auth`, never exposed, no published port) and forwards what
  Baileys gives: live messages, the history sync, chats, contacts, lid mappings, connection state. A batch the backend
  does not take is spooled on the volume and sent again (the history sync comes once). Port 8090, overlay only: media
  download on demand (`POST /media` with the stored message, one at a time; an expired link answers 410, the phone is
  never asked from here) and `POST /reupload` (asks the phone to upload files again, see "Re-uploads from the phone").
- **backend** does all the normalization in one place (`chat_archive/normalize.py`, `store.py`); every write is
  idempotent.
- **Home Assistant** keeps the event contract of the old add-on: with `CA_HA_EVENTS=on` the device fires
  `new_whatsapp_message` with `{clientId: "default", type, upsertType, ...message}` through the HA REST API, so the
  automations ("I'm home", "Read message") need no change. Off until the cutover.

## The lid problem

WhatsApp addresses a person by phone number (`<n>@s.whatsapp.net`, "pn") or by a LID (`<n>@lid`, a per-account
alias), and one person can show up under both: in the old add-on archive a direct chat could have only Raoul's own
messages under the phone jid and the other side under a lid. Here:

- every row keeps the raw jid as received and a canonical one (pn when known, else the lid);
- `jid_alias(lid, pn, source)` is filled from every source that pairs them: message keys (`remoteJidAlt`,
  `participantAlt`, older `senderPn`/`participantPn`), Baileys `lid-mapping.update`, the history sync's
  `lidPnMappings`, contacts (`id` + `lid`/`phoneNumber`), chats (`pnJid`/`lidJid`), the account itself, and an hourly
  lookup of the still-unmapped lids in the session's mapping store (`/internal/unresolved-lids` +
  `signalRepository.lidMapping.getPNForLID`);
- a new pair re-keys what was stored under the lid (`store.rekey`): the two conversations become one, a message seen
  under both keys is kept once.

`GET /api/v1/stats` reports `lid_chats` and `lid_messages`: what is still split.

## Voice notes and media

Each media message stores its reference (`media`: kind, mime, size, seconds, ptt, media key, direct path, url, file
hashes), enough to download and decrypt it later through the device when asked (`GET /api/v1/messages/<id>/media`,
`CA_DEVICE_URL`): that link is the `url` of the media in every message the API returns.

### Encrypted copy on the media share (`chat_archive/mediastore.py`, off by default)

WhatsApp's links expire and the phone may delete its files, so the original can be kept: one encrypted file per
distinct content in `CA_MEDIA_DIR` (an Unraid share mounted on the host of the stack), key `CA_MEDIA_KEY` (32 random
bytes, base64, from OpenBao; never on the share). File `<n[0:2]>/<n>.cam`, `n` = HMAC-SHA256 of the plain bytes with a
key derived from `CA_MEDIA_KEY` (dedup without telling whether a known file is there), content `CAM1` + nonce +
AES-256-GCM with `n` as associated data (a swapped file fails). `media.stored_path`, `stored_sha256` (= `n`), `stored_at`.
`GET /api/v1/messages/<id>/media` serves the copy when there is one (no device needed), else fetches through the device.

- `CA_MEDIA_STORE=off` (default): nothing written. `on-fetch`: what the archive fetches anyway (the API route, the media
  text worker) is also stored; nothing is downloaded just to be stored.
- `python -m chat_archive.mediastore estimate [--days 30]`: counts and sizes per kind from the database (all, window,
  after dedup), nothing downloaded.
- `python -m chat_archive.mediastore backfill --days N --kinds audio,image --max-mb M`: older media, one at a time, with
  a budget; only after Raoul has seen the estimate.

### Text of the media (worker `python -m chat_archive.mediatext`)

So that every message reads as text, a separate worker (service `text` of the stack, same image) gives:

- **voice notes and other audio** a transcript: Whisper (large-v3-turbo) on the desktop PC, `POST /audio/transcriptions`;
- **images** a short description in Italian (what is visible, any readable text quoted, nothing about who the people
  are): the vision model of the desktop PC (Qwen with its image projector), `POST /chat/completions`;
- stickers, videos and documents: nothing for now (a video's audio track could go to Whisper later).

Both through the AI gateway of ferraglia (`CA_AI_BASE`, key `CA_AI_KEY`), never the PC directly. The bytes come from the
device exactly like the API route above and stay in memory for one request: no audio or image is written anywhere.
The result goes to `media.text` with `text_kind` (`transcript` or `description`), `text_language`, `text_model`,
`text_at`; the Italian full-text search covers it. One column for both kinds because a reader wants "the text of this
media" whatever it is; the API also gives it as `transcript` or `description`.

Queue: media without text from the last `CA_TEXT_BACKFILL_DAYS` (30) days, **newest first, one at a time**: a live voice
note is next, the backfill follows slowly (`CA_TEXT_PAUSE_SECONDS` after each message older than
`CA_TEXT_LIVE_SECONDS`). The desktop PC is often asleep: a gateway that does not answer, a 5xx/429 (the desktop hook's
503 "the home model is off") or a timeout counts nothing against the message, and the worker asks again after
`CA_TEXT_RETRY_SECONDS` (600); it never wakes the PC. A message failing by itself (file gone at WhatsApp, refused by the
model) gets `text_error` and is retried with a growing wait, at most `CA_TEXT_MAX_ATTEMPTS` times. Logs: message id,
kind, seconds, number of characters, number of names in the prompt, time taken, error codes; never the text, never a
name.

**Names.** Whisper hears names it does not know as ordinary words (a nickname taken for a noun). Each voice note goes
with a prompt of names (Whisper's initial prompt, the `prompt` field; LiteLLM passes it on), most important last:

1. the chat's own names: its name (a group's subject, a person's contact name) and the people who wrote in it in the
   last year, by number of messages (contact name, then push name);
2. the extra words of `CA_WHISPER_WORDS`: nicknames and spellings the archive does not have, kept outside the repo
   (OpenBao `kv/ferraglia/chat-archive/<machine>`, written to `text.env` by the deploy). Base64 of UTF-8 text, one
   name per line or comma separated: `base64 -w0 words.txt`;
3. the people who write most in the whole archive (last 90 days, cached for an hour).

Each word once, at most `CA_WHISPER_PROMPT_CHARS` (320) characters, then reversed: Whisper keeps only the last ~224
tokens of a prompt, so if a count is wrong the frequent names go, never the chat's. Measured on the desktop PC with
synthetic voices and invented nicknames: names the model already writes right stay right; a prompt fixes the spelling
of names it otherwise turns into common words or foreign names (2 of 4 in one clip, 1 more half way), at +0-1 s per
note. The prompt only guides the first 30 s of a long note (whisper-server `--carry-initial-prompt` would carry it on,
with the risk of prompt words showing up in silences: off).

After changing the words, `python -m chat_archive.mediatext redo --days N` (in the `text` container) marks the
transcripts of the last N days: the worker makes them again after the new messages, the old text stays until then.

**Images never move the GPU.** The desktop PC holds one model at a time (llama-server router, `models-max 1`): asking for
another one unloads the model somebody is chatting with and makes them wait for two loads. So before each image the
worker reads `GET /desktop/models` of the gateway (load state of each model of the PC; the client key may read it) and
describes it only with a model of `CA_VISION_MODEL` that is **already loaded**; otherwise images wait
`CA_VISION_SKIP_SECONDS` (600) and the voice notes go on (Whisper is on the CPU). The state says loaded or not, not busy
or idle, so the rule is:

- `qwen-9b` (the default) any time it is loaded: it has four slots, so an image runs next to a chat, never behind it;
- a model with one slot (`qwen-35b`) only with hours, `name@from-to` in `CA_TIMEZONE` (Europe/Rome), e.g.
  `CA_VISION_MODEL=qwen-9b,qwen-35b@1-7`: the first loaded one of the list wins;
- an image answer slower than `CA_VISION_SLOW_SECONDS` (60) means it waited for something: images stop for
  `CA_VISION_BACKOFF_SECONDS` (1800).

### Re-uploads from the phone (`python -m chat_archive.reupload`)

A file WhatsApp's media server no longer has comes back only if the phone uploads it again (Baileys
`updateMediaMessage`), and the phone shows a "Finished syncing" notification for **each** request. On 20/12/2026 the text
worker renewed old links one by one (one notification every ~50 s for hours): so now nothing in the background asks the
phone. Link lifetime, measured on the archive (2,819 media): the `oe` of every direct path is the message time plus
29.8-30 days; a younger link can still be gone at the media server, and only the download says so.

- **Queue.** The text worker, the media store backfill and the API put a message whose link expired (by its `oe`, or a
  404/410 of the media server) in the queue, `media.reupload_wanted_at`, and move on.
- **Batch.** `python -m chat_archive.reupload` (in the `text` container) asks the phone for the queued files in quick
  succession, newest first, `CA_REUPLOAD_CONCURRENCY` (4) in flight, at most `CA_REUPLOAD_MAX_ITEMS` (300) files and
  `CA_REUPLOAD_MAX_MB` (500) per run, and stores the new links (`message.raw` and `media.direct_path`); the text worker
  then downloads them like any other message. `--limit N`, `--dry-run`, `--status` (queue and last runs).
  The phone's answers: a new link; "not on the phone" or "cannot decrypt" (gone: out of the queue, `text_error`
  `media_gone`); anything else stays queued, at most `CA_REUPLOAD_MAX_ATTEMPTS` (3) times. A chunk the phone does not
  answer at all (off, no network) stops the run and counts nothing.
- **At night** the text worker runs the batch by itself at `CA_REUPLOAD_AT` (03:30, `CA_TIMEZONE`; `off` = only by hand),
  within `CA_REUPLOAD_WINDOW_HOURS` (3) of it, once a night, and only after a first run by hand with `asked > 0` (so the
  first one is watched on the phone).
- **API.** `GET /api/v1/messages/<id>/media` of an expired file answers 410 `expired` (and queues it);
  `?reupload=1` asks the phone now for that one message, at most `CA_REUPLOAD_API_PER_HOUR` (10) an hour (429
  `reupload_rate_limited`).

Every run is a row of `reupload_run` (source, counts, note). The device logs one line per call:
`reupload (batch|api): N asked to the phone, ...`; nothing else of it talks to the phone about media.

## API (read only)

Bearer token of Zitadel (project `api`, role `api.read` or `api.write`; checked by introspection with the API
application `chat-archive-api` / `chat-archive-dev-api`, file `CA_API_CLIENT_FILE`). GET only, anything else 405.
The archive is one person's: the token's user, or the user it acts for (Zitadel metadata `acts_for`, e.g.
`raoul-claude`), must be the owner: `owner_subject` in the file of the API application (written by ferraglia's auth
config: the owner's Zitadel user id), otherwise 403 `NOT_OWNER`; a role alone is not enough (the assistant of ai. passes
each user's own token). No `owner_subject` in the file: 403 for everybody.

| route | what |
|---|---|
| `GET /api/v1/stats` | counts, device state |
| `GET /api/v1/chats?q=&limit=&offset=` | chats by last message, with the lids merged into each |
| `GET /api/v1/chats/<jid>/messages?before=&after=&limit=&offset=` | messages of a chat (a lid gives the merged chat) |
| `GET /api/v1/search?q=&chat=&limit=` | full-text search, Italian (`websearch_to_tsquery('italian', q)`), message text and media text |
| `GET /api/v1/messages/<id>` | one message with its media metadata, the media text and the link to the original |
| `GET /api/v1/messages/<id>/media[?reupload=1]` | the decrypted file, fetched now through the device (one per request, never in bulk); expired: 410, `?reupload=1` asks the phone (10 an hour) |
| `GET /api/v1/contacts?q=` | people (one row per person, all its raw jids) |
| `GET /health` | no token: database and device state only |

Every API request is logged in `read_log` and as one `audit {...}` JSON line on stdout: subject, user name, acts_for,
route without values, status, number of results, duration. Never message content, names or search words.

## Import of the old add-on archive

The archive of RR2000/ha-whatsapp-addon (`/share/whatsapp/default/*.jsonl` on Home Assistant) is read, never changed:

```
python -m chat_archive.importer /import/default
```

Safe to re-run. Prints counts only.

## Configuration

Backend: `DB_HOST`, `DB_NAME` (`chat_archive`), `DB_USER`, `DB_PASSWORD`, `CA_INGEST_TOKEN` (32+, shared with the
device), `CA_OIDC_ISSUER`, `CA_API_CLIENT_FILE` (`client_id`, `client_secret`, `project_id`, `owner_subject`), `CA_HA_WEBHOOK_BASE` + `CA_HA_WEBHOOK_ID` (logout alarm),
`CA_ENV_LABEL`, `CA_DEVICE_STALE_SECONDS`.

Media text worker: the database and device settings above, plus `CA_AI_BASE` (e.g. `http://ai_gateway:4000/v1`; empty =
off), `CA_AI_KEY`, `CA_TRANSCRIBE_MODEL` (`whisper`; empty = no transcripts), `CA_TRANSCRIBE_LANGUAGE` (empty = detected;
`it` is about twice as fast on short notes), `CA_WHISPER_WORDS` (base64, see "Names"), `CA_WHISPER_PROMPT_CHARS` (320; 0 =
no prompt), `CA_VISION_MODEL` (`qwen-9b`; list, `name@from-to`; empty = no descriptions), `CA_VISION_SKIP_SECONDS`,
`CA_VISION_SLOW_SECONDS`, `CA_VISION_BACKOFF_SECONDS`, `CA_TIMEZONE`,
`CA_TEXT_BACKFILL_DAYS`, `CA_TEXT_LIVE_SECONDS`, `CA_TEXT_PAUSE_SECONDS`, `CA_TEXT_IDLE_SECONDS`,
`CA_TEXT_RETRY_SECONDS`, `CA_TEXT_DEVICE_RETRY_SECONDS`, `CA_TEXT_MAX_ATTEMPTS`, `CA_TEXT_MAX_AUDIO_SECONDS`,
`CA_TEXT_MAX_IMAGE_BYTES`. Health: it touches `/tmp/mediatext.alive` at least every 30 s.

Media store (backend and worker): `CA_MEDIA_DIR`, `CA_MEDIA_KEY`, `CA_MEDIA_STORE` (`off` | `on-fetch`).

Re-uploads (backend and worker): `CA_REUPLOAD_AT`, `CA_REUPLOAD_WINDOW_HOURS`, `CA_REUPLOAD_MAX_ITEMS`,
`CA_REUPLOAD_MAX_MB`, `CA_REUPLOAD_CONCURRENCY`, `CA_REUPLOAD_CHUNK`, `CA_REUPLOAD_MAX_ATTEMPTS`,
`CA_REUPLOAD_API_PER_HOUR`; device: `CA_REUPLOAD_TIMEOUT_SECONDS` (60, per file).

Device: `CA_BACKEND_URL`, `CA_INGEST_TOKEN`, `CA_DATA_DIR` (`/data`), `CA_PAIRING_FILE` (`/run/pairing/current`,
tmpfs), `CA_PAIRING_PHONE` (optional: pairing code instead of QR), `CA_HA_URL`, `CA_HA_TOKEN`, `CA_HA_EVENTS`
(`on` only after the cutover).

Linking: the QR or pairing code goes only to the pairing file, never to the logs:
`docker exec <device container> cat /run/pairing/current`, with Raoul and the phone. A logout is not re-paired
automatically: the backend alarms Home Assistant and the device waits.

## Development

```
python -m venv .venv && .venv/Scripts/pip install -r requirements-dev.txt   # or .venv/bin/pip
CA_TEST_DB_PORT=5432 python -m pytest -q    # a Postgres 18 with user/password/database chat_archive
ruff check .
```

Tests use synthetic data only. Never commit real messages, contacts or media.

## License

MIT
