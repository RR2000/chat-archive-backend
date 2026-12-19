"""From a Baileys WAMessage (BufferJSON form, as the device sends it and as the old archive stored it) to the values of
one row of `message` and, when it carries a file, one row of `media`. No database here."""
import base64
from datetime import UTC, datetime

from . import jids

# wrappers whose inner .message is the real content
_WRAPPERS = ("ephemeralMessage", "viewOnceMessage", "viewOnceMessageV2", "viewOnceMessageV2Extension",
             "documentWithCaptionMessage", "editedMessage", "botInvokeMessage", "groupMentionedMessage",
             "associatedChildMessage")
# not content: skipped when choosing the type
_NOT_CONTENT = ("messageContextInfo", "senderKeyDistributionMessage")
MEDIA_KINDS = {
    "imageMessage": "image",
    "audioMessage": "audio",
    "videoMessage": "video",
    "ptvMessage": "video",
    "documentMessage": "document",
    "stickerMessage": "sticker",
}


def to_int(v):
    """Numbers come as int, numeric string or protobuf Long {low, high}."""
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, int | float):
        return int(v)
    if isinstance(v, str):
        try:
            return int(v)
        except ValueError:
            return None
    if isinstance(v, dict) and "low" in v:
        return (int(v.get("low") or 0) & 0xFFFFFFFF) + int(v.get("high") or 0) * 2**32
    return None


def to_b64(v):
    """Bytes come as base64 string (history sync, toJSON), {type: Buffer, data: base64 or [ints]} (BufferJSON) or a
    list of ints. Always returned as standard base64, or None."""
    if v is None or v == "":
        return None
    if isinstance(v, str):
        return v
    if isinstance(v, dict) and v.get("type") == "Buffer":
        d = v.get("data")
        if isinstance(d, str):
            return d
        if isinstance(d, list):
            return base64.b64encode(bytes(d)).decode()
    if isinstance(v, list) and all(isinstance(x, int) for x in v):
        return base64.b64encode(bytes(v)).decode()
    return None


def unwrap(content):
    """The innermost message content (wrappers removed)."""
    for _ in range(5):
        if not isinstance(content, dict):
            return {}
        for w in _WRAPPERS:
            inner = content.get(w)
            if isinstance(inner, dict) and isinstance(inner.get("message"), dict):
                content = inner["message"]
                break
        else:
            return content
    return content if isinstance(content, dict) else {}


def content_type(content):
    for k in (content or {}):
        if k not in _NOT_CONTENT:
            return k
    return next(iter(content), None) if content else None


def text_of(c):
    def g(path):
        v = c
        for p in path.split("."):
            if not isinstance(v, dict):
                return None
            v = v.get(p)
        return v if isinstance(v, str) and v else None

    for path in ("conversation", "extendedTextMessage.text", "imageMessage.caption", "videoMessage.caption",
                 "documentMessage.caption", "documentMessage.fileName", "reactionMessage.text",
                 "locationMessage.name", "locationMessage.address", "contactMessage.displayName",
                 "pollCreationMessage.name", "pollCreationMessageV2.name", "pollCreationMessageV3.name",
                 "pollCreationMessageV6.name", "buttonsResponseMessage.selectedDisplayText",
                 "listResponseMessage.title", "templateButtonReplyMessage.selectedDisplayText",
                 "protocolMessage.editedMessage.conversation", "protocolMessage.editedMessage.extendedTextMessage.text"):
        t = g(path)
        if t:
            return t
    return None


def ts_of(msg):
    t = to_int(msg.get("messageTimestamp"))
    if not t:
        return None
    if t > 10**12:  # milliseconds
        t //= 1000
    return datetime.fromtimestamp(t, UTC)


def media_of(content, ctype):
    kind = MEDIA_KINDS.get(ctype)
    if not kind:
        return None
    m = content.get(ctype) or {}
    if not isinstance(m, dict):
        return None
    return {
        "kind": kind,
        "mime": m.get("mimetype"),
        "size": to_int(m.get("fileLength")),
        "seconds": to_int(m.get("seconds")),
        "ptt": bool(m.get("ptt")),
        "file_name": m.get("fileName") if kind == "document" else None,
        "media_key": to_b64(m.get("mediaKey")),
        "direct_path": m.get("directPath"),
        "url": m.get("url"),
        "file_sha256": to_b64(m.get("fileSha256")),
        "file_enc_sha256": to_b64(m.get("fileEncSha256")),
    }


def message_row(msg, source, me_pn=None):
    """The raw values of a message, before the lid -> pn mapping: None when it is not storable (no key, no content)."""
    if not isinstance(msg, dict):
        return None
    key = msg.get("key") or {}
    wa_id = key.get("id")
    chat = jids.normalize(key.get("remoteJid"))
    content = msg.get("message")
    if not wa_id or not chat or not isinstance(content, dict) or not content:
        return None
    from_me = bool(key.get("fromMe"))
    inner = unwrap(content)
    ctype = content_type(inner) or content_type(content)
    if from_me:
        sender = me_pn
    elif jids.kind(chat) == "direct":
        sender = chat
    else:
        sender = jids.normalize(key.get("participant")) or jids.normalize(msg.get("participant"))
    return {
        "raw_chat_jid": chat,
        "wa_id": wa_id,
        "from_me": from_me,
        "raw_sender_jid": sender,
        "push_name": msg.get("pushName") or None,
        "ts": ts_of(msg),
        "type": ctype,
        "body": text_of(inner),
        "source": source,
        "raw": msg,
        "media": media_of(inner, ctype),
        "pairs": jids.pairs_from_key(key),
    }
