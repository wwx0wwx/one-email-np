"""Collects mail from the catch-all mailbox and files it per mailbox name."""
import imaplib
import logging
import re
import secrets
import select
import ssl
import time

from . import forwarder, mailparse
from .config import Config
from .store import UNROUTED, Store, now

log = logging.getLogger("kmail.collector")

BOUNCE_ORIGIN = re.compile(rb"(?i)^X-Kmail-Address:\s*([a-z0-9]+)@", re.M)


def new_base(ts: int) -> str:
    return "%s-%s" % (time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(ts)), secrets.token_hex(4))


class Collector:
    def __init__(self, cfg: Config, store: Store, mailer) -> None:
        self.cfg = cfg
        self.store = store
        self.mailer = mailer
        self._last_cleanup = 0.0

    def connect(self):
        m = imaplib.IMAP4_SSL(self.cfg.imap_host, self.cfg.imap_port, timeout=120)
        m.login(self.cfg.imap_user, self.cfg.imap_password)
        return m

    # ---------- intake ----------
    def drain(self, m, folder: str) -> int:
        """Store every message in `folder` newer than the last one handled, then remove it there."""
        typ, _ = m.select(folder)
        if typ != "OK":
            return 0
        key = "imap_uid:" + folder
        last = self.store.kv_get(key)
        if last is None:
            last = "0"
            if not self.cfg.ingest_existing:
                # first run: start from now, so old mail already in the mailbox is left alone
                typ, data = m.uid("SEARCH", None, "ALL")
                uids = data[0].split() if typ == "OK" else []
                self.store.kv_set(key, uids[-1].decode() if uids else "0")
                return 0
            self.store.kv_set(key, last)
        typ, data = m.uid("SEARCH", None, "UID", "%d:*" % (int(last) + 1))
        if typ != "OK":
            return 0
        uids = sorted({u.decode() for u in data[0].split() if u and int(u) > int(last)}, key=int)
        stored = 0
        for uid in uids:
            typ, data = m.uid("FETCH", uid, "(RFC822)")
            raw = data[0][1] if typ == "OK" and data and isinstance(data[0], tuple) else None
            if raw is None:
                continue
            try:
                result = self.ingest(raw)
            except Exception:
                log.exception("could not handle message uid=%s folder=%s; quarantining it", uid, folder)
                self.quarantine(raw)
                result = None
            m.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
            self.store.kv_set(key, uid)
            if result:
                stored += 1
        if uids:
            m.expunge()
        return stored

    def route(self, recips: dict) -> list:
        """Only names the site itself issued get a page; the envelope header wins over To/Cc."""
        for group in ("envelope", "visible"):
            hits = [lp for lp in recips[group] if self.store.address_exists(lp)]
            if hits:
                return hits
        return []

    def ingest(self, raw: bytes):
        cfg, store = self.cfg, self.store
        msg, info = mailparse.parse(raw)
        ts = now()
        base = new_base(ts)
        meta = {
            "received_at": ts, "date_ts": info["date_ts"], "from_name": info["from_name"],
            "from_addr": info["from_addr"], "subject": info["subject"], "msg_id": info["msg_id"],
            "to_display": info["to_display"], "size": info["size"], "has_html": bool(info["html"]),
            "spam": bool(info["spam"]),
        }
        for att in info["attachments"]:
            att["inline"] = mailparse.is_inline(att)
        body = mailparse.body_html(info, store.secret())
        names = [] if info["is_bounce"] else self.route(mailparse.recipients(msg, cfg.domain))
        ids = {}
        for name in names or [UNROUTED]:
            stored = store.write_message(name, base, raw, body, meta, info["attachments"])
            ids[name] = store.insert_message(name, base, dict(meta, attachments=stored))
            log.info("stored %s -> %s  from=%s  subject=%r", base, name, info["from_addr"], info["subject"][:60])
        if info["is_bounce"]:
            hit = BOUNCE_ORIGIN.search(raw)
            if hit:
                store.mark_binding_failure(hit.group(1).decode())
            return {"targets": [UNROUTED], "bounce": True}
        return {"targets": names or [UNROUTED], "forwarded": {name: self.maybe_forward(name, ids[name], info) for name in names}}

    def quarantine(self, raw: bytes) -> None:
        base = new_base(now())
        meta = {"received_at": now(), "subject": "(处理失败的邮件)", "size": len(raw)}
        self.store.write_message(UNROUTED, base, raw,
                                 '<p class="empty">这封邮件无法解析，请下载原始邮件查看。</p>', meta, [])
        self.store.insert_message(UNROUTED, base, meta)

    def maybe_forward(self, name: str, mid: int, info: dict) -> str:
        cfg, store = self.cfg, self.store
        binding = store.get_binding(name)
        if not binding or binding["status"] != "active":
            return "no-binding"
        day = time.strftime("%Y%m%d")
        if store.forwards_today(day) >= cfg.forward_daily_cap:
            store.set_forwarded(mid, 2)
            return "daily-cap"
        if store.binding_quota_left(name, day) <= 0:
            store.set_forwarded(mid, 2)
            return "binding-cap"
        ok, err = forwarder.forward(cfg, self.mailer, name, dict(info, bound_email=binding["email"]),
                                    "%s/%s/%d" % (cfg.site_origin, name, mid))
        if ok:
            store.count_forward(name, day)
            store.kv_incr("forward_total:" + day)
            store.set_forwarded(mid, 1)
            return "forwarded"
        store.set_forwarded(mid, 3)
        store.mark_binding_failure(name)
        log.warning("forward to %s failed: %s", binding["email"], err)
        return "failed"

    # ---------- housekeeping ----------
    def housekeeping(self) -> None:
        if time.time() - self._last_cleanup < 3600:
            return
        self._last_cleanup = time.time()
        try:
            removed = self.store.cleanup()
            if removed:
                log.info("retention: removed %d expired message(s)", removed)
        except Exception:
            log.exception("cleanup failed")

    # ---------- waiting for new mail ----------
    def idle(self, m, seconds: int) -> str:
        """Block on the selected folder until something changes. Returns wakeup, timeout, closed or refused."""
        tag = m._new_tag().decode()
        m.send(("%s IDLE\r\n" % tag).encode())
        if not m.readline().startswith(b"+"):
            return "refused"
        # Wait on the socket, not on imaplib's buffered reader: a reader that has run into a timeout
        # cannot be read from again, and DONE has to go over this same connection.
        readable, _, _ = select.select([m.sock], [], [], seconds)
        reason = "timeout"
        if readable:
            try:
                reason = "wakeup" if m.sock.recv(4096) else "closed"
            except ssl.SSLWantReadError:
                reason = "wakeup"
        if reason == "closed":
            return reason
        m.send(("%s DONE\r\n" % tag).encode())
        while True:
            reply = m.readline()
            if not reply or reply.startswith(tag.encode()):
                break
        return reason

    def run(self) -> None:
        folders = self.cfg.imap_folders
        # wake often enough to sweep the spam folder too; IDLE only watches the first one
        wait = min(self.cfg.spam_poll_sec, self.cfg.idle_timeout_sec) if len(folders) > 1 else self.cfg.idle_timeout_sec
        log.info("collector started for %s (folders: %s)", self.cfg.imap_user, ", ".join(folders))
        while True:
            try:
                m = self.connect()
                while True:
                    self.housekeeping()
                    total = sum(self.drain(m, folder) for folder in folders)
                    if total:
                        log.info("stored %d message(s)", total)
                    typ, _ = m.select(folders[0])
                    if typ != "OK":
                        raise imaplib.IMAP4.error("cannot select %s" % folders[0])
                    reason = self.idle(m, wait)
                    if reason == "closed":
                        raise imaplib.IMAP4.abort("connection closed by server")
                    if reason == "refused":
                        time.sleep(wait)  # the server does not do IDLE: fall back to plain polling
            except (imaplib.IMAP4.error, OSError, ssl.SSLError) as exc:
                log.warning("IMAP connection problem (%r); reconnecting in 15 s", exc)
                time.sleep(15)
            except Exception:
                log.exception("unexpected error; retrying in 30 s")
                time.sleep(30)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = Config()
    if not cfg.imap_user or not cfg.imap_password:
        raise SystemExit("KMAIL_IMAP_USER and KMAIL_IMAP_PASSWORD must be set")
    Collector(cfg, Store(cfg), forwarder.Mailer(cfg)).run()


if __name__ == "__main__":
    main()
