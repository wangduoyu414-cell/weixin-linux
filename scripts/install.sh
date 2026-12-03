#!/bin/bash
# One-shot bootstrap script for Ubuntu 24.04 x86_64 headless WeChat Archive Hub
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_DIR="/opt/wx-archive"

echo "=== 1. Install OS packages (Xvfb, Openbox, x11vnc, scrot, xdotool, gdb, ffmpeg, WeChat deps) ==="
DEBIAN_FRONTEND=noninteractive apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
  xvfb openbox x11vnc scrot xdotool dbus-x11 \
  libatomic1 libxcb-cursor0 libgl1 libpulse0 fonts-noto-cjk \
  build-essential python3-venv python3-dev gdb ffmpeg sqlite3 git curl

echo "=== 2. Pin WeChat package version (prevent silent auto-upgrade) ==="
if dpkg -l wechat >/dev/null 2>&1; then
  apt-mark hold wechat
else
  echo "NOTE: Official WeChat Linux x86_64 .deb (e.g. 4.1.13.x) is not installed yet."
  echo "      Download from https://linux.weixin.qq.com and run: apt install -y ./WeChatLinux_x86_64.deb && apt-mark hold wechat"
fi

echo "=== 3. Setup Python virtualenv & chatlog-keeper ==="
mkdir -p "$APP_DIR"
chmod 700 "$APP_DIR"
if [ ! -d "$APP_DIR/venv" ]; then
  python3 -m venv "$APP_DIR/venv"
fi
"$APP_DIR/venv/bin/pip" install -q --upgrade pip
"$APP_DIR/venv/bin/pip" install -q -r "$REPO_DIR/requirements.txt"

if [ ! -d "$APP_DIR/chatlog-keeper" ]; then
  git clone --depth 1 https://github.com/labazhou2024/chatlog-keeper.git "$APP_DIR/chatlog-keeper"
fi
"$APP_DIR/venv/bin/pip" install -q "$APP_DIR/chatlog-keeper"

echo "=== 4. Deploy application code, scripts, and systemd units ==="
cp -rf "$REPO_DIR/src/"* "$APP_DIR/"
chmod 700 "$APP_DIR/"*.py
install -m 755 "$REPO_DIR/scripts/wx-search" /usr/local/bin/wx-search
install -m 755 "$REPO_DIR/scripts/wx-cleanup-cache" /usr/local/bin/wx-cleanup-cache
install -m 700 "$REPO_DIR/scripts/derive_v2_image_key.py" "$APP_DIR/derive_v2_image_key.py"

cp -f "$REPO_DIR/systemd/"*.service "$REPO_DIR/systemd/"*.timer /etc/systemd/system/
mkdir -p /etc/systemd/system/wx-app.service.d
cp -f "$REPO_DIR/systemd/wx-app.service.d/deps.conf" /etc/systemd/system/wx-app.service.d/deps.conf

systemctl daemon-reload
systemctl enable --now wx-xvfb.service wx-openbox.service wx-vnc.service wx-hub.service wx-cleanup.timer

echo "=== 5. Next manual steps ==="
echo "  1) Start wx-app.service and scan QR via http://127.0.0.1:8799 (SSH tunnel: ssh -L 8799:127.0.0.1:8799 <host>)"
echo "  2) Run one-time active DB key capture:"
echo "       systemctl stop wx-app.service"
echo "       DISPLAY=:99 HOME=/root CHATLOG_WECHAT_DATA_ROOT=/root/xwechat_files $APP_DIR/venv/bin/chatlog-keeper extract-key --source wechat --method active --data-root /root/xwechat_files"
echo "  3) Derive V2 image AES key:"
echo "       $APP_DIR/venv/bin/python3 $APP_DIR/derive_v2_image_key.py"
echo "  4) Start permanent services:"
echo "       systemctl enable --now wx-app.service wx-archiver.service"
echo "  5) (Optional) Copy .env.example -> /etc/wx-cloudflared.env (chmod 600) and run: systemctl enable --now wx-tunnel.service"
