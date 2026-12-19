from chat_archive import jids


def test_normalize():
    assert jids.normalize("390000000002:12@s.whatsapp.net") == "390000000002@s.whatsapp.net"
    assert jids.normalize("390000000002@c.us") == "390000000002@s.whatsapp.net"
    assert jids.normalize("111_1:3@lid") == "111@lid"
    assert jids.normalize("120363000000000001@g.us") == "120363000000000001@g.us"
    assert jids.normalize("") is None
    assert jids.normalize(None) is None
    assert jids.normalize("nonsense") is None


def test_kind():
    assert jids.kind("1@lid") == "direct"
    assert jids.kind("1@s.whatsapp.net") == "direct"
    assert jids.kind("1@g.us") == "group"
    assert jids.kind("status@broadcast") == "broadcast"
    assert jids.kind("1@newsletter") == "newsletter"


def test_pairs_from_key():
    assert jids.pairs_from_key({"remoteJid": "5@lid", "remoteJidAlt": "39@s.whatsapp.net"}) == {
        ("5@lid", "39@s.whatsapp.net")}
    assert jids.pairs_from_key({"remoteJid": "g@g.us", "participant": "39:2@s.whatsapp.net",
                                "participantAlt": "5@lid"}) == {("5@lid", "39@s.whatsapp.net")}
    assert jids.pairs_from_key({"remoteJid": "5@lid", "fromMe": True, "id": "x"}) == set()
    assert jids.pairs_from_key({"remoteJid": "5@lid", "senderPn": "39@s.whatsapp.net"}) == {
        ("5@lid", "39@s.whatsapp.net")}


def test_pairs_from_contact():
    assert jids.pairs_from_contact({"id": "5@lid", "phoneNumber": "39@s.whatsapp.net"}) == {
        ("5@lid", "39@s.whatsapp.net")}
    assert jids.pairs_from_contact({"id": "39@s.whatsapp.net", "lid": "5@lid", "name": "x"}) == {
        ("5@lid", "39@s.whatsapp.net")}
    assert jids.pairs_from_contact({"id": "39@s.whatsapp.net"}) == set()
