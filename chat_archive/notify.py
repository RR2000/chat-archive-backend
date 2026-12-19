"""Alarms to Home Assistant (webhook, JSON {title, message, level, tag}, English). Background, never fails."""
import json
import logging
import threading
import urllib.request

log = logging.getLogger("chat_archive")


def home_assistant(cfg, title, message, level="warning", tag="chat-archive"):
    if not cfg["HA_WEBHOOK_BASE"] or not cfg["HA_WEBHOOK_ID"]:
        return False
    url = cfg["HA_WEBHOOK_BASE"] + cfg["HA_WEBHOOK_ID"]
    body = json.dumps({"title": title, "message": message, "level": level, "tag": tag}).encode()

    def post():
        try:
            req = urllib.request.Request(url, data=body, method="POST", headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).close()  # noqa: S310 - fixed base from the stack
        except Exception as e:
            log.warning("Home Assistant webhook failed: %s", type(e).__name__)

    threading.Thread(target=post, daemon=True).start()
    return True
