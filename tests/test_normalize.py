import base64

from chat_archive import normalize as n


def test_to_int():
    assert n.to_int("1760000000") == 1760000000
    assert n.to_int(5) == 5
    assert n.to_int({"low": 5, "high": 1, "unsigned": True}) == 5 + 2**32
    assert n.to_int({"low": -1, "high": 0}) == 2**32 - 1
    assert n.to_int(None) is None
    assert n.to_int("x") is None


def test_to_b64():
    assert n.to_b64("AAEC") == "AAEC"
    assert n.to_b64({"type": "Buffer", "data": "AAEC"}) == "AAEC"
    assert n.to_b64({"type": "Buffer", "data": [0, 1, 2]}) == base64.b64encode(bytes([0, 1, 2])).decode()
    assert n.to_b64(None) is None


def test_voice_note_reference():
    msg = {"key": {"remoteJid": "5@lid", "fromMe": False, "id": "A1"}, "messageTimestamp": 1760000000,
           "message": {"audioMessage": {"mimetype": "audio/ogg; codecs=opus", "fileLength": "12345", "seconds": 7,
                                        "ptt": True, "mediaKey": {"type": "Buffer", "data": "a2V5"},
                                        "directPath": "/v/t62/x", "url": "https://mmg.whatsapp.net/x",
                                        "fileSha256": "c2hh", "fileEncSha256": "ZW5j"},
                       "messageContextInfo": {}}}
    r = n.message_row(msg, "live")
    assert r["type"] == "audioMessage"
    assert r["media"] == {"kind": "audio", "mime": "audio/ogg; codecs=opus", "size": 12345, "seconds": 7, "ptt": True,
                          "file_name": None, "media_key": "a2V5", "direct_path": "/v/t62/x",
                          "url": "https://mmg.whatsapp.net/x", "file_sha256": "c2hh", "file_enc_sha256": "ZW5j"}
    assert r["raw_sender_jid"] == "5@lid"
    assert r["ts"].year == 2025


def test_wrappers_and_text():
    msg = {"key": {"remoteJid": "g@g.us", "fromMe": False, "id": "A2", "participant": "39:1@s.whatsapp.net"},
           "messageTimestamp": "1760000000",
           "message": {"ephemeralMessage": {"message": {"extendedTextMessage": {"text": "testo"}}}}}
    r = n.message_row(msg, "history")
    assert r["type"] == "extendedTextMessage"
    assert r["body"] == "testo"
    assert r["raw_sender_jid"] == "39@s.whatsapp.net"
    caption = {"key": {"remoteJid": "1@s.whatsapp.net", "id": "A3"},
               "message": {"documentWithCaptionMessage": {"message": {"documentMessage": {"fileName": "f.pdf",
                                                                                          "caption": "doc"}}}}}
    r = n.message_row(caption, "live")
    assert r["media"]["kind"] == "document" and r["media"]["file_name"] == "f.pdf" and r["body"] == "doc"


def test_not_storable():
    assert n.message_row({"key": {"remoteJid": "1@s.whatsapp.net", "id": "x"}}, "live") is None
    assert n.message_row({"message": {"conversation": "x"}}, "live") is None
    assert n.message_row("x", "live") is None


def test_own_message_sender():
    msg = {"key": {"remoteJid": "1@s.whatsapp.net", "fromMe": True, "id": "x"}, "message": {"conversation": "a"}}
    assert n.message_row(msg, "live", me_pn="2@s.whatsapp.net")["raw_sender_jid"] == "2@s.whatsapp.net"
