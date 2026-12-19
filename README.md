# chat-archive-backend

The WhatsApp archive of raoulrondinella.dev: one account (Raoul's), every message (own and others), chats including
groups, contacts, Italian full-text search, and a read-only API for scripts (the Claude sessions) with Zitadel tokens.
Deployed by the stack `chat-archive` of [ferraglia](https://github.com/RR2000/ferraglia) (private).

Three images from this repo:

| image | what |
|---|---|
| `ghcr.io/rr2000/chat-archive-backend` | Flask + gunicorn: public API on 8080 (swag in front), internal ingest on 8081, importer CLI |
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
  download on demand (`POST /media` with the stored message; expired links renewed with `updateMediaMessage`), one at a
  time, never in bulk.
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

No transcription. Each media message stores its reference (`media`: kind, mime, size, seconds, ptt, media key, direct
path, url, file hashes), enough to download and decrypt it later through the device when asked
(`GET /api/v1/messages/<id>/media`, `CA_DEVICE_URL`). `media.transcript` is filled only on request. Storing decrypted copies on the Unraid share (dedup by hash, encrypted per file) is the next
phase.

## API (read only)

Bearer token of Zitadel (project `api`, role `api.read` or `api.write`; checked by introspection with the API
application `chat-archive-api` / `chat-archive-dev-api`, file `CA_API_CLIENT_FILE`). GET only, anything else 405.

| route | what |
|---|---|
| `GET /api/v1/stats` | counts, device state |
| `GET /api/v1/chats?q=&limit=&offset=` | chats by last message, with the lids merged into each |
| `GET /api/v1/chats/<jid>/messages?before=&after=&limit=&offset=` | messages of a chat (a lid gives the merged chat) |
| `GET /api/v1/search?q=&chat=&limit=` | full-text search, Italian (`websearch_to_tsquery('italian', q)`) |
| `GET /api/v1/messages/<id>` | one message with its media metadata |
| `GET /api/v1/messages/<id>/media` | the decrypted file, fetched now through the device (one per request, never in bulk) |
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
device), `CA_OIDC_ISSUER`, `CA_API_CLIENT_FILE`, `CA_HA_WEBHOOK_BASE` + `CA_HA_WEBHOOK_ID` (logout alarm),
`CA_ENV_LABEL`, `CA_DEVICE_STALE_SECONDS`.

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
