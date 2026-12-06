"""Turning raw e-mails into things we can store, show and forward."""
import email
import email.policy
import email.utils
import hashlib
import hmac
import html
import re
import urllib.parse
from email.parser import BytesParser

try:
    import nh3
except ImportError:  # nh3 is listed in requirements.txt; without it we show plain text only
    nh3 = None

# Headers that carry the envelope recipient, most reliable first. The mail server adds
# Envelope-To when it delivers, and it survives catch-all aliasing.
ENVELOPE_HEADERS = ("Envelope-To", "X-Original-To", "X-Rcpt-To", "X-Envelope-To", "Original-Recipient")
HEADER_HEADERS = ("To", "Cc", "Bcc")

SAFE_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}

ALLOWED_TAGS = {
    "a", "abbr", "address", "b", "big", "blockquote", "br", "caption", "center", "code", "col", "colgroup",
    "dd", "div", "dl", "dt", "em", "font", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img", "li",
    "ol", "p", "pre", "q", "s", "small", "span", "strike", "strong", "sub", "sup", "table", "tbody",
    "td", "tfoot", "th", "thead", "tr", "tt", "u", "ul",
}
ALLOWED_ATTRIBUTES = {
    "*": {"style", "class", "align", "valign", "bgcolor", "width", "height", "border", "colspan",
          "rowspan", "cellpadding", "cellspacing"},
    "a": {"href", "title", "name"},
    "img": {"src", "alt", "data-remote"},
    "font": {"color", "size", "face"},
    "ol": {"start", "type"},
}
ALLOWED_SCHEMES = {"http", "https", "mailto", "cid"}

BOUNCE_SUBJECT = re.compile(
    r"mail delivery failed|delivery status notification|undeliverable|returned mail|failure notice"
    r"|delivery has failed| Undelivered Mail|退信",
    re.I,
)
IMG_TAG = re.compile(r"<img\b([^>]*)>", re.I | re.S)
IMG_SRC = re.compile(r"""\ssrc\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""", re.I)
CID_SRC = re.compile(r"""(src\s*=\s*["']?)cid:([^"'\s>]+)""", re.I)


def _one(value) -> str:
    return str(value).strip() if value is not None else ""


def _header_addresses(values) -> list:
    out = []
    for value in values or []:
        for _, addr in email.utils.getaddresses([str(value)]):
            addr = addr.strip().strip("<>").lower()
            if addr and addr not in out:
                out.append(addr)
    return out


def recipients(msg, domain: str) -> dict:
    """Local parts under our domain, split into envelope headers and visible address headers."""
    suffix = "@" + domain.lower()

    def local(parts):
        out = []
        for addr in parts:
            if addr.endswith(suffix):
                lp = addr[: -len(suffix)]
                if lp and lp not in out:
                    out.append(lp)
        return out

    envelope, visible = [], []
    for header in ENVELOPE_HEADERS:
        envelope += _header_addresses(msg.get_all(header))
    for header in HEADER_HEADERS:
        visible += _header_addresses(msg.get_all(header))
    return {"envelope": local(envelope), "visible": local(visible)}


def _from(msg):
    try:
        addrs = msg["From"].addresses
        if addrs:
            return (addrs[0].display_name or ""), (addrs[0].addr_spec or "").strip()
    except Exception:
        pass
    name, addr = email.utils.parseaddr(_one(msg.get("From")))
    return name, addr.strip()


def _date_ts(msg) -> int:
    try:
        return int(email.utils.parsedate_to_datetime(_one(msg.get("Date"))).timestamp())
    except Exception:
        return 0


def _decode(part, data: bytes) -> str:
    try:
        return part.get_content()
    except Exception:
        for charset in ("utf-8", "gb18030", "latin-1"):
            try:
                return data.decode(charset)
            except UnicodeDecodeError:
                continue
        return data.decode("utf-8", "replace")


def _bodies(msg):
    texts, bodies, attachments = [], [], []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        if ctype.startswith("message/") or ctype.startswith("multipart/"):
            continue
        try:
            data = part.get_payload(decode=True) or b""
        except Exception:
            data = b""
        disposition = (part.get_content_disposition() or "").lower()
        if ctype in ("text/plain", "text/html") and disposition != "attachment" and not part.get_filename():
            content = _decode(part, data)
            (texts if ctype == "text/plain" else bodies).append(content)
        else:
            attachments.append({
                "filename": part.get_filename() or "",
                "content_type": ctype,
                "data": data,
                "content_id": (part.get("Content-ID") or "").strip().strip("<>"),
            })
    return "\n".join(texts).strip(), "\n".join(bodies).strip(), attachments


def is_inline(att: dict) -> bool:
    """A picture the body refers to by cid: is shown in the body, not listed as an attachment."""
    return bool(att.get("content_id")) and (att.get("content_type") or "").lower() in SAFE_IMAGE_TYPES


def _is_bounce(msg, from_addr: str) -> bool:
    auto = _one(msg.get("Auto-Submitted")).lower()
    return (
        auto not in ("", "no")
        or msg.get_content_type() == "multipart/report"
        or "mailer-daemon" in from_addr.lower()
        or bool(BOUNCE_SUBJECT.search(_one(msg.get("Subject"))))
    )


def parse(raw: bytes):
    """Returns (message object, info dict). Attachments hold their bytes under 'data'."""
    msg = BytesParser(policy=email.policy.default).parsebytes(raw)
    from_name, from_addr = _from(msg)
    text, body_html, attachments = _bodies(msg)
    spam = _one(msg.get("X-Spam-Status")).lower().startswith("yes")
    # when the spam filter renames the subject it keeps the original one in X-Old-Subject
    subject = (_one(msg.get("X-Old-Subject")) or _one(msg.get("Subject"))) if spam else _one(msg.get("Subject"))
    info = {
        "from_name": from_name,
        "from_addr": from_addr,
        "subject": subject,
        "to_display": _one(msg.get("To")),
        "date_ts": _date_ts(msg),
        "msg_id": _one(msg.get("Message-ID")),
        "text": text,
        "html": body_html,
        "attachments": attachments,
        "is_bounce": _is_bounce(msg, from_addr),
        "spam": spam,
        "size": len(raw),
    }
    return msg, info


# ---------- showing mail on the site ----------
def sign_url(url: str, secret: str) -> str:
    sig = hmac.new(secret.encode(), url.encode(), hashlib.sha256).hexdigest()[:32]
    return "/img?u=%s&sig=%s" % (urllib.parse.quote(url, safe=""), sig)


def verify_url(url: str, sig: str, secret: str) -> bool:
    expected = hmac.new(secret.encode(), url.encode(), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(expected, sig or "")


def _park_remote_images(markup: str, secret: str) -> str:
    """Point remote pictures at a placeholder and keep the signed proxy link in data-remote."""
    def fix(match):
        attrs = match.group(1)
        src = IMG_SRC.search(attrs)
        if not src:
            return match.group(0)
        url = html.unescape(src.group(1) or src.group(2) or src.group(3) or "")
        if not re.match(r"(?i)^https?://", url):
            return match.group(0)
        rest = attrs[: src.start()] + attrs[src.end():]
        return '<img%s src="/static/remote.svg" data-remote="%s">' % (rest, html.escape(sign_url(url, secret), quote=True))

    return IMG_TAG.sub(fix, markup)


def sanitize_html(markup: str, secret: str) -> str:
    if nh3 is None:
        return "<pre>" + html.escape(markup) + "</pre>"
    markup = _park_remote_images(markup, secret)
    return nh3.clean(markup, tags=ALLOWED_TAGS, attributes=ALLOWED_ATTRIBUTES,
                     url_schemes=ALLOWED_SCHEMES, link_rel="noopener noreferrer nofollow")


def body_html(info: dict, secret: str) -> str:
    """What the message page shows: sanitized HTML, else the text part, else a note."""
    if info.get("html"):
        return sanitize_html(info["html"], secret)
    if info.get("text"):
        return '<pre class="plain">%s</pre>' % html.escape(info["text"])
    return '<p class="empty">（这封邮件没有可以显示的正文，请查看附件或原始邮件）</p>'


def wire_inline_images(markup: str, name: str, mid: int, attachments: list) -> str:
    """Rewrite cid: picture references so inline images load from our own attachment route."""
    by_cid = {}
    for att in attachments or []:
        if att.get("content_id") and (att.get("content_type") or "").lower() in SAFE_IMAGE_TYPES:
            by_cid[att["content_id"].lower()] = att["file"]

    def fix(match):
        file = by_cid.get(match.group(2).strip().strip("<>").lower())
        return ('%s/inline/%s/%d/%s' % (match.group(1), name, mid, file)) if file else match.group(0)

    return CID_SRC.sub(fix, markup)
