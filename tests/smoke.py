"""Offline checks for the website and the mail handling. Run:  .venv/Scripts/python tests/smoke.py

Nothing is sent or fetched here: the mailer is replaced by a fake that only records messages.
"""
import base64
import os
import re
import sys
import tempfile
import urllib.parse
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

os.environ["KMAIL_DATA_DIR"] = tempfile.mkdtemp(prefix="kmail-smoke-")
os.environ["KMAIL_ADMIN_TOKEN"] = "smoke-token"
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fastapi.testclient import TestClient  # noqa: E402

import app.main as web  # noqa: E402
D = web.cfg.domain
from app import mailparse  # noqa: E402
from app.collector import Collector  # noqa: E402
from app.store import UNROUTED, now  # noqa: E402

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


class FakeMailer:
    def __init__(self):
        self.sent = []

    def send(self, msg):
        self.sent.append(msg)
        return True, "ok"


class FakePanel:
    """Stands in for the mail panel: remembers which forwarders exist."""

    def __init__(self):
        self.forwarders = set()
        self.down = False

    def add_forwarder(self, name):
        if self.down:
            raise RuntimeError("panel down")
        self.forwarders.add(name)

    def remove_forwarder(self, name):
        self.forwarders.discard(name)


mailer = FakeMailer()
web.mailer = mailer
panel = FakePanel()
web.panel = panel
collector = Collector(web.cfg, web.store, mailer)
client = TestClient(web.app, raise_server_exceptions=False)
results = []


def check(cond, label):
    results.append(bool(cond))
    print(("ok   " if cond else "FAIL ") + label)


def auth(password="smoke-token"):
    return {"Authorization": "Basic " + base64.b64encode(("admin:" + password).encode()).decode()}


def build(to_header, envelope_to, subject="测试 <b>主题</b> & more"):
    msg = EmailMessage()
    msg["From"] = "Sender Name <sender@example.com>"
    msg["To"] = to_header
    if envelope_to:
        msg["Envelope-To"] = envelope_to
    msg["Subject"] = subject
    msg["Date"] = formatdate()
    msg["Message-ID"] = make_msgid(domain="example.com")
    msg.set_content("纯文本正文")
    msg.add_alternative(
        '<p>你好 <script>alert(1)</script>'
        '<img src="https://example.com/pixel.png" width="1">'
        '<img src="cid:pic1"><a href="javascript:alert(1)">x</a>'
        '<div onclick="evil()">styled</div></p>', subtype="html")
    msg.get_payload()[1].add_related(PNG, "image", "png", cid="<pic1>", filename="inline.png")
    msg.add_attachment(b"<html>MALICIOUS</html>", maintype="text", subtype="html", filename="evil<html>.html")
    return msg.as_bytes()


# ---------- pages ----------
r = client.get("/healthz")
check(r.status_code == 200, "healthz")
r = client.get("/")
check(r.status_code == 200 and "noindex" in r.headers.get("x-robots-tag", "") and "noindex" in r.text,
      "home page renders, noindex header and meta")
r = client.get("/nope")
check(r.status_code == 404 and "找不到" in r.text, "unknown page gives the 404 page")
r = client.get("/admin")
check(r.status_code == 401 and "www-authenticate" in r.headers, "admin without login is refused")
check(client.get("/admin", headers=auth("wrong")).status_code == 401, "admin with wrong password is refused")

r = client.post("/new", follow_redirects=False)
name = r.headers.get("location", "")[1:]
check(r.status_code == 303 and re.fullmatch(r"/[a-z0-9]{9}", r.headers.get("location", "")), "new address is issued")
r = client.get("/" + name)
check(r.status_code == 200 and (name + "@" + web.cfg.domain) in r.text, "inbox page shows the address")
check(client.get("/" + name.upper()).status_code == 404, "upper-case name does not resolve")
check(panel.forwarders == {name}, "issuing an address creates its forwarder to the mailbox")
r = client.get("/open", params={"name": name}, follow_redirects=False)
check(r.headers.get("location") == "/" + name, "open an existing address")
r = client.get("/open", params={"name": "zzzzzzzzz"}, follow_redirects=False)
check(r.headers.get("location", "").startswith("/?missing="), "open an unknown address reports it")

# ---------- a normal message through the collector ----------
targets = collector.ingest(build("undisclosed-recipients:;", name + "@" + D))
check(targets["targets"] == [name], "routed by Envelope-To although To is undisclosed")
r = client.get("/api/%s/messages" % name)
rows = r.json()["messages"]
check(r.status_code == 200 and len(rows) == 1, "json list has the message")
mid = rows[0]["id"]
r = client.get("/%s/%d" % (name, mid))
body = r.text.split('<div class="body">')[1].split("<h3>")[0]
check(r.status_code == 200 and "<script" not in body and "javascript:" not in body and "onclick" not in body
      and "<p>" in body, "message page: script, javascript: link and event attribute removed")
check('data-remote="/img?u=' in r.text and 'src="/static/remote.svg"' in r.text, "remote picture parked behind the proxy")
check('src="/inline/%s/%d/00-inline.png"' % (name, mid) in r.text, "cid picture points at the inline route")
check("evil&lt;html&gt;.html" in r.text and "inline.png" not in r.text.split("<h3>")[1], "attachment listed, inline picture not listed twice")
meta = web.store.read_meta(name, rows[0]["base"])
att = [a for a in meta["attachments"] if not a["inline"]][0]
r = client.get("/%s/%d/att/%s" % (name, mid, att["file"]))
check(r.status_code == 200 and r.content == b"<html>MALICIOUS</html>" and "attachment" in r.headers.get("content-disposition", "")
      and r.headers.get("content-type", "").startswith("application/octet-stream"), "attachment is served as a forced download")
r = client.get("/inline/%s/%d/%s" % (name, mid, att["file"]))
check(r.status_code == 404, "non-image attachment cannot be shown through the inline route")
r = client.get("/inline/%s/%d/00-inline.png" % (name, mid))
check(r.status_code == 200 and r.content == PNG and r.headers.get("content-type") == "image/png", "cid picture served inline")
r = client.get("/%s/%d/raw" % (name, mid))
check(r.status_code == 200 and r.content.startswith(b"From:"), "raw message downloads")
check(client.get("/%s/99999" % name).status_code == 404, "missing message gives 404")

# ---------- unrouted ----------
targets = collector.ingest(build("someone@elsewhere.example", "zzzzzzzzz@" + D))
check(targets["targets"] == [UNROUTED], "mail to a name the site never issued goes to the unrouted bucket")
check(client.get("/zzzzzzzzz").status_code == 404, "that name still has no public page")
unrouted = client.get("/api/zzzzzzzzz/messages")
check(unrouted.status_code == 404, "and no public json either")
unrouted_id = web.store.list_messages(UNROUTED, 1)[0]["id"]
check(client.get("/admin/unrouted/%d" % unrouted_id).status_code == 401, "unrouted message needs the admin login")
r = client.get("/admin/unrouted/%d" % unrouted_id, headers=auth())
check(r.status_code == 200 and "测试" in r.text, "admin can read it")
check(client.get("/inline/unrouted/%d/00-inline.png" % unrouted_id).status_code == 401, "its inline picture is not public")

# ---------- binding ----------
def form(email):
    return client.post("/%s/bind" % name, data={"email": email}, follow_redirects=False)

check(form("not-an-email").status_code == 400, "invalid address rejected")
check(form("loop@" + web.cfg.domain).status_code == 400, "own-domain address rejected")
r = form("alice@example.org")
check(r.status_code == 200 and "确认邮件" in r.text, "bind asks for confirmation")
token = re.search(r"/%s/confirm/([\w-]+)" % name, mailer.sent[-1].get_content()).group(1)
check(mailer.sent[-1]["To"] == "alice@example.org", "confirmation goes to the new address")
check(web.store.get_binding(name)["status"] == "pending", "binding waits for confirmation")
collector.ingest(build(name + "@" + D, name + "@" + D, subject="before confirm"))
check(len(mailer.sent) == 1, "nothing is forwarded before confirmation")
check(client.get("/%s/confirm/wrong-token" % name).status_code == 400, "wrong token rejected")
check(client.get("/%s/confirm/%s" % (name, token)).status_code == 200 and web.store.get_binding(name)["status"] == "active",
      "confirm link activates the binding")

r = collector.ingest(build("other@example.com", name + "@" + D, subject="after confirm"))
fwd = mailer.sent[-1]
check(r["forwarded"] == {name: "forwarded"} and fwd["To"] == "alice@example.org" and fwd["Subject"].startswith("Fwd: "),
      "mail is forwarded once the binding is active")
check(fwd["X-Kmail-Address"] == "%s@%s" % (name, D) and fwd["Reply-To"] == "Sender Name <sender@example.com>",
      "forward carries the routing header and replies go to the original sender")
types = [p.get_content_type() for p in fwd.walk() if not p.is_multipart()]
check("image/png" in types and "text/html" in types and "这封邮件由" in fwd.get_body(preferencelist=("plain",)).get_content(),
      "forward keeps text, html, pictures and attachments")
page = client.get("/%s" % name).text
check(page.count('class="fwd">已转发') == 1 and page.count('class="fwd">含附件') == 3, "inbox marks forwarded messages and attachments")

r = form("mallory@example.org")
token2 = re.search(r"/%s/confirm/([\w-]+)" % name, mailer.sent[-1].get_content()).group(1)
check(mailer.sent[-1]["To"] == "alice@example.org" and "mallory@example.org" in mailer.sent[-1].get_content(),
      "changing the bound address is confirmed by the address bound now")
client.get("/%s/confirm/%s" % (name, token2))
check(web.store.get_binding(name)["email"] == "mallory@example.org", "confirmed change replaces the address")
r = client.post("/%s/unbind" % name, follow_redirects=False)
token3 = re.search(r"/%s/unbind/([\w-]+)" % name, mailer.sent[-1].get_content()).group(1)
check(r.status_code == 200 and web.store.get_binding(name)["status"] == "unbinding", "unbind asks for confirmation")
client.get("/%s/unbind/%s" % (name, token3))
check(web.store.get_binding(name) is None, "unbind link removes the binding")
check(client.post("/%s/bind" % name, data={"email": "x@example.org"}, follow_redirects=False).status_code == 429,
      "6th bind or unbind request from one IP is rate-limited")

# ---------- limits and housekeeping ----------
codes = [client.post("/new", follow_redirects=False).status_code for _ in range(20)]
check(codes[-1] == 429 and codes[:-1] == [303] * 19, "21st address from one IP is rate-limited")
web.store._run("UPDATE messages SET received_at = ? WHERE id = ?", (now() - 8 * 86400, mid))
web.store._run("UPDATE bindings SET status = 'unbinding', token_created_at = ? WHERE name = ?", (now() - 9 * 86400, name))
web.store.set_binding("fffffffff", "a@example.org", "pending", "t")
web.store._run("UPDATE bindings SET token_created_at = ? WHERE name = 'fffffffff'", (now() - 9 * 86400,))
removed = web.store.cleanup()
check(removed == 1 and web.store.get_binding(name) is None and client.get("/%s/%d" % (name, mid)).status_code == 404,
      "retention removes the expired message")

# ---------- image proxy ----------
signed = mailparse.sign_url("http://127.0.0.1:8765/x.png", web.store.secret())
u, sig = signed.split("?u=")[1].split("&sig=")
u = urllib.parse.unquote(u)
check(client.get("/img", params={"u": u, "sig": "0" * 32}).status_code == 403, "unsigned proxy link refused")
check(client.get("/img", params={"u": u, "sig": sig}).status_code == 400, "proxy refuses private addresses")

# ---------- admin ----------
web.store._run("DELETE FROM rate")
panel.down = True
check(client.post("/new", follow_redirects=False).status_code == 502, "no address is issued while the panel cannot add a forwarder")
panel.down = False
r = client.get("/admin", headers=auth())
check(r.status_code == 200 and name + "@" + D in r.text and "未归档" in r.text, "admin page lists addresses and unrouted mail")
r = client.post("/admin/address/%s/delete" % name, headers=auth(), follow_redirects=False)
check(r.status_code == 303 and client.get("/" + name).status_code == 404, "admin can delete an address")
check(name not in panel.forwarders, "...and the forwarder is removed from the panel")

print("\n%d/%d checks passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
