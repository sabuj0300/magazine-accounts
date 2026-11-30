"""Sending e-mail through the Gmail API (HTTPS).  Render's free plan blocks normal SMTP ports, so the Gmail API is used.

Settings (Render > Environment).  The Google account that authorised the token is the sender.
    MAIL_CLIENT_ID, MAIL_CLIENT_SECRET, MAIL_REFRESH_TOKEN   (if missing, the GDRIVE_* values are used - same token
                                                             when it was created with both permissions)
    MAIL_FROM            shown as sender name/address (default: the authorised account)
    ADMIN_NOTIFY_EMAIL   gets a message whenever a user writes a suggestion/problem (default theahmadi1922@gmail.com)
"""
import base64
import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from email.message import EmailMessage
from email.utils import formataddr

TOKEN_URL = os.environ.get("GDRIVE_TOKEN_URL", "https://oauth2.googleapis.com/token")
SEND_URL = os.environ.get("GMAIL_API_URL", "https://gmail.googleapis.com/gmail/v1/users/me/messages/send")
ADMIN_DEFAULT = "theahmadi1922@gmail.com"
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-']+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_lock = threading.Lock()
_tok = {"v": None, "exp": 0}


class MailError(Exception):
    pass


def _env(*names):
    for n in names:
        v = os.environ.get(n, "").strip()
        if v:
            return v
    return ""


def settings():
    return dict(client_id=_env("MAIL_CLIENT_ID", "GDRIVE_CLIENT_ID"),
                client_secret=_env("MAIL_CLIENT_SECRET", "GDRIVE_CLIENT_SECRET"),
                refresh_token=_env("MAIL_REFRESH_TOKEN", "GDRIVE_REFRESH_TOKEN"),
                sender=_env("MAIL_FROM"), admin=_env("ADMIN_NOTIFY_EMAIL") or ADMIN_DEFAULT)


def configured():
    s = settings()
    return bool(s["client_id"] and s["client_secret"] and s["refresh_token"])


def admin_address():
    return settings()["admin"]


def split_addresses(text):
    """'a@x.com; b@y.com' -> (valid list, invalid list)."""
    good, bad = [], []
    for p in re.split(r"[,;\s]+", text or ""):
        p = p.strip().strip("<>")
        if not p:
            continue
        (good if EMAIL_RE.match(p) else bad).append(p)
    seen, out = set(), []
    for a in good:
        if a.lower() not in seen:
            seen.add(a.lower())
            out.append(a)
    return out, bad


def _token():
    with _lock:
        if _tok["v"] and time.time() < _tok["exp"] - 60:
            return _tok["v"]
        s = settings()
        data = urllib.parse.urlencode({"client_id": s["client_id"], "client_secret": s["client_secret"],
                                       "refresh_token": s["refresh_token"], "grant_type": "refresh_token"}).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(TOKEN_URL, data=data), timeout=30) as r:
                j = json.load(r)
        except urllib.error.HTTPError as e:
            raise MailError(f"Google refused the login token ({e.code}). Create the token again with the Gmail "
                            f"permission.") from e
        except OSError as e:
            raise MailError(f"Cannot reach Google: {e}") from e
        _tok["v"], _tok["exp"] = j["access_token"], time.time() + int(j.get("expires_in", 3600))
        return _tok["v"]


def send_mail(to, subject, text, html=None, reply_to=None, attachments=None):
    """Send one message; `to` is one address or a list.  Raises MailError."""
    if not configured():
        raise MailError("E-mail is not set up yet (MAIL_/GDRIVE_ settings missing).")
    addrs = [to] if isinstance(to, str) else list(to)
    addrs = [a for a in addrs if EMAIL_RE.match(a or "")]
    if not addrs:
        raise MailError("No valid e-mail address.")
    s = settings()
    m = EmailMessage()
    m["To"] = ", ".join(addrs)
    if s["sender"]:
        m["From"] = s["sender"] if "@" in s["sender"] else formataddr((s["sender"], "me"))
    m["Subject"] = " ".join(str(subject).split())[:200]       # no line breaks -> no header injection
    if reply_to and EMAIL_RE.match(reply_to):
        m["Reply-To"] = reply_to
    m.set_content(text)
    if html:
        m.add_alternative(html, subtype="html")
    for fname, data, mime in (attachments or []):
        mt, st = (mime or "application/octet-stream").split("/", 1)
        m.add_attachment(data, maintype=mt, subtype=st, filename=fname)
    raw = base64.urlsafe_b64encode(m.as_bytes()).decode()
    req = urllib.request.Request(SEND_URL, data=json.dumps({"raw": raw}).encode(),
                                 headers={"Authorization": "Bearer " + _token(), "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            r.read()
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        if e.code in (401, 403):
            _tok["v"] = None
        raise MailError(f"Gmail refused ({e.code}): {body}") from e
    except OSError as e:
        raise MailError(f"Cannot reach Gmail: {e}") from e
