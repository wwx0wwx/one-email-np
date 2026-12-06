# One Mail（one-email-np）

一个自托管的临时邮箱网站：访问者点一下得到一个 `xxxxxxxxx@example.com` 地址，发到这个地址的邮件直接显示在网页上；可以绑定自己的邮箱，绑定后邮件同时转发过去。

**收信方式是"每个地址一个转发器"，不是全域接收（catch-all）**：生成地址时程序调用邮箱面板接口创建转发器 `地址 → 汇聚邮箱`，删除地址时一并删掉。这样随便编的地址会被邮件服务器直接拒收（RCPT 返回 550），和普通邮箱行为一致，注册网站时不容易被判定为一次性邮箱域名。

整站（包括收件箱页面）有 basic auth 密码，只有拿到账号密码的人能看信。

## 工作原理

```
注册网站 → 发信到 xxx@example.com
              │ 邮箱商按转发器投递
              ▼
        汇聚邮箱 default@example.com
              │ IMAP IDLE（kmail-collector）
              ▼
   按 Envelope-To 归档到 /var/lib/kai-mail/data/<地址名>/
              │ 该地址绑定了外部邮箱？→ 用 SMTP 转发一封过去
              ▼
        网站（FastAPI, 127.0.0.1:8765）← nginx + basic auth + HTTPS
```

- 收信程序用 IMAP 长连接盯汇聚邮箱的收件箱和垃圾箱，新邮件 2~3 秒上页面；处理完就从邮箱里删掉（不占套餐空间）。
- 一封信同时发给多个已生成的地址，每个地址各存一份；发给没生成过的地址的信不存在（邮件服务器直接拒收）。
- 绑定、更换绑定邮箱、解除绑定都要到相关邮箱点确认链接才生效（防止拿别人的邮箱收信、防止公开页面上被人误解除）。

## 功能与安全

- 网页凭地址即可查看（地址即钥匙），整站 basic auth 保护。
- 邮件正文净化后显示：去脚本/事件属性，远程图片默认不加载、点击后经服务器代理加载（发件人看不到访客 IP），附件一律强制下载，内嵌 cid 图片安全内联。
- 全站 `noindex` 不被搜索引擎收录。
- 限额：每 IP 每小时生成 20 个地址、5 次绑定提交；转发全站每天 400 封、单绑定每天 100 封（按邮箱商 450/天/邮箱的限制留了余量）。
- 邮件保留 7 天自动删除；地址不过期，在后台删除后转发器同步删除、地址立即失效。
- 后台 `/admin`（同一套账号密码）：地址列表与删除、绑定状态、未归档邮件查看。

## 目录结构

```
app/main.py        网页路由、后台、图片代理
app/collector.py   IMAP 收信、归档、转发
app/panel.py       邮箱面板接口（建/删转发器）
app/forwarder.py   SMTP 转发与确认信
app/mailparse.py   收件人识别、解析、HTML 净化
app/store.py       SQLite 索引 + 每地址一个目录
deploy/            install.sh、systemd 服务、nginx 模板
tests/smoke.py     离线自测（不联网，53 项）
tests/e2e.py       线上验证（见「测试」一节）
```

## 部署前准备

1. **一台 VPS**：Ubuntu 20.04+，1 核 1G 足够；能装 `python3-venv`、`nginx`、`certbot`。
2. **一个邮箱套餐**（以 MailBig / DirectAdmin 面板为例）：
   - 套餐要支持**转发器**（别名），最好不限量；
   - 面板有可编程入口（DirectAdmin 的 `CMD_EMAIL_FORWARDER` / `CMD_API_EMAIL_FORWARDERS`，见下文「面板接口」）；
   - 注意发信配额（MailBig 是每邮箱每天 450 封）。
3. **一个域名**，DNS 可控（用来收信 + 托管网站）。
4. （可选）**Cloudflare**：套 CDN、隐藏源站 IP。不用也行。

## 部署步骤

以下以 `example.com` 为例，VPS 为 Ubuntu，目标站点 `mail.example.com`。

### 1. 面板与 DNS（先做，DNS 生效要时间）

1. 在邮箱面板把域名加为托管域名；
2. 建一个汇聚邮箱，例如 `default@example.com`（配额给大些）；
3. **确认全域接收/catch-all 是关闭的**（这是"随机地址被拒收"的前提）；
4. DNS 记录：
   - `MX @ → 邮箱商的收信服务器`（MailBig：`m-mx.easymailcontrol.com`，优先级 10）
   - `TXT @ → v=spf1 a mx include:<邮箱商的SPF> ~all`（MailBig：`include:spf.easymailcontrol.com`）
   - `TXT default._domainkey → 面板生成的 DKIM`
   - `TXT _dmarc → v=DMARC1;p=none; sp=none`
   - `A mail → VPS 的 IP`（走 Cloudflare 就先开"仅 DNS"，签完证书再开代理）

### 2. 装程序

```bash
git clone https://github.com/wwx0wwx/one-email-np && cd one-email-np
sudo bash deploy/install.sh
sudo nano /etc/kai-mail/env     # 填 IMAP/SMTP/面板账号、域名等
sudo systemctl restart kmail-web kmail-collector
```

`install.sh` 会：复制文件到 `/opt/kai-mail`、建 `kmail` 用户、装 venv、生成带随机密码的 `/etc/kai-mail/env`、装好并启动两个 systemd 服务。

### 3. nginx + HTTPS + 整站密码

```bash
# 初始配置（只走 80，用于签证书）
sudo sed "s/__DOMAIN__/mail.example.com/g" /opt/kai-mail/deploy/nginx-initial.conf \
  | sudo tee /etc/nginx/sites-available/mail.example.com >/dev/null
sudo ln -sf /etc/nginx/sites-available/mail.example.com /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx

# 签证书（webroot 方式；若防火墙只放行 Cloudflare，需先在 CF 开代理）
sudo apt-get install -y certbot
sudo certbot certonly --webroot -w /var/www/html -d mail.example.com

# 换成最终配置（含整站密码）
sudo sed "s/__DOMAIN__/mail.example.com/g" /opt/kai-mail/deploy/nginx-final.conf \
  | sudo tee /etc/nginx/sites-available/mail.example.com >/dev/null

# 生成整站密码文件：用户 admin，密码 = env 里的 KMAIL_ADMIN_TOKEN
TOKEN=$(sudo grep ^KMAIL_ADMIN_TOKEN= /etc/kai-mail/env | cut -d= -f2-)
printf 'admin:%s\n' "$(openssl passwd -apr1 "$TOKEN")" | sudo tee /etc/nginx/.kmail-htpasswd >/dev/null
sudo chown root:www-data /etc/nginx/.kmail-htpasswd && sudo chmod 640 /etc/nginx/.kmail-htpasswd
sudo nginx -t && sudo systemctl reload nginx
```

浏览器打开 `https://mail.example.com`，输入 `admin` + 密码即可使用。

### 走 Cloudflare 的额外注意

- SSL/TLS 模式设为**严格**（源站有真证书）；
- 必须关闭 **Scrape Shield → Email Address Obfuscation**（它会把页面上显示的邮箱地址改写成 `[email protected]`，直接破坏本站功能）；建议同时关 Automatic HTTPS Rewrites 和 Replace insecure JS；
- 想隐藏源站、只允许 CF 回源，可在防火墙放行 CF IP 段（nginx 模板里已含 `set_real_ip_from` 列表）。

## 面板接口（核心机制）

生成/删除地址就是建/删转发器。DirectAdmin 面板（MailBig 用的就是它）用面板账号走 HTTP Basic 认证：

| 操作 | 请求 |
|---|---|
| 建转发器 | `POST /CMD_EMAIL_FORWARDER?json=yes`，JSON 体 `{"user":"<前缀>","email":"<汇聚邮箱>","domain":"<域名>","json":"yes","action":"create"}` |
| 删转发器 | `POST /CMD_API_EMAIL_FORWARDERS`，表单 `domain=<域名>&action=delete&select0=<前缀>` |
| 列转发器 | `GET /CMD_API_EMAIL_FORWARDERS?domain=<域名>` |

> ⚠️ 注意：`CMD_API_EMAIL_FORWARDERS` 带 `action=create` 是建不出来的（报 "You require user and domain"），必须用上面的 `CMD_EMAIL_FORWARDER`。此接口属面板的旧版接口，服务商未承诺提供官方 API；MailBig 目前实测可用。

## 配置参考

所有配置在 `/etc/kai-mail/env`，完整说明见 `.env.example`。常用的：

| 变量 | 说明 |
|---|---|
| `KMAIL_DOMAIN` / `KMAIL_SITE_ORIGIN` | 域名与站点地址 |
| `KMAIL_IMAP_USER` / `KMAIL_IMAP_PASSWORD` | 汇聚邮箱（收信） |
| `KMAIL_PANEL_USER` / `KMAIL_PANEL_PASSWORD` | 面板账号（建/删转发器） |
| `KMAIL_ADMIN_TOKEN` | 整站与后台密码（用户名 admin）；改它要同步重生成 htpasswd |
| `KMAIL_RETENTION_DAYS` | 邮件保留天数（默认 7） |
| `KMAIL_RATE_GEN_PER_HOUR` | 每 IP 每小时生成地址数（默认 20） |

改完 `systemctl restart kmail-web kmail-collector`。

## 测试

```bash
# 离线自测（不联网、不碰面板）
python tests/smoke.py

# 线上验证（会在站点上真实生成/删除地址、收发邮件）
# .env 里需要：TEST_SMTP_USER/TEST_SMTP_PASSWORD（发件测试账号）、
#              TEST_HI_USER/TEST_HI_PASSWORD（第二邮箱，作为绑定目标）
python tests/e2e.py https://mail.example.com <整站密码>
```

## 日常维护

```bash
systemctl status kmail-web kmail-collector
journalctl -u kmail-collector -f        # 看收信日志
sudo du -sh /var/lib/kai-mail/data      # 数据占用
```

- 邮件 7 天自动清理，无需人工干预；
- 证书由 certbot 自动续期（ACME 路径在 nginx 里已放行，不需要密码）；
- 换整站密码：改 `KMAIL_ADMIN_TOKEN` → 重启服务 → 重新生成 htpasswd → reload nginx。

## 已知限制

- 转发量受邮箱商发信配额约束（MailBig：每邮箱 450 封/天，转发和确认信都算）；
- 面板接口非官方提供，邮箱商若封禁接口需要换方案（如自建收信服务器）；
- 网页是"知道地址即可查看"+整站密码的模式，拿到密码的人能看到所有地址的邮件，密码不要外传；
- 群发一封信给多个地址时会在每个地址下各存一份，磁盘占用按份数计。
