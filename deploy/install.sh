#!/usr/bin/env bash
# One Mail 安装脚本 —— 在目标 VPS 上以 root 身份、在仓库目录内运行：
#     bash deploy/install.sh
# 只装程序本身（用户、目录、venv、systemd）；nginx、证书、DNS 见 README。
set -euo pipefail

APP=/opt/kai-mail
DATA=/var/lib/kai-mail

echo "== 文件"
mkdir -p "$APP"
cp -r app tests deploy requirements.txt README.md .env.example "$APP/"

echo "== 运行用户与数据目录"
id kmail >/dev/null 2>&1 || useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin kmail
install -d -m 750 -o kmail -g kmail "$DATA" "$DATA/data"

echo "== Python 虚拟环境"
cd "$APP"
python3 -m venv .venv 2>/dev/null || {
    apt-get update -q && DEBIAN_FRONTEND=noninteractive apt-get install -y -q python3-venv
    python3 -m venv .venv
}
.venv/bin/pip install -q -r requirements.txt

echo "== 配置文件"
if [ ! -f /etc/kai-mail/env ]; then
    install -d -m 750 /etc/kai-mail
    TOKEN=$(python3 -c "import secrets; print(secrets.token_urlsafe(24))")
    umask 077
    sed "s/^KMAIL_ADMIN_TOKEN=.*/KMAIL_ADMIN_TOKEN=$TOKEN/" .env.example > /etc/kai-mail/env
    umask 022
    echo "   已生成 /etc/kai-mail/env，整站与后台密码（用户名 admin）：$TOKEN"
    echo "   请编辑它填入 IMAP/SMTP/面板账号，然后：systemctl restart kmail-web kmail-collector"
else
    echo "   /etc/kai-mail/env 已存在，未改动"
fi

echo "== systemd 服务"
install -m 644 deploy/kmail-web.service deploy/kmail-collector.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now kmail-web kmail-collector
sleep 2
echo "   状态：$(systemctl is-active kmail-web) / $(systemctl is-active kmail-collector)"

echo
echo "接下来按 README 的「部署步骤」完成：/etc/kai-mail/env、面板与 DNS、nginx + 证书、整站密码。"
