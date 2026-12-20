"""Settings from the environment (stack chat-archive in ferraglia: host-<machine>.conf and ci.env)."""
import os


def load(env=None):
    e = os.environ if env is None else env
    return {
        "ENV_LABEL": e.get("CA_ENV_LABEL", ""),
        # port of the ingest API for the device container: never published, only the overlay of the stack reaches it
        "INTERNAL_PORT": int(e.get("CA_INTERNAL_PORT", "8081")),
        "INGEST_TOKEN": e.get("CA_INGEST_TOKEN", ""),
        # Zitadel: issuer and the API application (client id, secret, project id) written by stacks/auth/config.py
        "OIDC_ISSUER": e.get("CA_OIDC_ISSUER", "").rstrip("/"),
        "API_CLIENT_FILE": e.get("CA_API_CLIENT_FILE", "/run/api/client.json"),
        # the device container: media download on demand (POST /media, same bearer as the ingest)
        "DEVICE_URL": e.get("CA_DEVICE_URL", "http://device:8090").rstrip("/"),
        "MAX_MEDIA_BYTES": int(e.get("CA_MAX_MEDIA_BYTES", str(64 * 1024 * 1024))),
        # encrypted copy of the media on the media share (chat_archive/mediastore.py): off unless dir and key are set;
        # CA_MEDIA_STORE: off (default) or on-fetch (store what the archive fetches anyway; never a bulk download)
        "MEDIA_DIR": e.get("CA_MEDIA_DIR", ""),
        "MEDIA_KEY": e.get("CA_MEDIA_KEY", ""),
        "MEDIA_STORE": e.get("CA_MEDIA_STORE", "off"),
        # text of the media (worker chat_archive.mediatext): the AI gateway of ferraglia (OpenAI-compatible, the overlay
        # network "ai" on prod) and its key for this client; empty base = the worker does nothing
        "AI_BASE": e.get("CA_AI_BASE", "").rstrip("/"),
        "AI_KEY": e.get("CA_AI_KEY", ""),
        # speech to text (voice notes and other audio): model of the gateway, empty = off; language "" = detected
        "TRANSCRIBE_MODEL": e.get("CA_TRANSCRIBE_MODEL", "whisper"),
        "TRANSCRIBE_LANGUAGE": e.get("CA_TRANSCRIBE_LANGUAGE", ""),
        # names Whisper should spell right (nicknames, surnames): base64 of UTF-8 text, one name per line or comma
        # separated; kept outside the repo (OpenBao, written to text.env by the deploy); empty = only the archive's names
        "WHISPER_WORDS": e.get("CA_WHISPER_WORDS", ""),
        # length of the prompt of names sent with each voice note (characters; Whisper keeps about 224 tokens); 0 = none
        "WHISPER_PROMPT_CHARS": int(e.get("CA_WHISPER_PROMPT_CHARS", "320")),
        # image descriptions: models of the gateway that see images, in order of preference, comma separated, each
        # "name" or "name@from-to" (hours of CA_TIMEZONE when it may be used, e.g. qwen-35b@1-7); empty = off.
        # An image goes only to a model already loaded on the desktop PC (GET /desktop/models): never a model swap
        "VISION_MODEL": e.get("CA_VISION_MODEL", "qwen-9b"),
        # no usable model loaded (or the PC off): images wait this long, audio goes on
        "VISION_SKIP_SECONDS": float(e.get("CA_VISION_SKIP_SECONDS", "600")),
        # an image answer slower than this means it waited for something else on the PC: images wait BACKOFF seconds
        "VISION_SLOW_SECONDS": float(e.get("CA_VISION_SLOW_SECONDS", "60")),
        "VISION_BACKOFF_SECONDS": float(e.get("CA_VISION_BACKOFF_SECONDS", "1800")),
        "TIMEZONE": e.get("CA_TIMEZONE", "Europe/Rome"),
        # how far back the worker goes (days, by message time; newest first, so live messages come before the rest)
        "TEXT_BACKFILL_DAYS": int(e.get("CA_TEXT_BACKFILL_DAYS", "30")),
        # pause after each message older than TEXT_LIVE_SECONDS: the backfill stays slow, live messages do not wait
        "TEXT_LIVE_SECONDS": int(e.get("CA_TEXT_LIVE_SECONDS", "3600")),
        "TEXT_PAUSE_SECONDS": float(e.get("CA_TEXT_PAUSE_SECONDS", "20")),
        # nothing to do: look again after this
        "TEXT_IDLE_SECONDS": float(e.get("CA_TEXT_IDLE_SECONDS", "30")),
        # the gateway or the desktop PC not answering (asleep, off, model server stopped): try again after this, never
        # in a loop; the device busy or not connected: after TEXT_DEVICE_RETRY_SECONDS
        "TEXT_RETRY_SECONDS": float(e.get("CA_TEXT_RETRY_SECONDS", "600")),
        "TEXT_DEVICE_RETRY_SECONDS": float(e.get("CA_TEXT_DEVICE_RETRY_SECONDS", "60")),
        # a message that fails by itself (file gone at WhatsApp, refused by the model): retried later, at most this often
        "TEXT_MAX_ATTEMPTS": int(e.get("CA_TEXT_MAX_ATTEMPTS", "4")),
        # longer audio is skipped (minutes of CPU on the desktop PC)
        "TEXT_MAX_AUDIO_SECONDS": int(e.get("CA_TEXT_MAX_AUDIO_SECONDS", "900")),
        "TEXT_MAX_IMAGE_BYTES": int(e.get("CA_TEXT_MAX_IMAGE_BYTES", str(8 * 1024 * 1024))),
        # optional Home Assistant webhook for alarms (device logged out); empty = off
        "HA_WEBHOOK_BASE": e.get("CA_HA_WEBHOOK_BASE", ""),
        "HA_WEBHOOK_ID": e.get("CA_HA_WEBHOOK_ID", ""),
        # device silent longer than this: /health says so (and the maintenance check alarms)
        "DEVICE_STALE_SECONDS": int(e.get("CA_DEVICE_STALE_SECONDS", "900")),
        "DB": {
            "host": e.get("DB_HOST", "db_postgres"),
            "port": int(e.get("DB_PORT", "5432")),
            "dbname": e.get("DB_NAME", "chat_archive"),
            "user": e.get("DB_USER", "chat_archive"),
            "password": e.get("DB_PASSWORD", ""),
        },
        "DB_POOL_MAX": int(e.get("DB_POOL_MAX", "6")),
        "MAX_INGEST_BYTES": int(e.get("CA_MAX_INGEST_BYTES", str(64 * 1024 * 1024))),
    }
