"""Sends test mail into the catch-all mailbox through the provider's SMTP server.

Usage: .venv/Scripts/python tests/send_test.py <kind> <name> [<name2> ...]
Kinds: plain, bcc, cc, html, junk (not an issued name), pair (one mail to two names), spammy
The sender account is read from the env file as TEST_SMTP_USER / TEST_SMTP_PASSWORD.
"""
import base64
import smtplib
import ssl
import sys
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
env = {}
for line in Path(__file__).resolve().parent.parent.joinpath(".env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.startswith("#"):
        key, value = line.split("=", 1)
        env[key.strip()] = value.strip()

USER, PASSWORD = env["TEST_SMTP_USER"], env["TEST_SMTP_PASSWORD"]
HOST, PORT = env.get("KMAIL_SMTP_HOST", "m-smtp.easymailcontrol.com"), int(env.get("KMAIL_SMTP_PORT", "587"))
DOMAIN = env.get("KMAIL_DOMAIN", "example.com")
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")

kind, names = sys.argv[1], sys.argv[2:]
tag = time.strftime("%H%M%S")
addr = ["%s@%s" % (n, DOMAIN) for n in names]
msg = EmailMessage()
msg["From"] = "Mail Test <%s>" % USER
msg["Subject"] = "kmail-%s-%s" % (kind, tag)
msg["Date"] = formatdate()
msg["Message-ID"] = make_msgid(domain=DOMAIN.rsplit("@", 1)[-1] if "@" in DOMAIN else DOMAIN)

if kind == "plain":
    msg["To"] = addr[0]
    msg.set_content("这是一封普通测试邮件。\n第二行。 tag=%s" % tag)
elif kind == "bcc":
    msg["To"] = "undisclosed-recipients:;"
    msg["Bcc"] = addr
    msg.set_content("密送测试：收件人栏里看不到地址。 tag=%s" % tag)
elif kind == "cc":
    msg["To"] = "Mail Test <%s>" % USER  # named in the header only; the envelope carries just the Cc address
    msg["Cc"] = addr[0]
    msg.set_content("抄送测试：地址只在 Cc 里。 tag=%s" % tag)
elif kind == "html":
    msg["To"] = addr[0]
    msg.set_content("纯文本版本 tag=%s" % tag)
    msg.add_alternative(
        '<h2 style="color:#2563eb">HTML 测试</h2>'
        '<p>下面这段脚本不应该执行：<script>alert("xss")</script></p>'
        '<p><a href="javascript:alert(1)">坏链接</a> <a href="https://example.com/">正常链接</a></p>'
        '<p>远程图片（默认不加载）：<img src="https://www.cloudflare.com/img/logo-hexagon-mini@2x.png" width="40"></p>'
        '<p>内嵌图片（cid）：<img src="cid:mini" width="24"></p>'
        '<p>tag=%s</p>' % tag, subtype="html")
    msg.get_payload()[1].add_related(PNG, "image", "png", cid="<mini>", filename="mini.png")
    msg.add_attachment("附件内容 attachment".encode("utf-8"), maintype="text", subtype="plain", filename="测试附件.txt")
    msg.add_attachment(b"<html><script>alert(1)</script></html>", maintype="text", subtype="html", filename="page.html")
elif kind == "junk":
    msg["To"] = addr[0]
    msg.set_content("发给一个本站没生成过的地址。 tag=%s" % tag)
elif kind == "pair":
    msg["To"] = addr
    msg.set_content("一封信同时发给两个地址。 tag=%s" % tag)
else:
    raise SystemExit("unknown kind")

recipients = addr  # the envelope recipients: only the addresses under test
with smtplib.SMTP(HOST, PORT, timeout=60) as smtp:
    smtp.ehlo()
    smtp.starttls(context=ssl.create_default_context())
    smtp.ehlo()
    smtp.login(USER, PASSWORD)
    refused = smtp.send_message(msg, to_addrs=recipients)
print("sent %s to %s (refused: %s)" % (kind, recipients, refused))
