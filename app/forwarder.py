"""Outbound mail through the provider's SMTP server: binding confirmations and forwards."""
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid


class Mailer:
    def __init__(self, cfg) -> None:
        self.cfg = cfg

    def send(self, msg: EmailMessage) -> tuple:
        """Send one message. Returns (ok, error text)."""
        cfg = self.cfg
        try:
            with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=60) as smtp:
                smtp.ehlo()
                smtp.starttls(context=ssl.create_default_context())
                smtp.ehlo()
                smtp.login(cfg.smtp_user, cfg.smtp_password)
                smtp.send_message(msg)
            return True, "ok"
        except Exception as exc:  # the caller logs it and decides whether to retry later
            return False, repr(exc)


def _new(cfg, to: str, subject: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = formataddr((cfg.site_title, cfg.smtp_user))
    msg["To"] = to
    msg["Subject"] = subject
    msg["Date"] = formatdate()
    msg["Message-ID"] = make_msgid(domain=cfg.domain)
    return msg


def confirmation(cfg, mailer, kind: str, name: str, email: str, token: str, new_email: str = "") -> tuple:
    """Ask the owner of `email` to confirm a bind, a change of bound address, or an unbind."""
    addr = "%s@%s" % (name, cfg.domain)
    step = "unbind" if kind == "unbind" else "confirm"
    url = "%s/%s/%s/%s" % (cfg.site_origin, name, step, token)
    if kind == "bind":
        subject = "确认绑定：%s" % addr
        text = (
            "有人请求把发往 %s 的邮件转发到这个邮箱。\n\n"
            "如果是你本人操作，请在 %d 小时内打开下面的链接完成绑定：\n%s\n\n"
            "如果不是你操作，忽略这封邮件即可，不会有任何邮件转发过来。\n"
        ) % (addr, cfg.bind_token_ttl_hours, url)
    elif kind == "change":
        subject = "确认更换转发邮箱：%s" % addr
        text = (
            "有人请求把发往 %s 的邮件改为转发到另一个邮箱：%s。\n\n"
            "如果是你本人操作，请在 %d 小时内打开下面的链接确认更换：\n%s\n\n"
            "如果不是你操作，忽略这封邮件即可，转发邮箱保持为现在这个。\n"
        ) % (addr, new_email, cfg.bind_token_ttl_hours, url)
    else:
        subject = "确认解除绑定：%s" % addr
        text = (
            "有人请求停止把发往 %s 的邮件转发到这个邮箱。\n\n"
            "如果是你本人操作，请打开下面的链接确认解除：\n%s\n\n"
            "如果不是你操作，忽略这封邮件即可，绑定会保持不变。\n"
        ) % (addr, url)
    msg = _new(cfg, email, subject)
    msg.set_content(text)
    return mailer.send(msg)


def forward(cfg, mailer, name: str, info: dict, page_url: str) -> tuple:
    """Forward one stored message to the address bound to `name`."""
    addr = "%s@%s" % (name, cfg.domain)
    subject = info.get("subject") or "(无主题)"
    msg = _new(cfg, info["bound_email"], "Fwd: " + subject)
    msg["X-Kmail-Address"] = addr  # lets us attribute a bounce to the binding that caused it
    if info.get("from_addr"):
        msg["Reply-To"] = formataddr((info.get("from_name") or "", info["from_addr"]))

    head = (
        "这封邮件由 %s 转发，不是由我们发出的。\n"
        "原始收件人：%s\n"
        "原始发件人：%s\n"
        "原始主题：%s\n"
        "在网页上查看：%s\n"
        "%s\n\n"
    ) % (
        cfg.site_origin, addr,
        formataddr((info.get("from_name") or "", info.get("from_addr") or "")) if info.get("from_addr") else "(未知)",
        subject, page_url, "-" * 48,
    )
    attachments = [a for a in info.get("attachments") or [] if a.get("data")]
    total = sum(len(a["data"]) for a in attachments)
    carry = total <= cfg.forward_max_mb * 1024 * 1024
    text = head + (info.get("text") or "（这封邮件没有纯文本正文，请点上面的链接在网页中查看。）\n")
    if attachments and not carry:
        text += "\n（附件总大小超过 %d MB，未随邮件转发，请在网页上下载。）\n" % cfg.forward_max_mb
    msg.set_content(text)
    html_part = None
    if info.get("html"):
        notice = (
            '<div style="border:1px solid #ccc;padding:8px 12px;margin-bottom:12px;font:14px sans-serif;color:#333">'
            '这封邮件由 <a href="%s">%s</a> 转发，原始收件人 %s，原始发件人 %s。'
            '<hr></div>' % (cfg.site_origin, cfg.site_origin, addr, html_escape(info.get("from_addr") or "(未知)"))
        )
        msg.add_alternative(notice + info["html"], subtype="html")
        html_part = msg.get_payload()[1]
    if carry:
        for i, att in enumerate(attachments):
            maintype, _, subtype = (att.get("content_type") or "application/octet-stream").partition("/")
            filename = att.get("filename") or "attachment-%d" % i
            if html_part is not None and att.get("inline") and att.get("content_id"):
                # hangs off the html part, so the cid: reference in the body still resolves
                html_part.add_related(att["data"], maintype or "image", subtype or "png",
                                      cid="<%s>" % att["content_id"], filename=filename)
            else:
                msg.add_attachment(att["data"], maintype=maintype or "application", subtype=subtype or "octet-stream",
                                   filename=filename)
    return mailer.send(msg)


def html_escape(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")
