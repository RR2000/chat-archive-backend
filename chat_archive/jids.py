"""WhatsApp jids: normal form and the lid <-> phone number pairs a message or a contact reveals.

A jid is <user>[:<device>]@<server>. Servers: s.whatsapp.net (phone number, "pn"; c.us is the old name), lid (a
per-account alias of a person), g.us (group), broadcast (status and lists), newsletter (channels).
"""

PN = "s.whatsapp.net"
LID = "lid"


def normalize(jid):
    """The jid without device part, lowercase server, c.us -> s.whatsapp.net. None for empty or broken values."""
    if not jid or not isinstance(jid, str) or "@" not in jid:
        return None
    user, _, server = jid.strip().partition("@")
    server = server.lower()
    if server == "c.us":
        server = PN
    if server in (PN, LID):
        # <user>[_<agent>][:<device>]: one person, whatever the device
        user = user.split(":", 1)[0].split("_", 1)[0]
    if not user:
        return None
    return f"{user}@{server}"


def server(jid):
    return jid.rpartition("@")[2] if jid else None


def is_lid(jid):
    return server(jid) == LID


def is_pn(jid):
    return server(jid) == PN


def kind(jid):
    s = server(jid)
    if s in (PN, LID):
        return "direct"
    if s == "g.us":
        return "group"
    if s == "broadcast":
        return "broadcast"
    if s == "newsletter":
        return "newsletter"
    return "other"


def pair(a, b):
    """(lid, pn) when one of a, b is a lid and the other a phone number, else None."""
    a, b = normalize(a), normalize(b)
    if not a or not b:
        return None
    if is_lid(a) and is_pn(b):
        return a, b
    if is_pn(a) and is_lid(b):
        return b, a
    return None


# the key fields that come in pairs: Baileys 7 (remoteJidAlt, participantAlt) and 6.7 (senderPn, participantPn, ...)
_KEY_PAIRS = (
    ("remoteJid", "remoteJidAlt"),
    ("participant", "participantAlt"),
    ("remoteJid", "senderPn"),
    ("remoteJid", "senderLid"),
    ("participant", "participantPn"),
    ("participant", "participantLid"),
)


def pairs_from_key(key):
    """The (lid, pn) pairs a message key reveals."""
    out = set()
    if not isinstance(key, dict):
        return out
    for a, b in _KEY_PAIRS:
        p = pair(key.get(a), key.get(b))
        if p:
            out.add(p)
    return out


def pairs_from_contact(c):
    """Baileys 7 Contact: id plus optional lid and phoneNumber (also jid for some sources)."""
    out = set()
    if not isinstance(c, dict):
        return out
    ids = [c.get(k) for k in ("id", "jid", "lid", "phoneNumber")]
    lids = {normalize(x) for x in ids if normalize(x) and is_lid(normalize(x))}
    pns = {normalize(x) for x in ids if normalize(x) and is_pn(normalize(x))}
    if len(lids) == 1 and len(pns) == 1:
        out.add((lids.pop(), pns.pop()))
    return out
