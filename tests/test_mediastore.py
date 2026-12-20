"""The encrypted copy of the media (chat_archive/mediastore.py). Synthetic bytes only, a throwaway key and folder."""
import base64
import os

import contextlib

import pytest

from chat_archive import db, mediastore, store
from tests.conftest import ME
from tests.test_api import GOOD, FakeDevice
from tests.test_mediatext import media_msg

KEY = base64.b64encode(bytes(range(32))).decode()


@pytest.fixture
def cfg(app, tmp_path):
    return dict(app.config["CA"], MEDIA_DIR=str(tmp_path), MEDIA_KEY=KEY, MEDIA_STORE="on-fetch")


@contextlib.contextmanager
def app_cfg(app, **over):
    """The app's settings dict changed in place (its routes hold that dict), restored after."""
    c = app.config["CA"]
    old = {k: c.get(k) for k in over}
    c.update(over)
    try:
        yield
    finally:
        c.update(old)


def test_put_get_dedup_and_tamper(cfg, tmp_path):
    rel, n = mediastore.put(cfg, b"synthetic photo bytes")
    assert rel == f"{n[:2]}/{n}.cam" and len(n) == 64
    raw = (tmp_path / rel).read_bytes()
    assert raw[:4] == b"CAM1" and b"synthetic" not in raw                 # encrypted
    assert mediastore.put(cfg, b"synthetic photo bytes") == (rel, n)      # stored once
    assert mediastore.get(cfg, rel) == b"synthetic photo bytes"
    import hashlib
    assert n != hashlib.sha256(b"synthetic photo bytes").hexdigest()      # the name does not reveal the content
    other, _ = mediastore.put(cfg, b"another synthetic file")
    os.replace(tmp_path / other, tmp_path / rel)                          # a file swapped in the share
    with pytest.raises(mediastore.StoreError):
        mediastore.get(cfg, rel)
    with pytest.raises(mediastore.StoreError):
        third, _ = mediastore.put(cfg, b"third synthetic file")
        mediastore.get(dict(cfg, MEDIA_KEY=base64.b64encode(b"x" * 32).decode()), third)   # another key
    with pytest.raises(mediastore.StoreError):
        mediastore.put(dict(cfg, MEDIA_KEY="short"), b"x")


def test_on_fetch_then_served_without_the_device(app, public, cfg):
    dev = FakeDevice()
    with app_cfg(app, DEVICE_URL=dev.url, MEDIA_DIR=cfg["MEDIA_DIR"], MEDIA_KEY=KEY, MEDIA_STORE="on-fetch"):
        with db.tx() as cur:
            store.set_me(cur, pn=ME)
            store.add_messages(cur, [media_msg("P1", 1760000000, kind="image")], "live")
        r = public.get("/api/v1/messages/1/media", headers=GOOD)
        assert r.status_code == 200 and r.data == b"OggS-fake-voice" and len(dev.calls) == 1
        with db.tx() as cur:
            cur.execute("SELECT stored_path, stored_sha256, stored_at IS NOT NULL AS at FROM media WHERE message_id = 1")
            row = cur.fetchone()
        assert row["stored_path"].endswith(".cam") and row["at"]
        dev.status = 503                                                  # device gone: the copy answers
        r = public.get("/api/v1/messages/1/media", headers=GOOD)
        assert r.status_code == 200 and r.data == b"OggS-fake-voice" and len(dev.calls) == 1
        assert public.get("/api/v1/messages/1", headers=GOOD).json["media"]["stored"] is True
    dev.srv.shutdown()


def test_off_stores_nothing(app, public, cfg, tmp_path):
    dev = FakeDevice()
    with app_cfg(app, DEVICE_URL=dev.url, MEDIA_DIR=cfg["MEDIA_DIR"], MEDIA_KEY=KEY, MEDIA_STORE="off"):
        with db.tx() as cur:
            store.add_messages(cur, [media_msg("P2", 1760000000, kind="image")], "live")
        assert public.get("/api/v1/messages/1/media", headers=GOOD).status_code == 200
        assert list(tmp_path.iterdir()) == []
    dev.srv.shutdown()


def test_estimate(cfg):
    with db.tx() as cur:
        store.add_messages(cur, [media_msg("E1", 1760000000), media_msg("E2", 1760000001, kind="image")], "live")
        rows = mediastore.estimate(cur, 30)
    assert {r["kind"]: r["messages"] for r in rows} == {"audio": 1, "image": 1}
