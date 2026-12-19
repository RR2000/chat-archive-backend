"""The lid problem end to end on the store: one person under a lid and a phone number becomes one conversation."""
from chat_archive import db, store
from tests.conftest import FRIEND_LID, FRIEND_PN, GROUP, ME, wa


def chats(cur):
    cur.execute("SELECT jid, message_count FROM chat ORDER BY jid")
    return {r["jid"]: r["message_count"] for r in cur.fetchall()}


def test_lid_chat_merges_when_mapping_arrives():
    with db.tx() as cur:
        store.set_me(cur, pn=ME)
        # what the old archive looks like: own messages under the phone jid, the friend's under the lid
        out = store.add_messages(cur, [wa(FRIEND_PN, "M1", from_me=True), wa(FRIEND_PN, "M2", from_me=True),
                                       wa(FRIEND_LID, "M3"), wa(FRIEND_LID, "M4"),
                                       # the same message seen under both keys
                                       wa(FRIEND_LID, "M2", from_me=True)], "import")
        assert out == {"stored": 5, "skipped": 0, "aliases": 0}
        assert chats(cur) == {FRIEND_PN: 2, FRIEND_LID: 3}
        assert store.add_lid_mappings(cur, [{"lid": FRIEND_LID, "pn": FRIEND_PN}]) == 1
        assert chats(cur) == {FRIEND_PN: 4}
        cur.execute("SELECT count(*) AS n FROM message WHERE chat_jid = %s AND NOT from_me AND sender_jid = %s",
                    (FRIEND_PN, FRIEND_PN))
        assert cur.fetchone()["n"] == 2
        cur.execute("SELECT count(DISTINCT raw_chat_jid) AS n FROM message")
        assert cur.fetchone()["n"] == 2  # the raw jids stay as received
        # a new lid message after the mapping lands in the merged chat directly
        store.add_messages(cur, [wa(FRIEND_LID, "M5")], "live")
        assert chats(cur) == {FRIEND_PN: 5}
        # same mapping again: nothing new
        assert store.add_lid_mappings(cur, [{"lidJid": FRIEND_LID, "pnJid": FRIEND_PN}], "history_mapping") == 0


def test_pairs_learnt_from_message_keys():
    with db.tx() as cur:
        store.add_messages(cur, [wa(FRIEND_LID, "L1")], "history")
        out = store.add_messages(cur, [wa(GROUP, "G1", participant=FRIEND_LID, participantAlt=FRIEND_PN, push="F")],
                                 "live")
        assert out["aliases"] == 1
        assert chats(cur) == {FRIEND_PN: 1, GROUP: 1}
        cur.execute("SELECT sender_jid, raw_sender_jid FROM message WHERE wa_id = 'G1'")
        assert cur.fetchone() == {"sender_jid": FRIEND_PN, "raw_sender_jid": FRIEND_LID}
        cur.execute("SELECT source FROM jid_alias")
        assert cur.fetchone()["source"] == "key_alt"


def test_idempotent_and_counts():
    with db.tx() as cur:
        batch = [wa(FRIEND_PN, f"X{i}", ts=1760000000 + i) for i in range(10)] + [{"key": {}}, {"bad": 1}]
        assert store.add_messages(cur, batch, "history")["stored"] == 10
        assert store.add_messages(cur, batch, "history")["stored"] == 0
        cur.execute("SELECT message_count, first_ts < last_ts AS ordered FROM chat")
        assert cur.fetchone() == {"message_count": 10, "ordered": True}


def test_contacts_and_view():
    with db.tx() as cur:
        out = store.add_contacts(cur, [{"id": FRIEND_LID, "notify": "Fr"},
                                       {"id": FRIEND_PN, "name": "Friend", "lid": FRIEND_LID}])
        assert out == {"changed": 2, "aliases": 1}
        cur.execute("SELECT jid, name, notify, raw_jids FROM contact_view")
        assert cur.fetchall() == [{"jid": FRIEND_PN, "name": "Friend", "notify": "Fr",
                                   "raw_jids": [FRIEND_LID, FRIEND_PN]}]


def test_chat_names():
    with db.tx() as cur:
        assert store.add_chats(cur, [{"id": GROUP, "subject": "Gruppo"}, {"id": FRIEND_LID}]) == 2
        assert store.add_chats(cur, [{"id": GROUP, "subject": "Gruppo"}]) == 0
        store.add_lid_mappings(cur, [{"lid": FRIEND_LID, "pn": FRIEND_PN}])
        cur.execute("SELECT jid FROM chat ORDER BY jid")
        assert [r["jid"] for r in cur.fetchall()] == [GROUP, FRIEND_PN]


def test_device_state_alert_once():
    with db.tx() as cur:
        assert store.set_device_state(cur, "open") is False
        assert store.set_device_state(cur, "logged_out") is True
        assert store.set_device_state(cur, "logged_out") is False
        assert store.set_device_state(cur, "open") is False
        assert store.set_device_state(cur, "logged_out") is True


def test_media_row_and_stats():
    msg = {"key": {"remoteJid": FRIEND_PN, "id": "V1"}, "messageTimestamp": "1760000000",
           "message": {"audioMessage": {"ptt": True, "seconds": "4", "mediaKey": "a2V5", "directPath": "/p",
                                        "fileLength": "10"}}}
    with db.tx() as cur:
        store.add_messages(cur, [msg], "live")
        s = store.stats(cur)
        assert (s["messages"], s["media"], s["voice_notes"], s["media_refs"], s["media_stored"]) == (1, 1, 1, 1, 0)
