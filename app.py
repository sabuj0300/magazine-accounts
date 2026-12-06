import calendar
import io
import json
import math
import os
import re
import secrets
import tempfile
import urllib.parse
import threading
import time
from datetime import date, datetime, timedelta, timezone
from functools import wraps

import click
from flask import (Flask, Response, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

from markupsafe import escape

import db
import gdrive_backup
import mailer

# ------------------------------------------------------------------ settings
FEE_PER_YEAR = 250      # Taka per year = 24 issues  ->  250/24 Taka per issue
ISSUES_PER_YEAR = 24    # fortnightly magazine
FY_START_MONTH = 7      # financial year July - June
PER_PAGE = 50
ROWS_CHOICES = ("50", "100", "200", "500")      # rows per page the user can choose
LOGIN_MAX_FAILS = 5          # wrong passwords in a row before the account is locked
LOGIN_LOCK_MINUTES = 10
LOGIN_FAIL_WINDOW = 30       # failures older than this many minutes are forgotten
ROUND_TO = 1            # "amount to pay" is rounded UP to a multiple of this (1 = whole Taka, 5 = nearest 5 Taka)
# Can a local Jama'at user record new payments? (False = only the central admin records money)
JAMAAT_USERS_CAN_ADD_PAYMENTS = True
SINGLE_DEVICE_LOGIN = True      # a user can be signed in on ONE device at a time
IDLE_MINUTES = 30               # no activity for this long -> signed out, and another device may log in

# Optional overrides from a settings file (the desktop program keeps one next to the database)
try:
    import json as _json
    with open(os.environ.get("MAGAZINE_SETTINGS", ""), encoding="utf-8") as _f:
        _cfg = _json.load(_f)
    _fee = float(_cfg.get("fee_per_year", FEE_PER_YEAR))
    FEE_PER_YEAR = int(_fee) if _fee.is_integer() else _fee
    ISSUES_PER_YEAR = int(_cfg.get("issues_per_year", ISSUES_PER_YEAR))
    ROUND_TO = int(_cfg.get("round_to", ROUND_TO))
    PER_PAGE = int(_cfg.get("rows_per_page", PER_PAGE))
    JAMAAT_USERS_CAN_ADD_PAYMENTS = bool(_cfg.get("jamaat_users_can_add_payments", JAMAAT_USERS_CAN_ADD_PAYMENTS))
    SINGLE_DEVICE_LOGIN = bool(_cfg.get("single_device_login", SINGLE_DEVICE_LOGIN))
    IDLE_MINUTES = int(_cfg.get("idle_logout_minutes", IDLE_MINUTES))
except (OSError, ValueError, TypeError):
    pass

try:
    from version import VERSION as APP_VERSION
except ImportError:
    APP_VERSION = "dev"

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "change-this-secret-key-before-going-live")
if os.environ.get("RENDER"):                       # running online on Render (https)
    app.config.update(SESSION_COOKIE_SECURE=True, SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax")
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024      # biggest Excel upload: 5 MB
app.teardown_appcontext(db.close_db)


# ------------------------------------------------------------------ date helpers
def today():
    # Bangladesh time (UTC+6) even when the server (e.g. Render) runs on UTC
    return datetime.now(timezone(timedelta(hours=6))).date()


def fy_of(d):
    """Financial-year start year of a date (2025-07-01 .. 2026-06-30 -> 2025)."""
    if isinstance(d, str):
        d = datetime.strptime(d[:10], "%Y-%m-%d").date()
    return d.year if d.month >= FY_START_MONTH else d.year - 1


def fy_label(y):
    return f"{y}-{str(y + 1)[2:]}"


def fy_range(y):
    return f"{y}-07-01", f"{y + 1}-06-30"


def add_months(d, n):
    m = d.month - 1 + n
    y = d.year + m // 12
    m = m % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def parse_date(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None


@app.template_filter("dmy")
def dmy(s):
    d = parse_date((s or "")[:10]) if not isinstance(s, date) else s
    return d.strftime("%d-%m-%Y") if d else ""


@app.template_filter("money")
def money(v):
    v = float(v or 0)
    return f"{v:,.0f}" if v == int(v) else f"{v:,.2f}"


# ------------------------------------------------------------------ amount to pay
def renewal_quote(expiry, extra_years=0):
    """What a subscriber must pay so the subscription ends exactly on a 30 June.

    * The price is FEE_PER_YEAR / 24 per issue (24 issues = 1 year = 250 Taka).
    * Cover is needed from the first day not yet covered: the day after the current expiry
      (if still running) or today (if already expired).
    * It is topped up to the 30 June that ends the financial year (July-June) containing that day,
      so from the next July everybody simply pays the round yearly fee.
    * extra_years adds that many more full years (24 issues each) after that 30 June.
    Returns dict(amount, issues, first, until)."""
    t = today()
    exp = parse_date((expiry or "")[:10])
    first = exp + timedelta(days=1) if exp and exp >= t else t
    fy = fy_of(first)
    fy_start, fy_end = date(fy, 7, 1), date(fy + 1, 6, 30)
    days = (fy_end - first).days + 1                  # days still to be covered in that year
    fy_days = (fy_end - fy_start).days + 1            # 365 or 366
    issues = math.ceil(round(days * ISSUES_PER_YEAR / fy_days, 6)) + ISSUES_PER_YEAR * extra_years
    amount = math.ceil(round(issues * FEE_PER_YEAR / ISSUES_PER_YEAR / ROUND_TO, 6)) * ROUND_TO
    return {"amount": amount, "issues": issues, "first": first,
            "until": date(fy + 1 + extra_years, 6, 30)}



def fy_end_of(d):
    return date(fy_of(d) + 1, 6, 30)


def issues_between(start, end):
    """Issues needed to cover start..end (both days included). Each financial year is worth exactly 24 issues."""
    total, d = 0.0, start
    while d <= end:
        y = fy_of(d)
        fs, fe = date(y, 7, 1), date(y + 1, 6, 30)
        seg_end = min(end, fe)
        total += ((seg_end - d).days + 1) * ISSUES_PER_YEAR / ((fe - fs).days + 1)
        d = seg_end + timedelta(days=1)
    return max(0, math.ceil(round(total, 6)))


def amount_for(issues):
    return math.ceil(round(issues * FEE_PER_YEAR / ISSUES_PER_YEAR / ROUND_TO, 6)) * ROUND_TO


def pay_options(expiry, restart=False):
    """The amounts a subscriber can pay, counted from the day after the current valid-until date.
    A  from the valid date up to today (only when already expired)
    B  up to the last day of the running financial year (30 June)
    C  only the yearly fee (24 issues)
    D  up to the last day of the NEXT financial year
    E  (payment form only) restart from today up to the running 30 June, for an expired subscriber."""
    t = today()
    exp = parse_date((expiry or "")[:10])
    start = exp + timedelta(days=1) if exp else t
    opts = []

    def add(key, label, frm, until, amount=None, issues=None):
        if issues is None:
            issues = issues_between(frm, until)
        if amount is None:
            amount = amount_for(issues)
        for o in opts:                                    # the same amount and date: one line is enough
            if o["amount"] == amount and o["until"] == until:
                o["same"].append(label)
                return
        opts.append({"key": key, "label": label, "from": frm, "until": until, "amount": amount,
                     "issues": issues, "same": []})

    cur_end = fy_end_of(t)
    if exp and exp < t:
        add("A", "From the valid date up to today", start, t)
    if start <= cur_end:
        add("B", "To the last date of the running financial year", start, cur_end)
    add("C", f"Pay only \u09f3{FEE_PER_YEAR} (1 year, {ISSUES_PER_YEAR} issues)", start,
        add_months(start, 12) - timedelta(days=1), FEE_PER_YEAR, ISSUES_PER_YEAR)
    nxt = date(cur_end.year + 1, 6, 30) if start <= cur_end else fy_end_of(start)
    add("D", "To the last date of the next financial year", start, nxt)
    if restart and exp and exp < t:
        q = renewal_quote(expiry, 0)
        add("E", "Restart from today to the running financial year end", q["first"], q["until"],
            q["amount"], q["issues"])
    return opts


# ------------------------------------------------------------------ users / permissions
def now_bd():
    return datetime.now(timezone(timedelta(hours=6))).replace(tzinfo=None)


def _seen_ago(ts):
    """Minutes since the 'YYYY-MM-DD HH:MM:SS' time stamp (None if missing)."""
    try:
        return (now_bd() - datetime.strptime(ts[:19], "%Y-%m-%d %H:%M:%S")).total_seconds() / 60
    except (TypeError, ValueError):
        return None


VIEWER_BLOCKED = {"subscriber_new", "subscriber_edit", "payment_new", "payment_edit", "payment_delete",
                  "import_page", "import_confirm", "import_template"}


@app.before_request
def load_user():
    g.user = None
    gdrive_backup.tick()          # starts the daily Google Drive backup in the background when it is due
    uid = session.get("uid")
    if not uid:
        return
    con = db.get_db()
    u = con.execute(
        """SELECT u.id, u.username, u.role, u.jamaat_id, u.session_token, u.last_seen, j.name AS jamaat
           FROM users u LEFT JOIN jamaats j ON j.id = u.jamaat_id WHERE u.id=?""", (uid,)).fetchone()
    if u is None:
        session.clear()
        return
    if SINGLE_DEVICE_LOGIN:
        idle = _seen_ago(u["last_seen"])
        if not u["session_token"] or session.get("tok") != u["session_token"]:
            session.clear()
            flash("You were signed out: this user logged in on another device (or was signed out by the office).",
                  "warning")
            return
        if idle is not None and idle > IDLE_MINUTES:
            session.clear()
            flash(f"Signed out after {IDLE_MINUTES} minutes without activity. Please log in again.", "warning")
            return
        if idle is None or idle >= 1:                       # remember activity (at most once a minute)
            con.execute("UPDATE users SET last_seen=? WHERE id=?",
                        (now_bd().strftime("%Y-%m-%d %H:%M:%S"), u["id"]))
            con.commit()
    g.user = u
    if u["role"] == "viewer":                 # read-only role: block every way of changing data
        ep = request.endpoint or ""
        if ep in VIEWER_BLOCKED or (request.method not in ("GET", "HEAD", "OPTIONS")
                                    and ep not in ("login", "logout", "account_password", "static", "feedback_page", "pending_decide")):
            abort(403)


def is_admin():
    """Sees all Jama'ats and all data: central Admin, Manager and the read-only Author (viewer)."""
    return bool(g.get("user") and g.user["role"] in ("admin", "manager", "viewer"))


def is_viewer():
    """Author: may only VIEW (all data, all reports); can never add, edit, delete or import."""
    return bool(g.get("user") and g.user["role"] == "viewer")


def is_superadmin():
    """Only the central Admin can create users and reset passwords."""
    return bool(g.get("user") and g.user["role"] == "admin")


def can_pay():
    if is_viewer():
        return False
    return is_admin() or (g.get("user") is not None and JAMAAT_USERS_CAN_ADD_PAYMENTS)


def login_required(f):
    @wraps(f)
    def w(*a, **k):
        if g.user is None:
            return redirect(url_for("login", next=request.path))
        return f(*a, **k)
    return w


def admin_required(f):
    @wraps(f)
    def w(*a, **k):
        if g.user is None:
            return redirect(url_for("login", next=request.path))
        if not is_admin() or is_viewer():
            abort(403)
        return f(*a, **k)
    return w


def superadmin_required(f):
    @wraps(f)
    def w(*a, **k):
        if g.user is None:
            return redirect(url_for("login", next=request.path))
        if not is_superadmin():
            abort(403)
        return f(*a, **k)
    return w


def scope(where, args, col="jamaat_id"):
    """Local Jama'at users only ever see their own Jama'at."""
    if not is_admin():
        where.append(f"{col}=?")
        args.append(g.user["jamaat_id"])


def load_sub(sid):
    s = db.get_db().execute("SELECT * FROM v_subscribers WHERE id=?", (sid,)).fetchone()
    if not s or (not is_admin() and s["jamaat_id"] != g.user["jamaat_id"]):
        abort(404)
    return s


# ------------------------------------------------------------------ sorting
SORTS = {
    "id": [("id", "dir")],
    "local": [("(local_id IS NULL OR local_id='')", "fix"), ("CAST(local_id AS INTEGER)", "dir"),
              ("local_id", "dir"), ("lower(name)", "fix")],
    "name": [("lower(name)", "dir"), ("id", "fix")],
    "jamaat": [("(jamaat IS NULL)", "fix"), ("lower(jamaat)", "dir"),
               ("lower(name)", "fix")],
    "expiry": [("(expiry IS NULL)", "fix"), ("expiry", "dir"), ("lower(name)", "fix")],
}
SORT_LABELS = [("id", "ID"), ("local", "Local ID"), ("name", "Name"),
               ("jamaat", "Jama'at"), ("expiry", "Expiry date")]


def get_sort(default="id"):
    g.default_sort = default
    key = request.args.get("sort", default)
    if key not in SORTS:
        key = default
    return key, ("desc" if request.args.get("dir") == "desc" else "asc")


def order_sql(key, d, lead=None):
    parts = [lead] if lead else []
    for expr, mode in SORTS[key]:
        parts.append(expr + (" DESC" if (mode == "dir" and d == "desc") else " ASC"))
    return " ORDER BY " + ", ".join(parts)


def sort_url(key):
    args = request.args.to_dict()
    cur = args.get("sort", g.get("default_sort"))
    d = args.get("dir", "asc")
    args["sort"] = key
    args["dir"] = "desc" if (cur == key and d == "asc") else "asc"
    args.pop("page", None)
    return url_for(request.endpoint, **args)


def sort_mark(key):
    cur = request.args.get("sort", g.get("default_sort"))
    if cur == key:
        return " ▲" if request.args.get("dir", "asc") == "asc" else " ▼"
    return ""


def page_url(n):
    args = request.args.to_dict()
    args["page"] = n
    return url_for(request.endpoint, **args)


def _new_feedback():
    try:
        if is_superadmin():
            return db.get_db().execute("SELECT COUNT(*) FROM feedback WHERE status='New'").fetchone()[0]
    except Exception:
        pass
    return 0


def _blank_count():
    try:
        if g.get("user") and not is_superadmin() and not is_viewer():
            return db.get_db().execute(f"SELECT COUNT(*) FROM subscribers WHERE {INCOMPLETE_SQL}").fetchone()[0]
    except Exception:
        pass
    return 0


@app.context_processor
def inject():
    return dict(fy_label=fy_label, FEE=FEE_PER_YEAR, today=today().isoformat(),
                current_fy=fy_of(today()), user=g.get("user"), is_admin=is_admin(), is_superadmin=is_superadmin(),
                can_pay=can_pay(), can_edit=not is_viewer(), sort_url=sort_url, sort_mark=sort_mark, page_url=page_url,
                sort_labels=SORT_LABELS, app_version=APP_VERSION, new_feedback=_new_feedback(), pending_count=_pending_count(), blank_count=_blank_count())


# ------------------------------------------------------------------ misc helpers
def xlsx_response(title, headers, rows, filename):
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = title[:30]
    ws.append(headers)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append(list(r))
    for col in ws.columns:
        ws.column_dimensions[col[0].column_letter].width = min(
            45, max(10, max(len(str(c.value or "")) for c in col) + 2))
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), headers={
        "Content-Disposition": f"attachment; filename={filename}.xlsx",
        "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"})


def selected_jamaat_name(jam):
    """Name printed in the 4th line of the report header when one Jama'at is chosen."""
    if jam == "none":
        return "(No Jama'at)"
    if jam and str(jam).isdigit():
        r = db.get_db().execute("SELECT name FROM jamaats WHERE id=?", (int(jam),)).fetchone()
        return r["name"] if r else ""
    return ""


def jamaat_stats(jam):
    """(expired, total) subscribers of the chosen Jama'at - for the 4th line of the printed header."""
    if jam == "none":
        cond, a = "jamaat_id IS NULL", ()
    elif jam and str(jam).isdigit():
        cond, a = "jamaat_id=?", (int(jam),)
    else:
        return None
    r = db.get_db().execute(f"SELECT COUNT(*) AS t, SUM(CASE WHEN status='Expired' THEN 1 ELSE 0 END) AS e "
                            f"FROM v_subscribers WHERE {cond}", a).fetchone()
    return {"exp": int(r["e"] or 0), "tot": int(r["t"] or 0)}


def jamaat_list():
    if not is_admin():
        return db.get_db().execute("SELECT id, name FROM jamaats WHERE id=?",
                                   (g.user["jamaat_id"],)).fetchall()
    return db.get_db().execute("SELECT id, name FROM jamaats ORDER BY name").fetchall()


def get_or_create_jamaat(name):
    name = (name or "").strip()
    if not name:
        return None
    con = db.get_db()
    r = con.execute("SELECT id FROM jamaats WHERE lower(name)=lower(?)", (name,)).fetchone()
    if r:
        return r["id"]
    return con.execute("INSERT INTO jamaats(name) VALUES (?)", (name,)).lastrowid


def jam_filter_value():
    """Jamaat filter chosen in the URL (always forced to own Jama'at for local users)."""
    if not is_admin():
        return str(g.user["jamaat_id"])
    return request.args.get("jamaat", "")


# ------------------------------------------------------------------ login / account
def _setup_open():
    """The very first start of the desktop program: no user exists yet, so the first Admin is created in the browser."""
    return bool(os.environ.get("ALLOW_SETUP")) and \
        db.get_db().execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] == 0


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if not _setup_open():
        abort(404)
    if request.method == "POST":
        username, pw = request.form.get("username", "").strip(), request.form.get("password", "")
        if not username or len(pw) < 6:
            flash("Enter a username and a password of at least 6 characters.", "danger")
        elif pw != request.form.get("password2", ""):
            flash("The two passwords do not match.", "danger")
        else:
            con = db.get_db()
            con.execute("INSERT INTO users(username,password_hash,role) VALUES (?,?,'admin')",
                        (username, generate_password_hash(pw)))
            con.commit()
            flash("Admin created. Please log in.", "success")
            return redirect(url_for("login"))
    return render_template("setup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET" and _setup_open():
        return redirect(url_for("setup"))
    if request.method == "POST":
        con = db.get_db()
        u = con.execute("SELECT * FROM users WHERE lower(username)=lower(?)",
                        (request.form["username"].strip(),)).fetchone()
        stamp = now_bd().strftime("%Y-%m-%d %H:%M:%S")
        guarded = bool(u) and u["role"] != "admin"          # the Super admin can never be locked out
        if guarded and u["locked_until"] and u["locked_until"] > stamp:
            flash(f"This account is locked because of {LOGIN_MAX_FAILS} wrong passwords. Try again after "
                  f"{u['locked_until'][11:16]} (Bangladesh time), or contact the Super admin "
                  f"({mailer.admin_address()}) to unlock it.", "danger")
            log_activity("Login blocked (account locked)", "", user={"id": u["id"], "username": u["username"], "role": u["role"]})
            return render_template("login.html")
        if u and check_password_hash(u["password_hash"], request.form["password"]):
            dev = request.cookies.get("device_id") or secrets.token_hex(16)   # this browser's permanent id
            if (SINGLE_DEVICE_LOGIN and u["session_token"] and u["device_id"] != dev
                    and (_seen_ago(u["last_seen"]) or 0) <= IDLE_MINUTES):
                flash("This user is already logged in on another device. Log out there first, wait "
                      f"{IDLE_MINUTES} minutes, or ask the central office to sign that device out.", "danger")
                return render_template("login.html")
            token = secrets.token_hex(16)
            con.execute("UPDATE users SET session_token=?, device_id=?, last_seen=?, fail_count=0, last_fail=NULL, "
                        "locked_until=NULL WHERE id=?", (token, dev, stamp, u["id"]))
            con.commit()
            session.clear()
            session["uid"], session["tok"] = u["id"], token
            log_activity("Login", "", user=u)
            nxt = request.args.get("next") or url_for("dashboard")
            resp = redirect(nxt if nxt.startswith("/") else url_for("dashboard"))
            resp.set_cookie("device_id", dev, max_age=365 * 86400, httponly=True, samesite="Lax",
                            secure=bool(os.environ.get("RENDER")))
            return resp
        locked_now = False
        if guarded:
            recent = u["last_fail"] and u["last_fail"] >= (now_bd() - timedelta(minutes=LOGIN_FAIL_WINDOW)).strftime("%Y-%m-%d %H:%M:%S")
            n = ((u["fail_count"] or 0) if recent else 0) + 1
            if n >= LOGIN_MAX_FAILS:
                until = (now_bd() + timedelta(minutes=LOGIN_LOCK_MINUTES)).strftime("%Y-%m-%d %H:%M:%S")
                con.execute("UPDATE users SET fail_count=0, last_fail=?, locked_until=? WHERE id=?", (stamp, until, u["id"]))
                locked_now = True
            else:
                con.execute("UPDATE users SET fail_count=?, last_fail=? WHERE id=?", (n, stamp, u["id"]))
            con.commit()
        if locked_now:
            flash(f"{LOGIN_MAX_FAILS} wrong passwords in a row. This account is locked for {LOGIN_LOCK_MINUTES} minutes "
                  f"(until {until[11:16]}), or contact the Super admin ({mailer.admin_address()}) to unlock it.", "danger")
        else:
            flash("Wrong username or password.", "danger")
        log_activity("Failed login" + (" - account locked" if locked_now else ""), "username tried: " + request.form.get("username", "").strip()[:60],
                     user={"id": u["id"], "username": u["username"], "role": u["role"]} if u else None)
    return render_template("login.html")


@app.route("/logout")
def logout():
    if g.get("user") is not None:
        con = db.get_db()
        con.execute("UPDATE users SET session_token=NULL WHERE id=?", (g.user["id"],))
        con.commit()
        log_activity("Logout")
    session.clear()
    return redirect(url_for("login"))


@app.route("/account/password", methods=["GET", "POST"])
@login_required
def account_password():
    if request.method == "POST":
        con = db.get_db()
        u = con.execute("SELECT * FROM users WHERE id=?", (g.user["id"],)).fetchone()
        new = request.form.get("new_password", "")
        if not check_password_hash(u["password_hash"], request.form.get("old_password", "")):
            flash("Current password is wrong.", "danger")
        elif len(new) < 6:
            flash("New password must be at least 6 characters.", "danger")
        elif new != request.form.get("new_password2"):
            flash("The two new passwords do not match.", "danger")
        else:
            con.execute("UPDATE users SET password_hash=? WHERE id=?",
                        (generate_password_hash(new), u["id"]))
            con.commit()
            flash("Password changed.", "success")
            return redirect(url_for("dashboard"))
    return render_template("account.html")


# ------------------------------------------------------------------ user management (admin)
@app.route("/users", methods=["GET", "POST"])
@superadmin_required
def users_page():
    con = db.get_db()
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        pw = request.form.get("password", "")
        role = request.form.get("role", "")
        jam = request.form.get("jamaat_id", "")
        err = None
        if not username:
            err = "Username is required."
        elif len(pw) < 6:
            err = "Password must be at least 6 characters."
        elif role not in ("admin", "manager", "viewer", "jamaat"):
            err = "Choose a role."
        elif role == "jamaat" and not (jam.isdigit() and con.execute(
                "SELECT 1 FROM jamaats WHERE id=?", (int(jam),)).fetchone()):
            err = "Choose the Jama'at for this local user."
        elif con.execute("SELECT 1 FROM users WHERE lower(username)=lower(?)", (username,)).fetchone():
            err = "That username already exists."
        if err:
            flash(err, "danger")
        else:
            con.execute("INSERT INTO users(username,password_hash,role,jamaat_id) VALUES (?,?,?,?)",
                        (username, generate_password_hash(pw), role, int(jam) if role == "jamaat" else None))
            con.commit()
            flash(f"User '{username}' created.", "success")
        return redirect(url_for("users_page"))
    users = con.execute(
        """SELECT u.id, u.username, u.role, u.session_token, u.last_seen, u.locked_until, j.name AS jamaat FROM users u
           LEFT JOIN jamaats j ON j.id=u.jamaat_id ORDER BY u.role, j.name, u.username""").fetchall()
    online = {u["id"] for u in users if u["session_token"] and (_seen_ago(u["last_seen"]) is not None)
              and _seen_ago(u["last_seen"]) <= IDLE_MINUTES}
    stamp = now_bd().strftime("%Y-%m-%d %H:%M:%S")
    locked = {u["id"]: u["locked_until"][11:16] for u in users if u["locked_until"] and u["locked_until"] > stamp}
    return render_template("users.html", users=users, online=online, idle=IDLE_MINUTES, locked=locked,
                           jamaats=con.execute("SELECT id,name FROM jamaats ORDER BY name").fetchall())


@app.route("/users/<int:uid>/password", methods=["POST"])
@superadmin_required
def user_password(uid):
    pw = request.form.get("new_password", "")
    if len(pw) < 6:
        flash("Password must be at least 6 characters.", "danger")
    else:
        con = db.get_db()
        con.execute("UPDATE users SET password_hash=?, fail_count=0, last_fail=NULL, locked_until=NULL WHERE id=?",
                    (generate_password_hash(pw), uid))
        con.commit()
        flash("Password reset.", "success")
    return redirect(url_for("users_page"))


@app.route("/users/<int:uid>/unlock", methods=["POST"])
@superadmin_required
def user_unlock(uid):
    con = db.get_db()
    con.execute("UPDATE users SET fail_count=0, last_fail=NULL, locked_until=NULL WHERE id=?", (uid,))
    con.commit()
    flash("The user can log in again.", "success")
    return redirect(url_for("users_page"))


@app.route("/users/<int:uid>/signout", methods=["POST"])
@superadmin_required
def user_signout(uid):
    con = db.get_db()
    con.execute("UPDATE users SET session_token=NULL, device_id=NULL WHERE id=?", (uid,))
    con.commit()
    flash("That user was signed out from the device they were using.", "success")
    return redirect(url_for("users_page"))


@app.route("/users/<int:uid>/delete", methods=["POST"])
@superadmin_required
def user_delete(uid):
    con = db.get_db()
    u = con.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not u:
        abort(404)
    if uid == g.user["id"]:
        flash("You cannot delete your own login.", "danger")
    elif u["role"] == "admin" and con.execute(
            "SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0] <= 1:
        flash("You cannot delete the last admin.", "danger")
    else:
        con.execute("DELETE FROM users WHERE id=?", (uid,))
        con.commit()
        flash(f"User '{u['username']}' deleted.", "warning")
    return redirect(url_for("users_page"))


# ------------------------------------------------------------------ dashboard
PERF_MIN_SUBS = 5     # a Jama'at needs at least this many active subscribers to be ranked


def jamaat_performance(con, top=10):
    """Payment performance of each Jama'at = share of its active (non-inactive) subscribers whose
    subscription is still valid.  Returns (best, worst, minimum_used); each item is a dict."""
    rows = con.execute("""SELECT COALESCE(jamaat,'(No Jama''at)') name,
                                 SUM(CASE WHEN status='Valid' THEN 1 ELSE 0 END) valid,
                                 COUNT(*) total
                          FROM v_subscribers WHERE status<>'Inactive' GROUP BY COALESCE(jamaat,'(No Jama''at)')""").fetchall()
    items = [{"name": r["name"], "valid": r["valid"] or 0, "total": r["total"],
              "pct": round(100.0 * (r["valid"] or 0) / r["total"], 1)} for r in rows if r["total"]]
    mn = PERF_MIN_SUBS
    ranked = [i for i in items if i["total"] >= mn]
    if len(ranked) < 2:                      # small database: rank everybody
        ranked, mn = items, 1
    best = sorted(ranked, key=lambda i: (-i["pct"], -i["total"], i["name"]))[:top]
    worst = sorted(ranked, key=lambda i: (i["pct"], -i["total"], i["name"]))[:top]
    return best, worst, mn


@app.route("/")
@login_required
def dashboard():
    con = db.get_db()
    w, a = [], []
    scope(w, a)
    ws = (" WHERE " + " AND ".join(w)) if w else ""
    counts = {r["status"]: r["n"] for r in con.execute(
        f"SELECT status, COUNT(*) n FROM v_subscribers{ws} GROUP BY status", a)}
    t = today()
    in30 = con.execute(
        f"SELECT COUNT(*) FROM v_subscribers WHERE status='Valid' AND expiry <= ?"
        + (" AND " + " AND ".join(w) if w else ""),
        [add_months(t, 1).isoformat()] + a).fetchone()[0]
    y = fy_of(t)
    fa, fb = fy_range(y)
    sc, sa = "", []
    if not is_admin():
        sc, sa = " AND s.jamaat_id=?", [g.user["jamaat_id"]]
    fy_total = con.execute(
        f"""SELECT COALESCE(SUM(p.amount),0) s, COUNT(*) n FROM payments p
            JOIN subscribers s ON s.id=p.subscriber_id WHERE p.paid_date BETWEEN ? AND ?{sc}""",
        [fa, fb] + sa).fetchone()
    recent = con.execute(
        f"""SELECT p.*, s.name, s.local_id, j.name AS jamaat FROM payments p
            JOIN subscribers s ON s.id=p.subscriber_id LEFT JOIN jamaats j ON j.id=s.jamaat_id
            WHERE 1=1{sc} ORDER BY p.paid_date DESC, p.id DESC LIMIT 10""", sa).fetchall()
    best, worst, perf_min = jamaat_performance(con) if is_admin() else ([], [], 0)
    return render_template("dashboard.html", counts=counts, total_all=sum(counts.values()), in30=in30, fy=y, fy_total=fy_total,
                           recent=recent, best=best, worst=worst, perf_min=perf_min)


# ------------------------------------------------------------------ subscribers
@app.route("/subscribers")
@login_required
def subscribers():
    q = request.args.get("q", "").strip()
    sid = request.args.get("sid", "").strip()
    if sid.isdigit():                                  # an exact ID opens that subscriber's page directly
        hit = db.get_db().execute("SELECT id, jamaat_id FROM subscribers WHERE id=?", (int(sid),)).fetchone()
        if hit and (is_admin() or hit["jamaat_id"] == g.user["jamaat_id"]):
            return redirect(url_for("subscriber_view", sid=hit["id"]))
    jam = jam_filter_value()
    status = request.args.get("status", "")
    em = request.args.get("em", "")
    sort, d = get_sort("id")
    try:
        page = max(1, int(request.args.get("page", 1)))
    except ValueError:
        page = 1
    where, args = [], []
    scope(where, args)
    if sid:                                              # exact subscriber ID only
        if sid.isdigit():
            where.append("id=?")
            args.append(int(sid))
        else:
            where.append("1=0")
    if q:
        where.append("(name LIKE ? OR father_name LIKE ? OR mobile LIKE ? OR address LIKE ? "
                     "OR local_id LIKE ? OR CAST(id AS TEXT)=? OR mobile2 LIKE ? OR mobile3 LIKE ?)")
        like = f"%{q}%"
        args += [like, like, like, like, like, q, like, like]
    if jam == "none":
        where.append("jamaat_id IS NULL")
    elif jam and is_admin():
        where.append("jamaat_id=?")
        args.append(jam)
    if status:
        where.append("status=?")
        args.append(status)
    if em == "yes":
        where.append("email IS NOT NULL AND email<>''")
    elif em == "no":
        where.append("(email IS NULL OR email='')")
    w = " WHERE " + " AND ".join(where) if where else ""
    con = db.get_db()
    total = con.execute(f"SELECT COUNT(*) FROM v_subscribers{w}", args).fetchone()[0]
    per = request.args.get("per", "")
    per = int(per) if per in ROWS_CHOICES else int(session.get("per_page", PER_PAGE))
    if str(per) not in ROWS_CHOICES:
        per = 50
    session["per_page"] = per
    pages = max(1, -(-total // per))
    page = min(page, pages)
    rows = con.execute(f"SELECT * FROM v_subscribers{w}{order_sql(sort, d)} LIMIT ? OFFSET ?",
                       args + [per, (page - 1) * per]).fetchall()
    return render_template("subscribers.html", rows=rows, total=total, page=page, pages=pages, em=em, per=per, rows_choices=ROWS_CHOICES,
                           q=q, sid=sid, jam=jam, status=status, sort=sort, dir=d, jamaats=jamaat_list())


def _sub_form_data(existing=None):
    f = request.form
    d = dict(
        name=tidy_name(f.get("name", "")), local_id=f.get("local_id", "").strip() or None,
        father_name=tidy_name(f.get("father_name", "")) or None,
        address=f.get("address", "").strip() or None, mobile=f.get("mobile", "").strip() or None,
        mobile2=f.get("mobile2", "").strip() or None, mobile3=f.get("mobile3", "").strip() or None,
        email=f.get("email", "").strip() or None, by_hand=1 if f.get("by_hand") else 0,
        active=1 if f.get("active") else 0, notes=f.get("notes", "").strip() or None)
    if is_admin():
        d["jamaat"] = f.get("jamaat_name", "").strip()
        known = db.get_db().execute("SELECT id FROM jamaats WHERE lower(name)=lower(?)", (d["jamaat"],)).fetchone() \
            if d["jamaat"] else None
        if known:
            d["jamaat_id"] = known["id"]
        elif d["jamaat"]:                                   # typing a new name is never allowed here
            d["jamaat_id"] = None
            d["jam_error"] = (f"The Jama'at \"{d['jamaat']}\" is not in the list. Please pick an existing Jama'at "
                              f"(the Admin adds new Jama'at names in the menu: Jama'at names).")
        else:
            d["jamaat_id"] = None
    else:                                   # local users can never move a member to another Jama'at
        d["jamaat_id"] = g.user["jamaat_id"]
        d["jamaat"] = g.user["jamaat"]
    return d


MOBILE_HELP = ("a Bangladesh number must be exactly 11 digits (for example 01712345678). "
               "For a number abroad start with + and the country code (for example +447911123456).")


def check_mobile(raw):
    """(clean number, error). Bangladesh numbers: exactly 11 digits. Abroad (+ and a foreign country code
    or 00 prefix): any length from 6 to 15 digits."""
    raw = (raw or "").strip()
    if not raw:
        return None, None
    compact = re.sub(r"[\s\-().]", "", raw)
    bad = (raw, f"Mobile \"{raw}\": {MOBILE_HELP}")
    if not re.fullmatch(r"\+?\d+", compact):
        return bad
    digits = compact.lstrip("+")
    if compact.startswith("+") or digits.startswith("00"):
        d = digits[2:] if digits.startswith("00") and not compact.startswith("+") else digits
        if d.startswith("880"):                       # +880 1712 345678 = a Bangladesh number
            local = d[3:] if d[3:].startswith("0") else "0" + d[3:]
            return (local, None) if len(local) == 11 else bad
        return ("+" + d, None) if 6 <= len(d) <= 15 else bad
    return (digits, None) if len(digits) == 11 else bad


def clean_mobiles(d, old=None):
    """Validate the three mobile boxes (only the ones that changed, when editing). Returns an error text or None."""
    for k in ("mobile", "mobile2", "mobile3"):
        if old is not None and (d[k] or "") == (old[k] or ""):
            continue
        val, err = check_mobile(d[k])
        if err:
            return err
        d[k] = val
    return None


def tidy_name(v):
    """'tare  ahmad.sabuj' -> 'Tare Ahmad. Sabuj': every word starts with a capital, the rest is small,
    and a space follows every full stop."""
    v = re.sub(r"\.(?=[^\s.])", ". ", v or "")
    v = " ".join(v.split())
    def word(w):
        return re.sub(r"[^\W\d_]+", lambda m: m.group(0)[:1].upper() + m.group(0)[1:].lower(), w)
    return " ".join(word(w) for w in v.split(" "))


def _mob_key(m):
    d = re.sub(r"\D", "", m or "")
    return d[-10:] if len(d) >= 10 else d          # +8801712345678 and 01712345678 are the same number


def duplicate_member(name, mobile, exclude=None, others=()):
    """Another subscriber with the same name AND a shared mobile number (any of the 3 numbers on either side,
    in any Jama'at), or None."""
    keys = {k for k in (_mob_key(m) for m in (mobile, *others)) if len(k) >= 6}
    name = " ".join((name or "").split())
    if not name or not keys:
        return None
    for c in db.get_db().execute(
            """SELECT s.id, s.name, s.mobile, s.mobile2, s.mobile3, j.name AS jamaat FROM subscribers s
               LEFT JOIN jamaats j ON j.id=s.jamaat_id WHERE lower(s.name)=lower(?) AND s.id IS NOT ?""",
            (name, exclude)).fetchall():
        if keys & {_mob_key(c[k]) for k in ("mobile", "mobile2", "mobile3")}:
            return c
    return None


def dup_message(dup):
    if is_admin():
        return (f"Duplicate blocked: {dup['name']} with mobile {dup['mobile']} is already in the system "
                f"as #{dup['id']} ({dup['jamaat'] or 'no Jama\'at'}). Open that subscriber instead of adding again.")
    return (f"Duplicate blocked: a subscriber with the same name and mobile number is already in the system "
            f"(in another Jama'at or yours). Please contact the office.")


def local_id_conflict(jamaat_id, local_id, exclude=None):
    if not local_id or jamaat_id is None:
        return None
    return db.get_db().execute(
        "SELECT id, name FROM subscribers WHERE jamaat_id=? AND lower(local_id)=lower(?) AND id IS NOT ?",
        (jamaat_id, local_id, exclude)).fetchone()


INCOMPLETE_SQL = ("(name IS NULL OR TRIM(name)='' OR LOWER(TRIM(name)) IN ('(no name)','no name') "
                  "OR jamaat_id IS NULL)")


def blank_name_ids(con=None):
    """Records that must be completed before anybody (except the Super admin) can add a new subscriber:
    no name, or no Jama'at.  Returns [(id, has_name, has_jamaat)]."""
    con = con or db.get_db()
    return [(r["id"], (r["name"] or "").strip().lower() not in ("", "(no name)", "no name"), r["jamaat_id"] is not None)
            for r in con.execute(f"SELECT id, name, jamaat_id FROM subscribers WHERE {INCOMPLETE_SQL} ORDER BY id").fetchall()]


@app.route("/subscribers/new", methods=["GET", "POST"])
@login_required
def subscriber_new():
    if not is_superadmin():                    # no new subscribers while blank-name records are waiting to be completed
        blanks = blank_name_ids()
        if blanks:
            return render_template("new_blocked.html", ids=blanks[:300], n=len(blanks))
    if request.method == "POST":
        d = _sub_form_data()
        err = d.pop("jam_error", None)
        if err:
            pass
        elif not d["name"]:
            err = "Name is required."
        else:
            mob_err = clean_mobiles(dict(d)) if d["mobile"] else None
            dup = duplicate_member(d["name"], d["mobile"], others=(d["mobile2"], d["mobile3"]))
            c = local_id_conflict(d["jamaat_id"], d["local_id"])
            if dup:
                err = dup_message(dup)
            elif is_admin() and not d["jamaat_id"]:
                err = "Please choose the Jama'at from the list."
            elif not d["mobile"]:
                err = "Mobile number is required."
            elif mob_err or clean_mobiles(d):
                err = mob_err or clean_mobiles(d)
            elif not d["address"]:
                err = "Address is required."
            elif c:
                err = f"Local ID {d['local_id']} is already used in this Jama'at by #{c['id']} {c['name']}."
        if err:
            flash(err, "danger")
            return render_template("subscriber_form.html", s=d, jamaats=jamaat_list(), new=True)
        con = db.get_db()
        cur = con.execute(
            """INSERT INTO subscribers(local_id,name,father_name,jamaat_id,address,mobile,mobile2,mobile3,email,by_hand,active,notes)
               VALUES (:local_id,:name,:father_name,:jamaat_id,:address,:mobile,:mobile2,:mobile3,:email,:by_hand,:active,:notes)""", d)
        con.commit()
        if can_pay():
            flash(f"Subscriber added with ID {cur.lastrowid}. Now record the first payment.", "success")
            return redirect(url_for("payment_new", sid=cur.lastrowid))
        flash(f"Subscriber added with ID {cur.lastrowid}.", "success")
        return redirect(url_for("subscriber_view", sid=cur.lastrowid))
    return render_template("subscriber_form.html", jamaats=jamaat_list(), new=True,
                           s={"active": 1, "by_hand": 0, "jamaat": None if is_admin() else g.user["jamaat"]})


@app.route("/subscribers/<int:sid>/edit", methods=["GET", "POST"])
@login_required
def subscriber_edit(sid):
    s = load_sub(sid)
    con = db.get_db()
    if request.method == "POST":
        d = _sub_form_data()
        if not is_admin():
            d["jamaat_id"] = s["jamaat_id"]
        err = d.pop("jam_error", None)
        if err:
            pass
        elif not d["name"]:
            err = "Name is required."
        elif is_admin() and not d["jamaat_id"]:
            err = "Please choose the Jama'at from the list."
        else:
            c = local_id_conflict(d["jamaat_id"], d["local_id"], exclude=sid)
            mob_err = clean_mobiles(d, old=s)
            dup = duplicate_member(d["name"], d["mobile"], exclude=sid, others=(d["mobile2"], d["mobile3"]))
            if mob_err:
                err = mob_err
            elif dup:
                err = dup_message(dup)
            elif c:
                err = f"Local ID {d['local_id']} is already used in this Jama'at by #{c['id']} {c['name']}."
        if err:
            flash(err, "danger")
            d["id"] = sid
            return render_template("subscriber_form.html", s=d, jamaats=jamaat_list(), new=False)
        d["id"] = sid
        con.execute("""UPDATE subscribers SET local_id=:local_id, name=:name, father_name=:father_name,
                       jamaat_id=:jamaat_id, address=:address, mobile=:mobile, mobile2=:mobile2, mobile3=:mobile3, email=:email,
                       by_hand=:by_hand, active=:active, notes=:notes WHERE id=:id""", d)
        con.commit()
        flash("Subscriber updated.", "success")
        return redirect(url_for("subscriber_view", sid=sid))
    return render_template("subscriber_form.html", s=s, jamaats=jamaat_list(), new=False)


def _nav_ids(sid):
    """First / previous / next / last subscriber ID (ordered by ID, inside the user's scope) + position."""
    w, a = [], []
    scope(w, a)
    ws = (" WHERE " + " AND ".join(w)) if w else ""
    wa = (" AND " + " AND ".join(w)) if w else ""
    con = db.get_db()
    r = con.execute(f"SELECT MIN(id) AS lo, MAX(id) AS hi, COUNT(*) AS n FROM subscribers{ws}", a).fetchone()
    first, last, n = r["lo"], r["hi"], r["n"]
    prev = con.execute(f"SELECT MAX(id) FROM subscribers WHERE id<?{wa}", [sid] + a).fetchone()[0]
    nxt = con.execute(f"SELECT MIN(id) FROM subscribers WHERE id>?{wa}", [sid] + a).fetchone()[0]
    pos = con.execute(f"SELECT COUNT(*) FROM subscribers WHERE id<=?{wa}", [sid] + a).fetchone()[0]
    return {"first": first, "last": last, "prev": prev, "next": nxt, "pos": pos, "n": n}


@app.route("/privacy")
def privacy():
    """Public page (no login): the privacy policy link that Google asks for on the OAuth consent screen."""
    return """<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Privacy policy - The Ahmadi accounts</title>
<style>body{font:16px/1.6 system-ui,Segoe UI,Arial;max-width:760px;margin:40px auto;padding:0 18px;color:#1b2a22}h1{color:#1f6b45}</style></head><body>
<h1>Privacy policy</h1>
<p>This website is the private subscriber-accounts system of the fortnightly magazine <b>The Ahmadi</b>
(Ahmadiyya Muslim Jama'at, Bangladesh). It is used only by the magazine office and authorised Jama'at officers.</p>
<h3>What data we keep</h3>
<p>Subscriber names, addresses, phone numbers, e-mail addresses and subscription payments, used only to deliver the magazine
and to manage subscriptions.</p>
<h3>Google permissions</h3>
<p>The system asks one Google account (the office account) for two permissions: to send e-mail (Gmail "send" only; it cannot read
mail) and to save backup files in a folder it creates in that account's Google Drive. Nothing else in the account is read, and no
Google data is shared with anyone or used for advertising.</p>
<h3>Contact</h3>
<p>theahmadi1922@gmail.com</p></body></html>"""


def _missing_ids(con):
    """IDs between 1 and the biggest subscriber ID that no subscriber record uses."""
    have = [r[0] for r in con.execute("SELECT id FROM subscribers ORDER BY id").fetchall()]
    if not have:
        return []
    seen = set(have)
    return [i for i in range(1, have[-1] + 1) if i not in seen]


@app.route("/subscribers/id-gaps", methods=["GET", "POST"])
@superadmin_required
def id_gaps():
    """Super admin: list the unused IDs and fill each with a blank, inactive record, so that
    the number of records equals the last ID (serial no = ID)."""
    con = db.get_db()
    missing = _missing_ids(con)
    if request.method == "POST":
        if not missing:
            flash("There are no gaps.", "warning")
            return redirect(url_for("id_gaps"))
        for i in missing:
            con.execute("INSERT INTO subscribers(id, name, by_hand, active, notes) VALUES (?, '', 0, 0, ?)",
                        (i, "Blank record created to fill the ID gap"))
        con.commit()
        db.sync_sequences(con)
        con.commit()
        g.log_label = f"Filled {len(missing)} ID gap(s): " + ", ".join(map(str, missing[:30]))
        flash(f"{len(missing)} blank records created: " + ", ".join(map(str, missing)), "success")
        return redirect(url_for("id_gaps"))
    total = con.execute("SELECT COUNT(*) FROM subscribers").fetchone()[0]
    last = con.execute("SELECT MAX(id) FROM subscribers").fetchone()[0] or 0
    return render_template("id_gaps.html", missing=missing, total=total, last=last)


@app.route("/subscriber")
@login_required
def subscriber_first():
    """Menu item 'Individual subscriber': opens the first record."""
    w, a = [], []
    scope(w, a)
    r = db.get_db().execute("SELECT MIN(id) FROM subscribers" + ((" WHERE " + " AND ".join(w)) if w else ""), a).fetchone()[0]
    if not r:
        flash("There are no subscribers yet.", "warning")
        return redirect(url_for("subscribers"))
    return redirect(url_for("subscriber_view", sid=r))


@app.route("/subscriber/go")
@login_required
def subscriber_go():
    """Go to a subscriber by ID only (stays on the current page when the ID does not exist)."""
    raw = request.args.get("id", "").strip()
    if raw.isdigit():
        hit = db.get_db().execute("SELECT id, jamaat_id FROM subscribers WHERE id=?", (int(raw),)).fetchone()
        if hit and (is_admin() or hit["jamaat_id"] == g.user["jamaat_id"]):
            return redirect(url_for("subscriber_view", sid=hit["id"]))
    flash(f"No subscriber with ID '{raw}'.", "danger")
    ref = request.referrer
    return redirect(ref if ref and "/subscribers/" in ref else url_for("subscriber_first"))


@app.route("/subscribers/<int:sid>")
@login_required
def subscriber_view(sid):
    s = load_sub(sid)
    con = db.get_db()
    allp = con.execute("SELECT * FROM payments WHERE subscriber_id=? ORDER BY paid_date DESC, id DESC",
                       (sid,)).fetchall()
    show_all = bool(request.args.get("all"))
    pays = [dict(p, fy=fy_of(p["paid_date"])) for p in (allp if show_all else allp[:5])]
    pending_ids = {r[0] for r in con.execute(
        "SELECT payment_id FROM change_requests WHERE subscriber_id=? AND status='Pending'", (sid,)).fetchall()}
    last_mail = con.execute("SELECT MAX(ts) FROM email_log WHERE subscriber_id=? AND ok=1", (sid,)).fetchone()[0]
    exp = parse_date((s["expiry"] or "")[:10])
    overdue = (today() - exp).days if exp and exp < today() else 0
    nav = _nav_ids(sid)
    return render_template("subscriber_view.html", s=s, nav=nav, wa=wa_links(con, sid), pays=pays, n_pays=len(allp), show_all=show_all,
                           pending_ids=pending_ids, last_mail=last_mail,
                           due=pay_options(s["expiry"]), overdue=overdue)


# ------------------------------------------------------------------ payments
def _current_expiry(sid, exclude_payment=None):
    r = db.get_db().execute(
        "SELECT MAX(expiry_date) FROM payments WHERE subscriber_id=? AND id IS NOT ?",
        (sid, exclude_payment)).fetchone()
    return r[0]


def _receipt_exists(receipt, pid=None):
    return db.get_db().execute(
        "SELECT id, subscriber_id FROM payments WHERE lower(trim(receipt_no))=lower(?) AND id IS NOT ?",
        ((receipt or "").strip(), pid)).fetchone()


def _read_payment(sid, pid=None, allow_dup=False):
    """Read and check the payment form. Returns the values tuple, or None (an error was flashed).
    Receipt no and Book no are required; a Receipt no already used by ANY other payment is refused
    unless allow_dup (the Super admin decides that).  g.is_dup tells that an allowed duplicate was found."""
    f = request.form
    g.is_dup = False
    paid = parse_date(f.get("paid_date"))
    exp = parse_date(f.get("expiry_date"))
    try:
        amount = float(f.get("amount", "").replace(",", ""))
    except ValueError:
        amount = None
    if not paid or not exp or not amount or amount <= 0:
        flash("Payment date, a positive amount and an expiry date are required.", "danger")
        return None
    vals = (f.get("receipt_no", "").strip() or None, f.get("book_no", "").strip() or None,
            paid.isoformat(), amount, exp.isoformat(), f.get("note", "").strip() or None)
    con = db.get_db()
    old = con.execute("SELECT receipt_no, book_no FROM payments WHERE id=?", (pid,)).fetchone() if pid else None
    for val, key in ((vals[0], "receipt_no"), (vals[1], "book_no")):
        if not val and not (old and not (old[key] or "")):          # an old record that never had one may stay empty
            flash("Receipt no and Book no are both required.", "danger")
            return None
    if vals[0] and not (old and (old["receipt_no"] or "").strip().lower() == vals[0].lower()):
        d = _receipt_exists(vals[0], pid)
        if d:
            if not allow_dup:
                g.dup_receipt = True
                flash(f"Receipt no {vals[0]} is already used by another payment (subscriber #{d['subscriber_id']}). "
                      "A duplicate receipt no must be approved by the Super admin.", "danger")
                return None
            g.is_dup = True
    return vals


def _write_payment(sid, pid, vals):
    con = db.get_db()
    if pid:
        con.execute("""UPDATE payments SET receipt_no=?, book_no=?, paid_date=?, amount=?,
                       expiry_date=?, note=? WHERE id=?""", vals + (pid,))
    else:
        con.execute("""INSERT INTO payments(receipt_no,book_no,paid_date,amount,expiry_date,note,subscriber_id)
                       VALUES (?,?,?,?,?,?,?)""", vals + (sid,))
    con.commit()


PAY_KEYS = ("receipt_no", "book_no", "paid_date", "amount", "expiry_date", "note")


def _save_payment(sid, pid=None, allow_dup=False):
    vals = _read_payment(sid, pid, allow_dup)
    if vals is None:
        return False
    _write_payment(sid, pid, vals)
    return True


@app.route("/subscribers/<int:sid>/payments/new", methods=["GET", "POST"])
@login_required
def payment_new(sid):
    if not can_pay():
        abort(403)
    s = load_sub(sid)
    if request.method == "POST":
        act = request.form.get("dup_action", "")
        vals = _read_payment(sid, None, allow_dup=act in ("allow", "request"))
        if vals is not None:
            if g.is_dup and not is_superadmin():          # others ask the Super admin
                db.get_db().execute(
                    """INSERT INTO change_requests(created_at,user_id,username,kind,payment_id,subscriber_id,new_json)
                       VALUES (?,?,?,?,?,?,?)""",
                    (now_bd().strftime("%Y-%m-%d %H:%M:%S"), g.user["id"], g.user["username"], "new_dup", None, sid,
                     json.dumps(dict(zip(PAY_KEYS, vals)), default=str)))
                db.get_db().commit()
                g.log_label = "Requested payment with duplicate receipt no"
                flash("Sent to the Super admin for approval (duplicate receipt no). The payment is added when it is "
                      "approved. See the menu: Pending approvals.", "success")
                return redirect(url_for("subscriber_view", sid=sid))
            _write_payment(sid, None, vals)
            flash(f"Payment recorded for #{sid} {s['name']}.", "success")
            return redirect(url_for("subscribers"))
    cur = _current_expiry(sid)
    first = cur is None                       # no payment yet: the first payment counts from the payment date
    if first:
        quotes = [{"key": f"Y{n}", "label": f"{n} year" + ("s" if n > 1 else ""), "amount": FEE_PER_YEAR * n,
                   "issues": ISSUES_PER_YEAR * n, "from_dmy": "", "until": "", "until_dmy": ""} for n in (1, 2, 3)]
        default = {"paid_date": today().isoformat(), "amount": FEE_PER_YEAR,
                   "expiry_date": expiry_from_amount(today(), FEE_PER_YEAR).isoformat()}
    else:
        quotes = [{"key": o["key"], "label": o["label"], "amount": o["amount"], "issues": o["issues"],
                   "from_dmy": o["from"].strftime("%d-%m-%Y"), "until": o["until"].isoformat(),
                   "until_dmy": o["until"].strftime("%d-%m-%Y")} for o in pay_options(cur, restart=True)]
        dq = renewal_quote(cur, 0)            # default: pay up to the 30 June of the running financial year
        default = {"paid_date": today().isoformat(), "amount": dq["amount"], "expiry_date": dq["until"].isoformat()}
    return render_template("payment_form.html", s=s, p=request.form or default, first=first,
                           current_expiry=cur, edit=False, quotes=quotes, dup=g.get("dup_receipt"))


@app.route("/payments/quote")
@login_required
def payment_quote():
    """Valid-until date for a FIRST payment: counted from the payment date (used by the payment form)."""
    if not can_pay():
        abort(403)
    paid = parse_date(request.args.get("paid", ""))
    try:
        amt = float(request.args.get("amount", "").replace(",", ""))
    except ValueError:
        amt = 0
    end = expiry_from_amount(paid, amt) if paid and amt > 0 else None
    return jsonify(until=end.isoformat() if end else "",
                   issues=int(amt * ISSUES_PER_YEAR / FEE_PER_YEAR + 1e-6) if amt > 0 else 0)


def _pending_for(pid):
    return db.get_db().execute("SELECT id FROM change_requests WHERE payment_id=? AND status='Pending'",
                               (pid,)).fetchone()


def _new_request(kind, p, new=None):
    con = db.get_db()
    old = {k: p[k] for k in ("receipt_no", "book_no", "paid_date", "amount", "expiry_date", "note")}
    con.execute("""INSERT INTO change_requests(created_at,user_id,username,kind,payment_id,subscriber_id,old_json,new_json)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (now_bd().strftime("%Y-%m-%d %H:%M:%S"), g.user["id"], g.user["username"], kind, p["id"],
                 p["subscriber_id"], json.dumps(old, default=str), json.dumps(new, default=str) if new else None))
    con.commit()


@app.route("/payments/<int:pid>/edit", methods=["GET", "POST"])
@admin_required
def payment_edit(pid):
    con = db.get_db()
    p = con.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
    if not p:
        abort(404)
    sid = p["subscriber_id"]
    manager = g.user["role"] == "manager"
    if manager and _pending_for(pid):
        flash("A request for this payment is already waiting for approval.", "danger")
        return redirect(url_for("subscriber_view", sid=sid))
    if request.method == "POST":
        if manager:                                   # a Manager only asks; Admin / Author approve
            vals = _read_payment(sid, pid)
            if vals is not None:
                _new_request("edit", p, dict(zip(PAY_KEYS, vals)))
                flash("Your edit request was sent for approval (Admin or Author). See the menu: Pending approvals.", "success")
                return redirect(url_for("subscriber_view", sid=sid))
        elif _save_payment(sid, pid, allow_dup=request.form.get("dup_action") == "allow"):
            flash("Payment updated.", "success")
            return redirect(url_for("subscribers"))
    s = con.execute("SELECT * FROM v_subscribers WHERE id=?", (sid,)).fetchone()
    return render_template("payment_form.html", s=s, p=request.form or p, quotes=[], first=False,
                           current_expiry=_current_expiry(sid, pid), edit=True, pid=pid, request_mode=manager,
                           dup=g.get("dup_receipt"))


@app.route("/payments/<int:pid>/delete", methods=["POST"])
@admin_required
def payment_delete(pid):
    con = db.get_db()
    p = con.execute("SELECT * FROM payments WHERE id=?", (pid,)).fetchone()
    if not p:
        abort(404)
    if g.user["role"] == "manager":
        if _pending_for(pid):
            flash("A request for this payment is already waiting for approval.", "danger")
        else:
            _new_request("delete", p)
            flash("Your delete request was sent for approval (Admin or Author).", "success")
        return redirect(url_for("subscriber_view", sid=p["subscriber_id"]))
    con.execute("DELETE FROM payments WHERE id=?", (pid,))
    con.commit()
    flash("Payment deleted.", "warning")
    return redirect(url_for("subscriber_view", sid=p["subscriber_id"]))


def _pending_count():
    try:
        if g.get("user") is not None and g.user["role"] in ("admin", "viewer"):
            return db.get_db().execute("SELECT COUNT(*) FROM change_requests WHERE status='Pending'"
                                       + ("" if g.user["role"] == "admin" else " AND kind<>'new_dup'")).fetchone()[0]
    except Exception:
        pass
    return 0


@app.route("/pending")
@login_required
def pending_page():
    """Admin and Author decide; a Manager sees only his own requests and their result."""
    con = db.get_db()
    own = g.user["role"] not in ("admin", "viewer")
    rows = con.execute(f"""SELECT r.*, s.name AS sub_name, s.jamaat AS sub_jamaat FROM change_requests r
                           LEFT JOIN v_subscribers s ON s.id=r.subscriber_id
                           {'WHERE r.user_id=?' if own else ''} ORDER BY (r.status='Pending') DESC, r.id DESC LIMIT 200""",
                       (g.user["id"],) if own else ()).fetchall()
    items = [dict(r, old=json.loads(r["old_json"] or "{}"), new=json.loads(r["new_json"] or "{}")) for r in rows]
    return render_template("pending.html", items=items, can_decide=g.user["role"] in ("admin", "viewer"))


@app.route("/pending/<int:rid>/decide", methods=["POST"])
@login_required
def pending_decide(rid):
    if g.user["role"] not in ("admin", "viewer"):
        abort(403)
    con = db.get_db()
    r = con.execute("SELECT * FROM change_requests WHERE id=?", (rid,)).fetchone()
    if not r:
        abort(404)
    if r["status"] != "Pending":
        flash("This request was already decided.", "warning")
        return redirect(url_for("pending_page"))
    if r["kind"] == "new_dup" and not is_superadmin():
        abort(403)                                    # duplicate receipt numbers: Super admin only
    approve = request.form.get("action") == "approve"
    note = request.form.get("note", "").strip()[:300] or None
    status = "Approved" if approve else "Rejected"
    if approve and r["kind"] == "new_dup":
        n = json.loads(r["new_json"])
        if not con.execute("SELECT 1 FROM subscribers WHERE id=?", (r["subscriber_id"],)).fetchone():
            status, note = "Rejected", "The subscriber no longer exists."
        else:
            con.execute("""INSERT INTO payments(receipt_no,book_no,paid_date,amount,expiry_date,note,subscriber_id)
                           VALUES (?,?,?,?,?,?,?)""", (n.get("receipt_no"), n.get("book_no"), n["paid_date"], n["amount"],
                                                       n["expiry_date"], n.get("note"), r["subscriber_id"]))
    elif approve:
        p = con.execute("SELECT id FROM payments WHERE id=?", (r["payment_id"],)).fetchone()
        if not p:
            status, note = "Rejected", "The payment no longer exists."
        elif r["kind"] == "delete":
            con.execute("DELETE FROM payments WHERE id=?", (r["payment_id"],))
        else:
            n = json.loads(r["new_json"])
            con.execute("""UPDATE payments SET receipt_no=?, book_no=?, paid_date=?, amount=?, expiry_date=?, note=?
                           WHERE id=?""", (n.get("receipt_no"), n.get("book_no"), n["paid_date"], n["amount"],
                                           n["expiry_date"], n.get("note"), r["payment_id"]))
    con.execute("UPDATE change_requests SET status=?, decided_by=?, decided_at=?, note=? WHERE id=?",
                (status, g.user["username"], now_bd().strftime("%Y-%m-%d %H:%M:%S"), note, rid))
    con.commit()
    flash(f"Request #{rid}: {status.lower()}.", "success" if status == "Approved" else "warning")
    return redirect(url_for("pending_page"))



# ------------------------------------------------------------------ reports
@app.route("/reports/jamaat")
@login_required
def report_jamaat():
    """Jamaat-wise subscriber list with expiry dates."""
    jam = jam_filter_value()
    status = request.args.get("status", "")
    sort, d = get_sort("name")
    where, args = [], []
    scope(where, args)
    if jam == "none":
        where.append("jamaat_id IS NULL")
    elif jam and is_admin():
        where.append("jamaat_id=?")
        args.append(jam)
    if status == "current":
        where.append("status='Valid'")
    elif status:
        where.append("status=?")
        args.append(status)
    w = " WHERE " + " AND ".join(where) if where else ""
    lead = "(jamaat IS NULL) ASC, lower(jamaat) " + ("DESC" if (sort == "jamaat" and d == "desc") else "ASC")
    rows = db.get_db().execute(f"SELECT * FROM v_subscribers{w}{order_sql(sort, d, lead)}", args).fetchall()
    if request.args.get("format") == "xlsx":
        return xlsx_response("Jamaat-wise", ["Jamaat", "ID", "Local ID", "Name", "Father's name", "Mobile",
                             "Address", "Delivery", "Status", "Expiry date", "Total paid"],
                             [(r["jamaat"] or "(none)", r["id"], r["local_id"], r["name"], r["father_name"],
                               r["mobile"], r["address"], "By hand" if r["by_hand"] else "Post", r["status"],
                               dmy(r["expiry"]), r["total_paid"]) for r in rows], "jamaat_wise_subscribers")
    groups = {}
    for r in rows:
        groups.setdefault(r["jamaat"] or "(No Jamaat)", []).append(r)
    return render_template("report_jamaat.html", groups=groups, jam=jam, status=status, sort=sort, dir=d,
                           jamaats=jamaat_list(), total=len(rows), sel_jamaat=selected_jamaat_name(jam), sel_stats=jamaat_stats(jam))


@app.route("/reports/postal")
@login_required
def report_postal():
    """Address labels for posting the magazine: name, Jama'at, postal address; 12-16 per A4 page."""
    jam = jam_filter_value()
    status = request.args.get("status", "current")
    delivery = request.args.get("delivery", "post")
    try:
        per = int(request.args.get("per", 14))
    except ValueError:
        per = 14
    per = per if per in (12, 14, 16) else 14
    where, args = [], []
    scope(where, args)
    if jam == "none":
        where.append("jamaat_id IS NULL")
    elif jam and is_admin():
        where.append("jamaat_id=?")
        args.append(jam)
    if status == "current":
        where.append("status='Valid'")
    elif status:
        where.append("status=?")
        args.append(status)
    if delivery == "post":
        where.append("by_hand=0")
    elif delivery == "hand":
        where.append("by_hand=1")
    w = " WHERE " + " AND ".join(where) if where else ""
    rows = db.get_db().execute(
        f"SELECT * FROM v_subscribers{w} ORDER BY (jamaat IS NULL), lower(jamaat), lower(name), id",
        args).fetchall()
    if request.args.get("format") == "xlsx":
        return xlsx_response("Postal addresses", ["Name", "Jamaat", "Postal address", "Mobile"],
                             [(r["name"], r["jamaat"] or "", r["address"] or "", r["mobile"] or "") for r in rows],
                             "postal_addresses")
    pages = [rows[i:i + per] for i in range(0, len(rows), per)]
    missing = sum(1 for r in rows if not (r["address"] or "").strip())
    return render_template("report_postal.html", pages=pages, per=per, rows_per_col=per // 2, jam=jam,
                           status=status, delivery=delivery, jamaats=jamaat_list(), total=len(rows), missing=missing)


@app.route("/reports/expiry")
@login_required
def report_expiry():
    """Expiry list with the amount each subscriber must pay to be active until the target 30 June."""
    mode = request.args.get("mode", "expired")
    t = today()
    d_from = request.args.get("from") or t.isoformat()
    d_to = request.args.get("to") or add_months(t, 2).isoformat()
    jam = jam_filter_value()
    extra = 1 if request.args.get("pay_to") == "next" else 0
    pay_to = "next" if extra else "fy"
    sort, d = get_sort("expiry")
    where, args = [], []
    scope(where, args)
    sid = request.args.get("sid", "").strip()
    q = request.args.get("q", "").strip()
    if sid or q:                                  # searching: look at every subscriber, not only the date window
        if sid:
            where.append("id=?" if sid.isdigit() else "1=0")
            if sid.isdigit():
                args.append(int(sid))
        if q:
            where.append("(name LIKE ? OR father_name LIKE ? OR mobile LIKE ? OR address LIKE ? OR local_id LIKE ? "
                         "OR jamaat LIKE ?)")
            args += [f"%{q}%"] * 6
    elif mode == "expired":
        where.append("status='Expired'")
    else:
        where.append("status='Valid' AND expiry BETWEEN ? AND ?")
        args += [d_from, d_to]
    if jam and is_admin():
        where.append("jamaat_id=?")
        args.append(jam)
    found = db.get_db().execute(
        f"SELECT * FROM v_subscribers WHERE {' AND '.join(where) or '1=1'}{order_sql(sort, d)}", args).fetchall()
    rows = []
    t = today()
    target = date(fy_end_of(t).year + extra, 6, 30)         # last date of the running FY, or of the next FY
    for r in found:
        x = dict(r)
        exp = parse_date((r["expiry"] or "")[:10])
        start = exp + timedelta(days=1) if exp else t        # counted from the expiry date
        if start <= target:
            x["amt"], x["until"] = amount_for(issues_between(start, target)), target
        else:                                                # already paid beyond that date: nothing to pay
            x["amt"], x["until"] = 0, exp
        rows.append(x)
    total_amt = sum(r["amt"] for r in rows)
    if request.args.get("format") == "xlsx":
        return xlsx_response("Expiry", ["ID", "Local ID", "Name", "Jamaat", "Mobile", "Address", "Expiry date",
                             "Amount to pay", "Active until"],
                             [(r["id"], r["local_id"], r["name"], r["jamaat"], r["mobile"], r["address"],
                               dmy(r["expiry"]), r["amt"], dmy(r["until"])) for r in rows],
                             "expiry_report")
    return render_template("report_expiry.html", rows=rows, mode=mode, d_from=d_from, d_to=d_to, jam=jam,
                           jamaats=jamaat_list(), sort=sort, dir=d, pay_to=pay_to, sid=sid, q=q,
                           total_amt=total_amt, sel_jamaat=selected_jamaat_name(jam), sel_stats=jamaat_stats(jam),
                           show_addr=bool(request.args.get("addr")))


@app.route("/reports/yearly")
@login_required
def report_yearly():
    """Financial-year (July-June) collection report."""
    con = db.get_db()
    y = int(request.args.get("fy") or fy_of(today()))
    a, b = fy_range(y)
    sc, sa = "", []
    if not is_admin():
        sc, sa = " AND s.jamaat_id=?", [g.user["jamaat_id"]]
    monthly = {r["m"]: r for r in con.execute(
        f"""SELECT substr(p.paid_date, 1, 7) m, COUNT(*) n, SUM(p.amount) total
            FROM payments p JOIN subscribers s ON s.id=p.subscriber_id
            WHERE p.paid_date BETWEEN ? AND ?{sc} GROUP BY m""", [a, b] + sa)}
    months = []
    for i in range(12):
        dd = add_months(date(y, 7, 1), i)
        r = monthly.get(dd.strftime("%Y-%m"))
        months.append((dd.strftime("%B %Y"), r["n"] if r else 0, r["total"] if r else 0))
    by_jamaat = con.execute(
        f"""SELECT COALESCE(j.name,'(No Jamaat)') jamaat, COUNT(*) n, COUNT(DISTINCT p.subscriber_id) subs,
                   SUM(p.amount) total
            FROM payments p JOIN subscribers s ON s.id=p.subscriber_id LEFT JOIN jamaats j ON j.id=s.jamaat_id
            WHERE p.paid_date BETWEEN ? AND ?{sc} GROUP BY j.name ORDER BY j.name""", [a, b] + sa).fetchall()
    payments = con.execute(
        f"""SELECT p.*, s.name, s.local_id, COALESCE(j.name,'') jamaat FROM payments p
            JOIN subscribers s ON s.id=p.subscriber_id LEFT JOIN jamaats j ON j.id=s.jamaat_id
            WHERE p.paid_date BETWEEN ? AND ?{sc} ORDER BY p.paid_date, p.id""", [a, b] + sa).fetchall()
    if request.args.get("format") == "xlsx":
        return xlsx_response(f"FY {fy_label(y)}", ["Date", "Receipt no", "Book no", "ID", "Local ID", "Name",
                             "Jamaat", "Amount", "Expiry date"],
                             [(dmy(p["paid_date"]), p["receipt_no"], p["book_no"], p["subscriber_id"],
                               p["local_id"], p["name"], p["jamaat"], p["amount"], dmy(p["expiry_date"]))
                              for p in payments], f"payments_FY_{fy_label(y)}")
    all_years = {}
    for r in con.execute(f"""SELECT p.paid_date, p.amount, p.subscriber_id FROM payments p
                             JOIN subscribers s ON s.id=p.subscriber_id WHERE 1=1{sc}""", sa):
        e = all_years.setdefault(fy_of(r["paid_date"]), [0, 0.0, set()])
        e[0] += 1
        e[1] += r["amount"]
        e[2].add(r["subscriber_id"])
    summary = [(yy, v[0], len(v[2]), v[1]) for yy, v in sorted(all_years.items(), reverse=True)]
    return render_template("report_yearly.html", y=y, months=months, by_jamaat=by_jamaat,
                           payments=payments, total=sum(p["amount"] for p in payments),
                           summary=summary, years=[s[0] for s in summary] or [y])


@app.route("/reports/payments")
@login_required
def report_payments():
    """Payment history: date-to-date search, ordered by latest added or by payment date."""
    con = db.get_db()
    pf, pt = parse_date(request.args.get("pf", "")), parse_date(request.args.get("pt", ""))
    order = request.args.get("order", "added")
    if order not in ("added", "date"):
        order = "added"
    jam = jam_filter_value()
    where, args = [], []
    if not is_admin():
        where.append("s.jamaat_id=?")
        args.append(g.user["jamaat_id"])
    elif jam == "none":
        where.append("s.jamaat_id IS NULL")
    elif jam:
        where.append("s.jamaat_id=?")
        args.append(jam)
    if pf:
        where.append("p.paid_date >= ?")
        args.append(pf.isoformat())
    if pt:
        where.append("p.paid_date <= ?")
        args.append(pt.isoformat())
    ws = (" WHERE " + " AND ".join(where)) if where else ""
    ob = "p.id DESC" if order == "added" else "p.paid_date DESC, p.id DESC"
    base = f"""FROM payments p JOIN subscribers s ON s.id=p.subscriber_id
               LEFT JOIN jamaats j ON j.id=s.jamaat_id{ws}"""
    tot = con.execute(f"SELECT COUNT(*) AS n, COALESCE(SUM(p.amount),0) AS amt {base}", args).fetchone()
    n, amount = tot["n"], tot["amt"]
    cols = "p.*, s.name, s.local_id, COALESCE(j.name,'') jamaat"
    if request.args.get("format") == "xlsx":
        rows = con.execute(f"SELECT {cols} {base} ORDER BY {ob}", args).fetchall()
        return xlsx_response("Payment history", ["Payment ID", "Entered on", "Date", "Receipt no", "Book no", "ID", "Local ID",
                             "Name", "Jamaat", "Amount", "Expiry date"],
                             [(p["id"], str(p["created_at"] or "")[:16], dmy(p["paid_date"]), p["receipt_no"], p["book_no"],
                               p["subscriber_id"], p["local_id"], p["name"], p["jamaat"], p["amount"], dmy(p["expiry_date"]))
                              for p in rows], f"payment_history_{pf or 'start'}_to_{pt or 'end'}")
    per = request.args.get("per", "")
    per = int(per) if per in ROWS_CHOICES else int(session.get("per_page", PER_PAGE))
    if str(per) not in ROWS_CHOICES:
        per = 50
    session["per_page"] = per
    pages = max(1, -(-n // per))
    try:
        page = min(max(1, int(request.args.get("page", 1))), pages)
    except ValueError:
        page = 1
    rows = con.execute(f"SELECT {cols} {base} ORDER BY {ob} LIMIT ? OFFSET ?", args + [per, (page - 1) * per]).fetchall()
    qs = {k: v for k, v in (("pf", pf.isoformat() if pf else ""), ("pt", pt.isoformat() if pt else ""),
                            ("order", order), ("jamaat", jam if is_admin() else ""), ("per", per)) if v}
    return render_template("report_payments.html", rows=rows, n=n, amount=amount, page=page, pages=pages, per=per,
                           rows_choices=ROWS_CHOICES, pf=pf.isoformat() if pf else "", pt=pt.isoformat() if pt else "",
                           order=order, jam=jam, jamaats=jamaat_list(), qs=qs)


# ------------------------------------------------------------------ Excel import (admin only)
# The uploaded sheet must have EVERY column of the template (the same fields as the web forms).
# Column order does not matter; capital letters, spaces and punctuation in the headings do not matter.
# Missing columns -> the file is rejected. Extra columns are ignored (and shown on the check page).
IMPORT_MAX_ROWS = 5000

IMPORT_SPECS = {
    "subscribers": {
        "label": "subscribers", "sheet": "Subscribers", "file": "subscribers_import_template",
        "cols": [("id", "ID"), ("local_id", "Local ID"), ("name", "Name"), ("father_name", "Father's Name"),
                 ("jamaat", "Jama'at"), ("address", "Address"), ("mobile", "Mobile"), ("mobile2", "Mobile 2"), ("mobile3", "Mobile 3"),
                 ("email", "E-mail"), ("by_hand", "Delivery"), ("active", "Active"), ("notes", "Notes")],
        "optional": ("mobile2", "mobile3"),        # older templates without these two columns are still accepted
        "show": [("id", "ID"), ("local_id", "Local ID"), ("name", "Name"), ("jamaat", "Jama'at")],
        "info": [
            ("ID", "Optional", "Central subscriber ID. Leave empty to get the next free number. An ID already in the system is blocked.", "1301"),
            ("Local ID", "Optional", "Member number inside the Jama'at (must not repeat in one Jama'at).", "17"),
            ("Name", "REQUIRED", "Full name of the subscriber.", "Abdul Karim"),
            ("Father's Name", "Optional", "", "Md. Rahim"),
            ("Jama'at", "REQUIRED", "Jama'at name, spelled as in the system.", "Dhaka"),
            ("Address", "Optional", "Full postal address.", "House 5, Road 3, Mirpur, Dhaka"),
            ("Mobile", "Optional", "First (main) number - the only one shown in reports. Exactly 11 digits; a number abroad starts with + and the country code. Keep the column as Text so the leading 0 stays.", "01711123456"),
            ("Mobile 2", "Optional", "Second number, same rules.", "01911123456"),
            ("Mobile 3", "Optional", "Third number, same rules (abroad example: +447911123456).", "+447911123456"),
            ("E-mail", "Optional", "", "karim@example.com"),
            ("Delivery", "Optional", "Post or By hand (empty = Post).", "Post"),
            ("Active", "Optional", "Yes or No (empty = Yes).", "Yes"),
            ("Notes", "Optional", "", ""),
        ],
        "example": [[1301, "17", "Abdul Karim", "Md. Rahim", "Dhaka", "House 5, Road 3, Mirpur, Dhaka",
                     "01711123456", "01911123456", "", "karim@example.com", "Post", "Yes", ""],
                    ["", "", "Rahima Begum", "Abdul Hamid", "Comilla", "Comilla Sadar", "01811123456", "", "", "",
                     "By hand", "Yes", ""]],
        "rules": [
            "The file must contain all the columns of the template (any order). A missing column rejects the whole file.",
            "Name and Jama'at are required in every row; Delivery must be Post or By hand; Active must be Yes or No.",
            "BLOCKED as double entry: an ID that is already used (when ID, name and Jama'at are all the same it is reported as a duplicate); "
            "the same Local ID twice in one Jama'at; the same name + Jama'at + mobile (or father's name); "
            "and any row that repeats an earlier row of the same file.",
            "A Jama'at name that does not exist yet is created when you confirm - the check page warns you first so you can fix spelling mistakes.",
        ],
    },
    "payments": {
        "label": "payments", "sheet": "Payments", "file": "payments_import_template",
        "cols": [("id", "ID"), ("receipt_no", "Receipt No"), ("book_no", "Book No"),
                 ("paid_date", "Payment Date"), ("amount", "Amount"), ("expiry_date", "Valid Until"),
                 ("note", "Note")],
        "show": [("id", "ID"), ("name", "Subscriber"), ("receipt_no", "Receipt No"), ("book_no", "Book No"),
                 ("paid_date", "Payment Date"), ("amount", "Amount"), ("expiry_date", "Valid Until")],
        "info": [
            ("ID", "REQUIRED", "Central subscriber ID. The subscriber must already exist.", "1301"),
            ("Receipt No", "REQUIRED", "Receipt number of this payment.", "15601"),
            ("Book No", "Optional", "Receipt book number.", "1000"),
            ("Payment Date", "REQUIRED", "Date of payment: an Excel date or DD-MM-YYYY.", "12-10-2026"),
            ("Amount", "REQUIRED", "Taka received (250 = 24 issues).", "250"),
            ("Valid Until", "Optional", "Subscription valid until (Excel date or DD-MM-YYYY). LEAVE BLANK to fill it automatically from the Amount, counting from the day after the subscriber's LAST valid date (never from the Payment Date). A subscriber with no earlier payment needs Valid Until typed.", "30-09-2027"),
            ("Note", "Optional", "", "Cash"),
        ],
        "example": [[1301, "15601", "1000", "12-10-2026", 250, "30-09-2027", "Cash"]],
        "rules": [
            "The file must contain all the columns of the template (any order). A missing column rejects the whole file.",
            "ID, Receipt No, Payment Date and Amount are required in every row. Valid Until may be blank (it is then calculated: 250 Taka = 24 issues = 1 year).",
            "A Valid Until that is before the Payment Date is only a warning (the payment covers old dues); the row is still imported.",
            "BLOCKED as double entry: a row whose ID + Receipt No + Book No is already recorded, or that repeats an earlier row of the same file.",
            "You get a warning (not a block) if the same Receipt No + Book No was already used for a different subscriber.",
        ],
    },
}


class ImportProblem(Exception):
    """A problem with the uploaded file as a whole (shown to the user)."""


def _compact(s):
    return re.sub(r"[^a-z0-9]", "", str(s or "").lower())


def _cell_text(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        v = int(v)
    if isinstance(v, (datetime, date)):
        return v.strftime("%Y-%m-%d")
    lines = [" ".join(p.split()) for p in str(v).replace("\r", "\n").split("\n")]
    lines = [p.rstrip(",") for p in lines if p]                  # a line break inside a cell becomes ", "
    return ", ".join(lines)


def _parse_any_date(s):
    s = (s or "").strip()[:10]
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def _parse_id(s):
    s = (s or "").strip()
    if not s:
        return None, None
    if re.fullmatch(r"\d+", s) and int(s) > 0:
        return int(s), None
    return None, "ID must be a whole number"


def _digits(s):
    return re.sub(r"\D", "", s or "")


def _clean_mobile(m):
    m = m.replace(" ", "").replace("-", "")
    if m.isdigit() and len(m) == 10 and m.startswith("1"):   # Excel dropped the leading 0 of 01XXXXXXXXX
        m = "0" + m
    return m


def parse_import_file(stream, kind):
    """Read the first sheet of an .xlsx and check it has every template column.
    Returns (rows, extra_column_headings)."""
    from openpyxl import load_workbook
    spec = IMPORT_SPECS[kind]
    wanted = {_compact(h): k for k, h in spec["cols"]}
    wb = load_workbook(stream, read_only=True, data_only=True)
    try:
        ws = wb.worksheets[0]
        header_map, extra, rows = None, [], []
        for i, row in enumerate(ws.iter_rows(values_only=True), start=1):
            if header_map is None:
                if not any(c not in (None, "") for c in row):
                    if i > 10:
                        break
                    continue                                  # skip empty lines above the headings
                m = {}
                for j, cell in enumerate(row):
                    k = wanted.get(_compact(cell))
                    if k and k not in m.values():
                        m[j] = k
                missing = [h for k, h in spec["cols"] if k not in m.values() and k not in spec.get("optional", ())]
                if missing:
                    raise ImportProblem(
                        f"This file does not match the {spec['label']} template. Missing column(s): "
                        f"{', '.join(missing)}. The first row of the sheet must have the headings: "
                        f"{', '.join(h for _k, h in spec['cols'])}. Download the template and copy your data into it.")
                header_map = m
                extra = [str(c).strip() for j, c in enumerate(row) if c not in (None, "") and j not in m]
                continue
            rec = {k: "" for k, _h in spec["cols"]}
            for j, k in header_map.items():
                if j < len(row):
                    rec[k] = _cell_text(row[j])
            if not any(rec.values()):
                continue
            if len(rows) >= IMPORT_MAX_ROWS:
                raise ImportProblem(f"The file has more than {IMPORT_MAX_ROWS} rows. Please upload it in smaller parts.")
            rec["_row"] = i
            rows.append(rec)
    finally:
        wb.close()
    if header_map is None:
        raise ImportProblem("The first sheet of this file is empty.")
    return rows, extra


def _summarize(results, spec, **extra):
    ok = [x for x in results if x["status"] == "ok"]
    out = {"results": results, "ok": len(ok), "skipped": len(results) - len(ok),
           "warnings": sum(1 for x in ok if x["warn"]), "total": len(results), "columns": spec["show"]}
    out.update(extra)
    return out


def process_subscribers(rows, commit=False, update=False):
    """Check every row (and save the good ones when commit=True).
    update=True: a row whose ID already exists UPDATES that subscriber (empty cells keep the old value)."""
    spec = IMPORT_SPECS["subscribers"]
    con = db.get_db()
    jam_ids = {r["name"].lower(): r["id"] for r in con.execute("SELECT id, name FROM jamaats")}
    seen_id, seen_local, seen_person, new_jamaats, results = set(), set(), set(), {}, []
    for r in rows:
        res = {"row": r["_row"], "id": r["id"], "local_id": r["local_id"], "name": r["name"],
               "jamaat": r["jamaat"], "status": "ok", "notes": [], "warn": False}
        results.append(res)

        def block(msg):
            res["status"] = "skip"
            res["notes"].append(msg)

        def warn(msg):
            res["warn"] = True
            res["notes"].append(msg)

        name, jname, local_id = tidy_name(r["name"]), r["jamaat"].strip(), r["local_id"]
        father, email = tidy_name(r["father_name"]), r["email"]
        errs = []
        mob = {}
        for mk in ("mobile", "mobile2", "mobile3"):         # same rule as the web form: 11 digits, or +country code abroad
            val, merr = check_mobile(_clean_mobile(r.get(mk, "")))
            mob[mk] = val
            if merr:
                errs.append(merr)
        mobile = mob["mobile"] or ""
        sid, e = _parse_id(r["id"])
        if e:
            errs.append(e)
        old_sub = con.execute("SELECT * FROM subscribers WHERE id=?", (sid,)).fetchone() if (update and sid is not None) else None
        if not old_sub:
            if not name:
                errs.append("Name is missing")
            if not jname:
                errs.append("Jama'at is missing")
        d = r["by_hand"].strip().lower()
        by_hand = 1 if d in ("by hand", "byhand", "hand") else 0
        if d not in ("", "post", "by hand", "byhand", "hand"):
            errs.append("Delivery must be Post or By hand")
        a = r["active"].strip().lower()
        active = 0 if a in ("no", "n", "false", "0") else 1
        if a not in ("", "yes", "y", "true", "1", "no", "n", "false", "0"):
            errs.append("Active must be Yes or No")
        if errs:
            res["status"], res["notes"] = "skip", errs
            continue
        if old_sub:                                  # ---- UPDATE an existing subscriber (same ID)
            if sid in seen_id:
                block(f"ID {sid} appears twice in this file")
                continue
            seen_id.add(sid)
            res["update"] = True
            ch = {}
            def put(col, new, shown=None):
                if new not in (None, "") and (old_sub[col] or "") != new:
                    ch[col] = new
            put("name", name)
            put("father_name", father)
            put("address", r["address"])
            put("mobile", mob["mobile"])
            put("mobile2", mob["mobile2"])
            put("mobile3", mob["mobile3"])
            put("email", email if email and "@" in email else "")
            put("notes", r["notes"])
            if r["by_hand"].strip() and by_hand != (old_sub["by_hand"] or 0):
                ch["by_hand"] = by_hand
            if r["active"].strip() and active != (old_sub["active"] or 0):
                ch["active"] = active
            jid = old_sub["jamaat_id"]
            if jname:
                nj = jam_ids.get(jname.lower())
                if nj is None and not is_superadmin():
                    block(f"Jama'at \"{jname}\" does not exist - only the Admin can add a new Jama'at")
                    continue
                if nj is None:
                    e2 = new_jamaats.setdefault(jname.lower(), [jname, 0])
                    e2[1] += 1
                    warn("New Jama'at will be created")
                if nj != jid:
                    ch["jamaat_id"] = nj if nj is not None else ("new", jname)
                    jid = nj
            if local_id and (old_sub["local_id"] or "").lower() != local_id.lower():
                if jid is not None:
                    c = con.execute("SELECT id, name FROM subscribers WHERE jamaat_id=? AND lower(local_id)=lower(?) AND id<>?",
                                    (jid, local_id, sid)).fetchone()
                    if c:
                        block(f"Local ID {local_id} already belongs to #{c['id']} {c['name']}")
                        continue
                ch["local_id"] = local_id
            if not ch:
                res["notes"].append("Already the same - nothing to change")
                res["status"] = "skip"
                continue
            res["notes"].append("UPDATE #%s: %s" % (sid, ", ".join(sorted(k.replace("_id", "") if k != "local_id" else k for k in ch))))
            if commit:
                if isinstance(ch.get("jamaat_id"), tuple):
                    ch["jamaat_id"] = get_or_create_jamaat(ch["jamaat_id"][1])
                con.execute("UPDATE subscribers SET " + ", ".join(f"{k}=?" for k in ch) + " WHERE id=?",
                            list(ch.values()) + [sid])
            continue
        # ---- the central ID
        if sid is not None:
            if sid in seen_id:
                block(f"ID {sid} appears twice in this file")
                continue
            seen_id.add(sid)
            ex = con.execute("SELECT s.id, s.name, j.name AS jamaat FROM subscribers s "
                             "LEFT JOIN jamaats j ON j.id = s.jamaat_id WHERE s.id=?", (sid,)).fetchone()
            if ex:
                ex_j = ex["jamaat"] or "no Jama'at"
                if ex["name"].lower() == name.lower() and (ex["jamaat"] or "").lower() == jname.lower():
                    block(f"Duplicate - ID {sid}, name and Jama'at are already in the system")
                else:
                    block(f"ID {sid} is already used by {ex['name']} ({ex_j})")
                continue
        # ---- which Jama'at
        jid = jam_ids.get(jname.lower())
        if jid is None and not is_superadmin():
            block(f"Jama'at \"{jname}\" does not exist - only the Admin can add a new Jama'at")
            continue
        if jid is None:
            e2 = new_jamaats.setdefault(jname.lower(), [jname, 0])
            e2[1] += 1
            warn("New Jama'at will be created")
        jkey = jid if jid is not None else "new:" + jname.lower()
        # ---- Local ID must be unique inside a Jama'at
        if local_id:
            lk = (jkey, local_id.lower())
            if lk in seen_local:
                block(f"Local ID {local_id} is repeated in this file")
                continue
            if jid is not None:
                c = con.execute("SELECT id, name FROM subscribers WHERE jamaat_id=? AND lower(local_id)=lower(?)",
                                (jid, local_id)).fetchone()
                if c:
                    block(f"Local ID {local_id} already belongs to #{c['id']} {c['name']}")
                    continue
            seen_local.add(lk)
        # ---- the same person already in the system, or twice in the file
        pk = (jkey, name.lower(), _digits(mobile) or father.lower(), local_id.lower())
        if pk in seen_person:
            block("The same member appears twice in this file")
            continue
        seen_person.add(pk)
        if jid is not None:
            cands = con.execute("SELECT id, local_id, father_name, mobile FROM subscribers "
                                "WHERE jamaat_id=? AND lower(name)=lower(?)", (jid, name)).fetchall()
            dup = None
            for c in cands:
                if mobile and c["mobile"] and _digits(mobile) == _digits(c["mobile"]):
                    dup = c
                elif father and c["father_name"] and father.lower() == c["father_name"].lower():
                    dup = c
            if dup:
                block(f"Duplicate - already in the system as #{dup['id']} (same name, Jama'at and mobile / father's name)")
                continue
            if cands and not mobile and not father:
                same = [c for c in cands if not c["local_id"] or not local_id]
                if same:
                    block(f"A member with the same name and Jama'at already exists (#{same[0]['id']}) and this row has no "
                          f"mobile or father's name to tell them apart - add by hand if it is a different person")
                    continue
            if cands:
                warn(f"Another member with the same name exists (#{cands[0]['id']}) - added anyway")
        if email and "@" not in email:
            warn("E-mail looks wrong - left blank")
            email = ""
        if commit:
            vals = [local_id or None, name, father or None, get_or_create_jamaat(jname), r["address"] or None,
                    mobile or None, mob["mobile2"], mob["mobile3"], email or None, by_hand, active, r["notes"] or None]
            cols = "local_id,name,father_name,jamaat_id,address,mobile,mobile2,mobile3,email,by_hand,active,notes"
            if sid is not None:                      # keep the ID given in the file; otherwise the next free number
                cols, vals = "id," + cols, [sid] + vals
            con.execute(f"INSERT INTO subscribers({cols}) VALUES ({','.join('?' * len(vals))})", vals)
    return _summarize(results, spec, new_jamaats=sorted(new_jamaats.values()))


def expiry_from_amount(start, amount):
    """Last valid date when `amount` Taka buys issues counted from `start` (250 Taka = 24 issues = a year)."""
    issues = int(math.floor(amount * ISSUES_PER_YEAR / FEE_PER_YEAR + 1e-6))
    if issues <= 0:
        return None
    if issues % ISSUES_PER_YEAR == 0:                       # whole years: same day next year(s) minus one
        return add_months(start, 12 * (issues // ISSUES_PER_YEAR)) - timedelta(days=1)
    lo, hi = start, start + timedelta(days=366 * (issues // ISSUES_PER_YEAR + 1) + 5)
    while lo < hi:                                          # biggest end date that needs no more than `issues`
        mid = lo + timedelta(days=(hi - lo).days // 2 + (hi - lo).days % 2)
        if issues_between(start, mid) <= issues:
            lo = mid
        else:
            hi = mid - timedelta(days=1)
    return lo


def process_payments(rows, commit=False):
    """Check every payment row (and save the good ones when commit=True)."""
    spec = IMPORT_SPECS["payments"]
    con = db.get_db()
    names = {r["id"]: r["name"] for r in con.execute("SELECT id, name FROM subscribers")}
    keys, owner = set(), {}
    for r in con.execute("SELECT subscriber_id, COALESCE(receipt_no,'') rc, COALESCE(book_no,'') bk FROM payments"):
        keys.add((r["subscriber_id"], r["rc"].lower(), r["bk"].lower()))
        owner.setdefault((r["rc"].lower(), r["bk"].lower()), r["subscriber_id"])
    seen, results, total = set(), [], 0.0
    t = today()
    # Valid Until left blank -> work it out per subscriber, oldest payment first, from the amount
    cur = {}
    for r in con.execute("SELECT subscriber_id, MAX(expiry_date) e FROM payments GROUP BY subscriber_id"):
        cur[r["subscriber_id"]] = parse_date(str(r["e"] or "")[:10])
    auto, how, noprev = {}, {}, set()

    def _key(i):
        pd = _parse_any_date(rows[i]["paid_date"])
        return (pd or date.max, i)
    for i in sorted(range(len(rows)), key=_key):
        r = rows[i]
        sid, e = _parse_id(r["id"])
        paid, exp = _parse_any_date(r["paid_date"]), _parse_any_date(r["expiry_date"])
        if e or sid is None or sid not in names or not paid:
            continue
        if exp:
            if exp > (cur.get(sid) or date.min):
                cur[sid] = exp
            continue
        if str(r["expiry_date"]).strip():
            continue                                         # something is typed but is not a date: reported below
        try:
            amt = float(r["amount"].replace(",", ""))
        except ValueError:
            continue
        if amt <= 0:
            continue
        c = cur.get(sid)
        if not c:
            noprev.add(i)                                    # no last valid date to count from
            continue
        start = c + timedelta(days=1)                        # always counted from the LAST VALID DATE
        end = expiry_from_amount(start, amt)
        if end:
            auto[i] = end
            how[i] = start
            cur[sid] = end
    for idx, r in enumerate(rows):
        res = {"row": r["_row"], "id": r["id"], "name": "", "receipt_no": r["receipt_no"], "book_no": r["book_no"],
               "paid_date": r["paid_date"], "amount": r["amount"], "expiry_date": r["expiry_date"],
               "status": "ok", "notes": [], "warn": False}
        results.append(res)
        errs = []
        sid, e = _parse_id(r["id"])
        if e:
            errs.append(e)
        elif sid is None:
            errs.append("ID is missing")
        elif sid not in names:
            errs.append(f"No subscriber with ID {sid}")
        else:
            res["name"] = names[sid]
        receipt, book = r["receipt_no"].strip(), r["book_no"].strip()
        if not receipt:
            errs.append("Receipt No is missing")
        paid, exp = _parse_any_date(r["paid_date"]), _parse_any_date(r["expiry_date"])
        if not paid:
            errs.append("Payment Date is missing or not a date (use DD-MM-YYYY)")
        else:
            res["paid_date"] = paid.strftime("%d-%m-%Y")
        auto_note = None
        if not exp and not str(r["expiry_date"]).strip() and idx in auto:
            exp = auto[idx]
            auto_note = ("Valid Until filled automatically: " + exp.strftime("%d-%m-%Y")
                         + " (counted from " + how[idx].strftime("%d-%m-%Y") + ", the day after the last valid date)")
        if not exp:
            errs.append("Valid Until is not a date (use DD-MM-YYYY) - or leave it blank to fill it automatically"
                        if str(r["expiry_date"]).strip() else
                        ("This subscriber has no earlier valid date, so Valid Until cannot be counted - please type Valid Until in this row"
                         if idx in noprev else "Valid Until could not be worked out - check the Amount"))
        else:
            res["expiry_date"] = exp.strftime("%d-%m-%Y")
        try:
            amount = float(r["amount"].replace(",", ""))
            if amount <= 0:
                raise ValueError
        except ValueError:
            amount = None
            errs.append("Amount must be a number above 0")
        if not errs:
            key = (sid, receipt.lower(), book.lower())
            if key in keys:
                errs.append("Duplicate - this ID, Receipt No and Book No are already recorded")
            elif key in seen:
                errs.append("Duplicate - this ID, Receipt No and Book No appear twice in this file")
        if errs:
            res["status"], res["notes"] = "skip", errs
            continue
        seen.add(key)
        o = owner.get((receipt.lower(), book.lower()))
        if o is not None and o != sid:
            res["warn"] = True
            res["notes"].append(f"Same Receipt No and Book No was already used for subscriber #{o}")
        if exp > add_months(paid, 60):
            res["warn"] = True
            res["notes"].append("Valid Until is more than 5 years after the payment - please check")
        if paid > t:
            res["warn"] = True
            res["notes"].append("Payment Date is in the future")
        if auto_note:
            res["notes"].append(auto_note)
        if exp < paid:
            res["warn"] = True
            res["notes"].append("Valid Until is before the Payment Date (the payment covers old dues)")
        total += amount
        if commit:
            con.execute("""INSERT INTO payments(subscriber_id,receipt_no,book_no,paid_date,amount,expiry_date,note)
                           VALUES (?,?,?,?,?,?,?)""",
                        (sid, receipt, book or None, paid.isoformat(), amount, exp.isoformat(), r["note"] or None))
    return _summarize(results, spec, amount=total)


PROCESSORS = {"subscribers": process_subscribers, "payments": process_payments}


def _pending_dir():
    base = tempfile.gettempdir() if db.IS_PG else os.path.dirname(os.path.abspath(db.DB_PATH))
    d = os.path.join(base, "tmp_imports")
    os.makedirs(d, exist_ok=True)
    return d


def save_pending(kind, rows):
    d, now = _pending_dir(), time.time()
    for fn in os.listdir(d):                       # tidy: forget uploads older than one hour
        p = os.path.join(d, fn)
        try:
            if now - os.path.getmtime(p) > 3600:
                os.remove(p)
        except OSError:
            pass
    token = secrets.token_hex(16)
    with open(os.path.join(d, token + ".json"), "w", encoding="utf-8") as fh:
        json.dump({"uid": g.user["id"], "kind": kind, "rows": rows}, fh)
    return token


def load_pending(token, kind):
    if not re.fullmatch(r"[0-9a-f]{32}", token or "") or session.get("import_token") != token:
        return None
    try:
        with open(os.path.join(_pending_dir(), token + ".json"), encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data["rows"] if data.get("uid") == g.user["id"] and data.get("kind") == kind else None


def drop_pending(token):
    try:
        os.remove(os.path.join(_pending_dir(), token + ".json"))
    except OSError:
        pass
    session.pop("import_token", None)


def _spec(kind):
    if kind not in IMPORT_SPECS:
        abort(404)
    return IMPORT_SPECS[kind]


@app.errorhandler(413)
def too_big(_e):
    flash("That file is too big (limit 5 MB).", "danger")
    return redirect(url_for("import_page", kind="subscribers"))


@app.route("/import/<kind>", methods=["GET", "POST"])
@admin_required
def import_page(kind):
    spec = _spec(kind)
    if request.method == "POST":
        f = request.files.get("file")
        if not f or not f.filename:
            flash("Choose an Excel file first.", "danger")
            return redirect(url_for("import_page", kind=kind))
        if not f.filename.lower().endswith((".xlsx", ".xlsm")):
            flash("Please upload an .xlsx file (in Excel: File > Save As > Excel Workbook).", "danger")
            return redirect(url_for("import_page", kind=kind))
        try:
            rows, extra = parse_import_file(f.stream, kind)
        except ImportProblem as e:
            flash(str(e), "danger")
            return redirect(url_for("import_page", kind=kind))
        except Exception:
            flash("This file could not be read. Please upload a normal .xlsx file (not password protected).", "danger")
            return redirect(url_for("import_page", kind=kind))
        if not rows:
            flash("The file has a heading row but no data rows under it.", "danger")
            return redirect(url_for("import_page", kind=kind))
        token = save_pending(kind, rows)
        session["import_token"] = token
        upd = bool(request.form.get("update")) and kind == "subscribers"
        return render_template("import_preview.html", kind=kind, spec=spec, token=token, extra=extra, update=upd,
                               filename=f.filename, result=PROCESSORS[kind](rows, **({"update": True} if upd else {})))
    return render_template("import.html", kind=kind, spec=spec)


@app.route("/import/<kind>/confirm", methods=["POST"])
@admin_required
def import_confirm(kind):
    spec = _spec(kind)
    token = request.form.get("token", "")
    rows = load_pending(token, kind)
    if rows is None:
        flash("This upload has expired. Please upload the file again.", "warning")
        return redirect(url_for("import_page", kind=kind))
    upd = bool(request.form.get("update")) and kind == "subscribers"
    result = PROCESSORS[kind](rows, commit=True, **({"update": True} if upd else {}))
    db.sync_sequences(db.get_db())
    db.get_db().commit()
    drop_pending(token)
    return render_template("import_done.html", kind=kind, spec=spec, result=result)


@app.route("/import/<kind>/template")
@admin_required
def import_template(kind):
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation
    spec = _spec(kind)
    heads = [h for _k, h in spec["cols"]]
    green = PatternFill("solid", fgColor="1F6F43")
    wb = Workbook()
    ws = wb.active                                   # the FIRST sheet is the one that is read on upload
    ws.title = spec["sheet"]
    ws.append(heads)
    widths = {"ID": 8, "Local ID": 11, "Name": 28, "Father's Name": 26, "Jama'at": 18, "Address": 40, "Mobile": 15, "Mobile 2": 15, "Mobile 3": 15,
              "E-mail": 26, "Delivery": 11, "Active": 9, "Notes": 26, "Receipt No": 13, "Book No": 11,
              "Payment Date": 15, "Amount": 10, "Valid Until": 14, "Note": 24}
    for i, h in enumerate(heads, start=1):
        ws.cell(row=1, column=i).font = Font(bold=True, color="FFFFFF")
        ws.cell(row=1, column=i).fill = green
        letter = ws.cell(row=1, column=i).column_letter
        ws.column_dimensions[letter].width = widths.get(h, 16)
        if h in ("Local ID", "Mobile", "Mobile 2", "Mobile 3", "Receipt No", "Book No"):
            ws.column_dimensions[letter].number_format = "@"          # text: keeps leading zeros
        if h in ("Payment Date", "Valid Until"):
            ws.column_dimensions[letter].number_format = "DD-MM-YYYY"
    ws.freeze_panes = "A2"
    if kind == "subscribers":
        dv1 = DataValidation(type="list", formula1='"Post,By hand"', allow_blank=True)
        dv2 = DataValidation(type="list", formula1='"Yes,No"', allow_blank=True)
        ws.add_data_validation(dv1)
        ws.add_data_validation(dv2)
        dv1.add("K2:K2000")
        dv2.add("L2:L2000")
    ex = wb.create_sheet("Example")                  # filled-in sample, NOT uploaded
    ex.append(heads)
    for row in spec["example"]:
        ex.append(row)
    for i, h in enumerate(heads, start=1):
        ex.cell(row=1, column=i).font = Font(bold=True, color="FFFFFF")
        ex.cell(row=1, column=i).fill = PatternFill("solid", fgColor="66727F")
        ex.column_dimensions[ex.cell(row=1, column=i).column_letter].width = widths.get(h, 16)
    guide = wb.create_sheet("How to fill")
    guide.append(["Column", "Required?", "What to write", "Example"])
    for row in spec["info"]:
        guide.append(list(row))
    guide.append([])
    guide.append(["Rules"])
    for rule in spec["rules"]:
        guide.append(["", "", rule])
    guide.append(["", "", "Type your data on the first sheet, from row 2. Do not change the headings in row 1. "
                          "The 'Example' and 'How to fill' sheets are only for your information and are not uploaded."])
    for c in guide[1]:
        c.font = Font(bold=True)
    for col, w in zip("ABCD", (16, 12, 100, 34)):
        guide.column_dimensions[col].width = w
    for row in guide.iter_rows():
        for c in row:
            c.alignment = Alignment(wrap_text=True, vertical="top")
    buf = io.BytesIO()
    wb.save(buf)
    return Response(buf.getvalue(), headers={
        "Content-Disposition": f"attachment; filename={spec['file']}.xlsx",
        "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"})


# ------------------------------------------------------------------ command line
@app.cli.command("init-db")
def cli_init():
    """Create / upgrade the database tables."""
    db.init_db()
    click.echo("Database ready.")


@app.cli.command("create-user")
@click.argument("username")
@click.option("--role", type=click.Choice(["admin", "manager", "viewer", "jamaat"]), default="admin", show_default=True)
@click.option("--jamaat", "jamaat_name", default=None, help="Jama'at name (required for role jamaat)")
@click.password_option()
def cli_user(username, role, jamaat_name, password):
    """Create or reset a login user."""
    db.init_db()
    con = db.connect()
    jid = None
    if role == "jamaat":
        r = con.execute("SELECT id FROM jamaats WHERE lower(name)=lower(?)", (jamaat_name or "",)).fetchone()
        if not r:
            raise click.ClickException("Give an existing Jama'at name with --jamaat")
        jid = r["id"]
    con.execute("""INSERT INTO users(username,password_hash,role,jamaat_id) VALUES (?,?,?,?)
                   ON CONFLICT(username) DO UPDATE SET password_hash=excluded.password_hash,
                   role=excluded.role, jamaat_id=excluded.jamaat_id""",
                (username, generate_password_hash(password), role, jid))
    con.commit()
    click.echo(f"User '{username}' saved.")


@app.cli.command("release-user")
@click.argument("username")
def cli_release(username):
    """Sign a user out of the device he is logged in on (use if someone is locked out)."""
    con = db.connect()
    con.execute("UPDATE users SET session_token=NULL, device_id=NULL WHERE lower(username)=lower(?)", (username,))
    con.commit()
    click.echo(f"'{username}' can log in again.")


@app.cli.command("import-access")
@click.argument("mdb_file", type=click.Path(exists=True))
@click.option("--force", is_flag=True, help="Wipe existing data first.")
def cli_import(mdb_file, force):
    """Import subscribers and payments from the old Access .mdb file."""
    import import_access
    click.echo(import_access.run(mdb_file, force=force))


@app.route("/healthz")
def healthz():
    return "ok"


def ensure_admin():
    """Online start-up helper: if there is no user yet and ADMIN_USERNAME / ADMIN_PASSWORD are set, create that admin."""
    user, pw = os.environ.get("ADMIN_USERNAME"), os.environ.get("ADMIN_PASSWORD")
    con = db.connect()
    if user and pw and con.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"] == 0:
        con.execute("INSERT INTO users(username,password_hash,role) VALUES (?,?,'admin')",
                    (user, generate_password_hash(pw)))
        con.commit()
        print(f"First admin '{user}' created.")
    con.close()


# ---------------------------------------------------------------- Jama'at names (Admin only)
@app.route("/jamaats", methods=["GET", "POST"])
@superadmin_required
def jamaats_page():
    con = db.get_db()
    if request.method == "POST":
        name = " ".join(request.form.get("name", "").split())
        if not name:
            flash("Type the Jama'at name.", "danger")
        elif con.execute("SELECT 1 FROM jamaats WHERE lower(name)=lower(?)", (name,)).fetchone():
            flash(f"\"{name}\" already exists.", "danger")
        elif mailer.split_addresses(request.form.get("email", ""))[1]:
            flash("The e-mail address is not valid: " + ", ".join(mailer.split_addresses(request.form.get("email", ""))[1]), "danger")
        else:
            con.execute("INSERT INTO jamaats(name,email) VALUES (?,?)",
                        (name, ", ".join(mailer.split_addresses(request.form.get("email", ""))[0]) or None))
            con.commit()
            flash(f"Jama'at \"{name}\" added.", "success")
        return redirect(url_for("jamaats_page"))
    rows = con.execute("""SELECT j.id, j.name, j.email,
                                 (SELECT COUNT(*) FROM subscribers s WHERE s.jamaat_id=j.id) AS subs,
                                 (SELECT COUNT(*) FROM users u WHERE u.jamaat_id=j.id) AS users
                          FROM jamaats j ORDER BY lower(j.name)""").fetchall()
    return render_template("jamaats.html", rows=rows)


@app.route("/jamaats/<int:jid>/rename", methods=["POST"])
@superadmin_required
def jamaat_rename(jid):
    con = db.get_db()
    name = " ".join(request.form.get("name", "").split())
    cur = con.execute("SELECT name FROM jamaats WHERE id=?", (jid,)).fetchone()
    if not cur:
        abort(404)
    if not name:
        flash("The Jama'at name cannot be empty.", "danger")
    elif con.execute("SELECT 1 FROM jamaats WHERE lower(name)=lower(?) AND id<>?", (name, jid)).fetchone():
        flash(f"Another Jama'at is already named \"{name}\".", "danger")
    elif mailer.split_addresses(request.form.get("email", ""))[1]:
        flash("The e-mail address is not valid: " + ", ".join(mailer.split_addresses(request.form.get("email", ""))[1]), "danger")
    else:
        mail = ", ".join(mailer.split_addresses(request.form.get("email", ""))[0]) or None
        con.execute("UPDATE jamaats SET name=?, email=? WHERE id=?", (name, mail, jid))
        con.commit()
        flash(f"Saved \"{name}\". All its members and users follow automatically.", "success")
    return redirect(url_for("jamaats_page"))



# ================================================================== activity log
ACCESS_ACTIONS = ("Login", "Failed login", "Logout")
CHANGE_LABELS = {
    "subscriber_new": "Added subscriber", "subscriber_edit": "Edited subscriber",
    "payment_new": "Added payment", "payment_edit": "Edited payment", "payment_delete": "Deleted payment",
    "import_confirm": "Imported data", "id_gaps": "Filled ID gaps", "jamaats_page": "Added Jama'at", "jamaat_rename": "Updated Jama'at",
    "users_page": "Created user", "user_password": "Reset a user's password", "user_signout": "Signed a user out", "user_unlock": "Unlocked a user",
    "user_delete": "Deleted user", "account_password": "Changed own password", "backup_run": "Ran backup",
    "feedback_page": "Sent a suggestion/problem", "feedback_reply": "Replied to a suggestion/problem",
    "emails_send": "Started e-mail sending", "pending_decide": "Decided a payment request", "subscriber_email": "E-mailed a subscriber's status",
}


def _client_ip():
    fwd = request.headers.get("X-Forwarded-For", "")
    return (fwd.split(",")[0].strip() or request.remote_addr or "")[:60]


def _write_log(con, action, detail="", uid=None, username=None, role=None, ip=""):
    con.execute("INSERT INTO activity_log(ts,user_id,username,role,action,detail,ip) VALUES (?,?,?,?,?,?,?)",
                (now_bd().strftime("%Y-%m-%d %H:%M:%S"), uid, username, role, action, (detail or "")[:1500], ip))


def log_activity(action, detail="", user=None):
    """Write one line in the activity log. It must never break the page, so every error is swallowed."""
    try:
        con = db.get_db()
        u = user or g.get("user")
        _write_log(con, action, detail, u["id"] if u else None, u["username"] if u else None,
                   u["role"] if u else None, _client_ip())
        con.commit()
    except Exception:
        try:
            db.get_db().rollback()
        except Exception:
            pass


def _short(v, n=60):
    v = "" if v is None else str(v)
    return v if len(v) <= n else v[:n - 1] + "…"


@app.before_request
def capture_before():
    """Remember what a record looked like BEFORE the change (for the activity log)."""
    g.before = None
    if request.method != "POST" or g.get("user") is None:
        return
    ep, va = request.endpoint, request.view_args or {}
    try:
        con = db.get_db()
        if ep == "subscriber_edit":
            g.before = con.execute("""SELECT s.*, j.name AS jamaat FROM subscribers s LEFT JOIN jamaats j
                                      ON j.id=s.jamaat_id WHERE s.id=?""", (va.get("sid"),)).fetchone()
        elif ep in ("payment_edit", "payment_delete"):
            g.before = con.execute("SELECT * FROM payments WHERE id=?", (va.get("pid"),)).fetchone()
        elif ep in ("user_password", "user_signout", "user_delete", "user_unlock"):
            g.before = con.execute("SELECT username FROM users WHERE id=?", (va.get("uid"),)).fetchone()
        elif ep == "jamaat_rename":
            g.before = con.execute("SELECT name, email FROM jamaats WHERE id=?", (va.get("jid"),)).fetchone()
    except Exception:
        g.before = None


def _change_detail(ep, resp):
    f, va, b = request.form, request.view_args or {}, g.get("before")
    if ep == "subscriber_new":
        m = re.search(r"/subscribers/(\d+)", resp.headers.get("Location", ""))
        return f"ID {m.group(1) if m else '?'}: {_short(f.get('name'))}, {_short(f.get('jamaat_name'))}, {_short(f.get('mobile'))}"
    if ep == "subscriber_edit":
        out = []
        if b:
            for k in ("name", "local_id", "father_name", "address", "mobile", "mobile2", "mobile3", "email", "notes"):
                old, new = (b[k] or ""), f.get(k, "").strip()
                if k in ("name", "father_name"):
                    new = tidy_name(new)
                if old != new:
                    out.append(f"{k}: '{_short(old)}' → '{_short(new)}'")
            if "jamaat_name" in f and (b["jamaat"] or "") != f.get("jamaat_name", "").strip():
                out.append(f"jamaat: '{_short(b['jamaat'])}' → '{_short(f.get('jamaat_name'))}'")
            for k in ("by_hand", "active"):
                if bool(b[k]) != bool(f.get(k)):
                    out.append(f"{k}: {int(bool(b[k]))} → {int(bool(f.get(k)))}")
        return f"ID {va.get('sid')}: " + ("; ".join(out) or "saved without any change")
    if ep == "payment_new":
        return (f"subscriber ID {va.get('sid')}: ৳{f.get('amount')}, paid {f.get('paid_date')}, valid until "
                f"{f.get('expiry_date')}, receipt {_short(f.get('receipt_no'))}")
    if ep == "payment_edit":
        old = f"was ৳{b['amount']:g}, valid until {b['expiry_date']}" if b else ""
        return (f"payment {va.get('pid')}" + (f" (subscriber {b['subscriber_id']})" if b else "") +
                f": now ৳{f.get('amount')}, paid {f.get('paid_date')}, valid until {f.get('expiry_date')}; {old}")
    if ep == "payment_delete":
        return (f"payment {va.get('pid')}: subscriber {b['subscriber_id']}, ৳{b['amount']:g}, paid {b['paid_date']}, "
                f"valid until {b['expiry_date']}, receipt {_short(b['receipt_no'])}") if b else f"payment {va.get('pid')}"
    if ep == "pending_decide":
        return f"request {va.get('rid')}: {f.get('action')}"
    if ep == "import_confirm":
        return f"kind: {va.get('kind')}"
    if ep == "users_page":
        return f"user '{_short(f.get('username'))}', role {f.get('role')}"
    if ep in ("user_password", "user_signout", "user_delete", "user_unlock"):
        return f"user '{b['username'] if b else va.get('uid')}'"
    if ep == "jamaats_page":
        return _short(f.get("name"))
    if ep == "jamaat_rename" and b:
        return f"'{_short(b['name'])}' → '{_short(f.get('name'))}'; e-mail: '{_short(b['email'])}' → '{_short(f.get('email'))}'"
    if ep == "subscriber_email":
        return f"subscriber ID {va.get('sid')}"
    if ep == "feedback_page":
        return f"{f.get('kind')}: {_short(f.get('subject'), 80)}"
    if ep == "feedback_reply":
        return f"feedback {va.get('fid')}: status {f.get('status')}"
    return ""


@app.after_request
def log_changes(resp):
    try:
        ep = request.endpoint
        if (request.method == "POST" and ep in CHANGE_LABELS and g.get("user") is not None
                and resp.status_code in (301, 302, 303, 307, 308)
                and not any(c == "danger" for c, _ in session.get("_flashes", []))):
            label = g.get("log_label") or CHANGE_LABELS[ep]
            if ep in ("payment_edit", "payment_delete") and g.user["role"] == "manager":
                label = "Requested payment " + ("edit" if ep == "payment_edit" else "delete")
            log_activity(label, _change_detail(ep, resp))
    except Exception:
        pass
    return resp


def _log_range():
    """(first day shown on screen) = 3 months back."""
    return add_months(today(), -3).isoformat()


@app.route("/activity")
@superadmin_required
def activity_page():
    con = db.get_db()
    cutoff = _log_range()
    f_user = request.args.get("user", "").strip()
    kind = request.args.get("kind", "all")
    d_from = request.args.get("from", "").strip()
    d_to = request.args.get("to", "").strip()
    if not parse_date(d_from) or d_from < cutoff:
        d_from = cutoff
    if not parse_date(d_to):
        d_to = ""
    # --- user-wise summary (last 3 months)
    summ = {r["username"]: r for r in con.execute(
        """SELECT username,
                  SUM(CASE WHEN action='Login' THEN 1 ELSE 0 END) AS logins,
                  SUM(CASE WHEN action='Failed login' THEN 1 ELSE 0 END) AS fails,
                  SUM(CASE WHEN action NOT IN ('Login','Failed login','Logout') THEN 1 ELSE 0 END) AS changes,
                  MAX(CASE WHEN action='Login' THEN ts END) AS last_login,
                  MAX(CASE WHEN action NOT IN ('Login','Failed login','Logout') THEN ts END) AS last_change
           FROM activity_log WHERE ts >= ? GROUP BY username""", (cutoff,)).fetchall()}
    users = con.execute("""SELECT u.id, u.username, u.role, u.session_token, u.last_seen, j.name AS jamaat
                           FROM users u LEFT JOIN jamaats j ON j.id=u.jamaat_id
                           ORDER BY u.role, lower(u.username)""").fetchall()
    rows = []
    for u in users:
        s = summ.get(u["username"])
        ago = _seen_ago(u["last_seen"])
        rows.append(dict(username=u["username"], role=u["role"], jamaat=u["jamaat"],
                         online=bool(u["session_token"] and ago is not None and ago <= IDLE_MINUTES),
                         last_seen=u["last_seen"], logins=int(s["logins"]) if s else 0,
                         fails=int(s["fails"]) if s else 0, changes=int(s["changes"]) if s else 0,
                         last_login=s["last_login"] if s else None, last_change=s["last_change"] if s else None))
    # --- detailed list
    w, a = ["ts >= ?"], [d_from]
    if d_to:
        w.append("ts <= ?")
        a.append(d_to + " 23:59:59")
    if f_user:
        w.append("username = ?")
        a.append(f_user)
    if kind == "access":
        w.append("action IN ('Login','Failed login','Logout')")
    elif kind == "change":
        w.append("action NOT IN ('Login','Failed login','Logout')")
    where = " WHERE " + " AND ".join(w)
    total = con.execute(f"SELECT COUNT(*) FROM activity_log{where}", a).fetchone()[0]
    page = max(1, int(request.args.get("page", 1) or 1)) if str(request.args.get("page", "1")).isdigit() else 1
    per = 100
    log = con.execute(f"SELECT * FROM activity_log{where} ORDER BY id DESC LIMIT {per} OFFSET {(page - 1) * per}",
                      a).fetchall()
    older = con.execute("SELECT COUNT(*) FROM activity_log WHERE ts < ?", (cutoff,)).fetchone()[0]
    all_total = con.execute("SELECT COUNT(*) FROM activity_log").fetchone()[0]
    return render_template("activity.html", rows=rows, log=log, total=total, page=page, pages=max(1, math.ceil(total / per)),
                           f_user=f_user, kind=kind, d_from=d_from, d_to=d_to, qs={'from': d_from, 'to': d_to}, cutoff=cutoff, older=older,
                           all_total=all_total, usernames=[u["username"] for u in users], idle=IDLE_MINUTES)


@app.route("/activity/download")
@superadmin_required
def activity_download():
    """Every log line ever written (optionally between two dates) as an Excel file."""
    d_from, d_to = request.args.get("from", ""), request.args.get("to", "")
    w, a = [], []
    if parse_date(d_from):
        w.append("ts >= ?")
        a.append(d_from)
    if parse_date(d_to):
        w.append("ts <= ?")
        a.append(d_to + " 23:59:59")
    where = (" WHERE " + " AND ".join(w)) if w else ""
    rows = db.get_db().execute(
        f"SELECT ts, username, role, action, detail, ip FROM activity_log{where} ORDER BY id", a).fetchall()
    log_activity("Downloaded activity log", f"{len(rows)} lines")
    return xlsx_response("Activity log", ["Date & time (BD)", "User", "Role", "Action", "Details", "IP address"],
                         [list(r) for r in rows], f"activity_log_{today().isoformat()}")


# ================================================================== suggestions & problems
FEEDBACK_KINDS = ("Suggestion", "Problem", "Question")
FEEDBACK_STATUS = ("New", "Seen", "In progress", "Resolved")


def _bg_mail(kind, to, subject, text, html=None, by="", attachments=None):
    """Send one e-mail in the background and note the result in the e-mail log (never raises)."""
    def run():
        con = None
        err = None
        try:
            mailer.send_mail(to, subject, text, html, attachments=attachments)
        except Exception as e:
            err = str(e)[:300]
        try:
            con = db.connect()
            con.execute("INSERT INTO email_log(ts,kind,recipient,subject,ok,error,by_user) VALUES (?,?,?,?,?,?,?)",
                        (now_bd().strftime("%Y-%m-%d %H:%M:%S"), kind, ", ".join([to] if isinstance(to, str) else to)[:300],
                         subject[:200], 0 if err else 1, err, by))
            con.commit()
        except Exception:
            pass
        finally:
            if con is not None:
                try:
                    con.close()
                except Exception:
                    pass
    threading.Thread(target=run, daemon=True).start()


@app.route("/feedback", methods=["GET", "POST"])
@login_required
def feedback_page():
    con = db.get_db()
    if request.method == "POST":
        kind = request.form.get("kind", "")
        subject = " ".join(request.form.get("subject", "").split())[:150]
        message = request.form.get("message", "").strip()[:4000]
        if kind not in FEEDBACK_KINDS or not subject or not message:
            flash("Choose the type, and write a subject and your message.", "danger")
            return redirect(url_for("feedback_page"))
        con.execute("""INSERT INTO feedback(created_at,user_id,username,jamaat,kind,subject,message,status)
                       VALUES (?,?,?,?,?,?,?,'New')""",
                    (now_bd().strftime("%Y-%m-%d %H:%M:%S"), g.user["id"], g.user["username"],
                     g.user["jamaat"] or "Central office", kind, subject, message))
        con.commit()
        link = request.host_url.rstrip("/") + url_for("feedback_page")
        body = (f"New {kind.lower()} from {g.user['username']} ({g.user['jamaat'] or 'Central office'}, "
                f"{g.user['role']}) — {now_bd():%d-%m-%Y %H:%M}\n\nSubject: {subject}\n\n{message}\n\n"
                f"Read and answer it here (Admin login): {link}\n")
        _bg_mail("feedback", mailer.admin_address(), f"[The Ahmadi site] {kind}: {subject}", body,
                 by=g.user["username"])
        flash("Thank you. Your message was sent to the Admin. The answer will appear on this page.", "success")
        return redirect(url_for("feedback_page"))
    st = request.args.get("status", "")
    if is_superadmin():
        w, a = [], []
        if st in FEEDBACK_STATUS:
            w.append("status=?")
            a.append(st)
        items = con.execute("SELECT * FROM feedback" + ((" WHERE " + " AND ".join(w)) if w else "") +
                            " ORDER BY id DESC LIMIT 300", a).fetchall()
    else:
        items = con.execute("SELECT * FROM feedback WHERE user_id=? ORDER BY id DESC LIMIT 100",
                            (g.user["id"],)).fetchall()
    return render_template("feedback.html", items=items, kinds=FEEDBACK_KINDS, statuses=FEEDBACK_STATUS, st=st,
                           mail_ok=mailer.configured())


@app.route("/feedback/<int:fid>/reply", methods=["POST"])
@superadmin_required
def feedback_reply(fid):
    con = db.get_db()
    status = request.form.get("status", "Seen")
    reply = request.form.get("reply", "").strip()[:4000]
    if status not in FEEDBACK_STATUS or not con.execute("SELECT 1 FROM feedback WHERE id=?", (fid,)).fetchone():
        abort(400)
    if reply:
        con.execute("UPDATE feedback SET status=?, reply=?, replied_at=?, replied_by=? WHERE id=?",
                    (status, reply, now_bd().strftime("%Y-%m-%d %H:%M:%S"), g.user["username"], fid))
    else:
        con.execute("UPDATE feedback SET status=? WHERE id=?", (status, fid))
    con.commit()
    flash("Saved.", "success")
    return redirect(url_for("feedback_page", status=request.form.get("back_status", "")))


# ================================================================== e-mail: validity & payment status
EMAIL_SIGNOFF = "The Ahmadi — Ahmadiyya Muslim Jama'at Bangladesh"


def _status_words(r):
    exp = (r["expiry"] or "")[:10]
    if not r["active"]:
        return "Inactive"
    if not exp:
        return "No payment recorded"
    return (f"Valid until {dmy(exp)}" if r["status"] == "Valid" else f"Expired on {dmy(exp)}")


def _renew_amount(r):
    """Money needed to be valid up to the end of the running financial year (blank when already valid)."""
    if r["status"] not in ("Expired", "No payment"):
        return ""
    for o in pay_options(r["expiry"]):
        if o["key"] in ("B", "C"):
            return o["amount"]
    return ""


MAIL_TITLE = "The Ahmadi - \u09aa\u09be\u0995\u09cd\u09b7\u09bf\u0995 \u0986\u09b9\u09ae\u09a6\u09c0"


def subscriber_mail(con, sid):
    r = con.execute("SELECT * FROM v_subscribers WHERE id=?", (sid,)).fetchone()
    last = con.execute("SELECT paid_date, expiry_date FROM payments WHERE subscriber_id=? "
                       "ORDER BY paid_date DESC, id DESC LIMIT 1", (sid,)).fetchone()
    opts = pay_options(r["expiry"])
    lines = [MAIL_TITLE, "=" * len(MAIL_TITLE), "", f"Assalamu Alaikum {r['name']},", "",
             "Your subscription status for the fortnightly magazine:", "",
             f"  Subscriber ID : {r['id']}" + (f"   (Local ID {r['local_id']})" if r["local_id"] else ""),
             f"  Jama'at       : {r['jamaat'] or '-'}",
             f"  Status        : {_status_words(r)}"]
    if last:
        lines += [f"  Last payment  : {dmy(last['paid_date'])}   (valid until {dmy(last['expiry_date'])})"]
    else:
        lines += ["  Last payment  : no payment recorded"]
    pay_lines = []
    if r["active"] and r["status"] in ("Expired", "No payment", "Valid"):
        for o in opts:
            if o["key"] in ("B", "D"):
                pay_lines.append(f"  Tk {o['amount']:,.0f}  \u2192  valid until {dmy(o['until'])}")
        if r["status"] in ("Expired", "No payment"):
            pay_lines.insert(0, f"  Tk {FEE_PER_YEAR}  \u2192  one year ({ISSUES_PER_YEAR} issues)")
    if pay_lines:
        lines += ["", "To renew, you may pay:" if r["status"] != "Valid" else "To extend your subscription:"] + pay_lines
        lines += ["", "Please pay through your local Jama'at office."]
    lines += ["", "Jazakumullah Khairan.", EMAIL_SIGNOFF]
    text = "\n".join(lines)
    e = escape
    colour = "#14532d" if r["status"] == "Valid" else "#b3261e"
    lastrow = (f"<tr><td>Last payment</td><td>{e(dmy(last['paid_date']))} (valid until {e(dmy(last['expiry_date']))})</td></tr>"
               if last else "<tr><td>Last payment</td><td>no payment recorded</td></tr>")
    html = (f"<div style='font-family:Arial,sans-serif;font-size:15px;color:#222'>"
            f"<h2 style='margin:0 0 4px;color:#14532d'>{e(MAIL_TITLE)}</h2><hr style='border:0;border-top:2px solid #14532d;margin:0 0 12px'>"
            f"<p>Assalamu Alaikum <b>{e(r['name'])}</b>,</p>"
            f"<p>Your subscription status for the fortnightly magazine:</p>"
            f"<table cellpadding='5' style='border-collapse:collapse'><tr><td>Subscriber ID</td><td><b>{r['id']}</b>"
            f"{(' (Local ID ' + e(r['local_id']) + ')') if r['local_id'] else ''}</td></tr>"
            f"<tr><td>Jama'at</td><td>{e(r['jamaat'] or '-')}</td></tr>"
            f"<tr><td>Status</td><td><b style='color:{colour}'>{e(_status_words(r))}</b></td></tr>{lastrow}</table>"
            + (("<p><b>To renew / extend you may pay</b></p><ul>" + "".join(f"<li>{e(x.strip())}</li>" for x in pay_lines) + "</ul>"
                "<p>Please pay through your local Jama'at office.</p>") if pay_lines else "")
            + f"<p>Jazakumullah Khairan.<br>{e(EMAIL_SIGNOFF)}</p></div>")
    return f"{MAIL_TITLE} \u2014 your subscription status (ID {r['id']})", text, html, r


def wa_number(raw):
    """WhatsApp number in international form (digits only), or None.  01711-646373 -> 8801711646373."""
    raw = (raw or "").strip()
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+") or raw.startswith("00"):
        digits = digits[2:] if raw.startswith("00") else digits
        return digits if 8 <= len(digits) <= 15 else None
    if len(digits) == 11 and digits.startswith("01"):
        return "88" + digits
    if len(digits) == 13 and digits.startswith("8801"):
        return digits
    if len(digits) == 10 and digits.startswith("1"):
        return "880" + digits
    return None


def wa_message(con, sid):
    """WhatsApp text for one subscriber (same facts as the e-mail, bold heading)."""
    _, text, _, r = subscriber_mail(con, sid)
    lines = text.split("\n")
    body = "\n".join(lines[2:]).lstrip("\n")
    return f"*{MAIL_TITLE}*\n\n" + body, r


def wa_links(con, sid):
    """[(label, url)] - one WhatsApp link per mobile number the subscriber has."""
    msg, r = wa_message(con, sid)
    out = []
    for i, k in enumerate(("mobile", "mobile2", "mobile3"), 1):
        n = wa_number(r[k])
        if n:
            out.append((f"{r[k]}" if i > 1 or r["mobile2"] or r["mobile3"] else "", f"https://wa.me/{n}?text=" + urllib.parse.quote(msg)))
    return out


@app.route("/whatsapp")
@login_required
def whatsapp_page():
    """List of subscribers with a one-click WhatsApp button each (the message is ready, the officer presses Send)."""
    con = db.get_db()
    jam = jam_filter_value()
    status = request.args.get("status", "Expired")
    q = request.args.get("q", "").strip()
    where, args = [], []
    scope(where, args)
    if jam == "none":
        where.append("jamaat_id IS NULL")
    elif jam and is_admin():
        where.append("jamaat_id=?")
        args.append(jam)
    if status in ("Expired", "Valid", "No payment"):
        where.append("status=?")
        args.append(status)
    where.append("active=1")
    if q:
        where.append("(name LIKE ? OR CAST(id AS TEXT)=? OR mobile LIKE ?)")
        args += [f"%{q}%", q, f"%{q}%"]
    ws = " WHERE " + " AND ".join(where)
    total = con.execute(f"SELECT COUNT(*) FROM v_subscribers{ws}", args).fetchone()[0]
    per = request.args.get("per", "")
    per = int(per) if per in ROWS_CHOICES else int(session.get("per_page", PER_PAGE))
    if str(per) not in ROWS_CHOICES:
        per = 50
    session["per_page"] = per
    pages = max(1, -(-total // per))
    try:
        page = min(max(1, int(request.args.get("page", 1))), pages)
    except ValueError:
        page = 1
    rows = con.execute(f"SELECT * FROM v_subscribers{ws} ORDER BY jamaat, lower(name), id LIMIT ? OFFSET ?",
                       args + [per, (page - 1) * per]).fetchall()
    items = [{"r": r, "links": wa_links(con, r["id"])} for r in rows]
    return render_template("whatsapp.html", items=items, total=total, page=page, pages=pages, per=per, rows_choices=ROWS_CHOICES,
                           status=status, q=q, jam=jam, jamaats=jamaat_list())


def jamaat_mail(con, jid, only_expired=False):
    """(subject, text, html, xlsx_bytes, count) for one Jama'at, or None when nothing to send."""
    j = con.execute("SELECT name FROM jamaats WHERE id=?", (jid,)).fetchone()
    subs = con.execute("SELECT * FROM v_subscribers WHERE jamaat_id=? ORDER BY "
                       "CASE WHEN local_id IS NULL OR local_id='' THEN 1 ELSE 0 END, lower(name), id", (jid,)).fetchall()
    if only_expired:
        subs = [s for s in subs if s["status"] in ("Expired", "No payment") and s["active"]]
    if not subs:
        return None
    nvalid = sum(1 for s in subs if s["status"] == "Valid")
    nexp = sum(1 for s in subs if s["status"] == "Expired")
    head = ["ID", "Local ID", "Name", "Mobile", "Status", "Valid until", "To pay to renew (Tk)"]
    data = [[s["id"], s["local_id"] or "", s["name"], s["mobile"] or "", s["status"],
             dmy((s["expiry"] or "")[:10]) if s["expiry"] else "", _renew_amount(s)] for s in subs]
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Subscribers"
    ws.append(head)
    for c in ws[1]:
        c.font = Font(bold=True)
    for r in data:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    kind = "expired subscribers" if only_expired else "subscribers"
    subject = f"{MAIL_TITLE} \u2014 {j['name']} Jama'at: {kind} and payment status ({today():%d-%m-%Y})"
    text = (f"{MAIL_TITLE}\n\nAssalamu Alaikum,\n\nHere is the subscription and payment status of the {kind} of {j['name']} Jama'at "
            f"({len(subs)} listed: {nvalid} valid, {nexp} expired). The same list is attached as an Excel file.\n\n"
            + "\n".join(f"{r[0]:>6}  {r[2][:28]:<28} {r[4]:<11} {r[5]:<11}"
                        + (f"  renew {r[6]:,.0f}" if r[6] != "" else "") for r in data)
            + f"\n\nJazakumullah Khairan.\n{EMAIL_SIGNOFF}")
    e = escape
    body = "".join(
        f"<tr><td>{r[0]}</td><td>{e(r[1])}</td><td>{e(r[2])}</td><td>{e(r[3])}</td>"
        f"<td style='color:{'#14532d' if r[4] == 'Valid' else '#b3261e'}'>{e(r[4])}</td><td>{e(r[5])}</td>"
        f"<td style='text-align:right'>{(f'{r[6]:,.0f}' if r[6] != '' else '')}</td></tr>"
        for r in data)
    html = (f"<div style='font-family:Arial,sans-serif;font-size:14px;color:#222'>"
            f"<h2 style='margin:0 0 4px;color:#14532d'>{e(MAIL_TITLE)}</h2><hr style='border:0;border-top:2px solid #14532d;margin:0 0 12px'>"
            f"<p>Assalamu Alaikum,</p>"
            f"<p>Subscription and payment status of the {e(kind)} of <b>{e(j['name'])}</b> Jama'at — {len(subs)} listed "
            f"({nvalid} valid, {nexp} expired). The same list is attached as Excel.</p>"
            f"<table cellpadding='4' border='1' style='border-collapse:collapse;font-size:13px'><tr>"
            + "".join(f"<th>{e(h)}</th>" for h in head) + f"</tr>{body}</table>"
            f"<p>Jazakumullah Khairan.<br>{e(EMAIL_SIGNOFF)}</p></div>")
    return subject, text, html, buf.getvalue(), len(subs)


EMAIL_JOB = {"running": False, "total": 0, "done": 0, "ok": 0, "failed": 0, "errors": [], "started": "",
             "finished": "", "label": ""}
_job_lock = threading.Lock()


def _email_job(opts, by):
    """Runs in a background thread: builds and sends every message, one by one."""
    con = db.connect()
    admin = mailer.admin_address()
    test = opts["test"]
    try:
        tasks = []
        if opts["send_jamaat"]:
            for j in con.execute("SELECT id, name, email FROM jamaats ORDER BY lower(name)").fetchall():
                if j["id"] not in opts["jamaat_ids"]:
                    continue
                addrs, _ = mailer.split_addresses(j["email"])
                if addrs or test:
                    tasks.append(("jamaat", j["id"], addrs))
        if opts["send_subs"]:
            lim = add_months(today(), 0) + timedelta(days=60)
            for s in con.execute("SELECT id, email, status, expiry FROM v_subscribers WHERE active=1 "
                                 "ORDER BY id").fetchall():
                addrs, _ = mailer.split_addresses(s["email"])
                if not addrs:
                    continue
                ex = parse_date((s["expiry"] or "")[:10])
                if opts["subs_mode"] == "selected":
                    if s["id"] not in opts["sub_ids"]:
                        continue
                elif opts["subs_filter"] == "expired" and s["status"] not in ("Expired", "No payment"):
                    continue
                elif opts["subs_filter"] == "due" and not (s["status"] in ("Expired", "No payment") or (ex and ex <= lim)):
                    continue
                tasks.append(("sub", s["id"], addrs))
        if test:                                  # one sample of each kind, to the Admin's own mailbox
            seen, short = set(), []
            for t in tasks:
                if t[0] not in seen:
                    seen.add(t[0])
                    short.append(t)
            tasks = short
        EMAIL_JOB.update(total=len(tasks))
        for kind, rid, addrs in tasks:
            to = [admin] if test else addrs
            subj = kind
            try:
                if kind == "jamaat":
                    m = jamaat_mail(con, rid, opts["jamaat_filter"] == "expired")
                    if m is None:
                        EMAIL_JOB["total"] -= 1
                        continue
                    subj, text, html, xl, _n = m
                    att = [(f"subscribers_{today():%Y-%m-%d}.xlsx", xl,
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")]
                else:
                    subj, text, html, _r = subscriber_mail(con, rid)
                    att = None
                if test:
                    subj = "[TEST] " + subj
                mailer.send_mail(to, subj, text, html, attachments=att)
                err = None
            except Exception as e:
                err = str(e)[:300]
            con.execute("INSERT INTO email_log(ts,kind,recipient,subject,ok,error,by_user,subscriber_id) VALUES (?,?,?,?,?,?,?,?)",
                        (now_bd().strftime("%Y-%m-%d %H:%M:%S"), ("test-" if test else "") + kind,
                         ", ".join(to)[:300], subj[:200], 0 if err else 1, err, by,
                         rid if kind == "sub" and not test else None))
            con.commit()
            EMAIL_JOB["done"] += 1
            if err:
                EMAIL_JOB["failed"] += 1
                if len(EMAIL_JOB["errors"]) < 15:
                    EMAIL_JOB["errors"].append(f"{', '.join(to)[:60]}: {err}")
            else:
                EMAIL_JOB["ok"] += 1
            time.sleep(0.4)                          # gentle on Gmail's sending speed limit
        _write_log(con, "E-mails finished", f"{EMAIL_JOB['ok']} sent, {EMAIL_JOB['failed']} failed"
                   + (" (test)" if test else ""), None, by, "system", "")
        con.commit()
    except Exception as e:
        EMAIL_JOB["errors"].append(f"Stopped: {e}")
    finally:
        EMAIL_JOB.update(running=False, finished=now_bd().strftime("%H:%M:%S"))
        try:
            con.close()
        except Exception:
            pass


@app.route("/emails")
@admin_required
def emails_page():
    con = db.get_db()
    stats = {}
    for r in con.execute("SELECT jamaat_id, email, status, active FROM v_subscribers").fetchall():
        d = stats.setdefault(r["jamaat_id"], dict(n=0, mail=0, valid=0, expired=0))
        d["n"] += 1
        d["mail"] += 1 if mailer.split_addresses(r["email"])[0] and r["active"] else 0
        d["valid"] += 1 if r["status"] == "Valid" else 0
        d["expired"] += 1 if r["status"] == "Expired" else 0
    rows = []
    for j in con.execute("SELECT id, name, email FROM jamaats ORDER BY lower(name)").fetchall():
        d = stats.get(j["id"], dict(n=0, mail=0, valid=0, expired=0))
        good, bad = mailer.split_addresses(j["email"])
        rows.append(dict(id=j["id"], name=j["name"], email=", ".join(good), bad=bad, **d))
    log = con.execute("SELECT * FROM email_log ORDER BY id DESC LIMIT 40").fetchall()
    subs = [r for r in con.execute("SELECT id, local_id, name, jamaat, email, status, active FROM v_subscribers "
                                   "WHERE active=1 ORDER BY lower(jamaat), lower(name), id").fetchall()
            if mailer.split_addresses(r["email"])[0]]
    return render_template("emails.html", rows=rows, subs=subs, log=log, mail_ok=mailer.configured(), job=EMAIL_JOB,
                           admin_mail=mailer.admin_address(),
                           n_j=sum(1 for r in rows if r["email"] and r["n"]), n_s=sum(r["mail"] for r in rows))


@app.route("/emails/send", methods=["POST"])
@admin_required
def emails_send():
    f = request.form
    def ids(name):
        return {int(x) for x in f.getlist(name) if x.isdigit()}
    opts = dict(send_jamaat=bool(f.get("send_jamaat")), send_subs=bool(f.get("send_subs")),
                jamaat_ids=ids("jamaat_ids"), sub_ids=ids("sub_ids"),
                subs_mode="selected" if f.get("subs_mode") == "selected" else "filter",
                jamaat_filter="expired" if f.get("jamaat_filter") == "expired" else "all",
                subs_filter=f.get("subs_filter") if f.get("subs_filter") in ("all", "expired", "due") else "all",
                test=bool(f.get("test")))
    if not mailer.configured():
        flash("E-mail is not set up yet (see the Gmail steps in the guide).", "danger")
    elif not (opts["send_jamaat"] or opts["send_subs"]):
        flash("Tick at least one: Jama'at lists or subscribers' own messages.", "danger")
    elif opts["send_jamaat"] and not opts["jamaat_ids"] and not opts["send_subs"]:
        flash("Tick at least one Jama'at in the table below.", "danger")
    elif opts["send_subs"] and opts["subs_mode"] == "selected" and not opts["sub_ids"] and not opts["send_jamaat"]:
        flash("Tick at least one subscriber in the list.", "danger")
    else:
        with _job_lock:
            if EMAIL_JOB["running"]:
                flash("Sending is already running. Please wait until it finishes.", "warning")
                return redirect(url_for("emails_page"))
            EMAIL_JOB.update(running=True, total=0, done=0, ok=0, failed=0, errors=[],
                             started=now_bd().strftime("%H:%M:%S"), finished="",
                             label="TEST to " + mailer.admin_address() if opts["test"] else "real sending")
        threading.Thread(target=_email_job, args=(opts, g.user["username"]), daemon=True).start()
        flash("Sending started. You can watch the progress below.", "success")
    return redirect(url_for("emails_page"))


@app.route("/emails/status")
@admin_required
def emails_status():
    return Response(json.dumps(EMAIL_JOB), mimetype="application/json")


@app.route("/subscribers/<int:sid>/email", methods=["POST"])
@login_required
def subscriber_email(sid):
    s = load_sub(sid)                                # also checks that this user may see the subscriber
    addrs, _ = mailer.split_addresses(s["email"])
    if not addrs:
        flash("This subscriber has no valid e-mail address. Add it with Edit.", "danger")
    elif not mailer.configured():
        flash("E-mail is not set up yet.", "danger")
    else:
        con = db.get_db()
        subj, text, html, _r = subscriber_mail(con, sid)
        err = None
        try:
            mailer.send_mail(addrs, subj, text, html)
        except mailer.MailError as e:
            err = str(e)[:300]
        con.execute("INSERT INTO email_log(ts,kind,recipient,subject,ok,error,by_user,subscriber_id) VALUES (?,?,?,?,?,?,?,?)",
                    (now_bd().strftime("%Y-%m-%d %H:%M:%S"), "subscriber", ", ".join(addrs)[:300], subj[:200],
                     0 if err else 1, err, g.user["username"], sid))
        con.commit()
        flash(f"Status e-mail sent to {', '.join(addrs)}." if not err else f"Could not send: {err}",
              "success" if not err else "danger")
        if err:
            return redirect(url_for("subscriber_view", sid=sid))
    return redirect(url_for("subscriber_view", sid=sid))


# ---------------------------------------------------------------- backup (Google Drive + download)
@app.route("/backup")
@superadmin_required
def backup_page():
    return render_template("backup.html", st=gdrive_backup.status())


@app.route("/backup/run", methods=["POST"])
@superadmin_required
def backup_run():
    ok, msg = gdrive_backup.run_backup()
    flash(msg, "success" if ok else "danger")
    return redirect(url_for("backup_page"))


@app.route("/backup/download")
@superadmin_required
def backup_download():
    data, name, _ = gdrive_backup.build_zip()
    return Response(data, mimetype="application/zip",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.cli.command("export-sqlite")
@click.argument("sqlite_file", type=click.Path())
def cli_export(sqlite_file):
    """Copy everything from the online PostgreSQL database into a SQLite file (to work on one PC only)."""
    if not db.IS_PG:
        raise click.ClickException("Set DATABASE_URL to the PostgreSQL address first.")
    if os.path.exists(sqlite_file):
        raise click.ClickException(f"{sqlite_file} already exists - choose a new file name.")
    src = db.connect()
    for table, n in gdrive_backup.copy_to_sqlite(src, sqlite_file).items():
        click.echo(f"{table}: {n} rows copied")
    click.echo(f"Done. Copy {sqlite_file} to subscribers.db to use it on this PC.")


@app.cli.command("migrate-sqlite")
@click.argument("sqlite_file", type=click.Path(exists=True))
@click.option("--force", is_flag=True, help="Wipe the PostgreSQL data first.")
def cli_migrate(sqlite_file, force):
    """Copy everything (subscribers, payments, users) from the old SQLite file into PostgreSQL."""
    if not db.IS_PG:
        raise click.ClickException("Set DATABASE_URL to the PostgreSQL address first.")
    db.init_db()
    src = db.connect(sqlite_file)
    dst = db.connect()
    if dst.execute("SELECT COUNT(*) AS n FROM subscribers").fetchone()["n"] and not force:
        raise click.ClickException("PostgreSQL already has subscribers. Use --force to wipe and copy again.")
    if force:
        for t in ("email_log", "feedback", "activity_log", "payments", "subscribers", "users", "jamaats"):
            dst.execute(f"DELETE FROM {t}")
    for table, cols in gdrive_backup.TABLES:
        try:                                         # older files may lack newer tables / columns
            have = {r[1] for r in src.execute(f"PRAGMA table_info({table})").fetchall()}
        except Exception:
            have = set()
        cols = ",".join(c for c in cols.split(",") if c in have)
        if not cols:
            click.echo(f"{table}: not in the old file, skipped")
            continue
        data = [tuple(r) for r in src.execute(f"SELECT {cols} FROM {table} ORDER BY id")]
        if data:
            dst.executemany(f"INSERT INTO {table}({cols}) VALUES ({','.join('?' * len(data[0]))})", data)
        click.echo(f"{table}: {len(data)} rows copied", nl=True)
    db.sync_sequences(dst)
    dst.commit()
    click.echo("Done.")


if __name__ == "__main__":
    db.init_db()
    app.run(debug=True)
