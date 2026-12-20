"""Re-uploads from the phone: background work never asks, it queues; the batch asks for the queued files in one go; the
API asks for one message only when told to, within its hourly limit. Fake device and gateway, synthetic data only."""
import json
import logging
import time
from datetime import UTC, datetime, timedelta

import pytest

from chat_archive import db, media, mediatext, reupload, store
from tests.conftest import ME
from tests.test_api import GOOD, FakeDevice
from tests.test_mediatext import FakeGateway, media_msg

PAST_OE = format(int(time.time()) - 86400, "X")
FUTURE_OE = format(int(time.time()) + 20 * 86400, "X")


@pytest.fixture
def env(app):
    mediatext.reset()
    dev, gw = FakeDevice(), FakeGateway()
    cfg = dict(app.config["CA"], DEVICE_URL=dev.url, AI_BASE=gw.url, AI_KEY="k" * 48, TEXT_PAUSE_SECONDS=5,
               VISION_MODEL="", REUPLOAD_CHUNK=2, REUPLOAD_API_PER_HOUR=1)
    yield cfg, dev, gw
    dev.srv.shutdown()
    gw.srv.shutdown()
    mediatext.reset()


def seed(n=3, oe=FUTURE_OE):
    """n voice notes of the last days (message ids 1..n, the newest last), links valid until `oe`."""
    now = time.time()
    msgs = []
    for i in range(n):
        m = media_msg(f"V{i}", now - (n - i) * 86400)
        m["message"]["audioMessage"]["directPath"] = f"/v/{i}.enc?ccb=11-4&oe={oe}"
        msgs.append(m)
    with db.tx() as cur:
        store.set_me(cur, pn=ME)
        store.add_messages(cur, msgs, "live")


def row(mid):
    with db.tx() as cur:
        cur.execute("""SELECT md.*, m.raw FROM media md JOIN message m ON m.id = md.message_id
                       WHERE md.message_id = %s""", (mid,))
        return cur.fetchone()


def paths(dev):
    return [c[0] for c in dev.calls]


def queue_all(n):
    with db.tx() as cur:
        for mid in range(1, n + 1):
            reupload.queue(cur, mid)


def test_link_expiry():
    assert media.link_expiry("/v/x.enc?ccb=11-4&oh=01_Q&oe=6789ABCD&_nc_sid=5e03e0") == datetime.fromtimestamp(
        0x6789ABCD, UTC)
    assert media.link_expiry("/p") is None and media.link_expiry(None) is None and media.link_expiry("/p?oe=zz") is None
    assert media.link_expired(f"/p?oe={PAST_OE}") and not media.link_expired(f"/p?oe={FUTURE_OE}")
    assert not media.link_expired("/p")


def test_new_link_inside_wrappers():
    raw = {"key": {"id": "X"}, "message": {"ephemeralMessage": {"message": {
        "imageMessage": {"mediaKey": "a2V5", "directPath": "/old", "url": "https://mmg.whatsapp.net/old",
                         "contextInfo": {"quotedMessage": {"imageMessage": {"directPath": "/quoted"}}}}}}}}
    out = media.with_new_link(raw, "/new", "https://mmg.whatsapp.net/new")
    img = out["message"]["ephemeralMessage"]["message"]["imageMessage"]
    assert img["directPath"] == "/new" and img["url"] == "https://mmg.whatsapp.net/new"
    assert img["contextInfo"]["quotedMessage"]["imageMessage"]["directPath"] == "/quoted"
    assert raw["message"]["ephemeralMessage"]["message"]["imageMessage"]["directPath"] == "/old"  # a copy
    with pytest.raises(ValueError):
        media.with_new_link({"message": {"conversation": "x"}}, "/new", None)


def test_worker_queues_expired_and_never_asks_the_phone(env, caplog):
    cfg, dev, gw = env
    seed(2)
    caplog.set_level(logging.INFO)
    dev.status = 410                                     # the media server no longer has the files
    assert mediatext.run_once(cfg) == ("expired", 0)    # newest first: message 2
    assert mediatext.run_once(cfg) == ("expired", 0)
    assert mediatext.run_once(cfg)[0] == "idle"         # queued media are not the worker's any more
    assert paths(dev) == ["/media", "/media"] and not gw.calls
    for mid in (1, 2):
        r = row(mid)
        assert r["reupload_wanted_at"] is not None and r["text_attempts"] == 0 and r["fetch_error"] == "expired"
    assert "queued for the re-upload batch, phone not asked" in caplog.text


def test_worker_link_date_needs_no_download(env):
    cfg, dev, _ = env
    seed(1, oe=PAST_OE)
    assert mediatext.run_once(cfg) == ("expired", 0)
    assert dev.calls == [] and row(1)["reupload_wanted_at"] is not None


def test_batch_newest_first_then_the_worker_downloads(env, caplog):
    cfg, dev, gw = env
    seed(3)
    queue_all(3)
    caplog.set_level(logging.INFO)
    assert reupload.run_batch(cfg, "manual", limit=2, dry_run=True)["picked"] == 2
    assert dev.calls == []                               # a dry run sends nothing
    s = reupload.run_batch(cfg, "manual", limit=2)
    assert (s["asked"], s["ok"], s["gone"], s["failed"], s["queued"], s["note"]) == (2, 2, 0, 0, 1, None)
    assert paths(dev) == ["/reupload"]                   # one call, both messages (chunk of 2)
    req = json.loads(dev.calls[0][2])
    assert [m["key"]["id"] for m in req["messages"]] == ["V2", "V1"] and req["source"] == "batch"
    assert req["concurrency"] == cfg["REUPLOAD_CONCURRENCY"]
    r = row(3)
    assert r["reupload_wanted_at"] is None and r["direct_path"] == "/renewed/V2?oe=7FFFFFFF"
    assert r["raw"]["message"]["audioMessage"]["directPath"] == "/renewed/V2?oe=7FFFFFFF"
    assert r["raw"]["message"]["audioMessage"]["mediaKey"] == "a2V5" and r["fetch_error"] is None
    assert row(1)["reupload_wanted_at"] is not None     # the oldest waits for the next run
    # the worker takes the renewed messages like any other, with the new link
    dev.status = 410
    assert mediatext.run_once(cfg)[0] == "done"
    assert b"/renewed/V2" in dev.calls[-1][2] and row(3)["text_kind"] == "transcript"
    with db.tx() as cur:
        cur.execute("SELECT source, asked, ok, finished_at IS NOT NULL AS done FROM reupload_run")
        assert cur.fetchall() == [{"source": "manual", "asked": 2, "ok": 2, "done": True}]
    assert "reupload (manual): 2 asked to the phone, 2 ok" in caplog.text


def test_batch_outcomes(env):
    cfg, dev, _ = env
    seed(3)
    queue_all(3)
    answers = {"V2": {"ok": False, "error": "not_on_phone"}, "V1": {"ok": False, "error": "failed_418"},
               "V0": {"ok": True, "directPath": "/renewed/V0?oe=7FFFFFFF", "url": None}}
    dev.reupload_answer = lambda m: answers[m["key"]["id"]]
    s = reupload.run_batch(cfg, "manual")
    assert (s["asked"], s["ok"], s["gone"], s["failed"]) == (3, 1, 1, 1)
    gone = row(3)
    assert gone["reupload_wanted_at"] is None and gone["text_error"] == "media_gone"
    assert gone["text_attempts"] == cfg["TEXT_MAX_ATTEMPTS"]           # the worker gives up on it
    again = row(2)
    assert again["reupload_wanted_at"] is not None and again["reupload_attempts"] == 1
    for _ in range(cfg["REUPLOAD_MAX_ATTEMPTS"] - 1):
        reupload.run_batch(cfg, "manual")
    out = row(2)
    assert out["reupload_wanted_at"] is None and out["text_error"] == "reupload_failed"


def test_phone_silent_counts_nothing(env):
    cfg, dev, _ = env
    seed(3)
    queue_all(3)
    dev.reupload_answer = lambda m: {"ok": False, "error": "timeout"}
    s = reupload.run_batch(cfg, "manual")
    assert s["note"] == "phone_not_answering" and paths(dev) == ["/reupload"]   # stops after the first chunk
    assert all(row(m)["reupload_attempts"] == 0 and row(m)["reupload_wanted_at"] for m in (1, 2, 3))
    dev.reupload_status = 503
    assert reupload.run_batch(cfg, "manual")["note"] == "device_not_connected"


def test_night_batch_only_after_a_watched_run(env):
    cfg, dev, _ = env
    cfg = dict(cfg, REUPLOAD_AT="03:30", TIMEZONE="Europe/Rome", REUPLOAD_WINDOW_HOURS=3)
    rome = datetime(2026, 12, 21, 2, 40, tzinfo=UTC)                 # 03:40 in Rome
    seed(2)
    queue_all(2)
    assert not reupload.due(cfg, rome)                               # never before a first run by hand
    with db.tx() as cur:
        cur.execute("INSERT INTO reupload_run (source, asked) VALUES ('manual', 1)")
    assert reupload.due(cfg, rome)
    assert not reupload.due(cfg, rome - timedelta(minutes=20))       # 03:20: before the window
    assert not reupload.due(cfg, rome + timedelta(hours=3))          # 06:40: after it
    assert not reupload.due(dict(cfg, REUPLOAD_AT="off"), rome)
    with db.tx() as cur:
        cur.execute("INSERT INTO reupload_run (source, asked, started_at) VALUES ('nightly', 2, %s)", (rome,))
    assert not reupload.due(cfg, rome + timedelta(minutes=5))        # once a night
    assert reupload.due(cfg, rome + timedelta(days=1))               # the next night


def test_api_expired_queues_and_asks_only_when_told(app, public, env):
    cfg, dev, _ = env
    seed(2)
    old = dict(app.config["CA"])
    app.config["CA"].update(DEVICE_URL=dev.url, REUPLOAD_API_PER_HOUR=1)
    try:
        dev.status = 410
        r = public.get("/api/v1/messages/2/media", headers=GOOD)
        assert r.status_code == 410 and r.json["error"] == "expired" and paths(dev) == ["/media"]
        assert row(2)["reupload_wanted_at"] is not None
        r = public.get("/api/v1/messages/2/media?reupload=1", headers=GOOD)
        assert r.status_code == 200 and r.data == b"OggS-fake-voice"
        assert paths(dev) == ["/media", "/media", "/reupload", "/media"]
        assert json.loads(dev.calls[2][2])["source"] == "api"
        assert row(2)["reupload_wanted_at"] is None and row(2)["direct_path"].startswith("/renewed/")
        # the hourly limit: the next message is not asked
        r = public.get("/api/v1/messages/1/media?reupload=1", headers=GOOD)
        assert r.status_code == 429 and r.json["error"] == "reupload_rate_limited"
        assert paths(dev).count("/reupload") == 1 and row(1)["reupload_wanted_at"] is not None
    finally:
        app.config["CA"].clear()
        app.config["CA"].update(old)
