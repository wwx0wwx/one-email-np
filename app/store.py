"""SQLite index plus the on-disk layout: one directory per mailbox name."""
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path

# messages that cannot be attributed to an address the site issued end up here
UNROUTED = "unrouted"

SCHEMA = """
CREATE TABLE IF NOT EXISTS addresses (
    name TEXT PRIMARY KEY,
    created_at INTEGER NOT NULL,
    created_ip TEXT NOT NULL DEFAULT '',
    last_seen_at INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    base TEXT NOT NULL,
    received_at INTEGER NOT NULL,
    date_ts INTEGER NOT NULL DEFAULT 0,
    from_name TEXT NOT NULL DEFAULT '',
    from_addr TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL DEFAULT '',
    msg_id TEXT NOT NULL DEFAULT '',
    size INTEGER NOT NULL DEFAULT 0,
    has_html INTEGER NOT NULL DEFAULT 0,
    n_attachments INTEGER NOT NULL DEFAULT 0,
    forwarded INTEGER NOT NULL DEFAULT 0,
    spam INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_messages_name ON messages(name, received_at DESC);
CREATE TABLE IF NOT EXISTS bindings (
    name TEXT PRIMARY KEY,
    email TEXT NOT NULL,
    status TEXT NOT NULL,
    token TEXT NOT NULL,
    token_created_at INTEGER NOT NULL DEFAULT 0,
    activated_at INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    day TEXT NOT NULL DEFAULT '',
    forwarded_today INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rate (key TEXT PRIMARY KEY, cnt INTEGER NOT NULL, win INTEGER NOT NULL);
"""

SAFE_NAME = re.compile(r"^[a-z0-9]+$")


def safe_filename(name: str) -> str:
    """Keep file names harmless: plain characters only, never empty, never a path."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name or "").strip("._")
    return name[:80] or "file"


def now() -> int:
    return int(time.time())


class Store:
    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self._lock = threading.RLock()
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(cfg.db_path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA busy_timeout=10000")
            self._db.executescript(SCHEMA)
            self._db.commit()

    # ---------- small helpers ----------
    def _one(self, sql: str, args=()):
        with self._lock:
            row = self._db.execute(sql, args).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, args=()):
        with self._lock:
            rows = self._db.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def _run(self, sql: str, args=()) -> None:
        with self._lock:
            self._db.execute(sql, args)
            self._db.commit()

    def kv_get(self, key: str, default=None):
        row = self._one("SELECT value FROM kv WHERE key = ?", (key,))
        return row["value"] if row else default

    def kv_set(self, key: str, value) -> None:
        self._run("INSERT INTO kv(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))

    def kv_incr(self, key: str) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO kv(key, value) VALUES(?, '1') ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)",
                (key,),
            )
            self._db.commit()
            row = self._db.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return int(row["value"])

    def secret(self) -> str:
        """Key for signing image-proxy links, created once and kept in the database."""
        value = self.kv_get("signing_secret")
        if not value:
            value = secrets.token_hex(32)
            self.kv_set("signing_secret", value)
        return value

    def valid_name(self, name: str) -> bool:
        return bool(SAFE_NAME.match(name)) and len(name) == self.cfg.name_len

    # ---------- directories ----------
    def address_dir(self, name: str) -> Path:
        if not SAFE_NAME.match(name):
            raise ValueError("bad mailbox name")
        return self.cfg.data_dir / name

    def _write(self, path: Path, data) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            path.write_bytes(data)

    def write_message(self, name: str, base: str, raw: bytes, body_html: str, meta: dict, attachments: list) -> list:
        """Lay one message out on disk. Attachments are dicts with filename, content_type, data.
        Returns the attachment list as stored, for the index."""
        folder = self.address_dir(name)
        self._write(folder / (base + ".eml"), raw)
        self._write(folder / (base + ".html"), body_html)
        stored = []
        for idx, att in enumerate(attachments):
            if not att.get("data"):
                continue
            filename = "%02d-%s" % (idx, safe_filename(att.get("filename") or "file"))
            self._write(folder / "attachments" / base / filename, att["data"])
            stored.append({"n": idx, "file": filename, "filename": att.get("filename") or "file",
                           "content_type": att.get("content_type") or "application/octet-stream",
                           "size": len(att["data"]), "content_id": att.get("content_id") or "",
                           "inline": bool(att.get("inline"))})
        meta = dict(meta)
        meta["attachments"] = stored
        self._write(folder / (base + ".json"), _json(meta))
        return stored

    def read_meta(self, name: str, base: str) -> dict:
        path = self.address_dir(name) / (base + ".json")
        try:
            import json
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return {}

    def read_html(self, name: str, base: str) -> str:
        try:
            return (self.address_dir(name) / (base + ".html")).read_text(encoding="utf-8")
        except Exception:
            return ""

    def message_file(self, name: str, base: str) -> Path:
        return self.address_dir(name) / (base + ".eml")

    def attachment_file(self, name: str, base: str, filename: str) -> Path:
        if not re.match(r"^\d\d-[A-Za-z0-9._-]+$", filename):
            raise ValueError("bad attachment name")
        return self.address_dir(name) / "attachments" / base / filename

    def remove_message_files(self, name: str, base: str) -> None:
        import shutil
        if not SAFE_NAME.match(name):
            return
        folder = self.address_dir(name)
        for ext in (".eml", ".html", ".json"):
            try:
                (folder / (base + ext)).unlink()
            except FileNotFoundError:
                pass
        shutil.rmtree(folder / "attachments" / base, ignore_errors=True)

    def remove_address_files(self, name: str) -> None:
        import shutil
        if SAFE_NAME.match(name):
            shutil.rmtree(self.address_dir(name), ignore_errors=True)

    # ---------- addresses ----------
    def address_exists(self, name: str) -> bool:
        return self._one("SELECT 1 AS x FROM addresses WHERE name = ?", (name,)) is not None

    def create_address(self, name: str, ip: str) -> None:
        ts = now()
        self._run("INSERT INTO addresses(name, created_at, created_ip, last_seen_at) VALUES(?, ?, ?, 0)", (name, ts, ip))

    def get_address(self, name: str):
        return self._one("SELECT * FROM addresses WHERE name = ?", (name,))

    def count_addresses(self) -> int:
        return self._one("SELECT COUNT(*) AS n FROM addresses")["n"]

    def recent_addresses(self, limit: int = 50, offset: int = 0) -> list:
        return self._all(
            "SELECT a.name, a.created_at, a.last_seen_at, a.created_ip, b.email, b.status,"
            " (SELECT COUNT(*) FROM messages m WHERE m.name = a.name) AS n_messages"
            " FROM addresses a LEFT JOIN bindings b ON b.name = a.name"
            " ORDER BY a.created_at DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )

    def delete_address(self, name: str) -> list:
        rows = self._all("SELECT base FROM messages WHERE name = ?", (name,))
        self._run("DELETE FROM addresses WHERE name = ?", (name,))
        self._run("DELETE FROM bindings WHERE name = ?", (name,))
        self._run("DELETE FROM messages WHERE name = ?", (name,))
        self.remove_address_files(name)
        return [r["base"] for r in rows]

    # ---------- messages ----------
    def insert_message(self, name: str, base: str, meta: dict) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO messages(name, base, received_at, date_ts, from_name, from_addr, subject, msg_id, size,"
                " has_html, n_attachments, forwarded, spam) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)",
                (name, base, meta["received_at"], meta.get("date_ts") or 0, meta.get("from_name") or "",
                 meta.get("from_addr") or "", meta.get("subject") or "", meta.get("msg_id") or "",
                 meta.get("size") or 0, 1 if meta.get("has_html") else 0, len(meta.get("attachments") or []),
                 1 if meta.get("spam") else 0),
            )
            mid = cur.lastrowid
            if name != UNROUTED:
                self._db.execute("UPDATE addresses SET last_seen_at = ? WHERE name = ?", (meta["received_at"], name))
            self._db.commit()
        return mid

    def list_messages(self, name: str, limit: int, offset: int = 0) -> list:
        return self._all(
            "SELECT id, base, received_at, date_ts, from_name, from_addr, subject, size, has_html, n_attachments,"
            " forwarded, spam FROM messages WHERE name = ? ORDER BY received_at DESC, id DESC LIMIT ? OFFSET ?",
            (name, limit, offset),
        )

    def count_messages(self, name: str) -> int:
        return self._one("SELECT COUNT(*) AS n FROM messages WHERE name = ?", (name,))["n"]

    def get_message(self, name: str, mid: int):
        return self._one("SELECT * FROM messages WHERE name = ? AND id = ?", (name, mid))

    def get_message_any(self, mid: int):
        return self._one("SELECT * FROM messages WHERE id = ?", (mid,))

    def set_forwarded(self, mid: int, status: int) -> None:
        self._run("UPDATE messages SET forwarded = ? WHERE id = ?", (status, mid))

    def delete_message(self, mid: int) -> None:
        self._run("DELETE FROM messages WHERE id = ?", (mid,))

    # ---------- bindings ----------
    def get_binding(self, name: str):
        return self._one("SELECT * FROM bindings WHERE name = ?", (name,))

    def list_bindings(self, limit: int = 100) -> list:
        return self._all("SELECT * FROM bindings ORDER BY activated_at DESC, token_created_at DESC LIMIT ?", (limit,))

    def set_binding(self, name: str, email: str, status: str, token: str) -> None:
        self._run(
            "INSERT INTO bindings(name, email, status, token, token_created_at) VALUES(?, ?, ?, ?, ?)"
            " ON CONFLICT(name) DO UPDATE SET email = excluded.email, status = excluded.status,"
            " token = excluded.token, token_created_at = excluded.token_created_at",
            (name, email, status, token, now()),
        )

    def confirm_binding(self, name: str, token: str) -> bool:
        """A pending bind or unbind is completed when the matching token is presented."""
        row = self.get_binding(name)
        if not row or row["status"] not in ("pending", "unbinding") or row["token"] != token:
            return False
        if row["token_created_at"] + self.cfg.bind_token_ttl_hours * 3600 < now():
            return False
        if row["status"] == "pending":
            self._run("UPDATE bindings SET status = 'active', activated_at = ?, failures = 0 WHERE name = ?", (now(), name))
        else:
            self._run("DELETE FROM bindings WHERE name = ?", (name,))
        return True

    def request_change(self, name: str, email: str, token: str) -> None:
        """Remember a new address for an active binding; it only replaces the old one once confirmed."""
        self.kv_set("pending_change:" + name, _json({"email": email, "token": token, "ts": now()}))

    def confirm_change(self, name: str, token: str, ttl_hours: int) -> bool:
        row = self._one("SELECT value FROM kv WHERE key = ?", ("pending_change:" + name,))
        try:
            data = _loads(row["value"]) if row else None
        except ValueError:
            data = None
        if not data or data.get("token") != token or data.get("ts", 0) + ttl_hours * 3600 < now():
            return False
        self._run("UPDATE bindings SET email = ?, failures = 0, day = '', forwarded_today = 0 WHERE name = ? AND status = 'active'",
                  (data["email"], name))
        self._run("DELETE FROM kv WHERE key = ?", ("pending_change:" + name,))
        return True

    def mark_binding_failure(self, name: str) -> None:
        self._run("UPDATE bindings SET failures = failures + 1 WHERE name = ?", (name,))

    def binding_quota_left(self, name: str, day: str) -> int:
        row = self.get_binding(name)
        if not row:
            return 0
        used = row["forwarded_today"] if row["day"] == day else 0
        return max(0, self.cfg.forward_per_binding_cap - used)

    def count_forward(self, name: str, day: str) -> None:
        row = self.get_binding(name)
        used = (row["forwarded_today"] if row["day"] == day else 0) + 1 if row else 1
        self._run("UPDATE bindings SET day = ?, forwarded_today = ? WHERE name = ?", (day, used, name))

    def forwards_today(self, day: str) -> int:
        try:
            return int(self.kv_get("forward_total:" + day, "0"))
        except ValueError:
            return 0

    # ---------- rate limiting ----------
    def rate_allow(self, key: str, limit: int, window_sec: int) -> tuple:
        """Fixed-window counter. Returns (allowed, remaining_after_this_request)."""
        win = int(time.time()) // window_sec
        with self._lock:
            row = self._db.execute("SELECT cnt, win FROM rate WHERE key = ?", (key,)).fetchone()
            cnt = (row["cnt"] if row and row["win"] == win else 0) + 1
            self._db.execute(
                "INSERT INTO rate(key, cnt, win) VALUES(?, ?, ?) ON CONFLICT(key) DO UPDATE SET cnt = excluded.cnt, win = excluded.win",
                (key, cnt, win),
            )
            self._db.execute("DELETE FROM rate WHERE win < ?", (win - 2,))
            self._db.commit()
        return cnt <= limit, max(0, limit - cnt)

    # ---------- housekeeping ----------
    def cleanup(self) -> int:
        """Drop expired messages and stale binding requests. Returns the number of messages removed."""
        ts = now()
        keep = ts - self.cfg.retention_days * 86400
        keep_unrouted = ts - self.cfg.unrouted_retention_days * 86400
        rows = self._all("SELECT id, name, base FROM messages WHERE (name = ? AND received_at < ?) OR (name != ? AND received_at < ?)",
                         (UNROUTED, keep_unrouted, UNROUTED, keep))
        for r in rows:
            self.remove_message_files(r["name"], r["base"])
            self._run("DELETE FROM messages WHERE id = ?", (r["id"],))
        stale = ts - self.cfg.bind_token_ttl_hours * 3600
        # an unbind request nobody confirmed: the binding simply stays in force
        self._run("UPDATE bindings SET status = 'active' WHERE status = 'unbinding' AND token_created_at < ?", (stale,))
        self._run("DELETE FROM bindings WHERE status = 'pending' AND token_created_at < ?", (stale,))
        for row in self._all("SELECT key, value FROM kv WHERE key LIKE 'pending_change:%'"):
            try:
                expired = _loads(row["value"]).get("ts", 0) + self.cfg.bind_token_ttl_hours * 3600 < ts
            except ValueError:
                expired = True
            if expired:
                self._run("DELETE FROM kv WHERE key = ?", (row["key"],))
        return len(rows)

    def stats(self) -> dict:
        day = time.strftime("%Y%m%d")
        first = self._one("SELECT COUNT(*) AS n, COALESCE(SUM(size), 0) AS bytes FROM messages")
        return {
            "addresses": self.count_addresses(),
            "messages": first["n"],
            "bytes": first["bytes"],
            "unrouted": self.count_messages(UNROUTED),
            "bindings": self._one("SELECT COUNT(*) AS n FROM bindings WHERE status = 'active'")["n"],
            "forwards_today": self.forwards_today(day),
        }


def _json(obj) -> str:
    import json

    return json.dumps(obj, ensure_ascii=False, indent=1)


def _loads(text: str):
    import json

    return json.loads(text)
