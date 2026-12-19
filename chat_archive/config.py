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
