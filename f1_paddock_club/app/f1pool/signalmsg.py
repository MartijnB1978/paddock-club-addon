"""Signal group messages through a signal-cli-rest-api backend (the Signal Messenger add-on).

Settings (admin page): signal_url (e.g. http://xxxxxxxx-signal-messenger:8080), signal_number (the linked
account) and signal_group (group id as the REST API lists it). Sending never blocks the caller."""
import logging
import threading

import requests

from . import db

log = logging.getLogger("signal")
TIMEOUT = 60


def url():
    return (db.setting("signal_url") or "").strip().rstrip("/")


def configured():
    return bool(url() and db.setting("signal_number") and db.setting("signal_group"))


def _get(path):
    r = requests.get(url() + path, timeout=25)
    r.raise_for_status()
    return r.json()


def status():
    """What the admin page shows: backend reachable, linked accounts, groups of the chosen account."""
    out = {"url": url(), "ok": False, "error": "", "accounts": [], "groups": [],
           "number": db.setting("signal_number") or "", "group": db.setting("signal_group") or ""}
    if not out["url"]:
        return out
    try:
        _get("/v1/about")
        out["ok"] = True
        # newer API versions list objects ({"number": ..., "aci": ...}), older ones plain numbers
        out["accounts"] = [a.get("number") if isinstance(a, dict) else a for a in (_get("/v1/accounts") or [])]
        out["accounts"] = [a for a in out["accounts"] if a]
        num = out["number"] or (out["accounts"][0] if len(out["accounts"]) == 1 else "")
        out["number"] = num
        if num:
            out["groups"] = sorted(({"id": g.get("id"), "name": g.get("name") or g.get("id")}
                                    for g in _get(f"/v1/groups/{requests.utils.quote(num)}") or []),
                                   key=lambda g: g["name"].lower())
    except (requests.RequestException, ValueError, TypeError, AttributeError) as exc:
        out["error"] = str(exc)
    return out


def send_group(text, background=True):
    """Post text in the configured group. Returns False when Signal isn't set up."""
    if not configured():
        return False

    def _send():
        try:
            r = requests.post(url() + "/v2/send", timeout=TIMEOUT, json={
                "message": text, "number": db.setting("signal_number"),
                "recipients": [db.setting("signal_group")]})
            if r.status_code >= 300:
                raise requests.HTTPError(f"{r.status_code} {r.text[:200]}")
            db.logmsg("info", f"Signal message sent to the group: {text.splitlines()[0][:80]}")
        except requests.RequestException as exc:
            db.logmsg("error", f"Signal message failed: {exc}")
    if background:
        threading.Thread(target=_send, daemon=True).start()
    else:
        _send()
    return True
