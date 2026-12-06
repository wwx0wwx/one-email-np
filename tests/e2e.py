"""End-to-end check of a live One Mail site. Run from any machine:

    .venv/Scripts/python tests/e2e.py https://mail.example.com <site-password> [domain]

The site is expected to sit behind nginx basic auth (user "admin", the same
password as KMAIL_ADMIN_TOKEN). Test mail is sent through the provider's SMTP
server and forwards are read back from a second mailbox; both come from the
.env next to this script:

    TEST_SMTP_USER / TEST_SMTP_PASSWORD   sender account (also sends the test mail)
    TEST_HI_USER / TEST_HI_PASSWORD       second mailbox used as the binding target
    KMAIL_DOMAIN                          the domain the site hands out (else argv[3])

Every address made here is deleted through the admin page at the end.
"""
import email
import email.policy
import imaplib
import os
import re
import smtplib
import ssl
import sys
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

import httpx

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
BASE, ADMIN = sys.argv[1].rstrip("/"), sys.argv[2]
env = {}
for line in Path(__file__).resolve().parent.parent.joinpath(".env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.startswith("#"):
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip()
SENDER, SENDER_PW = env["TEST_SMTP_USER"], env["TEST_SMTP_PASSWORD"]
HI, HI_PW = env["TEST_HI_USER"], env["TEST_HI_PASSWORD"]
DOMAIN = sys.argv[3] if len(sys.argv) > 3 else env.get("KMAIL_DOMAIN") or re.sub(r"^mail\.", "", httpx.URL(BASE).host)
MX = env.get("TEST_MX_HOST", "m-mx.easymailcontrol.com")
results = []

# Cloudflare now and then closes an idle kept-alive connection; a retry on connect errors covers that
transport = httpx.HTTPTransport(retries=3)
client = httpx.Client(base_url=BASE, auth=("admin", ADMIN), follow_redirects=True, timeout=30, transport=transport)
noauth = httpx.Client(base_url=BASE, follow_redirects=True, timeout=30, transport=transport)


def check(cond, label):
    results.append(bool(cond))
    print(("ok   " if cond else "FAIL ") + label, flush=True)


def smtp_answer(address):
    """What the mail server replies for this recipient, checked the way sign-up sites do it."""
    with smtplib.SMTP(MX, 25, timeout=30) as smtp:
        smtp.helo("probe.local")
        smtp.docmd("MAIL", "FROM:<%s>" % SENDER)
        code, _ = smtp.docmd("RCPT", "TO:<%s>" % address)
        smtp.docmd("RSET")
        return code


def new_address():
    r = client.post("/new")
    name = r.url.path.strip("/")
    assert r.status_code == 200 and re.fullmatch(r"[a-z0-9]{9}", name), (r.status_code, r.url)
    return name


def send(kind, *names, subject=None):
    """Send one test mail; the envelope carries only the addresses given."""
    addr = ["%s@%s" % (n, DOMAIN) for n in names]
    tag = time.strftime("%H%M%S") + str(time.time_ns() % 1000)
    subject = subject or "e2e-%s-%s" % (kind, tag)
    msg = EmailMessage()
    msg["From"] = "Mail Test <%s>" % SENDER
    msg["Subject"] = subject
    msg["Date"] = formatdate()
    msg["Message-ID"] = make_msgid(domain=SENDER.rsplit("@", 1)[-1])
    if kind == "bcc":
        msg["To"] = "undisclosed-recipients:;"
        msg["Bcc"] = addr
        msg.set_content("密送测试 tag=%s" % tag)
    elif kind == "html":
        msg["To"] = addr[0]
        msg.set_content("纯文本版本 tag=%s" % tag)
        msg.add_alternative(
            '<h3>HTML 测试</h3><p>脚本不应执行：<script>alert("xss")</script></p>'
            '<p>远程图片：<img src="https://www.python.org/static/img/python-logo.png" width="40"></p>'
            '<p>cid 图片：<img src="cid:mini"></p><p>tag=%s</p>' % tag, subtype="html")
        msg.get_payload()[1].add_related(b"\x89PNG\r\n\x1a\n", "image", "png", cid="<mini>", filename="mini.png")
        msg.add_attachment("附件内容".encode("utf-8"), maintype="text", subtype="plain", filename="附件.txt")
    else:
        msg["To"] = addr[0]
        msg.set_content("普通测试邮件 tag=%s" % tag)
    with smtplib.SMTP(env.get("KMAIL_SMTP_HOST", "m-smtp.easymailcontrol.com"), 587, timeout=60) as smtp:
        smtp.ehlo()
        smtp.starttls(context=ssl.create_default_context())
        smtp.ehlo()
        smtp.login(SENDER, SENDER_PW)
        smtp.send_message(msg, to_addrs=addr)
    return subject


def wait_for(name, subject, timeout=120):  # the provider now and then delays a mail by a minute
    started = time.time()
    while time.time() - started < timeout:
        rows = client.get("/api/%s/messages" % name).json()["messages"]
        row = next((r for r in rows if r["subject"] == subject), None)
        if row:
            return row, time.time() - started
        time.sleep(1.5)
    return None, time.time() - started


def hi_mailbox(fragment):
    """Messages in the second mailbox whose headers contain `fragment`. Returns (connection, [(uid, headers, text)])."""
    m = imaplib.IMAP4_SSL(env.get("KMAIL_IMAP_HOST", "m-imap.easymailcontrol.com"), 993)
    m.login(HI, HI_PW)
    m.select("INBOX")
    typ, data = m.uid("SEARCH", None, "ALL")
    found = []
    for uid in data[0].split():
        typ, rows = m.uid("FETCH", uid, "(BODY.PEEK[])")
        raw = next((r[1] for r in rows if isinstance(r, tuple)), b"")
        msg = email.message_from_bytes(raw, policy=email.policy.default)
        headers = "; ".join("%s: %s" % (h, msg.get(h, "")) for h in ("From", "Subject", "Reply-To", "X-Kmail-Address"))
        if fragment.lower() in headers.lower():
            found.append((uid, headers, msg.get_content()))
    return m, found


def hi_wait(fragment, timeout=60):
    started = time.time()
    while True:
        m, found = hi_mailbox(fragment)
        if found or time.time() - started > timeout:
            return m, found
        m.logout()
        time.sleep(5)


# ---------- 1. site password and address behaviour at the mail server ----------
r = noauth.get("/")
check(r.status_code == 401 and "www-authenticate" in r.headers, "site asks every visitor for the password")
r = client.get("/")
check(r.status_code == 200 and "noindex" in r.headers.get("x-robots-tag", ""), "home page with password, noindex header")
check(smtp_answer("zz%s@%s" % (re.sub(r"[^a-z0-9]", "", hex(time.time_ns())[2:])[:7], DOMAIN)) == 550,
      "a made-up address is rejected by the mail server")
name = new_address()
made = [name]
check(smtp_answer("%s@%s" % (name, DOMAIN)) == 250, "an address from the site is accepted (%s@%s)" % (name, DOMAIN))
check(client.get("/api/%s/messages" % name).json()["messages"] == [], "empty inbox list")
other = new_address()
made.append(other)

# ---------- 2. mail arrives ----------
subject = send("plain", name)
row, latency = wait_for(name, subject)
check(row is not None, "plain mail visible on the page %.1f s after sending" % latency)
check(subject in client.get("/%s/%d" % (name, row["id"])).text, "message page shows it")

subject = send("bcc", name)
row, latency = wait_for(name, subject)
check(row is not None, "bcc-only mail lands in the right address %.1f s" % latency)

subject = send("plain", name, other)
row, latency = wait_for(name, subject)
row2, _ = wait_for(other, subject)
check(row is not None and row2 is not None, "one mail to two addresses appears under both %.1f s" % latency)

try:
    send("plain", "zznotissued")
    refused = False
except smtplib.SMTPRecipientsRefused:
    refused = True
check(refused, "sending to a name the site never issued is refused")

# ---------- 3. sanitising and attachments ----------
subject = send("html", name)
row, latency = wait_for(name, subject)
check(row is not None and row["n_attachments"] == 2, "html mail with pictures and attachment arrives %.1f s" % latency)
r = client.get("/%s/%d" % (name, row["id"]))
body = r.text.split('<div class="body">')[1].split("<h3>附件</h3>")[0]
check("<script" not in body and 'data-remote="/img?u=' in body and 'src="/static/remote.svg"' in body,
      "script removed, remote picture parked")
link = re.search(r'href="(/%s/%d/att/[^"]+)"' % (name, row["id"]), r.text).group(1)
a = client.get(link)
check("attachment" in a.headers.get("content-disposition", "") and a.content == "附件内容".encode("utf-8"),
      "attachment served as a forced download")
proxy = re.search(r'data-remote="(/img?[^"]+)"', r.text).group(1).replace("&amp;", "&")
img = client.get(proxy)
check(img.status_code == 200 and img.headers.get("content-type", "").startswith("image/"),
      "remote picture loads through the proxy (%s, %d bytes)" % (img.headers.get("content-type"), len(img.content)))

# ---------- 4. binding ----------
check(client.post("/%s/bind" % name, data={"email": "x@%s" % DOMAIN}).status_code == 400, "binding an own-domain address is refused")
r = client.post("/%s/bind" % name, data={"email": HI})
check(r.status_code == 200 and HI in r.text, "bind asks for confirmation by mail")
m, found = hi_wait("%s@%s" % (name, DOMAIN))
link = re.search(r"%s/confirm/[\w-]+" % name, found[0][2]).group(0) if found else None
check(link is not None, "confirmation mail reached %s" % HI)
if link:
    r = client.get("/" + link)
    check(r.status_code == 200 and "绑定成功" in r.text, "confirmation link activates the binding")
check("已绑定转发到 <strong>%s" % HI in client.get("/%s" % name).text, "address page shows the binding")
subject = send("plain", name, subject="e2e-forward-me")
row, latency = wait_for(name, subject)
m, found = hi_wait("Fwd: e2e-forward-me")
fwd = found[0][1] if found else ""
check("X-Kmail-Address: %s@%s" % (name, DOMAIN) in fwd and "Reply-To: Mail Test <%s>" % SENDER in fwd,
      "mail is forwarded to %s and still shown on the web (web %.1f s)" % (HI, latency))
rows = client.get("/api/%s/messages" % name).json()["messages"]
check(next(r for r in rows if r["subject"] == subject)["forwarded"] == 1, "web page marks the mail as forwarded")
client.post("/%s/unbind" % name)
link = None
for _ in range(12):
    m, found = hi_mailbox("确认解除绑定")
    if found:
        link = re.search(r"%s/unbind/[\w-]+" % name, found[-1][2]).group(0)
        break
    m.logout()
    time.sleep(5)
check(link is not None and client.get("/" + link).status_code == 200, "unbind is confirmed by mail")
m, found = hi_mailbox(DOMAIN)
for uid, _, _ in found:
    m.uid("STORE", uid, "+FLAGS", "(\\Deleted)")
m.expunge()
m.logout()
print("cleaned %d test mail(s) from %s" % (len(found), HI))

# ---------- 5. limits ----------
refused = False
while len(made) < 40:
    r = client.post("/new", follow_redirects=False)
    if r.status_code == 429:
        refused = True
        break
    made.append(r.headers["location"].strip("/"))
check(refused and len(made) <= 20, "address %d from one IP is refused for this hour" % (len(made) + 1))

# ---------- 6. deleting an address takes its forwarder away ----------
for n in made:
    client.post("/admin/address/%s/delete" % n)
time.sleep(2)
check(client.get("/%s" % name).status_code == 404 and smtp_answer("%s@%s" % (name, DOMAIN)) == 550,
      "a deleted address is gone from the site and rejected by the mail server")
check(noauth.get("/admin").status_code == 401, "admin page refuses requests without the password")

print("\n%d/%d checks passed" % (sum(results), len(results)))
sys.exit(0 if all(results) else 1)
