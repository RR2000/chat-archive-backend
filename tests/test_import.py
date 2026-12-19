import json

from chat_archive import db, importer
from tests.conftest import FRIEND_LID, FRIEND_PN, GROUP, ME, wa


def write(path, rows):
    path.write_text("".join(json.dumps(r) + "\n" for r in rows) + "not json\n", encoding="utf-8")


def test_import_old_archive(tmp_path):
    msgs = [wa(FRIEND_PN, "M1", from_me=True), wa(FRIEND_LID, "M2"),
            wa(GROUP, "G1", participant=FRIEND_LID, participantAlt=FRIEND_PN)]
    write(tmp_path / "messages.jsonl", [
        {"id": m["key"]["id"], "chat_jid": m["key"]["remoteJid"], "from_me": m["key"]["fromMe"],
         "sender_jid": ME.replace("@", ":7@") if m["key"]["fromMe"] else None, "source": "history", "raw_json": m}
        for m in msgs])
    write(tmp_path / "contacts.jsonl", [{"jid": FRIEND_PN, "name": "Friend", "notify": None, "ts": 1}])
    write(tmp_path / "chats.jsonl", [{"jid": GROUP, "name": "Gruppo", "ts": 1}])
    (tmp_path / "media.jsonl").write_text('{"id": "x"}\n', encoding="utf-8")
    out = importer.run(str(tmp_path), out=open("nul" if __import__("os").name == "nt" else "/dev/null", "w"))
    assert out["message_lines"] == 4 and out["messages_stored"] == 3 and out["broken_lines"] == 3
    assert out["aliases_learned"] == 1 and out["media_lines"] == 1
    assert out["after"]["lid_chats"] == 0 and out["after"]["chats"] == 2
    with db.tx() as cur:
        cur.execute("SELECT me_pn FROM account")
        assert cur.fetchone()["me_pn"] == ME
        cur.execute("SELECT sender_jid FROM message WHERE wa_id = 'M1'")
        assert cur.fetchone()["sender_jid"] == ME
        cur.execute("SELECT count(*) AS n FROM import_run WHERE finished_at IS NOT NULL")
        assert cur.fetchone()["n"] == 1
    again = importer.run(str(tmp_path), out=open("nul" if __import__("os").name == "nt" else "/dev/null", "w"))
    assert again["messages_stored"] == 0
