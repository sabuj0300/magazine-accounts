import os
import re
import sqlite3
from flask import g

# Online (Render): set DATABASE_URL to the PostgreSQL address.  Office PC: leave it unset -> SQLite file.
DATABASE_URL = (os.environ.get("DATABASE_URL") or "").strip()
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
IS_PG = DATABASE_URL.startswith("postgresql://")

DB_PATH = os.environ.get(
    "SUBS_DB", os.path.join(os.path.dirname(os.path.abspath(__file__)), "subscribers.db")
)

SCHEMA_TABLES = """
CREATE TABLE IF NOT EXISTS jamaats (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    email TEXT                            -- the Jama'at's own e-mail address(es), comma separated
);

-- role 'admin' = central office (sees everything)
-- role 'jamaat' = local Jama'at user (sees / edits only members of jamaat_id)
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin',
    jamaat_id INTEGER REFERENCES jamaats(id),
    session_token TEXT,
    device_id TEXT,
    last_seen TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0,
    last_fail TEXT,
    locked_until TEXT
);

-- id is the central subscriber ID (kept from the old Access database)
-- local_id is the member number used inside the local Jama'at
CREATE TABLE IF NOT EXISTS subscribers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    local_id TEXT,
    name TEXT NOT NULL,
    father_name TEXT,
    jamaat_id INTEGER REFERENCES jamaats(id),
    address TEXT,
    mobile TEXT,
    mobile2 TEXT,
    mobile3 TEXT,
    email TEXT,
    by_hand INTEGER NOT NULL DEFAULT 0,   -- 1 = copy delivered by hand, 0 = by post
    active INTEGER NOT NULL DEFAULT 1,
    notes TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    receipt_no TEXT,
    book_no TEXT,
    paid_date TEXT NOT NULL,              -- YYYY-MM-DD
    amount REAL NOT NULL,
    expiry_date TEXT NOT NULL,            -- subscription valid until (YYYY-MM-DD)
    note TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS app_meta (
    k TEXT PRIMARY KEY,
    v TEXT
);

-- who did what (kept for ever; the screen shows the last 3 months, everything can be downloaded)
CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    user_id INTEGER,
    username TEXT,
    role TEXT,
    action TEXT NOT NULL,
    detail TEXT,
    ip TEXT
);
CREATE INDEX IF NOT EXISTS ix_log_ts ON activity_log(ts);

-- suggestions and problems written by users; only the central Admin reads all and answers
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    user_id INTEGER,
    username TEXT,
    jamaat TEXT,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    message TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'New',
    reply TEXT,
    replied_at TEXT,
    replied_by TEXT
);

-- every e-mail the program tried to send
CREATE TABLE IF NOT EXISTS email_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    kind TEXT,
    recipient TEXT,
    subject TEXT,
    ok INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    by_user TEXT,
    subscriber_id INTEGER
);

-- changes to payments that a Manager asks for; the Admin or the Author approves or rejects them
CREATE TABLE IF NOT EXISTS change_requests (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    user_id INTEGER,
    username TEXT,
    kind TEXT NOT NULL,
    payment_id INTEGER,
    subscriber_id INTEGER,
    old_json TEXT,
    new_json TEXT,
    status TEXT NOT NULL DEFAULT 'Pending',
    decided_by TEXT,
    decided_at TEXT,
    note TEXT
);

CREATE INDEX IF NOT EXISTS ix_pay_sub ON payments(subscriber_id);
CREATE INDEX IF NOT EXISTS ix_pay_date ON payments(paid_date);
CREATE INDEX IF NOT EXISTS ix_sub_jamaat ON subscribers(jamaat_id);
"""

SCHEMA_VIEW = """
DROP VIEW IF EXISTS v_subscribers;
CREATE VIEW v_subscribers AS
SELECT *,
  CASE
    WHEN active = 0 THEN 'Inactive'
    WHEN expiry IS NULL THEN 'No payment'
    WHEN expiry < date('now','localtime') THEN 'Expired'
    ELSE 'Valid'
  END AS status
FROM (
  SELECT s.id, s.local_id, s.name, s.father_name, s.jamaat_id, j.name AS jamaat, s.address,
         s.mobile, s.mobile2, s.mobile3, s.email, s.by_hand, s.active, s.notes,
         (SELECT MAX(expiry_date) FROM payments p WHERE p.subscriber_id = s.id) AS expiry,
         (SELECT COALESCE(SUM(amount),0) FROM payments p WHERE p.subscriber_id = s.id) AS total_paid,
         (SELECT COUNT(*) FROM payments p WHERE p.subscriber_id = s.id) AS payment_count
  FROM subscribers s LEFT JOIN jamaats j ON j.id = s.jamaat_id
);
"""


PG_TABLES = """
CREATE TABLE IF NOT EXISTS jamaats (
    id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    email TEXT
);
CREATE TABLE IF NOT EXISTS users (
    id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'admin',
    jamaat_id INTEGER REFERENCES jamaats(id),
    session_token TEXT,
    device_id TEXT,
    last_seen TEXT,
    fail_count INTEGER NOT NULL DEFAULT 0,
    last_fail TEXT,
    locked_until TEXT
);
CREATE TABLE IF NOT EXISTS subscribers (
    id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    local_id TEXT,
    name TEXT NOT NULL,
    father_name TEXT,
    jamaat_id INTEGER REFERENCES jamaats(id),
    address TEXT,
    mobile TEXT,
    mobile2 TEXT,
    mobile3 TEXT,
    email TEXT,
    by_hand INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    notes TEXT,
    created_at TEXT DEFAULT to_char(now() AT TIME ZONE 'Asia/Dhaka', 'YYYY-MM-DD HH24:MI:SS')
);
CREATE TABLE IF NOT EXISTS payments (
    id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    subscriber_id INTEGER NOT NULL REFERENCES subscribers(id) ON DELETE CASCADE,
    receipt_no TEXT,
    book_no TEXT,
    paid_date TEXT NOT NULL,
    amount DOUBLE PRECISION NOT NULL,
    expiry_date TEXT NOT NULL,
    note TEXT,
    created_at TEXT DEFAULT to_char(now() AT TIME ZONE 'Asia/Dhaka', 'YYYY-MM-DD HH24:MI:SS')
);
CREATE TABLE IF NOT EXISTS app_meta (
    k TEXT PRIMARY KEY,
    v TEXT
);

-- who did what (kept for ever; the screen shows the last 3 months, everything can be downloaded)
CREATE TABLE IF NOT EXISTS activity_log (
    id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    ts TEXT NOT NULL,
    user_id INTEGER,
    username TEXT,
    role TEXT,
    action TEXT NOT NULL,
    detail TEXT,
    ip TEXT
);
CREATE INDEX IF NOT EXISTS ix_log_ts ON activity_log(ts);

-- suggestions and problems written by users; only the central Admin reads all and answers
CREATE TABLE IF NOT EXISTS feedback (
    id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    created_at TEXT NOT NULL,
    user_id INTEGER,
    username TEXT,
    jamaat TEXT,
    kind TEXT NOT NULL,
    subject TEXT NOT NULL,
    message TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'New',
    reply TEXT,
    replied_at TEXT,
    replied_by TEXT
);

-- every e-mail the program tried to send
CREATE TABLE IF NOT EXISTS email_log (
    id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    ts TEXT NOT NULL,
    kind TEXT,
    recipient TEXT,
    subject TEXT,
    ok INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    by_user TEXT,
    subscriber_id INTEGER
);

-- changes to payments that a Manager asks for; the Admin or the Author approves or rejects them
CREATE TABLE IF NOT EXISTS change_requests (
    id INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    created_at TEXT NOT NULL,
    user_id INTEGER,
    username TEXT,
    kind TEXT NOT NULL,
    payment_id INTEGER,
    subscriber_id INTEGER,
    old_json TEXT,
    new_json TEXT,
    status TEXT NOT NULL DEFAULT 'Pending',
    decided_by TEXT,
    decided_at TEXT,
    note TEXT
);
CREATE INDEX IF NOT EXISTS ix_pay_sub ON payments(subscriber_id);
CREATE INDEX IF NOT EXISTS ix_pay_date ON payments(paid_date);
CREATE INDEX IF NOT EXISTS ix_sub_jamaat ON subscribers(jamaat_id);
CREATE INDEX IF NOT EXISTS ix_sub_local ON subscribers(jamaat_id, local_id);
"""

PG_VIEW = SCHEMA_VIEW.replace("date('now','localtime')", "to_char(now() AT TIME ZONE 'Asia/Dhaka', 'YYYY-MM-DD')")

ID_TABLES = ("jamaats", "users", "subscribers", "payments", "activity_log", "feedback", "email_log", "change_requests")


class _Row(dict):
    """A result row that works like sqlite3.Row: row["name"], row[0], row.name (in templates)."""
    def __getitem__(self, k):
        if isinstance(k, int):
            return list(self.values())[k]
        return dict.__getitem__(self, k)


def _row_factory(cursor):
    names = [c.name for c in cursor.description] if cursor.description else []
    return lambda values: _Row(zip(names, values))


def _translate(sql):
    """SQLite-style SQL (as written in app.py) -> PostgreSQL."""
    sql = sql.replace("?", "%s")
    sql = sql.replace("IS NOT %s", "IS DISTINCT FROM %s")
    sql = re.sub(r"\bLIKE\b", "ILIKE", sql)
    sql = sql.replace("CAST(local_id AS INTEGER)", "(CASE WHEN local_id ~ '^[0-9]+$' THEN local_id::bigint END)")
    return sql


class _Cursor:
    def __init__(self, cur, lastrowid=None):
        self._cur, self.lastrowid = cur, lastrowid

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def __iter__(self):
        return iter(self._cur)

    def __getattr__(self, name):
        return getattr(self._cur, name)


class PgConnection:
    """Gives a psycopg connection the small sqlite3-style API the application uses."""
    def __init__(self, raw):
        self.raw = raw

    def execute(self, sql, params=()):
        named = isinstance(params, dict)
        if named:                                   # :name style parameters -> %(name)s
            sql = re.sub(r"(?<![:\w]):(\w+)", r"%(\1)s", sql)
        sql = _translate(sql)
        m = re.match(r"\s*INSERT\s+INTO\s+(\w+)", sql, re.I)
        want_id = bool(m and m.group(1).lower() in ID_TABLES and "RETURNING" not in sql.upper()
                       and "ON CONFLICT" not in sql.upper())
        if want_id:
            sql += " RETURNING id"
        cur = self.raw.execute(sql, params if named else (tuple(params) if params else None))
        if want_id:
            row = cur.fetchone()
            return _Cursor(cur, row["id"] if row else None)
        return _Cursor(cur)

    def executemany(self, sql, rows):
        """Many rows in one go (fast over the internet - one network trip, not one per row)."""
        with self.raw.cursor() as cur:
            cur.executemany(_translate(sql), [tuple(r) for r in rows])

    def executescript(self, sql):
        self.raw.execute(sql)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()


def connect(path=None):
    if IS_PG and path is None:
        import psycopg
        return PgConnection(psycopg.connect(DATABASE_URL, row_factory=_row_factory, connect_timeout=30,
                                           prepare_threshold=None))   # also safe with Neon's pooled address
    con = sqlite3.connect(path or DB_PATH)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    return con


def sync_sequences(con):
    """PostgreSQL only: after rows were inserted with explicit IDs, move the counters past the biggest ID."""
    if not IS_PG:
        return
    for t in ID_TABLES:
        con.execute(f"SELECT setval(pg_get_serial_sequence('{t}','id'), "
                    f"COALESCE((SELECT MAX(id) FROM {t}), 0) + 1, false)")


def get_db():
    if "db" not in g:
        g.db = connect()
    return g.db


def close_db(_exc=None):
    con = g.pop("db", None)
    if con is not None:
        con.close()


def _cols(con, table):
    return {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}


def _migrate(con):
    """Upgrade an older database in place - existing data is kept."""
    uc = _cols(con, "users")
    if "role" not in uc:
        con.execute("ALTER TABLE users ADD COLUMN role TEXT NOT NULL DEFAULT 'admin'")
    if "jamaat_id" not in uc:
        con.execute("ALTER TABLE users ADD COLUMN jamaat_id INTEGER REFERENCES jamaats(id)")
    for col in ("session_token", "device_id", "last_seen"):
        if col not in _cols(con, "users"):
            con.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")
    if "fail_count" not in _cols(con, "users"):
        con.execute("ALTER TABLE users ADD COLUMN fail_count INTEGER NOT NULL DEFAULT 0")
    for col in ("last_fail", "locked_until"):
        if col not in _cols(con, "users"):
            con.execute(f"ALTER TABLE users ADD COLUMN {col} TEXT")
    if "local_id" not in _cols(con, "subscribers"):
        con.execute("ALTER TABLE subscribers ADD COLUMN local_id TEXT")
    con.execute("CREATE INDEX IF NOT EXISTS ix_sub_local ON subscribers(jamaat_id, local_id)")
    if "email" not in _cols(con, "jamaats"):
        con.execute("ALTER TABLE jamaats ADD COLUMN email TEXT")
    for col in ("mobile2", "mobile3"):
        if col not in _cols(con, "subscribers"):
            con.execute(f"ALTER TABLE subscribers ADD COLUMN {col} TEXT")
    if "subscriber_id" not in _cols(con, "email_log"):
        con.execute("ALTER TABLE email_log ADD COLUMN subscriber_id INTEGER")


def init_db(path=None):
    con = connect(path)
    if IS_PG and path is None:
        con.executescript(PG_TABLES)
        for col in ("session_token", "device_id", "last_seen"):
            con.execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {col} TEXT")
        con.execute("ALTER TABLE jamaats ADD COLUMN IF NOT EXISTS email TEXT")
        con.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS fail_count INTEGER NOT NULL DEFAULT 0")
        for col in ("last_fail", "locked_until"):
            con.execute(f"ALTER TABLE users ADD COLUMN IF NOT EXISTS {col} TEXT")
        for col in ("mobile2", "mobile3"):
            con.execute(f"ALTER TABLE subscribers ADD COLUMN IF NOT EXISTS {col} TEXT")
        con.execute("ALTER TABLE email_log ADD COLUMN IF NOT EXISTS subscriber_id INTEGER")
        con.executescript(PG_VIEW)
    else:
        con.executescript(SCHEMA_TABLES)
        _migrate(con)
        con.executescript(SCHEMA_VIEW)
    con.commit()
    con.close()
