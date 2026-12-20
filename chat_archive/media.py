"""The decrypted bytes of one media message, fetched now through the device (POST /media on the overlay, same bearer as
the ingest). One message at a time: the device answers 429 while it is busy. Used by the API
(GET /api/v1/messages/<id>/media), the worker of the media text and the media store backfill. Nothing is stored here.

The download NEVER asks the phone: a link WhatsApp no longer serves answers FetchError("expired"), and the caller queues
the message for the re-upload batch (chat_archive/reupload.py). Asking the phone (Baileys updateMediaMessage, a
"Finished syncing" notification on the phone each time) is only reupload() here, called by that batch and by a single
rate-limited request of the API.

Link lifetime (measured on the archive on 20/12/2026, 2,819 media): the "oe" of every directPath is the message time plus
29.8-30 days, so a link older than 30 days is expired for sure (link_expired, no request needed); a younger one can
still be gone at WhatsApp's media servers, and only the download says so."""
import copy
import json
import urllib.error
import urllib.request
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

from . import normalize

# device answers that say "not now" (try again later), not "this message cannot be fetched"
_TRANSIENT = {503: "device_not_connected", 429: "device_busy"}


class FetchError(Exception):
    """code: device_not_connected, device_busy, device_unreachable (transient) or expired, download_failed, too_big."""

    def __init__(self, code, transient):
        super().__init__(code)
        self.code = code
        self.transient = transient
        # an answer of the device itself (not a network error): the caller records it on the media row
        self.from_device = code in ("device_not_connected", "device_busy", "download_failed", "expired")


def _request(cfg, path, body):
    return urllib.request.Request(f"{cfg['DEVICE_URL']}{path}", data=json.dumps(body).encode(), method="POST",
                                  headers={"Authorization": f"Bearer {cfg['INGEST_TOKEN']}",
                                           "Content-Type": "application/json"})


def fetch(cfg, raw, timeout=120):
    """The bytes of the media of the stored WAMessage `raw` (dict); raises FetchError. Never asks the phone."""
    try:
        with urllib.request.urlopen(_request(cfg, "/media", raw), timeout=timeout) as r:  # noqa: S310
            data = r.read(cfg["MAX_MEDIA_BYTES"] + 1)
    except urllib.error.HTTPError as e:
        e.close()
        if e.code == 410:
            raise FetchError("expired", False)
        raise FetchError(_TRANSIENT.get(e.code, "download_failed"), e.code in _TRANSIENT)
    except (urllib.error.URLError, OSError):
        raise FetchError("device_unreachable", True)
    if len(data) > cfg["MAX_MEDIA_BYTES"]:
        raise FetchError("too_big", False)
    return data


def reupload(cfg, raws, source, timeout=None):
    """Asks the phone to upload the media of the WAMessages `raws` again (at most 50): one result per message, in order,
    {"ok": True, "directPath", "url"} or {"ok": False, "error"}. Raises FetchError when the device cannot do it now."""
    body = {"source": source, "concurrency": cfg["REUPLOAD_CONCURRENCY"], "messages": raws}
    if timeout is None:
        # the device bounds each request at 60 s, REUPLOAD_CONCURRENCY at a time
        timeout = 30 + 60 * (len(raws) // max(1, cfg["REUPLOAD_CONCURRENCY"]) + 1)
    try:
        with urllib.request.urlopen(_request(cfg, "/reupload", body), timeout=timeout) as r:  # noqa: S310
            out = json.loads(r.read(4 * 1024 * 1024))
    except urllib.error.HTTPError as e:
        e.close()
        raise FetchError(_TRANSIENT.get(e.code, "reupload_refused"), e.code in _TRANSIENT)
    except (urllib.error.URLError, OSError, ValueError):
        raise FetchError("device_unreachable", True)
    results = out.get("results") if isinstance(out, dict) else None
    if not isinstance(results, list) or len(results) != len(raws):
        raise FetchError("bad_answer", True)
    return results


def link_expiry(direct_path):
    """When the link of a directPath stops working (its "oe", hex seconds), or None if it does not say."""
    try:
        oe = parse_qs(urlsplit(direct_path or "").query).get("oe", [""])[0]
        return datetime.fromtimestamp(int(oe, 16), UTC) if oe else None
    except (ValueError, OverflowError, OSError):
        return None


def link_expired(direct_path, now=None):
    exp = link_expiry(direct_path)
    return exp is not None and exp <= (now or datetime.now(UTC))


def _media_content(raw):
    """The dict of the media inside a stored WAMessage (wrappers removed), or None."""
    content = normalize.unwrap(raw.get("message") if isinstance(raw, dict) else None)
    ctype = normalize.content_type(content)
    m = content.get(ctype) if ctype in normalize.MEDIA_KINDS else None
    return m if isinstance(m, dict) else None


def with_new_link(raw, direct_path, url):
    """A copy of the stored WAMessage with the link the phone's re-upload gave (only directPath and url change)."""
    out = copy.deepcopy(raw)
    m = _media_content(out)
    if m is None:
        raise ValueError("no media content")
    m["directPath"] = direct_path
    if url:
        m["url"] = url
    return out
