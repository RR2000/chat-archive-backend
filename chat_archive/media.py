"""The decrypted bytes of one media message, fetched now through the device (POST /media on the overlay, same bearer as
the ingest; the device renews expired links with updateMediaMessage). One message at a time: the device answers 429
while it is busy. Used by the API (GET /api/v1/messages/<id>/media) and by the worker of the media text. Nothing is
stored here."""
import json
import urllib.error
import urllib.request

# device answers that say "not now" (try again later), not "this message cannot be fetched"
_TRANSIENT = {503: "device_not_connected", 429: "device_busy"}


class FetchError(Exception):
    """code: device_not_connected, device_busy, device_unreachable (transient) or download_failed, too_big."""

    def __init__(self, code, transient):
        super().__init__(code)
        self.code = code
        self.transient = transient
        # an answer of the device itself (not a network error): the caller records it on the media row
        self.from_device = code in ("device_not_connected", "device_busy", "download_failed")


def fetch(cfg, raw, timeout=120):
    """The bytes of the media of the stored WAMessage `raw` (dict); raises FetchError."""
    req = urllib.request.Request(f"{cfg['DEVICE_URL']}/media", data=json.dumps(raw).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {cfg['INGEST_TOKEN']}",
                                          "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed internal URL
            data = r.read(cfg["MAX_MEDIA_BYTES"] + 1)
    except urllib.error.HTTPError as e:
        raise FetchError(_TRANSIENT.get(e.code, "download_failed"), e.code in _TRANSIENT)
    except (urllib.error.URLError, OSError):
        raise FetchError("device_unreachable", True)
    if len(data) > cfg["MAX_MEDIA_BYTES"]:
        raise FetchError("too_big", False)
    return data
