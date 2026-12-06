"""The website: address pages, message views, binding, a small admin area."""
import base64
import hashlib
import ipaddress
import logging
import re
import secrets
import socket
import time
import urllib.parse
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.convertors import Convertor
from starlette.exceptions import HTTPException as StarletteHTTPException

try:
    from starlette.convertors import register_url_convertor as _register_convertor
except ImportError:  # Starlette before 1.0
    from starlette.convertors import register_convertor as _register_convertor

from . import forwarder, mailparse
from .config import Config
from .panel import Panel
from .store import UNROUTED, Store

log = logging.getLogger("kmail.web")
if not logging.getLogger().handlers:  # under uvicorn only its own loggers are set up otherwise
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

cfg = Config()
store = Store(cfg)
mailer = forwarder.Mailer(cfg)
panel = Panel(cfg)

HERE = Path(__file__).resolve().parent
app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
templates = Jinja2Templates(directory=str(HERE / "templates"))

CSP = ("default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self'; "
       "object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
FILE_HEADERS = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox",
                "Cache-Control": "private, max-age=3600"}
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
FORWARD_LABEL = {0: "", 1: "已转发", 2: "未转发（已达限额）", 3: "转发失败"}
BINDING_LABEL = {"pending": "等待确认", "active": "生效中", "unbinding": "等待确认解除"}
IMG_CACHE = cfg.data_dir / "_imgcache"


class _Name(Convertor):
    """Route segment that is exactly a site-issued mailbox name."""

    regex = "[a-z0-9]{%d}" % cfg.name_len

    def convert(self, value: str) -> str:
        return value

    def to_string(self, value: str) -> str:
        return str(value)


_register_convertor("kname", _Name())


def fmt_time(ts: int) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(ts or 0) + cfg.tz_offset_hours * 3600))


def fmt_size(n: int) -> str:
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024
    return "%d B" % n


templates.env.filters["fmt_time"] = fmt_time
templates.env.filters["fmt_size"] = fmt_size
templates.env.filters["forward_label"] = lambda state: FORWARD_LABEL.get(state, "")
templates.env.filters["binding_label"] = lambda state: BINDING_LABEL.get(state, state)


def asset(path: str) -> str:
    """Static file address with its version, so browsers and Cloudflare drop a replaced file."""
    try:
        version = int((HERE / "static" / path).stat().st_mtime)
    except OSError:
        version = 0
    return "/static/%s?v=%d" % (path, version)


templates.env.globals["asset"] = asset


def notice(request: Request, title: str, text: str, status: int = 200, back: str = "/"):
    return templates.TemplateResponse(request, "notice.html",
                                      {"cfg": cfg, "title": title, "text": text, "back": back}, status_code=status)


@app.middleware("http")
async def shield(request: Request, call_next):
    response = await call_next(request)
    if not request.url.path.startswith("/static/"):
        response.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers.setdefault("Content-Security-Policy", CSP)
    return response


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    if exc.status_code == 404:
        title, text = "找不到", "这个页面或地址不存在，或者内容已经被清理。"
    else:
        title, text = "请求被拒绝", str(exc.detail or "请稍后再试。")
    response = notice(request, title, text, status=exc.status_code)
    for key, value in (exc.headers or {}).items():
        response.headers[key] = value
    return response


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    log.error("request failed: %s %s", request.method, request.url.path, exc_info=exc)
    return notice(request, "服务器出了点问题", "请稍后再试。", status=500)


def client_ip(request: Request) -> str:
    if cfg.trust_proxy:
        real = request.headers.get("x-real-ip")
        if real:
            return real
    return request.client.host if request.client else ""


def load_address(name: str):
    if not store.get_address(name):
        raise HTTPException(404)


def limited(request: Request, text: str):
    return notice(request, "操作太频繁", text + "，请稍后再试。", status=429)


def send_file(path: Path, media_type: str, download_name: str = None):
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, media_type=media_type, filename=download_name, headers=dict(FILE_HEADERS))


# ---------- pages ----------
@app.get("/healthz")
def healthz():
    return Response("ok", media_type="text/plain")


@app.get("/", response_class=HTMLResponse)
def index(request: Request, missing: str = ""):
    return templates.TemplateResponse(request, "index.html", {"cfg": cfg, "missing": missing[:32]})


@app.get("/open")
def open_existing(name: str = ""):
    name = name.strip().lower()
    if not store.get_address(name):
        return RedirectResponse(url="/?missing=" + urllib.parse.quote(name[:32]), status_code=303)
    return RedirectResponse(url="/" + name, status_code=303)


@app.post("/new")
def new_address(request: Request):
    allowed, left = store.rate_allow("gen:" + client_ip(request), cfg.rate_gen_per_hour, 3600)
    if not allowed:
        return limited(request, "每个 IP 每小时最多生成 %d 个地址" % cfg.rate_gen_per_hour)
    name = ""
    for _ in range(50):
        name = "".join(secrets.choice(cfg.name_alphabet) for _ in range(cfg.name_len))
        if not store.address_exists(name):
            break
    try:
        panel.add_forwarder(name)
    except RuntimeError as exc:
        log.error("%s", exc)
        return notice(request, "生成失败", "邮箱服务器没有响应，请稍后再试。", status=502)
    store.create_address(name, client_ip(request))
    return RedirectResponse(url="/" + name, status_code=303)


@app.get("/api/{name:kname}/messages")
def api_messages(name: str, after: int = 0):
    load_address(name)
    rows = [r for r in store.list_messages(name, cfg.page_size, 0) if r["id"] > after]
    return {"name": name, "total": store.count_messages(name),
            "messages": [{**r, "time": fmt_time(r["received_at"])} for r in rows]}


@app.get("/{name:kname}", response_class=HTMLResponse)
def inbox(request: Request, name: str):
    load_address(name)
    return templates.TemplateResponse(request, "inbox.html", {
        "cfg": cfg, "name": name, "address": "%s@%s" % (name, cfg.domain),
        "messages": store.list_messages(name, cfg.page_size, 0), "binding": store.get_binding(name),
        "total": store.count_messages(name),
    })


@app.get("/{name:kname}/{mid}", response_class=HTMLResponse)
def message(request: Request, name: str, mid: int):
    load_address(name)
    row = store.get_message(name, mid)
    if not row:
        raise HTTPException(404)
    meta = store.read_meta(name, row["base"])
    markup = mailparse.wire_inline_images(store.read_html(name, row["base"]), name, mid, meta.get("attachments", []))
    return templates.TemplateResponse(request, "message.html", {
        "cfg": cfg, "name": name, "row": row, "meta": meta, "body": markup, "binding": store.get_binding(name),
        "remote_images": "data-remote=" in markup, "base_url": "/%s/%d" % (name, mid), "back": "/" + name,
        "address": "%s@%s" % (name, cfg.domain),
    })


def _message_part(name: str, mid: int, file: str):
    if not (store.get_address(name) or name == UNROUTED):
        raise HTTPException(404)
    row = store.get_message(name, mid)
    if not row:
        raise HTTPException(404)
    try:
        path = store.attachment_file(name, row["base"], file)
    except ValueError:
        raise HTTPException(404)
    info = next((a for a in store.read_meta(name, row["base"]).get("attachments", []) if a["file"] == file), {})
    return row, path, info


@app.get("/{name:kname}/{mid}/raw")
def raw_message(name: str, mid: int):
    row = store.get_message(name, mid) if store.get_address(name) else None
    if not row:
        raise HTTPException(404)
    return send_file(store.message_file(name, row["base"]), "message/rfc822", "%s-%d.eml" % (name, mid))


@app.get("/{name:kname}/{mid}/att/{file}")
def attachment(name: str, mid: int, file: str):
    row, path, info = _message_part(name, mid, file)
    return send_file(path, "application/octet-stream", info.get("filename") or file)


@app.get("/inline/{name}/{mid}/{file}")
def inline_image(request: Request, name: str, mid: int, file: str):
    if name == UNROUTED and not admin_ok(request):  # unattributed mail stays behind the admin login
        raise HTTPException(401, headers={"WWW-Authenticate": "Basic realm='kai-mail'"})
    row, path, info = _message_part(name, mid, file)
    ctype = (info.get("content_type") or "").lower()
    if ctype not in mailparse.SAFE_IMAGE_TYPES:
        raise HTTPException(404)
    return send_file(path, ctype)


# ---------- binding ----------
def _checked_email(request: Request, email: str):
    email = (email or "").strip()[:254]
    if not EMAIL_RE.match(email):
        return None, notice(request, "邮箱地址不对", "请填写一个完整有效的邮箱地址。", status=400, back=request.url.path)
    if email.lower().endswith("@" + cfg.domain):
        return None, notice(request, "不能绑定本站地址", "绑定到 %s 的地址会造成循环转发。" % cfg.domain, status=400,
                            back=request.url.path)
    return email, None


@app.post("/{name:kname}/bind")
def bind(request: Request, name: str, email: str = Form("")):
    load_address(name)
    allowed, _ = store.rate_allow("bind:" + client_ip(request), cfg.rate_bind_per_hour, 3600)
    if not allowed:
        return limited(request, "每个 IP 每小时最多提交 %d 次绑定" % cfg.rate_bind_per_hour)
    email, error = _checked_email(request, email)
    if error:
        return error
    token = secrets.token_urlsafe(24)
    current = store.get_binding(name)
    if current and current["status"] == "active":
        if current["email"].lower() == email.lower():
            return notice(request, "已经绑定", "%s@%s 已经在转发到这个邮箱了。" % (name, cfg.domain), back="/" + name)
        # the page is public, so a change of address is confirmed by the mailbox that is bound now
        store.request_change(name, email, token)
        ok, err = forwarder.confirmation(cfg, mailer, "change", name, current["email"], token, new_email=email)
        text = "确认邮件已发到现在绑定的邮箱 %s，请到那里点开链接，转发才会改为 %s。" % (current["email"], email)
    else:
        store.set_binding(name, email, "pending", token)
        ok, err = forwarder.confirmation(cfg, mailer, "bind", name, email, token)
        text = "我们给 %s 发了一封确认邮件，请在 %d 小时内点开其中的链接，绑定才会生效。" % (email, cfg.bind_token_ttl_hours)
    if not ok:
        log.error("could not send bind confirmation for %s to %s: %s", name, email, err)
        return notice(request, "确认邮件发送失败", "请稍后再试。", status=502, back="/" + name)
    return notice(request, "确认邮件已发出", text, back="/" + name)


@app.post("/{name:kname}/unbind")
def unbind(request: Request, name: str):
    load_address(name)
    allowed, _ = store.rate_allow("bind:" + client_ip(request), cfg.rate_bind_per_hour, 3600)
    if not allowed:
        return limited(request, "操作太频繁")
    current = store.get_binding(name)
    if not current or current["status"] != "active":
        return notice(request, "没有生效的绑定", "这个地址目前没有绑定任何邮箱。", back="/" + name)
    token = secrets.token_urlsafe(24)
    store.set_binding(name, current["email"], "unbinding", token)
    ok, err = forwarder.confirmation(cfg, mailer, "unbind", name, current["email"], token)
    if not ok:
        log.error("could not send unbind confirmation to %s: %s", current["email"], err)
        return notice(request, "确认邮件发送失败", "请稍后再试。", status=502, back="/" + name)
    return notice(request, "确认邮件已发出", "我们给 %s 发了一封确认邮件，点开其中的链接后才会解除绑定。" % current["email"],
                  back="/" + name)


@app.get("/{name:kname}/confirm/{token}")
def confirm(request: Request, name: str, token: str):
    load_address(name)
    if store.confirm_binding(name, token):
        return notice(request, "绑定成功", "发往 %s@%s 的邮件从现在起会转发到你的邮箱，同时仍可在网页上查看。"
                      % (name, cfg.domain), back="/" + name)
    if store.confirm_change(name, token, cfg.bind_token_ttl_hours):
        return notice(request, "转发邮箱已更换", "发往 %s@%s 的邮件现在转发到新的邮箱。" % (name, cfg.domain), back="/" + name)
    return notice(request, "链接无效或已过期", "请回到地址页面重新提交绑定。", status=400, back="/" + name)


@app.get("/{name:kname}/unbind/{token}")
def confirm_unbind(request: Request, name: str, token: str):
    load_address(name)
    if store.confirm_binding(name, token):
        return notice(request, "已解除绑定", "发往 %s@%s 的邮件不再转发，仍可在网页上查看。" % (name, cfg.domain), back="/" + name)
    return notice(request, "链接无效或已过期", "绑定保持不变。", status=400, back="/" + name)


# ---------- remote pictures, loaded through us so senders never see the visitor ----------
def _public_http_url(url: str) -> bool:
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return False
        port = parts.port or (443 if parts.scheme == "https" else 80)
        infos = socket.getaddrinfo(parts.hostname, port, proto=socket.IPPROTO_TCP)
        return bool(infos) and all(ipaddress.ip_address(i[4][0]).is_global for i in infos)
    except (ValueError, socket.gaierror, OSError):
        return False


@app.get("/img")
def image(u: str = "", sig: str = ""):
    if not u or not mailparse.verify_url(u, sig, store.secret()):
        raise HTTPException(403)
    if not _public_http_url(u):
        raise HTTPException(400)
    key = hashlib.sha256(u.encode()).hexdigest()
    target, kind_file = IMG_CACHE / key, IMG_CACHE / (key + ".type")
    if target.is_file() and kind_file.is_file():
        return send_file(target, kind_file.read_text(encoding="ascii").strip())
    try:
        with httpx.Client(follow_redirects=False, timeout=15.0) as client:
            hop, kind, data = u, "", b""
            for _ in range(5):
                if not _public_http_url(hop):
                    raise ValueError("blocked address")
                with client.stream("GET", hop, headers={"User-Agent": "kai-mail-image-proxy/1.0"}) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        hop = urllib.parse.urljoin(hop, resp.headers.get("location", ""))
                        continue
                    kind = resp.headers.get("content-type", "").split(";")[0].strip().lower()
                    if resp.status_code != 200 or not kind.startswith("image/") or kind == "image/svg+xml":
                        raise ValueError("not an image")
                    for chunk in resp.iter_bytes():
                        data += chunk
                        if len(data) > 5 * 1024 * 1024:
                            raise ValueError("too large")
                    break
            else:
                raise ValueError("too many redirects")
    except Exception as exc:
        log.info("image proxy refused %r: %r", u[:120], exc)
        raise HTTPException(502)
    IMG_CACHE.mkdir(parents=True, exist_ok=True)
    kind_file.write_text(kind, encoding="ascii")
    target.write_bytes(data)
    return send_file(target, kind)


# ---------- admin ----------
def admin_ok(request: Request) -> bool:
    if not cfg.admin_token:
        return False
    scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
    try:
        user, _, password = base64.b64decode(encoded.strip()).decode("utf-8").partition(":")
        return (scheme.lower() == "basic" and secrets.compare_digest(user, "admin")
                and secrets.compare_digest(password, cfg.admin_token))
    except (ValueError, UnicodeDecodeError, TypeError):
        return False


def require_admin(request: Request):
    if not cfg.admin_token:
        raise HTTPException(404)
    if not admin_ok(request):
        raise HTTPException(401, headers={"WWW-Authenticate": "Basic realm='kai-mail'"})


def unrouted_message(mid: int):
    row = store.get_message_any(mid)
    if not row or row["name"] != UNROUTED:
        raise HTTPException(404)
    return row


@app.get("/admin", response_class=HTMLResponse)
def admin(request: Request, _: None = Depends(require_admin)):
    return templates.TemplateResponse(request, "admin.html", {
        "cfg": cfg, "stats": store.stats(), "addresses": store.recent_addresses(100),
        "bindings": store.list_bindings(), "unrouted": store.list_messages(UNROUTED, 100),
    })


@app.post("/admin/address/{name}/delete")
def admin_delete_address(name: str, _: None = Depends(require_admin)):
    if store.get_address(name):
        panel.remove_forwarder(name)
        store.delete_address(name)
    return RedirectResponse(url="/admin", status_code=303)


@app.post("/admin/message/{mid}/delete")
def admin_delete_message(mid: int, _: None = Depends(require_admin)):
    row = store.get_message_any(mid)
    if row:
        store.remove_message_files(row["name"], row["base"])
        store.delete_message(mid)
    return RedirectResponse(url="/admin", status_code=303)


@app.get("/admin/unrouted/{mid}", response_class=HTMLResponse)
def admin_unrouted(request: Request, mid: int, _: None = Depends(require_admin)):
    row = unrouted_message(mid)
    meta = store.read_meta(UNROUTED, row["base"])
    markup = mailparse.wire_inline_images(store.read_html(UNROUTED, row["base"]), UNROUTED, mid, meta.get("attachments", []))
    return templates.TemplateResponse(request, "message.html", {
        "cfg": cfg, "name": UNROUTED, "row": row, "meta": meta, "body": markup, "binding": None,
        "remote_images": "data-remote=" in markup, "base_url": "/admin/unrouted/%d" % mid, "back": "/admin",
        "address": "（发到了本站没有生成过的地址）",
    })


@app.get("/admin/unrouted/{mid}/raw")
def admin_unrouted_raw(mid: int, _: None = Depends(require_admin)):
    row = unrouted_message(mid)
    return send_file(store.message_file(UNROUTED, row["base"]), "message/rfc822", "unrouted-%d.eml" % mid)


@app.get("/admin/unrouted/{mid}/att/{file}")
def admin_unrouted_attachment(mid: int, file: str, _: None = Depends(require_admin)):
    unrouted_message(mid)
    row, path, info = _message_part(UNROUTED, mid, file)
    return send_file(path, "application/octet-stream", info.get("filename") or file)
